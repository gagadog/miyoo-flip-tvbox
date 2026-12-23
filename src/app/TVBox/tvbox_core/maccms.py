# -*- coding: utf-8 -*-
"""MacCMS (苹果CMS V10) JSON / XML client used by the TVBox engine.

Implements the parts TVBox uses for site types 0 and 1:
  * class list        ac=list
  * category listing  ac=detail&t=<type_id>&pg=<page>
  * search            ac=detail&wd=<word>&pg=<page>
  * detail + episodes  ac=detail&ids=<vod_id>

Both wire formats are normalised into the same small dicts for the UI.
"""
import html
import json
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urlsplit

from .http import get, api_url, clean_base, FetchError


# ---- text helpers ---------------------------------------------------------

def clean_text(value, keep_newlines=True):
    if value is None:
        return ""
    s = html.unescape(str(value))
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = s.replace("\u00a0", " ")
    if keep_newlines:
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.split("\n")]
        return "\n".join([ln for ln in lines if ln]).strip()
    return re.sub(r"\s+", " ", s).strip()


def clean_name(value):
    return re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip()


def load_json(text):
    """Tolerant JSON loader (BOM, ballast before/after the object)."""
    if not text:
        raise ValueError("empty body")
    t = text.strip().lstrip("\ufeff").strip()
    try:
        return json.loads(t)
    except Exception:
        pass
    a, b = t.find("{"), t.rfind("}")
    if a >= 0 and b > a:
        try:
            return json.loads(t[a:b + 1])
        except Exception:
            pass
    # Comment / trailing comma tolerant fallback, only used when plain
    # json.loads failed.  Never touches strings: a tiny state machine.
    out, i, n, instr, esc = [], 0, len(t), False, False
    while i < n:
        c = t[i]
        if instr:
            if c == "\n" or c == "\r":
                # Some TVBox configs wrap Chinese inside a string with a real
                # newline (e.g. "优\n酷").  A literal newline is illegal JSON;
                # replace it with a space so the document becomes parseable.
                out.append(" ")
                i += 1
                continue
            out.append(c)
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                instr = False
            i += 1
            continue
        if c == '"':
            instr = True
            out.append(c)
            i += 1
        elif c == "/" and i + 1 < n and t[i + 1] == "/":
            j = t.find("\n", i)
            i = n if j < 0 else j
        elif c == "/" and i + 1 < n and t[i + 1] == "*":
            j = t.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif c == "#":
            # Some 猫影视/CatVod-style configs use whole-line "#" or "##"
            # headings.  Outside strings '#' is not valid JSON, so treat it
            # as a line comment.
            j = t.find("\n", i)
            i = n if j < 0 else j
        else:
            out.append(c)
            i += 1
    cleaned = "".join(out)
    cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)
    return json.loads(cleaned)


# ---- episodes -------------------------------------------------------------

_DIRECT_MEDIA_RE = re.compile(r"\.(?:m3u8|m3u|mp4|m4v|flv|ts|webm|mkv|mov)$", re.I)


def is_direct_media_url(url):
    """True when a MacCMS episode URL looks like a direct media resource.

    Many MacCMS sources publish several lines: some are real .m3u8/.mp4 URLs,
    others are HTML player/share pages (e.g. /play/xxx, /share/xxx).  Only
    the former can be handed to mpv.  Query strings and unicode paths are
    ignored for the extension test.
    """
    try:
        path = unquote(urlsplit(str(url or "").strip()).path).lower()
        return bool(_DIRECT_MEDIA_RE.search(path))
    except Exception:
        return False


def parse_play_lines(play_from, play_url):
    """'线路1$$$线路2' + '第1集$url#第2集$url' -> [{name, episodes:[...]}]"""
    froms = [x.strip() for x in str(play_from or "").split("$$$")]
    groups = str(play_url or "").split("$$$")
    lines = []
    for idx, group in enumerate(groups):
        line_name = clean_text(froms[idx], False) if idx < len(froms) else ""
        line_name = line_name or "线路%d" % (idx + 1)
        episodes = []
        for seg in group.split("#"):
            seg = html.unescape(seg).strip()
            if not seg:
                continue
            if "$" in seg:
                ep_name, ep_url = seg.split("$", 1)
                ep_name = clean_text(ep_name, False)
                ep_url = html.unescape(ep_url).strip()
            else:
                ep_name, ep_url = "", seg
            if not ep_url or not re.match(r"(?i)^https?://", ep_url):
                continue
            ep_name = ep_name or "第%d集" % (len(episodes) + 1)
            episodes.append({"name": ep_name, "url": ep_url,
                             "idx": len(episodes) + 1})
        if episodes:
            lines.append({"idx": idx, "name": line_name,
                          "episodes": episodes,
                          "direct": any(is_direct_media_url(e.get("url")) for e in episodes)})
    return lines


def norm_vod(raw, sid, source_name="", with_lines=False):
    if not isinstance(raw, dict):
        return None
    vid = str(raw.get("vod_id") or raw.get("id") or "").strip()
    name = clean_name(raw.get("vod_name") or raw.get("name"))
    if not vid or not name:
        return None
    out = {
        "sid": sid,
        "source": source_name,
        "id": vid,
        "name": name,
        "pic": str(raw.get("vod_pic") or raw.get("pic") or "").strip(),
        "remarks": clean_text(raw.get("vod_remarks") or raw.get("note"), False),
        "year": str(raw.get("vod_year") or raw.get("year") or "").strip(),
        "area": clean_text(raw.get("vod_area") or raw.get("area"), False),
        "type": clean_text(raw.get("type_name") or raw.get("type"), False),
        "lang": clean_text(raw.get("vod_lang") or raw.get("lang"), False),
        "actor": clean_text(raw.get("vod_actor") or raw.get("actor"), False),
        "director": clean_text(raw.get("vod_director") or raw.get("director"), False),
        "content": clean_text(raw.get("vod_content") or raw.get("des")),
        "lines": [],
    }
    pf = raw.get("vod_play_from", raw.get("play_from", ""))
    pu = raw.get("vod_play_url", raw.get("play_url", ""))
    if isinstance(pf, list):
        pf = "$$$".join(str(x) for x in pf)
    if isinstance(pu, list):
        pu = "$$$".join(str(x) for x in pu)
    out["_pf"] = str(pf or "")
    out["_pu"] = str(pu or "")
    if with_lines:
        out["lines"] = parse_play_lines(pf, pu)
        out.pop("_pf", None)
        out.pop("_pu", None)
    return out


def slim_card(v):
    """Strip heavy fields before sending a list to the WebEngine UI."""
    if not v:
        return v
    v = dict(v)
    v.pop("_pf", None)
    v.pop("_pu", None)
    v.pop("lines", None)
    if len(v.get("content") or "") > 180:
        v["content"] = v["content"][:180].rstrip() + "…"
    return v


# ---- XML parsing ----------------------------------------------------------

def _txt(el, tag):
    c = el.find(tag)
    if c is not None and c.text:
        return c.text
    return ""


def parse_xml(text):
    text = (text or "").strip().lstrip("\ufeff")
    a = text.find("<")
    if a > 0:
        text = text[a:]
    # strip illegal XML control chars
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    root = ET.fromstring(text)
    out = {"class": [], "list": [], "page": 1, "pagecount": 1, "total": 0}
    listel = root.find("list")
    if listel is not None:
        try:
            out["page"] = int(listel.attrib.get("page", "1"))
            out["pagecount"] = int(listel.attrib.get("pagecount", "1") or 1)
            out["total"] = int(listel.attrib.get("recordcount", "0") or 0)
        except Exception:
            pass
        for video in listel.findall("video"):
            dd = []
            froms = []
            dl = video.find("dl")
            if dl is not None:
                for item in dl.findall("dd"):
                    froms.append(item.attrib.get("flag", ""))
                    dd.append(item.text or "")
            raw = {
                "vod_id": _txt(video, "id"),
                "vod_name": _txt(video, "name"),
                "vod_pic": _txt(video, "pic"),
                "vod_remarks": _txt(video, "note"),
                "vod_year": _txt(video, "year"),
                "vod_area": _txt(video, "area"),
                "vod_lang": _txt(video, "lang"),
                "vod_actor": _txt(video, "actor"),
                "vod_director": _txt(video, "director"),
                "type_name": _txt(video, "type"),
                "vod_content": _txt(video, "des"),
                "vod_play_from": "$$$".join(froms),
                "vod_play_url": "$$$".join(dd),
            }
            out["list"].append(raw)
    cls = root.find("class")
    if cls is not None:
        for ty in cls.findall("ty"):
            try:
                tid = ty.attrib.get("id", "")
                pid = ty.attrib.get("pid", ty.attrib.get("type_pid", "0"))
                out["class"].append({"type_id": tid, "type_name": (ty.text or "").strip(),
                                     "type_pid": pid})
            except Exception:
                pass
    return out


def parse_json_doc(data):
    if isinstance(data, list):
        data = {"list": data}
    if not isinstance(data, dict):
        raise ValueError("unexpected response")
    if str(data.get("code", "1")) not in ("1", "200"):
        # some sites return code 1 as int, some no code; reject only when clear
        if data.get("msg") or data.get("message"):
            raise ValueError(str(data.get("msg") or data.get("message"))[:60])
    def as_int(v, d=1):
        try:
            return int(v)
        except Exception:
            return d
    out = {
        "class": data.get("class") or [],
        "list": data.get("list") or [],
        "page": as_int(data.get("page"), 1),
        "pagecount": as_int(data.get("pagecount"), 1),
        "total": as_int(data.get("total"), 0),
    }
    return out


# ---- requests -------------------------------------------------------------

def _endpoint(source):
    return source.get("api") or source.get("base") or ""


def _mode(source):
    return (source.get("format") or ("xml" if "/at/xml" in _endpoint(source).lower() else "json"))


def request(source, params, timeout=None, referer=""):
    base = _endpoint(source)
    fmt = _mode(source)
    if fmt == "xml":
        url = api_url(base, params)
    else:
        url = api_url(base, params)
    timeout = float(timeout or source.get("timeout") or 8)
    if timeout <= 0:
        timeout = 8
    res = get(url, timeout=timeout, referer=referer)
    text = res["text"]
    stripped = text.lstrip()
    try:
        if fmt == "xml" or stripped.startswith("<"):
            doc = parse_xml(stripped)
        else:
            doc = parse_json_doc(load_json(text))
    except Exception as e:
        head = re.sub(r"\s+", " ", stripped[:80])
        raise FetchError("bad %s (%s): %s" % (fmt, str(e)[:50], head), elapsed=res["elapsed"])
    doc["_url"] = url
    doc["_elapsed"] = res["elapsed"]
    return doc


def get_classes(source, timeout=None):
    """Return ([{type_id,type_name,type_pid}], elapsed)."""
    doc = request(source, {"ac": "list"}, timeout=timeout)
    out = []
    seen = set()
    for c in doc.get("class") or []:
        if not isinstance(c, dict):
            continue
        tid = str(c.get("type_id", c.get("id", ""))).strip()
        name = clean_text(c.get("type_name", c.get("name", "")), False)
        if not tid or not name:
            continue
        if tid in seen:
            continue
        seen.add(tid)
        out.append({"type_id": tid, "type_name": name,
                    "type_pid": str(c.get("type_pid", "0") or "0")})
    if not out and doc.get("list"):
        # Some endpoints don't answer ac=list properly; derive classes from
        # the items' type fields as a last-resort fallback.
        seen2 = set()
        for r in doc["list"]:
            if isinstance(r, dict):
                tid = str(r.get("type_id", "")).strip()
                name = clean_text(r.get("type_name", ""), False)
                if tid and name and tid not in seen2:
                    seen2.add(tid)
                    out.append({"type_id": tid, "type_name": name, "type_pid": "0"})
    return out, doc.get("_elapsed") or 0


def get_page(source, sid, type_id=None, page=1, keyword=None, timeout=None):
    params = {"ac": "detail", "pg": int(page or 1)}
    if keyword is not None and keyword != "":
        params["wd"] = keyword
    elif type_id is not None and str(type_id) != "":
        params["t"] = type_id
    doc = request(source, params, timeout=timeout)
    items = []
    for raw in doc.get("list") or []:
        v = norm_vod(raw, sid, source.get("name", ""), with_lines=False)
        if v:
            items.append(slim_card(v))
    return {"items": items, "page": doc.get("page", page),
            "pagecount": doc.get("pagecount", 1), "total": doc.get("total", 0),
            "elapsed": round(doc.get("_elapsed") or 0, 2), "url": doc.get("_url", "")}


def get_detail(source, sid, vid, timeout=None):
    doc = request(source, {"ac": "detail", "ids": str(vid)}, timeout=timeout)
    lst = doc.get("list") or []
    chosen = None
    for raw in lst:
        if str(raw.get("vod_id", raw.get("id", ""))) == str(vid):
            chosen = raw
            break
    if chosen is None and lst:
        chosen = lst[0]
    if chosen is None:
        raise FetchError("detail empty")
    v = norm_vod(chosen, sid, source.get("name", ""), with_lines=True)
    if not v:
        raise FetchError("detail invalid")
    return v


def describe_error(exc):
    if isinstance(exc, FetchError):
        return exc.short()
    if isinstance(exc, (ValueError, KeyError)):
        return str(exc)[:60]
    return (str(exc) or exc.__class__.__name__)[:60]
