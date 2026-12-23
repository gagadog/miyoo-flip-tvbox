# -*- coding: utf-8 -*-
"""In-process HTTP bridge for playing HTTPS/TLS media with Kodi's FFmpeg.

Kodi's shared FFmpeg (used for its RKMPP hardware decode) is built without a
TLS protocol: plain HTTP works, HTTPS fails with "https protocol not found".
Instead of duplicating a second FFmpeg/mpv stack, the Python player runner
starts this tiny 127.0.0.1 proxy; MPV opens local http:// URLs.  Playlists are
rewritten recursively (segments, AES keys, maps, variants) and large Range
requests are streamed straight through.

v2.1 adds a small HLS read-ahead cache:
  * HLS VOD playlists from these smaller sites often use ~2 s TS segments;
    mpv/FFmpeg downloads those strictly one at a time, so on a slow link the
    buffer is empty every few seconds ("播一点卡一点").
  * After a media playlist is seen, the next N segments (and keys) are
    fetched concurrently through the same proxy session. MPV's requests are
    answered from memory immediately; each requested segment advances the
    prefetch window.
  * Initial resume time (play.spec resume) picks the start segment so we do
    not prefetch the first 142 s of an episode that the user skipped.
Only HLS playlists/segments/keys are cached; generic MP4/etc still streams
straight through (including Range) as before.
"""
import http.client
import re
import ssl
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urljoin, quote, parse_qs
from urllib.request import Request, urlopen

from .http import _ascii_url

UA = ("Mozilla/5.0 (Linux; Android 9; MIYOO Flip) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
CTX = ssl._create_unverified_context()
URI_RE = re.compile(r'URI="([^"]+)"')


def rewrite_playlist(text, base, proxy_prefix):
    """Rewrite every URI line/attribute to an absolute local proxy URL."""
    out = []
    for line in text.splitlines():
        st = line.strip()
        if not st:
            out.append(line)
            continue
        if st.startswith("#"):
            if 'URI="' in line:
                def repl(m):
                    return 'URI="%s%s"' % (proxy_prefix, quote(urljoin(base, m.group(1)), safe=""))
                line = URI_RE.sub(repl, line)
            out.append(line)
        else:
            out.append(proxy_prefix + quote(urljoin(base, st), safe=""))
    return "\n".join(out) + "\n"


def parse_playlist(text, base):
    """Return ('master', variant_urls) / ('media', [(url,dur),...]) / ('unknown', [])."""
    lines = text.splitlines()
    if any(x.strip().startswith("#EXT-X-STREAM-INF") for x in lines):
        urls = []
        for line in lines:
            st = line.strip()
            if st and not st.startswith("#"):
                urls.append(urljoin(base, st))
        for u in URI_RE.findall(text):
            urls.append(urljoin(base, u))
        return "master", urls
    if any(x.strip().startswith(("#EXTINF:", "#EXT-X-TARGETDURATION")) for x in lines):
        segs = []
        dur = 0.0
        for line in lines:
            st = line.strip()
            if st.startswith("#EXTINF:"):
                try:
                    dur = float(st[len("#EXTINF:"):].split(",", 1)[0])
                except Exception:
                    dur = 0.0
            elif st and not st.startswith("#"):
                segs.append((urljoin(base, st), dur or 2.0))
                dur = 0.0
        return "media", segs
    return "unknown", []


class _FetchState(object):
    __slots__ = ("url", "event", "data", "ctype", "final", "error")

    def __init__(self, url):
        self.url = url
        self.event = threading.Event()
        self.data = None
        self.ctype = ""
        self.final = url
        self.error = ""


class _ConnPool(object):
    """Keep-alive HTTP(S) connections per origin (huge win on HLS CDNs:
    master->variant->key->segments previously did a fresh TLS handshake each)."""
    def __init__(self):
        self.lock = threading.Lock()
        self.idle = {}

    def acquire(self, scheme, host, port):
        key = (scheme, host, port)
        with self.lock:
            arr = self.idle.get(key)
            if arr:
                return arr.pop()
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=25, context=CTX)
        return http.client.HTTPConnection(host, port, timeout=25)

    def release(self, scheme, host, port, conn, reusable=True):
        if not reusable:
            try: conn.close()
            except Exception: pass
            return
        key = (scheme, host, port)
        with self.lock:
            self.idle.setdefault(key, []).append(conn)

    def close(self):
        with self.lock:
            for arr in self.idle.values():
                for c in arr:
                    try: c.close()
                    except Exception: pass
            self.idle.clear()


class _Prefetch(object):
    """Concurrent rolling HLS read-ahead cache (one per MediaProxy)."""

    def __init__(self, referer=""):
        self.referer = referer or ""
        self.lock = threading.RLock()
        self.cache = OrderedDict()          # url -> (bytes, ctype, final_url)
        self.cache_bytes = 0
        self.max_cache = 64 * 1024 * 1024
        self.inflight = {}                  # url -> _FetchState
        self.known = set()
        self.media = []                     # [(url, duration)]
        self.media_idx = {}
        self.media_playlist = ""            # url of current media playlist
        self.base = 0
        self.start_sec = None               # first media playlist only
        self.depth = 6
        self.sem = threading.BoundedSemaphore(4)
        self.pool = _ConnPool()

    # -- cache -----------------------------------------------------------
    def _put_locked(self, url, entry):
        old = self.cache.get(url)
        if old is not None:
            self.cache_bytes -= len(old[0])
        self.cache[url] = entry
        self.cache_bytes += len(entry[0])
        self.cache.move_to_end(url)
        while self.cache_bytes > self.max_cache and len(self.cache) > 2:
            k, v = self.cache.popitem(last=False)
            self.cache_bytes -= len(v[0])

    def cache_get(self, url):
        with self.lock:
            e = self.cache.get(url)
            if e is not None:
                self.cache.move_to_end(url)
            return e

    def is_known(self, url):
        with self.lock:
            return url in self.known

    # -- downloading -----------------------------------------------------
    def _headers(self):
        h = {"User-Agent": UA, "Accept": "*/*",
             "Accept-Language": "zh-CN,zh;q=0.9", "Accept-Encoding": "identity"}
        if self.referer:
            h["Referer"] = self.referer
        return h

    def _download(self, url):
        # Fresh urllib connections (the version that gave a 6-minute
        # stutter-free run).  The per-origin keep-alive connection pool was
        # tried and made the CDN responses noticeably slower on the Flip.
        with self.sem:
            for attempt in range(3):
                # urllib/http.client reject raw non-ASCII paths.  MacCMS
                # sources legitimately return e.g. .../第01集/index.m3u8;
                # percent-encode path/query and IDNA the host before Request,
                # while keeping our cache keys on the original URL.
                req = Request(_ascii_url(url), headers=self._headers())
                try:
                    with urlopen(req, timeout=25, context=CTX) as resp:
                        data = resp.read()
                        ctype = resp.headers.get("Content-Type", "")
                        final = resp.geturl() or url
                        return data, ctype, final
                except (HTTPError, URLError, TimeoutError, OSError) as e:
                    code = getattr(e, "code", 0) or 0
                    if attempt < 2 and (code == 0 or code == 429 or code >= 500):
                        time.sleep(0.35 * (attempt + 1))
                        continue
                    raise
            raise RuntimeError("download failed after retries")

    def prefetch(self, url):
        if not url or not url.lower().startswith(("http://", "https://")):
            return
        with self.lock:
            self.known.add(url)
            if url in self.cache or url in self.inflight:
                return
            f = _FetchState(url)
            self.inflight[url] = f
        threading.Thread(target=self._fetch_job, args=(f,), daemon=True).start()

    def _fetch_job(self, f):
        try:
            data, ctype, final = self._download(f.url)
            f.data, f.ctype, f.final = data, ctype, final
            with self.lock:
                self._put_locked(f.url, (data, ctype, final))
        except Exception as e:
            f.error = str(e)[:160]
            print("[prefetch] fail %s: %s" % (f.url[:100], f.error), flush=True)
        finally:
            with self.lock:
                self.inflight.pop(f.url, None)
            f.event.set()

    def wait_get(self, url, timeout=30):
        """Return cached (data, ctype, final) or None after waiting/fetching."""
        deadline = time.time() + timeout
        for attempt in range(2):
            e = self.cache_get(url)
            if e is not None:
                return e
            with self.lock:
                f = self.inflight.get(url)
            if f is None:
                self.prefetch(url)
                with self.lock:
                    f = self.inflight.get(url)
            if f is None:
                return None
            rem = max(0.0, deadline - time.time())
            if not f.event.wait(rem):
                return None
            with self.lock:
                if f.data is not None:
                    return f.data, f.ctype, f.final
            # prefetch failed; try a direct second attempt via wait_get loop
        return None

    # -- playlist handling ----------------------------------------------
    def on_playlist(self, url, text, base, start_sec=None):
        kind, info = parse_playlist(text, base)
        if kind == "master":
            # top-level manifest always has one (sometimes several) variants
            for u in info[:6]:
                self.prefetch(u)
            return
        if kind != "media" or not info:
            return
        for u in URI_RE.findall(text):
            self.prefetch(urljoin(base, u))       # AES keys / maps
        with self.lock:
            if self.media_playlist == url and self.media:
                # duplicate playlist request: keep current window, just top up
                pass
            else:
                self.media_playlist = url
                self.media = list(info)
                self.media_idx = {u: i for i, (u, _) in enumerate(info)}
                st = self.start_sec if self.start_sec is not None else (
                    float(start_sec) if start_sec is not None else 0.0)
                self.start_sec = None
                acc = 0.0
                pick = 0
                for i, (u, d) in enumerate(info):
                    if st < acc + d:
                        pick = i
                        break
                    acc += d
                else:
                    pick = max(0, len(info) - 1)
                self.base = pick
        self.ensure()

    def note_request(self, url):
        found = False
        with self.lock:
            i = self.media_idx.get(url)
            if i is not None:
                self.base = i
                found = True
        if found:
            self.ensure()

    def ensure(self):
        with self.lock:
            arr = [u for u, _ in self.media[self.base:self.base + self.depth]]
        for u in arr:
            self.prefetch(u)

    def set_start_sec(self, sec):
        try:
            self.start_sec = max(0.0, float(sec or 0))
            if self.start_sec < 0.5:
                self.start_sec = 0.0
        except Exception:
            self.start_sec = 0.0

    def stop(self):
        with self.lock:
            for f in self.inflight.values():
                try:
                    f.event.set()
                except Exception:
                    pass
        try: self.pool.close()
        except Exception: pass


class _Proxy(object):
    def __init__(self, referer=""):
        self.referer = referer or ""
        self.server = None
        self.port = 0
        self.pf = _Prefetch(referer)
        self.live_mode = False


class _Handler(BaseHTTPRequestHandler):
    proxy = None
    # HTTP/1.0 by default → connection closes after body, which keeps
    # streaming responses simple for ffmpeg even when upstream has no length.
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        pass

    def _err(self, code, text):
        b = (text or "").encode("utf-8", "ignore")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        except Exception:
            pass

    def _p(self, target):
        return "/p?u=" + quote(target, safe="")

    def _send_cached(self, ent, target, head=False):
        data, ctype, final = ent
        if not head and data.lstrip().startswith(b"#EXTM3U"):
            text = data.decode("utf-8-sig", "ignore")
            pf = getattr(self.proxy, "pf", None)
            if pf is not None:
                pf.on_playlist(target, text, final)
            body = rewrite_playlist(text, final, "/p?u=").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "none")
        self.send_header("Cache-Control", "max-age=300")
        self.send_header("Connection", "close")
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def do_HEAD(self):
        return self.do_GET(head=True)

    def do_GET(self, head=False):
        try:
            u = urlsplit(self.path)
            if u.path == "/health":
                return self._err(200, "tvbox-mediaproxy")
            if u.path != "/p":
                return self._err(404, "not found")
            qs = parse_qs(u.query)
            if "u" not in qs:
                return self._err(400, "missing u")
            target = qs["u"][0]
            if not target.lower().startswith(("http://", "https://")):
                return self._err(400, "bad url")
            rng = self.headers.get("Range")
            pf = getattr(self.proxy, "pf", None)
            live_mode = bool(getattr(self.proxy, "live_mode", False))
            # ---- HLS rolling read-ahead cache ----------------------------
            if pf is not None and not rng and not live_mode:
                pf.note_request(target)
                if pf.is_known(target):
                    ent = pf.wait_get(target, timeout=32)
                    if ent is not None:
                        return self._send_cached(ent, target, head=head)
                    # prefetch failed: fall through to the normal live fetch
            headers = {"User-Agent": UA, "Accept": "*/*",
                       "Accept-Language": "zh-CN,zh;q=0.9",
                       "Accept-Encoding": "identity"}
            ref = (qs.get("r") or [self.proxy.referer if self.proxy else ""])[0]
            if ref:
                headers["Referer"] = ref
            if rng:
                headers["Range"] = rng
            req = Request(_ascii_url(target), headers=headers)
            try:
                resp = urlopen(req, timeout=(5 if live_mode else 25), context=CTX)
            except HTTPError as e:
                return self._err(502, "upstream HTTP %s" % e.code)
            except (URLError, Exception) as e:
                return self._err(502, "upstream: %s" % str(e)[:140])
            try:
                status = getattr(resp, "status", 200) or 200
                final = resp.geturl() or target
                ctype = resp.headers.get("Content-Type", "")
                low = final.lower().split("?")[0]
                first = resp.read(8192) if not head else b""
                playlist = (first.lstrip().startswith(b"#EXTM3U") or
                            "mpegurl" in ctype.lower() or
                            low.endswith(".m3u8") or low.endswith(".m3u"))
                if playlist and not head:
                    rest = resp.read()
                    raw = first + rest
                    text = raw.decode("utf-8-sig", "ignore")
                    if pf is not None and not live_mode:
                        pf.known.add(target)
                        pf.on_playlist(target, text, final)
                    body = rewrite_playlist(text, final, "/p?u=").encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                # Non-playlist: stream (preserve 206 / Content-Range for seeks).
                self.send_response(status)
                ct = ctype or "application/octet-stream"
                self.send_header("Content-Type", ct)
                for h in ("Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
                    if resp.headers.get(h):
                        self.send_header(h, resp.headers.get(h))
                cl = resp.headers.get("Content-Length")
                if cl:
                    self.send_header("Content-Length", cl)
                self.send_header("Connection", "close")
                self.end_headers()
                if head:
                    return
                if first:
                    self.wfile.write(first)
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    try: self.wfile.flush()
                    except Exception: pass
            finally:
                try: resp.close()
                except Exception: pass
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self._err(502, "proxy: %s" % str(e)[:140])
            except Exception:
                pass


class MediaProxy(object):
    def __init__(self, referer=""):
        self.p = _Proxy(referer)
        h = type("BoundProxyHandler", (_Handler,), {"proxy": self.p})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), h)
        self.server.daemon_threads = True
        self.p.server = self.server
        self.p.port = self.server.server_address[1]
        self.port = self.p.port
        self.t = threading.Thread(target=self.server.serve_forever,
                                  kwargs={"poll_interval": 0.2}, daemon=True)
        self.t.start()

    @property
    def live_mode(self):
        return bool(getattr(self.p, "live_mode", False))

    @live_mode.setter
    def live_mode(self, value):
        self.p.live_mode = bool(value)

    def url_for(self, url):
        return "http://127.0.0.1:%d/p?u=%s" % (self.port, quote(url, safe=""))

    def set_start_sec(self, sec):
        self.p.pf.set_start_sec(sec)

    def prefetch(self, url):
        self.p.pf.prefetch(url)

    def stop(self):
        try: self.p.pf.stop()
        except Exception: pass
        try: self.server.shutdown()
        except Exception: pass
        try: self.server.server_close()
        except Exception: pass
