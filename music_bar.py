# -*- coding: utf-8 -*-
"""
Music Bar — оверлей-плеер для панели задач Windows 11.
Управление Яндекс Музыкой через Windows SMTC.

Управление:
  • Alt + ЛКМ — перетаскивание виджета (позиция пишется в config.json)
  • ♥ — лайк трека в Яндекс Музыке (хоткей "f") с возвратом фокуса
"""

import asyncio
import ctypes
import json
import os
import sys
import threading
import time

import pyautogui
import win32con
import win32gui

from PyQt6.QtCore import (
    QByteArray, QEasingCurve, QEvent, QPropertyAnimation, QRectF, QSize,
    Qt, QThread, QTimer, pyqtProperty, pyqtSignal,
)
from PyQt6.QtGui import (
    QColor, QGuiApplication, QIcon, QPainter, QPainterPath, QPixmap,
)
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMenu, QPushButton,
    QSystemTrayIcon, QVBoxLayout, QWidget,
)
from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as MediaManager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
)
from winrt.windows.storage.streams import Buffer, DataReader, InputStreamOptions

pyautogui.FAILSAFE = False

# ---------------------------------------------------------------- Константы
APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")

WIDTH, HEIGHT = 310, 40
DEFAULT_X = 175
TASKBAR_OFFSET = 44          # y = высота_экрана - 44
ACCENT = "#FF3B5C"

ICONS = {
    "play":  "M8 5v14l11-7z",
    "pause": "M6 5h4v14H6zM14 5h4v14h-4z",
    "prev":  "M6 6h2v12H6zM18 6l-8.5 6L18 18z",
    "next":  "M16 6h2v12h-2zM6 6l8.5 6L6 18z",
    "heart": "M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 "
             "7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 "
             "19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z",
}

_user32 = ctypes.windll.user32
_user32.SetWindowPos.restype = ctypes.c_bool
_user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_uint]


# ---------------------------------------------------------------- Утилиты
def svg_pixmap(path_d: str, color: str = "#FFFFFF", size: int = 24) -> QPixmap:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{path_d}" fill="{color}"/></svg>')
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    renderer.render(p)
    p.end()
    return pix


def rounded_pixmap(pix: QPixmap, size: int = 30, radius: int = 5) -> QPixmap:
    scaled = pix.scaled(size, size,
                        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                        Qt.TransformationMode.SmoothTransformation)
    x, y = (scaled.width() - size) // 2, (scaled.height() - size) // 2
    cropped = scaled.copy(x, y, size, size)
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
    p.setClipPath(path)
    p.drawPixmap(0, 0, cropped)
    p.end()
    return out


def placeholder_cover(size: int = 30, radius: int = 5) -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
    p.fillPath(path, QColor(55, 55, 55))
    p.setPen(QColor(150, 150, 150))
    f = p.font()
    f.setPixelSize(15)
    p.setFont(f)
    p.drawText(QRectF(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, "♪")
    p.end()
    return pix


def tray_pixmap() -> QPixmap:
    pix = QPixmap(32, 32)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor(ACCENT))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(0, 0, 32, 32, 8, 8)
    p.setPen(QColor(255, 255, 255))
    f = p.font()
    f.setPixelSize(18)
    f.setBold(True)
    p.setFont(f)
    p.drawText(QRectF(0, 0, 32, 32), Qt.AlignmentFlag.AlignCenter, "♪")
    p.end()
    return pix


def default_position():
    h = QGuiApplication.primaryScreen().geometry().height()
    return DEFAULT_X, h - TASKBAR_OFFSET


def load_position():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return int(d["x"]), int(d["y"])
    except Exception:
        return default_position()


def save_position(x, y):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump({"x": x, "y": y}, f)
    except Exception:
        pass


# ------------------------------------------------------- Лайк в Яндекс Музыке
def _enum_music_windows():
    found = []

    def _cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        t = win32gui.GetWindowText(hwnd).lower()
        if "яндекс музыка" in t or "yandex music" in t:
            found.append(hwnd)

    win32gui.EnumWindows(_cb, None)
    return found


def _force_foreground(hwnd):
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        try:  # обход защиты Windows от захвата фокуса
            _user32.keybd_event(0x12, 0, 0, 0)      # Alt down
            _user32.keybd_event(0x12, 0, 2, 0)      # Alt up
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass


def send_like_to_yandex_music():
    """Фокус на окно Я.Музыки -> 'f' -> мгновенный возврат фокуса."""
    windows = _enum_music_windows()
    if not windows:
        return False
    target = windows[0]
    previous = win32gui.GetForegroundWindow()
    try:
        _force_foreground(target)
        time.sleep(0.18)
        pyautogui.press("f")      # хоткей лайка в Яндекс Музыке
        time.sleep(0.08)
        return True
    finally:
        if previous and win32gui.IsWindow(previous):
            _force_foreground(previous)


# -------------------------------------------------------- SMTC-воркер (async)
class MediaWorker(QThread):
    update = pyqtSignal(dict)

    def __init__(self):
        super().__init__()
        self._loop = None
        self._session = None
        self._last_key = None

    def run(self):
        try:
            asyncio.run(self._main())
        except Exception:
            pass

    async def _main(self):
        self._loop = asyncio.get_running_loop()
        manager = None
        while manager is None and not self.isInterruptionRequested():
            try:
                manager = await MediaManager.request_async()
            except Exception:
                await asyncio.sleep(2.0)

        while not self.isInterruptionRequested():
            try:
                session = manager.get_current_session()
                self._session = session
                if session is None:
                    self._emit({"status": "none"}, None)
                else:
                    props = await session.try_get_media_properties_async()
                    playback = session.get_playback_info()
                    playing = (playback.playback_status ==
                               PlaybackStatus.PLAYING)
                    thumb = await self._read_thumbnail(props)
                    title = props.title or ""
                    artist = props.artist or ""
                    key = (title, artist, playing,
                           hash(thumb) if thumb else None)
                    self._emit({
                        "status": "playing" if playing else "paused",
                        "title": title, "artist": artist, "thumb": thumb,
                    }, key)
            except Exception:
                self._emit({"status": "none"}, None)
            await asyncio.sleep(1.0)

    def _emit(self, data, key):
        if key != self._last_key:
            self._last_key = key
            self.update.emit(data)

    @staticmethod
    async def _read_thumbnail(props):
        try:
            ref = props.thumbnail
            if ref is None:
                return None
            stream = await ref.open_read_async()
            size = int(stream.size)
            if size <= 0 or size > 10_000_000:
                return None
            buf = Buffer(size)
            await stream.read_async(buf, size, InputStreamOptions.NONE)
            reader = DataReader.from_buffer(buf)
            data = bytearray(buf.length)
            reader.read_bytes(data)
            return bytes(data)
        except Exception:
            return None

    # ---- команды из GUI-потока ----
    def _send(self, fn):
        loop, session = self._loop, self._session
        if loop is None or session is None:
            return

        async def runner():
            try:
                await fn(session)
            except Exception:
                pass

        try:
            asyncio.run_coroutine_threadsafe(runner(), loop)
        except Exception:
            pass

    def previous(self):
        self._send(lambda s: s.try_skip_previous_async())

    def play_pause(self):
        self._send(lambda s: s.try_toggle_play_pause_async())

    def next(self):
        self._send(lambda s: s.try_skip_next_async())

    def stop(self):
        self.requestInterruption()


# -------------------------------------------------------- Бегущая строка
class MarqueeLabel(QWidget):
    def __init__(self, color=QColor(255, 255, 255), font_px=11, bold=False):
        super().__init__()
        self._text = ""
        self._color = color
        f = self.font()
        f.setPixelSize(font_px)
        f.setBold(bold)
        self.setFont(f)
        self._offset = 0
        self._pause = 0
        self._timer = QTimer(self)
        self._timer.setInterval(35)
        self._timer.timeout.connect(self._tick)

    def set_color(self, color):
        self._color = color
        self.update()

    def setText(self, text):
        if text == self._text:
            return
        self._text = text
        self._offset = 0
        self._pause = 20
        self._sync_timer()
        self.update()

    def _needs_scroll(self):
        return (bool(self._text) and
                self.fontMetrics().horizontalAdvance(self._text) > self.width())

    def _sync_timer(self):
        self._timer.start() if self._needs_scroll() else self._timer.stop()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._offset = 0
        self._sync_timer()

    def _tick(self):
        if self._pause > 0:
            self._pause -= 1
            return
        self._offset += 2
        if self._offset > self.fontMetrics().horizontalAdvance(self._text) + 30:
            self._offset = 0
            self._pause = 15
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        p.setFont(self.font())
        p.setPen(self._color)
        fm = self.fontMetrics()
        y = (self.height() + fm.ascent() - fm.descent()) // 2
        if self._needs_scroll():
            p.setClipRect(self.rect())
            w = fm.horizontalAdvance(self._text)
            p.drawText(-self._offset, y, self._text)
            p.drawText(-self._offset + w + 30, y, self._text)
        else:
            p.drawText(0, y, self._text)
        p.end()


# -------------------------------------------------------- Кнопка «сердечко»
class HeartButton(QPushButton):
    def __init__(self):
        super().__init__()
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._liked = False
        self._scale = 1.0
        self._pix_white = svg_pixmap(ICONS["heart"], "#FFFFFF")
        self._pix_red = svg_pixmap(ICONS["heart"], ACCENT)

    def get_scale(self):
        return self._scale

    def set_scale(self, v):
        self._scale = v
        self.update()

    iconScale = pyqtProperty(float, get_scale, set_scale)

    def set_liked(self, liked):
        self._liked = liked
        self.update()

    def bounce(self):
        anim = QPropertyAnimation(self, b"iconScale", self)
        anim.setDuration(350)
        anim.setKeyValueAt(0.0, 1.0)
        anim.setKeyValueAt(0.4, 1.45)
        anim.setKeyValueAt(1.0, 1.0)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.35)
        elif self.underMouse():
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 26))
            p.drawRoundedRect(self.rect(), 4, 4)
        pix = self._pix_red if self._liked else self._pix_white
        w = h = int(16 * self._scale)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.drawPixmap((self.width() - w) // 2, (self.height() - h) // 2,
                     w, h, pix)
        p.end()


# -------------------------------------------------------- Главное окно
class MusicBar(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool                      # скрыть из Alt+Tab/панели
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedSize(WIDTH, HEIGHT)
        x, y = load_position()
        self.move(x, y)

        self._drag_pos = None
        self._playing = None

        self.worker = MediaWorker()
        self._build_ui()
        self._build_tray()

        # Защита от перекрытия панелью задач — каждые 400 мс
        self._top_timer = QTimer(self)
        self._top_timer.timeout.connect(self._enforce_topmost)
        self._top_timer.start(400)

        self.worker.update.connect(self._on_media_update)
        self.worker.start()

    # ---------------- UI ----------------
    def _build_ui(self):
        self.setStyleSheet("""
            QFrame#container {
                background-color: rgba(32, 32, 32, 235);
                border: 1px solid rgba(255, 255, 255, 20);
                border-radius: 8px;
            }
            QPushButton {
                background: transparent; border: none; border-radius: 4px;
            }
            QPushButton:hover   { background-color: rgba(255,255,255,26); }
            QPushButton:pressed { background-color: rgba(255,255,255,45); }
        """)

        container = QFrame(self)
        container.setObjectName("container")
        container.setGeometry(0, 0, WIDTH, HEIGHT)
        root = QHBoxLayout(container)
        root.setContentsMargins(6, 4, 6, 4)
        root.setSpacing(6)

        self.cover = QLabel()
        self.cover.setFixedSize(30, 30)
        self.cover.setPixmap(placeholder_cover())
        self.cover.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self.title_label = MarqueeLabel(QColor(255, 255, 255), 11, True)
        self.title_label.setFixedHeight(16)
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.artist_label = MarqueeLabel(QColor(140, 140, 140), 9, False)
        self.artist_label.setFixedHeight(13)
        self.artist_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(0)
        text_box.addWidget(self.title_label)
        text_box.addWidget(self.artist_label)

        root.addWidget(self.cover)
        root.addLayout(text_box, 1)

        self.btn_prev = self._make_button("prev", self.worker.previous)
        self.btn_play = self._make_button("play", self.worker.play_pause)
        self.btn_next = self._make_button("next", self.worker.next)
        self.heart = HeartButton()
        self.heart.clicked.connect(self._on_like)

        for b in (self.btn_prev, self.btn_play, self.btn_next, self.heart):
            b.setEnabled(False)
            b.installEventFilter(self)   # Alt-драг даже поверх кнопок
            root.addWidget(b)

    def _make_button(self, icon_name, slot):
        btn = QPushButton()
        btn.setFixedSize(26, 26)
        btn.setIcon(QIcon(svg_pixmap(ICONS[icon_name])))
        btn.setIconSize(QSize(16, 16))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(slot)
        return btn

    def _build_tray(self):
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(QIcon(tray_pixmap()))
        self.tray.setToolTip("Music Bar")
        menu = QMenu()
        act_reset = menu.addAction("Сбросить позицию")
        act_reset.triggered.connect(self.reset_position)
        menu.addSeparator()
        act_quit = menu.addAction("Выход")
        act_quit.triggered.connect(self.quit_app)
        self.tray.setContextMenu(menu)
        self.tray.show()

    # ---------------- Topmost ----------------
    def _enforce_topmost(self):
        self.raise_()
        try:
            _user32.SetWindowPos(
                ctypes.c_void_p(int(self.winId())),
                ctypes.c_void_p(-1),              # HWND_TOPMOST
                0, 0, 0, 0,
                0x0001 | 0x0002 | 0x0010)         # NOSIZE|NOMOVE|NOACTIVATE
        except Exception:
            pass

    # ---------------- Alt-перетаскивание ----------------
    def _drag_press(self, e):
        if (e.button() == Qt.MouseButton.LeftButton and
                QGuiApplication.keyboardModifiers() & Qt.KeyboardModifier.AltModifier):
            self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
            return True
        return False

    def _drag_move(self, e):
        if self._drag_pos is not None and (e.buttons() & Qt.MouseButton.LeftButton):
            self.move(e.globalPosition().toPoint() - self._drag_pos)
            return True
        return False

    def _drag_release(self, _):
        if self._drag_pos is not None:
            self._drag_pos = None
            save_position(self.x(), self.y())
            return True
        return False

    def mousePressEvent(self, e):
        if not self._drag_press(e):
            super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if not self._drag_move(e):
            super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if not self._drag_release(e):
            super().mouseReleaseEvent(e)

    def eventFilter(self, obj, event):
        t = event.type()
        if t == QEvent.Type.MouseButtonPress and self._drag_press(event):
            return True
        if t == QEvent.Type.MouseMove and self._drag_pos is not None:
            return self._drag_move(event)
        if t == QEvent.Type.MouseButtonRelease and self._drag_pos is not None:
            return self._drag_release(event)
        return super().eventFilter(obj, event)

    # ---------------- Обновление из SMTC ----------------
    def _on_media_update(self, data):
        if data.get("status") == "none":
            self.title_label.setText("Нет активного трека")
            self.title_label.set_color(QColor(255, 255, 255, 90))
            self.artist_label.setText("")
            self.cover.setPixmap(placeholder_cover())
            self._set_play_icon(False)
            for b in (self.btn_prev, self.btn_play, self.btn_next, self.heart):
                b.setEnabled(False)
            return

        for b in (self.btn_prev, self.btn_play, self.btn_next, self.heart):
            b.setEnabled(True)
        self.title_label.set_color(QColor(255, 255, 255))
        self.title_label.setText(data.get("title") or "Неизвестный трек")
        self.artist_label.setText(data.get("artist") or "")

        pix = QPixmap()
        thumb = data.get("thumb")
        if thumb and pix.loadFromData(thumb):
            self.cover.setPixmap(rounded_pixmap(pix))
        else:
            self.cover.setPixmap(placeholder_cover())

        self._set_play_icon(data.get("status") == "playing")

    def _set_play_icon(self, playing):
        if playing == self._playing:
            return
        self._playing = playing
        name = "pause" if playing else "play"
        self.btn_play.setIcon(QIcon(svg_pixmap(ICONS[name])))

    # ---------------- Лайк ----------------
    def _on_like(self):
        self.heart.set_liked(True)
        self.heart.bounce()
        threading.Thread(target=send_like_to_yandex_music, daemon=True).start()

    # ---------------- Трей ----------------
    def reset_position(self):
        self.move(*default_position())
        save_position(self.x(), self.y())

    def quit_app(self):
        self._top_timer.stop()
        self.worker.stop()
        self.worker.wait(2000)
        self.tray.hide()
        QApplication.quit()


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    bar = MusicBar()
    bar.show()
    app.aboutToQuit.connect(bar.worker.stop)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
