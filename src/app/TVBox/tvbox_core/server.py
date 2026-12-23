# -*- coding: utf-8 -*-
"""Local HTTP JSON API for the TVBox Flip native UI.

The server listens on 127.0.0.1 only.  It is started inside tvbox.py (the Qt
process); the lightweight QtWidgets UI and the hard-decoder runner talk to
the engine over localhost HTTP.  All slow engine calls happen in HTTP worker
threads, never on the Qt main thread.  (Legacy WebEngine UI used the same
API; it is archived in src/legacy_web.)
"""
import hashlib
import json
import math
import os
import queue
import re
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, unquote, quote
from urllib.request import urlopen

from .http import get as http_get
from .store import Store
from .engine import Engine
from .importer import import_subscription, refresh_subscription, remove_subscription
from . import txt_subs
from . import maccms
from . import live as live_tv


VERSION = "2.4.0"
DEFAULT_PORT = 18765
HOT_WORDS = ["逆袭", "重生", "悬空", "霸总", "甜宠", "玄幻", "仙侠", "战神",
             "穿越", "悬疑", "都市", "古装"]


class ApiContext(object):
    def __init__(self, app_dir, port=DEFAULT_PORT):
        self.app_dir = os.path.abspath(app_dir)
        self.web_dir = os.path.join(self.app_dir, "web")
        self.data_dir = os.path.join(self.app_dir, "data")
        self.run_dir = os.path.join(self.data_dir, "run")
        os.makedirs(self.run_dir, exist_ok=True)
        os.makedirs(os.path.join(self.data_dir, "imgcache"), exist_ok=True)
        self.store = Store(self.app_dir)
        try: txt_subs.ensure_txt(self.app_dir)
        except Exception: pass
        self.engine = Engine(self.store)
        self.play_requested = threading.Event()
        self.ui_events = queue.Queue()
        self.screen = {"w": 640, "h": 480, "hdmi": False}
        self.image_sem = threading.Semaphore(4)
        self.lock = threading.RLock()
        self.last_result = self._read_play_result()
        self.server = None

    # ---- play results --------------------------------------------------
    def _read_play_result(self):
        p = os.path.join(self.run_dir, "play_result.json")
        try:
            with open(p, "r", encoding="utf-8") as f: r = json.load(f)
        except Exception:
            return None
        try: os.remove(p)
        except Exception: pass
        try: os.remove(os.path.join(self.run_dir, "play.spec.json"))
        except Exception: pass
        try:
            sid, vid = r.get("sid"), r.get("id")
            if sid and vid:
                self.store.history_update_progress(
                    sid, str(vid), pos=r.get("position"),
                    duration=r.get("duration"), done=bool(r.get("eof")))
                # sync chosen episode / line back to the history card
                items = self.store.history()
                for it in items:
                    if it.get("sid") == sid and str(it.get("id")) == str(vid):
                        if r.get("line_idx") is not None:
                            it["line_idx"] = r.get("line_idx")
                        if r.get("ep_idx") is not None:
                            it["ep_idx"] = r.get("ep_idx")
                            it["ep_name"] = r.get("ep_name") or ""
                        it["player"] = r.get("exit") or ""
                        it["hwdec"] = r.get("hwdec") or ""
                        it["updated"] = int(time.time())
                self.store.save_history(items)
        except Exception:
            traceback.print_exc()
        return r

    def consume_last_result(self):
        with self.lock:
            r = self.last_result
            self.last_result = None
            return r

    # ---- helpers ------------------------------------------------------
    def save_current_state(self, **kw):
        try: self.store.save_session(kw)
        except Exception: pass

    def request_play(self, payload):
        sid = str(payload.get("sid") or "")
        vid = str(payload.get("id") or "")
        src = self.store.source(sid)
        if not src or src.get("mode") != "maccms":
            return {"ok": False, "error": "无效的源"}
        if "line" not in payload or "ep" not in payload:
            return {"ok": False, "error": "缺少线路/集数"}
        try:
            line_idx = int(payload.get("line"))
            ep_idx = int(payload.get("ep"))
        except Exception:
            return {"ok": False, "error": "线路/集数参数错误"}
        d = self.engine.detail(sid, vid)
        if not d.get("ok"):
            return {"ok": False, "error": "详情加载失败: " + str(d.get("error"))}
        vod = d["vod"]
        lines = vod.get("lines") or []
        if line_idx < 0 or line_idx >= len(lines):
            return {"ok": False, "error": "线路不存在"}
        line = lines[line_idx]
        eps = line.get("episodes") or []
        if ep_idx < 0 or ep_idx >= len(eps):
            return {"ok": False, "error": "集数不存在"}
        # Prefer a line whose URL for THIS episode is a direct media file.
        # MacCMS sites often list HTML player pages (/play/x, /share/x) and
        # real HLS lines together; mpv can only play the latter.  Silently
        # falling back to the direct line fixes "has episodes but can't play"
        # while still refusing sources that only expose web pages.
        if not maccms.is_direct_media_url(eps[ep_idx].get("url")):
            fallback = None
            for j, cand in enumerate(lines):
                if j == line_idx:
                    continue
                ce = cand.get("episodes") or []
                if ep_idx < len(ce) and maccms.is_direct_media_url(ce[ep_idx].get("url")):
                    fallback = (j, cand, ce)
                    break
            if fallback is None:
                return {"ok": False, "error":
                        "这条线路是网页播放页（不是 m3u8/mp4 直链），无法直接打开。"
                        "请换一条带 m3u8/mp4 的线路，或换一个源。"}
            line_idx, line, eps = fallback
        # history progress for this exact episode
        h = None
        for it in self.store.history():
            if it.get("sid") == sid and str(it.get("id")) == vid:
                h = it; break
        resume = 0.0
        if (h and str(h.get("line_idx")) == str(line_idx) and
                str(h.get("ep_idx", h.get("episode", ""))) == str(ep_idx)):
            try: resume = float(h.get("position") or 0)
            except Exception: resume = 0.0
            dur = float(h.get("duration") or 0)
            if dur and resume > dur - 20:
                resume = 0.0
        route = str(payload.get("route") or "")
        spec = {
            "sid": sid, "id": vid, "name": vod.get("name") or "",
            "source_name": src.get("name") or "", "pic": vod.get("pic") or "",
            "line_idx": line_idx, "line_name": line.get("name") or "",
            "ep_idx": ep_idx, "ep_name": eps[ep_idx].get("name") or "",
            "episodes": [{"name": e.get("name"), "url": e.get("url")}
                         for e in eps],
            "resume": resume, "route": route,
            "title": "%s - %s" % (vod.get("name") or "", eps[ep_idx].get("name") or ""),
            "source_api": src.get("api") or "",
            "created": int(time.time()),
        }
        # remember position in watching history immediately (so it shows in
        # "最近观看" even if the player crashes)
        self.store.history_put({
            "sid": sid, "id": vid, "name": vod.get("name") or "",
            "pic": vod.get("pic") or "", "source": src.get("name") or "",
            "remarks": vod.get("remarks") or "", "year": vod.get("year") or "",
            "line_idx": line_idx, "line_name": line.get("name") or "",
            "ep_idx": ep_idx, "ep_name": eps[ep_idx].get("name") or "",
            "position": resume, "duration": 0, "watched": False,
        })
        spec_path = os.path.join(self.run_dir, "play.spec.json")
        tmp = spec_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(spec, f, ensure_ascii=False)
        os.replace(tmp, spec_path)
        try: os.remove(os.path.join(self.run_dir, "play_result.json"))
        except Exception: pass
        self.save_current_state(last_route=route)
        self.play_requested.set()
        return {"ok": True, "requested": True}

    def request_live_play(self, payload):
        """Write a live-TV play spec for player_runner (channels playlist)."""
        try:
            idx = int(payload.get("idx"))
        except Exception:
            return {"ok": False, "error": "直播源编号无效"}
        cid = str(payload.get("channel") or payload.get("cid") or "")
        route = str(payload.get("route") or "")
        spec, err = live_tv.build_play_spec(self.store, idx, cid, route=route)
        if not spec:
            return {"ok": False, "error": err or "无法打开直播"}
        spec_path = os.path.join(self.run_dir, "play.spec.json")
        tmp = spec_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(spec, f, ensure_ascii=False)
        os.replace(tmp, spec_path)
        try: os.remove(os.path.join(self.run_dir, "play_result.json"))
        except Exception: pass
        self.save_current_state(last_route=route,
                                last_live={"source_idx": idx, "channel": cid})
        self.play_requested.set()
        return {"ok": True, "requested": True, "kind": "live", "channel": spec["name"]}


class ApiServer(object):
    def __init__(self, ctx, port=DEFAULT_PORT):
        ctx.server = self
        api = ctx

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            ctx = api

            def log_message(self, fmt, *args):
                pass

            # ---- response helpers --------------------------------------
            def send_json(self, obj, code=200):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try: self.wfile.write(body)
                except Exception: pass

            def send_file(self, path, ctype):
                try:
                    with open(path, "rb") as f: b = f.read()
                except Exception:
                    self.send_json({"ok": False, "error": "not found"}, 404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-cache" if b"web" in path.encode() else "max-age=300")
                self.end_headers()
                try: self.wfile.write(b)
                except Exception: pass

            def send_bytes(self, b, ctype="image/jpeg", code=200, cache="max-age=86400"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", cache)
                self.end_headers()
                try: self.wfile.write(b)
                except Exception: pass

            def body_json(self):
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except Exception:
                    n = 0
                raw = self.rfile.read(min(n, 1024 * 1024)) if n else b""
                if not raw:
                    return {}
                try: return json.loads(raw.decode("utf-8", "ignore"))
                except Exception: return {}

            # ---- GET ---------------------------------------------------
            def do_GET(self):
                try:
                    u = urlsplit(self.path)
                    path, qs = u.path, parse_qs(u.query, keep_blank_values=True)
                    q = lambda k, d="": (qs.get(k, [d])[0] if qs.get(k) else d)
                    if path == "/api/health":
                        return self.send_json({"ok": True, "app": "tvbox-flip",
                                               "version": VERSION})
                    if path == "/api/bootstrap":
                        return self.send_json(self.api_bootstrap())
                    if path == "/api/sources":
                        return self.send_json({"ok": True,
                                               "sources": self.ctx.engine.source_views()})
                    if path == "/api/classes":
                        return self.send_json(self.ctx.engine.get_classes(q("sid"),
                                               q("force") == "1"))
                    if path == "/api/classes_all":
                        return self.send_json(self.ctx.engine.merged_classes(
                            deadline=float(q("deadline", "9") or 9)))
                    if path == "/api/list":
                        return self.send_json(self.ctx.engine.page(
                            q("sid"), q("t") or None, int(q("pg", "1") or 1)))
                    if path == "/api/merged":
                        return self.send_json(self.ctx.engine.merged_page(
                            q("name"), int(q("pg", "1") or 1),
                            deadline=float(q("deadline", "10") or 10)))
                    if path == "/api/search":
                        return self.send_json(self.ctx.engine.search(
                            q("q"), int(q("pg", "1") or 1),
                            deadline=float(q("deadline", "9") or 9)))
                    if path == "/api/detail":
                        return self.send_json(self.ctx.engine.detail(
                            q("sid"), q("id"), force=q("force") == "1"))
                    if path == "/api/lives":
                        return self.send_json({"ok": True,
                                               "sources": live_tv.list_lives(self.ctx.store),
                                               "disabled_count": live_tv.disabled_count(self.ctx.store)})
                    if path == "/api/live/channels":
                        return self.send_json(live_tv.get_live_source(
                            self.ctx.store, q("idx"), force=q("force") == "1"))
                    if path == "/api/live/epg":
                        return self.send_json(live_tv.get_epg(
                            self.ctx.store, q("idx"), q("cid")))
                    if path == "/api/latest":
                        return self.send_json(self.ctx.engine.latest(
                            q("sid") or None, int(q("pg", "1") or 1)))
                    if path == "/api/history":
                        return self.send_json({"ok": True, "items": self.ctx.store.history()})
                    if path == "/api/favorites":
                        return self.send_json({"ok": True, "items": self.ctx.store.favorites()})
                    if path == "/api/subscriptions":
                        return self.send_json({"ok": True,
                                               "items": self.sub_views()})
                    if path == "/api/txt_subs":
                        return self.send_json(dict(txt_subs.list_txt(self.ctx.store), ok=True))
                    if path == "/api/img":
                        return self.image(q("u"), q("r"))
                    if path.startswith("/api/"):
                        return self.send_json({"ok": False, "error": "unknown api"}, 404)
                    return self.static(path)
                except Exception as e:
                    traceback.print_exc()
                    return self.send_json({"ok": False, "error": str(e)[:200]}, 500)

            # ---- POST --------------------------------------------------
            def do_POST(self):
                try:
                    u = urlsplit(self.path); path = u.path
                    j = self.body_json()
                    st = self.ctx.store
                    if path == "/api/play":
                        return self.send_json(self.ctx.request_play(j))
                    if path == "/api/live/play":
                        return self.send_json(self.ctx.request_live_play(j))
                    if path == "/api/live/probe_all":
                        return self.send_json(live_tv.probe_all_lives(self.ctx.store))
                    if path == "/api/live/enable_disabled":
                        return self.send_json(live_tv.enable_disabled_lives(self.ctx.store))
                    if path == "/api/favorite/toggle":
                        item = j.get("item") or j
                        added = st.favorite_toggle(item)
                        return self.send_json({"ok": True, "added": added})
                    if path == "/api/history/remove":
                        st.history_remove(key=j.get("key") or None,
                                          sid=j.get("sid"), vid=j.get("id"))
                        return self.send_json({"ok": True})
                    if path == "/api/history/clear":
                        st.save_history([])
                        return self.send_json({"ok": True})
                    if path == "/api/import":
                        timeout = float(j.get("timeout") or 25)
                        r = import_subscription(st, j.get("url", ""), timeout=timeout,
                                                label=j.get("label", ""))
                        return self.send_json(r)
                    if path == "/api/subscription/refresh":
                        return self.send_json(refresh_subscription(st, j.get("id", "")))
                    if path == "/api/subscription/delete":
                        return self.send_json(remove_subscription(st, j.get("id", "")))
                    if path == "/api/txt/switch":
                        return self.send_json(txt_subs.switch_txt(st, int(j.get("idx", -1)),
                                                                 force=bool(j.get("force"))))
                    if path == "/api/txt/builtin":
                        return self.send_json(txt_subs.activate_builtin(st))
                    if path == "/api/source/toggle":
                        s = st.set_source_enabled(j.get("id", ""), bool(j.get("enabled")))
                        return self.send_json({"ok": bool(s)})
                    if path == "/api/source/enable_all":
                        changed, total = st.enable_all_sources()
                        return self.send_json({"ok": True, "enabled": changed, "total": total})
                    if path == "/api/source/remove":
                        return self.send_json({"ok": st.remove_source(j.get("id", ""))})
                    if path == "/api/source/add":
                        from .config_parser import classify_site
                        site = {"key": j.get("name", ""), "name": j.get("name", ""),
                                "api": j.get("api", ""), "type": 1,
                                "searchable": 1, "quickSearch": 1}
                        s = classify_site(site, "", "manual")
                        if not s or s.get("mode") != "maccms":
                            return self.send_json({"ok": False, "error": "只支持 MacCMS 的 http(s) 地址"})
                        st.upsert_sources([s])
                        return self.send_json({"ok": True, "source": s})
                    if path == "/api/probe":
                        return self.send_json(self.ctx.engine.probe_all(True))
                    if path == "/api/settings":
                        st.save_settings(j)
                        return self.send_json({"ok": True, "settings": st.settings})
                    if path == "/api/ui_event":
                        self.ctx.ui_events.put(j)
                        return self.send_json({"ok": True})
                    if path == "/api/session":
                        st.save_session(j)
                        return self.send_json({"ok": True})
                    return self.send_json({"ok": False, "error": "unknown api"}, 404)
                except Exception as e:
                    traceback.print_exc()
                    return self.send_json({"ok": False, "error": str(e)[:200]}, 500)

            # ---- helpers ------------------------------------------------
            def api_bootstrap(self):
                st = self.ctx.store
                return {
                    "ok": True, "version": VERSION,
                    "time": int(time.time()),
                    "sources": self.ctx.engine.source_views(),
                    "active_count": len(st.active_sources()),
                    "live_count": len(live_tv.list_lives(st)),
                    "settings": st.settings,
                    "history": st.history(),
                    "favorites": st.favorites(),
                    "subscriptions": self.sub_views(),
                    "last_result": self.ctx.consume_last_result(),
                    "last_route": st.session().get("last_route", ""),
                    "screen": self.ctx.screen,
                    "hot_words": HOT_WORDS,
                    "app_dir": self.ctx.app_dir,
                    "hwdecode": self.hw_info(),
                }

            def sub_views(self):
                out = []
                for s in self.ctx.store.subscriptions():
                    rep = s.get("last_report") or {}
                    out.append({"id": s.get("id"), "url": s.get("url"),
                                "name": s.get("name") or "", "ok": s.get("ok", False),
                                "error": s.get("error", "")[:120],
                                "site_count": s.get("site_count", 0),
                                "supported": s.get("supported", 0),
                                "unsupported": s.get("unsupported", 0),
                                "updated": s.get("updated", 0),
                                "has_key": bool(s.get("key")),
                                "supported_sites": rep.get("supported", 0),
                                "errors": [{"url": e.get("url"), "error": e.get("error")}
                                           for e in (rep.get("errors") or [])[:6]]})
                return out

            def hw_info(self):
                try:
                    with open(os.path.join(self.ctx.app_dir, "assets", "version.json"),
                              "r", encoding="utf-8") as f: return json.load(f)
                except Exception:
                    return {"player": "tvplay", "hwdec": "rkmpp-copy"}

            def static(self, path):
                if path in ("/", "/index.html"):
                    fn = "index.html"; ct = "text/html; charset=utf-8"
                elif path == "/app.js":
                    fn = "app.js"; ct = "application/javascript; charset=utf-8"
                elif path == "/app.css":
                    fn = "app.css"; ct = "text/css; charset=utf-8"
                elif path == "/favicon.ico":
                    return self.send_bytes(b"\0", "image/x-icon", 200)
                elif path.startswith("/assets/"):
                    fn = path.lstrip("/").replace("/", os.sep)
                    ct = "application/octet-stream"
                    if fn.endswith(".png"): ct = "image/png"
                    if fn.endswith(".svg"): ct = "image/svg+xml"
                else:
                    return self.send_json({"ok": False, "error": "not found"}, 404)
                p = os.path.normpath(os.path.join(self.ctx.web_dir, fn))
                if not p.startswith(self.ctx.web_dir):
                    return self.send_json({"ok": False, "error": "bad path"}, 400)
                return self.send_file(p, ct)

            # ---- image proxy / cache ------------------------------------
            def image(self, u, referer=""):
                u = u or ""
                if not u.lower().startswith(("http://", "https://")):
                    return self.send_bytes(b"", "image/jpeg", 404)
                key = hashlib.sha1(u.encode("utf-8")).hexdigest()
                d = os.path.join(self.ctx.data_dir, "imgcache")
                # two files per image: .jpg/.bin data and .ct content-type
                fp = os.path.join(d, key + ".bin")
                ctp = os.path.join(d, key + ".ct")
                try:
                    with open(fp, "rb") as f: b = f.read()
                    with open(ctp, "r", encoding="ascii") as f: ct = f.read().strip()
                    return self.send_bytes(b, ct or "image/jpeg")
                except Exception:
                    pass
                try:
                    with self.ctx.image_sem:
                        r = http_get(u, timeout=7, referer=referer, ua=("Mozilla/5.0 (Linux; Android 9; MIYOO) "
                                                    "AppleWebKit/537.36 Chrome/120 Safari/537.36"))
                    b = r.get("raw") or b""
                    ct = (r.get("headers") or {}).get("Content-Type", "image/jpeg").split(";")[0].strip()
                    if not ct.startswith("image/"):
                        # some CDNs mislabel images; sniff signatures
                        if b[:3] == b"\xff\xd8\xff": ct = "image/jpeg"
                        elif b[:8] == b"\x89PNG\r\n\x1a\n": ct = "image/png"
                        elif b[:4] == b"RIFF": ct = "image/webp"
                        elif b[:6] in (b"GIF87a", b"GIF89a"): ct = "image/gif"
                        else: raise ValueError("not an image")
                    if len(b) > 6 * 1024 * 1024:
                        raise ValueError("too large")
                    try:
                        with open(fp + ".tmp", "wb") as f: f.write(b)
                        os.replace(fp + ".tmp", fp)
                        with open(ctp, "w", encoding="ascii") as f: f.write(ct)
                    except Exception: pass
                    return self.send_bytes(b, ct)
                except Exception:
                    # 1x1 transparent gif fallback; UI hides broken images.
                    return self.send_bytes(
                        b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;",
                        "image/gif", 200, "no-cache")

        ThreadingHTTPServer.allow_reuse_address = True
        self.httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.2}, daemon=True)
        self.thread.start()

    def stop(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
