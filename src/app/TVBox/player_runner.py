#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run the MPV player between two TVBox UI sessions.

This intentionally uses the FFmpeg 4.4 build from the user's Kodi package for
RKMPP hardware decoding ("Using hardware decoding (rkmpp-copy)").  Kodi's
FFmpeg has no TLS protocol, so all media goes through a tiny localhost HTTP
bridge (tvsbox_core.mediaproxy) which handles HTTPS and HLS rewriting.

The same miyoo-inputd daemon that drives the UI keeps running during playback;
we re-bind its Unix datagram socket and translate A/B/dpad commands into MPV
JSON IPC commands.  No gptokeyb / uinput layer is needed.
"""
import json
import math
import os
import select
import socket
import subprocess
import sys
import time
import traceback
from urllib.parse import urlsplit

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
RUN = os.path.join(BASE, "data", "run")
SPEC = os.path.join(RUN, "play.spec.json")
RES = os.path.join(RUN, "play_result.json")
PL = os.path.join(RUN, "playlist.m3u")
MPV = os.path.join(BASE, "player", "mpv")
KODILIB = os.path.join(BASE, "player", "kodilib")
MPVLIB = os.path.join(BASE, "player", "mpvlib")
VIN_SOCK = "/tmp/qtbrowser.sock"


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def one_line(s):
    return (s or "").replace("\r", " ").replace("\n", " ").strip()


# ---- ASS vector helpers for the graphical player OSD ---------------------
# mpv's osd-overlay(ass-events) accepts ASS drawing commands: these draw real
# rounded cards, progress bars, knobs, buttons, icons and spinner dots rather
# than monospaced text lines.
def _ass_bgr(rgb):
    rgb = (rgb or "000000").strip().lstrip("#")
    return (rgb[4:6] + rgb[2:4] + rgb[0:2]).upper()


def _ass_rr_path(x, y, w, h, r=0):
    if r <= 0:
        return "m %.1f %.1f l %.1f %.1f %.1f %.1f %.1f %.1f" % (
            x, y, x + w, y, x + w, y + h, x, y + h)
    r = min(float(r), w / 2.0, h / 2.0)
    c = r * 0.5523
    out = "m %.1f %.1f l %.1f %.1f " % (x + r, y, x + w - r, y)
    out += "b %.1f %.1f %.1f %.1f %.1f %.1f " % (x + w - r + c, y, x + w, y + r - c, x + w, y + r)
    out += "l %.1f %.1f " % (x + w, y + h - r)
    out += "b %.1f %.1f %.1f %.1f %.1f %.1f " % (x + w, y + h - r + c, x + w - r + c, y + h, x + w - r, y + h)
    out += "l %.1f %.1f " % (x + r, y + h)
    out += "b %.1f %.1f %.1f %.1f %.1f %.1f " % (x + r - c, y + h, x, y + h - r + c, x, y + h - r)
    out += "l %.1f %.1f " % (x, y + r)
    out += "b %.1f %.1f %.1f %.1f %.1f %.1f" % (x, y + r - c, x + r - c, y, x + r, y)
    return out


def _ass_circle_path(cx, cy, r, n=20):
    pts = []
    for i in range(n):
        a = 2.0 * math.pi * i / n
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return _ass_poly_path(pts)


def _ass_poly_path(points):
    out = "m %.1f %.1f " % (points[0][0], points[0][1])
    for x, y in points[1:]:
        out += "l %.1f %.1f " % (x, y)
    return out.rstrip()


def _ass_shape(path, rgb, alpha="00", border=0, border_rgb=None):
    tag = "{\\an7\\pos(0,0)\\p1\\shad0\\1c&H%s&\\1a&H%s&" % (_ass_bgr(rgb), alpha)
    if border:
        tag += "\\bord%d\\3c&H%s&\\3a&H00&" % (border, _ass_bgr(border_rgb or rgb))
    else:
        tag += "\\bord0"
    return tag + "}" + path


def _ass_text(text, x, y, size, rgb="F4F8FF", bold=False, align=7, alpha="00"):
    style = "{\\an%d\\pos(%.1f,%.1f)\\fs%d\\b%d\\shad0\\bord1.5\\3c&H000000&\\1c&H%s&\\1a&H%s&}" % (
        align, x, y, size, 1 if bold else 0, _ass_bgr(rgb), alpha)
    return style + str(text or "")


def _ass_safe(text):
    # Braces would start an ASS override block; backslashes are tag escapes.
    return one_line(text).replace("\\", "＼").replace("{", "｛").replace("}", "｝")


class Player(object):
    def __init__(self, spec, proxy):
        self.spec = spec
        self.proxy = proxy
        self.proc = None
        self.ipc = None
        self.vin = None
        self.ipc_path = "/tmp/tvb-mpv-%d.sock" % os.getpid()
        self.buf = b""
        self.reqid = 0
        self.pending = {}
        self.props = {}
        self.next_query = 0.0
        self.user_quit = False
        self.force_quit = False
        self._quit_since = 0.0
        self.eof_natural = False
        self._eof_since = 0.0
        self.last_error = ""
        self.log_path = os.path.join(RUN, "mpv.log")
        self.log_f = None
        # lightweight player OSD UI state
        self.panel_open = False
        self.speed_options = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0)
        self._started = False            # time-pos seen at least once
        self._buffering = False
        self._osd_state = {}             # overlay id -> current ASS data
        self._ov_dirty = True
        # ---- live TV mode (A=channel guide, Up/Down=zap) ------------------
        self.live = (spec.get("kind") == "live")
        self.live_channels = (spec.get("channels") or spec.get("episodes") or []) if self.live else []
        try:
            self.live_idx = int(spec.get("channel_idx", spec.get("ep_idx", 0)) or 0)
        except Exception:
            self.live_idx = 0
        if self.live and (self.live_idx < 0 or self.live_idx >= len(self.live_channels)):
            self.live_idx = 0
        self.live_sel = self.live_idx
        self.live_groups = []
        self._live_group_sel = 0
        self._live_last_by_group = {}
        self._live_banner_until = 0.0
        self._live_switching = False
        self._live_switch_at = 0.0
        self._live_probing = False
        self._live_bad_hosts = set()
        self._live_good_hosts = set()
        if self.live:
            seen_groups = {}
            for i, c in enumerate(self.live_channels):
                g = c.get("group") or "未分组"
                if g not in seen_groups:
                    seen_groups[g] = len(self.live_groups)
                    self.live_groups.append({"name": g, "indices": []})
                self.live_groups[seen_groups[g]]["indices"].append(i)
            cur_g = self.live_channels[self.live_idx].get("group") if self.live_channels else ""
            for gi, grp in enumerate(self.live_groups):
                if grp["name"] == (cur_g or "未分组"):
                    self._live_group_sel = gi
                    break

    # -- IPC helpers ---------------------------------------------------
    def send(self, command):
        if not self.ipc:
            return
        self.reqid += 1
        obj = {"command": command, "request_id": self.reqid}
        try:
            self.ipc.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        except Exception:
            pass

    def query_all(self):
        for p in ("time-pos", "duration", "hwdec-current", "video-codec",
                  "audio-codec", "playlist-playing-pos", "playlist-count", "pause",
                  "paused-for-cache", "cache-buffering-state", "speed", "media-title",
                  "eof-reached"):
            self.reqid += 1
            obj = {"command": ["get_property", p], "request_id": self.reqid}
            self.pending[self.reqid] = p
            try:
                self.ipc.sendall((json.dumps(obj) + "\n").encode("utf-8"))
            except Exception:
                pass

    def read_ipc(self):
        try:
            data = self.ipc.recv(65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            return
        if not data:
            return
        self.buf += data
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            try:
                msg = json.loads(line.decode("utf-8", "ignore"))
            except Exception:
                continue
            rid = msg.get("request_id")
            name = self.pending.pop(rid, None) if rid is not None else None
            if name is not None and msg.get("error") == "success":
                self.props[name] = msg.get("data")
            err = msg.get("error")
            if err not in (None, "success") and name is None:
                # Command failures (e.g. a bad osd-overlay argument) are
                # otherwise silent; property-unavailable replies are normal
                # while mpv is still loading and stay quiet.
                print("[runner] ipc command error req=%s: %s" % (rid, err), flush=True)

    def show_status(self):
        hw = self.props.get("hwdec-current") or self.props.get("hwdec") or "?"
        vc = self.props.get("video-codec") or "?"
        tp = self.props.get("time-pos") or 0
        du = self.props.get("duration") or 0
        txt = ("硬解: %s\n视频: %s\n%.1f / %.1f 秒\n\n"
               "A 暂停 · B 退出 · ←→ 快退/进 10 秒\n↑↓ 音量 · X 下一集 · Y 字幕\n"
               "SELECT 截图 · START 信息 · SELECT+START 强退" % (hw, vc, tp, du))
        self.send(["show-text", txt, "3500"])
        print("[runner] show-status hw=%s codec=%s %.1f/%.1f" % (hw, vc, tp, du), flush=True)

    def screenshot(self):
        d = os.path.join(BASE, "data", "screenshots")
        try: os.makedirs(d, exist_ok=True)
        except Exception: pass
        p = os.path.join(d, "tvbox_%s.png" % time.strftime("%Y%m%d_%H%M%S"))
        # "window" includes the scaled video + OSD + subtitles; "subtitles"
        # could not be saved by this SDL video output (the OSD is our player UI).
        self.send(["screenshot-to-file", p, "window"])
        self.send(["show-text", "截图已保存: " + os.path.basename(p), "2200"])
        print("[runner] screenshot -> %s" % p, flush=True)

    # ---- graphical player OSD (ASS vector overlays) -------------------
    @staticmethod
    def _fmt_time(sec):
        try:
            sec = max(0, int(float(sec or 0)))
        except Exception:
            sec = 0
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        return ("%d:%02d:%02d" % (h, m, s)) if h else ("%02d:%02d" % (m, s))

    @staticmethod
    def _fmt_speed(v):
        try:
            v = float(v)
        except Exception:
            v = 1.0
        return ("%.2f" % v).rstrip("0").rstrip(".") + "×"

    def _status_text(self):
        if self._buffering:
            pct = self.props.get("cache-buffering-state")
            try:
                pct = int(round(float(pct)))
                return "缓冲中 %d%%" % pct
            except Exception:
                return "缓冲中"
        if self.props.get("pause"):
            return "已暂停"
        return "正在播放"

    def _ass_panel(self):
        """Kodi/WiliWili-ish bottom control card, drawn with ASS vectors."""
        raw_title = one_line(self.props.get("media-title") or self.spec.get("title") or
                             self.spec.get("name") or "TVBox")
        title = _ass_safe(raw_title)
        if len(title) > 24:
            title = title[:23] + "…"
        tp = self.props.get("time-pos") or 0
        du = self.props.get("duration") or 0
        try: tp = max(0.0, float(tp))
        except Exception: tp = 0.0
        try: du = max(0.0, float(du))
        except Exception: du = 0.0
        frac = (tp / du) if du > 0 else 0.0
        frac = max(0.0, min(1.0, frac))
        speed = self.props.get("speed") or 1.0
        try: cur = float(speed)
        except Exception: cur = 1.0
        vals = list(self.speed_options)
        sel = min(range(len(vals)), key=lambda k: abs(vals[k] - cur))
        paused = bool(self.props.get("pause"))
        status = self._status_text()
        status_rgb = "71D4FF" if self._buffering else ("FFB14A" if paused else "86E3A7")

        px, py, pw, ph = 24, 268, 592, 186
        lines = []
        # translucent backdrop
        lines.append(_ass_shape(_ass_rr_path(0, 0, 640, 480), "000000", "66"))
        # glass-like control card with border + warm accent stripe
        lines.append(_ass_shape(_ass_rr_path(px, py, pw, ph, 18), "0F1E31", "00", 2, "335573"))
        lines.append(_ass_shape(_ass_rr_path(px + 2, py + 15, 6, ph - 30, 3), "FFB14A", "00"))
        # title + time
        lines.append(_ass_text(title, px + 20, py + 10, 22, "F4F8FF", True))
        lines.append(_ass_text("%s / %s" % (self._fmt_time(tp), self._fmt_time(du)),
                               px + pw - 16, py + 13, 16, "B8C8DB", False, 9))
        # progress track, fill, knob
        bx, by, bw, bh = px + 24, py + 46, pw - 48, 10
        lines.append(_ass_shape(_ass_rr_path(bx, by, bw, bh, 5), "26374D", "00"))
        if frac > 0.0001:
            lines.append(_ass_shape(_ass_rr_path(bx, by, max(2.0, bw * frac), bh, 5),
                                    "FFB14A", "00"))
        kx = bx + bw * frac
        lines.append(_ass_shape(_ass_circle_path(kx, by + 5, 7.0, 22), "FFF4E1", "00"))
        lines.append(_ass_shape(_ass_circle_path(kx, by + 5, 3.2, 16), "FFB14A", "00"))
        # state on the left below the bar
        lines.append(_ass_text(status, bx, by + 16, 15, status_rgb, True))
        # transport controls: skip back / play-pause / skip forward
        cx, cy = 320.0, py + 97.0
        for base_x, direction in ((cx - 54, -1), (cx + 54, 1)):
            for k in (0, 1):
                x0 = base_x + direction * (k * 11 - 2)
                if direction < 0:
                    pts = [(x0 + 10, cy - 8), (x0 - 2, cy), (x0 + 10, cy + 8)]
                else:
                    pts = [(x0 - 2, cy - 8), (x0 + 10, cy), (x0 - 2, cy + 8)]
                lines.append(_ass_shape(_ass_poly_path(pts), "9DB8D3", "00"))
        lines.append(_ass_shape(_ass_circle_path(cx, cy, 15.0, 24), "FFB14A", "00"))
        if paused:
            tri = [(cx - 4.0, cy - 8.0), (cx - 4.0, cy + 8.0), (cx + 7.0, cy)]
            lines.append(_ass_shape(_ass_poly_path(tri), "112136", "00"))
        else:
            lines.append(_ass_shape(_ass_rr_path(cx - 5.0, cy - 8.0, 3.8, 16.0, 1.2),
                                    "112136", "00"))
            lines.append(_ass_shape(_ass_rr_path(cx + 1.2, cy - 8.0, 3.8, 16.0, 1.2),
                                    "112136", "00"))
        # speed chips
        gap = 6.0
        chip_w = (bw - gap * (len(vals) - 1)) / float(len(vals))
        chip_y, chip_h = py + 117.0, 25.0
        for i, v in enumerate(vals):
            x = bx + i * (chip_w + gap)
            chosen = (i == sel)
            fill = "FFB14A" if chosen else "1B2E44"
            lines.append(_ass_shape(_ass_rr_path(x, chip_y, chip_w, chip_h, 7.0), fill, "00",
                                    0 if chosen else 1, "335573"))
            lines.append(_ass_text(self._fmt_speed(v), x + chip_w / 2.0, chip_y + 3.0,
                                   15, "0B1727" if chosen else "B8C8DB", chosen, 8))
        # footer key hints
        lines.append(_ass_text("↑↓ 选倍速   ←→ 快进/退 10 秒   A 暂停/继续   B 关闭",
                               px + pw / 2.0, py + 157.0, 13, "91A6C1", False, 8))
        return "\n".join(lines)

    def _ass_wait(self, heading, sub, phase):
        """Centred spinner card used while buffering or opening the file."""
        cx, cy = 320.0, 204.0
        px, py, pw, ph = 184, 164, 272, 142
        lines = [_ass_shape(_ass_rr_path(px, py, pw, ph, 18), "0F1E31", "00", 2, "335573")]
        for i in range(8):
            ang = 2.0 * math.pi * i / 8.0
            dx = cx + 22.0 * math.cos(ang)
            dy = cy + 22.0 * math.sin(ang)
            active = (i == phase)
            lines.append(_ass_shape(_ass_circle_path(dx, dy, 4.5 if active else 2.8, 12),
                                    "FFB14A" if active else "5D7894", "00" if active else "70"))
        lines.append(_ass_text(_ass_safe(heading), cx, py + 55, 21, "F4F8FF", True, 8))
        lines.append(_ass_text(_ass_safe(sub), cx, py + 88, 14, "9FB4CC", False, 8))
        return "\n".join(lines)

    # ---- live TV guide / banner (all ASS vectors) ----------------------
    def _ass_live_guide(self):
        """Full-screen channel picker: left/right = group, up/down = channel."""
        channels = self.live_channels or []
        if not channels or not self.live_groups:
            return None
        gi = max(0, min(len(self.live_groups) - 1, self._live_group_sel))
        group = self.live_groups[gi]
        idxs = group.get("indices") or []
        if not idxs:
            return None
        if self.live_sel not in idxs:
            self.live_sel = idxs[0]
        pos = idxs.index(self.live_sel)
        nrows = 12
        start = 0
        if len(idxs) > nrows:
            start = max(0, min(len(idxs) - nrows, pos - 5))
        visible = idxs[start:start + nrows]
        px, py, pw, ph = 24, 16, 592, 448
        lines = [_ass_shape(_ass_rr_path(0, 0, 640, 480), "000000", "66")]
        lines.append(_ass_shape(_ass_rr_path(px, py, pw, ph, 17), "0F1E31", "00", 2, "335573"))
        lines.append(_ass_shape(_ass_rr_path(px + 2, py + 15, 6, ph - 30, 3), "FFB14A", "00"))
        lines.append(_ass_text("电视直播 · 频道列表", px + 20, py + 10, 23, "F4F8FF", True))
        gname = _ass_safe("".join(str(group.get("name") or "未分组").split()))
        if len(gname) > 12:
            gname = gname[:11] + "…"
        gline = "← %s →   分类 %d/%d   本组 %d 台" % (
            gname, gi + 1, len(self.live_groups), len(idxs))
        lines.append(_ass_text(gline, px + 20, py + 44, 16, "FFB14A", True))
        lines.append(_ass_text("显示 %d–%d 台" % (start + 1, start + len(visible)),
                               px + pw - 17, py + 48, 12, "91A6C1", False, 9))
        lines.append(_ass_shape(_ass_rr_path(px + 20, py + 76, pw - 40, 1, 0),
                                "335573", "00"))
        top = py + 86
        rh = 25
        for row, ci in enumerate(visible):
            c = channels[ci]
            yy = top + row * rh
            selected = (ci == self.live_sel)
            if selected:
                lines.append(_ass_shape(_ass_rr_path(px + 14, yy + 1, pw - 28, rh - 2, 6),
                                        "263E56", "00", 1, "FFB14A"))
            try:
                num = int(c.get("number") or (ci + 1))
            except Exception:
                num = ci + 1
            label = "%03d  %s" % (num, c.get("name") or "频道")
            if len(label) > 31:
                label = label[:30] + "…"
            lines.append(_ass_text(_ass_safe(label), px + 25, yy + 3, 17,
                                   "FFF4E1" if selected else "C7D5E7", selected))
        lines.append(_ass_text("↑↓ 选台   ←→ 切分类   A 收看   B 关闭",
                               px + pw / 2.0, top + nrows * rh + 2, 14, "91A6C1", False, 8))
        return "\n".join(lines)

    def _ass_live_banner(self):
        channels = self.live_channels or []
        if not (0 <= self.live_idx < len(channels)):
            return None
        c = channels[self.live_idx]
        try:
            num = int(c.get("number") or (self.live_idx + 1))
        except Exception:
            num = self.live_idx + 1
        name = _ass_safe("".join(str(c.get("name") or "电视频道").split()))
        if len(name) > 22:
            name = name[:21] + "…"
        group = _ass_safe("".join(str(c.get("group") or "未分组").split()))
        if len(group) > 12:
            group = group[:11] + "…"
        x, y, w, h = 18, 15, 452, 64
        lines = [_ass_shape(_ass_rr_path(x, y, w, h, 12), "0F1E31", "0A", 2, "49657E")]
        lines.append(_ass_shape(_ass_rr_path(x + 2, y + 11, 5, h - 22, 2), "FFB14A", "00"))
        lines.append(_ass_text("%03d  %s" % (num, name), x + 19, y + 4, 23,
                               "F4F8FF", True))
        lines.append(_ass_text("分类 %s · 第 %d / %d 台 · A 频道表" %
                               (group, self.live_idx + 1, len(channels)),
                               x + 19, y + 36, 13, "FFB14A", False))
        return "\n".join(lines)

    def _open_live_guide(self):
        if not self.live or not self.live_channels:
            return
        self.panel_open = True
        self.live_sel = self.live_idx
        for gi, g in enumerate(self.live_groups):
            if self.live_idx in (g.get("indices") or []):
                self._live_group_sel = gi
                break
        self._ov_dirty = True
        self._refresh_overlay(force=True)

    def _close_live_guide(self):
        self.panel_open = False
        self._ov_dirty = True
        self._refresh_overlay(force=True)

    def _live_guide_move_channel(self, step):
        if not self.live_groups:
            return
        gi = max(0, min(len(self.live_groups) - 1, self._live_group_sel))
        idxs = self.live_groups[gi].get("indices") or []
        if not idxs:
            return
        pos = idxs.index(self.live_sel) if self.live_sel in idxs else 0
        self.live_sel = idxs[(pos + step) % len(idxs)]
        self._live_last_by_group[self.live_groups[gi].get("name") or ""] = self.live_sel
        self._refresh_overlay(force=True)

    def _live_guide_move_group(self, step):
        if not self.live_groups:
            return
        gi = max(0, min(len(self.live_groups) - 1, self._live_group_sel))
        cur = self.live_groups[gi]
        self._live_last_by_group[cur.get("name") or ""] = self.live_sel
        gi = (gi + step) % len(self.live_groups)
        self._live_group_sel = gi
        gname = self.live_groups[gi].get("name") or ""
        idxs = self.live_groups[gi].get("indices") or []
        saved = self._live_last_by_group.get(gname)
        self.live_sel = saved if saved in idxs else (idxs[0] if idxs else self.live_idx)
        self._refresh_overlay(force=True)

    def _live_guide_confirm(self):
        sel = self.live_sel
        self.panel_open = False
        if sel != self.live_idx:
            self._live_select_checked(sel)
        else:
            self._ov_dirty = True
            self._refresh_overlay(force=True)

    # ---- fast live zapping (2s preflight, host-level bad cache) --------
    def _live_probe_url(self, url, timeout=2.2):
        """Small GET probe; a real playable stream must return media/HLS,
        not an HTML page or timeout.  This runs inside the player process so
        we can skip dead hosts without tearing down the current channel."""
        try:
            from urllib.request import Request, urlopen
            from tvbox_core.http import _ascii_url, _SSL, UA
            req = Request(_ascii_url(str(url or "")),
                          headers={"User-Agent": UA, "Accept": "*/*"})
            with urlopen(req, timeout=timeout, context=_SSL) as r:
                if getattr(r, "status", 200) >= 400:
                    return False
                raw = r.read(4096) or b""
                ctype = (r.headers.get("Content-Type") or "").lower()
            if not raw.strip():
                return False
            head = raw[:400].lstrip().lower()
            if head.startswith(b"#extm3u"):
                return True
            if "html" in ctype:
                return False
            if head.startswith((b"<!doctype", b"<html", b"<head", b"<body",
                                b"<script", b"{", b"[")):
                return False
            return True
        except Exception:
            return False

    def _live_host(self, idx):
        try:
            u = str(self.live_channels[idx].get("url") or "").strip()
            return (urlsplit(u).hostname or "").lower()
        except Exception:
            return ""

    def _live_probe_candidate(self, idx):
        host = self._live_host(idx)
        if host and (host in self._live_good_hosts or
                     (host == self._live_host(self.live_idx) and self._started)):
            return True
        if host in self._live_bad_hosts:
            return False
        ok = self._live_probe_url(self.live_channels[idx].get("url") or "")
        if ok:
            if host:
                self._live_good_hosts.add(host)
            return True
        if host:
            self._live_bad_hosts.add(host)
        print("[runner] live probe failed -> %s" %
              (self.live_channels[idx].get("name") or idx), flush=True)
        return False

    def _live_select_checked(self, idx):
        if idx == self.live_idx or idx < 0 or idx >= len(self.live_channels or []):
            return
        self._live_probing = True
        self._refresh_overlay(force=True)
        try:
            ok = self._live_probe_candidate(idx)
        finally:
            self._live_probing = False
        if ok:
            self._live_switch(idx)
        else:
            self._live_banner_until = time.time() + 2.5
            self._ov_dirty = True
            self._refresh_overlay(force=True)
            self.send(["show-text", "这个频道连不上，已留在原台", "2600"])

    def _live_switch(self, idx):
        n = len(self.live_channels or [])
        if n <= 0 or idx < 0 or idx >= n:
            return
        self.live_idx = idx
        self.live_sel = idx
        c = self.live_channels[idx]
        self._live_last_by_group[c.get("group") or "未分组"] = idx
        self.send(["playlist-play-index", idx])
        # Keep our own index; playlist-playing-pos may lag until mpv switches.
        self._live_switching = True
        self._live_switch_at = time.time()
        self._live_banner_until = 0.0
        self._started = False
        for k in ("time-pos", "eof-reached", "paused-for-cache", "cache-buffering-state"):
            self.props.pop(k, None)
        self._ov_dirty = True
        print("[runner] live channel -> %d %s" % (idx, c.get("name") or ""), flush=True)
        self._refresh_overlay(force=True)

    def _live_zap(self, delta):
        n = len(self.live_channels or [])
        if n < 2:
            return
        start = self.live_idx
        cur_host = self._live_host(start)
        t0 = time.time()
        found = -1
        order = [(start + delta * step) % n for step in range(1, n)]
        self._live_probing = True
        self._refresh_overlay(force=True)
        try:
            # Prefer the next channel on a host that has already played
            # (e.g. next Zhejiang channel) over spending 2s probing an
            # unknown host in between.  Bad-host entries are skipped.
            for i in order:
                host = self._live_host(i)
                if host and host in self._live_bad_hosts:
                    continue
                if host and (host in self._live_good_hosts or
                             (host == cur_host and self._started)):
                    found = i
                    break
            # Then probe hosts never seen before, remembering dead hosts so
            # the rest of their channels are skipped instantly.
            if found < 0:
                for i in order:
                    host = self._live_host(i)
                    if host and (host in self._live_bad_hosts or host in self._live_good_hosts or
                                 (host == cur_host and self._started)):
                        continue
                    if self._live_probe_url(self.live_channels[i].get("url") or ""):
                        if host:
                            self._live_good_hosts.add(host)
                        found = i
                        break
                    if host:
                        self._live_bad_hosts.add(host)
                    print("[runner] live probe skip -> %s" %
                          (self.live_channels[i].get("name") or i), flush=True)
                    if time.time() - t0 >= 8.0:
                        break
        finally:
            self._live_probing = False
        if found >= 0:
            self._live_switch(found)
        else:
            self._live_banner_until = time.time() + 2.5
            self._ov_dirty = True
            self._refresh_overlay(force=True)
            self.send(["show-text", "没找到可播放的频道，留在原台；按 A 打开频道列表", "2600"])

    def _handle_live_key(self, name):
        if name in ("Up", "Down"):
            if self.panel_open:
                self._live_guide_move_channel(-1 if name == "Up" else 1)
            else:
                self._live_zap(-1 if name == "Up" else 1)
            return True
        if name in ("Left", "Right"):
            if self.panel_open:
                self._live_guide_move_group(-1 if name == "Left" else 1)
            return True
        if name == "F11":
            if self.panel_open:
                self._close_live_guide()
            else:
                self._open_live_guide()
            return True
        if name == "Return":
            if self.panel_open:
                self._live_guide_confirm()
            else:
                self._open_live_guide()
            return True
        if name in ("NAV_BACK", "Escape"):
            if self.panel_open:
                self._close_live_guide()
            else:
                self.user_quit = True
                self.send(["quit"])
            return True
        if name == "TAB_CLOSE":
            if not self.panel_open:
                self._live_zap(1)
            return True
        if name == "TAB_NEW":
            self.send(["cycle", "sub-visibility"])
            return True
        if name == "F1":
            self.screenshot()
            return True
        return False

    def _set_osd(self, ident, data):
        """Replace (or remove) one mpv osd-overlay only when it changed."""
        old = self._osd_state.get(ident)
        if data == old:
            return False
        if data:
            self.send(["osd-overlay", ident, "ass-events", data, 640, 480, 2])
        else:
            self.send(["osd-overlay", ident, "none", "", 640, 480, 2])
        self._osd_state[ident] = data
        return True

    def _refresh_overlay(self, force=False, now=None):
        if not self.ipc:
            return
        # 11 = control card (only while A panel is open)
        panel = None
        if self.panel_open:
            panel = self._ass_live_guide() if self.live else self._ass_panel()
        self._set_osd(11, panel)
        # 12 = spinner card (buffering, or the connecting wait before frame 1)
        wait = None
        if not self.panel_open:
            now = time.time() if now is None else now
            phase = int(time.monotonic() * 4.0) % 8
            if self.live:
                cur = (self.live_channels[self.live_idx]
                       if 0 <= self.live_idx < len(self.live_channels or []) else {})
                cname = cur.get("name") or "电视频道"
                if self._live_probing:
                    wait = self._ass_wait("正在寻找可用频道…", "跳过连不上的频道 · 请稍候", phase)
                elif self._buffering:
                    wait = self._ass_wait(self._status_text(), cname, phase)
                elif not self._started:
                    wait = self._ass_wait("正在切换频道…" if self._live_switching
                                          else "正在打开直播…", cname, phase)
                elif now < self._live_banner_until:
                    wait = self._ass_live_banner()
            else:
                if self._buffering:
                    wait = self._ass_wait(self._status_text(), "正在等待片源 · 请稍候", phase)
                elif not self._started:
                    wait = self._ass_wait("正在打开播放器…", "正在连接片源 · 请稍候", phase)
        self._set_osd(12, wait)
        self._ov_dirty = False

    def _update_overlay(self):
        tp = self.props.get("time-pos")
        ignore_tp = (self.live and self._live_switching and
                     time.time() - self._live_switch_at < 0.35)
        if ignore_tp:
            tp = None
        if tp is not None:
            if self.live and not self._started:
                # mpv may auto-advance past a dead channel (EOF/failed
                # stream).  Trust playlist-playing-pos once the new file
                # actually produced a time-pos, so the OSD/list/texi stay in
                # sync with what is on screen.
                try:
                    pp = int(self.props.get("playlist-playing-pos"))
                except Exception:
                    pp = -1
                if 0 <= pp < len(self.live_channels or []):
                    self.live_idx = pp
                    self.live_sel = pp
                h = self._live_host(self.live_idx)
                if h:
                    self._live_good_hosts.add(h)
                self._live_switching = False
                self._live_banner_until = time.time() + 4.2
            self._started = True
        self._buffering = bool(self._started and self.props.get("paused-for-cache"))
        self._refresh_overlay()
        # The 0.34 HLS+hwdec build can sit forever at the final frame after
        # "EOF reached" (the automatic next playlist item never starts).
        # Finish the player gracefully ourselves once mpv reports eof-reached.
        if self._started and self.props.get("eof-reached") is True:
            if not self.eof_natural:
                self.eof_natural = True
                self._eof_since = time.time()
                print("[runner] eof-reached -> quitting player", flush=True)
                self.send(["quit"])
            else:
                age = time.time() - self._eof_since
                if self.proc is not None and self.proc.poll() is None:
                    try:
                        if age > 2.0:
                            self.proc.kill()
                        elif age > 0.6:
                            self.proc.terminate()
                    except Exception:
                        pass

    def _change_speed(self, step):
        vals = list(self.speed_options)
        try: cur = float(self.props.get("speed") or 1.0)
        except Exception: cur = 1.0
        i = min(range(len(vals)), key=lambda k: abs(vals[k] - cur))
        i = max(0, min(len(vals) - 1, i + step))
        new = vals[i]
        self.props["speed"] = new
        self.send(["set_property", "speed", "%.2f" % new])
        self._ov_dirty = True
        self._refresh_overlay(force=True)

    def _toggle_panel(self, show=None):
        self.panel_open = (not self.panel_open) if show is None else bool(show)
        self._ov_dirty = True
        self._refresh_overlay(force=True)

    def handle_vin(self, s):
        if not s:
            return
        parts = s.split()
        if parts[0] == "b" and len(parts) >= 3:
            down = parts[2] == "1"
            if not down:
                return
            if parts[1] == "0":       # A: open player panel; inside it toggles pause
                if self.live:
                    if self.panel_open:
                        self._live_guide_confirm()
                    else:
                        self._open_live_guide()
                elif self.panel_open:
                    self.props["pause"] = not bool(self.props.get("pause"))
                    self.send(["cycle", "pause"])
                    self._ov_dirty = True
                    self._refresh_overlay(force=True)
                else:
                    self._toggle_panel(True)
            elif parts[1] == "1":     # B: close panel first, otherwise quit
                if self.live:
                    if self.panel_open:
                        self._close_live_guide()
                    else:
                        self.user_quit = True
                        self.send(["quit"])
                elif self.panel_open:
                    self._toggle_panel(False)
                else:
                    self.user_quit = True
                    self.send(["quit"])
        elif parts[0] == "k" and len(parts) >= 2:
            name = parts[1]
            if name == "QUIT":
                self.force_quit = True
                self.send(["quit"])
            elif self.live and self._handle_live_key(name):
                pass
            elif name == "Up":
                if self.panel_open:
                    self._change_speed(+1)
                else:
                    self.send(["osd-msg", "add", "volume", "5"])
            elif name == "Down":
                if self.panel_open:
                    self._change_speed(-1)
                else:
                    self.send(["osd-msg", "add", "volume", "-5"])
            elif name == "Left":
                self.send(["seek", "-10"])
                self._ov_dirty = True
            elif name == "Right":
                self.send(["seek", "10"])
                self._ov_dirty = True
            elif name == "Return":
                self.send(["cycle", "pause"])
                self._ov_dirty = True
            elif name == "F11":        # START: open the info/progress panel
                self._toggle_panel(True)
            elif name == "F1":         # SELECT
                self.screenshot()
            elif name == "TAB_CLOSE":  # X: next episode
                self.send(["playlist-next"])
                self.panel_open = False
                self._ov_dirty = True
            elif name == "TAB_NEW":    # Y: subtitles toggle
                self.send(["cycle", "sub-visibility"])
            elif name in ("NAV_BACK", "Escape"):
                if self.panel_open:
                    self._toggle_panel(False)
                else:
                    self.user_quit = True
                    self.send(["quit"])
            elif name == "NAV_FORWARD":
                self.send(["playlist-next"])
                self.panel_open = False
                self._ov_dirty = True
        elif parts[0] in ("m", "w", "v"):
            pass  # sticks are not needed in the player; d-pad is exact

    def run(self):
        spec = self.spec
        eps = spec.get("episodes") or []
        idx = int(spec.get("ep_idx") or 0)
        live = bool(self.live)
        # proxy URLs in the playlist (TLS + HLS rewriting)
        lines = ["#EXTM3U"]
        first_url = ""
        for i, ep in enumerate(eps):
            url = ep.get("url") or ""
            if not url:
                continue
            name = one_line(ep.get("name") or ("第%d集" % (i + 1)))
            lines.append("#EXTINF:-1," + name)
            lines.append(self.proxy.url_for(url))
            if i == idx and not first_url:
                first_url = url
        with open(PL, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

        # 2-second HLS segments + old mpv default demuxer-readahead-secs=1
        # caused an underrun every few seconds.  Read substantially ahead;
        # the proxy also prefetches the next six segments concurrently.
        args = [MPV, "--no-config", "--fullscreen", "--hwdec=rkmpp-copy",
                "--vo=sdl", "--msg-level=all=info", "--terminal=no",
                "--input-terminal=no", "--input-default-bindings=no", "--osc=no",
                "--load-scripts=no", "--ytdl=no",
                "--cache=yes", "--demuxer-readahead-secs=30",
                "--cache-pause-wait=0.5", "--network-timeout=%d" % (5 if live else 20),
                "--osd-level=1", "--osd-duration=2500", "--osd-align-x=center",
                "--osd-align-y=center", "--osd-font-size=30", "--osd-border-size=2",
                "--osd-font-provider=fontconfig", "--sub-font-provider=fontconfig",
                "--osd-font=WenQuanYi Micro Hei", "--sub-font=WenQuanYi Micro Hei",
                "--sub-auto=no", "--audio-client-name=TVBox",
                "--input-ipc-server=" + self.ipc_path,
                "--log-file=" + self.log_path,
                "--force-media-title=" + one_line(spec.get("title") or spec.get("name") or ""),
                "--playlist=" + PL, "--playlist-start=" + str(max(0, idx))]
        resume = float(spec.get("resume") or 0)
        if resume > 3:
            args.append("--start=%.2f" % resume)
        # Match screen mode.  On a 1080p HDMI framebuffer don't force 640x480.
        try:
            w, h = (int(x) for x in open("/sys/class/graphics/fb0/virtual_size").read().strip().split(","))
            if h == 480:
                args.append("--geometry=%dx%d" % (w, h))
        except Exception:
            args.append("--geometry=640x480")

        # Prefetch the master playlist while mpv is still starting.  Only
        # do this for HLS URLs; never read a large MP4 into RAM.
        try:
            self.proxy.live_mode = live
            if not live:
                self.proxy.set_start_sec(resume if resume > 3 else 0)
                if first_url and first_url.lower().split("?")[0].endswith((".m3u8", ".m3u")):
                    self.proxy.prefetch(first_url)
        except Exception:
            pass

        env = dict(os.environ)
        # Kodi FFmpeg first so h264_rkmpp is found; mpvlib supplies libass,
        # luajit, SDL helpers etc.  Do not inherit Qt's runtime LD_LIBRARY_PATH.
        env["LD_LIBRARY_PATH"] = KODILIB + ":" + MPVLIB + ":/usr/lib:/lib:/usr/local/lib"
        env["HOME"] = os.path.join(BASE, "data", "playerhome")
        os.makedirs(env["HOME"], exist_ok=True)
        env.pop("QT_QPA_PLATFORM", None)
        env.pop("PYTHONHOME", None)
        for k in ("SDL_VIDEODRIVER",):
            env.pop(k, None)

        try: os.remove(self.ipc_path)
        except Exception: pass
        try: os.remove(self.log_path)
        except Exception: pass

        self.log_f = open(self.log_path, "wb")
        print("[runner] launching mpv (idx=%d): %s" % (idx, " ".join(args)), flush=True)
        self.proc = subprocess.Popen(args, stdout=self.log_f, stderr=subprocess.STDOUT, env=env)

        # ---- wait for IPC socket and connect ---------------------------
        deadline = time.time() + 12.0
        while time.time() < deadline and self.proc.poll() is None:
            if os.path.exists(self.ipc_path):
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    s.connect(self.ipc_path)
                    self.ipc = s
                    self.ipc.setblocking(False)
                    break
                except Exception:
                    try: s.close()
                    except Exception: pass
            time.sleep(0.05)

        # ---- inputd datagram socket ------------------------------------
        try:
            if os.path.exists(VIN_SOCK): os.unlink(VIN_SOCK)
            self.vin = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.vin.setblocking(False)
            self.vin.bind(VIN_SOCK)
            try: os.chmod(VIN_SOCK, 0o666)
            except Exception: pass
            print("[runner] vin bound (inputd socket)", flush=True)
        except Exception as e:
            print("[runner] vin bind failed: %s" % e, flush=True)
            self.vin = None

        if self.ipc:
            self.next_query = 0
        # Show "正在打开播放器…" immediately: the previous implementation
        # was a black SDL window for 15-20s while metadata was fetched.
        self._ov_dirty = True
        self._refresh_overlay(force=True)
        while self.proc.poll() is None:
            now = time.time()
            if self.ipc and now >= self.next_query:
                self.query_all()
                fast = self.panel_open or self._buffering or not self._started
                self.next_query = now + (0.25 if fast else 0.6)
            rs = []
            if self.ipc: rs.append(self.ipc)
            if self.vin: rs.append(self.vin)
            if not rs:
                time.sleep(0.05)
                continue
            try:
                r, _, _ = select.select(rs, [], [], 0.05)
            except (OSError, ValueError) as e:
                print("[runner] select err: %s" % e, flush=True)
                time.sleep(0.05); continue
            for s in r:
                if s is self.ipc:
                    self.read_ipc()
                elif s is self.vin:
                    try:
                        line = self.vin.recv(512).decode("utf-8", "ignore")
                        print("[runner] vin <- %r" % line.strip(), flush=True)
                        self.handle_vin(line.strip())
                    except Exception as e:
                        print("[runner] vin handle err: %s" % e, flush=True)
            self._update_overlay()
            # B/QUIT only sends mpv the "quit" command.  mpv can hang while
            # tearing down a live HLS network stream (and the old loop then
            # waited forever).  Give it a short grace period, then terminate
            # and finally kill it so exiting playback always gets back to UI.
            if self.user_quit or self.force_quit:
                if not self._quit_since:
                    self._quit_since = time.time()
                age = time.time() - self._quit_since
                grace = 0.3 if self.force_quit else 0.8
                if self.proc.poll() is None and age > grace:
                    try:
                        if age > grace + 0.6:
                            print("[runner] quit watchdog -> kill mpv (%.1fs)" % age, flush=True)
                            self.proc.kill()
                        else:
                            print("[runner] quit watchdog -> terminate mpv (%.1fs)" % age, flush=True)
                            self.proc.terminate()
                    except Exception:
                        pass
            if not self.ipc and time.time() >= deadline:
                # No IPC: mpv still runs, but we cannot interact. Give it up.
                break

        rc = self.proc.poll()
        if rc is None:
            # escape hatch if mpv ignored quit
            try: self.proc.kill()
            except Exception: pass
            try: rc = self.proc.wait(timeout=3)
            except Exception: rc = -1

        if self.ipc:
            try:
                self.read_ipc()
            except Exception: pass
        return rc

    def close(self):
        for s in (self.vin, self.ipc):
            try: s.close()
            except Exception: pass
        try: os.remove(self.ipc_path)
        except Exception: pass
        try: os.remove(VIN_SOCK)
        except Exception: pass
        try: self.log_f.close()
        except Exception: pass


def main():
    try:
        with open(SPEC, "r", encoding="utf-8") as f:
            spec = json.load(f)
    except Exception as e:
        print("no spec: %s" % e, flush=True)
        return 1
    try: os.remove(RES)
    except Exception: pass

    from tvbox_core.mediaproxy import MediaProxy
    ref = ""
    try:
        u = urlsplit(spec.get("source_api") or "")
        if u.scheme and u.netloc:
            ref = "%s://%s/" % (u.scheme, u.netloc)
    except Exception:
        pass
    proxy = MediaProxy(referer=ref)
    print("[runner] proxy on 127.0.0.1:%d" % proxy.port, flush=True)
    player = Player(spec, proxy)
    rc = -999
    errmsg = ""
    started = time.time()
    try:
        rc = player.run()
    except Exception as e:
        errmsg = (str(e) or e.__class__.__name__)[:160]
        print("[runner] exception: %s" % traceback.format_exc(), flush=True)
    finally:
        player.close()
        try: proxy.stop()
        except Exception: pass

    p = player.props
    print("[runner] rc=%s props=%r" % (rc, p), flush=True)
    tp = p.get("time-pos")
    try: tp = float(tp) if tp is not None else None
    except Exception: tp = None
    dur = p.get("duration")
    try: dur = float(dur) if dur is not None else None
    except Exception: dur = None
    hwdec = p.get("hwdec-current") or ""
    # Check the mpv log for the explicit FFmpeg frame decoder confirmation.
    hw_log = ""
    try:
        txt = open(os.path.join(RUN, "mpv.log"), "rb").read().decode("utf-8", "ignore")
        if "Using hardware decoding (rkmpp" in txt:
            hw_log = "rkmpp"
        if "using software decoding" in txt.lower():
            hw_log = "software"
    except Exception:
        pass

    if player.user_quit:
        exit_kind = "user"; eof = False
    elif player.force_quit:
        exit_kind = "force"; eof = False
    elif player.eof_natural:
        exit_kind = "eof"; eof = True
    elif rc == 0:
        exit_kind = "eof"; eof = True
    else:
        exit_kind = "error"; eof = False
        if not errmsg:
            errmsg = "mpv 退出 %s" % rc
            try:
                lines = open(os.path.join(RUN, "mpv.log"), "rb").read().decode("utf-8", "ignore").splitlines()
                for l in reversed(lines):
                    if ("Failed to open" in l or "Could not open" in l or "error" in l.lower()) and \
                       "msg-level" not in l:
                        errmsg = l.strip()[-160:]; break
            except Exception:
                pass

    if exit_kind == "eof" and dur:
        tp = dur
    out = {
        "ok": exit_kind != "error", "exit": exit_kind, "eof": eof,
        "position": round(tp or 0.0, 3), "duration": round(dur or 0.0, 3),
        "hwdec": hwdec or hw_log or "unknown", "hwdec_requested": "rkmpp-copy",
        "video_codec": p.get("video-codec") or "",
        "audio_codec": p.get("audio-codec") or "",
        "playlist_index": p.get("playlist-playing-pos") if p.get("playlist-playing-pos") is not None else spec.get("ep_idx", 0),
        "playlist_count": p.get("playlist-count") or len(spec.get("episodes") or []),
        "error": errmsg,
    }
    # We actually observed hardware decoding from the log.
    out["hwdec_from_log"] = hw_log
    for k in ("sid", "id", "name", "source_name", "line_idx", "ep_idx", "ep_name",
              "title", "route", "kind", "source_idx", "channel_idx"):
        if k in spec:
            out[k] = spec[k]
    out["ran_at"] = int(time.time())
    out["elapsed"] = round(time.time() - started, 1)
    write_json(RES, out)
    try: os.remove(SPEC)
    except Exception: pass
    print("[runner] done exit=%s eof=%s err=%s pos=%s/%s hwdec=%s log=%s rc=%s" % (
        out["exit"], out["eof"], out["error"], out["position"], out["duration"],
        out["hwdec"], hw_log, rc), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
