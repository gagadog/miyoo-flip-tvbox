# -*- coding: utf-8 -*-
"""Small stdlib HTTP helpers for the TVBox engine.

Works on the CPython 3.9 embedded in Miyoo Flip's QtBrowser runtime.  SSL
verification is deliberately disabled: the runtime has no system CA bundle and
the public MacCMS endpoints frequently use mismatched certificates.  This is a
media browser, not a place where credentials are sent.
"""
import gzip
import re
import socket
import ssl
import time
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl, quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError


UA = ("Mozilla/5.0 (Linux; Android 9; MIYOO Flip) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
_SSL = ssl._create_unverified_context()


class FetchError(Exception):
    def __init__(self, message, code=None, elapsed=None):
        Exception.__init__(self, message)
        self.code = code
        self.elapsed = elapsed

    def short(self):
        msg = str(self)
        if self.code:
            return "HTTP %s" % self.code
        return msg[:60]


def _clean_bytes(raw, ctype):
    """Decompress and decode a response body, tolerating broken charset tags."""
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    charset = ""
    m = re.search(r"charset\s*=\s*[\"']?([\w-]+)", ctype or "", re.I)
    if m:
        charset = m.group(1).lower()
    # Sniff a meta charset in the first few KB as a second hint.
    if not charset:
        m = re.search(br"<meta[^>]+charset\s*=\s*[\"']?([\w-]+)", raw[:4096], re.I)
        if m:
            charset = m.group(1).decode("ascii", "ignore").lower()
    encs = []
    if charset:
        encs.append(charset)
    encs += ["utf-8-sig", "utf-8", "gb18030", "big5"]
    for enc in encs:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "ignore")


def _get_direct(url, timeout=10, headers=None, referer="", ua="", max_bytes=16 * 1024 * 1024):
    """GET a URL -> dict(raw, text, status, url, headers, elapsed).

    Only http(s) is accepted.  Bodies are capped to keep a misbehaving host
    from eating the handheld's 2 GB of RAM.
    """
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        raise FetchError("unsupported url")
    h = {
        "User-Agent": ua or UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Encoding": "gzip",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    if referer:
        h["Referer"] = referer
    if headers:
        h.update(headers)
    req = Request(url, headers=h)
    started = time.time()
    try:
        with urlopen(req, timeout=timeout, context=_SSL) as r:
            raw = r.read(max_bytes + 1)
            status = r.getcode()
            final = r.geturl()
            ctype = r.headers.get("Content-Type", "")
        if len(raw) > max_bytes:
            raise FetchError("response too large")
    except HTTPError as e:
        elapsed = time.time() - started
        try:
            raw = e.read(64 * 1024)
        except Exception:
            raw = b""
        ctype = e.headers.get("Content-Type", "") if e.headers else ""
        text = _clean_bytes(raw, ctype) if raw else ""
        raise FetchError("HTTP %s: %s" % (e.code, text[:80].replace("\n", " ")),
                         code=e.code, elapsed=elapsed)
    except (socket.timeout, TimeoutError):
        raise FetchError("timeout", elapsed=time.time() - started)
    except URLError as e:
        reason = getattr(e, "reason", e)
        msg = str(reason)
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in msg:
            msg = "timeout"
        elif "Name or service" in msg or "getaddrinfo" in msg or "11001" in msg:
            msg = "DNS failed"
        elif "refused" in msg:
            msg = "connection refused"
        elif "CERTIFICATE" in msg or "certificate" in msg or "SSL" in msg:
            msg = "SSL failed"
        raise FetchError(msg[:80], elapsed=time.time() - started)
    except (ValueError, OSError) as e:
        raise FetchError(str(e)[:80], elapsed=time.time() - started)
    elapsed = time.time() - started
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    return {
        "raw": raw,
        "text": _clean_bytes(raw, ctype),
        "status": status,
        "url": final,
        "headers": dict(r.headers.items()),
        "elapsed": elapsed,
    }


def _ascii_url(url):
    """IDNA host + percent-encode non-ASCII path/query (urllib requires it)."""
    try:
        p = urlsplit(url)
        host = p.hostname or ""
        try:
            host = host.encode("idna").decode("ascii")
        except Exception:
            pass
        netloc = host
        if p.port:
            netloc += ":%d" % p.port
        if p.username:
            netloc = p.username + ("@" if not p.password else ":") + \
                     (p.password or "") + "@" + netloc
        path = quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = quote(p.query, safe="=&%/:?@!$'()*+,;~-._[]")
        return urlunsplit((p.scheme, netloc, path, query, p.fragment))
    except Exception:
        return url


def _gh_mirror(url):
    """raw.githubusercontent.com -> jsDelivr (much faster from the Flip)."""
    try:
        p = urlsplit(url)
        if p.hostname == "raw.githubusercontent.com":
            seg = p.path.lstrip("/").split("/", 3)
            if len(seg) == 4 and all(seg[:3]):
                return "https://cdn.jsdelivr.net/gh/%s/%s@%s/%s" % (
                    seg[0], seg[1], seg[2], seg[3])
    except Exception:
        pass
    return None


def get(url, timeout=10, headers=None, referer="", ua="", max_bytes=16 * 1024 * 1024):
    """GET with the best-for-Flip transport.

    raw.githubusercontent.com is fetched from jsDelivr first (large configs
    can time out over raw GitHub on the Flip while jsDelivr is much faster);
    the original URL stays as a fallback.  All other hosts are fetched
    directly.
    """
    u = _ascii_url(url)
    urls = []
    m = _gh_mirror(u)
    if m:
        urls.append(m)
    urls.append(u)
    last = None
    for i, candidate in enumerate(urls):
        try:
            return _get_direct(candidate, timeout=timeout, headers=headers,
                               referer=referer, ua=ua, max_bytes=max_bytes)
        except FetchError as e:
            last = e
            continue
    if last:
        raise last
    raise FetchError("bad url")


# ---------------------------------------------------------------------------
# URLs


def api_url(base, params, format_hint=""):
    """Join query params to a MacCMS API base.

    TVBox configs come in both shapes ``/api.php/provide/vod/`` and
    ``/api.php/provide/vod?ac=list``.  Query keys that belong to a previous
    query are replaced rather than duplicated.  ``apijson`` endpoints in the
    wild default to XML unless ``at=json`` is explicit.
    """
    base = (base or "").strip()
    if not base:
        return ""
    parts = urlsplit(base)
    existing = dict(parse_qsl(parts.query, keep_blank_values=True))
    for k in ("ac", "pg", "t", "wd", "ids", "at"):
        existing.pop(k, None)
    q = dict(existing)
    if "apijson" in parts.path.lower() and "at" not in base.lower():
        q["at"] = "json"
    q.update(params or {})
    qs = urlencode(q, doseq=True)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, qs, ""))


def clean_base(api, format_hint=""):
    """Normalize a MacCMS site API: strip control query and trailing junk."""
    api = (api or "").strip().replace("&amp;", "&")
    if not api:
        return ""
    parts = urlsplit(api)
    q = dict(parse_qsl(parts.query, keep_blank_values=True))
    for k in ("ac", "pg", "t", "wd", "ids"):
        q.pop(k, None)
    # /at/xml/ in the path means XML; leave it untouched.  at=json in query
    # is kept, because some apijson endpoints require it.
    qs = urlencode(q)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, qs, ""))


def join_relative(url, base):
    """Resolve ./ / ../ and root-relative URLs against a config URL."""
    try:
        from urllib.parse import urljoin
        return urljoin(base or "", url)
    except Exception:
        return url


def is_http(url):
    return isinstance(url, str) and url.lower().startswith(("http://", "https://"))
