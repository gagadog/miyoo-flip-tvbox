# -*- coding: utf-8 -*-
"""Persistent data for TVBox Flip (sources, history, favourites, settings)."""
import json
import os
import threading
import time
import hashlib


DEFAULT_SETTINGS = {
    "timeout": 8,
    "fast_mode": True,
    "search_workers": 4,
    "max_pages": 30,
    "poster_wall": True,
    "history_limit": 100,
    "active_sub": "",
}
TXT_NAMES = ("订阅.txt", "subscriptions.txt")


def _load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class Store(object):
    def __init__(self, app_dir):
        self.app_dir = app_dir
        self.data_dir = os.path.join(app_dir, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.lock = threading.RLock()
        self._ensure_seed()
        st = _load(os.path.join(self.data_dir, "settings.json"), {})
        if not isinstance(st, dict):
            st = {}
        self.settings = dict(DEFAULT_SETTINGS)
        self.settings.update(st)

    # ---- paths --------------------------------------------------------
    def _path(self, name):
        return os.path.join(self.data_dir, name)

    def _ensure_seed(self):
        if not os.path.exists(self._path("sources.json")):
            seed = _load(os.path.join(self.app_dir, "assets", "sources_seed.json"), {})
            src = []
            for s in (seed.get("sources") if isinstance(seed, dict) else []) or []:
                s = dict(s)
                s.setdefault("supported", s.get("mode") == "maccms")
                s.setdefault("enabled", s.get("mode") == "maccms")
                s.setdefault("origin", "builtin")
                s.setdefault("builtin", True)
                s.setdefault("searchable", True)
                s.setdefault("timeout", 8)
                src.append(s)
            _save(self._path("sources.json"), {"version": 1, "sources": src})
        for name, default in (("history.json", []), ("favorites.json", []),
                              ("subscriptions.json", []), ("session.json", {})):
            if not os.path.exists(self._path(name)):
                _save(self._path(name), default)

    # ---- sources ------------------------------------------------------
    def sources(self):
        with self.lock:
            d = _load(self._path("sources.json"), {"sources": []})
            return list(d.get("sources") or []) if isinstance(d, dict) else []

    def save_sources(self, sources):
        with self.lock:
            _save(self._path("sources.json"), {"version": 1, "sources": sources})

    # ---- live TV entries (from TVBox configs' "lives") -----------------
    def lives(self):
        with self.lock:
            v = _load(self._path("lives.json"), [])
            return list(v) if isinstance(v, list) else []

    def save_lives(self, lives):
        with self.lock:
            _save(self._path("lives.json"), list(lives or []))

    def active_sources(self, include_unsupported=False):
        out = []
        for s in self.sources():
            if s.get("mode") != "maccms" and not include_unsupported:
                continue
            if not s.get("enabled", True):
                continue
            if s.get("supported") is False:
                continue
            out.append(s)
        return out

    def source(self, sid):
        for s in self.sources():
            if s.get("id") == sid:
                return s
        return None

    @staticmethod
    def _api_key(s):
        api = (s.get("api") or "").strip().lower()
        return api.rstrip("/")

    def upsert_sources(self, incoming, sub_id=None):
        """Append new sources, skipping ones whose normalised API duplicates an
        existing source.  Returns stats."""
        with self.lock:
            cur = self.sources()
            by_api = {self._api_key(s): s for s in cur}
            by_id = {s.get("id"): s for s in cur}
            added = updated = dup = 0
            duplicate_ids = []
            for s in incoming or []:
                if not s or not s.get("api") or not s.get("name"):
                    continue
                s = dict(s)
                if sub_id:
                    s["sub_id"] = sub_id
                k = self._api_key(s)
                if s.get("id") in by_id:
                    updated += 1
                    # Keep user disabled state if it was explicitly toggled.
                    old = by_id[s["id"]]
                    s["enabled"] = old.get("enabled", s.get("enabled", True)) and s.get("supported", True)
                    by_id[s["id"]].update(s)
                elif k and k in by_api and s.get("mode") == "maccms":
                    dup += 1
                    old = by_api[k]
                    duplicate_ids.append(old.get("id"))
                    old.setdefault("aliases", [])
                    if s["name"] not in old["aliases"]:
                        old["aliases"].append(s["name"])
                else:
                    added += 1
                    cur.append(s)
                    by_id[s["id"]] = s
                    by_api[k] = s
            self.save_sources(cur)
            return {"added": added, "updated": updated, "duplicates": dup,
                    "duplicate_ids": duplicate_ids, "total": len(cur)}

    def set_source_enabled(self, sid, enabled):
        with self.lock:
            cur = self.sources()
            for s in cur:
                if s.get("id") == sid:
                    s["enabled"] = bool(enabled)
                    self.save_sources(cur)
                    return s
        return None

    def enable_all_sources(self):
        """Enable every supported MacCMS source.  Returns (newly_enabled, total)."""
        with self.lock:
            cur = self.sources()
            changed = total = 0
            for s in cur:
                if s.get("mode") != "maccms" or s.get("supported") is False:
                    continue
                total += 1
                if not s.get("enabled", True):
                    s["enabled"] = True
                    changed += 1
            if changed:
                self.save_sources(cur)
            return changed, total

    def disable_sources(self, sids):
        """Disable a set of supported MacCMS ids (used by batch health tests)."""
        ids = {str(x) for x in (sids or [])}
        if not ids:
            return 0
        with self.lock:
            cur = self.sources()
            changed = 0
            for s in cur:
                if (str(s.get("id")) in ids and s.get("mode") == "maccms" and
                        s.get("supported") is not False and s.get("enabled", True)):
                    s["enabled"] = False
                    changed += 1
            if changed:
                self.save_sources(cur)
            return changed

    def remove_source(self, sid):
        with self.lock:
            cur = self.sources()
            nxt = [s for s in cur if s.get("id") != sid]
            if len(nxt) == len(cur):
                return False
            self.save_sources(nxt)
            return True

    def remove_subscription_sources(self, sub_id):
        with self.lock:
            cur = self.sources()
            nxt = [s for s in cur if s.get("sub_id") != sub_id or s.get("builtin")]
            self.save_sources(nxt)

    # ---- subscriptions -------------------------------------------------
    def subscriptions(self):
        with self.lock:
            v = _load(self._path("subscriptions.json"), [])
            return v if isinstance(v, list) else []

    def save_subscriptions(self, items):
        with self.lock:
            _save(self._path("subscriptions.json"), items)

    # ---- history -------------------------------------------------------
    def history(self):
        with self.lock:
            v = _load(self._path("history.json"), [])
            return v if isinstance(v, list) else []

    def save_history(self, items):
        with self.lock:
            _save(self._path("history.json"), items)

    @staticmethod
    def hkey(sid, vid):
        return "%s|%s" % (sid, vid)

    def history_put(self, rec):
        with self.lock:
            items = self.history()
            key = self.hkey(rec.get("sid", ""), str(rec.get("id", "")))
            rec = dict(rec)
            rec["key"] = key
            rec["updated"] = int(time.time())
            items = [x for x in items if x.get("key") != key]
            items.insert(0, rec)
            lim = int(self.settings.get("history_limit") or 100)
            self.save_history(items[:max(5, lim)])
            return rec

    def history_update_progress(self, sid, vid, pos=None, duration=None, done=None):
        with self.lock:
            items = self.history()
            k = self.hkey(sid, vid)
            for it in items:
                if it.get("key") == k:
                    if pos is not None:
                        it["position"] = float(pos or 0)
                    if duration is not None:
                        it["duration"] = float(duration or 0)
                    if done:
                        it["watched"] = True
                    it["updated"] = int(time.time())
                    self.save_history(items)
                    return it
        return None

    def history_remove(self, key=None, sid=None, vid=None):
        with self.lock:
            items = self.history()
            k = key or (self.hkey(sid, str(vid)) if sid is not None else None)
            nxt = [x for x in items if x.get("key") != k]
            self.save_history(nxt)

    # ---- favourites ----------------------------------------------------
    def favorites(self):
        with self.lock:
            v = _load(self._path("favorites.json"), [])
            return v if isinstance(v, list) else []

    def save_favorites(self, items):
        with self.lock:
            _save(self._path("favorites.json"), items)

    def favorite_find(self, sid, vid):
        for f in self.favorites():
            if f.get("sid") == sid and str(f.get("id")) == str(vid):
                return f
        return None

    def favorite_toggle(self, item):
        with self.lock:
            items = self.favorites()
            sid, vid = item.get("sid"), str(item.get("id", ""))
            nxt = [f for f in items if not (f.get("sid") == sid and str(f.get("id")) == vid)]
            if len(nxt) == len(items):
                rec = dict(item)
                rec["added"] = int(time.time())
                nxt.insert(0, rec)
                self.save_favorites(nxt)
                return True
            self.save_favorites(nxt)
            return False

    # ---- settings / session -------------------------------------------
    def save_settings(self, update):
        with self.lock:
            for k, v in (update or {}).items():
                if k in DEFAULT_SETTINGS:
                    self.settings[k] = v
            _save(self._path("settings.json"), self.settings)

    def session(self):
        with self.lock:
            v = _load(self._path("session.json"), {})
            return v if isinstance(v, dict) else {}

    def save_session(self, update):
        with self.lock:
            s = self.session()
            s.update(update or {})
            _save(self._path("session.json"), s)
