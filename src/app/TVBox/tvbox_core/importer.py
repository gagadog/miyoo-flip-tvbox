# -*- coding: utf-8 -*-
"""Fetch and import TVBox single-repo configs and multi-repo subscriptions."""
import hashlib
import time
from urllib.parse import urlsplit

from . import config_parser as cp
from . import http
from .config_parser import MODE_LABELS


def _sub_id(url):
    return "sub_" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]


def _host(url):
    try:
        return urlsplit(url).netloc or url
    except Exception:
        return url


def import_subscription(store, raw_url, timeout=25, label="", max_depth=2,
                        fetcher=None):
    """Fetch *raw_url* (TVBox config / multi-repo / ``url;pk;key``) and import.

    Returns a report dict.  Never raises for a network/config failure; the
    failure is recorded on the subscription instead so the UI can show it.
    """
    raw_url = (raw_url or "").strip()
    base_url, key = cp.subscription_url_parts(raw_url)
    base_url = base_url.strip()
    if not http.is_http(base_url):
        return {"ok": False, "error": "地址必须以 http:// 或 https:// 开头"}
    fetcher = fetcher or (lambda u, t, k: http.get(u, timeout=t, ua="okhttp/4.12.0"))
    visited = set()
    reports = []
    sources = []
    lives = []

    def walk(url, depth, entry_name):
        if depth > max_depth or url in visited:
            return
        visited.add(url)
        try:
            r = fetcher(url, timeout, key if depth == 0 else "")
            text = r.get("text") if isinstance(r, dict) else r
            payload = cp.parse_payload(text, url, config_key=(key if depth == 0 else ""))
        except Exception as e:
            reports.append({"url": url, "name": entry_name or _host(url),
                            "ok": False, "depth": depth,
                            "error": str(e)[:140], "sites": 0})
            return
        # A multi-repo node may also have its own sites; process both.
        if payload.get("kind") == "multi":
            reports.append({"url": url, "name": entry_name or _host(url),
                            "ok": True, "kind": "multi", "depth": depth,
                            "children": len(payload.get("urls") or []),
                            "sites": 0, "error": ""})
            for e in payload.get("urls") or []:
                walk(e.get("url") or "", depth + 1, e.get("name") or e.get("url", ""))
            return
        sites = payload.get("sites") or []
        good = bad = 0
        for site in sites:
            s = cp.classify_site(site, url,
                                 origin="tvbox:" + (entry_name or _host(url)))
            if not s:
                continue
            if s["mode"] == "maccms":
                good += 1
            else:
                bad += 1
            sources.append(s)
        for lv in payload.get("lives") or []:
            if isinstance(lv, dict) and lv.get("url"):
                lv = dict(lv)
                if lv["url"].startswith(("./", "../", "/")):
                    lv["url"] = http.join_relative(lv["url"], url)
                lv["_origin"] = url
                lives.append(lv)
        reports.append({"url": url, "name": entry_name or _host(url),
                        "ok": True, "kind": "config", "depth": depth,
                        "sites": len(sites), "supported": good,
                        "unsupported": bad, "error": ""})

    walk(base_url, 0, label)

    # Count supported/unsupported from what we actually collected.
    supported = sum(1 for s in sources if s.get("mode") == "maccms")
    unsupported = len(sources) - supported
    subs = store.subscriptions()
    sid = _sub_id(base_url)
    summary = {"ok": bool(sources) or any(r.get("kind") == "multi" and r.get("ok") for r in reports),
               "id": sid, "url": base_url, "reports": reports,
               "total_sites": len(sources), "supported": supported,
               "unsupported": unsupported, "lives": len(lives)}
    if any(r.get("ok") for r in reports) and not any(r.get("error") for r in reports if r.get("depth") == 0):
        pass
    if sources:
        res = store.upsert_sources(sources, sub_id=sid)
        summary.update(res)
    summary["errors"] = [r for r in reports if not r.get("ok")]

    # Persist subscription, even if it failed, so the user can retry.
    old = None
    for s in subs:
        if s.get("url") == base_url:
            old = s
            break
    rec = old or {"id": sid, "created": int(time.time())}
    rec.update({"url": base_url, "name": label or rec.get("name") or _host(base_url),
                "updated": int(time.time()), "last_report": summary,
                "supported": supported, "unsupported": unsupported,
                "site_count": len(sources), "ok": bool(summary.get("ok")),
                "error": summary["errors"][0].get("error", "") if summary["errors"] else ""})
    if summary.get("duplicate_ids") is not None:
        # 便于切换订阅时带上「与内置源同 API」的源
        rec["duplicate_ids"] = list(summary.get("duplicate_ids") or [])
    if key:
        rec["key"] = key
    if rec not in subs:
        subs = [s for s in subs if s.get("url") != base_url] + [rec]
    else:
        subs = [rec if s.get("url") == base_url else s for s in subs]
    store.save_subscriptions(subs)
    if lives:
        _merge_lives(store, lives)
    summary["id"] = rec["id"]
    return summary


def _merge_lives(store, lives):
    path = store._path("lives.json")
    old = []
    try:
        import json
        with open(path, "r", encoding="utf-8") as fh:
            old = json.load(fh)
    except Exception:
        pass
    seen = {(x.get("name"), x.get("url")) for x in old if isinstance(x, dict)}
    for l in lives:
        k = (l.get("name"), l.get("url"))
        if k not in seen:
            old.append(l)
            seen.add(k)
    try:
        store._save(path, old)
    except Exception:
        pass


def remove_subscription(store, sid):
    subs = [s for s in store.subscriptions() if s.get("id") != sid]
    store.save_subscriptions(subs)
    store.remove_subscription_sources(sid)
    return {"ok": True}


def refresh_subscription(store, sid, timeout=25):
    for s in store.subscriptions():
        if s.get("id") == sid:
            u = s.get("url", "")
            if s.get("key"):
                u = u + ";pk;" + s.get("key")
            return import_subscription(store, u, timeout=timeout,
                                       label=s.get("name", ""))
    return {"ok": False, "error": "subscription not found"}
