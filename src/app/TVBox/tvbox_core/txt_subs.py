# -*- coding: utf-8 -*-
"""订阅.txt：在 SD 卡上直接编辑的 TVBox 订阅清单。

一行一条，格式：``显示名称|地址``（也可以只写地址）。空行和 # 开头为注释。
地址可以是 TVBox 单仓 JSON、多仓（urls/storeHouse）、带 ;pk;密码 的订阅。
在 App 的「设置」里可以重新读取，并一键“切换到这套源”。
"""
import os
import time
from urllib.parse import urlsplit

from .http import is_http
from .importer import import_subscription
from .config_parser import subscription_url_parts


TXT_NAMES = ("订阅.txt", "subscriptions.txt")
TEMPLATE = """# TVBox 订阅地址 —— 直接用记事本/文本编辑器改这个文件
#
# 一行一条，格式： 名称|地址     （也可以只写地址）
# 空行和 # 开头的行会被忽略。
# 地址可以是：
#   * TVBox 单仓 JSON 配置
#   * TVBox 多仓（含 urls 或 storeHouse）
#   * 带 pk 密码的地址：  地址;pk;密码
#   * 直接写 MacCMS 的 api.php/provide/vod 地址（会作为单源导入）
#
# 改完保存，在 App 里「设置 → 订阅.txt」点「重新读取」；
# 每个地址旁有「切换」按钮：切到它会启用这套订阅里的可用源，
# 其它订阅源/内置源先停用。想切回内置的 9 个 MacCMS 源，
# 在「设置」里点「切回内置源」即可。
#
# 示例（复制一行、删掉行首的 # 并换成你的地址）：
# 我的多仓|https://example.com/tvbox.json
# 备用订阅|https://example.org/api/tvbox.json;pk;你的密码
# 一个 MacCMS 接口|https://www.example.com/api.php/provide/vod/
"""


def txt_path(app_dir):
    for n in TXT_NAMES:
        p = os.path.join(app_dir, n)
        if os.path.exists(p):
            return p
    return os.path.join(app_dir, TXT_NAMES[0])


def ensure_txt(app_dir):
    p = txt_path(app_dir)
    if not os.path.exists(p):
        try:
            with open(p, "w", encoding="utf-8") as f:
                f.write(TEMPLATE)
        except Exception:
            pass
    return p


def _decode(raw):
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "ignore")


def parse_txt(app_dir):
    """Return [{idx,name,url,line}] from the text file."""
    p = ensure_txt(app_dir)
    try:
        with open(p, "rb") as f:
            text = _decode(f.read())
    except Exception:
        return []
    out, seen = [], set()
    for no, line in enumerate(text.splitlines(), 1):
        s = line.strip().strip("\ufeff").strip()
        if not s or s.startswith("#"):
            continue
        name, url = "", s
        if "|" in s:
            name, url = s.split("|", 1)
        elif "\t" in s:
            name, url = s.split("\t", 1)
        elif "=" in s and s.find("=") < s.find("http"):
            name, url = s.split("=", 1)
        name = name.strip().strip("\"").strip("'")
        url = url.strip().strip("\"").strip("'")
        base, key = subscription_url_parts(url)
        if not is_http(base):
            continue
        base = base.strip()
        if base in seen:
            continue
        seen.add(base)
        host = urlsplit(base).netloc or base
        out.append({"idx": len(out), "name": name or host or "订阅",
                    "url": base, "key": key, "line": no})
    return out


def _find_sub(store, base_url):
    for s in store.subscriptions():
        if s.get("url") == base_url:
            return s
    return None


def list_txt(store):
    """List entries joined with import state for the UI."""
    items = []
    active = str(store.settings.get("active_sub") or "")
    for e in parse_txt(store.app_dir):
        sub = _find_sub(store, e["url"])
        item = dict(e)
        item["imported"] = bool(sub)
        item["sub_id"] = sub.get("id") if sub else ""
        item["active"] = bool(sub and active == sub.get("id"))
        item["ok"] = bool(sub and sub.get("ok"))
        item["supported"] = int(sub.get("supported") or 0) if sub else 0
        item["unsupported"] = int(sub.get("unsupported") or 0) if sub else 0
        item["site_count"] = int(sub.get("site_count") or 0) if sub else 0
        item["error"] = str(sub.get("error") or "")[:120] if sub else ""
        item["updated"] = sub.get("updated", 0) if sub else 0
        items.append(item)
    return {"path": txt_path(store.app_dir), "items": items,
            "active_sub": active}


def activate_sub(store, sub_id):
    """Make one subscription the active profile.

    Every source of this subscription (and any built-in whose API was a
    duplicate of one of its MacCMS sources) is enabled.  All other sources are
    disabled so switching feels like TVBox changing its subscription.  The
    user can still manually re-enable individual sources in 设置.
    """
    subs = store.subscriptions()
    sub = None
    for s in subs:
        if s.get("id") == sub_id:
            sub = s
            break
    if not sub:
        return {"ok": False, "error": "没有这个订阅"}
    ids = set()
    for s in store.sources():
        if s.get("sub_id") == sub_id and s.get("supported", False):
            ids.add(s.get("id"))
    for d in sub.get("duplicate_ids") or []:
        ids.add(d)
    sources = store.sources()
    n = 0
    for s in sources:
        if s.get("mode") == "maccms" and s.get("supported") is not False:
            s["enabled"] = s.get("id") in ids
            if s["enabled"]:
                n += 1
        else:
            s["enabled"] = False
    store.save_sources(sources)
    store.save_settings({"active_sub": sub_id})
    return {"ok": True, "sub_id": sub_id, "enabled": n,
            "name": sub.get("name", ""),
            "supported": sub.get("supported", 0),
            "unsupported": sub.get("unsupported", 0)}


def activate_builtin(store):
    """Disable subscription sources and re-enable the built-in MacCMS ones."""
    sources = store.sources()
    n = 0
    for s in sources:
        if not s.get("sub_id") and s.get("mode") == "maccms" and s.get("supported") is not False:
            s["enabled"] = True
            n += 1
        else:
            s["enabled"] = False
    store.save_sources(sources)
    store.save_settings({"active_sub": ""})
    return {"ok": True, "enabled": n}


def switch_txt(store, idx, force=False):
    """Import (if needed) then activate the txt entry with index *idx*."""
    e = None
    for x in parse_txt(store.app_dir):
        if int(x["idx"]) == int(idx):
            e = x
            break
    if not e:
        return {"ok": False, "error": "订阅.txt 里没有这一条"}
    sub = _find_sub(store, e["url"])
    report = None
    if not sub or force or not sub.get("ok"):
        report = import_subscription(store, e["url"], timeout=25, label=e["name"])
        sub = _find_sub(store, e["url"])
    if not sub:
        return {"ok": False, "error": "导入失败", "report": report}
    supported = int(sub.get("supported") or 0)
    if supported <= 0:
        return {"ok": False, "imported": True,
                "error": "这个订阅里没有可直连的 MacCMS 源（%d 个 Spider 源已保存、待适配），没有切换当前源。"
                         % int(sub.get("unsupported") or 0),
                "report": report, "sub_id": sub.get("id")}
    res = activate_sub(store, sub.get("id"))
    res["report"] = report
    res["txt"] = e
    return res


def import_txt_direct(store, raw_url, label=""):
    """Fallback for a line that is a raw MacCMS API rather than a config."""
    from .config_parser import classify_site
    s = classify_site({"key": label, "name": label or "订阅 MacCMS 源",
                       "api": raw_url, "type": 1, "searchable": 1}, "", "txt")
    if not s or s.get("mode") != "maccms":
        return None
    store.upsert_sources([s])
    return s
