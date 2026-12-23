# -*- coding: utf-8 -*-
"""Live TV (IPTV) playlist parsing for TVBox configs' ``lives`` entries.

TVBox pushes live sources via a config's top-level ``lives`` array.  Most
entries are either an M3U playlist or the common TXT format::

    央视频道,#genre#
    CCTV-1,http://host/live/cctv1.m3u8$主线路#http://host2/...$备用

This module only uses the standard library, so it runs in the 96 MB native
runtime.  Channels are grouped, duplicate channel rows (same group+name) are
merged as multiple failover lines, and the result is cached briefly in memory.
"""
import base64
import html
import json
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from . import http

_CACHE = {}
_CACHE_LOCK = threading.RLock()
_CACHE_TTL = 180.0
_ATTR_RE = re.compile(r'([A-Za-z0-9_.-]+)\s*=\s*"([^"]*)"')
_PIPE_KEYS = ("user-agent", "useragent", "ua", "referer", "referrer")


# ---- small helpers --------------------------------------------------------

def _first_text(mapping, *keys, **kw):
    default = kw.get("default", "")
    for k in keys:
        v = (mapping or {}).get(k)
        if v is not None and str(v).strip() != "":
            return str(v).strip()
    return default


def _b64_text(value):
    s = str(value or "").strip()
    if not s:
        return ""
    s = s.replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    try:
        return base64.b64decode(s).decode("utf-8", "ignore")
    except Exception:
        return ""


def _from_ext_value(value):
    """Decode a TVBox proxy ext= value to a real URL (plain/URLenc/base64/JSON)."""
    s = str(value or "").strip()
    if not s:
        return ""
    candidates = [s, unquote(s), _b64_text(s), _b64_text(unquote(s))]
    for c in candidates:
        c = str(c or "").strip()
        if not c:
            continue
        if c.startswith("{") and c.endswith("}"):
            try:
                j = json.loads(c)
                if isinstance(j, dict):
                    for k in ("url", "URL", "api"):
                        if http.is_http(j.get(k)):
                            return j[k]
            except Exception:
                pass
        if http.is_http(c):
            return c
    return ""


def _real_from_query(qs):
    for k in ("url", "ext"):
        vals = qs.get(k) or []
        for v in vals:
            got = _from_ext_value(v)
            if got:
                return got
    return ""


def unwrap_live_url(raw):
    """Expand a TVBox ``proxy://do=live...`` entry into its real URL.

    TVBox writes either ``proxy://do=live&type=txt&ext=<base64-url>`` or a
    LAN relay like ``http://127.0.0.1:9978/proxy?do=live&url=<url>``.  The
    Flip has no TVBox proxy server, so use the embedded target directly.
    """
    raw = html.unescape(str(raw or "").strip())
    if not raw:
        return ""
    try:
        p = urlsplit(raw)
        if p.scheme.lower() == "proxy":
            body = p.netloc + (("?" + p.query) if p.query else "")
            qs = parse_qs(body, keep_blank_values=True)
            got = _real_from_query(qs)
            if got:
                return got
            return raw
        if (p.path.rstrip("/").lower().endswith("/proxy") or "do=live" in raw) and p.query:
            qs = parse_qs(p.query, keep_blank_values=True)
            do = (qs.get("do") or [""])[0].lower()
            if do == "live" or "url" in qs or "ext" in qs:
                got = _real_from_query(qs)
                if got:
                    return got
    except Exception:
        pass
    return raw


def _split_pipe_headers(raw):
    """Split ``http://.../x.m3u8|User-Agent=xx&Referer=yy`` into url+headers."""
    raw = str(raw or "").strip()
    if "|" not in raw:
        return raw, {}
    head, tail = raw.split("|", 1)
    headers = {}
    for pair in tail.replace(";", "&").split("&"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            if k.strip():
                headers[k.strip()] = v.strip()
    return head.strip(), headers


def _header_get(headers, *names):
    for k, v in (headers or {}).items():
        if str(k).lower() in names:
            return str(v or "")
    return ""


def _split_extinf_after_quotes(s):
    """Find the comma separating attributes from the display name."""
    inq = False
    for i, ch in enumerate(s):
        if ch == '"':
            inq = not inq
        elif ch == "," and not inq:
            return s[:i], s[i + 1:]
    return s, ""


# ---- parsers ---------------------------------------------------------------

def _add_channel(d, name, group, url, logo="", tvg_id="", epg="", label="", headers=None):
    name = (name or "").strip()
    group = (group or "未分组").strip() or "未分组"
    url = str(url or "").strip()
    if not name or not http.is_http(url):
        return
    key = (group, name)
    c = d.get(key)
    if c is None:
        if len(d) >= 20000:
            raise ValueError("直播列表过大（疑似网页/非 M3U、TXT 文本），已放弃解析")
        c = {"name": name, "group": group, "logo": logo or "", "tvg_id": tvg_id or "",
             "epg": epg or "", "lines": []}
        d[key] = c
    seen = {x.get("url") for x in c["lines"]}
    if url not in seen:
        c["lines"].append({"url": url, "label": (label or "").strip(),
                           "headers": dict(headers or {})})


def _parse_m3u(text, base, epg_template="", logo_template=""):
    d = OrderedDict()
    default_attrs = {}
    pending = {}
    extra_headers = {}
    pending_epg = ""
    for rawline in text.splitlines():
        line = rawline.strip().lstrip("\ufeff")
        if not line:
            continue
        if line.upper().startswith("#EXTM3U"):
            default_attrs = {m.group(1).lower(): html.unescape(m.group(2))
                             for m in _ATTR_RE.finditer(line[len("#EXTM3U"):])}
            continue
        if line.upper().startswith("#EXTINF:"):
            attr_text, name = _split_extinf_after_quotes(line[len("#EXTINF:"):])
            attrs = dict(default_attrs)
            attrs.update({m.group(1).lower(): html.unescape(m.group(2))
                          for m in _ATTR_RE.finditer(attr_text)})
            pending = attrs
            pending["_name"] = name.strip() or attrs.get("tvg-name", "").strip()
            pending["_group"] = attrs.get("group-title", attrs.get("group", "")).strip()
            pending["_logo"] = attrs.get("tvg-logo", attrs.get("logo", "")).strip()
            pending["_tvgid"] = attrs.get("tvg-id", "").strip()
            pending_epg = (attrs.get("x-tvg-url") or default_attrs.get("x-tvg-url") or
                           attrs.get("url-tvg") or default_attrs.get("url-tvg") or
                           attrs.get("tvg-url") or default_attrs.get("tvg-url") or epg_template or "")
            extra_headers = {}
            continue
        if line.upper().startswith("#EXTGRP:"):
            pending["_group"] = line.split(":", 1)[1].strip()
            continue
        if line.upper().startswith("#EXTVLCOPT:"):
            opt = line.split(":", 1)[1].strip()
            if "=" in opt:
                k, v = opt.split("=", 1)
                lk = k.strip().lower()
                if "agent" in lk or lk in ("ua",):
                    extra_headers["User-Agent"] = v.strip()
                elif "refer" in lk:
                    extra_headers["Referer"] = v.strip()
            continue
        if line.startswith("#"):
            continue
        if not pending:
            continue
        raww, pipeh = _split_pipe_headers(line)
        raww = html.unescape(raww)
        target = unwrap_live_url(urljoin(base or "", raww))
        target, inner_h = _split_pipe_headers(target)
        if not http.is_http(target):
            continue
        headers = {k: v for k, v in dict(extra_headers, **pipeh, **inner_h).items()
                   if str(k).lower() in _PIPE_KEYS}
        name = pending.get("_name") or pending.get("tvg-id") or "未命名频道"
        group = pending.get("_group") or "未分组"
        logo = pending.get("_logo") or ""
        if not logo and logo_template and name:
            logo = logo_template.replace("{name}", name).replace("{name:encode}", _q(name))
        epg = pending_epg
        # A single #EXTINF can be followed by several URL lines: they become
        # failover lines for the same channel.
        _add_channel(d, name, group, target, logo=logo, tvg_id=pending.get("_tvg-id", ""),
                     epg=epg, headers=headers)
    return list(d.values())


def _q(text):
    from urllib.parse import quote
    return quote(str(text or ""), safe="")


def _parse_txt(text, base, epg_template="", logo_template=""):
    d = OrderedDict()
    group = "未分组"
    for rawline in text.splitlines():
        line = rawline.strip().lstrip("\ufeff")
        if not line:
            continue
        if "#genre#" in line:
            group = line.split("#genre#", 1)[0].strip().strip(", \t") or "未分组"
            continue
        if line.startswith("#"):
            continue
        if "," not in line:
            continue
        name, rest = line.split(",", 1)
        name = name.strip()
        if not name or not rest.strip():
            continue
        for part in rest.split("#"):
            part = part.strip()
            if not part:
                continue
            target = part
            label = ""
            if "$" in target:
                maybe, tail = target.rsplit("$", 1)
                if maybe and tail:
                    target, label = maybe, tail
            raww, pipeh = _split_pipe_headers(target)
            target = unwrap_live_url(urljoin(base or "", html.unescape(raww)))
            target, inner_h = _split_pipe_headers(target)
            if not http.is_http(target):
                continue
            logo = ""
            if logo_template:
                logo = logo_template.replace("{name}", _q(name))
            headers = {k: v for k, v in dict(pipeh, **inner_h).items()
                       if str(k).lower() in _PIPE_KEYS}
            _add_channel(d, name, group, target, logo=logo, epg=epg_template or "",
                         label=label, headers=headers)
    return list(d.values())


def parse_live_text(text, base_url="", epg_template="", logo_template=""):
    """Parse M3U or TXT and return dict channels/groups in display order."""
    t = (text or "").lstrip("\ufeff").strip()
    if not t:
        raise ValueError("empty live playlist")
    head = t[:160].lower()
    if head.startswith(("<!doctype", "<html", "<head", "<body", "<?xml", "<script")):
        raise ValueError("这不是 M3U/TXT 直播列表（返回的是 HTML/XML 页面）")
    if "#EXTM3U" in t[:200].upper() or "#EXTINF" in t[:2000].upper():
        rows = _parse_m3u(t, base_url, epg_template, logo_template)
        fmt = "m3u"
    elif "#genre#" in t or "," in t:
        rows = _parse_txt(t, base_url, epg_template, logo_template)
        fmt = "txt"
    else:
        rows = _parse_m3u(t, base_url, epg_template, logo_template)
        fmt = "m3u"
    # Canonical display order: groups in first-seen order, then channels in
    # their original order.  Global numbers make the OSD/banner friendly.
    by_group = OrderedDict()
    for c in rows:
        by_group.setdefault(c.get("group") or "未分组", []).append(c)
    channels = []
    groups = []
    number = 0
    for g, arr in by_group.items():
        first = len(channels)
        for c in arr:
            number += 1
            ch = dict(c)
            ch["number"] = number
            ch["id"] = "c%04d" % number
            ch["group"] = g
            channels.append(ch)
        groups.append({"name": g, "count": len(arr), "first": first})
    if not channels:
        raise ValueError("直播源里没有可识别的 http(s) 频道")
    return {"channels": channels, "groups": groups, "format": fmt,
            "updated": int(time.time())}


# ---- source loading --------------------------------------------------------

def _headers_for(lv):
    h = {}
    for k in ("headers", "header"):
        v = lv.get(k)
        if isinstance(v, dict):
            for kk, vv in v.items():
                h[str(kk)] = str(vv)
    ua = _first_text(lv, "userAgent", "useragent", "ua")
    return h, ua


def _source_brief(lv, idx):
    return {"idx": idx, "name": lv.get("name") or ("直播源%d" % (idx + 1)),
            "group": lv.get("group") or "", "type": lv.get("type") or "",
            "has_epg": bool(lv.get("epg")), "url": unwrap_live_url(lv.get("url") or ""),
            "disabled": bool(lv.get("disabled")),
            "disabled_reason": lv.get("disabled_reason") or ""}
    # NOTE: url is expanded for the UI but not meant to be rendered directly.


def _usable(lv):
    return isinstance(lv, dict) and http.is_http(unwrap_live_url(lv.get("url") or ""))


def list_lives(store, include_disabled=False):
    out = []
    for i, lv in enumerate(store.lives()):
        if not _usable(lv):
            continue
        # Hide inline-only / type-3 SDK sources we cannot download.  Keep the
        # original index so get_live_source(idx) stays aligned.
        if lv.get("disabled") and not include_disabled:
            continue
        out.append(_source_brief(lv, i))
    return out


def disabled_count(store):
    return sum(1 for lv in store.lives()
               if _usable(lv) and lv.get("disabled"))


_DISK_CACHE_TTL = 1800.0


def _disk_cache_path(store):
    d = getattr(store, "data_dir", "")
    if not d:
        d = os.path.join(getattr(store, "app_dir", "."), "data")
    return os.path.join(d, "live_cache.json")


def _disk_put(store, idx, url, data):
    """Persist parsed channel lists so a new UI process (after mpv exits)
    can show the previous group immediately instead of re-downloading."""
    try:
        path = _disk_cache_path(store)
        with _CACHE_LOCK:
            entries = []
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    entries = [e for e in (raw.get("entries") or []) if isinstance(e, dict)]
            except Exception:
                pass
            entries = [e for e in entries
                       if not (e.get("idx") == int(idx) and e.get("url") == url)]
            entries.insert(0, {"idx": int(idx), "url": url, "at": time.time(),
                               "data": data})
            entries = entries[:3]
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "entries": entries}, f, ensure_ascii=False)
            os.replace(tmp, path)
    except Exception:
        pass


def _disk_get(store, idx, url):
    try:
        path = _disk_cache_path(store)
        with _CACHE_LOCK:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        if not isinstance(raw, dict):
            return None
        for e in raw.get("entries") or []:
            if (isinstance(e, dict) and e.get("idx") == int(idx) and
                    e.get("url") == url and
                    time.time() - float(e.get("at") or 0) < _DISK_CACHE_TTL):
                d = e.get("data")
                if isinstance(d, dict) and d.get("ok") and d.get("channels"):
                    return d
    except Exception:
        return None
    return None


def get_live_source(store, idx, force=False, timeout=14.0):
    """Fetch+parse one lives entry.  Returns {ok, source, groups, channels}."""
    try:
        idx = int(idx)
    except Exception:
        return {"ok": False, "error": "直播源编号无效", "channels": [], "groups": []}
    lives = store.lives()
    if idx < 0 or idx >= len(lives) or not isinstance(lives[idx], dict):
        return {"ok": False, "error": "直播源不存在", "channels": [], "groups": []}
    lv = lives[idx]
    url = unwrap_live_url(lv.get("url") or "")
    key = (idx, url)
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and not force and now - hit[0] < _CACHE_TTL:
            _disk_put(store, idx, url, hit[1])
            return hit[1]
    if not force:
        disk = _disk_get(store, idx, url)
        if disk:
            with _CACHE_LOCK:
                _CACHE[key] = (now, disk)
            return disk
    if not http.is_http(url):
        return {"ok": False, "error": "这条 lives 没有可下载的 http(s) 地址（可能是内嵌/特殊类型）",
                "channels": [], "groups": []}
    headers, ua = _headers_for(lv)
    try:
        r = http.get(url, timeout=timeout, ua=ua or http.UA, headers=headers or None,
                     max_bytes=2 * 1024 * 1024)
        data = parse_live_text(r.get("text") or "", r.get("url") or url,
                               epg_template=lv.get("epg") or "",
                               logo_template=lv.get("logo") or "")
    except Exception as e:
        return {"ok": False, "error": "直播源读取失败: %s" % str(e)[:140],
                "channels": [], "groups": []}
    data = dict(data)
    data["ok"] = True
    data["source"] = _source_brief(lv, idx)
    data["url"] = url
    with _CACHE_LOCK:
        _CACHE[key] = (now, data)
        if len(_CACHE) > 12:
            oldest = min(_CACHE, key=lambda k: _CACHE[k][0])
            _CACHE.pop(oldest, None)
    if not force:
        _disk_put(store, idx, url, data)
    return data


def clear_cache():
    with _CACHE_LOCK:
        _CACHE.clear()


def probe_all_lives(store, timeout=15.0, workers=10):
    """Fetch+parse every active lives entry and disable the failed ones.

    Safety: if *none* succeed, do not persist any disable flag (the network
    may simply be offline).  The UI reports that state and keeps everything.
    """
    snapshot = store.lives()
    indexes = [i for i, lv in enumerate(snapshot)
               if _usable(lv) and not lv.get("disabled")]
    if not indexes:
        return {"ok": False, "error": "没有可测速的直播源（可先恢复已停用的源）",
                "probed": [], "auto_disabled": [], "disabled_count": disabled_count(store)}

    def work(i):
        t0 = time.monotonic()
        r = get_live_source(store, i, force=True, timeout=timeout)
        name = (snapshot[i].get("name") or "直播源%d" % (i + 1)) if i < len(snapshot) else ""
        return {"idx": i, "name": name, "ok": bool(r.get("ok")),
                "elapsed": round(time.monotonic() - t0, 2),
                "channels": len(r.get("channels") or []),
                "groups": len(r.get("groups") or []),
                "error": "" if r.get("ok") else (r.get("error") or "无法读取频道")}

    results = {}
    nworkers = max(1, min(int(workers), len(indexes)))
    with ThreadPoolExecutor(max_workers=nworkers) as pool:
        futs = {pool.submit(work, i): i for i in indexes}
        for fut in as_completed(futs):
            i = futs[fut]
            try:
                r = fut.result()
            except Exception as e:
                r = {"idx": i, "name": (snapshot[i].get("name") or "直播源%d" % (i + 1)),
                     "ok": False, "elapsed": 0, "channels": 0, "groups": 0,
                     "error": ("内部错误: %s" % str(e)[:130])}
            results[i] = r
    probed = [results[i] for i in indexes if i in results]
    good = sum(1 for r in probed if r.get("ok"))
    all_failed = bool(probed) and good == 0
    auto_disabled = []
    if good > 0:
        cur = store.lives()
        changed = False
        stamp = int(time.time())
        for r in probed:
            i = r["idx"]
            if r["ok"] or i < 0 or i >= len(cur) or not isinstance(cur[i], dict):
                continue
            if cur[i].get("disabled"):
                continue
            cur[i]["disabled"] = True
            cur[i]["disabled_reason"] = ("测速失败: " + (r.get("error") or "无法读取频道"))[:180]
            cur[i]["disabled_at"] = stamp
            r["disabled"] = True
            auto_disabled.append({"idx": i, "name": r.get("name") or "",
                                  "error": r.get("error") or ""})
            changed = True
        if changed:
            store.save_lives(cur)
    return {"ok": True, "probed": probed, "auto_disabled": auto_disabled,
            "all_failed": all_failed, "good_count": good, "total": len(probed),
            "disabled_count": disabled_count(store),
            "at": int(time.time())}


def enable_disabled_lives(store):
    """User-triggered recovery: clear automatic-disable flags on all lives."""
    cur = store.lives()
    n = 0
    for lv in cur:
        if isinstance(lv, dict) and lv.get("disabled"):
            lv.pop("disabled", None)
            lv.pop("disabled_reason", None)
            lv.pop("disabled_at", None)
            n += 1
    if n:
        store.save_lives(cur)
    return {"ok": True, "restored": n}


def epg_url_for(template, name, date_text=""):
    if not template:
        return ""
    t = str(template).split(",", 1)[0].strip()
    from urllib.parse import quote
    return t.replace("{name}", quote(str(name or ""), safe="")).replace("{date}", str(date_text or ""))


def parse_epg_text(text):
    """Best-effort parse for 112114-style JSON or XMLTV.

    Returns [{title,start,end}] with Unix seconds.  Unknown formats -> [].
    """
    t = (text or "").lstrip("\ufeff").strip()
    if not t:
        return []
    if t.startswith("{"):
        try:
            j = json.loads(t)
            rows = j.get("epg_data") or j.get("data") or []
            if isinstance(rows, dict):
                rows = list(rows.values())
            out = []
            date = str(j.get("date") or "")
            for r in rows:
                if not isinstance(r, dict):
                    continue
                title = str(r.get("title") or r.get("name") or "").strip()
                a = str(r.get("start") or r.get("startTime") or "")
                b = str(r.get("end") or r.get("endTime") or "")
                st = _parse_hm(date, a, is_end=False)
                en = _parse_hm(date, b, is_end=True)
                if title and st and en and en > st:
                    out.append({"title": title, "start": st, "end": en})
            return out
        except Exception:
            return []
    if "<tv" in t[:500]:
        try:
            import xml.etree.ElementTree as ET
            root = ET.fromstring(t)
            out = []
            for p in root.iter("programme"):
                title = p.findtext("title") or ""
                a = _parse_xml_time(p.attrib.get("start"))
                b = _parse_xml_time(p.attrib.get("stop"))
                if title and a and b and b > a:
                    out.append({"title": title.strip(), "start": a, "end": b})
            return out
        except Exception:
            return []
    return []


def _parse_hm(date, hhmm, is_end=False):
    try:
        from datetime import datetime
        s = str(hhmm).strip()
        if s == "24:00":
            from datetime import datetime as dt, timedelta
            d = dt.strptime(date, "%Y-%m-%d") + timedelta(days=1)
            return int(d.timestamp())
        if not date:
            return 0
        return int(datetime.strptime(date + " " + s, "%Y-%m-%d %H:%M").timestamp())
    except Exception:
        return 0


def _parse_xml_time(s):
    try:
        from datetime import datetime, timezone
        s = str(s or "").strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        if " " in s:
            s = s.replace(" ", "T", 1)
            if len(s) >= 19 and (s[19:20] not in "+-" and s[19:] != ""):
                pass
            # '20261222200000 +0800' style
            parts = s.split(" ")
            if len(parts) == 2 and len(parts[0]) == 14:
                d, tz = parts
                return int(datetime.strptime(d + tz, "%Y%m%d%H%M%S%z").timestamp())
        try:
            return int(datetime.fromisoformat(s).timestamp())
        except Exception:
            pass
        for fmt in ("%Y%m%d%H%M%S %z", "%Y%m%d%H%M%S%z", "%Y%m%d%H%M%S"):
            try:
                return int(datetime.strptime(s, fmt).timestamp())
            except Exception:
                pass
        return 0
    except Exception:
        return 0


def get_epg(store, idx, cid="", timeout=8.0):
    """Fetch programme info for one channel if its lives.epg template exists."""
    try:
        idx = int(idx)
        lv = store.lives()[idx]
    except Exception:
        return {"ok": False, "error": "直播源不存在", "programs": []}
    src = get_live_source(store, idx)
    if not src.get("ok"):
        return {"ok": False, "error": src.get("error") or "无法读取直播源", "programs": []}
    ch = None
    for c in src.get("channels") or []:
        if str(c.get("id")) == str(cid):
            ch = c
            break
    if not ch:
        return {"ok": False, "error": "频道不存在", "programs": []}
    tpl = ch.get("epg") or lv.get("epg") or ""
    if not tpl:
        return {"ok": False, "error": "这个频道没有配置节目单", "programs": []}
    # providers expect local calendar date, usually as yyyy-MM-dd
    date = time.strftime("%Y-%m-%d", time.localtime())
    url = epg_url_for(tpl, ch.get("name") or "", date)
    try:
        r = http.get(url, timeout=timeout, ua=http.UA)
        rows = parse_epg_text(r.get("text") or "")
    except Exception as e:
        return {"ok": False, "error": "节目单读取失败: %s" % str(e)[:110], "programs": []}
    now = int(time.time())
    for p in rows:
        p["playing"] = bool(p["start"] <= now < p["end"])
    return {"ok": bool(rows), "programs": rows[:80], "error": "" if rows else "节目单为空或格式不支持"}


# ---- playback helpers -----------------------------------------------------

def choose_line(ch):
    """Prefer an obvious media line; fall back to the first one."""
    lines = ch.get("lines") or []
    for line in lines:
        p = unquote(urlsplit(str(line.get("url") or "")).path).lower()
        if p.endswith((".m3u8", ".m3u", ".flv", ".mp4", ".ts")):
            return line
    return lines[0] if lines else {}


def build_play_spec(store, idx, cid, route=""):
    """Return a play.spec-shaped dict for a live channel selection."""
    data = get_live_source(store, idx)
    if not data.get("ok"):
        return None, data.get("error") or "直播源读取失败"
    chosen = None
    for c in data.get("channels") or []:
        if str(c.get("id")) == str(cid):
            chosen = c
            break
    if not chosen:
        return None, "频道不存在"
    channels = []
    chosen_idx = -1
    for c in data.get("channels") or []:
        ln = choose_line(c)
        u = str((ln or {}).get("url") or "").strip()
        if not u:
            continue
        if c is chosen:
            chosen_idx = len(channels)
        channels.append({"id": c.get("id"), "name": c.get("name") or "频道",
                         "group": c.get("group") or "未分组", "number": c.get("number") or 0,
                         "url": u})
    if chosen_idx < 0:
        return None, "这个频道没有可播放地址"
    src = data.get("source") or {}
    title = chosen.get("name") or "电视直播"
    spec = {"kind": "live", "episodes": channels, "ep_idx": chosen_idx,
            "channel_idx": chosen_idx, "channels": channels,
            "title": title, "name": title, "ep_name": "",
            "source_idx": int(idx), "source_name": src.get("name") or "",
            "source_api": data.get("url") or "", "resume": 0, "created": int(time.time()),
            "route": route}
    return spec, ""
