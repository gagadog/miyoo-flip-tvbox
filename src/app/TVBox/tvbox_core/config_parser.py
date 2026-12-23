# -*- coding: utf-8 -*-
"""TVBox 配置 / 多仓订阅解析。

Recognised top-level shapes (all standard TVBox / FongMi configs):

* a single repository: {"sites": [...], "lives": [...], "parses": [...], ...}
* a multi-repo: {"urls": [{"name","url"}...]} or {"storeHouse": [...]}
* a bare array of sites or urls (some tiny distribution configs do that)
* the common 8-char-tag + "**" + Base64 obfuscation used by TVBox configs.

Relative ``api`` / ``ext`` / live URLs are resolved against the URL of the
config that declared them, just like TVBox does.
"""
import base64
import binascii
import hashlib
import re
from urllib.parse import urljoin, urlsplit, parse_qsl, urlencode, urlunsplit

from .http import clean_base, is_http
from .maccms import load_json

try:
    from .aes import decrypt_ecb_hex, decrypt_cbc_hex
except Exception:  # pragma: no cover - optional at import time
    decrypt_ecb_hex = decrypt_cbc_hex = None


class ConfigError(Exception):
    pass


MODE_LABELS = {
    "maccms": "MacCMS 采集接口",
    "spider_js": "TVBox JS Spider",
    "spider_java": "TVBox Java Spider (spider.jar)",
    "spider_py": "TVBox Python Spider",
    "remote_t4": "远程 T4 / hipy",
    "spider_other": "其他 Spider",
    "unsupported": "未识别",
}


def decode_config_text(text, config_key=""):
    """Strip TVBox config enclosures; return JSON text.

    Handles plain JSON, 8-char-tag + '**' + Base64 and the 2423 hex
    AES-CBC format (which embeds its own key/iv).  ``config_key`` is for the
    classic ``url;pk;key`` subscription convention (AES-128-ECB).
    """
    if isinstance(text, bytes):
        text = text.decode("utf-8", "ignore")
    t = (text or "").strip().lstrip("\ufeff")
    if not t:
        raise ConfigError("empty config")

    # 8 random characters + "**" + base64(JSON), the most common TVBox trick.
    m = re.search(r"[A-Za-z0-9]{8}\*\*", t)
    if m and not t.lstrip().startswith(("{", "[")):
        payload = t[m.end():].strip()
        try:
            pad = "=" * (-len(payload) % 4)
            raw = base64.b64decode(payload + pad, validate=False)
            t = raw.decode("utf-8", "ignore").strip().lstrip("\ufeff")
        except Exception:
            pass

    try:
        load_json(t)
        return t
    except Exception:
        pass

    # FongMi / TVBox "2423..." AES-CBC envelope.  The decrypted plaintext
    # starts with a self-describing "$#key#$" marker and ends with the IV.
    if t.startswith("2423") and len(t) > 60:
        try:
            if decrypt_cbc_hex is None:
                raise ConfigError("AES not available")
            # Hex-decode just enough to read the embedded key and last IV.
            whole = bytes.fromhex(t if re.fullmatch(r"[0-9a-fA-F]+", t) else t[0:])
            txt = whole.decode("latin-1").lower()
            a = txt.find("$#")
            b = txt.find("#$", a + 2)
            if a >= 0 and b > a:
                key = txt[a + 2:b].strip().ljust(16, "0")[:16]
                iv = txt[-13:].strip().ljust(16, "0")[:16]
                # drop the leading prefix/header bytes: use bytes after the
                # "#$" marker up to the 13-char IV at the end.
                hex_body = t[t.find("2324") + 4: len(t) - 26] if "2324" in t.lower() else t[6:-26]
                out = decrypt_cbc_hex(hex_body, key, iv)
                load_json(out)
                return out
        except Exception as e:
            raise ConfigError("2423 加密配置解不开: %s" % str(e)[:60])

    if config_key and decrypt_ecb_hex is not None:
        try:
            out = decrypt_ecb_hex(t, config_key)
            load_json(out)
            return out
        except Exception:
            pass

    raise ConfigError("不是可识别的 TVBox JSON 配置（加密或格式不支持）")


def _str_list(v):
    if not v:
        return []
    if isinstance(v, str):
        return [x.strip() for x in re.split(r"[\r\n,]+", v) if x.strip()]
    if isinstance(v, list):
        return [str(x).strip() for x in v if isinstance(x, (str, int))]
    return []


def parse_payload(text, base_url, config_key=""):
    """Return dict: kind=config|multi, data, urls, source_url."""
    raw = decode_config_text(text, config_key=config_key)
    try:
        j = load_json(raw)
    except Exception as e:
        raise ConfigError("JSON parse failed: %s" % str(e)[:60])
    if isinstance(j, list):
        if j and isinstance(j[0], dict) and ("api" in j[0] or "type" in j[0]):
            j = {"sites": j}
        else:
            j = {"urls": j}
    if not isinstance(j, dict):
        raise ConfigError("顶层不是 JSON 对象")
    entries = []
    for k in ("urls", "storeHouse"):
        v = j.get(k)
        if isinstance(v, str):
            for line in _str_list(v):
                parts = line.split("|", 1)
                if len(parts) == 2:
                    entries.append({"name": parts[0], "url": parts[1]})
                else:
                    entries.append({"name": "", "url": parts[0]})
        elif isinstance(v, list):
            for it in v:
                if isinstance(it, str):
                    entries.append({"name": "", "url": it})
                elif isinstance(it, dict):
                    u = it.get("url") or it.get("sourceUrl") or it.get("source_url") or ""
                    nm = (it.get("name") or it.get("sourceName") or
                          it.get("source_name") or "")
                    entries.append({"name": str(nm), "url": str(u)})
    for key in ("url", "sourceUrl"):
        if j.get(key) and not entries and not j.get("sites"):
            entries.append({"name": j.get("name", ""), "url": str(j[key])})
    out_urls = []
    for e in entries:
        u = (e.get("url") or "").strip()
        if not u:
            continue
        if not is_http(u):
            u = urljoin(base_url, u)
        if u not in out_urls:
            out_urls.append(u)
            e["url"] = u
            e["name"] = e.get("name") or ""
    sites = j.get("sites") if isinstance(j.get("sites"), list) else []
    return {"kind": "multi" if out_urls else "config",
            "urls": [e for e in entries if e.get("url")],
            "sites": sites, "lives": j.get("lives") or [],
            "parses": j.get("parses") or [], "flags": j.get("flags") or {},
            "wallpaper": j.get("wallpaper") or "", "logo": j.get("logo") or "",
            "spider": j.get("spider") or "", "raw": j, "source_url": base_url}


def _kind_from_site(site, api):
    """Decide which engine can handle this site, based on TVBox's type field."""
    try:
        t = int(str(site.get("type", "1")).strip().split(".")[0])
    except Exception:
        t = 1
    low = api.lower()
    if t in (0, 1) and (is_http(api) or api.startswith("clan://")):
        if ("provide/vod" in low or "apijson" in low or "provide/vod" in low or
                "/api.php" in low or "ac=list" in low or t in (0, 1)):
            return "maccms"
    if t == 3 or api.startswith("csp_") or low.endswith((".js", ".mjs")) or ".js?" in low:
        if api.startswith(("csp_", "csp.", "csp:")) or (not is_http(api) and not low.endswith(".js")):
            return "spider_java"
        if api.startswith("py_") or api.startswith("python_"):
            return "spider_py"
        return "spider_js"
    if t == 4:
        return "remote_t4"
    if is_http(api) and ("provide/vod" in low or "apijson" in low):
        return "maccms"
    return "unsupported"


def classify_site(site, base_url, origin="tvbox"):
    """Normalise one TVBox site record; never drops it, even if unsupported."""
    if not isinstance(site, dict):
        return None
    api = str(site.get("api") or site.get("url") or "").strip()
    name = str(site.get("name") or site.get("key") or "").strip()
    key = str(site.get("key") or "").strip()
    if not api or not name:
        return None
    resolved = api
    if is_http(api) is False and api.startswith(("./", "../", "/")):
        resolved = urljoin(base_url, api)
    elif is_http(api) is False and api.startswith("clan://"):
        resolved = api  # local clan config; preserved for diagnostics
    mode = _kind_from_site(site, resolved)
    sid = "c_" + hashlib.sha1((resolved + "|" + key + "|" + name).encode("utf-8")).hexdigest()[:10]
    try:
        timeout = float(site.get("timeout") or 0)
    except Exception:
        timeout = 0
    out = {
        "id": sid, "name": name, "key": key, "api_raw": api,
        "api": clean_base(resolved) if mode == "maccms" else resolved,
        "mode": mode,
        "format": ("xml" if ("/at/xml" in resolved.lower() or str(site.get("type", "1")) == "0")
                   else "json") if mode == "maccms" else "",
        "searchable": bool(site.get("searchable", site.get("quickSearch", 1))),
        "quick": bool(site.get("quickSearch", 1)),
        "filterable": bool(site.get("filterable", 0)),
        "type": site.get("type"),
        "ext": site.get("ext") or "",
        "jar": site.get("jar") or "",
        "player_type": site.get("playerType") or 0,
        "style": site.get("style") or {},
        "origin": origin, "config_url": base_url,
        "timeout": timeout or 8,
        "enabled": mode == "maccms",
        "supported": mode == "maccms",
    }
    if mode != "maccms":
        out["reason"] = ("该 TVBox 源是 %s，当前依靠 MacCMS 引擎不能运行；已原样保存，等待 Spider 引擎。" %
                         MODE_LABELS.get(mode, mode))
    return out


def site_from_site_key(key, api, name, base_url, origin="tvbox"):
    """Helper for importing a bare MacCMS URL (manual add)."""
    return classify_site({"key": key, "name": name, "api": api, "type": 1,
                          "searchable": 1, "quickSearch": 1}, base_url, origin)


def subscription_url_parts(raw):
    """Accept TVBox's ``url;pk;key`` convention and return (url, key)."""
    raw = (raw or "").strip()
    if ";pk;" in raw:
        a, b = raw.split(";pk;", 1)
        return a.strip(), b.strip()
    return raw, ""
