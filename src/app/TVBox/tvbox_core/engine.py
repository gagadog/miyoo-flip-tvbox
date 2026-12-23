# -*- coding: utf-8 -*-
"""Aggregation engine: concurrent MacCMS calls, caches, source status."""
import threading
import time

from . import maccms
from .config_parser import MODE_LABELS
from .http import FetchError


class Engine(object):
    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._cache = {}
        self._probe = {}

    # ---- utilities ----------------------------------------------------
    def settings(self):
        return self.store.settings

    def timeout_for(self, src, keyword=False):
        st = self.store.settings
        base = float(st.get("timeout") or 8)
        hint = float(src.get("timeout") or 0)
        if st.get("fast_mode", True):
            t = max(3.0, min(base, hint or base))
            return min(t, 6.0) if keyword else min(t, 8.0)
        return max(base, hint)

    def _cache_get(self, key, ttl):
        with self._lock:
            v = self._cache.get(key)
            if v and time.time() - v[0] < ttl:
                return v[1]
        return None

    def _cache_set(self, key, val):
        with self._lock:
            self._cache[key] = (time.time(), val)
            if len(self._cache) > 300:
                # prune old insertion-ish
                for k in list(self._cache.keys())[:80]:
                    self._cache.pop(k, None)

    def _record_probe(self, sid, name, ok, elapsed=0.0, error="", count=0):
        with self._lock:
            self._probe[sid] = {"ok": bool(ok), "elapsed": round(float(elapsed or 0), 2),
                                "error": error, "count": int(count),
                                "ts": time.time(), "name": name}

    @staticmethod
    def _err(e):
        return maccms.describe_error(e)

    def _parallel(self, jobs, deadline, workers=4):
        """Run [{key, fn}] in daemon threads, collecting what finishes in time."""
        results = {}
        lock = threading.RLock()
        sem = threading.Semaphore(max(1, int(workers)))
        threads = []

        def wrap(key, fn):
            with sem:
                try:
                    val = (True, fn())
                except BaseException as e:  # noqa: BLE001 - report all failures
                    val = (False, e)
            with lock:
                results[key] = val

        for j in jobs:
            t = threading.Thread(target=wrap, args=(j["key"], j["fn"]), daemon=True)
            t.start()
            threads.append(t)
        end = time.time() + max(0.5, deadline)
        while time.time() < end:
            with lock:
                if len(results) >= len(jobs):
                    break
            time.sleep(0.03)
        with lock:
            return dict(results)

    # ---- class lists --------------------------------------------------
    def classes(self, src, force=False):
        sid = src["id"]
        if not force:
            v = self._cache_get(("classes", sid), 600)
            if v is not None:
                return v
        try:
            classes, elapsed = maccms.get_classes(src, timeout=self.timeout_for(src))
            v = {"ok": True, "classes": classes, "elapsed": round(elapsed or 0, 2),
                 "error": ""}
            self._cache_set(("classes", sid), v)
            self._record_probe(sid, src.get("name", ""), True,
                               elapsed or 0, count=len(classes))
            return v
        except Exception as e:
            err = self._err(e)
            self._record_probe(sid, src.get("name", ""), False, 0, err)
            return {"ok": False, "classes": [], "elapsed": 0, "error": err}

    def get_classes(self, sid, force=False):
        src = self.store.source(sid)
        if not src:
            return {"ok": False, "classes": [], "elapsed": 0, "error": "unknown source"}
        if src.get("mode") != "maccms" or src.get("supported") is False:
            return {"ok": False, "classes": [], "elapsed": 0,
                    "error": "此源不是 MacCMS 接口，当前无法读取分类"}
        return self.classes(src, force=force)

    def merged_classes(self, deadline=9.0):
        srcs = [s for s in self.store.active_sources() if s.get("searchable", True)]
        jobs = []
        for s in srcs:
            jobs.append({"key": s["id"],
                         "fn": (lambda s=s: self.classes(s))})
        res = self._parallel(jobs, deadline=deadline,
                             workers=min(6, max(2, len(srcs))))
        by_name = {}
        errors = []
        for s in srcs:
            r = res.get(s["id"])
            if not r or not r[0]:
                errors.append({"sid": s["id"], "name": s.get("name", ""),
                               "error": self._err(r[1]) if r else "timeout"})
                continue
            d = r[1]
            if not d.get("ok"):
                errors.append({"sid": s["id"], "name": s.get("name", ""),
                               "error": d.get("error", "failed")})
                continue
            for c in d.get("classes") or []:
                nm = (c.get("type_name") or "").strip()
                if not nm:
                    continue
                ent = by_name.setdefault(nm, {"name": nm, "sources": []})
                ent["sources"].append({"sid": s["id"], "type_id": c.get("type_id"),
                                       "type_pid": c.get("type_pid")})
        groups = sorted(by_name.values(),
                        key=lambda x: (-len(x["sources"]), x["name"]))
        return {"groups": groups, "errors": errors,
                "sources": len(srcs), "updated": int(time.time())}

    # ---- list pages ---------------------------------------------------
    def page(self, sid, type_id, page=1, keyword=None):
        src = self.store.source(sid)
        if not src:
            return {"ok": False, "error": "unknown source", "items": []}
        if src.get("mode") != "maccms" or src.get("supported") is False:
            return {"ok": False, "error": "这个 TVBox 源不是 MacCMS 接口", "items": []}
        key = ("page", sid, type_id, int(page), keyword or "")
        v = self._cache_get(key, 45 if keyword else 90)
        if v is not None:
            return v
        try:
            out = maccms.get_page(src, sid, type_id=type_id, page=page,
                                  keyword=keyword,
                                  timeout=self.timeout_for(src, bool(keyword)))
            out["ok"] = True
            self._record_probe(sid, src.get("name", ""), True,
                               out.get("elapsed", 0), count=len(out.get("items") or []))
            self._cache_set(key, out)
            return out
        except Exception as e:
            err = self._err(e)
            self._record_probe(sid, src.get("name", ""), False, 0, err)
            return {"ok": False, "error": err, "items": [], "sid": sid}

    def merged_page(self, class_name, page=1, deadline=10.0):
        """Fetch the same category name from every source that publishes it."""
        mc = self.merged_classes(deadline=deadline)
        target = []
        for g in mc["groups"]:
            if g["name"] == class_name:
                target = g["sources"]
                break
        if not target:
            return {"ok": False, "error": "没有这个分类", "items": [], "statuses": []}
        jobs = []
        for t in target:
            s = self.store.source(t["sid"])
            if not s:
                continue
            jobs.append({"key": s["id"],
                         "fn": (lambda s=s, t=t, p=page: self.page(s["id"], t["type_id"], p))})
        res = self._parallel(jobs, deadline=deadline, workers=min(6, max(2, len(jobs))))
        items, statuses = [], []
        for t in target:
            s = self.store.source(t["sid"])
            if not s:
                continue
            r = res.get(s["id"])
            if not r:
                statuses.append({"sid": s["id"], "name": s["name"], "ok": False,
                                 "error": "timeout", "count": 0})
                continue
            if r[0] and isinstance(r[1], dict) and r[1].get("ok"):
                d = r[1]
                items.extend(d.get("items") or [])
                statuses.append({"sid": s["id"], "name": s["name"], "ok": True,
                                 "error": "", "count": len(d.get("items") or []),
                                 "total": d.get("total"), "page": d.get("page")})
            else:
                err = r[1].get("error") if r[0] and isinstance(r[1], dict) else (
                    self._err(r[1]) if r else "timeout")
                statuses.append({"sid": s["id"], "name": s["name"], "ok": False,
                                 "error": err, "count": 0})
        # deterministic source order: 360 first then others
        order = {s["id"]: i for i, s in enumerate(self.store.active_sources())}
        items.sort(key=lambda v: (order.get(v.get("sid"), 999), v.get("name", "")))
        return {"ok": True, "class_name": class_name, "items": items,
                "statuses": statuses, "page": page,
                "has_next": any(s.get("ok") for s in statuses)}

    # ---- search -------------------------------------------------------
    def search(self, q, page=1, sids=None, deadline=9.0):
        q = (q or "").strip()
        if not q:
            return {"ok": False, "error": "empty query", "items": [], "statuses": []}
        srcs = [s for s in self.store.active_sources()
                if s.get("searchable", True) and s["mode"] == "maccms"]
        if sids:
            w = set(sids)
            srcs = [s for s in srcs if s["id"] in w]
        key = ("search", q.lower(), int(page), tuple(sorted(s["id"] for s in srcs)))
        v = self._cache_get(key, 60)
        if v is not None:
            return v
        jobs = []
        for s in srcs:
            jobs.append({"key": s["id"],
                         "fn": (lambda s=s: self.page(s["id"], None, page, keyword=q))})
        res = self._parallel(jobs, deadline=deadline,
                             workers=min(int(self.store.settings.get("search_workers") or 4),
                                         max(1, len(jobs))))
        items, statuses = [], []
        for s in srcs:
            r = res.get(s["id"])
            if not r:
                statuses.append({"sid": s["id"], "name": s["name"], "ok": False,
                                 "error": "timeout", "count": 0})
                continue
            if r[0] and isinstance(r[1], dict) and r[1].get("ok"):
                d = r[1]
                items.extend(d.get("items") or [])
                statuses.append({"sid": s["id"], "name": s["name"], "ok": True,
                                 "error": "", "count": len(d.get("items") or []),
                                 "total": d.get("total")})
            else:
                err = r[1].get("error") if r[0] and isinstance(r[1], dict) else (
                    self._err(r[1]) if r else "timeout")
                statuses.append({"sid": s["id"], "name": s["name"], "ok": False,
                                 "error": err, "count": 0})
        # dedupe exact same source/id only; keep cross-source alternatives
        seen, uniq = set(), []
        for it in items:
            k = (it.get("sid"), it.get("id"))
            if k in seen:
                continue
            seen.add(k)
            uniq.append(it)
        out = {"ok": True, "q": q, "page": int(page), "items": uniq,
               "statuses": statuses, "has_next": bool(uniq)}
        self._cache_set(key, out)
        return out

    # ---- detail -------------------------------------------------------
    def detail(self, sid, vid, force=False):
        src = self.store.source(sid)
        if not src:
            return {"ok": False, "error": "unknown source"}
        key = ("detail", sid, str(vid))
        if not force:
            v = self._cache_get(key, 300)
            if v is not None:
                return v
        try:
            v = maccms.get_detail(src, sid, vid,
                                  timeout=self.timeout_for(src))
            out = {"ok": True, "vod": v}
            self._cache_set(key, out)
            return out
        except Exception as e:
            return {"ok": False, "error": self._err(e)}

    # ---- latest / home ------------------------------------------------
    def latest(self, sid=None, page=1, deadline=8.0):
        srcs = self.store.active_sources()
        if sid:
            srcs = [s for s in srcs if s["id"] == sid]
        else:
            # first three fastest builtin sources for a home page row
            pref = ["b_360", "b_ying", "b_guangsu", "b_ffzy"]
            srcs = sorted(srcs, key=lambda s: (pref.index(s["id"]) if s["id"] in pref else 99,
                                               s.get("timeout", 0)))[:3]
        jobs = []
        for s in srcs:
            jobs.append({"key": s["id"],
                         "fn": (lambda s=s: self.page(s["id"], None, page, keyword=None))})
        # page() with keyword=None & type_id=None needs get_page no-t path.
        res = self._parallel(jobs, deadline=deadline, workers=3)
        items, statuses = [], []
        for s in srcs:
            r = res.get(s["id"])
            if r and r[0] and isinstance(r[1], dict) and r[1].get("ok"):
                d = r[1]
                items.extend(d.get("items") or [])
                statuses.append({"sid": s["id"], "name": s["name"], "ok": True,
                                 "count": len(d.get("items") or []), "error": ""})
            else:
                err = r[1].get("error") if r and r[0] and isinstance(r[1], dict) else (
                    self._err(r[1]) if r else "timeout")
                statuses.append({"sid": s["id"], "name": s["name"], "ok": False,
                                 "count": 0, "error": err})
        return {"ok": True, "items": items, "statuses": statuses, "page": page}

    # ---- probe --------------------------------------------------------
    def probe_all(self, force=True):
        srcs = self.store.active_sources()
        jobs = [{"key": s["id"], "fn": (lambda s=s: self.classes(s, force=force))}
                for s in srcs]
        # Old behaviour cut everything that had not returned within 12s and
        # called it a failure.  That was fine for a display-only test but NOT
        # safe now that failures are auto-disabled: a slow-but-valid source
        # must not be mistaken for a dead one.  Give enough rounds to finish
        # all enabled sources (60s-ish for ~50 sources; at most 120s), and
        # mark any still-missing result "incomplete" instead of disabling it.
        workers = min(16, max(2, len(srcs)))
        rounds = (len(srcs) + workers - 1) // workers
        deadline = float(min(120.0, max(20.0, rounds * 10.0)))
        res = self._parallel(jobs, deadline=deadline, workers=workers)
        out = []
        for s in srcs:
            r = res.get(s["id"])
            if r and r[0] and r[1].get("ok"):
                out.append({"sid": s["id"], "name": s["name"], "ok": True,
                            "elapsed": r[1].get("elapsed", 0),
                            "classes": len(r[1].get("classes") or []), "error": ""})
            else:
                if r is None:
                    out.append({"sid": s["id"], "name": s["name"], "ok": False,
                                "elapsed": 0, "classes": 0, "incomplete": True,
                                "error": "未在测速时限内完成（未自动停用）"})
                    continue
                e = r[1].get("error") if r and r[0] else self._err(r[1])
                out.append({"sid": s["id"], "name": s["name"], "ok": False,
                            "elapsed": 0, "classes": 0, "error": e})
        good = [x for x in out if x.get("ok")]
        failed = [x for x in out if not x.get("ok") and not x.get("incomplete")]
        incomplete = [x for x in out if x.get("incomplete")]
        auto_disabled = []
        # Never disable everything just because the network is temporarily
        # offline.  Only prune when at least one enabled source responded.
        if failed and good:
            changed = self.store.disable_sources([x["sid"] for x in failed])
            for x in failed:
                x["disabled"] = True
                auto_disabled.append({"sid": x["sid"], "name": x["name"],
                                      "error": x.get("error") or ""})
        return {"ok": True, "probed": out, "auto_disabled": auto_disabled,
                "good_count": len(good), "total": len(out),
                "incomplete_count": len(incomplete),
                "all_failed": bool(out) and not good, "at": int(time.time())}

    # ---- view ---------------------------------------------------------
    def source_views(self):
        out = []
        with self._lock:
            probes = dict(self._probe)
        for s in self.store.sources():
            p = probes.get(s["id"]) or {}
            out.append({
                "id": s["id"], "name": s.get("name", ""),
                "mode": s.get("mode", "unsupported"),
                "mode_label": MODE_LABELS.get(s.get("mode", ""), s.get("mode", "")),
                "supported": bool(s.get("supported", s.get("mode") == "maccms")),
                "enabled": bool(s.get("enabled", False)),
                "searchable": bool(s.get("searchable", True)),
                "builtin": bool(s.get("builtin")),
                "origin": s.get("origin", ""),
                "api": s.get("api", ""),
                "format": s.get("format", ""),
                "timeout": s.get("timeout", 8),
                "state": "ok" if p.get("ok") else ("error" if p else "unknown"),
                "state_error": p.get("error", ""), "elapsed": p.get("elapsed", 0),
                "class_count": p.get("count", 0),
                "reason": s.get("reason", ""),
            })
        return out
