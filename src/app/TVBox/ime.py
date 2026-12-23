# -*- coding: utf-8 -*-
r"""Miyoo 专属中文输入法的复用版。

KeyButton / Keyboard 来自同项目的 Miyoo Flip QtBrowser 中文软键盘实现：
D-pad 选键，候选词用 ↑/←→ 选、A 上屏。这里只调整输入目标、焦点与按钮
样式，供原生 QtWidgets 界面复用。
"""
import os
import json

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout,
                             QPushButton, QLabel, QGridLayout, QScrollArea, QFrame)

PYDICT = {}
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pinyin.json"),
              "r", encoding="utf-8") as _f:
        PYDICT = {k: v.split("|") for k, v in json.load(_f).items()}
except Exception:
    PYDICT = {}

class KeyButton(QPushButton):
    """键盘按键：方向键在网格里移动；中文模式下左右选候选"""
    def __init__(self, text, kb):
        super().__init__(text)
        self.kb = kb
        self.setFocusPolicy(Qt.StrongFocus)

    def keyPressEvent(self, e):
        k = e.key()
        if k in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Left, Qt.Key_Right):
            dx = -1 if k == Qt.Key_Left else (1 if k == Qt.Key_Right else 0)
            dy = -1 if k == Qt.Key_Up else (1 if k == Qt.Key_Down else 0)
            self.kb.on_arrow(self, dx, dy)
            return
        if k in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.click()
            return
        super().keyPressEvent(e)


class Keyboard(QWidget):
    KEYS = [
        list("1234567890"),
        list("qwertyuiop"),
        list("asdfghjkl;"),
        list("zxcvbnm,./"),
    ]
    ACTIONS = ["SPACE", ".com", ":", "/", "?", "=", "&", "_", "DEL", "OK"]
    MAX_CAND = 40

    def __init__(self, window):
        super().__init__()
        self.win = window
        self.cn = False
        self.py = ""
        self.cands = []
        self.sel = 0
        self.setStyleSheet("""
            QPushButton { background:#242833; color:#e6e6e6; border:1px solid #333a48;
                          border-radius:6px; font-size:15px; }
            QPushButton:focus { background:#2f6fd0; border:1px solid #7db2ff; }
            QPushButton:pressed { background:#1c4f9c; }
            QLabel { color:#dfe6f0; }
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(3, 3, 3, 3)
        outer.setSpacing(3)

        bar = QHBoxLayout()
        bar.setSpacing(4)
        self.mode_btn = KeyButton("EN", self)
        self.mode_btn.setFixedSize(56, 26)
        self.mode_btn.clicked.connect(self.toggle_mode)
        self.cand_label = QLabel("")
        self.cand_label.setStyleSheet("color:#7db2ff;font-size:15px;padding-left:2px;")
        self.cand_label.setMaximumWidth(120)
        bar.addWidget(self.mode_btn)
        bar.addWidget(self.cand_label)

        # 候选做成可聚焦按钮，放在横向滚动区里：方向键左右选，自动跟随滚动
        self.cand_scroll = QScrollArea()
        self.cand_scroll.setFrameShape(QFrame.NoFrame)
        self.cand_scroll.setWidgetResizable(False)
        self.cand_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.cand_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.cand_scroll.setFixedHeight(30)
        self.cand_inner = QWidget()
        self.cand_row = QHBoxLayout(self.cand_inner)
        self.cand_row.setContentsMargins(0, 0, 0, 0)
        self.cand_row.setSpacing(4)
        self.cand_btns = []
        for i in range(self.MAX_CAND):
            b = KeyButton("", self)
            b.setFixedHeight(26)
            b.setMinimumWidth(26)
            b.clicked.connect(lambda _, i=i: self.commit_at(i))
            b.setVisible(False)
            self.cand_row.addWidget(b)
            self.cand_btns.append(b)
        self.cand_scroll.setWidget(self.cand_inner)
        bar.addWidget(self.cand_scroll, 1)

        self.tip = QLabel("")
        self.tip.setStyleSheet("color:#8a93a6;font-size:14px;padding-left:4px;")
        bar.addWidget(self.tip)
        outer.addLayout(bar)

        keys_w = QWidget()
        grid = QGridLayout(keys_w)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(3)
        outer.addWidget(keys_w)

        self.buttons = []
        self.pos = {}
        self.where = {}

        for r, row in enumerate(self.KEYS):
            for c, ch in enumerate(row):
                b = KeyButton(ch, self)
                b.setFixedHeight(31)
                b.clicked.connect(lambda _, ch=ch: self.input_char(ch))
                grid.addWidget(b, r, c)
                self.buttons.append(b)
                self.pos[(r, c)] = b
                self.where[b] = (r, c)

        n = len(self.KEYS)
        for i, a in enumerate(self.ACTIONS):
            r = n + i // 5
            c = i % 5
            b = KeyButton(a, self)
            b.setFixedHeight(27)
            b.clicked.connect(lambda _, a=a: self.do_action(a))
            grid.addWidget(b, r, c)
            self.buttons.append(b)
            self.pos[(r, c)] = b
            self.where[b] = (r, c)

        self.nrows = n + 2
        self._grid_focus = self.pos.get((1, 0))
        # 顶部「中/英」按钮也纳入焦点导航：最上排按上可到，按下回到第一排
        self.where[self.mode_btn] = (-1, 0)

    # ---------- 中英切换 ----------
    def toggle_mode(self):
        self.cn = not self.cn
        self.py = ""
        self.cands = []
        self.sel = 0
        self.mode_btn.setText("中文" if self.cn else "EN")
        self.update_label()
        if QApplication.focusWidget() in self.cand_btns:
            self.mode_btn.setFocus()

    def update_label(self):
        if not self.cn:
            self.cand_label.setText("English  ↑切换")
            self._show_cands(0)
            return
        if not self.py:
            self.cand_label.setText("拼音输入…  ↑切换")
            self._show_cands(0)
            return
        n = min(len(self.cands), self.MAX_CAND)
        if n == 0:
            self.cand_label.setText(self.py + "  (无候选)")
            self._show_cands(0)
            return
        self.cand_label.setText(self.py)
        self._show_cands(n)

    def _show_cands(self, n):
        for i, b in enumerate(self.cand_btns):
            if i < n:
                b.setText(self.cands[i])
                b.setVisible(True)
            else:
                b.setVisible(False)
        self.cand_inner.adjustSize()
        self.cand_scroll.horizontalScrollBar().setValue(0)
        self.tip.setText("↑选 A上屏" if n else "")
        self.tip.setVisible(bool(n))

    def ensure_cand_visible(self, btn):
        try:
            if btn in self.cand_btns:
                self.cand_scroll.ensureWidgetVisible(btn, 40, 0)
        except Exception:
            pass

    def lookup(self):
        if not self.py:
            self.cands = []
            return
        if self.py in PYDICT:
            self.cands = PYDICT[self.py][:self.MAX_CAND]
            return
        found = []
        # 没拼完时按短到长找（"nih" -> nihao -> 你好）
        for k in sorted((k for k in PYDICT if k.startswith(self.py)), key=len)[:4]:
            found.extend(PYDICT[k][:2])
            if len(found) >= self.MAX_CAND:
                break
        self.cands = found[:self.MAX_CAND]

    def input_char(self, ch):
        if not self.cn:
            self.win.insert_text(ch)
            return
        if ch.isalpha():
            self.py += ch
            self.sel = 0
            self.lookup()
            self.update_label()
        else:
            self.commit_or_insert(ch)

    def commit(self):
        return self.commit_at(0)

    def commit_at(self, idx):
        if not self.cands:
            return False
        if idx < 0 or idx >= len(self.cands):
            idx = 0
        self.win.insert_text(self.cands[idx])
        self.py = ""
        self.cands = []
        self.sel = 0
        self.update_label()
        self.restore_grid_focus()
        return True

    def restore_grid_focus(self):
        t = self._grid_focus
        try:
            if t is not None and t.isVisible():
                t.setFocus()
                return
        except RuntimeError:
            pass
        t = self.pos.get((1, 0))
        if t:
            t.setFocus()

    def commit_or_insert(self, ch):
        if self.cands and self.commit():
            return
        self.win.insert_text(ch)

    def on_arrow(self, btn, dx, dy):
        self.move_focus(btn, dx, dy)

    def bar_items(self):
        return [self.mode_btn] + [b for b in self.cand_btns if b.isVisible()]

    def row_width(self, r):
        cs = [c for (rr, c) in self.pos if rr == r]
        return max(cs) + 1 if cs else 0

    def move_focus(self, btn, dx, dy):
        items = self.bar_items()
        if btn in items:
            i = items.index(btn)
            if dy > 0:
                # 从候选栏回到键盘第一排
                t = self.pos.get((0, max(0, min(9, i - 1))))
                if t:
                    t.setFocus()
                    self._grid_focus = t
            elif dx:
                j = max(0, min(len(items) - 1, i + dx))
                items[j].setFocus()
                self.ensure_cand_visible(items[j])
            return
        rc = self.where.get(btn)
        if not rc:
            return
        r, c = rc
        if dy:
            nr = r + dy
            if nr < 0:
                # 从数字排往上：优先落到候选（没有候选时是「中/英」按钮）
                j = min(len(items) - 1, c + 1)
                items[j].setFocus()
                self.ensure_cand_visible(items[j])
                return
            while 0 <= nr < self.nrows and self.row_width(nr) == 0:
                nr += dy
            if not (0 <= nr < self.nrows):
                return
            nc = min(c, self.row_width(nr) - 1)
        else:
            nc = c + dx
            if not (0 <= nc < self.row_width(r)):
                return
            nr = r
        t = self.pos.get((nr, nc))
        if t:
            t.setFocus()
            self._grid_focus = t

    def type_char(self, ch):
        self.input_char(ch)

    def do_action(self, a):
        if a == "SPACE":
            self.commit_or_insert(" ")
        elif a == ".com":
            self.commit_or_insert(".com")
        elif a == "DEL":
            if self.cn and self.py:
                self.py = self.py[:-1]
                self.lookup()
                self.sel = 0
                self.update_label()
                if QApplication.focusWidget() in self.cand_btns:
                    self.restore_grid_focus()
            else:
                self.win.press_key("BackSpace")
        elif a == "OK":
            if self.cn and self.cands:
                self.commit()
            else:
                self.win.press_key("Return")
                self.win.toggle_keyboard(False)
        else:
            self.commit_or_insert(a)


# ---------------------------------------------------------------------------
# 手柄 → Qt socket（沿用原 miyoo-inputd 的数据报协议）
# ---------------------------------------------------------------------------
import socket
import time
from PyQt5.QtCore import QSocketNotifier, QCoreApplication, QEvent
from PyQt5.QtGui import QKeyEvent


class VirtualInput(object):
    """Read the lines emitted by miyoo-inputd.

    The daemon (same binary the QtBrowser App uses) owns the event device and
    sends: m dx dy / b 0|1 down / k <name> / w steps / v vx vy on a Unix
    datagram socket.  In TVBox the pointer is unused: A/B/D-pad are routed to
    the page's spatial focus manager, while the keyboard widget consumes the
    same arrow keys when it is visible.
    """
    SOCK = "/tmp/qtbrowser.sock"
    KEYMAP = {
        "Up": Qt.Key_Up, "Down": Qt.Key_Down,
        "Left": Qt.Key_Left, "Right": Qt.Key_Right,
        "Return": Qt.Key_Return, "BackSpace": Qt.Key_Backspace,
        "Escape": Qt.Key_Escape,
    }

    def __init__(self, win):
        self.win = win
        self.sock = None
        self.notifier = None
        self.vx = 0
        self.vy = 0
        self.last_v = 0.0
        self.acc_x = 0.0
        self.acc_y = 0.0

    def start(self):
        try:
            if os.path.exists(self.SOCK):
                os.unlink(self.SOCK)
        except OSError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        try:
            self.sock.bind(self.SOCK)
            os.chmod(self.SOCK, 0o666)
        except OSError as e:
            print("bind sock failed:", e, flush=True)
            self.sock = None
            return
        self.notifier = QSocketNotifier(self.sock.fileno(), QSocketNotifier.Read,
                                        self.win)
        self.notifier.activated.connect(self.on_readable)

    def on_readable(self):
        while True:
            try:
                data = self.sock.recv(256)
            except BlockingIOError:
                break
            except OSError:
                break
            if not data:
                break
            try:
                self.handle(data.decode("utf-8", "ignore").strip())
            except Exception as e:
                print("vin:", e, flush=True)

    def handle(self, line):
        if not line:
            return
        parts = line.split()
        cmd = parts[0]
        if cmd == "b" and len(parts) >= 3:
            self.button(int(parts[1]), int(parts[2]) == 1)
        elif cmd == "k" and len(parts) >= 2:
            self.key(parts[1])
        elif cmd == "w" and len(parts) >= 2:
            try:
                self.win.scroll_by_px(0, int(parts[1]) * 36)
            except Exception:
                pass
        elif cmd == "v" and len(parts) >= 3:
            self.vx = int(parts[1]); self.vy = int(parts[2])
            self.last_v = time.monotonic()
        elif cmd == "m" and len(parts) >= 3:
            # left stick is unused in the TV layout; use it for gentle scroll.
            try:
                self.win.scroll_by_px(-int(parts[1]) * 4, -int(parts[2]) * 4)
            except Exception:
                pass

    def button(self, btn, down):
        if not down:
            return
        kb = self.win.kb
        kb_open = kb.isVisible()
        if kb_open:
            if btn == 0:
                w = QApplication.focusWidget()
                if w is not None and hasattr(w, "click"):
                    w.click()
            else:
                kb.do_action("DEL")
            return
        if btn == 0:
            self.win.activate_focus()
        elif btn == 1:
            self.win.go_back()

    def key(self, name):
        w = self.win
        if name == "QUIT":
            QCoreApplication.quit()
            return
        if name == "F1":
            w.toggle_keyboard()
            return
        if name == "F11":
            w.hotkey("start"); return
        if name == "TAB_CLOSE":
            w.hotkey("x"); return
        if name == "TAB_NEW":
            w.hotkey("y"); return
        if name == "NAV_BACK":
            w.go_back(); return
        if name == "NAV_FORWARD":
            w.hotkey("r2"); return
        k = self.KEYMAP.get(name)
        if k is None:
            return
        # arrows / Return / Backspace go to the focused Qt widget: either a
        # keyboard KeyButton (handles its own navigation) or the WebEngine view
        # (the JS spatial nav listens for real keyboard events).
        target = QApplication.focusWidget() or w.view
        if target is None:
            return
        for t in (QEvent.KeyPress, QEvent.KeyRelease):
            QCoreApplication.postEvent(target, QKeyEvent(t, k, Qt.NoModifier))

    def tick(self):
        """Called from TVBoxWindow's QTimer (keeps right-stick scrolling)."""
        if self.vx or self.vy:
            if time.monotonic() - self.last_v > 0.8:
                self.vx = self.vy = 0
                self.acc_x = self.acc_y = 0.0
                return
            self.acc_x += self.vx * 0.12
            self.acc_y += self.vy * 0.12
            px, py = int(self.acc_x), int(self.acc_y)
            self.acc_x -= px; self.acc_y -= py
            if px or py:
                self.win.scroll_by_px(px, py)

