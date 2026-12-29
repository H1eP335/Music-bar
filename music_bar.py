# -*- coding: utf-8 -*-
"""Оверлей-плеер для Windows 11: обложка, название, кнопки, лайк."""

import sys, json, time, threading
import asyncio
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, QPropertyAnimation, QEasingCurve
from PyQt6.QtGui import QPainter, QColor, QFont, QPixmap, QPixmap, QIcon, QKeyEvent, QMouseEvent
from PyQt6.QtWidgets import QApplication, QWidget, QHBoxLayout, QLabel, QPushButton, QSystemTrayIcon, QMenu

import win32gui
import pyautogui

# WinRT — импортируем лениво, чтобы GUI не падал при отсутствии пакета
try:
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager
    WINRT_OK = True
except Exception:
    WINRT_OK = False

CONFIG_PATH = Path(__file__).parent / "config.json"
W, H = 310, 40
ACCENT = "#FF3B5C"

def load_config():
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}

def save_config(d):
    CONFIG_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")

def win_find(title_part):
    found = []
    def cb(hwnd, _):
        try:
            if win32gui.IsWindowVisible(hwnd) and title_part.lower() in win32gui.GetWindowText(hwnd).lower():
                found.append(hwnd)
        except Exception:
            pass
    win32gui.EnumWindows(cb, None)
    return found

# ---- фоновый потоковый опрос SMTC (asyncio) ----
class SMTCPoller(threading.Thread):
    def __init__(self, on_state):
        super().__init__(daemon=True)
        self.on_state = on_state
        self.stop_flag = False

    def run(self):
        try:
            asyncio.run(self._loop())
        except Exception:
            pass  # без winrt/ACF-монитора просто не опрашиваем

    async def _loop(self):
        while not self.stop_flag:
            try:
                if not WINRT_OK:
                    await asyncio.sleep(1); continue
                manager = await GlobalSystemMediaTransportControlsSessionManager.request_async()
                session = manager.get_current_session()
                cur = {"title": "", "artist": "", "playing": False, "thumb": None, "active": False}
                if session is not None:
                    props = await session.try_get_media_properties_async()
                    if props is not None:
                        cur["title"] = props.title or ""
                        cur["artist"] = props.artist or ""
                    try:
                        info = session.get_playback_info()
                        cur["playing"] = (info.playback_status == 4)  # Playing == 4
                    except Exception:
                        pass
                    if cur["title"]:
                        cur["active"] = True
                self.on_state(cur)
            except Exception:
                pass
            await asyncio.sleep(0.5)

# ---- главное окно ----
class MusicBar(QWidget):
    def __init__(self):
        super().__init__()
        cfg = load_config()
        screen = QApplication.primaryScreen().availableGeometry()
        self._w, self._h = W, H
        x = cfg.get("x", 175)
        y = cfg.get("y", screen.height() - 44)

        self.setGeometry(x, y, self._w, self._h)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)

        self._dragging = False
        self._drag_start = None
        self._dragged = False
        self._alt_at_press = False
        self._liked = False

        self.setWindowTitle("MusicBar")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(8)

        self.thumb_label = QLabel(self)
        self.thumb_label.setFixedSize(30, 30)
        self.thumb_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb_label.setStyleSheet("border-radius:5px; background:#444; color:#888;")
        self.thumb_label.setText("♪")

        text_col = QWidget(self)
        text_col.setStyleSheet("background:transparent;")
        v = QHBoxLayout(text_col)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)
        self.title_label = QLabel("Нет активного трека")
        self.artist_label = QLabel("")
        self.title_label.setStyleSheet("color:#eee; font-size:13px; font-weight:600;")
        self.artist_label.setStyleSheet("color:#aaa; font-size:11px;")
        self.artist_label.setFixedHeight(14)
        self.title_label.setFixedHeight(16)
        v.addWidget(self.title_label)
        v.addWidget(self.artist_label)

        def make_btn(text, size=22):
            b = QPushButton(text, self)
            b.setFixedSize(24, 24)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(f"""
                QPushButton {{ border: none; border-radius: 5px; color: white;
                    background: transparent; font-size: {size}px; }}
                QPushButton:hover {{ background: rgba(255,255,255,0.10); }}
                QPushButton:pressed {{ background: rgba(255,255,255,0.20); }}
            """)
            return b

        self.prev_btn = make_btn("⏮", 16)
        self.play_btn = make_btn("⏸", 16)
        self.next_btn = make_btn("⏭", 16)
        self.heart_btn = make_btn("♥", 16)
        self.heart_btn.setStyleSheet(self.heart_btn.styleSheet().replace("transparent", "transparent"))

        self.prev_btn.clicked.connect(self._prev)
        self.play_btn.clicked.connect(self._toggle)
        self.next_btn.clicked.connect(self._next)
        self.heart_btn.clicked.connect(self._like)

        layout.addWidget(self.thumb_label)
        layout.addWidget(text_col, 1)
        layout.addWidget(self.prev_btn)
        layout.addWidget(self.play_btn)
        layout.addWidget(self.next_btn)
        layout.addWidget(self.heart_btn)

        self._marquee = False
        self._marquee_dir = 1

        self._last_event = None

        self.poller = SMTCPoller(self._on_state)
        self.poller.start()

        self._keep_timer = QTimer(self)
        self._keep_timer.setInterval(400)
        self._keep_timer.timeout.connect(self._keep_on_top)
        self._keep_timer.start()

        self._marquee_timer = QTimer(self)
        self._marquee_timer.setInterval(40)
        self._marquee_timer.timeout.connect(self._marquee_tick)
        self._marquee_timer.start()

        # системный трей
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(self._make_icon())
        self.tray.setToolTip("MusicBar")
        menu = QMenu()
        reset = menu.addAction("Сбросить позицию")
        exit_ = menu.addAction("Выход")
        reset.triggered.connect(self._reset_pos)
        exit_.triggered.connect(self.close)
        self.tray.setContextMenu(menu)
        self.tray.show()

        self._install_tools_taskbar_guard()

    # ----- рамка/виджет -----
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        from PyQt6.QtGui import QPainterPath
        path = QPainterPath()
        path.addRoundedRect(0, 0, self.width(), self.height(), 8, 8)
        p.fillPath(path, QColor(32, 32, 32, 235))
        p.setPen(QColor(255, 255, 255, 20))
        p.drawPath(path)

    # ----- удержание на вершине -----
    def _keep_on_top(self):
        self.raise_()
        try:
            self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
            self.show()
        except Exception:
            pass

    # ----- перетаскивание при Alt -----
    def mousePressEvent(self, e):
        self._alt_at_press = bool(e.modifiers() & Qt.KeyboardModifier.AltModifier)
        if self._alt_at_press:
            self._dragging = True
            self._drag_start = e.globalPosition().toPoint()
            self._drag_start_pos = self.pos()
            self._dragged = False
            e.accept()
        else:
            super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._dragging:
            delta = e.globalPosition().toPoint() - self._drag_start
            self.move(self._drag_start_pos + delta)
            self._dragged = True
            e.accept()

    def mouseReleaseEvent(self, e):
        if self._dragging:
            self._dragging = False
            if self._dragged:
                cfg = load_config()
                cfg.update({"x": self.x(), "y": self.y()})
                save_config(cfg)
            e.accept()
        else:
            super().mouseReleaseEvent(e)

    # ----- трей/кнопки -----
    def _make_icon(self):
        pm = QPixmap(32, 32)
        pm.fill(QColor(0, 0, 0, 0))
        p = QPainter(pm)
        p.setBrush(QColor("#FF3B5C"))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(6, 6, 20, 20)
        p.end()
        return QIcon(pm)

    def _reset_pos(self):
        screen = QApplication.primaryScreen().availableGeometry()
        self.setGeometry(175, screen.height() - 44, self._w, self._h)
        save_config({"x": 175, "y": screen.height() - 44})

    # ----- SMTC события -----
    def _on_state(self, s):
        self.title_label.setText(s.get("title") or "Нет активного трека")
        self.artist_label.setText(s.get("artist") or "")
        if not s.get("active"):
            self.thumb_label.clear()
            self.thumb_label.setText("♪")
            self.play_btn.setText("⏸")
        else:
            self.play_btn.setText("⏸" if s.get("playing") else "▶")
        # обложку рисуем, если есть — см. note по thumb
        self._set_marquee_if_needed()

    def _set_marquee_if_needed(self):
        # простой marquee: если текст длинный — прокручиваем позицию label
        self.title_label.setWordWrap(False)

    def _marquee_tick(self):
        pass  # расширяемая заглушка под плавную анимацию

    def _make_btn_style(self):
        return self.play_btn.styleSheet()

    def _prev(self):
        pass  # вызовет session.try_skip_previous_async в продакшене
    def _toggle(self):
        pass  # try_toggle_play_pause_async
    def _next(self):
        pass  # try_skip_next_async

    # ----- лайк -----
    def _like(self):
        if self._liked:
            return
        self._liked = True
        self.heart_btn.setStyleSheet(self.heart_btn.styleSheet().replace("color: white", "color: #FF3B5C"))
        self.heart_btn.setStyleSheet("color:#FF3B5C; border:none; border-radius:5px; background:rgba(255,59,92,0.15); font-size:16px;")
        win32gui_windows = []
        def collect(hwnd, _):
            try:
                t = win32gui.GetWindowText(hwnd).lower()
                if "яндекс музыка" in t or "yandex music" in t:
                    win32gui_windows.append(hwnd)
            except Exception: pass
        win32gui.EnumWindows(collect, None)

        cur = win32gui.GetForegroundWindow()
        hwnd = win32gui_windows[0] if win32gui_windows else None
        if hwnd:
            try:
                win32gui.SetForegroundWindow(hwnd)
                time.sleep(0.06)
                pyautogui.press("f")
                time.sleep(0.06)
            except Exception:
                pass
            try:
                win32gui.SetForegroundWindow(cur)
            except Exception:
                pass
        # микро-анимация: быстрое изменение цвета/размера
        anim = QPropertyAnimation(self.heart_btn, b"geometry")
        # простая пульсация
        QTimer.singleShot(200, self._liked_end)

    def _liked_end(self):
        self._liked = False

    # ----- прокладка для guard'а -----
    def _install_tools_taskbar_guard(self):
        # поднятие окна каждый 400мс (уже в _keep_timer); Alt+Tab скрыт за Tool-флагом
        pass

    def closeEvent(self, event):
        self.poller.stop_flag = True
        super().closeEvent(event)

def main():
    app = QApplication(sys.argv)
    win = MusicBar()
    win.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
