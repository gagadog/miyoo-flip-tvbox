#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TVBox 影视 for Miyoo Flip — 原生 QtWidgets 界面（不使用 QtWebEngine）。

上一版用本地 HTML + QtWebEngine，功能能跑但 runtime 470MB、界面也偏重。
这个版本把界面全部换成 QWidget/QPainter：
  * 不需要 QtWebEngine/QtQuick/Web 资源，runtime 可以大幅裁小；
  * 数据层仍复用 tvbox_core（本进程里的 127.0.0.1 API Server）；
  * 中文输入法仍是原 QtBrowser Keyboard + pinyin.json；
  * 硬解仍是 mpv 0.34 + Kodi FFmpeg 4.4 rkmpp（外部进程，无变化）。
"""
import json
import math
import os
import queue
import sys
import threading
import time
import traceback
from urllib.parse import quote, urlencode, urlsplit, parse_qs
from urllib.request import Request, urlopen

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)


def _read_fb_size():
    for p in ("/sys/class/graphics/fb0/virtual_size",
              "/sys/class/graphics/fb0/modes"):
        try:
            with open(p, "r") as f:
                s = f.read().strip()
            if p.endswith("virtual_size"):
                w, h = s.replace("x", ",").split(",")[:2]
                return int(w), int(h)
            m = s.split()[0].split(":")[-1]
            if "x" in m:
                w, h = m.split("x")[:2]
                return int(w), int(h)
        except Exception:
            pass
    return 640, 480


def _hdmi_connected():
    try:
        with open("/sys/class/drm/card0-HDMI-A-1/status", "r") as f:
            return f.read().strip() == "connected"
    except Exception:
        return False


def _prepare_scale():
    w, h = _read_fb_size()
    scale = 1.0
    if h >= 700:
        scale = round(h / 480.0, 3)
    env = os.environ.get("TVBOX_UI_SCALE")
    if env:
        try:
            scale = float(env)
        except Exception:
            pass
    if scale > 1.01 and not os.environ.get("QT_SCALE_FACTOR"):
        os.environ["QT_SCALE_FACTOR"] = str(scale)
    return w, h, scale


SCREEN_W, SCREEN_H, UI_SCALE = _prepare_scale()

from PyQt5.QtCore import (Qt, QTimer, QPoint, QEvent, QCoreApplication, QRectF,
                          QSize, QUrl)
from PyQt5.QtGui import (QFont, QKeySequence, QPixmap, QPainter, QColor, QPen,
                         QBrush, QPainterPath, QFontDatabase, QImage, QLinearGradient,
                         QKeyEvent, QCursor, QIcon)
from PyQt5.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout,
                             QHBoxLayout, QGridLayout, QLabel, QPushButton,
                             QLineEdit, QScrollArea, QShortcut, QFrame, QSizePolicy,
                             QAbstractButton)

from tvbox_core.server import ApiContext, ApiServer, DEFAULT_PORT
from ime import Keyboard, VirtualInput


# ---------------------------------------------------------------------------
# theme
# ---------------------------------------------------------------------------

QSS = """
QWidget#root { background: #0a0f18; }
QWidget#topbar { background: #101827; border-bottom: 1px solid #1c2739; }
QWidget#page { background: transparent; }
QFrame#hero {
  background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #1e3450,
                              stop:0.52 #17263c, stop:1 #2b223d);
  border: 1px solid #344a6a; border-radius: 12px;
}
QLabel { color: #edf3ff; background: transparent; }
QLabel#muted { color: #8d9cb5; }
QLabel#accent { color: #ffb14a; }
QScrollArea { border: none; background: transparent; }
QScrollBar:vertical { width: 5px; background: transparent; margin: 0; }
QScrollBar::handle:vertical { background: #34445e; border-radius: 2px; min-height: 20px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }

QPushButton {
  background: #243149; border: 1px solid #3a4b66; border-radius: 6px;
  padding: 5px 10px; color: #eaf1ff; font-size: 13px; min-height: 24px;
}
QPushButton:focus { border: 2px solid #71d4ff; background: #2c4b66; }
QPushButton[role="primary"] {
  background: #ffb14a; border-color: #ffd084; color: #21150a; font-weight: 700;
}
QPushButton[role="primary"]:focus { border: 2px solid #ffffff; background: #ffc465; }
QPushButton[role="small"] { font-size: 11px; padding: 2px 6px; min-height: 18px; border-radius: 4px; }
QPushButton[role="danger"] { color: #ffb0bc; border-color: #5a3341; background: #271722; }
QPushButton[role="on"] { background: #214233; border-color: #3e8061; color: #a7f2c9; }
QPushButton[role="off"] { background: #2a1a22; border-color: #5c3644; color: #ffb5bd; }
QPushButton[role="ghost"] { background: #131e30; color: #a9bfd9; }
QPushButton[role="chip"] { font-size: 12px; padding: 3px 9px; min-height: 22px; border-radius: 5px; }
QPushButton[role="chip"]:focus { background: #35546e; }
QPushButton#navBtn { background: transparent; border: 1px solid transparent;
  color: #a6b3c8; padding: 3px 9px; min-height: 24px; font-size: 14px; border-radius: 5px; }
QPushButton#navBtn:checked { background: #243149; color: #ffffff; border-color: #344b6a; }
QPushButton#navBtn:focus { background: #ffbd58; color: #21150a; border-color: #ffe0a0; }
QLineEdit {
  background: #0d1625; border: 1px solid #31415a; color: #eef3ff;
  border-radius: 5px; padding: 4px 8px; font-size: 15px; selection-background-color: #2f6fd0;
}
QLineEdit:focus { border: 2px solid #71d4ff; }
QScrollArea > QWidget > QWidget { background: transparent; }
"""


def L(text, px=12, color=None, bold=False, wrap=False, elide=None, maxw=None):
    """Create a label with a pixel font (pixel sizes match the 3.5-inch screen)."""
    lab = QLabel(str(text))
    f = QFont(lab.font())
    f.setPixelSize(int(px))
    f.setBold(bool(bold))
    lab.setFont(f)
    if color:
        lab.setStyleSheet("color:%s;" % color)
    lab.setWordWrap(bool(wrap))
    if elide is not None:
        lab.setText(_elide(str(text), elide))
    if maxw:
        lab.setMaximumWidth(int(maxw))
    return lab


def _elide(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:max(1, n - 1)] + "…"


def _glyph_pixmap(name, size=22, color="#cfe0ff"):
    """Tiny vector icons drawn with QPainter (Kodi Estuary / WiliWili-ish)."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor(color))
    pen.setWidthF(max(1.3, size * 0.085))
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen); p.setBrush(Qt.NoBrush)
    s = float(size)
    if name == "home":
        path = QPainterPath()
        path.moveTo(0.12 * s, 0.47 * s); path.lineTo(0.5 * s, 0.15 * s); path.lineTo(0.88 * s, 0.47 * s)
        p.drawPath(path)
        p.drawRoundedRect(QRectF(0.22 * s, 0.43 * s, 0.56 * s, 0.39 * s), 0.04 * s, 0.04 * s)
        p.drawLine(QPoint(int(0.42 * s), int(0.78 * s)), QPoint(int(0.42 * s), int(0.57 * s)))
        p.drawLine(QPoint(int(0.42 * s), int(0.57 * s)), QPoint(int(0.59 * s), int(0.57 * s)))
    elif name == "library":
        for x in (0.15, 0.54):
            for y in (0.18, 0.54):
                p.drawRoundedRect(QRectF(x * s, y * s, 0.31 * s, 0.28 * s), 0.035 * s, 0.035 * s)
    elif name == "search":
        p.drawEllipse(QRectF(0.14 * s, 0.12 * s, 0.52 * s, 0.52 * s))
        p.drawLine(QPoint(int(0.62 * s), int(0.60 * s)), QPoint(int(0.87 * s), int(0.86 * s)))
    elif name == "star":
        path = QPainterPath()
        for i in range(10):
            ang = -math.pi / 2 + i * math.pi / 5
            r = (0.41 if i % 2 == 0 else 0.19) * s
            x = 0.5 * s + math.cos(ang) * r; y = 0.5 * s + math.sin(ang) * r
            if i == 0: path.moveTo(x, y)
            else: path.lineTo(x, y)
        path.closeSubpath(); p.drawPath(path)
    elif name == "settings":
        p.drawEllipse(QRectF(0.24 * s, 0.24 * s, 0.52 * s, 0.52 * s))
        p.drawEllipse(QRectF(0.42 * s, 0.42 * s, 0.16 * s, 0.16 * s))
        for i in range(8):
            ang = i * math.pi / 4
            x1 = 0.5 * s + math.cos(ang) * 0.30 * s; y1 = 0.5 * s + math.sin(ang) * 0.30 * s
            x2 = 0.5 * s + math.cos(ang) * 0.42 * s; y2 = 0.5 * s + math.sin(ang) * 0.42 * s
            p.drawLine(QPoint(int(x1), int(y1)), QPoint(int(x2), int(y2)))
    elif name == "clock":
        p.drawEllipse(QRectF(0.10 * s, 0.10 * s, 0.80 * s, 0.80 * s))
        p.drawLine(QPoint(int(0.5 * s), int(0.5 * s)), QPoint(int(0.5 * s), int(0.27 * s)))
        p.drawLine(QPoint(int(0.5 * s), int(0.5 * s)), QPoint(int(0.68 * s), int(0.59 * s)))
    elif name == "list":
        for y in (0.24, 0.5, 0.76):
            p.drawEllipse(QRectF(0.12 * s, (y - 0.045) * s, 0.09 * s, 0.09 * s))
            p.drawLine(QPoint(int(0.32 * s), int(y * s)), QPoint(int(0.86 * s), int(y * s)))
    elif name == "play":
        path = QPainterPath(); path.moveTo(0.3 * s, 0.18 * s); path.lineTo(0.82 * s, 0.5 * s)
        path.lineTo(0.3 * s, 0.82 * s); path.closeSubpath()
        p.setBrush(QColor(color)); p.drawPath(path)
    elif name == "live":
        # 小电视：屏幕 + 天线
        p.drawRoundedRect(QRectF(0.11 * s, 0.26 * s, 0.78 * s, 0.56 * s),
                          0.07 * s, 0.07 * s)
        p.drawLine(QPoint(int(0.5 * s), int(0.26 * s)), QPoint(int(0.37 * s), int(0.1 * s)))
        p.drawLine(QPoint(int(0.5 * s), int(0.26 * s)), QPoint(int(0.64 * s), int(0.1 * s)))
        p.drawLine(QPoint(int(0.31 * s), int(0.68 * s)), QPoint(int(0.69 * s), int(0.68 * s)))
    p.end()
    return pm


def _short_src(s, n=12):
    s = "".join(str(s or "").split())
    return s if len(s) <= n else s[:max(1, n - 1)] + "…"


_TINTS = [("#203449", "#355472"), ("#2e2948", "#574678"), ("#233b35", "#3f6657"),
          ("#3b2e25", "#6b4c37"), ("#2c324d", "#4b5683"), ("#343b2a", "#5c6844"),
          ("#382b42", "#61456e"), ("#203b42", "#376770")]


def _tint_tile(b, i):
    """Subtle coloured tiles (WiliWili-like) for category chips."""
    bg, bd = _TINTS[i % len(_TINTS)]
    b.setStyleSheet(
        "QPushButton { background:%s; border:1px solid %s; color:#eaf1ff; }"
        "QPushButton:focus { background:#2c4b66; border:2px solid #71d4ff; }" % (bg, bd))


def _clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.setParent(None)
            w.deleteLater()
        sub = item.layout()
        if sub is not None:
            _clear_layout(sub)


class Cover(QWidget):
    """Non-focusable poster/cover painter used on the detail page."""

    def __init__(self, win, pic, w=124, h=186, rad=8):
        super().__init__()
        self.win = win
        self.pic = pic or ""
        self.pm = None
        self.rad = rad
        self.setFixedSize(w, h)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        if self.pic:
            win.load_image(self.pic, self._got)

    def _got(self, pm):
        self.pm = pm
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        path = QPainterPath()
        path.addRoundedRect(r, self.rad, self.rad)
        p.setClipPath(path)
        p.fillRect(self.rect(), QColor("#192438"))
        if self.pm is not None:
            _draw_cover_pixmap(p, self.pm, QRectF(0, 0, self.width(), self.height()))
        else:
            p.setPen(QColor("#455874"))
            p.setFont(QFont(self.font().family(), -1, QFont.Normal) if False else self.font())
            f = p.font(); f.setPixelSize(11); p.setFont(f)
            p.drawText(self.rect(), Qt.AlignCenter, "无封面")
        p.setClipping(False)
        p.setPen(QPen(QColor("#2e405a"), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, self.rad, self.rad)


def _draw_cover_pixmap(p, pm, rect):
    """Center-crop a QPixmap into rect (which is in widget coords)."""
    if pm is None or pm.isNull():
        return
    iw, ih = pm.width(), pm.height()
    if iw <= 0 or ih <= 0:
        return
    rw, rh = rect.width(), rect.height()
    if rw <= 0 or rh <= 0:
        return
    src_aspect = iw / float(ih)
    dst_aspect = rw / float(rh)
    if src_aspect > dst_aspect:
        sw = int(ih * dst_aspect)
        sx = (iw - sw) // 2
        src = QRectF(sx, 0, sw, ih)
    else:
        sh = int(iw / dst_aspect)
        sy = (ih - sh) // 2
        src = QRectF(0, sy, iw, sh)
    p.drawPixmap(rect, pm, src)


class CardButton(QAbstractButton):
    """A poster card: cover, source badge, remarks, title and meta line."""
    W = 112
    H = 198

    def __init__(self, win, item, meta=None, remarks=None):
        super(CardButton, self).__init__()
        self.win = win
        self.item = dict(item or {})
        self.setFixedSize(self.W, self.H)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setProperty("tvfocus", True)
        self.setCursor(Qt.PointingHandCursor)
        self.pm = None
        self._loading = False
        self.meta = meta if meta is not None else " ".join(
            x for x in [str(self.item.get("year") or ""), str(self.item.get("type") or "")] if x)
        self.remarks = remarks if remarks is not None else (
            self.item.get("remarks") or self.item.get("ep_name") or "")
        self.clicked.connect(self._on_click)
        pic = self.item.get("pic") or ""
        if pic:
            self._loading = True
            win.load_image(pic, self._got_pic)

    def _on_click(self):
        self.win.open_detail(self.item.get("sid", ""), str(self.item.get("id", "")))

    def _got_pic(self, pm):
        self._loading = False
        self.pm = pm
        try:
            self.update()
        except RuntimeError:
            pass

    def focusInEvent(self, e):
        super(CardButton, self).focusInEvent(e)
        self.update()

    def focusOutEvent(self, e):
        super(CardButton, self).focusOutEvent(e)
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w, h = self.width(), self.height()
        focused = self.hasFocus()
        bg = QColor("#142337") if focused else QColor("#111a29")
        p.setPen(QPen(QColor("#71d4ff") if focused else QColor("#1e2a3c"), 2 if focused else 1))
        p.setBrush(bg)
        p.drawRoundedRect(1, 1, w - 2, h - 2, 7, 7)
        ix, iy = 4, 4
        iw = w - 8
        ih = 150
        p.setPen(Qt.NoPen)
        # clipped cover area
        path = QPainterPath()
        path.addRoundedRect(QRectF(ix, iy, iw, ih), 5, 5)
        p.save()
        p.setClipPath(path)
        p.fillRect(QRectF(ix, iy, iw, ih), QColor("#1c2b40"))
        if self.pm is not None:
            _draw_cover_pixmap(p, self.pm, QRectF(ix, iy, iw, ih))
        else:
            f = p.font(); f.setPixelSize(11); p.setFont(f)
            p.setPen(QColor("#526784"))
            p.drawText(QRectF(ix, iy, iw, ih), Qt.AlignCenter, "无封面")
        p.restore()
        # source badge
        src = _short_src(self.item.get("source") or self.item.get("source_name") or "", 12)
        if src:
            f = p.font(); f.setPixelSize(9); p.setFont(f)
            fm = p.fontMetrics()
            tw = min(iw - 10, fm.horizontalAdvance(src) + 7)
            p.setPen(Qt.NoPen); p.setBrush(QColor(5, 9, 15, 195))
            p.drawRoundedRect(ix + 3, iy + 3, tw, 15, 3, 3)
            p.setPen(QColor("#e7eefb"))
            p.drawText(QRectF(ix + 6, iy + 3, tw - 4, 14), Qt.AlignVCenter | Qt.AlignLeft, src)
        # remarks strip
        rem = _elide(self.remarks, 18)
        if rem:
            p.save()
            p.setClipPath(path)
            p.setPen(Qt.NoPen); p.setBrush(QColor(3, 6, 10, 190))
            p.drawRect(QRectF(ix, iy + ih - 19, iw, 19))
            p.setPen(QColor("#ffffff"))
            f = p.font(); f.setPixelSize(9); p.setFont(f)
            p.drawText(QRectF(ix + 4, iy + ih - 19, iw - 8, 18),
                       Qt.AlignRight | Qt.AlignVCenter, rem)
            p.restore()
        # progress bar (history)
        try:
            dur = float(self.item.get("duration") or 0)
            pos = float(self.item.get("position") or 0)
        except Exception:
            dur = pos = 0.0
        if dur > 0 and pos > 0:
            pct = max(0.02, min(1.0, pos / dur))
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 40))
            p.drawRect(QRectF(ix, iy + ih - 3, iw, 3))
            p.setBrush(QColor("#ffb14a"))
            p.drawRect(QRectF(ix, iy + ih - 3, iw * pct, 3))
        # title
        f = p.font(); f.setPixelSize(13); f.setBold(False); p.setFont(f)
        p.setPen(QColor("#edf3ff"))
        p.drawText(QRectF(5, iy + ih + 4, w - 10, 18),
                   Qt.AlignLeft | Qt.AlignVCenter,
                   p.fontMetrics().elidedText(str(self.item.get("name") or "未命名"),
                                              Qt.ElideRight, w - 10))
        f = p.font(); f.setPixelSize(10); p.setFont(f)
        p.setPen(QColor("#8d9cb5"))
        p.drawText(QRectF(5, iy + ih + 21, w - 10, 15),
                   Qt.AlignLeft | Qt.AlignVCenter,
                   p.fontMetrics().elidedText(str(self.meta or ""), Qt.ElideRight, w - 10))
        if focused:
            p.setPen(QPen(QColor("#71d4ff"), 2))
            p.setBrush(Qt.NoBrush)
            p.setBrush(Qt.NoBrush)
        p.end()


# ---------------------------------------------------------------------------
# window
# ---------------------------------------------------------------------------


class TVBoxWindow(QMainWindow):
    TABS = [("home", "首页"), ("library", "片库"), ("live", "直播"),
            ("search", "搜索"), ("favorites", "收藏"), ("settings", "设置")]
    NAV_FOR = {"home": "home", "library": "library", "merged": "library",
               "list": "library", "source": "library", "live": "live",
               "search": "search",
               "favorites": "favorites", "settings": "settings",
               "import": "settings", "txt": "settings", "spider": "settings"}

    def __init__(self, ctx):
        super(TVBoxWindow, self).__init__()
        self.ctx = ctx
        self.app_dir = ctx.app_dir
        self.setWindowTitle("TVBox 影视")
        try:
            self.setWindowIcon(QIcon(os.path.join(BASE, "icon.png")))
        except Exception:
            pass
        self.resize(SCREEN_W, SCREEN_H)
        self.route = ("home", {})
        self.history = []
        self.nav_token = 0
        self._pending_quit = False
        self._busy_text = ""
        self._results = queue.Queue()
        self._img_cache = {}
        self._img_waiters = {}
        self._img_loading = set()
        self._text_edit = None
        self._text_target = None
        self._pre_kb_focus = None
        self._detail_meta = None
        self._import_state = None
        self._txt_state = None
        self._txt_focus_idx = None
        self._settings_focus_key = None

        # ---- context / server (same API as the web UI version) -----------
        port = None
        last_err = None
        for p in range(DEFAULT_PORT, DEFAULT_PORT + 24):
            try:
                self.api = ApiServer(ctx, port=p)
                port = p
                break
            except OSError as e:
                last_err = e
                continue
        if port is None:
            raise RuntimeError("cannot bind local API port: %s" % last_err)
        self.base_url = "http://127.0.0.1:%d" % port
        ctx.screen = {"w": SCREEN_W, "h": SCREEN_H, "hdmi": _hdmi_connected(),
                      "scale": UI_SCALE}
        print("[tvbox] native Qt UI; api on %s scale=%s fb=%sx%s hdmi=%s" %
              (self.base_url, UI_SCALE, SCREEN_W, SCREEN_H, _hdmi_connected()), flush=True)

        # ---- fonts / UI ------------------------------------------------
        font_path = os.path.join(BASE, "fonts", "wqy-microhei.ttc")
        try:
            fid = QFontDatabase.addApplicationFont(font_path)
            fam = QFontDatabase.applicationFontFamilies(fid)[0] if fid >= 0 else "WenQuanYi Micro Hei"
            print("[tvbox] font:", fam, flush=True)
        except Exception as e:
            print("[tvbox] font load: %s" % e, flush=True)
            fam = "WenQuanYi Micro Hei"
        f = QFont(fam); f.setPixelSize(13)
        appfont = f
        QApplication.instance().setFont(appfont)
        QApplication.instance().setStyleSheet(QSS)

        central = QWidget()
        central.setObjectName("root")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # top bar
        self.topbar = QWidget()
        self.topbar.setObjectName("topbar")
        top = QHBoxLayout(self.topbar)
        top.setContentsMargins(10, 5, 10, 5)
        top.setSpacing(5)
        icon_label = QLabel()
        icon_pm = QPixmap(os.path.join(BASE, "icon.png"))
        if not icon_pm.isNull():
            icon_label.setPixmap(icon_pm.scaled(31, 31, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            icon_label.setFixedSize(31, 31)
            icon_label.setAlignment(Qt.AlignCenter)
            icon_label.setStyleSheet("background:transparent;")
            top.addWidget(icon_label)
        brand = L("TVBox 影视", 19, "#edf3ff", True)
        top.addWidget(brand)
        top.addSpacing(10)
        top.addStretch(1)
        self.nav_btns = {}
        for key, title in self.TABS:
            b = QPushButton(title)
            b.setObjectName("navBtn")
            glyph = {"home": "home", "library": "library", "live": "live", "search": "search",
                     "favorites": "star", "settings": "settings"}.get(key)
            if glyph:
                b.setIcon(QIcon(_glyph_pixmap(glyph, 22, "#a6b3c8")))
                b.setIconSize(QSize(19, 19))
            b.setCheckable(True)
            b.setFocusPolicy(Qt.StrongFocus)
            b.setProperty("tvfocus", True)
            b.clicked.connect(lambda checked=False, k=key: self.navigate(k, {}, push=True))
            self.nav_btns[key] = b
            top.addWidget(b)
        root.addWidget(self.topbar)

        # persistent scroll area; page content is swapped per route
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll.setFocusPolicy(Qt.NoFocus)
        root.addWidget(self.scroll, 1)

        # hint bar
        self.hint = QLabel("方向键 选择 · A 确认 · B 返回 · SELECT 输入法")
        self.hint.setStyleSheet("color:#7487a0; background:#070c14; padding:4px 12px; font-size:10px;")
        self.hint.setFixedHeight(22)
        root.addWidget(self.hint)

        # reused QtBrowser input method (same pinyin.json / Keyboard code)
        self.kb = Keyboard(self)
        self.kb.setVisible(False)
        self.kb.setFixedHeight(248)
        root.addWidget(self.kb)

        self._toast_label = QLabel(central)
        self._toast_label.setStyleSheet(
            "background:#26384f; border:1px solid #4c6180; color:#fff; "
            "border-radius:5px; padding:4px 10px; font-size:13px;")
        self._toast_label.hide()
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(self._toast_label.hide)

        self._busy_label = QLabel(central)
        self._busy_label.setStyleSheet(
            "background:#1c2a3f; border:1px solid #45607f; color:#eaf1ff; "
            "border-radius:7px; padding:10px 18px; font-size:15px;")
        self._busy_label.hide()

        # in-window modal confirmation (embedded so linuxfb users never see a
        # second top-level window; focus stays inside this overlay).
        self._confirm_overlay = None
        self._confirm_action = None
        self._confirm_prev_focus = None
        self._focus_widget_prev = None
        QApplication.instance().installEventFilter(self)

        # input bridge from miyoo-inputd (the old binary/socket protocol)
        self.vin = VirtualInput(self)
        self.vin.start()
        # VirtualInput.key falls back to self.view; a QMainWindow is a QObject
        self.view = self

        QShortcut(QKeySequence("F1"), self, activated=lambda: self.toggle_keyboard())
        QShortcut(QKeySequence("F11"), self, activated=lambda: self.hotkey("start"))
        QShortcut(QKeySequence("Escape"), self, activated=self.go_back)

        # timers
        self.ui_timer = QTimer(self)
        self.ui_timer.setInterval(120)
        self.ui_timer.timeout.connect(self.poll_ui)
        self.ui_timer.start()
        self.vin_timer = QTimer(self)
        self.vin_timer.setInterval(50)
        self.vin_timer.timeout.connect(self.vin.tick)
        self.vin_timer.start()
        self.drain_timer = QTimer(self)
        self.drain_timer.setInterval(40)
        self.drain_timer.timeout.connect(self._drain_results)
        self.drain_timer.start()
        self._hdmi_initial = _hdmi_connected()
        self.hdmi_timer = QTimer(self)
        self.hdmi_timer.setInterval(2200)
        self.hdmi_timer.timeout.connect(self.poll_hdmi)
        self.hdmi_timer.start()

        # ---- initial state ---------------------------------------------
        try:
            boot = self._http_json("/api/bootstrap")
        except Exception as e:
            print("[tvbox] bootstrap failed: %s" % e, flush=True)
            boot = {"ok": False, "error": str(e)}
        self.boot = boot
        lastrt = boot.get("last_route") or ""
        name, params = self._parse_path(lastrt)
        self.route = (name or "home", params)
        self._show_boot_result(boot.get("last_result"))
        self.navigate(self.route[0], self.route[1], push=False, _initial=True)

    # ------------------------------------------------------------------
    # HTTP API on localhost
    # ------------------------------------------------------------------
    def _full_url(self, path, params=None):
        if not path.startswith("/"):
            path = "/" + path
        u = self.base_url + path
        if params:
            q = urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
            if q:
                u += ("&" if "?" in u else "?") + q
        return u

    def _http_json(self, path, params=None, method="GET", body=None, timeout=25):
        url = self._full_url(path, params if method == "GET" else None)
        data = None
        headers = {"Accept": "application/json"}
        if method == "POST":
            data = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout) as r:
                raw = r.read()
        except Exception as e:
            raise RuntimeError(str(e)[:160])
        return json.loads(raw.decode("utf-8", "replace"))

    def api_get(self, path, params=None, timeout=25):
        return self._http_json(path, params=params, timeout=timeout)

    def api_post(self, path, body=None, timeout=90):
        return self._http_json(path, method="POST", body=body or {}, timeout=timeout)

    def _image_bytes(self, pic):
        url = self._full_url("/api/img", {"u": pic})
        with urlopen(url, timeout=12) as r:
            return r.read()

    def _start_async(self, fn, cb, token=None):
        def work():
            try:
                val = fn()
                self._results.put((token, cb, True, val))
            except Exception as e:
                self._results.put((token, cb, False, str(e)[:180]))
        threading.Thread(target=work, daemon=True).start()

    def _drain_results(self):
        processed = False
        while True:
            try:
                token, cb, ok, val = self._results.get_nowait()
            except queue.Empty:
                break
            if token is not None and token != self.nav_token:
                continue
            processed = True
            try:
                cb(ok, val)
            except Exception:
                traceback.print_exc()
        # Layout height can grow when an async result adds content (e.g. the
        # home "latest" grid).  Only recompute after something actually ran,
        # never every 40ms poll tick.
        if processed:
            self._auto_size_current_page()

    def _auto_size_current_page(self):
        p = getattr(self, "_page", None)
        if p is None:
            return
        try:
            lay = p.layout()
            if lay is not None:
                lay.activate()
            vw = max(1, self.scroll.viewport().width())
            h = None
            if lay is not None:
                try:
                    h = lay.heightForWidth(vw)
                except Exception:
                    h = None
            if not h or h < 0:
                h = p.sizeHint().height()
            if lay is not None and lay.minimumSize().height() > h:
                h = lay.minimumSize().height()
            if p.minimumHeight() != h:
                p.setMinimumHeight(h)
            p.updateGeometry()
            if os.environ.get("TVBOX_DEBUG_UI") == "1":
                print("[ui] autosize id=%s count=%s h=%s current=%s" % (
                    id(p), (lay.count() if lay is not None else -1), h, id(getattr(self, "_page", None))), flush=True)
        except Exception:
            traceback.print_exc()

    def _show_boot_result(self, r):
        if not r:
            return
        if str(r.get("kind") or "") == "live":
            s = "直播已结束" if r.get("eof") else (
                "直播失败" if r.get("exit") == "error" else "已退出直播")
            self._toast("已返回电视直播 · %s · %s" % (r.get("name") or "", s),
                        err=(r.get("exit") == "error"))
            return
        s = "播放完成" if r.get("eof") else (
            "播放失败" if r.get("exit") == "error" else "已退出播放")
        hw = (" · " + r.get("hwdec")) if r.get("hwdec") else ""
        name = r.get("name") or ""
        ep = r.get("ep_name") or ""
        self._toast("已返回详情 " + name + (" · " + ep if ep else "") + " · " + s + hw,
                    err=(r.get("exit") == "error"))

    # ------------------------------------------------------------------
    # toast / busy label
    # ------------------------------------------------------------------
    def _toast(self, msg, err=False):
        lab = self._toast_label
        lab.setText(str(msg))
        lab.setStyleSheet(
            "background:%s; border:1px solid %s; color:#fff; border-radius:5px; "
            "padding:4px 10px; font-size:13px;" %
            (("#3d1f2a" if err else "#26384f"), ("#8d4050" if err else "#4c6180")))
        lab.adjustSize()
        # centre near the bottom of the content area (above hint bar)
        x = max(0, (self.width() - lab.width()) // 2)
        y = max(0, self.height() - 72 - lab.height())
        lab.move(x, y)
        lab.show()
        lab.raise_()
        self._toast_timer.start(3000 if err else 2600)

    def _set_busy(self, text):
        self._busy_text = text or "请稍候…"
        lab = self._busy_label
        lab.setText(self._busy_text)
        lab.adjustSize()
        lab.move(max(0, (self.width() - lab.width()) // 2),
                 max(0, (self.height() - lab.height()) // 2 - 12))
        lab.show(); lab.raise_()
        QApplication.instance().setOverrideCursor(Qt.WaitCursor)

    def _clear_busy(self):
        self._busy_text = ""
        self._busy_label.hide()
        try:
            QApplication.instance().restoreOverrideCursor()
        except Exception:
            pass

    # ---- in-window confirmation modal (default focus = Cancel) ----------
    def _close_confirm(self, restore=True):
        ov = getattr(self, "_confirm_overlay", None)
        prev = getattr(self, "_confirm_prev_focus", None)
        self._confirm_overlay = None
        self._confirm_action = None
        self._confirm_prev_focus = None
        if ov is not None:
            try:
                ov.hide()
                ov.deleteLater()
            except RuntimeError:
                pass
        if restore and prev is not None:
            try:
                if prev.isVisible():
                    self._focus(prev, scroll=False)
            except RuntimeError:
                pass

    def _show_confirm(self, title, message, ok_label, on_ok):
        """Embedded modal (not a second top-level window) for destructive ops.
        Focus starts on 取消; B also cancels; A only deletes after the user
        explicitly moves to the red button."""
        self._close_confirm(restore=False)
        central = self.centralWidget()
        ov = QWidget(central)
        ov.setObjectName("confirmOverlay")
        ov.setAttribute(Qt.WA_StyledBackground, True)
        ov.setStyleSheet(
            "QWidget#confirmOverlay { background: rgba(3,7,14,210); }"
            "QFrame#confirmCard { background: #11233a; border: 1px solid #3e5877; border-radius: 12px; }"
            "QLabel { background: transparent; }")
        ov.setGeometry(central.rect())
        v = QVBoxLayout(ov); v.setContentsMargins(58, 52, 58, 52); v.setSpacing(0)
        v.addStretch(1)
        card = QFrame(); card.setObjectName("confirmCard"); card.setMaximumWidth(550)
        c = QVBoxLayout(card); c.setContentsMargins(22, 15, 22, 14); c.setSpacing(8)
        c.addWidget(L(title, 22, "#ffb14a", True))
        c.addWidget(L(message, 14, "#dce7f5", wrap=True))
        c.addSpacing(4)
        rr = QHBoxLayout(); rr.setSpacing(8); rr.addStretch(1)
        cancel = self._btn("取消", lambda: self._close_confirm(restore=True), None, 14, 38)
        ok = self._btn(ok_label, lambda: self._confirm_yes(on_ok), "danger", 14, 38)
        rr.addWidget(cancel); rr.addWidget(ok)
        c.addLayout(rr)
        v.addWidget(card, 0, Qt.AlignHCenter)
        v.addStretch(1)
        self._confirm_overlay = ov
        self._confirm_action = on_ok
        self._confirm_prev_focus = QApplication.focusWidget()
        ov.show()
        ov.raise_()
        # 默认焦点必须在「取消」：手滑一下 A 只会关掉窗口，不会删源。
        QTimer.singleShot(0, lambda b=cancel: self._focus(b, scroll=False))

    def _confirm_yes(self, on_ok):
        self._close_confirm(restore=False)
        if self._busy_text:
            return
        try:
            if on_ok is not None:
                on_ok()
        except Exception:
            traceback.print_exc()

    def _show_exit_confirm(self):
        """Second B on the home page: ask before leaving for Miyoo MainUI."""
        self._show_confirm(
            "退出 TVBox 影视？",
            "观看进度、收藏、直播源和设置都已保存。\n退出后会回到 Miyoo 原版主界面。",
            "退出", self._do_exit_app)

    def _do_exit_app(self):
        try:
            self._close_confirm(restore=False)
            self._save_route()
            print("[tvbox] user confirmed exit -> closing UI", flush=True)
            QCoreApplication.exit(0)
        except Exception:
            traceback.print_exc()

    # ------------------------------------------------------------------
    # image loading (via existing /api/img proxy/cache)
    # ------------------------------------------------------------------
    def load_image(self, pic, cb):
        if not pic:
            cb(None)
            return
        if pic in self._img_cache:
            cb(self._img_cache.get(pic))
            return
        self._img_waiters.setdefault(pic, []).append(cb)
        if pic in self._img_loading:
            return
        self._img_loading.add(pic)
        self._start_async(lambda: self._image_bytes(pic),
                          lambda ok, val, pic=pic: self._finish_image(pic, val if ok else None),
                          None)

    def _finish_image(self, pic, data):
        self._img_loading.discard(pic)
        pm = None
        if data:
            try:
                im = QImage.fromData(data)
                if not im.isNull():
                    pm = QPixmap.fromImage(im)
            except Exception:
                pm = None
        if len(self._img_cache) > 400:
            self._img_cache.clear()
        self._img_cache[pic] = pm
        waiters = self._img_waiters.pop(pic, [])
        for cb in waiters:
            try:
                cb(pm)
            except RuntimeError:
                pass
            except Exception:
                traceback.print_exc()

    # ------------------------------------------------------------------
    # focus navigation (same geometry idea as the old web UI, native now)
    # ------------------------------------------------------------------
    def _focusables(self):
        ov = getattr(self, "_confirm_overlay", None)
        if ov is not None:
            try:
                if ov.isVisible():
                    return [w for w in ov.findChildren(QWidget)
                            if w.property("tvfocus") and w.isVisible() and w.isEnabled()]
            except RuntimeError:
                self._confirm_overlay = None
        out = []
        for w in self.findChildren(QWidget):
            try:
                if w.property("tvfocus") and w.isVisible() and w.isEnabled():
                    out.append(w)
            except Exception:
                pass
        return out

    def _scroll_parent(self, w):
        p = w.parentWidget()
        while p is not None and not isinstance(p, QScrollArea):
            p = p.parentWidget()
        return p

    def _focus(self, w, scroll=True):
        if w is None or not w.isVisible() or not w.isEnabled():
            return False
        w.setFocus(Qt.OtherFocusReason)
        if scroll:
            sc = self._scroll_parent(w)
            if sc is not None:
                sc.ensureWidgetVisible(w, 8, 30)
        return True

    def _focus_first(self, prefer=None):
        # Wait one event-loop turn: new page widgets are not yet marked
        # visible/laid-out immediately after QScrollArea.setWidget(), and
        # grabbing focus before that would silently leave focus on the top bar.
        tok = self.nav_token

        def run():
            if tok != self.nav_token:
                return
            # Keep short pages top-aligned; without a trailing stretch the
            # QVBoxLayout spreads a 2-line error message over the full screen.
            if getattr(self, "_stretched_page", None) is not self._page:
                self._stretched_page = self._page
                self._page_lay.addStretch(1)
            # Size the page BEFORE focusing: ensureWidgetVisible() must not
            # run against the pre-layout (squeezed, 416px) page.
            self._auto_size_current_page()
            self._focus_first_now(prefer)
        QTimer.singleShot(0, run)

    def _focus_first_now(self, prefer=None):
        if prefer is not None and prefer.isVisible() and prefer.isEnabled():
            return self._focus(prefer)
        cands = self._focusables()
        inpage = [w for w in cands if self._page is not None and self._page.isAncestorOf(w)]
        if inpage:
            return self._focus(inpage[0])
        if cands:
            return self._focus(cands[0])
        return False

    def focus_move(self, direction):
        cur = QApplication.focusWidget()
        if cur is None or not cur.isVisible():
            self._focus_first(); return
        ww, hh = self.width(), self.height()
        p = cur.mapTo(self, QPoint(0, 0))
        cr = (p.x(), p.y(), cur.width(), cur.height())
        cx = cr[0] + cr[2] / 2.0; cy = cr[1] + cr[3] / 2.0
        sign = 1 if direction in ("right", "down") else -1
        horiz = direction in ("left", "right")
        best, best_score = None, 1e30
        for w in self._focusables():
            if w is cur:
                continue
            p = w.mapTo(self, QPoint(0, 0))
            x, y, ww = p.x(), p.y(), w.width(); wh = w.height()
            if ww <= 0 or wh <= 0:
                continue
            ex = x + ww / 2.0; ey = y + wh / 2.0
            axis = ((ex - cx) if horiz else (ey - cy)) * sign
            if axis <= 1:
                continue
            if horiz:
                overlap = min(cr[1] + cr[3], y + wh) - max(cr[1], y)
            else:
                overlap = min(cr[0] + cr[2], x + ww) - max(cr[0], x)
            if overlap > 0:
                score = axis - overlap * 4.2
            else:
                score = axis * 2.2 + 500 + abs((ey - cy) if horiz else (ex - cx))
            if score < best_score:
                best_score, best = score, w
        if best is not None:
            self._focus(best)
        else:
            bar = self.scroll.verticalScrollBar()
            if direction == "down":
                bar.setValue(bar.value() + 110)
            elif direction == "up":
                bar.setValue(bar.value() - 110)

    def eventFilter(self, obj, event):
        try:
            if event.type() == QEvent.KeyPress and not self.kb.isVisible():
                k = event.key()
                if k in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Left, Qt.Key_Right):
                    if self._busy_text:
                        return True
                    self.focus_move({Qt.Key_Up: "up", Qt.Key_Down: "down",
                                     Qt.Key_Left: "left", Qt.Key_Right: "right"}[k])
                    return True
        except Exception:
            traceback.print_exc()
        return super(TVBoxWindow, self).eventFilter(obj, event)

    # ------------------------------------------------------------------
    # routing
    # ------------------------------------------------------------------
    def _parse_path(self, path):
        if not path or not isinstance(path, str):
            return ("home", {})
        if path.startswith("#"):
            path = path[1:]
        p = urlsplit(path)
        name = p.path.strip("/") or "home"
        params = {k: (v[-1] if v else "") for k, v in parse_qs(p.query).items()}
        return name, params

    def _route_path(self, name=None, params=None):
        if name is None:
            name, params = self.route
        if params is None:
            params = {}
        pairs = []
        for k, v in params.items():
            if v is None:
                continue
            pairs.append((k, str(v)))
        q = urlencode(pairs)
        return "/" + name + (("?" + q) if q else "")

    def _save_route(self):
        try:
            self.ctx.store.save_session(last_route=self._route_path())
        except Exception:
            pass

    def _update_nav(self):
        which = self.NAV_FOR.get(self.route[0], "")
        for k, b in self.nav_btns.items():
            b.setChecked(k == which)

    def navigate(self, name, params=None, push=True, _initial=False):
        if params is None:
            params = {}
        if getattr(self, "_confirm_overlay", None) is not None:
            self._close_confirm(restore=False)
        if os.environ.get("TVBOX_DEBUG_UI") == "1":
            print("[ui] navigate ->", name, params, "token-before", self.nav_token, flush=True)
        if not _initial and self.route is not None:
            if push:
                self.history.append((self.route[0], dict(self.route[1])))
                if len(self.history) > 30:
                    self.history.pop(0)
        # a navigation cancels pending busy overlays / old async callbacks
        self._clear_busy()
        self._hide_kb_silently()
        self.route = (name, params)
        self._save_route()
        self.nav_token += 1
        self._text_edit = None
        self._detail_meta = None
        self._update_nav()
        self._render_route(name, params, self.nav_token)

    def reload_route(self):
        self.navigate(self.route[0], dict(self.route[1]), push=False)

    def go_back(self):
        if self.kb.isVisible():
            self.toggle_keyboard(False)
            return
        ov = getattr(self, "_confirm_overlay", None)
        if ov is not None:
            try:
                if ov.isVisible():
                    self._close_confirm(restore=True)
                    return
            except RuntimeError:
                self._confirm_overlay = None
        # Home is the main menu/root.  Another B there asks whether to leave
        # the app (default focus is Cancel; B again also cancels).
        if self.route[0] == "home":
            self._show_exit_confirm()
            return
        if self.history:
            name, params = self.history.pop()
            self.navigate(name, params, push=False)
        elif self.route[0] != "home":
            self.navigate("home", {}, push=False)

    def open_detail(self, sid, vid):
        self.navigate("detail", {"sid": str(sid or ""), "id": str(vid or "")})

    # ------------------------------------------------------------------
    # page scaffold
    # ------------------------------------------------------------------
    def _new_page(self):
        page = QWidget()
        if os.environ.get("TVBOX_DEBUG_UI") == "1":
            print("[ui] new_page", id(page), "from:", flush=True)
            for ln in traceback.format_stack(limit=4)[:-1]:
                print("    " + ln.strip().splitlines()[-1], flush=True)
        page.setObjectName("page")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(14, 10, 14, 12)
        lay.setSpacing(7)
        old = self.scroll.takeWidget()
        self.scroll.setWidget(page)
        self._page = page
        self._page_lay = lay
        self.scroll.verticalScrollBar().setValue(0)
        if old is not None:
            old.deleteLater()
        return page, lay


    def _loading_page(self, text="加载中…"):
        page, lay = self._new_page()
        lab = L(text, 14, "#8d9cb5")
        lab.setAlignment(Qt.AlignCenter)
        lay.addSpacing(70)
        lay.addWidget(lab)
        lay.addStretch(1)
        return page, lay

    def _heading(self, lay, title, sub=None):
        h = L(title, 23, "#edf3ff", True)
        lay.addWidget(h)
        if sub:
            lay.addWidget(L(sub, 11, "#8d9cb5", wrap=True))
        return h

    def _section(self, lay, title, note=None):
        row = QHBoxLayout()
        row.setSpacing(6)
        bar = QFrame(); bar.setFixedSize(4, 17); bar.setStyleSheet("background:#ffb14a;border-radius:2px;")
        row.addWidget(bar)
        row.addWidget(L(title, 16, "#edf3ff", True))
        if note:
            row.addWidget(L(note, 10, "#7c8ba3"))
        row.addStretch(1)
        lay.addLayout(row)

    def _btn(self, text, cb, role=None, px=13, h=None, icon=None, icon_color="#e8f0ff"):
        b = QPushButton(text)
        # QPushButton.clicked emits a bool.  If we connect cb directly, PyQt
        # feeds that bool into the first optional lambda parameter and
        # overwrites captured defaults such as sid / tid / episode index
        # (sid became False -> "缺少 sid / 分类参数").  Drop the signal arg.
        b.clicked.connect(lambda checked=False, _cb=cb: _cb())
        if icon:
            b.setIcon(QIcon(_glyph_pixmap(icon, 20, icon_color)))
            b.setIconSize(QSize(19, 19))
        b.setFocusPolicy(Qt.StrongFocus)
        b.setProperty("tvfocus", True)
        b.setCursor(Qt.PointingHandCursor)
        if role:
            b.setProperty("role", role)
        if px:
            f = QFont(b.font()); f.setPixelSize(px); b.setFont(f)
        if h:
            b.setFixedHeight(h)
        return b

    def _back_button(self, lay, h=27):
        row = QHBoxLayout(); row.setSpacing(6)
        b = self._btn("‹ 返回", self.go_back, "ghost", h=h)
        row.addWidget(b); row.addStretch(1)
        lay.addLayout(row)
        return b

    def _hint_label(self, text, px=11, color="#8d9cb5"):
        return L(text, px, color, wrap=True)

    def _grid(self, parent_lay, items, cols=5, meta_fn=None, on_more=None):
        g = QGridLayout()
        g.setHorizontalSpacing(7)
        g.setVerticalSpacing(8)
        g.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        for i, it in enumerate(items):
            meta = meta_fn(it) if meta_fn else None
            card = CardButton(self, it, meta=meta)
            g.addWidget(card, i // cols, i % cols)
        parent_lay.addLayout(g)
        return g

    # ------------------------------------------------------------------
    # keyboard bridge (reuses the Keyboard class and pinyin.json)
    # ------------------------------------------------------------------
    def _current_text_edit(self):
        w = QApplication.focusWidget()
        if isinstance(w, QLineEdit) and w.isVisible():
            return w
        w = self._text_edit
        if w is not None:
            try:
                if w.isVisible():
                    return w
            except RuntimeError:
                self._text_edit = None
        return None

    def _hide_kb_silently(self):
        if self.kb.isVisible():
            self.kb.setVisible(False)
            self.hint.setVisible(True)
            self._text_target = None
            self._pre_kb_focus = None

    def toggle_keyboard(self, show=None):
        vis = (not self.kb.isVisible()) if show is None else show
        if vis:
            if self.kb.isVisible():
                return
            te = self._current_text_edit()
            if te is None:
                self._toast("当前页面没有输入框", True)
                return
            self._text_target = te
            self._pre_kb_focus = QApplication.focusWidget()
            try:
                te.deselect(); te.end(False)
            except Exception:
                pass
            te.setFocus(Qt.OtherFocusReason)
            self.kb.setVisible(True)
            self.hint.setVisible(False)
            if self.kb.buttons:
                first = self.kb.pos.get((1, 0), self.kb.buttons[0])
                first.setFocus(Qt.OtherFocusReason)
            QTimer.singleShot(0, lambda t=te: self._ensure_widget_scrolled(t))
        else:
            self.kb.setVisible(False)
            self.hint.setVisible(True)
            w = self._text_target
            try:
                if w is not None and w.isVisible():
                    self._focus(w)
                elif self._pre_kb_focus is not None and self._pre_kb_focus.isVisible():
                    self._focus(self._pre_kb_focus)
            except RuntimeError:
                pass
            self._text_target = None
            self._pre_kb_focus = None

    def _ensure_widget_scrolled(self, w):
        try:
            if w is None or not w.isVisible():
                return
            sc = self._scroll_parent(w)
            if sc is not None:
                sc.ensureWidgetVisible(w, 8, 30)
        except RuntimeError:
            pass

    def insert_text(self, text):
        w = self._text_target
        if w is None:
            w = self._current_text_edit()
        if w is None:
            return
        try:
            w.insert(text)
        except RuntimeError:
            pass

    def press_key(self, key):
        w = self._text_target
        if w is None:
            w = self._current_text_edit()
        if w is None:
            return
        try:
            if key == "Return":
                w.returnPressed.emit()
            elif key == "BackSpace":
                w.backspace()
        except RuntimeError:
            pass

    def activate_focus(self):
        if self._busy_text:
            return
        w = QApplication.focusWidget()
        if w is None:
            self._focus_first(); return
        if isinstance(w, QLineEdit):
            self.toggle_keyboard(True)
            return
        try:
            if hasattr(w, "click") and isinstance(w, QAbstractButton):
                w.click()
                return
            self._focus_first()
        except Exception as e:
            print("[tvbox] activate: %s" % e, flush=True)

    def scroll_by_px(self, dx, dy):
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.value() + int(dy))

    def hotkey(self, name):
        if name == "start":
            # On the search page START is the quick "done": close the IME and
            # submit the current query by activating the normal search action.
            if self.route[0] == "search":
                if self.kb.isVisible():
                    self.toggle_keyboard(False)
                self._search_submit()
                return
            self.navigate("home", {}, push=True)
            return
        if self.kb.isVisible():
            return
        if name == "x":
            if self.route[0] == "detail" and self._detail_meta:
                self.toggle_favorite()
        elif name == "y":
            if self.route[0] == "detail" and self._detail_meta:
                self.reswap()
        elif name == "r2":
            # jump to the focused / first "更多/下一页" if a page has one
            b = getattr(self, "_more_button", None)
            if b is not None:
                try:
                    if b.isVisible():
                        b.click()
                except RuntimeError:
                    pass

    # ------------------------------------------------------------------
    # timers: play request / ui events / HDMI
    # ------------------------------------------------------------------
    def poll_ui(self):
        try:
            while True:
                try:
                    ev = self.ctx.ui_events.get_nowait()
                except Exception:
                    break
                action = (ev or {}).get("action")
                if action == "keyboard":
                    self.toggle_keyboard(True)
                elif action == "keyboard_toggle":
                    self.toggle_keyboard()
                elif action == "home":
                    self.navigate("home", {}, push=True)
                elif action == "back":
                    self.go_back()
        except Exception as e:
            print("[tvbox] ui event: %s" % e, flush=True)
        if self.ctx.play_requested.is_set() and not self._pending_quit:
            self._pending_quit = True
            print("[tvbox] play requested -> closing UI for player", flush=True)
            QCoreApplication.exit(0)

    def poll_hdmi(self):
        cur = _hdmi_connected()
        if cur != self._hdmi_initial and not self._pending_quit:
            print("[tvbox] HDMI status changed -> restart UI", flush=True)
            self._save_route()
            QTimer.singleShot(200, lambda: QCoreApplication.exit(42))

    # ------------------------------------------------------------------
    # route dispatch
    # ------------------------------------------------------------------
    def _render_route(self, name, params, token):
        if os.environ.get("TVBOX_DEBUG_UI") == "1":
            print("[ui] render", name, "token", token, "page", getattr(self, "_page", None), flush=True)
        if name == "home":
            self._render_home(token)
        elif name == "library":
            self._render_library(token)
        elif name == "live":
            self._render_live(params, token)
        elif name == "source":
            self._render_source(params, token)
        elif name == "list":
            self._render_list(params, token)
        elif name == "merged":
            self._render_merged(params, token)
        elif name == "search":
            self._render_search(params, token)
        elif name == "detail":
            self._render_detail(params, token)
        elif name == "favorites":
            self._render_favorites(token)
        elif name == "history":
            self._render_history(token)
        elif name == "settings":
            self._render_settings(token)
        elif name == "txt":
            self._render_txt(token)
        elif name == "import":
            self._render_import(token)
        elif name == "spider":
            self._render_spider(token)
        else:
            page, lay = self._new_page()
            self._heading(lay, "没有这个页面", self._route_path())
            lay.addWidget(self._btn("回到首页", lambda: self.navigate("home", {}, push=True), "primary"))
            self._focus_first()

    def _render_placeholder(self, name, params, token):
        page, lay = self._new_page()
        self._heading(lay, name, "native UI")
        self._focus_first()
        raise NotImplementedError()

    # ------------------------------------------------------------------
    # HOME
    # ------------------------------------------------------------------
    def _render_home(self, token):
        try:
            boot = self.api_get("/api/bootstrap")
        except Exception as e:
            page, lay = self._new_page()
            self._heading(lay, "首页", "读取本地数据失败")
            self._show_error(lay, str(e), retry=True)
            return
        self.boot = boot
        page, lay = self._new_page()
        sources = boot.get("sources") or []
        sup = [s for s in sources if s.get("supported")]
        act = int(boot.get("active_count") or 0)
        stats = "%d / %d 个 MacCMS 源 · %d 个订阅 · %d 个收藏" % (
            act, len(sup), len(boot.get("subscriptions") or []),
            len(boot.get("favorites") or []))
        # Kodi-Estuary inspired hero panel: gradient, brand icon, tagline,
        # stats and quick actions in one compact card.
        hero = QFrame()
        hero.setObjectName("hero")
        hl = QHBoxLayout(hero); hl.setContentsMargins(16, 11, 14, 11); hl.setSpacing(8)
        left = QVBoxLayout(); left.setSpacing(2)
        left.addWidget(L("MIYOO FLIP · TVBOX", 10, "#ffbd6b", True))
        left.addWidget(L("把片单装进口袋。", 26, "#ffffff", True))
        left.addWidget(L("MacCMS 聚合 · TVBox 订阅 · RKMPP 硬解 · 原中文输入法", 11, "#a9bbd2"))
        left.addWidget(L(stats, 11, "#8d9cb5"))
        hl.addLayout(left, 1)
        art = QLabel()
        art_pm = QPixmap(os.path.join(BASE, "icon.png"))
        if not art_pm.isNull():
            art.setPixmap(art_pm.scaled(72, 72, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            art.setAlignment(Qt.AlignCenter)
            art.setStyleSheet("background:transparent;")
            hl.addWidget(art, 0, Qt.AlignVCenter)
        lay.addWidget(hero)

        row = QHBoxLayout()
        row.setSpacing(6)
        b_search = self._btn("开始搜索", lambda: self.navigate("search", {"q": ""}, push=True),
                             "primary", 14, 32, icon="search", icon_color="#21150a")
        b_lib = self._btn("浏览片库", lambda: self.navigate("library", {}, push=True), h=32, icon="library")
        b_live = self._btn("电视直播", lambda: self.navigate("live", {}, push=True), h=32, icon="live")
        b_txt = self._btn("订阅.txt", lambda: self.navigate("txt", {}, push=True), h=32, icon="list")
        b_set = self._btn("源与设置", lambda: self.navigate("settings", {}, push=True), h=32, icon="settings")
        b_his = self._btn("观看记录", lambda: self.navigate("history", {}, push=True), h=32, icon="clock")
        for b in (b_search, b_lib, b_live, b_txt, b_set, b_his):
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        if not sup:
            lay.addWidget(L("当前没有可用的 MacCMS 源：去「设置」添加订阅，或切回内置源。", 12, "#ffb0bc", wrap=True))

        hist = (boot.get("history") or [])[:10]
        if hist:
            self._section(lay, "继续观看", "%d 条记录" % len(boot.get("history") or []))
            self._grid(lay, hist, 5,
                       meta_fn=lambda h: ("看到 " + h["ep_name"]) if h.get("ep_name") else "")
        else:
            self._section(lay, "继续观看")
            lay.addWidget(L("还没有观看记录。选一部片，点一集播放，这里就会记下进度。", 12, "#7c8ba3", wrap=True))

        # latest row (async)
        self._section(lay, "最近更新", "正在抓取…")
        box = QWidget()
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 0, 0, 0); bl.setSpacing(6)
        bl.addWidget(L("正在向最快的内置源取最新内容…", 12, "#8d9cb5"))
        lay.addWidget(box)
        lay.addWidget(L("片源来自公开的 MacCMS 网页接口；本 App 不存储、不转存任何影视内容。",
                        10, "#5e6e88", wrap=True))
        self._more_button = None
        self._focus_first(prefer=b_search)
        self._start_async(lambda: self.api_get("/api/latest"),
                          lambda ok, val: self._home_latest_done(ok, val, token, bl), token)

    def _home_latest_done(self, ok, val, token, bl):
        try:
            _clear_layout(bl)
            if not ok:
                bl.addWidget(L("最近更新暂时没取到：" + str(val), 12, "#ffb0bc", wrap=True))
                return
            items = (val.get("items") or [])[:15]
            if not items:
                bl.addWidget(L("没有取到更新：当前源可能超时或失效，去「设置」点全部测速看看。",
                               12, "#7c8ba3", wrap=True))
                return
            self._grid(bl, items, 5)
        except Exception:
            traceback.print_exc()

    def _show_error(self, lay, msg, retry=True, extra=None):
        lab = L(str(msg), 13, "#ffb0bc", wrap=True)
        lay.addWidget(lab)
        row = QHBoxLayout(); row.setSpacing(6)
        if retry:
            b = self._btn("重试", self.reload_route, "primary")
            row.addWidget(b)
        b2 = self._btn("返回", self.go_back, "ghost")
        row.addWidget(b2)
        if extra:
            row.addWidget(extra)
        row.addStretch(1)
        lay.addLayout(row)
        if retry:
            self._focus_first(prefer=b)
        else:
            self._focus_first(prefer=b2)

    def _render_source_or_list_missing(self):
        page, lay = self._new_page()
        self._heading(lay, "页面参数不对", "请返回重新选择")
        self._show_error(lay, "缺少 sid / 分类参数。", retry=False)

    # ------------------------------------------------------------------
    # LIVE TV (lives pushed by TVBox subscription configs)
    # ------------------------------------------------------------------
    def _render_live(self, params, token):
        idx_s = str(params.get("idx") or "").strip()
        if not idx_s:
            self._render_live_sources(token)
            return
        try:
            idx = int(idx_s)
        except Exception:
            self._render_live_sources(token)
            return
        group = str(params.get("group") or "")
        page, lay = self._new_page()
        self._heading(lay, "电视直播",
                      "上下键换台 · A 呼出电视台分类和频道列表 · B 退出直播")
        box = QWidget(); bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 0, 0, 0); bl.setSpacing(6)
        bl.addWidget(L("正在读取直播源里的频道…（最长约 14 秒）", 12, "#8d9cb5"))
        lay.addWidget(box)
        self._live_data = None
        self._focus_first()
        force = "1" if str(params.get("force") or "") == "1" else "0"
        self._start_async(lambda: self.api_get("/api/live/channels",
                                              {"idx": idx, "force": force}, timeout=32),
                          lambda ok, val: self._live_channels_done(
                              ok, val, token, idx, group, bl), token)

    def _render_live_sources(self, token):
        try:
            r = self.api_get("/api/lives")
        except Exception as e:
            page, lay = self._new_page()
            self._heading(lay, "电视直播", "读取直播源失败")
            self._show_error(lay, str(e), retry=True)
            return
        srcs = (r.get("sources") or []) if isinstance(r, dict) else []
        disabled_count = int(r.get("disabled_count") or 0) if isinstance(r, dict) else 0
        page, lay = self._new_page()
        self._heading(lay, "电视直播",
                      "从订阅配置的 lives 读取；播放中 ↑↓ 换台，A 弹出分类与频道列表")
        if not srcs:
            if disabled_count:
                lay.addWidget(L("当前 %d 个直播源都被测速自动停用了。可以点「恢复已停用」重新测速，"
                                "或导入新的带 lives 订阅。" % disabled_count, 12, "#ffc0c8", wrap=True))
            else:
                lay.addWidget(L("还没有直播源。请先在「设置 → 添加订阅 / 配置」导入一个"
                                "带 lives 的 TVBox 配置或订阅，再回来刷新。", 12, "#ffc0c8", wrap=True))
            acts = QHBoxLayout(); acts.setSpacing(6); first = None
            if disabled_count:
                b_restore = self._btn("恢复已停用 (%d)" % disabled_count,
                                      self.live_restore_disabled, "primary", 13, 31)
                acts.addWidget(b_restore); first = b_restore
            b = self._btn("去设置导入订阅", lambda: self.navigate("settings", {}, push=True),
                          None if first is not None else "primary")
            acts.addWidget(b); acts.addStretch(1); lay.addLayout(acts)
            self._focus_first(prefer=first or b)
            return
        acts = QHBoxLayout(); acts.setSpacing(6)
        b_probe = self._btn("批量测速直播源", self.live_probe_all, "primary", 13, 31)
        acts.addWidget(b_probe)
        if disabled_count:
            b_restore = self._btn("恢复已停用 (%d)" % disabled_count,
                                  self.live_restore_disabled, None, 13, 31)
            acts.addWidget(b_restore)
        acts.addStretch(1); lay.addLayout(acts)
        lay.addWidget(L("点「批量测速直播源」逐个拉取并检查能否解析出频道；拉不到或 0 个频道的会自动停用，"
                        "已停用项从列表隐藏（可恢复）。若全部测不通则保持原样，避免断网误杀。",
                        11, "#8d9cb5", wrap=True))
        lay.addWidget(L("%d 个直播源来自已导入的订阅 lives；频道和线路由源站提供，可能随时失效。"
                        % len(srcs), 11, "#8d9cb5", wrap=True))
        g = QGridLayout(); g.setHorizontalSpacing(6); g.setVerticalSpacing(6)
        first = None
        for i, s in enumerate(srcs[:60]):
            nm = s.get("name") or "直播源%d" % (i + 1)
            if s.get("has_epg"):
                nm = nm + " · 节目单"
            b = self._btn(_elide(nm, 22),
                          lambda idx=s.get("idx"): self.navigate(
                              "live", {"idx": str(idx)}, push=True), "chip", 12, 29)
            _tint_tile(b, i)
            g.addWidget(b, i // 2, i % 2)
            if first is None:
                first = b
        lay.addLayout(g)
        if len(srcs) > 60:
            lay.addWidget(L("只显示前 60 个直播源，共有 %d 个。" % len(srcs),
                            10, "#5e6e88", wrap=True))
        self._focus_first(prefer=first)

    def live_probe_all(self):
        if self._busy_text:
            return
        self._set_busy("正在批量测速直播源…\n逐个拉取并检查频道，失效的会自动停用\n最长约 1 分钟，请稍候")
        self._start_async(lambda: self.api_post("/api/live/probe_all", timeout=120),
                          self._live_probe_done, self.nav_token)

    def _live_probe_done(self, ok, val):
        self._clear_busy()
        if not ok:
            self._toast("直播源测速失败：%s" % str(val)[:160], True); return
        if not isinstance(val, dict) or not val.get("ok"):
            self._toast("直播源测速失败：%s" %
                        ((val or {}).get("error") if isinstance(val, dict) else str(val)[:160]),
                        True); return
        total = int(val.get("total") or 0); good = int(val.get("good_count") or 0)
        auto = val.get("auto_disabled") or []
        if val.get("all_failed"):
            self._toast("全部 %d 个直播源都测不通（可能断网或源站集体失效），没有停用任何源。" % total,
                        True)
        elif auto:
            self._toast("测速完成：%d/%d 可用，已自动停用 %d 个失效直播源" %
                        (good, total, len(auto)))
        else:
            self._toast("测速完成：%d/%d 可用，没有需要停用的直播源" % (good, total))
        self.reload_route()

    def live_restore_disabled(self):
        if self._busy_text:
            return
        self._set_busy("正在恢复已停用的直播源…")
        self._start_async(lambda: self.api_post("/api/live/enable_disabled"),
                          self._live_restore_done, self.nav_token)

    def _live_restore_done(self, ok, val):
        self._clear_busy()
        if not ok:
            self._toast("恢复直播源失败：%s" % str(val)[:160], True); return
        if not isinstance(val, dict) or not val.get("ok"):
            self._toast("恢复直播源失败：%s" % ((val or {}).get("error") or "未知错误"), True); return
        n = int(val.get("restored") or 0)
        self._toast("已恢复 %d 个直播源；可再次点「批量测速直播源」" % n)
        self.reload_route()

    def _live_channels_done(self, ok, val, token, idx, group, bl):
        try:
            _clear_layout(bl)
            if not ok:
                bl.addWidget(L("直播源读取失败：" + str(val), 12, "#ffb0bc", wrap=True))
                bl.addWidget(self._btn("重试", self.reload_route, "primary"))
                return
            if not isinstance(val, dict) or not val.get("ok"):
                err = val.get("error") if isinstance(val, dict) else "直播源读取失败"
                bl.addWidget(L("直播源读取失败：" + str(err or "未知错误"), 12, "#ffb0bc", wrap=True))
                bl.addWidget(self._btn("重试", self.reload_route, "primary"))
                return
            self._live_data = val
            src = val.get("source") or {}
            channels = val.get("channels") or []
            groups = val.get("groups") or []
            if not channels:
                bl.addWidget(L("这个直播源没有可识别的频道。", 12, "#ffb0bc", wrap=True))
                return
            if not group:
                bl.addWidget(L("直播源「%s」 · %d 个频道 · %d 个分类" %
                               (src.get("name") or ("#%d" % idx), len(channels), len(groups)),
                               12, "#a9bbd2", wrap=True))
                g = QGridLayout(); g.setHorizontalSpacing(6); g.setVerticalSpacing(6)
                first = None
                for i, gp in enumerate(groups):
                    nm = gp.get("name") or "未分组"
                    b = self._btn("%s (%d)" % (_elide(nm, 18), int(gp.get("count") or 0)),
                                  lambda gname=nm: self.navigate(
                                      "live", {"idx": str(idx), "group": gname}, push=True),
                                  "chip", 13, 30)
                    _tint_tile(b, i)
                    g.addWidget(b, i // 3, i % 3)
                    if first is None:
                        first = b
                bl.addLayout(g)
                bl.addWidget(L("选择分类后列出电视台；进播放器后上下键直接换台、A 打开频道列表。",
                               10, "#7c8ba3", wrap=True))
                self._focus_first(prefer=first)
                return
            in_group = [(i, c) for i, c in enumerate(channels) if (c.get("group") or "未分组") == group]
            backcls = self._btn("‹ 返回分类", lambda: self.navigate("live", {"idx": str(idx)}, push=True),
                                "ghost", 12, 28)
            if not in_group:
                bl.addWidget(L("这个直播源里找不到分类「%s」。" % group, 12, "#ffc0c8", wrap=True))
                bl.addWidget(backcls)
                return
            top = QHBoxLayout(); top.setSpacing(6)
            top.addWidget(backcls)
            top.addWidget(L("分类「%s」 · %d 个频道" % (group, len(in_group)), 13, "#a9bbd2"))
            top.addStretch(1)
            bl.addLayout(top)
            g = QGridLayout(); g.setHorizontalSpacing(5); g.setVerticalSpacing(5)
            first = None
            for j, (ci, c) in enumerate(in_group):
                label = "%03d %s" % (int(c.get("number") or ci + 1), c.get("name") or "频道")
                b = self._btn(_elide(label, 22),
                              lambda cid=c.get("id"), nm=c.get("name"):
                                  self.live_play(idx, cid, nm), "chip", 12, 27)
                _tint_tile(b, j)
                g.addWidget(b, j // 4, j % 4)
                if first is None:
                    first = b
            bl.addLayout(g)
            bl.addWidget(L("A 观看；进直播后上下键直接换台，A 弹出的「频道列表」可切分类/选台。",
                           10, "#7e8da5", wrap=True))
            self._focus_first(prefer=first)
        except Exception:
            traceback.print_exc()

    def live_play(self, idx, cid, name=""):
        if self._busy_text:
            return
        self._set_busy("正在打开电视直播…\n%s\n请稍候" % (name or "频道"))
        body = {"idx": int(idx), "channel": str(cid), "route": self._route_path()}
        self._start_async(lambda: self.api_post("/api/live/play", body, timeout=30),
                          lambda ok, val: self._play_done(ok, val, self.nav_token),
                          self.nav_token)

    # ------------------------------------------------------------------
    # LIBRARY
    # ------------------------------------------------------------------
    def _render_library(self, token):
        try:
            sources = self.api_get("/api/sources").get("sources") or []
        except Exception as e:
            page, lay = self._new_page()
            self._heading(lay, "片库")
            self._show_error(lay, str(e), retry=True)
            return
        srcs = [s for s in sources if s.get("supported") and s.get("enabled")]
        page, lay = self._new_page()
        self._heading(lay, "片库", "先选一个源看它的分类；或者用下面的「聚合分类」一次搜多个源")

        self._section(lay, "已启用源", "%d 个" % len(srcs))
        allrow = QHBoxLayout(); allrow.setSpacing(6)
        b_enable_all = self._btn("全部启用", self.source_enable_all, "on", 12, 28)
        allrow.addWidget(b_enable_all)
        allrow.addWidget(L("把订阅里的 MacCMS 源一次性全开", 10, "#7c8ba3"))
        allrow.addStretch(1)
        lay.addLayout(allrow)
        first_src_btn = None
        if srcs:
            g = QGridLayout(); g.setHorizontalSpacing(7); g.setVerticalSpacing(6)
            for i, s in enumerate(srcs):
                st = s.get("state")
                if st == "ok":
                    info = "分类 %s · %.1fs" % (s.get("class_count") or 0, s.get("elapsed") or 0)
                elif st == "error":
                    info = "失败：" + (s.get("state_error") or "超时")
                else:
                    info = "未测速"
                txt = "%s   %s" % (s.get("name") or "", info)
                b = self._btn(_elide(txt, 42), lambda sid=s["id"], nm=s.get("name", ""): self.navigate(
                    "source", {"sid": sid, "name": nm}, push=True), px=12, h=32)
                b.setStyleSheet("QPushButton { text-align: left; }")
                g.addWidget(b, i // 2, i % 2)
                if first_src_btn is None:
                    first_src_btn = b
            lay.addLayout(g)
        else:
            lay.addWidget(L("当前没有启用的 MacCMS 源。去设置添加订阅，或切回内置源。",
                            12, "#ffc0c8", wrap=True))
            b0 = self._btn("去设置", lambda: self.navigate("settings", {}, push=True), "primary")
            lay.addWidget(b0)
            first_src_btn = b0

        self._section(lay, "聚合分类", "同名分类会合并各源")
        box = QWidget(); bl = QVBoxLayout(box); bl.setContentsMargins(0, 0, 0, 0)
        lbl = L("正在读取各源分类（最长约 9 秒）…", 12, "#8d9cb5")
        bl.addWidget(lbl)
        lay.addWidget(box)
        self._focus_first(prefer=first_src_btn)
        self._start_async(lambda: self.api_get("/api/classes_all", {"deadline": 9}, timeout=30),
                          lambda ok, val: self._library_classes_done(ok, val, token, bl), token)

    def _library_classes_done(self, ok, val, token, bl):
        try:
            _clear_layout(bl)
            if not ok:
                bl.addWidget(L("分类读取失败：" + str(val), 12, "#ffb0bc", wrap=True))
                return
            groups = val.get("groups") or []
            if not groups:
                bl.addWidget(L("还没有分类：源可能都超时了，去设置点「全部测速」。", 12, "#7c8ba3", wrap=True))
                return
            g = QGridLayout(); g.setHorizontalSpacing(5); g.setVerticalSpacing(5)
            for i, it in enumerate(groups[:80]):
                nm = it.get("name") or ""
                c = len(it.get("sources") or [])
                b = self._btn("%s (%d)" % (nm, c), lambda n=nm: self.navigate("merged", {"name": n}, push=True),
                              "chip", 12, 26)
                _tint_tile(b, i)
                g.addWidget(b, i // 4, i % 4)
            bl.addLayout(g)
            if len(groups) > 80:
                bl.addWidget(L("只显示前 80 个分类，共 %d 个。也可以进单个源查看全部。" % len(groups),
                               10, "#5e6e88", wrap=True))
            errs = val.get("errors") or []
            if errs:
                names = "、".join(str(e.get("name")) for e in errs[:4])
                bl.addWidget(L("部分源没返回分类：%s%s" % (names, "…" if len(errs) > 4 else ""),
                               10, "#6c7e97", wrap=True))
        except Exception:
            traceback.print_exc()

    # ------------------------------------------------------------------
    # SOURCE -> CLASSES
    # ------------------------------------------------------------------
    def _render_source(self, params, token):
        sid = params.get("sid") or ""
        if not sid:
            self._render_source_or_list_missing(); return
        name = params.get("name") or ""
        if not name:
            try:
                for s in self.api_get("/api/sources").get("sources") or []:
                    if s.get("id") == sid:
                        name = s.get("name") or ""; break
            except Exception:
                pass
        page, lay = self._new_page()
        self._heading(lay, name or "源", "MacCMS 分类")
        back = self._back_button(lay, 28)
        box = QWidget(); bl = QVBoxLayout(box); bl.setContentsMargins(0, 0, 0, 0)
        bl.addWidget(L("读取分类…", 12, "#8d9cb5"))
        lay.addWidget(box)
        self._focus_first(prefer=back)
        self._start_async(lambda: self.api_get("/api/classes", {"sid": sid}, timeout=30),
                          lambda ok, val: self._source_classes_done(ok, val, sid, name, token, bl), token)

    def _source_classes_done(self, ok, val, sid, name, token, bl):
        try:
            _clear_layout(bl)
            if not ok:
                bl.addWidget(L("读取分类失败：" + str(val), 12, "#ffb0bc", wrap=True))
                bl.addWidget(self._btn("重试", self.reload_route, "primary"))
                return
            if not val.get("ok"):
                bl.addWidget(L("读不到分类：" + str(val.get("error") or "超时"), 12, "#ffb0bc", wrap=True))
                bl.addWidget(self._btn("重试", self.reload_route, "primary"))
                return
            classes = val.get("classes") or []
            if not classes:
                bl.addWidget(L("这个源没有返回分类。换一个源试试，或在设置里测速。", 12, "#7c8ba3", wrap=True))
                return
            g = QGridLayout(); g.setHorizontalSpacing(5); g.setVerticalSpacing(5)
            first = None
            for i, c in enumerate(classes):
                nm = c.get("type_name") or ""
                tid = c.get("type_id")
                b = self._btn(nm, lambda tid=tid, nm=nm: self.navigate(
                    "list", {"sid": sid, "t": str(tid), "name": nm, "pg": "1"}, push=True), "chip", 12, 27)
                _tint_tile(b, i)
                g.addWidget(b, i // 4, i % 4)
                if first is None: first = b
            bl.addLayout(g)
            if first is not None:
                self._focus_first(prefer=first)
        except Exception:
            traceback.print_exc()

    # ------------------------------------------------------------------
    # LIST (one source / one category)
    # ------------------------------------------------------------------
    def _render_list(self, params, token):
        sid = params.get("sid") or ""; t = params.get("t") or ""
        name = params.get("name") or "分类"
        try: pg = max(1, int(params.get("pg") or 1))
        except Exception: pg = 1
        if not sid or t == "":
            self._render_source_or_list_missing(); return
        page, lay = self._new_page()
        self._heading(lay, name, "第 %d 页 · 正在向源站请求列表…" % pg)
        box = QWidget(); bl = QVBoxLayout(box); bl.setContentsMargins(0, 0, 0, 0)
        bl.addWidget(L("加载中…", 12, "#8d9cb5"))
        lay.addWidget(box)
        self._focus_first()
        self._start_async(lambda: self.api_get("/api/list", {"sid": sid, "t": t, "pg": pg}, timeout=30),
                          lambda ok, val: self._list_done(ok, val, params, token, box), token)

    def _list_done(self, ok, val, params, token, box):
        try:
            sid = params.get("sid") or ""; t = params.get("t") or ""
            name = params.get("name") or "分类"
            pg = max(1, int(params.get("pg") or 1))
            if not ok or not isinstance(val, dict) or not val.get("ok") or not (val.get("items") or []):
                err = val if not ok else (val.get("error") if isinstance(val, dict) else "没有内容")
                if ok and isinstance(val, dict) and not val.get("error"):
                    err = "这一页没有返回内容（可能是最后一页，或分类为空）。"
                page, lay = self._new_page()
                self._heading(lay, name, "第 %d 页" % pg)
                self._show_error(lay, str(err or "加载失败"), retry=True)
                return
            page, lay = self._new_page()
            pc = max(1, int(val.get("pagecount") or 1))
            self._heading(lay, name, "第 %d / %d 页 · %d 条" % (pg, pc, len(val["items"])))
            back = self._back_button(lay)
            items = val["items"]
            self._grid(lay, items, 5)
            # pager
            row = QHBoxLayout(); row.setSpacing(6)
            prev_b = next_b = None
            if pg > 1:
                prev_b = self._btn("‹ 上一页", lambda: self.navigate(
                    "list", {"sid": sid, "t": t, "name": name, "pg": str(pg - 1)}, push=False))
                row.addWidget(prev_b)
            row.addWidget(L("第 %d / %d 页" % (pg, pc), 11, "#8d9cb5"))
            if pg < pc:
                next_b = self._btn("下一页 ›", lambda: self.navigate(
                    "list", {"sid": sid, "t": t, "name": name, "pg": str(pg + 1)}, push=False))
                row.addWidget(next_b)
            row.addStretch(1)
            lay.addLayout(row)
            cards = page.findChildren(CardButton)
            self._focus_first(prefer=(cards[0] if cards else (prev_b or next_b or back)))
        except Exception:
            traceback.print_exc()

    # ------------------------------------------------------------------
    # MERGED (same category name across sources)
    # ------------------------------------------------------------------
    def _render_merged(self, params, token):
        name = params.get("name") or ""
        try: pg = max(1, int(params.get("pg") or 1))
        except Exception: pg = 1
        if not name:
            self._render_source_or_list_missing(); return
        page, lay = self._new_page()
        self._heading(lay, name, "聚合分类 · 第 %d 页 · 各源并发取列表中（最长约 10 秒）…" % pg)
        box = QWidget(); bl = QVBoxLayout(box); bl.setContentsMargins(0, 0, 0, 0)
        bl.addWidget(L("加载中…", 12, "#8d9cb5"))
        lay.addWidget(box)
        self._focus_first()
        self._start_async(lambda: self.api_get("/api/merged", {"name": name, "pg": pg, "deadline": 10}, timeout=35),
                          lambda ok, val: self._merged_done(ok, val, name, pg, token), token)

    def _merged_done(self, ok, val, name, pg, token):
        try:
            if not ok or not isinstance(val, dict) or not val.get("ok"):
                err = val if not ok else (val.get("error") if isinstance(val, dict) else "失败")
                page, lay = self._new_page()
                self._heading(lay, name, "聚合分类")
                self._show_error(lay, str(err or "加载失败"), retry=True)
                return
            items = val.get("items") or []
            statuses = val.get("statuses") or []
            page, lay = self._new_page()
            self._heading(lay, name, "聚合分类 · 第 %d 页 · 本页共 %d 条" % (pg, len(items)))
            back = self._back_button(lay)
            n_ok = sum(1 for s in statuses if s.get("ok"))
            n_bad = len(statuses) - n_ok
            st_text = "有结果 %d 个源" % n_ok
            if n_bad:
                st_text += " · 超时/失败 %d 个源" % n_bad
            if statuses:
                lay.addWidget(L(st_text, 11, "#8d9cb5", wrap=True))
            if not items:
                self._show_error(lay, "各源在这一页没有返回内容。可能是分类为空，或已经到底。", retry=True)
                return
            shown = items[:25]
            self._grid(lay, shown, 5)
            if len(items) > len(shown):
                lay.addWidget(L("这里先显示前 %d 条（本页共 %d 条）；可用下一页看各源后续页。" %
                                (len(shown), len(items)), 10, "#5e6e88", wrap=True))
            row = QHBoxLayout(); row.setSpacing(6)
            prev_b = next_b = None
            if pg > 1:
                prev_b = self._btn("‹ 上一页", lambda: self.navigate(
                    "merged", {"name": name, "pg": str(pg - 1)}, push=False))
                row.addWidget(prev_b)
            row.addWidget(L("第 %d 页" % pg, 11, "#8d9cb5"))
            if val.get("has_next"):
                next_b = self._btn("下一页 ›", lambda: self.navigate(
                    "merged", {"name": name, "pg": str(pg + 1)}, push=False))
                row.addWidget(next_b)
            row.addStretch(1)
            lay.addLayout(row)
            cards = page.findChildren(CardButton)
            self._focus_first(prefer=(cards[0] if cards else (prev_b or next_b or back)))
        except Exception:
            traceback.print_exc()

    # ------------------------------------------------------------------
    # SEARCH
    # ------------------------------------------------------------------
    def _search_submit(self):
        w = getattr(self, "_search_edit", None)
        if w is None:
            return
        q = w.text().strip()
        if not q:
            self._toast("先输入片名或关键词", True); return
        if self.route[0] == "search":
            self.navigate("search", {"q": q}, push=False)
        else:
            self.navigate("search", {"q": q}, push=True)

    def _render_search(self, params, token):
        q = (params.get("q") or "").strip()
        try: pg = max(1, int(params.get("pg") or 1))
        except Exception: pg = 1
        page, lay = self._new_page()
        self._heading(lay, "搜索影视", "同时询问已启用的 MacCMS 源；按 SELECT 或 A 在输入框上呼出键盘，START 收起键盘并直接搜索")
        row = QHBoxLayout(); row.setSpacing(6)
        edit = QLineEdit(q)
        edit.setPlaceholderText("片名 / 演员 / 关键词")
        edit.setClearButtonEnabled(False)
        edit.setMinimumHeight(34)
        edit.setProperty("tvfocus", True)
        edit.returnPressed.connect(self._search_submit)
        self._text_edit = edit
        self._search_edit = edit
        hb = self._btn("搜索", self._search_submit, "primary", 14, 34)
        row.addWidget(edit, 1); row.addWidget(hb)
        lay.addLayout(row)
        lay.addWidget(L("选中输入框按 A 或 SELECT 打开现成的中文候选键盘；Enter / OK 开始搜索，START 收起键盘并直接触发「搜索」。",
                        11, "#8d9cb5", wrap=True))
        hots = (self.boot.get("hot_words") if isinstance(getattr(self, "boot", None), dict) else None) or \
               ["逆袭", "重生", "霸总", "甜宠", "玄幻", "仙侠", "战神", "穿越"]
        hg = QGridLayout(); hg.setHorizontalSpacing(5); hg.setVerticalSpacing(5)
        for i, word in enumerate(hots[:12]):
            wb = self._btn(word, lambda w=word: self._hotword_clicked(w), "chip", 12, 25)
            hg.addWidget(wb, i // 6, i % 6)
        lay.addLayout(hg)
        box = QWidget(); bl = QVBoxLayout(box); bl.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(box)
        self._search_box = bl
        first_focus = edit
        if not q:
            bl.addWidget(L("输入片名，或点一个热门词开始搜索。", 12, "#7c8ba3", wrap=True))
        else:
            bl.addWidget(L("正在搜索各源，部分慢源会按超时跳过…", 12, "#8d9cb5"))
            self._start_async(lambda: self.api_get("/api/search", {"q": q, "pg": pg, "deadline": 9}, timeout=30),
                              lambda ok, val: self._search_done(ok, val, q, pg, token), token)
            first_focus = None
        self._focus_first(prefer=first_focus)

    def _hotword_clicked(self, word):
        w = getattr(self, "_search_edit", None)
        if w is None:
            self._search_submit(); return
        w.setText(word)
        if self.route[0] == "search":
            self.navigate("search", {"q": word}, push=False)
        else:
            self.navigate("search", {"q": word}, push=True)

    def _search_done(self, ok, val, q, pg, token):
        try:
            bl = getattr(self, "_search_box", None)
            if bl is None:
                return
            _clear_layout(bl)
            if not ok:
                bl.addWidget(L("搜索失败：" + str(val), 12, "#ffb0bc", wrap=True))
                bl.addWidget(self._btn("重试", self.reload_route, "primary"))
                return
            items = (val.get("items") or []) if isinstance(val, dict) else []
            statuses = (val.get("statuses") or []) if isinstance(val, dict) else []
            if statuses:
                n_ok = sum(1 for s in statuses if s.get("ok"))
                bl.addWidget(L("共 %d 条结果 · 有响应的源 %d / %d" % (len(items), n_ok, len(statuses)),
                               11, "#8d9cb5", wrap=True))
            if not items:
                bl.addWidget(L("没有找到「%s」。试试短一点的片名，或者点热门词换个方向。" % q,
                               12, "#7c8ba3", wrap=True))
                return
            shown = items[:25]
            g = QGridLayout(); g.setHorizontalSpacing(7); g.setVerticalSpacing(8)
            for i, it in enumerate(shown):
                g.addWidget(CardButton(self, it), i // 5, i % 5)
            bl.addLayout(g)
            if len(items) > len(shown):
                bl.addWidget(L("这里显示前 %d 条，共 %d 条；可以用下面「下一页」继续搜索。" %
                                (len(shown), len(items)), 10, "#5e6e88", wrap=True))
            row = QHBoxLayout(); row.setSpacing(6)
            if pg > 1:
                row.addWidget(self._btn("‹ 上一页", lambda: self.navigate(
                    "search", {"q": q, "pg": str(pg - 1)}, push=False)))
            row.addWidget(L("第 %d 页" % pg, 11, "#8d9cb5"))
            if len(items) > 0 and pg < 30:
                row.addWidget(self._btn("下一页 ›", lambda: self.navigate(
                    "search", {"q": q, "pg": str(pg + 1)}, push=False)))
            row.addStretch(1)
            bl.addLayout(row)
            # keep input visible; initial focus goes to the first result
            cards = self._page.findChildren(CardButton)
            if cards:
                self._focus_first(prefer=cards[0])
            # clear any stale more-button
            self._more_button = None
        except Exception:
            traceback.print_exc()

    # ------------------------------------------------------------------
    # DETAIL
    # ------------------------------------------------------------------
    def _history_for(self, sid, vid):
        for h in self.boot.get("history") or []:
            if h.get("sid") == sid and str(h.get("id")) == str(vid):
                return h
        return None

    def _favorite_for(self, sid, vid):
        for f in self.boot.get("favorites") or []:
            if f.get("sid") == sid and str(f.get("id")) == str(vid):
                return f
        return None

    def _render_detail(self, params, token):
        sid = params.get("sid") or ""; vid = params.get("id") or ""
        if not sid or not vid:
            self._render_source_or_list_missing(); return
        page, lay = self._new_page()
        back = self._back_button(lay)
        self._heading(lay, "影片详情", "正在读取详情与选集…")
        lay.addWidget(L("加载中…", 12, "#8d9cb5"))
        self._focus_first(prefer=back)
        self._start_async(lambda: self.api_get("/api/detail", {"sid": sid, "id": vid}, timeout=30),
                          lambda ok, val: self._detail_done(ok, val, sid, vid, token), token)

    def _detail_done(self, ok, val, sid, vid, token):
        try:
            if not ok or not isinstance(val, dict) or not val.get("ok"):
                err = val if not ok else (val.get("error") if isinstance(val, dict) else "失败")
                page, lay = self._new_page()
                self._heading(lay, "详情加载失败", str(err or "未知错误"))
                self._show_error(lay, str(err or "加载失败"), retry=True)
                return
            vod = val.get("vod") or {}
            hist = self._history_for(sid, vid)
            line = 0
            if hist is not None:
                try:
                    li = int(hist.get("line_idx") or 0)
                    if 0 <= li < len(vod.get("lines") or []):
                        line = li
                except Exception:
                    line = 0
            # MacCMS often mixes direct m3u8/mp4 lines with HTML play pages.
            # Prefer a direct line by default (old history may point to a web
            # page line when that line was the only one loaded earlier).
            lns = vod.get("lines") or []
            if lns and (line >= len(lns) or lns[line].get("direct") is False):
                for j, ln in enumerate(lns):
                    if ln.get("direct"):
                        line = j
                        break
            self._detail_meta = {"sid": sid, "id": vid, "vod": vod, "line": line}
            self._render_detail_page(focus_ep=None, from_initial=True)
        except Exception:
            traceback.print_exc()

    def _render_detail_page(self, focus_ep=None, focus_line=None, from_initial=False):
        meta = self._detail_meta
        if not meta:
            return
        sid, vid, vod, line = meta["sid"], meta["id"], meta["vod"], meta["line"]
        page, lay = self._new_page()
        top = QHBoxLayout(); top.setSpacing(6)
        back = self._btn("‹ 返回", self.go_back, "ghost", h=27)
        top.addWidget(back); top.addStretch(1)
        lay.addLayout(top)

        head = QHBoxLayout(); head.setSpacing(10)
        head.addWidget(Cover(self, vod.get("pic") or "", 124, 186), 0, Qt.AlignTop)
        info = QVBoxLayout(); info.setSpacing(4)
        name = L(vod.get("name") or "未命名", 21, "#edf3ff", True, wrap=True)
        info.addWidget(name)
        bits = []
        for k, lab in (("year", "年"), ("area", None), ("type", None), ("remarks", None)):
            v = str(vod.get(k) or "").strip()
            if v:
                bits.append(v + (" " + lab if lab else ""))
        info.addWidget(L(" · ".join(bits), 11, "#8d9cb5", wrap=True))
        extra = []
        if vod.get("director"):
            extra.append("导演 " + str(vod["director"]))
        if vod.get("actor"):
            extra.append("主演 " + str(vod["actor"]))
        if extra:
            info.addWidget(L(" · ".join(extra), 10, "#7c8ba3", wrap=True))
        desc = str(vod.get("content") or "").strip()
        if desc:
            info.addWidget(L(desc, 11, "#a7b9d2", wrap=True))
        act = QHBoxLayout(); act.setSpacing(6)
        faved = self._favorite_for(sid, vid) is not None
        self._fav_button = self._btn("★ 已收藏" if faved else "☆ 收藏", self.toggle_favorite,
                                     "on" if faved else None, 12, 28)
        act.addWidget(self._fav_button)
        act.addWidget(self._btn("换源搜索", self.reswap, None, 12, 28))
        act.addWidget(self._btn("刷新详情", self.reload_route, "ghost", 12, 28))
        act.addStretch(1)
        info.addLayout(act)
        info.addStretch(1)
        head.addLayout(info, 1)
        lay.addLayout(head)

        lines = vod.get("lines") or []
        self._section(lay, "选集", ("%d 条线路" % len(lines)) if lines else "")
        if not lines:
            lay.addWidget(L("这个片源没有返回可播放的线路。可以点「换源搜索」找别的站。",
                            12, "#ffc0c8", wrap=True))
            self._line_buttons = []
            self._episode_buttons = []
            self._focus_first(prefer=back if not faved else self._fav_button)
            return
        # line tabs
        lg = QGridLayout(); lg.setHorizontalSpacing(5); lg.setVerticalSpacing(5)
        self._line_buttons = []
        for i, ln in enumerate(lines):
            llabel = "%s · %d" % (ln.get("name") or ("线路%d" % (i + 1)),
                                   len(ln.get("episodes") or []))
            if ln.get("direct") is False:
                llabel = "[网页] " + llabel
            eb = self._btn(_elide(llabel, 22),
                           lambda i=i: self._select_line(i),
                           "on" if i == line else "chip", 12, 26)
            lg.addWidget(eb, i // 4, i % 4)
            self._line_buttons.append(eb)
        lay.addLayout(lg)
        if any(ln.get("direct") is False for ln in lines):
            lay.addWidget(L("带「网页」的是 HTML 播放页而不是直链；选中它会自动改用同集可直放线路。",
                            10, "#8d9cb5", wrap=True))

        eps = (lines[line].get("episodes") or []) if line < len(lines) else []
        if not eps:
            lay.addWidget(L("这条线路没有可播放的集。换一条线路试试。", 12, "#ffc0c8", wrap=True))
            self._episode_buttons = []
            self._focus_first(prefer=(self._line_buttons[0] if self._line_buttons else back))
            return
        hist = self._history_for(sid, vid)
        last_ep = None
        try:
            if hist is not None and str(hist.get("line_idx")) == str(line):
                last_ep = int(hist.get("ep_idx") or 0)
        except Exception:
            last_ep = None
        eg = QGridLayout(); eg.setHorizontalSpacing(5); eg.setVerticalSpacing(5)
        self._episode_buttons = []
        for i, ep in enumerate(eps):
            role = "on" if (last_ep is not None and i == last_ep) else "chip"
            eb = self._btn(str(ep.get("name") or ("第%d集" % (i + 1))), lambda i=i: self.play_episode(i),
                           role, 12, 27)
            eg.addWidget(eb, i // 5, i % 5)
            self._episode_buttons.append(eb)
        lay.addLayout(eg)
        lay.addWidget(L("A 播放 · B 返回 · X 收藏 · Y 换源。播放会用 RKMPP 硬解；播完会自动回到这里。",
                        10, "#5e6e88", wrap=True))

        prefer = None
        if focus_line is not None and 0 <= focus_line < len(self._line_buttons):
            prefer = self._line_buttons[focus_line]
        elif focus_ep is not None and 0 <= focus_ep < len(self._episode_buttons):
            prefer = self._episode_buttons[focus_ep]
        elif from_initial:
            if last_ep is not None and 0 <= last_ep < len(self._episode_buttons):
                prefer = self._episode_buttons[last_ep]
            else:
                prefer = self._episode_buttons[0]
        if prefer is None:
            prefer = self._episode_buttons[0] if self._episode_buttons else back
        self._focus_first(prefer=prefer)

    def _select_line(self, i):
        if not self._detail_meta:
            return
        self._detail_meta["line"] = i
        self._render_detail_page(focus_line=i)
        try:
            ln = (self._detail_meta["vod"].get("lines") or [])[i]
            if ln.get("direct") is False:
                self._toast("这条是网页播放页；播放会自动改用可直放的线路", True)
        except Exception:
            pass

    def toggle_favorite(self):
        meta = self._detail_meta
        if not meta or self._busy_text:
            return
        v = meta["vod"]
        item = {"sid": meta["sid"], "id": meta["id"], "name": v.get("name") or "",
                "pic": v.get("pic") or "", "remarks": v.get("remarks") or "",
                "year": v.get("year") or "", "source": v.get("source") or "",
                "type": v.get("type") or ""}
        token = self.nav_token
        self._start_async(lambda: self.api_post("/api/favorite/toggle", {"item": item}), 
                          lambda ok, val: self._favorite_done(ok, val, item, token), token)

    def _favorite_done(self, ok, val, item, token):
        try:
            if not ok:
                self._toast("收藏失败：" + str(val), True); return
            if isinstance(val, dict) and val.get("ok"):
                favs = self.boot.setdefault("favorites", [])
                if val.get("added"):
                    favs.insert(0, item); self._toast("已收藏")
                else:
                    favs[:] = [f for f in favs if not (f.get("sid") == item["sid"] and str(f.get("id")) == str(item["id"]))]
                    self._toast("已取消收藏")
                if self.route[0] == "detail":
                    self._render_detail_page()
                    self._focus_first(prefer=getattr(self, "_fav_button", None))
            else:
                self._toast("收藏失败：" + str(val.get("error") if isinstance(val, dict) else val), True)
        except Exception:
            traceback.print_exc()

    def reswap(self):
        meta = self._detail_meta
        if not meta:
            return
        q = (meta["vod"].get("name") or "").strip()
        if q:
            self.navigate("search", {"q": q}, push=True)

    def play_episode(self, i):
        meta = self._detail_meta
        if not meta or self._busy_text:
            return
        v = meta["vod"]
        try:
            eps = (v.get("lines") or [])[meta["line"]].get("episodes") or []
            epname = (eps[i].get("name") if i < len(eps) else "") or ""
        except Exception:
            epname = ""
        title = (v.get("name") or "TVBox") + ((" · " + epname) if epname else "")
        self._set_busy("正在打开播放器…\n%s\nRKMPP 硬解 · 请稍候" % title)
        body = {"sid": meta["sid"], "id": meta["id"], "line": meta.get("line"), "ep": i,
                "route": self._route_path()}
        self._start_async(lambda: self.api_post("/api/play", body, timeout=40),
                          lambda ok, val: self._play_done(ok, val, self.nav_token), self.nav_token)

    def _play_done(self, ok, val, token):
        try:
            if not ok:
                self._clear_busy(); self._toast("无法开始播放：" + str(val), True); return
            if not (isinstance(val, dict) and val.get("ok")):
                self._clear_busy()
                self._toast("无法开始播放：" + str((val or {}).get("error", "未知错误")), True); return
            # The server already set play_requested / saved the spec.  Do not
            # wait for the 120ms poll timer or the old 220ms sleep: exit now so
            # launch.sh can start player_runner immediately.
            self._pending_quit = True
            print("[tvbox] play accepted -> closing UI for player (fast)", flush=True)
            QCoreApplication.exit(0)
        except Exception:
            self._clear_busy(); traceback.print_exc()

    # ------------------------------------------------------------------
    # FAVORITES / HISTORY
    # ------------------------------------------------------------------
    def _render_favorites(self, token):
        try:
            items = self.api_get("/api/favorites").get("items") or []
        except Exception as e:
            page, lay = self._new_page(); self._heading(lay, "我的收藏")
            self._show_error(lay, str(e), retry=True); return
        self.boot["favorites"] = items
        page, lay = self._new_page()
        self._heading(lay, "我的收藏", "%d 部 · 在详情页按 X 也能收藏" % len(items))
        if not items:
            lay.addWidget(L("还没有收藏。打开任意影片详情，按 X 或点「☆ 收藏」。", 13, "#7c8ba3", wrap=True))
            self._focus_first()
            return
        self._grid(lay, items[:30], 5)
        if len(items) > 30:
            lay.addWidget(L("只显示前 30 个收藏。", 10, "#5e6e88"))
        self._focus_first(prefer=page.findChildren(CardButton)[0])

    def _render_history(self, token):
        try:
            items = self.api_get("/api/history").get("items") or []
        except Exception as e:
            page, lay = self._new_page(); self._heading(lay, "观看记录")
            self._show_error(lay, str(e), retry=True); return
        self.boot["history"] = items
        page, lay = self._new_page()
        head = QHBoxLayout(); head.setSpacing(6)
        head.addWidget(L("观看记录", 23, "#edf3ff", True))
        head.addWidget(L("%d 条 · 接着看会回到当时的线路/集数" % len(items), 11, "#8d9cb5"))
        head.addStretch(1)
        if items:
            head.addWidget(self._btn("清空记录", self.clear_history, "danger", 12, 28))
        lay.addLayout(head)
        if not items:
            lay.addWidget(L("还没有观看记录。选集播放后，这里会记下你看到哪一集。", 13, "#7c8ba3", wrap=True))
            self._focus_first()
            return
        self._grid(lay, items[:30], 5,
                   meta_fn=lambda h: ("看到 " + h.get("ep_name", "")) if h.get("ep_name") else "")
        if len(items) > 30:
            lay.addWidget(L("只显示前 30 条记录。", 10, "#5e6e88"))
        self._focus_first(prefer=page.findChildren(CardButton)[0])

    def clear_history(self):
        if self._busy_text:
            return
        self._set_busy("正在清空观看记录…")
        self._start_async(lambda: self.api_post("/api/history/clear"),
                          lambda ok, val: self._clear_history_done(ok, val), self.nav_token)

    def _clear_history_done(self, ok, val):
        self._clear_busy()
        if not ok:
            self._toast("清空失败：" + str(val), True); return
        self.boot["history"] = []
        self._toast("已清空观看记录")
        self.reload_route()

    # ------------------------------------------------------------------
    # SETTINGS / SOURCE MANAGEMENT
    # ------------------------------------------------------------------
    def _source_state_text(self, s):
        st = s.get("state")
        if st == "ok":
            return "正常 %.1fs · %d 类" % (float(s.get("elapsed") or 0), int(s.get("class_count") or 0))
        if st == "error":
            return "失败：" + _elide(s.get("state_error") or "超时", 42)
        return "未测速"

    def _reload_settings(self, focus_key=None):
        self._settings_focus_key = focus_key
        self.navigate("settings", {}, push=False)

    def _render_settings(self, token):
        try:
            boot = self.api_get("/api/bootstrap")
        except Exception as e:
            page, lay = self._new_page(); self._heading(lay, "源与设置")
            self._show_error(lay, str(e), retry=True); return
        self.boot = boot
        page, lay = self._new_page()
        self._heading(lay, "源与设置", "订阅、源开关、测速都集中在这里")
        sources = boot.get("sources") or []
        sup = [s for s in sources if s.get("supported")]
        en = [s for s in sup if s.get("enabled")]
        subs = boot.get("subscriptions") or []
        settings = boot.get("settings") or {}
        active_sub = settings.get("active_sub") or ""
        cur = None
        for s in subs:
            if s.get("id") == active_sub:
                cur = s; break
        if cur is not None:
            active_txt = "当前：订阅「%s」" % (cur.get("name") or cur.get("id"))
        elif active_sub:
            active_txt = "当前：已选订阅（列表中可能已删除）"
        else:
            active_txt = "当前：内置 / 手动 MacCMS 源"
        lay.addWidget(L("%s · %d 个 MacCMS 源启用（共 %d 个可直连 / %d 个源记录）· %d 个订阅" %
                        (active_txt, len(en), len(sup), len(sources), len(subs)), 11, "#8d9cb5", wrap=True))

        row = QHBoxLayout(); row.setSpacing(6)
        self._settings_buttons = {}
        b_add = self._btn("＋ 添加订阅 / 配置", lambda: self.navigate("import", {}, push=True),
                          "primary", 13, 31)
        b_txt = self._btn("订阅.txt 清单", lambda: self.navigate("txt", {}, push=True), None, 13, 31)
        b_probe = self._btn("全部测速", self.probe_all, None, 13, 31)
        b_enable = self._btn("全部启用", self.source_enable_all, "on", 13, 31)
        row.addWidget(b_add); row.addWidget(b_txt); row.addWidget(b_probe); row.addWidget(b_enable)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addWidget(L("「全部测速」只测当前启用的 MacCMS 源：成功的保留，明确失败的自动停用；"
                        "时限内没测完的不算失败、不会停用。若全部失败则一个都不停用（防止断网误杀）。"
                        "被停用的源可用「全部启用」恢复后重测。",
                        11, "#8d9cb5", wrap=True))

        # ---- subscriptions -------------------------------------------
        self._section(lay, "TVBox 订阅", "%d 条" % len(subs))
        if not subs:
            lay.addWidget(L("还没有预导入的订阅。可在订阅.txt 或「添加订阅 / 配置」导入。",
                            12, "#7c8ba3", wrap=True))
        for s in subs:
            sid = s.get("id") or ""
            st = "可直连 %d · 待适配 Spider %d · 站点 %d" % (
                int(s.get("supported") or 0), int(s.get("unsupported") or 0),
                int(s.get("site_count") or 0))
            if not s.get("ok"):
                st = "导入失败：" + str(s.get("error") or "未知")
            sbox = QVBoxLayout(); sbox.setSpacing(2)
            sbox.addWidget(L("%s   %s" % (_elide(s.get("name") or "订阅", 22), st), 13, "#edf3ff", True))
            sbox.addWidget(L(_elide(s.get("url") or "", 68), 10, "#7c8ba3"))
            sr = QHBoxLayout(); sr.setSpacing(5)
            sr.addLayout(sbox, 1)
            rf = self._btn("刷新", lambda x=sid: self.settings_sub_refresh(x), "small", 11, 24)
            dl = self._btn("删除", lambda x=sid, nm=s.get("name") or "": self.settings_sub_delete(x, nm),
                           "small", 11, 24)
            sr.addWidget(rf); sr.addWidget(dl)
            lay.addLayout(sr)
            self._settings_buttons[("sub", sid, "refresh")] = rf
            self._settings_buttons[("sub", sid, "delete")] = dl

        # ---- supported MacCMS sources --------------------------------
        self._section(lay, "MacCMS 源", "启用了 %d / %d 个可用源" % (len(en), len(sup)))
        if not sup:
            lay.addWidget(L("没有 MacCMS 源。去「添加订阅 / 配置」或切到某个订阅。",
                            12, "#ffc0c8", wrap=True))
        for s in sup:
            sid = s.get("id") or ""
            nm = s.get("name") or ""
            enabled = bool(s.get("enabled"))
            sr = QHBoxLayout(); sr.setSpacing(5)
            lv = QVBoxLayout(); lv.setSpacing(0)
            lv.addWidget(L(("● " if enabled else "○ ") + _elide(nm, 24), 13,
                           "#edf3ff" if enabled else "#9baec9"))
            lv.addWidget(L(self._source_state_text(s), 10, "#7c8ba3"))
            sr.addLayout(lv, 1)
            tg = self._btn("停用" if enabled else "启用",
                           lambda x=sid, new=not enabled: self.settings_source_toggle(x, new),
                           "off" if enabled else "on", 11, 24)
            br = self._btn("浏览", lambda x=sid, n=nm: self.navigate("source", {"sid": x, "name": n}, push=True),
                           "small", 11, 24)
            sr.addWidget(tg); sr.addWidget(br)
            self._settings_buttons[("source", sid, "toggle")] = tg
            self._settings_buttons[("source", sid, "browse")] = br
            if not s.get("builtin"):
                dl = self._btn("删除", lambda x=sid, n=nm: self.settings_source_remove(x, n), "small", 11, 24)
                sr.addWidget(dl)
                self._settings_buttons[("source", sid, "delete")] = dl
            lay.addLayout(sr)

        # ---- unsupported Spider sources: summary only ------------------
        spider = [s for s in sources if not s.get("supported")]
        if spider:
            self._section(lay, "TVBox Spider 源", "%d 个" % len(spider))
            lay.addWidget(L("已解析并保存，但当前引擎不能实际取片（csp_* / JS / Python Spider）。"
                            "点右边可以看具体有哪些源。", 11, "#7c8ba3", wrap=True))
            b_sp = self._btn("查看列表", lambda: self.navigate("spider", {}, push=True), None, 12, 27)
            lay.addWidget(b_sp)

        # ---- info ------------------------------------------------------
        hw = boot.get("hwdecode") or {}
        ver = boot.get("version") or ""
        lay.addSpacing(4)
        lay.addWidget(L("TVBox 影视 %s · 原生 QtWidgets 界面 · 无 QtWebEngine" % ver, 11, "#8d9cb5", wrap=True))
        if hw:
            lay.addWidget(L("硬解：%s" % (hw.get("player") or hw.get("summary") or "mpv + Kodi FFmpeg RKMPP"),
                            10, "#5e6e88", wrap=True))
        lay.addWidget(L("提醒：Spider / 加密订阅仍未实现；这是 MacCMS 直连源的聚合器。",
                        10, "#5e6e88", wrap=True))

        prefer = self._settings_buttons.get(self._settings_focus_key) if self._settings_focus_key else None
        self._settings_focus_key = None
        if prefer is None:
            prefer = b_add
        self._focus_first(prefer=prefer)

    def probe_all(self):
        if self._busy_text:
            return
        self._set_busy("正在批量测速当前启用的 MacCMS 源…\n明确失败的自动停用；源多时约 30–120 秒，请稍候")
        self._start_async(lambda: self.api_post("/api/probe", timeout=150),
                          self._probe_all_done, self.nav_token)

    def _probe_all_done(self, ok, val):
        self._clear_busy()
        if not ok:
            self._toast("测速失败：%s" % str(val)[:160], True); return
        if not isinstance(val, dict) or not val.get("ok"):
            self._toast("测速失败：%s" % ((val or {}).get("error") or "未知错误"), True); return
        probed = val.get("probed") or []
        good = int(val.get("good_count", sum(1 for x in probed if x.get("ok"))))
        total = int(val.get("total", len(probed)))
        auto = val.get("auto_disabled") or []
        incomplete = int(val.get("incomplete_count") or 0)
        if val.get("all_failed"):
            self._toast("全部 %d 个已启用源都测不通，可能是断网或源站集体失效；没有停用任何源。" % total,
                        True)
        elif auto:
            self._toast("测速完成：%d/%d 可用，已自动停用 %d 个失效源%s" %
                        (good, total, len(auto),
                         ("；%d 个未测完未停用" % incomplete) if incomplete else ""))
        else:
            self._toast("测速完成：%d/%d 可用，没有需要停用的源%s" %
                        (good, total,
                         ("；%d 个未测完未停用" % incomplete) if incomplete else ""))
        self._reload_settings(("tool", "probe", "1"))

    def settings_sub_refresh(self, sid):
        if self._busy_text:
            return
        self._set_busy("正在更新订阅…")
        self._start_async(lambda: self.api_post("/api/subscription/refresh", {"id": sid}, timeout=100),
                          lambda ok, val: self._settings_action_done(
                              ok, val, "订阅已更新", ("sub", sid, "refresh"), "订阅刷新失败"), self.nav_token)

    def source_enable_all(self):
        if self._busy_text or getattr(self, "_confirm_overlay", None) is not None:
            return
        self._set_busy("正在启用全部可用的 MacCMS 源…")
        self._start_async(lambda: self.api_post("/api/source/enable_all"),
                          self._source_enable_all_done, self.nav_token)

    def _source_enable_all_done(self, ok, val):
        self._clear_busy()
        if not ok:
            self._toast("全部启用失败：%s" % val, True); return
        if not isinstance(val, dict) or not val.get("ok"):
            self._toast("全部启用失败：%s" %
                        ((val or {}).get("error") if isinstance(val, dict) else val), True); return
        newly = int(val.get("enabled") or 0)
        total = int(val.get("total") or 0)
        if newly:
            self._toast("已全部启用：%d 个可用 MacCMS 源（本次新启用 %d 个）" % (total, newly))
        else:
            self._toast("全部可用的 MacCMS 源已经启用（%d 个）" % total)
        self.navigate(self.route[0], dict(self.route[1]), push=False)

    def settings_sub_delete(self, sid, nm):
        if self._busy_text:
            return
        self._show_confirm(
            "删除这个订阅？",
            "会从本机订阅列表删除「%s」，也会移除它带入的非内置源记录。\n"
            "内置源不会动；之后仍可重新导入同一个订阅。" % (nm or sid or "未命名"),
            "删除订阅", lambda s=sid: self._do_settings_sub_delete(s))

    def _do_settings_sub_delete(self, sid):
        if self._busy_text:
            return
        self._set_busy("正在删除订阅…")
        self._start_async(lambda: self.api_post("/api/subscription/delete", {"id": sid}),
                          lambda ok, val: self._settings_action_done(
                              ok, val, "已删除订阅", ("tool", "probe", "1"), "删除订阅失败"), self.nav_token)

    def settings_source_toggle(self, sid, enabled):
        if self._busy_text:
            return
        self._start_async(lambda: self.api_post("/api/source/toggle", {"id": sid, "enabled": bool(enabled)}),
                          lambda ok, val: self._settings_action_done(
                              ok, val, "已启用源" if enabled else "已停用源",
                              ("source", sid, "toggle"), "切换源失败"), self.nav_token)

    def settings_source_remove(self, sid, nm=""):
        if self._busy_text:
            return
        self._show_confirm(
            "删除这条源？",
            "将从本机源列表移除「%s」。\n"
            "不会删除内置源，也不影响对应订阅文件；之后可在订阅里点「刷新」或「切到这套」重新导入。" %
            (nm or sid or "未命名"),
            "删除源", lambda s=sid: self._do_settings_source_remove(s))

    def _do_settings_source_remove(self, sid):
        if self._busy_text:
            return
        self._set_busy("正在删除源…")
        self._start_async(lambda: self.api_post("/api/source/remove", {"id": sid}),
                          lambda ok, val: self._settings_action_done(
                              ok, val, "已删除源", ("tool", "probe", "1"), "删除源失败"), self.nav_token)

    def _settings_action_done(self, ok, val, success_msg, focus_key, fail_prefix):
        self._clear_busy()
        if not ok:
            self._toast("%s：%s" % (fail_prefix, val), True); return
        if isinstance(val, dict) and not val.get("ok"):
            self._toast("%s：%s" % (fail_prefix, val.get("error") or "失败"), True); return
        self._toast(success_msg)
        self._reload_settings(focus_key)

    def _render_spider(self, token):
        try:
            sources = self.api_get("/api/sources").get("sources") or []
        except Exception as e:
            page, lay = self._new_page(); self._heading(lay, "Spider 源")
            self._show_error(lay, str(e), retry=True); return
        sp = [s for s in sources if not s.get("supported")]
        page, lay = self._new_page()
        self._heading(lay, "Spider 源（未适配）", "%d 个已解析保存，当前引擎不能实际取片" % len(sp))
        back = self._back_button(lay)
        lay.addWidget(L("这些是 TVBox 的 csp_* / JS / Python Spider 站点；配置已存进 sources.json，"
                        "但 TVBox 的 Spider 引擎尚未实现，不能用来取目录或播放。", 12, "#ffc0c8", wrap=True))
        if sp:
            txt = "\n".join("%s  [%s]" % (s.get("name") or "?", s.get("mode_label") or s.get("mode") or "spider")
                            for s in sp)
            lay.addWidget(L(txt, 11, "#8d9cb5", wrap=True))
        self._focus_first(prefer=back)

    # ------------------------------------------------------------------
    # 订阅.txt
    # ------------------------------------------------------------------
    def _render_txt(self, token):
        try:
            r = self.api_get("/api/txt_subs")
        except Exception as e:
            page, lay = self._new_page(); self._heading(lay, "订阅.txt")
            self._show_error(lay, str(e), retry=True); return
        self._txt_state = r
        items = r.get("items") or []
        imported = sum(1 for it in items if it.get("imported"))
        if os.environ.get("TVBOX_DEBUG_UI") == "1":
            print("[ui] txt: items", len(items), "imported", imported, flush=True)
        page, lay = self._new_page()
        self._heading(lay, "订阅.txt", "%d 条地址 · 已导入 %d 条 · 点「切到这套」会导入并只启用该订阅的 MacCMS 源" %
                      (len(items), imported))
        lay.addWidget(L("文件：%s  （在电脑上直接编辑，一行「名称|地址」，保存后点「重新读取」）" %
                        (r.get("path") or ""), 11, "#8d9cb5", wrap=True))
        row = QHBoxLayout(); row.setSpacing(6)
        b_reload = self._btn("重新读取", self.reload_route, None, 12, 29)
        b_builtin = self._btn("切回内置源", self.txt_builtin, None, 12, 29)
        b_import = self._btn("图形化添加订阅…", lambda: self.navigate("import", {}, push=True), "primary", 12, 29)
        row.addWidget(b_reload); row.addWidget(b_builtin); row.addWidget(b_import); row.addStretch(1)
        lay.addLayout(row)
        self._txt_switch_buttons = {}
        if not items:
            lay.addWidget(L("订阅.txt 里没有合法地址。每行写 名称|https://... 然后点重新读取。",
                            12, "#ffc0c8", wrap=True))
        for it in items:
            idx = it.get("idx")
            active = bool(it.get("active"))
            imported_it = bool(it.get("imported"))
            if active:
                state = "使用中 · 已启用这个订阅"
            elif imported_it and it.get("ok"):
                state = "已导入 %d 站 · 可直连 %d · 待适配 Spider %d" % (
                    int(it.get("site_count") or 0), int(it.get("supported") or 0),
                    int(it.get("unsupported") or 0))
            elif imported_it:
                state = "已导入但失败：" + (it.get("error") or "可点「切到这套」重试")
            else:
                state = "未导入（点「切到这套」会联网抓取）"
            rrow = QHBoxLayout(); rrow.setSpacing(6)
            lv = QVBoxLayout(); lv.setSpacing(0)
            lv.addWidget(L("%d. %s" % (int(idx or 0) + 1, _elide(it.get("name") or "订阅", 30)),
                           13, "#ffcf91" if active else "#edf3ff", True))
            lv.addWidget(L("%s  ·  %s" % (_elide(it.get("url") or "", 55), state), 10, "#7c8ba3", wrap=True))
            rrow.addLayout(lv, 1)
            sw = self._btn("当前" if active else "切到这套", lambda i=idx, nm=it.get("name") or "": self.txt_switch(i, nm),
                           "on" if active else "chip", 11, 26)
            rrow.addWidget(sw)
            self._txt_switch_buttons[idx] = sw
            lay.addLayout(rrow)
        prefer = self._txt_switch_buttons.get(self._txt_focus_idx) if self._txt_focus_idx is not None else None
        if prefer is None:
            prefer = b_reload
        if os.environ.get("TVBOX_DEBUG_UI") == "1":
            print("[ui] txt built: buttons", len(self._txt_switch_buttons), "prefer", prefer.text(),
                  "laycount", lay.count(), "pageid", id(page), flush=True)
        self._focus_first(prefer=prefer)

    def txt_switch(self, idx, nm):
        if self._busy_text:
            return
        self._txt_focus_idx = idx
        self._set_busy("正在切换到：%s …%s" % (nm, "（需联网导入，可能要几十秒）" if True else ""))
        self._start_async(lambda: self.api_post("/api/txt/switch", {"idx": int(idx)}, timeout=120),
                          lambda ok, val: self._txt_switch_done(ok, val, idx, nm), self.nav_token)

    def _txt_switch_done(self, ok, val, idx, nm):
        self._clear_busy()
        if not ok:
            self._toast("切换失败：%s" % val, True); return
        if not (isinstance(val, dict) and val.get("ok")):
            self._toast("切换失败：%s" % ((val or {}).get("error") or "未知错误"), True); return
        self._toast("已切换到：%s（启用 %s 个源）" % (nm, val.get("enabled", "?")))
        self._txt_focus_idx = idx
        self.navigate("txt", {}, push=False)

    def txt_builtin(self):
        if self._busy_text:
            return
        self._txt_focus_idx = None
        self._set_busy("正在切回内置源…")
        self._start_async(lambda: self.api_post("/api/txt/builtin"),
                          lambda ok, val: self._txt_builtin_done(ok, val), self.nav_token)

    def _txt_builtin_done(self, ok, val):
        self._clear_busy()
        if not ok or not isinstance(val, dict) or not val.get("ok"):
            self._toast("切回内置源失败：%s" % (val if not ok else (val or {}).get("error", "未知")), True)
            return
        self._toast("已切回内置源（启用 %s 个）" % val.get("enabled", "?"))
        self.navigate("txt", {}, push=False)

    # ------------------------------------------------------------------
    # IMPORT (graphical subscription/config import)
    # ------------------------------------------------------------------
    def _import_submit(self):
        w = getattr(self, "_import_edit", None)
        if w is None:
            return
        url = w.text().strip()
        if not url.startswith(("http://", "https://")):
            self._toast("请填入 http(s) 的订阅/配置地址", True); return
        if self._busy_text:
            return
        self._set_busy("正在下载并解析订阅…（最多可能要几十秒）")
        token = self.nav_token
        self._start_async(lambda: self.api_post("/api/import", {"url": url, "timeout": 70}, timeout=300),
                          lambda ok, val: self._import_done(ok, val, url, token), token)

    def _import_done(self, ok, val, url, token):
        self._clear_busy()
        if not ok:
            self._import_state = {"url": url, "ok": False, "error": str(val)}
        else:
            self._import_state = {"url": url, "ok": True, "result": val}
            if isinstance(val, dict) and val.get("ok"):
                self._toast("导入成功：%s 个站点，可直连 %s 个" %
                            (val.get("total_sites", 0), val.get("supported", 0)))
            else:
                self._toast("导入结束：%s" % (val.get("error") if isinstance(val, dict) else "失败"),
                            True)
        self._render_import(self.nav_token)

    def _render_import(self, token):
        page, lay = self._new_page()
        self._heading(lay, "添加订阅 / 配置", "支持 TVBox 单仓 JSON、多仓 urls/storeHouse、以及 8位随机码**Base64 订阅")
        lay.addWidget(L("粘贴一个 http(s) 地址。也可以直接回「设置」用 订阅.txt 清单，或点「切回内置源」。",
                        11, "#8d9cb5", wrap=True))
        row = QHBoxLayout(); row.setSpacing(6)
        st = self._import_state or {}
        edit = QLineEdit(str(st.get("url") or ""))
        edit.setPlaceholderText("https://example.com/tvbox.json 或 https://example.com/sub")
        edit.setMinimumHeight(34)
        edit.setProperty("tvfocus", True)
        edit.returnPressed.connect(self._import_submit)
        self._text_edit = edit
        self._import_edit = edit
        row.addWidget(edit, 1)
        go = self._btn("开始导入", self._import_submit, "primary", 14, 34)
        row.addWidget(go)
        lay.addLayout(row)
        lay.addWidget(L("说明：普通订阅里的「名称|地址」请去 订阅.txt 清单。加密订阅（2423 / ;pk;密码）仍未实现。",
                        10, "#5e6e88", wrap=True))

        first = None
        if self._import_state:
            if not self._import_state.get("ok"):
                ll = L("导入失败：" + str(self._import_state.get("error") or "未知错误"), 12, "#ffb0bc", wrap=True)
                lay.addWidget(ll)
                first = go
            else:
                r = self._import_state.get("result") or {}
                self._section(lay, "导入结果", "id " + str(r.get("id") or ""))
                if r.get("ok"):
                    lay.addWidget(L("导入成功：站点 %s · 可直连 MacCMS %s · 待适配 Spider %s · 新增源 %s" %
                                    (r.get("total_sites", 0), r.get("supported", 0),
                                     r.get("unsupported", 0), r.get("added", 0)), 13, "#a7f2c9", wrap=True))
                else:
                    lay.addWidget(L("导入没有成功：" + str(r.get("error") or "拿不到内容或地址无效"), 13,
                                    "#ffb0bc", wrap=True))
                reports = r.get("reports") or []
                if reports:
                    lines = []
                    for rr in reports[:8]:
                        nm = rr.get("name") or _elide(rr.get("url") or "", 40)
                        s = ("OK · %s" % (rr.get("kind") or "config")) if rr.get("ok") else (
                            "失败：" + str(rr.get("error") or "超时")[:60])
                        lines.append("%s — %s" % (nm, s))
                    lay.addWidget(L("\n".join(lines), 11, "#8d9cb5", wrap=True))
                if r.get("errors"):
                    lay.addWidget(L("有 %d 个地址没取到，详情见上。源只要拿到一部分就能继续用。" % len(r["errors"]),
                                    10, "#5e6e88", wrap=True))
                br = QHBoxLayout(); br.setSpacing(6)
                b_set = self._btn("去源管理", lambda: self.navigate("settings", {}, push=True), "primary", 12, 28)
                b_txt = self._btn("打开 订阅.txt 清单", lambda: self.navigate("txt", {}, push=True), None, 12, 28)
                br.addWidget(b_set); br.addWidget(b_txt); br.addStretch(1)
                lay.addLayout(br)
                first = b_set
        self._focus_first(prefer=first if first is not None else edit)


# ---------------------------------------------------------------------------
# timed test hook (same idea as the old TVBOX_AUTOMATION env)
# ---------------------------------------------------------------------------

def load_automation(win):
    p = os.environ.get("TVBOX_AUTOMATION")
    if not p:
        return
    try:
        with open(p, "r", encoding="utf-8") as f:
            steps = json.load(f)
    except Exception as e:
        print("[tvbox] automation file: %s" % e, flush=True)
        return
    for i, s in enumerate(steps):
        at = int(s.get("at", 800 * (i + 1)))
        op = s.get("op")

        def run(s=s, op=op):
            try:
                if op == "vin":
                    win.vin.handle(s.get("value", ""))
                elif op == "kb":
                    win.toggle_keyboard(s.get("value") == "open")
                elif op == "shot":
                    pm = win.grab()
                    path = s.get("value") or "/tmp/tvbox.png"
                    ok = pm.save(path, "PNG")
                    print("[tvbox] shot %s ok=%s %sx%s" %
                          (path, ok, pm.width(), pm.height()), flush=True)
                elif op == "exit":
                    QCoreApplication.exit(0)
                elif op == "api":
                    raw = urlopen(win.base_url + "/" + str(s.get("value", "")).lstrip("/"),
                                  timeout=30).read(300)
                    print("[tvbox] api %s -> %s" % (s.get("value"), raw[:200]), flush=True)
                elif op == "route":
                    nm, pp = win._parse_path(str(s.get("value") or "/home"))
                    win.navigate(nm, pp, push=True)
                elif op == "focus":
                    for w in win._focusables():
                        t = getattr(w, "text", lambda: "")()
                        if s.get("value") and s["value"] in str(t):
                            win._focus(w); break
                elif op == "back":
                    win.go_back()
                elif op == "activate":
                    win.activate_focus()
                elif op == "key":
                    win.press_key(str(s.get("value") or ""))
                elif op == "mods":
                    fs = set()
                    for m in list(sys.modules.values()):
                        f = getattr(m, "__file__", None) or ""
                        if f.endswith(".so"):
                            fs.add(f)
                    print("[ui] loaded .so modules: %d" % len(fs), flush=True)
                    for f in sorted(fs):
                        print("    " + f, flush=True)
                elif op == "diag":
                    sw = win.scroll.widget()
                    lo = sw.layout() if sw else None
                    print("[tvbox] diag id=%s page=%sx%s hint=%s minhint=%s vp=%sx%s bar=%s/%s focus=%s layHfw=%s twHfw=%s" % (
                        id(sw) if sw else 0,
                        sw.width() if sw else 0, sw.height() if sw else 0,
                        (sw.sizeHint().width(), sw.sizeHint().height()) if sw else None,
                        (sw.minimumSizeHint().width(), sw.minimumSizeHint().height()) if sw else None,
                        win.scroll.viewport().width(), win.scroll.viewport().height(),
                        win.scroll.verticalScrollBar().value(), win.scroll.verticalScrollBar().maximum(),
                        getattr(QApplication.focusWidget(), "text", lambda: "?")(),
                        lo.heightForWidth(640) if lo else None,
                        getattr(lo, "totalHeightForWidth", lambda w: None)(640) if lo else None),
                        flush=True)
            except Exception as e:
                print("[tvbox] automation %s: %s" % (op, e), flush=True)
                traceback.print_exc()
        QTimer.singleShot(at, run)
    print("[tvbox] automation steps=%d" % len(steps), flush=True)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("TVBoxFlip")
    app.setApplicationDisplayName("TVBox 影视")
    ctx = ApiContext(BASE)
    w = TVBoxWindow(ctx)
    if os.environ.get("TVBOX_WINDOWED") == "1":
        w.show()
    else:
        w.showFullScreen()
    load_automation(w)

    shot = os.environ.get("TVBOX_SHOT")
    if shot and os.environ.get("TVBOX_ALLOW_SHOT") == "1":
        delay = int(os.environ.get("TVBOX_SHOT_AT", "8000") or 8000)

        def grab():
            pm = w.grab()
            ok = pm.save(shot, "PNG")
            print("[tvbox] SHOT %s ok=%s %sx%s" %
                  (shot, ok, pm.width(), pm.height()), flush=True)
            app.quit()

        QTimer.singleShot(delay, grab)

    rc = app.exec_()
    print("[tvbox] exit rc=%s" % rc, flush=True)
    # No WebEngine any more: normal exit would work, but os._exit avoids any
    # Qt teardown noise in the launch loop on linuxfb.
    os._exit(int(rc) if isinstance(rc, int) else 0)


if __name__ == "__main__":
    main()
