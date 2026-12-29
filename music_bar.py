# -*- coding: utf-8 -*-
"""
Music Bar — оверлей-плеер для панели задач Windows 11.

  • Управление воспроизведением через Windows SMTC (winrt, asyncio в QThread).
  • Реальный «лайк» в Яндекс Музыке: фокус на окно музыки (AttachThreadInput +
    SetForegroundWindow), клавиша F виртуальным кодом 0x46 (независимо от
    раскладки), мгновенный возврат фокуса пользователю.
  • Alt + ЛКМ — перетаскивание; Alt + ЛКМ за правый край — растягивание.
  • ПКМ по виджету и меню трея — окно настроек с живым предпросмотром.
  • Все параметры сразу пишутся в config.json рядом с .exe / скриптом.
"""

import asyncio
import ctypes
import json
import os
import sys
import threading
import time

import win32api
import win32con
import win32gui
import win32process

from PyQt6.QtCore import (
    QByteArray,
    QEasingCurve,
    QEvent,
    QPoint,
    QPropertyAnimation,
    QRectF,
    QSize,
    Qt,
    QThread,
    QTimer,
    pyqtProperty,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QColor,
    QGuiApplication,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QApplication,
    QColorDialog,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

# ------------------------------------------------------------------ winrt
WINRT_AVAILABLE = False
MediaManager = PlaybackStatus = None
Buffer = DataReader = InputStreamOptions = None

try:
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
    )
    from winrt.windows.storage.streams import Buffer, DataReader

    WINRT_AVAILABLE = True
except Exception:
    pass

try:
    from winrt.windows.storage.streams import InputStreamOptions
except Exception:
    InputStreamOptions = None

# -------------------------------------------------------------- Константы
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_PATH = os.path.join(APP_DIR, "config.json")

DEFAULT_WIDTH = 360
DEFAULT_HEIGHT = 42
DEFAULT_FONT_SIZE = 13
DEFAULT_BG_COLOR = "#202020"
DEFAULT_BG_OPACITY = 92
DEFAULT_ACCENT = "#FF3B5C"

DEFAULT_X = 175
BOTTOM_GAP = 2          # при высоте 42 даёт y = высота_экрана - 44
BORDER_RADIUS = 8
RESIZE_MARGIN = 8       # зона захвата правого края
MARQUEE_GAP = 30
VK_F = 0x46

WIDTH_RANGE = (260, 650)
HEIGHT_RANGE = (34, 56)
FONT_RANGE = (10, 16)
OPACITY_RANGE = (20, 100)

# True — сердечко переключается (как и хоткей F в Яндекс Музыке).
# False — всегда закрашивается красным при нажатии.
HEART_TOGGLES = True

DEFAULT_SETTINGS = {
    "width": DEFAULT_WIDTH,
    "height": DEFAULT_HEIGHT,
    "font_size": DEFAULT_FONT_SIZE,
    "bg_color": DEFAULT_BG_COLOR,
    "bg_opacity": DEFAULT_BG_OPACITY,
    "accent": DEFAULT_ACCENT,
}

ICONS = {
    "play": "M8 5v14l11-7z",
    "pause": "M6 5h4v14H6zM14 5h4v14h-4z",
    "prev": "M6 6h2v12H6zM18 6l-8.5 6L18 18z",
    "next": "M16 6h2v12h-2zM6 6l8.5 6L6 18z",
    "heart": "M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 "
             "7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 "
             "19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z",
}

MENU_QSS = """
QMenu {
    background-color: #2B2B2B;
    border: 1px solid rgba(255, 255, 255, 0.14);
    border-radius: 8px;
    padding: 4px;
}
QMenu::item {
    padding: 6px 26px 6px 14px;
    border-radius: 4px;
    color: #FFFFFF;
}
QMenu::item:selected { background-color: rgba(255, 255, 255, 0.12); }
QMenu::separator {
    height: 1px;
    background: rgba(255, 255, 255, 0.10);
    margin: 4px 8px;
}
"""

# --------------------------------------------------------------- WinAPI
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.SetWindowPos.restype = ctypes.c_bool
_user32.SetWindowPos.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]
_user32.AttachThreadInput.restype = ctypes.c_bool
_user32.AttachThreadInput.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_bool]
_kernel32.QueryFullProcessImageNameW.restype = ctypes.c_bool
_kernel32.QueryFullProcessImageNameW.argtypes = [
    ctypes.c_void_p, ctypes.c_uint,
    ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint),
]


# ---------------------------------------------------------------- Конфиг
def _clamp(value, lo, hi, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def _valid_color(value, default):
    try:
        color = QColor(str(value))
        if color.isValid():
            return color.name()
    except Exception:
        pass
    return default


def normalize_settings(raw):
    data = dict(DEFAULT_SETTINGS)
    if isinstance(raw, dict):
        data["width"] = _clamp(raw.get("width"), *WIDTH_RANGE, DEFAULT_WIDTH)
        data["height"] = _clamp(raw.get("height"), *HEIGHT_RANGE, DEFAULT_HEIGHT)
        data["font_size"] = _clamp(raw.get("font_size"), *FONT_RANGE, DEFAULT_FONT_SIZE)
        data["bg_opacity"] = _clamp(
            raw.get("bg_opacity"), *OPACITY_RANGE, DEFAULT_BG_OPACITY
        )
        data["bg_color"] = _valid_color(raw.get("bg_color"), DEFAULT_BG_COLOR)
        data["accent"] = _valid_color(raw.get("accent"), DEFAULT_ACCENT)
    return data


def load_config():
    raw = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as file:
            data = json.load(file)
        if isinstance(data, dict):
            raw = data
    except Exception:
        raw = {}

    settings = normalize_settings(raw)

    x = y = None
    try:
        x = int(raw.get("x"))
        y = int(raw.get("y"))
    except (TypeError, ValueError):
        x = y = None
    return settings, x, y


def save_config(settings, x, y):
    data = dict(settings)
    data["x"] = int(x)
    data["y"] = int(y)
    temp_path = CONFIG_PATH + ".tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        os.replace(temp_path, CONFIG_PATH)
        return True
    except Exception:
        try:
            os.remove(temp_path)
        except Exception:
            pass
        return False


def default_position(width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT):
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return DEFAULT_X, 0
    geometry = screen.geometry()
    x = min(DEFAULT_X, max(0, geometry.width() - width))
    y = max(0, geometry.height() - BOTTOM_GAP - height)
    return x, y


# ------------------------------------------------------------- Графика
def svg_pixmap(path_d, color="#FFFFFF", size=32):
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<path d="{path_d}" fill="{color}"/></svg>'
    )
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    return pixmap


def rounded_pixmap(pixmap, size=30, radius=5):
    scaled = pixmap.scaled(
        size, size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x = (scaled.width() - size) // 2
    y = (scaled.height() - size) // 2
    cropped = scaled.copy(x, y, size, size)

    result = QPixmap(size, size)
    result.fill(Qt.GlobalColor.transparent)
    painter = QPainter(result)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, cropped)
    painter.end()
    return result


def placeholder_cover(size=30, radius=5):
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
    painter.fillPath(path, QColor(58, 58, 58))
    font = painter.font()
    font.setFamily("Segoe UI Symbol")
    font.setPixelSize(int(size * 0.55))
    painter.setFont(font)
    painter.setPen(QColor(165, 165, 165))
    painter.drawText(QRectF(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, "♪")
    painter.end()
    return pixmap


def tray_pixmap(accent):
    size = 32
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(accent))
    painter.drawRoundedRect(QRectF(0, 0, size, size), 8, 8)
    font = painter.font()
    font.setFamily("Segoe UI Symbol")
    font.setPixelSize(20)
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor(255, 255, 255))
    painter.drawText(QRectF(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, "♪")
    painter.end()
    return pixmap


# ------------------------------------------- Лайк в Яндекс Музыке (WinAPI)
MUSIC_TITLE_MARKERS = ("яндекс музыка", "yandex music", "music.yandex")
MUSIC_PROCESSES = {
    "яндекс музыка.exe",
    "yandex музыка.exe",
    "yandex music.exe",
    "yandexmusic.exe",
}
BROWSER_PROCESSES = {"browser.exe"}


def _process_name(hwnd):
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if not pid:
            return ""
        handle = win32api.OpenProcess(
            win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return ""
        try:
            buffer = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_uint(len(buffer))
            ok = _kernel32.QueryFullProcessImageNameW(
                ctypes.c_void_p(int(handle)), 0, buffer, ctypes.byref(size)
            )
            if not ok:
                return ""
            return os.path.basename(buffer.value).lower()
        finally:
            win32api.CloseHandle(handle)
    except Exception:
        return ""


def find_music_window():
    """Ищет окно Яндекс Музыки: по заголовку либо по имени процесса."""
    candidates = []

    def _callback(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return
            title = win32gui.GetWindowText(hwnd) or ""
            low = title.lower()

            score = 0
            if any(marker in low for marker in MUSIC_TITLE_MARKERS):
                score = 3
            else:
                process = _process_name(hwnd)
                if process in MUSIC_PROCESSES:
                    score = 2
                elif process in BROWSER_PROCESSES and (
                    "музык" in low or "music" in low
                ):
                    score = 1

            if score:
                if not win32gui.IsIconic(hwnd):
                    score += 1
                candidates.append((score, hwnd))
        except Exception:
            pass

    try:
        win32gui.EnumWindows(_callback, None)
    except Exception:
        return None

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _attach(thread_a, thread_b):
    if not thread_a or not thread_b or thread_a == thread_b:
        return False
    try:
        return bool(_user32.AttachThreadInput(thread_a, thread_b, True))
    except Exception:
        return False


def _detach(thread_a, thread_b):
    if not thread_a or not thread_b or thread_a == thread_b:
        return
    try:
        _user32.AttachThreadInput(thread_a, thread_b, False)
    except Exception:
        pass


def focus_window(hwnd):
    """AttachThreadInput + SetForegroundWindow. True — окно реально в фокусе."""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return False

    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    except Exception:
        pass

    try:
        current_thread = win32api.GetCurrentThreadId()
        target_thread = win32process.GetWindowThreadProcessId(hwnd)[0]
    except Exception:
        return False

    try:
        foreground = win32gui.GetForegroundWindow()
        foreground_thread = (
            win32process.GetWindowThreadProcessId(foreground)[0] if foreground else 0
        )
    except Exception:
        foreground_thread = 0

    attached = []
    for thread_id in (foreground_thread, target_thread):
        if _attach(current_thread, thread_id):
            attached.append(thread_id)

    try:
        for _ in range(4):
            try:
                win32gui.BringWindowToTop(hwnd)
            except Exception:
                pass
            try:
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                pass
            try:
                if win32gui.GetForegroundWindow() == hwnd:
                    return True
            except Exception:
                pass
            time.sleep(0.02)
        return False
    finally:
        for thread_id in reversed(attached):
            _detach(current_thread, thread_id)


def send_like_to_yandex_music():
    """Возвращает (успех, сообщение). Клавиша F уходит виртуальным кодом."""
    target = find_music_window()
    if not target:
        return False, "Окно Яндекс Музыки не найдено"

    try:
        previous = win32gui.GetForegroundWindow()
    except Exception:
        previous = 0

    try:
        was_iconic = bool(win32gui.IsIconic(target))
    except Exception:
        was_iconic = False

    if not focus_window(target):
        return False, "Не удалось передать фокус окну Яндекс Музыки"

    try:
        time.sleep(0.08)                      # ждём 80 мс после фокуса
        if win32gui.GetForegroundWindow() != target:
            return False, "Окно Яндекс Музыки не удержало фокус"

        win32api.keybd_event(VK_F, 0, 0, 0)   # F — независимо от раскладки
        time.sleep(0.015)
        win32api.keybd_event(VK_F, 0, win32con.KEYEVENTF_KEYUP, 0)
    except Exception as error:
        return False, f"Не удалось отправить клавишу: {error}"
    finally:
        time.sleep(0.05)                      # ждём 50 мс и возвращаем фокус
        if previous and previous != target and win32gui.IsWindow(previous):
            focus_window(previous)
        if was_iconic and win32gui.IsWindow(target):
            try:
                win32gui.ShowWindow(target, win32con.SW_MINIMIZE)
            except Exception:
                pass

    return True, "Лайк отправлен"


# ------------------------------------------------------ SMTC (asyncio)
class MediaWorker(QThread):
    update = pyqtSignal(dict)

    def __init__(self):
        super().__init__()
        self._loop = None
        self._task = None
        self._session = None
        self._last_key = object()
        self._stopped = threading.Event()

    def run(self):
        if not WINRT_AVAILABLE:
            self.update.emit({"status": "none"})
            return

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._task = loop.create_task(self._main())
        try:
            loop.run_until_complete(self._task)
        except (asyncio.CancelledError, Exception):
            pass
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass
            self._loop = None

    def stop(self):
        self._stopped.set()
        loop, task = self._loop, self._task
        if loop is not None and task is not None:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass

    async def _main(self):
        manager = None
        while manager is None and not self._stopped.is_set():
            try:
                manager = await MediaManager.request_async()
            except Exception:
                await asyncio.sleep(2.0)

        while not self._stopped.is_set():
            try:
                await self._poll(manager)
            except Exception:
                self._emit({"status": "none"}, ("none",))
            await asyncio.sleep(1.0)

    async def _poll(self, manager):
        try:
            session = manager.get_current_session()
        except Exception:
            session = None
        self._session = session

        if session is None:
            self._emit({"status": "none"}, ("none",))
            return

        try:
            props = await session.try_get_media_properties_async()
            info = session.get_playback_info()
            playing = info.playback_status == PlaybackStatus.PLAYING
            title = props.title or ""
            artist = props.artist or ""
            app_id = getattr(session, "source_app_user_model_id", "") or ""
        except Exception:
            self._emit({"status": "none"}, ("none",))
            return

        key = (app_id, title, artist, bool(playing))
        if key == self._last_key:
            return

        thumbnail = await self._read_thumbnail(props)
        self._emit(
            {
                "status": "playing" if playing else "paused",
                "title": title,
                "artist": artist,
                "thumb": thumbnail,
            },
            key,
        )

    def _emit(self, data, key):
        if key == self._last_key:
            return
        self._last_key = key
        self.update.emit(data)

    @staticmethod
    async def _read_thumbnail(props):
        try:
            reference = getattr(props, "thumbnail", None)
            if reference is None:
                return None
            stream = await reference.open_read_async()
            size = int(stream.size)
            if size <= 0 or size > 8_000_000:
                return None

            try:  # вариант 1: чтение в WinRT Buffer
                buffer = Buffer(size)
                options = (
                    InputStreamOptions.NONE if InputStreamOptions is not None else 0
                )
                await stream.read_async(buffer, size, options)
                reader = DataReader.from_buffer(buffer)
                length = int(buffer.length)
                if length > 0:
                    data = bytearray(length)
                    result = reader.read_bytes(data)
                    if isinstance(result, (bytes, bytearray)) and len(result):
                        return bytes(result)
                    return bytes(data)
            except Exception:
                pass

            reader = DataReader(stream)  # вариант 2: DataReader из потока
            loaded = await reader.load_async(size)
            if loaded <= 0:
                return None
            data = bytearray(loaded)
            result = reader.read_bytes(data)
            if isinstance(result, (bytes, bytearray)) and len(result):
                return bytes(result)
            return bytes(data)
        except Exception:
            return None

    def _send(self, method_name):
        loop = self._loop
        if loop is None or self._stopped.is_set():
            return

        async def runner():
            session = self._session
            if session is None:
                return
            try:
                await getattr(session, method_name)()
            except Exception:
                pass

        try:
            asyncio.run_coroutine_threadsafe(runner(), loop)
        except RuntimeError:
            pass

    def previous(self):
        self._send("try_skip_previous_async")

    def play_pause(self):
        self._send("try_toggle_play_pause_async")

    def next(self):
        self._send("try_skip_next_async")


# ------------------------------------------------------ Бегущая строка
class MarqueeLabel(QWidget):
    def __init__(self, color, font_px=12, bold=False, parent=None):
        super().__init__(parent)
        self._text = ""
        self._color = QColor(color)
        self._offset = 0
        self._pause = 0
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self.set_font_px(font_px, bold)

    def set_font_px(self, px, bold=False):
        font = self.font()
        font.setFamily("Segoe UI")
        font.setPixelSize(int(px))
        font.setBold(bool(bold))
        self.setFont(font)
        self._offset = 0
        self._pause = 20
        self._sync_timer()
        self.update()

    def set_color(self, color):
        self._color = QColor(color)
        self.update()

    def setText(self, text):
        text = text or ""
        if text == self._text:
            return
        self._text = text
        self._offset = 0
        self._pause = 20
        self._sync_timer()
        self.update()

    def _needs_scroll(self):
        if not self._text:
            return False
        return self.fontMetrics().horizontalAdvance(self._text) > self.width()

    def _sync_timer(self):
        if self._needs_scroll():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._offset = 0
        self._sync_timer()

    def _tick(self):
        if self._pause > 0:
            self._pause -= 1
            return
        self._offset += 1
        if self._offset > self.fontMetrics().horizontalAdvance(self._text) + MARQUEE_GAP:
            self._offset = 0
            self._pause = 15
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setFont(self.font())
        painter.setPen(self._color)
        metrics = self.fontMetrics()
        baseline = (self.height() + metrics.ascent() - metrics.descent()) // 2

        if self._needs_scroll():
            painter.setClipRect(self.rect())
            width = metrics.horizontalAdvance(self._text)
            painter.drawText(-self._offset, baseline, self._text)
            painter.drawText(-self._offset + width + MARQUEE_GAP, baseline, self._text)
        else:
            painter.drawText(0, baseline, self._text)
        painter.end()


# ------------------------------------------------------ Кнопка «сердечко»
class HeartButton(QPushButton):
    def __init__(self, accent, parent=None):
        super().__init__(parent)
        self.setFixedSize(28, 28)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._liked = False
        self._scale = 1.0
        self._anim = None
        self._accent = QColor(accent)
        self._pix_white = svg_pixmap(ICONS["heart"], "#FFFFFF")
        self._pix_accent = svg_pixmap(ICONS["heart"], self._accent.name())

    def is_liked(self):
        return self._liked

    def set_liked(self, liked):
        self._liked = bool(liked)
        self.update()

    def set_accent(self, color):
        self._accent = QColor(color)
        self._pix_accent = svg_pixmap(ICONS["heart"], self._accent.name())
        self.update()

    def get_scale(self):
        return self._scale

    def set_scale(self, value):
        self._scale = float(value)
        self.update()

    iconScale = pyqtProperty(float, get_scale, set_scale)

    def bounce(self):
        animation = QPropertyAnimation(self, b"iconScale", self)
        animation.setDuration(380)
        animation.setKeyValueAt(0.0, 1.0)
        animation.setKeyValueAt(0.35, 1.45)
        animation.setKeyValueAt(1.0, 1.0)
        animation.setEasingCurve(QEasingCurve.Type.OutBack)
        self._anim = animation
        animation.start()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        if not self.isEnabled():
            painter.setOpacity(0.35)
        elif self.underMouse():
            hover = QColor(self._accent)
            hover.setAlpha(60)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(hover)
            painter.drawRoundedRect(QRectF(self.rect()), 5, 5)

        pixmap = self._pix_accent if self._liked else self._pix_white
        size = max(1, int(round(16 * self._scale)))
        painter.drawPixmap(
            (self.width() - size) // 2,
            (self.height() - size) // 2,
            size, size, pixmap,
        )
        painter.end()


# -------------------------------------------------------- Окно настроек
class SettingsDialog(QDialog):
    def __init__(self, bar):
        super().__init__(None)
        self._bar = bar
        self._updating = False
        self._sliders = []
        self.setWindowTitle("Настройки — Music Bar")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setMinimumWidth(440)
        self._build()
        self.sync_from_config()

    def _build(self):
        grid = QGridLayout(self)
        grid.setContentsMargins(18, 16, 18, 16)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)

        title = QLabel("Параметры виджета")
        title.setStyleSheet("font-size: 15px; font-weight: 600; color: #FFFFFF;")
        grid.addWidget(title, 0, 0, 1, 3)

        hint = QLabel("Изменения применяются мгновенно и сразу сохраняются в config.json")
        hint.setStyleSheet("color: #9A9A9A; font-size: 11px;")
        grid.addWidget(hint, 1, 0, 1, 3)

        row = 2
        self.width_slider = self._add_slider(grid, row, "Ширина виджета", WIDTH_RANGE, "px")
        row += 1
        self.height_slider = self._add_slider(grid, row, "Высота виджета", HEIGHT_RANGE, "px")
        row += 1
        self.font_slider = self._add_slider(grid, row, "Размер шрифта трека", FONT_RANGE, "px")
        row += 1

        grid.addWidget(QLabel("Цвет фона"), row, 0)
        self.bg_button = QPushButton()
        self.bg_button.setFixedHeight(30)
        self.bg_button.clicked.connect(lambda: self._pick_color("bg_color"))
        grid.addWidget(self.bg_button, row, 1, 1, 2)
        row += 1

        self.opacity_slider = self._add_slider(
            grid, row, "Прозрачность фона", OPACITY_RANGE, "%"
        )
        row += 1

        grid.addWidget(QLabel("Акцентный цвет"), row, 0)
        self.accent_button = QPushButton()
        self.accent_button.setFixedHeight(30)
        self.accent_button.clicked.connect(lambda: self._pick_color("accent"))
        grid.addWidget(self.accent_button, row, 1, 1, 2)
        row += 1

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        reset_button = QPushButton("Сбросить настройки")
        reset_button.clicked.connect(self._reset)
        close_button = QPushButton("Закрыть")
        close_button.clicked.connect(self.close)
        buttons.addWidget(reset_button)
        buttons.addWidget(close_button)
        grid.addLayout(buttons, row, 0, 1, 3)

        grid.setColumnStretch(1, 1)

    def _add_slider(self, grid, row, text, bounds, suffix):
        label = QLabel(text)
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(bounds[0], bounds[1])
        slider.setSingleStep(1)
        slider.setPageStep(5)
        value_label = QLabel()
        value_label.setMinimumWidth(56)
        value_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        grid.addWidget(label, row, 0)
        grid.addWidget(slider, row, 1)
        grid.addWidget(value_label, row, 2)
        slider.valueChanged.connect(self._on_change)
        self._sliders.append((slider, value_label, suffix))
        return slider

    def _update_labels(self):
        for slider, label, suffix in self._sliders:
            label.setText(f"{slider.value()} {suffix}")

    def _set_swatch(self, button, hex_color):
        color = QColor(hex_color)
        text_color = "#000000" if color.lightness() > 140 else "#FFFFFF"
        button.setText(color.name().upper())
        button.setStyleSheet(
            f"QPushButton {{ background-color: {color.name()}; color: {text_color};"
            f" border: 1px solid rgba(255, 255, 255, 0.25); border-radius: 6px;"
            f" padding: 4px 10px; }}"
            f"QPushButton:hover {{ border: 1px solid rgba(255, 255, 255, 0.65); }}"
        )

    def _apply_style(self):
        accent = self._bar.settings["accent"]
        self.setStyleSheet(
            f"""
            QDialog {{ background-color: #202020; }}
            QLabel {{ color: #FFFFFF; font-size: 12px; }}
            QSlider::groove:horizontal {{
                height: 4px; background: #3C3C3C; border-radius: 2px;
            }}
            QSlider::sub-page:horizontal {{
                background: {accent}; border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                width: 16px; height: 16px; margin: -6px 0;
                border-radius: 8px; background: #FFFFFF;
            }}
            QPushButton {{
                background-color: #2D2D2D; color: #FFFFFF;
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 6px; padding: 6px 14px;
            }}
            QPushButton:hover {{ background-color: #383838; }}
            QPushButton:pressed {{ background-color: #454545; }}
            """
        )

    def sync_from_config(self):
        settings = self._bar.settings
        self._updating = True
        try:
            self.width_slider.setValue(int(settings["width"]))
            self.height_slider.setValue(int(settings["height"]))
            self.font_slider.setValue(int(settings["font_size"]))
            self.opacity_slider.setValue(int(settings["bg_opacity"]))
            self._set_swatch(self.bg_button, settings["bg_color"])
            self._set_swatch(self.accent_button, settings["accent"])
            self._update_labels()
            self._apply_style()
        finally:
            self._updating = False

    def _on_change(self):
        if self._updating:
            return
        self._update_labels()
        self._bar.apply_settings(
            {
                "width": self.width_slider.value(),
                "height": self.height_slider.value(),
                "font_size": self.font_slider.value(),
                "bg_opacity": self.opacity_slider.value(),
            }
        )

    def _pick_color(self, key):
        current = QColor(self._bar.settings[key])
        chosen = QColorDialog.getColor(current, self, "Выбор цвета")
        if chosen.isValid():
            self._bar.apply_settings({key: chosen.name()})

    def _reset(self):
        self._bar.apply_settings(dict(DEFAULT_SETTINGS))


# ------------------------------------------------------------ Главное окно
class MusicBar(QWidget):
    like_failed = pyqtSignal(str)

    def __init__(self):
        super().__init__()

        self.settings, start_x, start_y = load_config()

        self._drag_offset = None
        self._resizing = False
        self._resize_start_x = 0
        self._resize_start_w = 0
        self._cursor_shape = Qt.CursorShape.ArrowCursor
        self._playing = None
        self._track_key = None
        self._settings_dialog = None
        self._tray_menu = None
        self._closing = False
        self._bg_color = QColor(DEFAULT_BG_COLOR)
        self._accent = QColor(self.settings["accent"])

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.setWindowTitle("Music Bar")

        self.worker = MediaWorker()
        self.tray = None

        self._build_ui()
        self._build_tray()
        self._apply_visual_settings()

        if self._is_position_valid(start_x, start_y):
            self.move(start_x, start_y)
        else:
            self.move(*default_position(self.width(), self.height()))

        self._on_media_update({"status": "none"})

        QApplication.instance().installEventFilter(self)

        self._top_timer = QTimer(self)
        self._top_timer.timeout.connect(self._enforce_topmost)
        self._top_timer.start(400)

        self.like_failed.connect(self._on_like_failed)
        self.worker.update.connect(self._on_media_update)
        self.worker.start()

        if not WINRT_AVAILABLE:
            QTimer.singleShot(
                1500,
                lambda: self.tray.showMessage(
                    "Music Bar",
                    "Не установлены пакеты winrt-Windows.* — трек не определяется",
                    QSystemTrayIcon.MessageIcon.Warning,
                    6000,
                ),
            )

    # ------------------------------------------------------------- UI
    def _build_ui(self):
        self.root = QHBoxLayout(self)
        self.root.setContentsMargins(6, 5, 6, 5)
        self.root.setSpacing(6)

        self.cover = QLabel()
        self.cover.setFixedSize(30, 30)
        self.cover.setPixmap(placeholder_cover())
        self.cover.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self.title_label = MarqueeLabel(QColor("#FFFFFF"), DEFAULT_FONT_SIZE, True)
        self.artist_label = MarqueeLabel(QColor("#C0C0C0"), 10, False)

        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(0)
        text_box.addWidget(self.title_label)
        text_box.addWidget(self.artist_label)

        self.root.addWidget(self.cover, 0, Qt.AlignmentFlag.AlignVCenter)
        self.root.addLayout(text_box, 1)

        self.btn_prev = self._make_button("prev")
        self.btn_play = self._make_button("play")
        self.btn_next = self._make_button("next")
        self.heart = HeartButton(self._accent)

        self.btn_prev.clicked.connect(lambda: self.worker.previous())
        self.btn_play.clicked.connect(lambda: self.worker.play_pause())
        self.btn_next.clicked.connect(lambda: self.worker.next())
        self.heart.clicked.connect(self._on_like)

        for button in (self.btn_prev, self.btn_play, self.btn_next, self.heart):
            button.setEnabled(False)
            self.root.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)

    def _make_button(self, icon_key):
        button = QPushButton()
        button.setFixedSize(28, 28)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setIconSize(QSize(16, 16))
        button.setIcon(QIcon(svg_pixmap(ICONS[icon_key])))
        return button

    def _build_tray(self):
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(QIcon(tray_pixmap(self._accent)))
        self.tray.setToolTip("Music Bar")

        menu = QMenu()
        menu.setStyleSheet(MENU_QSS)
        action_settings = menu.addAction("Настройки")
        action_settings.triggered.connect(lambda _=False: self.open_settings())
        action_reset = menu.addAction("Сбросить позицию")
        action_reset.triggered.connect(lambda _=False: self.reset_position())
        menu.addSeparator()
        action_quit = menu.addAction("Выход")
        action_quit.triggered.connect(lambda _=False: self.quit_app())

        self._tray_menu = menu
        self.tray.setContextMenu(menu)
        self.tray.show()

    # ------------------------------------------------------- Внешний вид
    def _button_qss(self):
        accent = self._accent
        return f"""
            QPushButton {{
                background-color: transparent;
                border: none;
                border-radius: 5px;
            }}
            QPushButton:hover {{
                background-color: rgba({accent.red()}, {accent.green()}, {accent.blue()}, 46);
            }}
            QPushButton:pressed {{
                background-color: rgba({accent.red()}, {accent.green()}, {accent.blue()}, 92);
            }}
        """

    def _apply_visual_settings(self, old_height=None):
        settings = self.settings
        width = int(settings["width"])
        height = int(settings["height"])

        title_px = int(settings["font_size"])
        artist_px = max(8, title_px - 3)
        self.title_label.set_font_px(title_px, bold=True)
        self.artist_label.set_font_px(artist_px, bold=False)
        self.title_label.setFixedHeight(title_px + 4)
        self.artist_label.setFixedHeight(artist_px + 3)

        content_height = max(30, title_px + 4 + artist_px + 3)
        vertical = max(1, (height - content_height) // 2)
        self.root.setContentsMargins(6, vertical, 6, vertical)

        if (width, height) != (self.width(), self.height()):
            new_y = self.y()
            if old_height is not None and int(old_height) != height:
                new_y = self.y() + int(old_height) - height   # держим нижний край
            self.setFixedSize(width, height)
            self.move(self.x(), new_y)

        background = QColor(settings["bg_color"])
        background.setAlpha(int(round(int(settings["bg_opacity"]) / 100 * 255)))
        self._bg_color = background
        self._accent = QColor(settings["accent"])
        self.heart.set_accent(self._accent)

        stylesheet = self._button_qss()
        for button in (self.btn_prev, self.btn_play, self.btn_next):
            button.setStyleSheet(stylesheet)

        if self.tray is not None:
            self.tray.setIcon(QIcon(tray_pixmap(self._accent)))
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, BORDER_RADIUS, BORDER_RADIUS)
        painter.fillPath(path, self._bg_color)
        painter.setPen(QPen(QColor(255, 255, 255, 20), 1))
        painter.drawPath(path)
        painter.end()

    def apply_settings(self, values, save=True):
        old_height = self.settings.get("height", DEFAULT_HEIGHT)
        merged = dict(self.settings)
        merged.update(values or {})
        self.settings = normalize_settings(merged)
        self._apply_visual_settings(old_height)
        if save:
            self.save_config()
        if self._settings_dialog is not None:
            self._settings_dialog.sync_from_config()

    # ------------------------------------------------------- Позиция
    @staticmethod
    def _is_position_valid(x, y):
        if x is None or y is None:
            return False
        point = QPoint(int(x) + 5, int(y) + 5)
        return any(
            screen.geometry().contains(point)
            for screen in QGuiApplication.screens()
        )

    def _is_on_screen(self):
        center = self.geometry().center()
        return any(
            screen.geometry().contains(center)
            for screen in QGuiApplication.screens()
        )

    def save_config(self):
        return save_config(self.settings, self.x(), self.y())

    def reset_position(self):
        self.move(*default_position(self.width(), self.height()))
        self.save_config()

    def _enforce_topmost(self):
        if not self.isVisible():
            return
        if not self._is_on_screen():
            self.move(*default_position(self.width(), self.height()))
            self.save_config()
        self.raise_()
        try:
            _user32.SetWindowPos(
                ctypes.c_void_p(int(self.winId())),
                ctypes.c_void_p(-1),          # HWND_TOPMOST
                0, 0, 0, 0,
                win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE,
            )
        except Exception:
            pass

    # ------------------------------------------- Alt-перетаскивание
    def eventFilter(self, obj, event):
        if not isinstance(obj, QWidget):
            return False
        if obj is not self and not self.isAncestorOf(obj):
            return False

        event_type = event.type()
        if event_type == QEvent.Type.MouseButtonPress:
            if self._begin_drag(event):
                return True
        elif event_type == QEvent.Type.MouseMove:
            if self._drag_offset is not None:
                self._update_drag(event)
                return True
            self._update_resize_cursor(event)
        elif event_type == QEvent.Type.MouseButtonRelease:
            if self._drag_offset is not None and (
                event.button() == Qt.MouseButton.LeftButton
            ):
                self._end_drag()
                return True
        elif event_type == QEvent.Type.ContextMenu:
            self._show_context_menu(event.globalPos())
            return True
        return False

    def _begin_drag(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        if not (
            QGuiApplication.keyboardModifiers() & Qt.KeyboardModifier.AltModifier
        ):
            return False

        global_pos = event.globalPosition().toPoint()
        local_pos = self.mapFromGlobal(global_pos)

        self._drag_offset = global_pos - self.frameGeometry().topLeft()
        self._resizing = local_pos.x() >= self.width() - RESIZE_MARGIN
        self._resize_start_x = global_pos.x()
        self._resize_start_w = self.width()
        try:
            self.grabMouse()
        except Exception:
            pass
        return True

    def _update_drag(self, event):
        global_pos = event.globalPosition().toPoint()
        if self._resizing:
            new_width = self._resize_start_w + (global_pos.x() - self._resize_start_x)
            new_width = max(WIDTH_RANGE[0], min(WIDTH_RANGE[1], new_width))
            if new_width != self.width():
                self.apply_settings({"width": new_width}, save=False)
        else:
            self.move(global_pos - self._drag_offset)

    def _end_drag(self):
        self._drag_offset = None
        self._resizing = False
        try:
            self.releaseMouse()
        except Exception:
            pass
        self.save_config()

    def _update_resize_cursor(self, event):
        if event.buttons() != Qt.MouseButton.NoButton:
            return
        alt = bool(
            QGuiApplication.keyboardModifiers() & Qt.KeyboardModifier.AltModifier
        )
        near_edge = alt and (
            self.mapFromGlobal(event.globalPosition().toPoint()).x()
            >= self.width() - RESIZE_MARGIN
        )
        shape = (
            Qt.CursorShape.SizeHorCursor if near_edge else Qt.CursorShape.ArrowCursor
        )
        if shape != self._cursor_shape:
            self._cursor_shape = shape
            self.setCursor(shape)

    # ------------------------------------------------- Контекстное меню
    def _show_context_menu(self, global_pos):
        menu = QMenu()
        menu.setStyleSheet(MENU_QSS)
        action_settings = menu.addAction("Настройки")
        action_reset = menu.addAction("Сбросить позицию")
        menu.addSeparator()
        action_quit = menu.addAction("Выход")

        self._top_timer.stop()
        try:
            chosen = menu.exec(global_pos)
        finally:
            self._top_timer.start(400)
        menu.deleteLater()

        if chosen is None:
            return
        if chosen is action_settings:
            self.open_settings()
        elif chosen is action_reset:
            self.reset_position()
        elif chosen is action_quit:
            self.quit_app()

    def open_settings(self):
        if self._settings_dialog is None:
            self._settings_dialog = SettingsDialog(self)
        self._settings_dialog.sync_from_config()
        self._settings_dialog.show()
        self._settings_dialog.raise_()
        self._settings_dialog.activateWindow()

    # ------------------------------------------------------ SMTC → GUI
    def _on_media_update(self, data):
        if not isinstance(data, dict) or data.get("status") == "none":
            self._track_key = None
            self.title_label.setText("Нет активного трека")
            self.title_label.set_color(QColor(255, 255, 255, 110))
            self.artist_label.setText("")
            self.cover.setPixmap(placeholder_cover())
            self._set_play_icon(False)
            self.heart.set_liked(False)
            for button in (self.btn_prev, self.btn_play, self.btn_next, self.heart):
                button.setEnabled(False)
            return

        for button in (self.btn_prev, self.btn_play, self.btn_next, self.heart):
            button.setEnabled(True)

        title = data.get("title") or "Неизвестный трек"
        artist = data.get("artist") or ""
        track_key = (title, artist)
        if track_key != self._track_key:
            self._track_key = track_key
            self.heart.set_liked(False)

        self.title_label.set_color(QColor("#FFFFFF"))
        self.title_label.setText(title)
        self.artist_label.setText(artist)

        thumbnail = data.get("thumb")
        pixmap = QPixmap()
        if thumbnail and pixmap.loadFromData(thumbnail):
            self.cover.setPixmap(rounded_pixmap(pixmap))
        else:
            self.cover.setPixmap(placeholder_cover())

        self._set_play_icon(data.get("status") == "playing")

    def _set_play_icon(self, playing):
        if playing == self._playing:
            return
        self._playing = playing
        self.btn_play.setIcon(QIcon(svg_pixmap(ICONS["pause" if playing else "play"])))

    # ------------------------------------------------------------ Лайк
    def _on_like(self):
        new_state = not self.heart.is_liked() if HEART_TOGGLES else True
        self.heart.set_liked(new_state)
        self.heart.bounce()
        threading.Thread(target=self._like_thread, daemon=True).start()

    def _like_thread(self):
        ok, message = send_like_to_yandex_music()
        if not ok:
            self.like_failed.emit(message)

    def _on_like_failed(self, message):
        if HEART_TOGGLES:
            self.heart.set_liked(not self.heart.is_liked())
        else:
            self.heart.set_liked(False)
        self.tray.showMessage(
            "Music Bar", message, QSystemTrayIcon.MessageIcon.Warning, 3500
        )

    # ------------------------------------------------------------ Выход
    def quit_app(self):
        if self._closing:
            return
        self._closing = True
        self._top_timer.stop()

        application = QApplication.instance()
        if application is not None:
            try:
                application.removeEventFilter(self)
            except Exception:
                pass

        self.worker.stop()
        self.worker.wait(3000)

        try:
            self.tray.hide()
        except Exception:
            pass
        QApplication.quit()

    def closeEvent(self, event):
        event.accept()
        self.quit_app()


def main():
    if sys.platform != "win32":
        print("Music Bar работает только в Windows 10/11.")
        return

    application = QApplication(sys.argv)
    application.setApplicationName("Music Bar")
    application.setQuitOnLastWindowClosed(False)
    application.setWindowIcon(QIcon(tray_pixmap(QColor(DEFAULT_ACCENT))))

    bar = MusicBar()
    bar.show()
    sys.exit(application.exec())


if __name__ == "__main__":
    main()
