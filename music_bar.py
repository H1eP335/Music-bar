# -*- coding: utf-8 -*-
"""
Music Bar — мини-плеер поверх панели задач Windows 11.

  * Трек, обложка, таймлайн и управление: Windows SMTC.
  * Лайки: API Яндекс Музыки (библиотека yandex-music).
  * Настройки: %APPDATA%/MusicBar/config.json
  * Alt + ЛКМ: перетащить; Alt + ЛКМ за правый край: растянуть.
"""

import asyncio
import ctypes
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
from collections import namedtuple
from ctypes import wintypes
from datetime import datetime, timezone

# В windowed-сборке PyInstaller stdout/stderr отсутствуют
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

import win32api
import win32con
import win32gui
import win32process

from PyQt6.QtCore import (
    QByteArray, QEasingCurve, QEvent, QObject, QParallelAnimationGroup, QPoint,
    QPropertyAnimation, QRectF, QSize, Qt, QThread, QTimer, QUrl,
    pyqtProperty, pyqtSignal,
)
from PyQt6.QtGui import (
    QColor, QCursor, QDesktopServices, QGuiApplication, QIcon, QPainter,
    QPainterPath, QPen, QPixmap,
)
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QColorDialog, QDialog, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QSizePolicy, QSlider,
    QSystemTrayIcon, QVBoxLayout, QWidget,
)

try:
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
    )
    from winrt.windows.storage.streams import Buffer, DataReader, InputStreamOptions
    WINRT_AVAILABLE = True
except Exception:
    WINRT_AVAILABLE = False

# ================================================================ Константы
APP_DATA_DIR = os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~")), "MusicBar"
)
CONFIG_PATH = os.path.join(APP_DATA_DIR, "config.json")
# Конфиг прошлой версии (рядом с exe/скриптом) — для однократного переноса
LEGACY_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(
        sys.executable if getattr(sys, "frozen", False) else __file__
    )),
    "config.json",
)

DEFAULT_SETTINGS = {
    "width": 360,
    "height": 42,
    "font_size": 13,
    "bg_color": "#202020",
    "bg_opacity": 92,
    "accent": "#FF3B5C",
    "locked": True,
    "ym_token": "",
}
LIMITS = {
    "width": (260, 650),
    "height": (34, 56),
    "font_size": (10, 16),
    "bg_opacity": (20, 100),
}

DEFAULT_X = 175
BOTTOM_GAP = 2
RESIZE_MARGIN = 8
MARQUEE_GAP = 30
CARD_WIDTH = 320
CARD_TEXT_WIDTH = CARD_WIDTH - 14 * 2 - 96 - 12
CARD_GAP = 8
CARD_SLIDE_OFFSET = 18
CARD_ANIM_MS = 180
COVER_FADE_MS = 200
TICKS_PER_SECOND = 10_000_000
APP_VERSION = "1.2.1"

TOKEN_HELP_URL = "https://github.com/MarshalX/yandex-music-api/discussions/513"

Track = namedtuple("Track", "title artist duration")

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
QMenu { background: #2B2B2B; border: 1px solid #454545; padding: 4px; }
QMenu::item { color: #FFFFFF; padding: 6px 26px 6px 14px; border-radius: 4px; }
QMenu::item:selected { background: #404040; }
QMenu::separator { height: 1px; background: #454545; margin: 4px 8px; }
"""


# ================================================================== Конфиг
def clean_token(value):
    """Принимает токен, 'OAuth <токен>' или ссылку с access_token=."""
    text = str(value or "").strip().strip("\"'")
    match = re.search(r"access_token=([^&\s]+)", text)
    if match:
        return match.group(1)
    if text.lower().startswith("oauth "):
        text = text[6:].strip()
    return text


def normalize_settings(raw):
    data = dict(DEFAULT_SETTINGS)
    for name, (low, high) in LIMITS.items():
        try:
            data[name] = max(low, min(high, int(raw.get(name, data[name]))))
        except (TypeError, ValueError):
            pass
    for name in ("bg_color", "accent"):
        color = QColor(str(raw.get(name, data[name])))
        if color.isValid():
            data[name] = color.name()
    locked = raw.get("locked", data["locked"])
    if isinstance(locked, str):
        locked = locked.strip().lower() in ("1", "true", "yes", "on")
    data["locked"] = bool(locked)
    data["ym_token"] = clean_token(raw.get("ym_token", ""))
    return data


def load_config():
    path = CONFIG_PATH if os.path.exists(CONFIG_PATH) else LEGACY_CONFIG_PATH
    try:
        with open(path, "r", encoding="utf-8") as file:
            raw = json.load(file)
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    try:
        position = (int(raw["x"]), int(raw["y"]))
    except (KeyError, TypeError, ValueError):
        position = None
    return normalize_settings(raw), position


def save_config(settings, position):
    data = dict(settings)
    if position:
        data["x"], data["y"] = position
    try:
        os.makedirs(APP_DATA_DIR, exist_ok=True)
        temp_path = CONFIG_PATH + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        os.replace(temp_path, CONFIG_PATH)
    except OSError:
        pass


def default_position(width, height):
    area = QGuiApplication.primaryScreen().geometry()
    x = area.x() + min(DEFAULT_X, max(0, area.width() - width))
    y = area.y() + area.height() - BOTTOM_GAP - height
    return x, y


def format_time(seconds):
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def to_seconds(value):
    """TimeSpan из winrt: timedelta или число 100-нс тиков."""
    if hasattr(value, "total_seconds"):
        return value.total_seconds()
    return getattr(value, "duration", value) / TICKS_PER_SECOND


# ================================================================= Графика
def svg_pixmap(path_data, color="#FFFFFF", size=32, opacity=1.0, outline=False):
    if outline:
        style = (
            f'fill="none" stroke="{color}" stroke-width="1.8" '
            f'stroke-opacity="{opacity}" stroke-linejoin="round" '
            'stroke-linecap="round"'
        )
    else:
        alpha = f' fill-opacity="{opacity}"' if opacity < 1.0 else ""
        style = f'fill="{color}"{alpha}'
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<path d="{path_data}" {style}/></svg>'
    )
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    return pixmap


def cover_pixmap(data, size, radius, ratio=1.0):
    """Скруглённая обложка или заглушка с нотой (с учётом DPI)."""
    pixels = max(1, round(size * ratio))
    result = QPixmap(pixels, pixels)
    result.fill(Qt.GlobalColor.transparent)
    painter = QPainter(result)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, pixels, pixels), radius * ratio, radius * ratio)
    painter.setClipPath(path)

    source = QPixmap()
    if data and source.loadFromData(data):
        scaled = source.scaled(
            pixels, pixels,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        painter.drawPixmap(
            (pixels - scaled.width()) // 2, (pixels - scaled.height()) // 2, scaled
        )
    else:
        painter.fillRect(result.rect(), QColor(58, 58, 58))
        font = painter.font()
        font.setFamily("Segoe UI Symbol")
        font.setPixelSize(max(1, pixels // 2))
        painter.setFont(font)
        painter.setPen(QColor(165, 165, 165))
        painter.drawText(result.rect(), Qt.AlignmentFlag.AlignCenter, "♪")
    painter.end()
    result.setDevicePixelRatio(ratio)
    return result


def tray_pixmap(accent):
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(accent))
    painter.drawRoundedRect(QRectF(0, 0, 32, 32), 8, 8)
    font = painter.font()
    font.setPixelSize(21)
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor("#FFFFFF"))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "♪")
    painter.end()
    return pixmap


def slider_qss(accent):
    return (
        "QSlider::groove:horizontal { height: 4px; background: #454545;"
        " border-radius: 2px; }"
        f"QSlider::sub-page:horizontal {{ background: {accent}; border-radius: 2px; }}"
        "QSlider::handle:horizontal { width: 14px; height: 14px; margin: -5px 0;"
        f" border-radius: 7px; background: {accent}; }}"
    )


# ================================================================== WinAPI
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
_user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
_user32.IsZoomed.argtypes = [wintypes.HWND]
_user32.GetShellWindow.argtypes = []
_user32.GetShellWindow.restype = wintypes.HWND

# Окна оболочки Windows, которые не считаются полноэкранными приложениями
SHELL_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow", "XamlExplorerHostIslandWindow",
    "MultitaskingViewFrame", "ForegroundStaging",
    "TopLevelWindowForOverflowXamlIsland", "NotifyIconOverflowWindow",
}


def key_down(virtual_key):
    return bool(win32api.GetAsyncKeyState(virtual_key) & 0x8000)


def mouse_pressed():
    return any(
        key_down(key)
        for key in (win32con.VK_LBUTTON, win32con.VK_RBUTTON, win32con.VK_MBUTTON)
    )


def set_topmost(hwnd):
    flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
    _user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, flags)


def focus_window(hwnd):
    try:
        foreground = win32gui.GetForegroundWindow()
        current = win32api.GetCurrentThreadId()
        other = (
            win32process.GetWindowThreadProcessId(foreground)[0] if foreground else 0
        )
        attached = bool(
            other and other != current
            and _user32.AttachThreadInput(current, other, True)
        )
        try:
            win32gui.SetForegroundWindow(hwnd)
        finally:
            if attached:
                _user32.AttachThreadInput(current, other, False)
    except Exception:
        pass


def monitor_rect(hwnd):
    monitor = win32api.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    return tuple(win32api.GetMonitorInfo(monitor)["Monitor"])


def is_fullscreen_over(widget_hwnd):
    """True, если активное окно занимает весь монитор, где стоит виджет."""
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd or hwnd == _user32.GetShellWindow():
            return False
        if win32gui.GetClassName(hwnd) in SHELL_CLASSES:
            return False
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return False
        style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
        has_caption = (style & win32con.WS_CAPTION) == win32con.WS_CAPTION
        if has_caption and _user32.IsZoomed(hwnd):
            return False  # обычное развёрнутое окно
        screen = monitor_rect(widget_hwnd)
        if monitor_rect(hwnd) != screen:
            return False
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        return (left <= screen[0] and top <= screen[1]
                and right >= screen[2] and bottom >= screen[3])
    except Exception:
        return False


# ==================================================================== SMTC
class MediaWorker(QThread):
    track_changed = pyqtSignal(object)           # dict или None
    timeline_changed = pyqtSignal(float, float)  # позиция, длительность (сек)

    def __init__(self):
        super().__init__()
        self._loop = None
        self._wake = None
        self._manager = None
        self._session = None
        self._event_session = None
        self._playback_token = None
        self._stopped = threading.Event()
        self._last_state = object()
        self._thumb = None
        self._thumb_retries = 0
        self._timeline_start = 0.0

    def run(self):
        if not WINRT_AVAILABLE:
            return
        try:
            asyncio.run(self._main())
        except Exception:
            pass

    def stop(self):
        self._stopped.set()

    async def _main(self):
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        manager = None
        try:
            while not self._stopped.is_set():
                try:
                    if manager is None:
                        manager = await MediaManager.request_async()
                        self._manager = manager
                    await self._poll(manager)
                except Exception:
                    manager = None
                    self._manager = None
                    self._unsubscribe_session()
                    self._emit_none()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=0.2)
                except asyncio.TimeoutError:
                    pass
                self._wake.clear()
        finally:
            self._unsubscribe_session()
            self._manager = None
            self._loop = None

    def _emit_none(self):
        self._unsubscribe_session()
        self._session = None
        if self._last_state is not None:
            self._last_state = None
            self.track_changed.emit(None)
        self.timeline_changed.emit(0.0, 0.0)

    def _on_playback_info_changed(self, *args):
        loop = self._loop
        wake = self._wake
        if loop is None or wake is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass

    def _unsubscribe_session(self):
        session = self._event_session
        token = self._playback_token
        self._event_session = None
        self._playback_token = None
        if session is not None and token is not None:
            try:
                session.remove_playback_info_changed(token)
            except Exception:
                pass

    def _subscribe_session(self, session):
        if session is self._event_session:
            return
        self._unsubscribe_session()
        if session is None:
            return
        try:
            token = session.add_playback_info_changed(self._on_playback_info_changed)
            self._event_session = session
            self._playback_token = token
        except Exception:
            self._event_session = None
            self._playback_token = None

    async def _poll(self, manager):
        session = manager.get_current_session()
        if session is None:
            self._emit_none()
            return
        self._subscribe_session(session)

        props = await session.try_get_media_properties_async()
        info = session.get_playback_info()
        self._session = session
        playing = info.playback_status == PlaybackStatus.PLAYING
        title, artist = props.title or "", props.artist or ""
        state = (title, artist, playing)
        previous = self._last_state

        if not isinstance(previous, tuple) or previous[:2] != (title, artist):
            self._thumb = None
            self._thumb_retries = 15  # обложка часто приходит позже названия (опрос 200 мс)

        thumb_updated = False
        if self._thumb_retries > 0:
            self._thumb_retries -= 1
            thumb = await self._read_thumbnail(props)
            if thumb and thumb != self._thumb:
                self._thumb = thumb
                thumb_updated = True

        if state != previous or thumb_updated:
            self._last_state = state
            self.track_changed.emit({
                "title": title, "artist": artist,
                "playing": playing, "thumb": self._thumb,
            })

        self._emit_timeline(session, info, playing)

    def _emit_timeline(self, session, info, playing):
        try:
            timeline = session.get_timeline_properties()
            start = to_seconds(timeline.start_time)
            duration = max(0.0, to_seconds(timeline.end_time) - start)
            position = to_seconds(timeline.position) - start
        except Exception:
            self.timeline_changed.emit(0.0, 0.0)
            return

        if playing:
            # SMTC обновляет позицию редко — досчитываем прошедшее время
            try:
                updated = timeline.last_updated_time
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                elapsed = (datetime.now(timezone.utc) - updated).total_seconds()
                if 0 < elapsed < 6 * 3600:
                    position += elapsed * (info.playback_rate or 1.0)
            except Exception:
                pass

        self._timeline_start = start
        self.timeline_changed.emit(min(max(position, 0.0), duration), duration)

    @staticmethod
    async def _read_thumbnail(props):
        stream = None
        try:
            if props.thumbnail is None:
                return None
            stream = await props.thumbnail.open_read_async()
            size = int(stream.size)
            if not 0 < size <= 8_000_000:
                return None
            buffer = await stream.read_async(
                Buffer(size), size, InputStreamOptions.NONE
            )
            data = bytearray(buffer.length)
            DataReader.from_buffer(buffer).read_bytes(data)
            return bytes(data)
        except Exception:
            return None
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def current_playing(self):
        state = self._last_state
        if isinstance(state, tuple) and len(state) >= 3:
            return bool(state[2])
        return None

    # ---- команды из GUI-потока ----
    def _call(self, method, *args):
        loop = self._loop
        if loop is None:
            return

        async def runner():
            try:
                if self._session is not None:
                    await getattr(self._session, method)(*args)
            except Exception:
                pass

        coroutine = runner()
        try:
            asyncio.run_coroutine_threadsafe(coroutine, loop)
        except RuntimeError:
            coroutine.close()

    def previous(self):
        self._call("try_skip_previous_async")

    def play_pause(self):
        self._call("try_toggle_play_pause_async")

    def next(self):
        self._call("try_skip_next_async")

    def seek(self, seconds):
        ticks = int((self._timeline_start + seconds) * TICKS_PER_SECOND)
        self._call("try_change_playback_position_async", ticks)


# ========================================================== Яндекс Музыка
class ServiceError(Exception):
    pass


def name_tokens(text):
    """Слова в нижнем регистре без учёта (feat. ...) и регистра."""
    text = str(text or "").lower().replace("ё", "е")
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", text)
    return {word for word in re.findall(r"\w+", text) if len(word) >= 2}


def partial_match(left, right):
    """Хотя бы одно слово (или его часть) совпадает."""
    first = name_tokens(left)
    second = name_tokens(right)
    if not first or not second:
        return False
    if first & second:
        return True
    return any(
        len(a) >= 3 and len(b) >= 3 and (a in b or b in a)
        for a in first for b in second
    )


def pick_track(results, track):
    """Первый трек, у которого частично совпало название или артист."""
    for item in results:
        item_title = item.title or ""
        item_artists = ", ".join(
            artist.name for artist in (item.artists or []) if artist.name)
        if (partial_match(track.title, item_title)
                or partial_match(track.artist, item_artists)):
            return item
    return results[0] if results else None


class YandexMusicService(QObject):
    """Все запросы к API идут по очереди в одном фоновом потоке."""

    like_result = pyqtSignal(object, bool, str, str)  # ключ, лайк, вид, ошибка
    auth_status = pyqtSignal(bool, str)

    def __init__(self):
        super().__init__()
        self._jobs = queue.Queue()
        self._client = None
        self._token = None
        self._ids = {}
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            self._jobs.get()()

    def _connect(self, token):
        if self._client is None or token != self._token:
            from yandex_music import Client

            client = Client(token).init()
            self._client, self._token = client, token
            self._ids.clear()
        return self._client

    def _resolve(self, client, track):
        key = (track.title, track.artist)
        if key not in self._ids:
            results = []
            queries = (f"{track.title} {track.artist}".strip(), track.title)
            for query in queries:
                if not query:
                    continue
                res = client.search(query, type_="track")
                results = list(res.tracks.results or []) if res and res.tracks else []
                if results:
                    break
            item = pick_track(results, track)
            if item is None:
                raise ServiceError("Трек не найден в Яндекс Музыке")
            track_key = (f"{item.id}:{item.albums[0].id}" if item.albums
                         else str(item.id))
            self._ids[key] = track_key
        return self._ids[key]

    def _describe(self, error):
        if isinstance(error, ServiceError):
            return str(error)
        if isinstance(error, ImportError):
            return "Не установлен пакет yandex-music"
        name = type(error).__name__
        text = str(error).strip()
        if name == "UnauthorizedError":
            self._client = None
            return "Токен Яндекс Музыки не принят" + (f": {text}" if text else "")
        if name in ("NetworkError", "TimedOutError"):
            return "Нет связи с Яндекс Музыкой" + (f": {text}" if text else "")
        return f"Ошибка Яндекс Музыки: {name}" + (f": {text}" if text else "")

    def _log(self, error):
        print(f"[Яндекс Музыка] {self._describe(error)}", file=sys.stderr, flush=True)
        try:
            traceback.print_exception(type(error), error, error.__traceback__)
        except Exception:
            pass

    def verify(self, token):
        def job():
            try:
                self._client = None
                account = self._connect(token).me.account
                if not account or not account.uid:
                    raise ServiceError("Токен Яндекс Музыки не принят")
                name = account.display_name or account.login
                self.auth_status.emit(True, f"✓ Подключено: {name}")
            except Exception as error:
                self._log(error)
                self.auth_status.emit(False, self._describe(error))

        self._jobs.put(job)

    def check(self, token, track):
        def job():
            key = (track.title, track.artist)
            try:
                client = self._connect(token)
                track_id = self._resolve(client, track)
                likes = client.users_likes_tracks() or []
                if hasattr(likes, "tracks"):
                    likes = likes.tracks or []
                liked_ids = set()
                for item in likes:
                    for attr in ("track_id", "id"):
                        value = getattr(item, attr, None)
                        if value is not None:
                            liked_ids.add(str(value))
                liked = track_id.split(":")[0] in liked_ids
                self.like_result.emit(key, liked, "check", "")
            except Exception as error:
                self._log(error)
                self.like_result.emit(key, False, "check", self._describe(error))

        self._jobs.put(job)

    def set_liked(self, token, track, liked):
        def job():
            key = (track.title, track.artist)
            try:
                client = self._connect(token)
                track_key = self._resolve(client, track)
                action = (client.users_likes_tracks_add if liked
                          else client.users_likes_tracks_remove)
                result = action(track_key)
                if result is False:
                    raise ServiceError("Яндекс Музыка не приняла изменение")
                self.like_result.emit(key, liked, "set", "")
            except Exception as error:
                self._log(error)
                self.like_result.emit(key, not liked, "set", self._describe(error))

        self._jobs.put(job)


# ================================================================= Виджеты
class MarqueeLabel(QWidget):
    def __init__(self, color):
        super().__init__()
        self._text = ""
        self._color = QColor(color)
        self._offset = 0
        self._pause = 0
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_font_px(self, pixels, bold):
        font = self.font()
        font.setFamily("Segoe UI")
        font.setPixelSize(pixels)
        font.setBold(bold)
        self.setFont(font)
        self._restart()

    def set_color(self, color):
        self._color = QColor(color)
        self.update()

    def setText(self, text):
        if text != self._text:
            self._text = text
            self._restart()

    def _restart(self):
        self._offset, self._pause = 0, 30
        if self._text and self.fontMetrics().horizontalAdvance(self._text) > self.width():
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._restart()

    def _tick(self):
        if self._pause:
            self._pause -= 1
            return
        self._offset += 1
        if self._offset >= self.fontMetrics().horizontalAdvance(self._text) + MARQUEE_GAP:
            self._offset, self._pause = 0, 30
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(self._color)
        metrics = self.fontMetrics()
        baseline = (self.height() + metrics.ascent() - metrics.descent()) // 2
        painter.drawText(-self._offset, baseline, self._text)
        if self._timer.isActive():
            step = metrics.horizontalAdvance(self._text) + MARQUEE_GAP
            painter.drawText(step - self._offset, baseline, self._text)
        painter.end()


class CrossfadeCover(QWidget):
    """Обложка с плавным crossfade при смене трека."""

    def __init__(self, size):
        super().__init__()
        self.setFixedSize(size, size)
        self._old = None
        self._new = None
        self._fade = 1.0
        self._animation = QPropertyAnimation(self, b"fade", self)
        self._animation.setDuration(COVER_FADE_MS)
        self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.finished.connect(self._finish_fade)

    def get_fade(self):
        return self._fade

    def set_fade(self, value):
        self._fade = float(value)
        self.update()

    fade = pyqtProperty(float, get_fade, set_fade)

    def _finish_fade(self):
        if self._new is not None:
            self._old = self._new
            self._new = None
        self._fade = 1.0
        self.update()

    def set_pixmap(self, pixmap, animate=True):
        self._animation.stop()
        if self._new is not None:
            self._old = self._new
            self._new = None
        if not animate or self._old is None:
            self._old = pixmap
            self._fade = 1.0
            self.update()
            return
        self._new = pixmap
        self._fade = 0.0
        self.update()
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(1.0)
        self._animation.start()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if self._old is not None:
            painter.setOpacity(1.0)
            painter.drawPixmap(0, 0, self.width(), self.height(), self._old)
        if self._new is not None:
            painter.setOpacity(max(0.0, min(1.0, self._fade)))
            painter.drawPixmap(0, 0, self.width(), self.height(), self._new)
        painter.end()


class CoverLabel(CrossfadeCover):
    clicked = pyqtSignal()

    def __init__(self):
        super().__init__(30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event):
        event.accept()

    def mouseReleaseEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.clicked.emit()


class AnimatedButton(QPushButton):
    """Кнопка с плавной подсветкой при наведении и сжатием/отскоком при клике."""

    def __init__(self, size=28, icon_size=16):
        super().__init__()
        self.setFixedSize(size, size)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._icon_size = icon_size
        self._pixmap = None
        self._hover = 0.0
        self._scale = 1.0
        self._hover_color = QColor("#FFFFFF")
        self._hover_anim = QPropertyAnimation(self, b"hover", self)
        self._hover_anim.setDuration(150)
        self._hover_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._scale_anim = QPropertyAnimation(self, b"scale", self)
        self._scale_anim.setDuration(220)
        self._scale_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._scale_anim.setKeyValueAt(0.0, 1.0)
        self._scale_anim.setKeyValueAt(0.32, 0.84)
        self._scale_anim.setKeyValueAt(1.0, 1.0)

    def get_hover(self):
        return self._hover

    def set_hover(self, value):
        self._hover = float(value)
        self.update()

    hover = pyqtProperty(float, get_hover, set_hover)

    def get_scale(self):
        return self._scale

    def set_scale(self, value):
        self._scale = float(value)
        self.update()

    scale = pyqtProperty(float, get_scale, set_scale)

    def set_icon_pixmap(self, pixmap):
        self._pixmap = pixmap
        self.update()

    def set_hover_color(self, color):
        self._hover_color = QColor(color)
        self.update()

    def _current_pixmap(self):
        return self._pixmap

    def _current_hover_color(self):
        return self._hover_color

    def _hover_strength(self):
        return 0.18

    def _icon_scale(self):
        return self._scale

    def _animate_hover(self, target):
        self._hover_anim.stop()
        self._hover_anim.setStartValue(self._hover)
        self._hover_anim.setEndValue(float(target))
        self._hover_anim.start()

    def enterEvent(self, event):
        self._animate_hover(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._animate_hover(0.0)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._scale_anim.stop()
            self._scale_anim.setKeyValueAt(0.0, self._scale)
            self._scale_anim.setKeyValueAt(0.32, 0.84)
            self._scale_anim.setKeyValueAt(1.0, 1.0)
            self._scale_anim.start()
        super().mousePressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if not self.isEnabled():
            painter.setOpacity(0.35)
        elif self._hover > 0.001:
            hover = QColor(self._current_hover_color())
            hover.setAlphaF(max(0.0, min(1.0, self._hover * self._hover_strength())))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(hover)
            painter.drawRoundedRect(QRectF(self.rect()), 5, 5)
        pixmap = self._current_pixmap()
        if pixmap is not None:
            size = max(1, round(self._icon_size * self._icon_scale()))
            painter.drawPixmap(
                (self.width() - size) // 2,
                (self.height() - size) // 2,
                size, size, pixmap,
            )
        painter.end()


class HeartButton(AnimatedButton):
    LIKE_COLOR = "#FF3B5C"
    IDLE_COLOR = "#FFFFFF"
    IDLE_OPACITY = 0.7

    def __init__(self):
        super().__init__(28, 16)
        self._liked = False
        self._pop = 1.0
        self._filled = svg_pixmap(ICONS["heart"], self.LIKE_COLOR)
        self._outline = svg_pixmap(
            ICONS["heart"], self.IDLE_COLOR,
            opacity=self.IDLE_OPACITY, outline=True,
        )
        self._pop_anim = QPropertyAnimation(self, b"pop", self)
        self._pop_anim.setDuration(360)
        self._pop_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._pop_anim.setKeyValueAt(0.0, 1.0)
        self._pop_anim.setKeyValueAt(0.35, 1.38)
        self._pop_anim.setKeyValueAt(0.7, 0.94)
        self._pop_anim.setKeyValueAt(1.0, 1.0)

    def get_pop(self):
        return self._pop

    def set_pop(self, value):
        self._pop = float(value)
        self.update()

    pop = pyqtProperty(float, get_pop, set_pop)

    def _current_pixmap(self):
        return self._filled if self._liked else self._outline

    def _current_hover_color(self):
        return QColor(self.LIKE_COLOR if self._liked else self.IDLE_COLOR)

    def _hover_strength(self):
        return 0.20 if self._liked else 0.14

    def _icon_scale(self):
        return self._scale * self._pop

    def is_liked(self):
        return self._liked

    def set_liked(self, liked):
        self._liked = bool(liked)
        self.update()

    def bounce(self):
        self._pop_anim.stop()
        self._pop_anim.setKeyValueAt(0.0, 1.0)
        self._pop_anim.setKeyValueAt(0.35, 1.38)
        self._pop_anim.setKeyValueAt(0.7, 0.94)
        self._pop_anim.setKeyValueAt(1.0, 1.0)
        self._pop_anim.start()


class SeekSlider(QSlider):
    """Клик сразу перематывает в нужную точку."""

    seek_requested = pyqtSignal(int)

    def __init__(self):
        super().__init__(Qt.Orientation.Horizontal)
        self.dragging = False
        self.setFixedHeight(18)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def _value_at(self, x):
        ratio = (x - 7) / max(1, self.width() - 14)
        ratio = min(1.0, max(0.0, ratio))
        return round(self.minimum() + ratio * (self.maximum() - self.minimum()))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.dragging = True
            self.setValue(self._value_at(event.position().x()))

    def mouseMoveEvent(self, event):
        if self.dragging:
            self.setValue(self._value_at(event.position().x()))

    def mouseReleaseEvent(self, event):
        if self.dragging and event.button() == Qt.MouseButton.LeftButton:
            self.setValue(self._value_at(event.position().x()))
            self.dragging = False
            self.seek_requested.emit(self.value())


# ========================================================== Карточка трека
class TrackCard(QWidget):
    def __init__(self, bar):
        super().__init__(None)
        self._bar = bar
        self._hold_until = 0.0
        self._was_pressed = False
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedWidth(CARD_WIDTH)
        self._open_group = None
        self._thumb = None
        self._cover_ready = False

        self.cover = CrossfadeCover(96)
        self.title = self._label(14, "#FFFFFF", bold=True, wrap=True)
        self.artist = self._label(12, "#C0C0C0", wrap=True)

        text = QVBoxLayout()
        text.setSpacing(4)
        text.addWidget(self.title)
        text.addWidget(self.artist)
        text.addStretch(1)

        top = QHBoxLayout()
        top.setSpacing(12)
        top.addWidget(self.cover, 0, Qt.AlignmentFlag.AlignTop)
        top.addLayout(text)

        self.slider = SeekSlider()
        self.slider.valueChanged.connect(self._on_value)
        self.slider.seek_requested.connect(self._on_seek)

        self.time_label = self._label(11, "#A0A0A0")
        self.total_label = self._label(11, "#A0A0A0")
        times = QHBoxLayout()
        times.addWidget(self.time_label)
        times.addStretch(1)
        times.addWidget(self.total_label)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 12)
        root.setSpacing(6)
        root.addLayout(top)
        root.addWidget(self.slider)
        root.addLayout(times)

        self._watch = QTimer(self)
        self._watch.setInterval(30)
        self._watch.timeout.connect(self._check_outside_click)

    def _label(self, pixels, color, bold=False, wrap=False):
        label = QLabel()
        font = label.font()
        font.setFamily("Segoe UI")
        font.setPixelSize(pixels)
        font.setBold(bold)
        label.setFont(font)
        label.setStyleSheet(f"color: {color};")
        label.setTextFormat(Qt.TextFormat.PlainText)
        if wrap:
            label.setWordWrap(True)
            label.setFixedWidth(CARD_TEXT_WIDTH)
        return label

    def set_accent(self, accent):
        self.slider.setStyleSheet(slider_qss(accent))

    def set_content(self, title, artist, thumb):
        if title != self.title.text():
            self._hold_until = 0.0
        if not self._cover_ready or thumb != self._thumb:
            self.cover.set_pixmap(
                cover_pixmap(thumb, 96, 8, self.devicePixelRatioF()),
                animate=self._cover_ready,
            )
            self._thumb = thumb
            self._cover_ready = True
        for label, value, lines in ((self.title, title, 4), (self.artist, artist, 2)):
            label.setText(value)
            metrics = label.fontMetrics()
            needed = metrics.boundingRect(
                0, 0, CARD_TEXT_WIDTH, 1000, Qt.TextFlag.TextWordWrap.value, value
            ).height()
            label.setFixedHeight(min(needed, metrics.lineSpacing() * lines) + 2)
        self.layout().activate()
        self.setFixedHeight(self.layout().sizeHint().height())
        if self.isVisible():
            self.reposition()

    def set_timeline(self, position, duration):
        self.slider.setEnabled(duration > 0)
        self.total_label.setText(format_time(duration) if duration > 0 else "--:--")
        if self.slider.dragging or time.monotonic() < self._hold_until:
            return
        self.slider.setRange(0, max(1, int(duration * 1000)))
        self.slider.setValue(int(position * 1000))
        self.time_label.setText(format_time(position))

    def _on_value(self, value):
        if self.slider.dragging:
            self.time_label.setText(format_time(value / 1000))

    def _on_seek(self, value):
        self._hold_until = time.monotonic() + 1.5  # ждём ответ плеера
        self.time_label.setText(format_time(value / 1000))
        self._bar.worker.seek(value / 1000)

    def _target_pos(self):
        bar = self._bar.frameGeometry()
        screen = (QGuiApplication.screenAt(bar.center())
                  or QGuiApplication.primaryScreen()).geometry()
        x = max(screen.left(), min(bar.x(), screen.right() - self.width() + 1))
        y = bar.y() - self.height() - CARD_GAP
        if y < screen.top():
            y = bar.y() + bar.height() + CARD_GAP
        return QPoint(x, y)

    def _stop_open_animation(self):
        if self._open_group is not None:
            self._open_group.stop()
            self._open_group = None
        self.setWindowOpacity(1.0)

    def reposition(self):
        self._stop_open_animation()
        self.move(self._target_pos())

    def open(self):
        self._stop_open_animation()
        target = self._target_pos()
        self.move(target.x(), target.y() + CARD_SLIDE_OFFSET)
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self._open_group = QParallelAnimationGroup(self)
        slide = QPropertyAnimation(self, b"pos", self._open_group)
        slide.setDuration(CARD_ANIM_MS)
        slide.setStartValue(QPoint(target.x(), target.y() + CARD_SLIDE_OFFSET))
        slide.setEndValue(target)
        slide.setEasingCurve(QEasingCurve.Type.OutCubic)
        fade = QPropertyAnimation(self, b"windowOpacity", self._open_group)
        fade.setDuration(CARD_ANIM_MS)
        fade.setStartValue(0.0)
        fade.setEndValue(1.0)
        fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._open_group.addAnimation(slide)
        self._open_group.addAnimation(fade)
        self._open_group.start()
        focus_window(int(self.winId()))
        self.activateWindow()
        self._was_pressed = mouse_pressed()
        self._watch.start()

    def _check_outside_click(self):
        # Страховка на случай, если Windows не отдала карточке фокус
        pressed = mouse_pressed()
        if pressed and not self._was_pressed:
            cursor = QCursor.pos()
            if not (self.frameGeometry().contains(cursor)
                    or self._bar.frameGeometry().contains(cursor)):
                self.hide()
        self._was_pressed = pressed

    def event(self, event):
        if event.type() == QEvent.Type.WindowDeactivate:
            self.hide()
        return super().event(event)

    def hideEvent(self, event):
        self._watch.stop()
        self.slider.dragging = False
        if self._open_group is not None:
            self._open_group.stop()
        self.setWindowOpacity(1.0)
        super().hideEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 12, 12)
        painter.fillPath(path, QColor(32, 32, 32, 245))
        painter.setPen(QPen(QColor(255, 255, 255, 30), 1))
        painter.drawPath(path)
        painter.end()


# ========================================================== Окно настроек
class SettingsDialog(QDialog):
    def __init__(self, bar):
        super().__init__(None)
        self._bar = bar
        self._updating = False
        self._sliders = {}
        self._color_buttons = {}
        self.setWindowTitle("Настройки — Music Bar")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setMinimumWidth(500)

        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(18, 16, 18, 16)
        self._grid.setSpacing(11)

        self.warning = QLabel()
        self.warning.setWordWrap(True)
        self.warning.setStyleSheet("color: #FFC83D;")
        self.warning.hide()
        self._grid.addWidget(self.warning, 0, 0, 1, 3)

        self._add_slider(1, "width", "Ширина виджета", "px")
        self._add_slider(2, "height", "Высота виджета", "px")
        self._add_slider(3, "font_size", "Размер шрифта трека", "px")
        self._add_color(4, "bg_color", "Цвет фона")
        self._add_slider(5, "bg_opacity", "Прозрачность фона", "%")
        self._add_color(6, "accent", "Акцентный цвет")

        self.lock_check = QCheckBox("Закрепить на панели задач")
        self.lock_check.toggled.connect(self._on_lock_toggled)
        self._grid.addWidget(self.lock_check, 7, 0, 1, 3)

        self._grid.addWidget(QLabel("Токен Яндекс Музыки"), 8, 0)
        self.token_edit = QLineEdit()
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_edit.setPlaceholderText("y0_...")
        self.token_edit.editingFinished.connect(self.commit_token)
        self._grid.addWidget(self.token_edit, 8, 1)
        self.show_button = self._button("Показать", self._toggle_token)
        self._grid.addWidget(self.show_button, 8, 2)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self._grid.addWidget(self.status, 9, 1, 1, 2)
        self._grid.addWidget(
            self._button("Как получить токен?", self._show_help), 10, 1, 1, 2
        )

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self._button("Сбросить настройки", self._reset))
        buttons.addWidget(self._button("Закрыть", self.close))
        self._grid.addLayout(buttons, 11, 0, 1, 3)
        self._grid.setColumnStretch(1, 1)

    def _button(self, text, slot):
        button = QPushButton(text)
        button.setAutoDefault(False)  # Enter в поле токена не жмёт кнопки
        button.clicked.connect(lambda _=False: slot())
        return button

    def _add_slider(self, row, key, text, suffix):
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(*LIMITS[key])
        value = QLabel()
        value.setMinimumWidth(56)
        value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._grid.addWidget(QLabel(text), row, 0)
        self._grid.addWidget(slider, row, 1)
        self._grid.addWidget(value, row, 2)
        self._sliders[key] = (slider, value, suffix)
        slider.valueChanged.connect(lambda number, name=key: self._on_slider(name, number))

    def _add_color(self, row, key, text):
        button = self._button("", lambda name=key: self._pick_color(name))
        self._color_buttons[key] = button
        self._grid.addWidget(QLabel(text), row, 0)
        self._grid.addWidget(button, row, 1, 1, 2)

    def _on_slider(self, key, value):
        if not self._updating:
            self._bar.apply_settings({key: value})

    def _on_lock_toggled(self, checked):
        if not self._updating:
            self._bar.apply_settings({"locked": bool(checked)})

    def _pick_color(self, key):
        color = QColorDialog.getColor(
            QColor(self._bar.settings[key]), self, "Выбор цвета"
        )
        if color.isValid():
            self._bar.apply_settings({key: color.name()})

    def _reset(self):
        # Токен при сбросе внешнего вида не удаляется
        self._bar.apply_settings(
            {k: v for k, v in DEFAULT_SETTINGS.items() if k != "ym_token"}
        )

    def commit_token(self):
        token = clean_token(self.token_edit.text())
        if token != self._bar.settings["ym_token"]:
            self.status.setText("")
            self._bar.set_token(token)

    def _toggle_token(self):
        hidden = self.token_edit.echoMode() == QLineEdit.EchoMode.Password
        self.token_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if hidden else QLineEdit.EchoMode.Password
        )
        self.show_button.setText("Скрыть" if hidden else "Показать")

    def _show_help(self):
        box = QMessageBox(self)
        box.setWindowTitle("Как получить токен")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            "1. Установите в Яндекс Браузер расширение «Яндекс Музыка Токен» "
            "(Yandex Music Token).\n"
            "2. Откройте music.yandex.ru под своим аккаунтом.\n"
            "3. Через расширение скопируйте токен вида y0_...\n"
            "4. Вставьте его в поле «Токен Яндекс Музыки».\n\n"
            "Расширение стороннее: ставьте его только по ссылке из инструкции "
            "библиотеки yandex-music. Токен даёт доступ к вашему аккаунту, "
            "никому его не передавайте."
        )
        guide = box.addButton("Инструкция со ссылками", QMessageBox.ButtonRole.ActionRole)
        site = box.addButton("Открыть music.yandex.ru", QMessageBox.ButtonRole.ActionRole)
        box.addButton("Закрыть", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is guide:
            QDesktopServices.openUrl(QUrl(TOKEN_HELP_URL))
        elif box.clickedButton() is site:
            QDesktopServices.openUrl(QUrl("https://music.yandex.ru"))

    def set_warning(self, text):
        self.warning.setText(text)
        self.warning.setVisible(bool(text))

    def set_status(self, ok, text):
        self.status.setStyleSheet(f"color: {'#6CCB5F' if ok else '#FF6B6B'};")
        self.status.setText(text)

    def sync_from_config(self):
        settings = self._bar.settings
        self._updating = True
        for key, (slider, label, suffix) in self._sliders.items():
            slider.setValue(settings[key])
            label.setText(f"{settings[key]} {suffix}")
        self.lock_check.setChecked(bool(settings.get("locked", True)))
        self._updating = False

        self.setStyleSheet(
            "QDialog, QMessageBox { background: #202020; }"
            "QLabel { color: #FFFFFF; font-size: 12px; }"
            "QLineEdit { background: #2D2D2D; color: #FFFFFF; padding: 5px 8px;"
            " border: 1px solid #454545; border-radius: 6px; }"
            "QPushButton { background: #2D2D2D; color: #FFFFFF; padding: 6px 12px;"
            " border: 1px solid #454545; border-radius: 6px; }"
            "QPushButton:hover { background: #383838; }"
            "QCheckBox { color: #FFFFFF; font-size: 12px; spacing: 8px; }"
            + slider_qss(settings["accent"])
        )
        for key, button in self._color_buttons.items():
            color = QColor(settings[key])
            text = "#000000" if color.lightness() > 140 else "#FFFFFF"
            button.setText(color.name().upper())
            button.setStyleSheet(
                f"background: {color.name()}; color: {text};"
                " border: 1px solid #777777; border-radius: 6px; padding: 6px;"
            )
        if not self.token_edit.hasFocus():
            self.token_edit.setText(settings["ym_token"])

    def hideEvent(self, event):
        self.commit_token()
        super().hideEvent(event)


# ============================================================ Главное окно
class MusicBar(QWidget):
    def __init__(self):
        super().__init__()
        self.settings, self._position = load_config()
        self._track = None
        self._timeline = (0.0, 0.0)
        self._pending_likes = 0
        self._drag_offset = None
        self._resizing = False
        self._resize_origin = (0, 0)
        self._fullscreen_hidden = False
        self._settings_dialog = None
        self._closing = False
        self._optimistic_playing = None
        self._play_lock_until = 0.0
        self._icon_pixmaps = {
            "play": svg_pixmap(ICONS["play"]),
            "pause": svg_pixmap(ICONS["pause"]),
        }
        self._background = QColor(self.settings["bg_color"])

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowTitle("Music Bar")

        self.worker = MediaWorker()
        self.ym = YandexMusicService()
        self.card = TrackCard(self)

        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.setInterval(900)  # пауза на случай быстрого листания
        self._check_timer.timeout.connect(self._check_like)

        self._window_timer = QTimer(self)
        self._window_timer.setInterval(400)
        self._window_timer.timeout.connect(self._keep_on_top)

        self._play_lock_timer = QTimer(self)
        self._play_lock_timer.setSingleShot(True)
        self._play_lock_timer.setInterval(1200)
        self._play_lock_timer.timeout.connect(self._end_play_lock)

        self._build_ui()
        self._build_tray()
        saved_position = self._position
        self._apply_visual_settings()
        self._position = saved_position
        target = self._startup_target()
        self.move(*target)
        self._position = target
        self.save_config()

        self.worker.track_changed.connect(self._on_track)
        self.worker.timeline_changed.connect(self._on_timeline)
        self.ym.like_result.connect(self._on_like_result)
        self.ym.auth_status.connect(self._on_auth_status)

        self._on_track(None)
        self.worker.start()
        self._window_timer.start()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        self.root = QHBoxLayout(self)
        self.root.setSpacing(6)

        self.cover = CoverLabel()
        self.cover.clicked.connect(self._toggle_card)
        self.title_label = MarqueeLabel("#FFFFFF")
        self.artist_label = MarqueeLabel("#C0C0C0")

        text = QVBoxLayout()
        text.setSpacing(0)
        text.addWidget(self.title_label)
        text.addWidget(self.artist_label)
        self.root.addWidget(self.cover)
        self.root.addLayout(text, 1)

        self.btn_prev = self._media_button("prev", self.worker.previous)
        self.btn_play = self._media_button("play", self._on_play_clicked)
        self.btn_next = self._media_button("next", self.worker.next)
        self.heart = HeartButton()
        self.heart.clicked.connect(lambda _=False: self._on_like())

        self.buttons = (self.btn_prev, self.btn_play, self.btn_next, self.heart)
        for button in self.buttons:
            self.root.addWidget(button)

        self.setMouseTracking(True)
        for widget in (self, self.cover, *self.buttons):
            widget.installEventFilter(self)

    def _media_button(self, icon, command):
        button = AnimatedButton(28, 16)
        button.set_icon_pixmap(self._icon_pixmaps.get(icon) or svg_pixmap(ICONS[icon]))
        button.clicked.connect(lambda _=False: command())
        return button

    def _update_play_icon(self, playing):
        self.btn_play.set_icon_pixmap(
            self._icon_pixmaps["pause" if playing else "play"])

    def _build_tray(self):
        self._menu = QMenu()
        self._menu.setStyleSheet(MENU_QSS)
        self._menu.addAction("Настройки").triggered.connect(
            lambda _=False: self.open_settings())
        self._menu.addAction("Сбросить позицию").triggered.connect(
            lambda _=False: self.reset_position())
        self._lock_action = self._menu.addAction("Закрепить на панели задач")
        self._lock_action.setCheckable(True)
        self._lock_action.setChecked(bool(self.settings["locked"]))
        self._lock_action.triggered.connect(
            lambda checked=False: self.apply_settings({"locked": bool(checked)}))
        self._menu.addSeparator()
        self._menu.addAction("Выход").triggered.connect(
            lambda _=False: self.quit_app())

        self.tray = QSystemTrayIcon(QIcon(tray_pixmap(self.settings["accent"])), self)
        self.tray.setToolTip(f"Music Bar {APP_VERSION}")
        self.tray.setContextMenu(self._menu)
        self.tray.show()

    # ----------------------------------------------------------- Настройки
    def save_config(self):
        save_config(self.settings, self._position)

    def apply_settings(self, values, save=True):
        old_height = self.settings["height"]
        was_locked = bool(self.settings["locked"])
        self.settings = normalize_settings({**self.settings, **values})
        self._apply_visual_settings(old_height)
        if self.settings["locked"]:
            self._snap_locked()
        elif was_locked:
            self._position = (self.x(), self.y())
        if hasattr(self, "_lock_action"):
            self._lock_action.setChecked(bool(self.settings["locked"]))
        if self.card.isVisible():
            self.card.reposition()
        if save:
            self.save_config()
        if self._settings_dialog:
            self._settings_dialog.sync_from_config()

    def _apply_visual_settings(self, old_height=None):
        width, height = self.settings["width"], self.settings["height"]
        title_px = min(self.settings["font_size"], (height - 7) // 2)
        artist_px = title_px - 2
        self.title_label.set_font_px(title_px, True)
        self.artist_label.set_font_px(artist_px, False)
        self.title_label.setFixedHeight(title_px + 4)
        self.artist_label.setFixedHeight(artist_px + 3)
        vertical = max(1, (height - max(30, title_px + artist_px + 7)) // 2)
        self.root.setContentsMargins(6, vertical, 6, vertical)

        if (width, height) != (self.width(), self.height()):
            self.setFixedSize(width, height)
            if self.settings["locked"]:
                target = self._target_position()
                self.move(*target)
                self._position = target
            else:
                shift = 0 if old_height is None else old_height - height
                x, y = self.x(), self.y() + shift  # нижний край остаётся на месте
                self.move(x, y)
                if shift and self._position:
                    self._position = (self._position[0], self._position[1] + shift)

        accent = QColor(self.settings["accent"])
        self._background = QColor(self.settings["bg_color"])
        self._background.setAlpha(round(self.settings["bg_opacity"] * 2.55))
        for button in (self.btn_prev, self.btn_play, self.btn_next):
            button.set_hover_color(accent)
        self.card.set_accent(accent.name())
        self.tray.setIcon(QIcon(tray_pixmap(accent)))
        self.update()

    def _snap_locked(self):
        target = self._target_position()
        if (self.x(), self.y()) != target:
            self.move(*target)
        self._position = target

    def set_token(self, token):
        self.apply_settings({"ym_token": token})
        self.heart.set_liked(False)
        self.heart.setToolTip("")
        if self.settings["ym_token"]:
            self.ym.verify(self.settings["ym_token"])
            self._check_timer.start()

    def open_settings(self, warning=""):
        if self._settings_dialog is None:
            self._settings_dialog = SettingsDialog(self)
        dialog = self._settings_dialog
        self.card.hide()
        dialog.sync_from_config()
        dialog.set_warning(warning)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        focus_window(int(dialog.winId()))
        if warning:
            dialog.token_edit.setFocus()

    def _on_auth_status(self, ok, text):
        if self._settings_dialog:
            self._settings_dialog.set_status(ok, text)
            if ok:
                self._settings_dialog.set_warning("")

    # --------------------------------------------------------------- Трек
    def _track_key(self):
        if self._track is None:
            return None
        return self._track["title"], self._track["artist"]

    def _on_track(self, data):
        old_track = self._track
        old_key = self._track_key()
        old_thumb = old_track.get("thumb") if old_track else None

        if data is None:
            self._track = None
            self._optimistic_playing = None
            self._play_lock_until = 0.0
            self._play_lock_timer.stop()
            for button in self.buttons:
                button.setEnabled(False)
            self._check_timer.stop()
            self.card.hide()
            self.title_label.set_color(QColor(255, 255, 255, 110))
            self.title_label.setText("Нет активного трека")
            self.artist_label.setText("")
            self.cover.set_pixmap(
                cover_pixmap(None, 30, 5, self.devicePixelRatioF()), animate=False)
            self._update_play_icon(False)
            self.heart.set_liked(False)
            self.heart.setToolTip("")
            return

        new_key = (data["title"], data["artist"])
        if new_key != old_key:
            self._optimistic_playing = None
            self._play_lock_until = 0.0
            self._play_lock_timer.stop()
        elif (self._optimistic_playing is not None
              and time.monotonic() < self._play_lock_until):
            data["playing"] = self._optimistic_playing
        else:
            self._optimistic_playing = None

        self._track = data
        for button in self.buttons:
            button.setEnabled(True)

        title = data["title"] or "Неизвестный трек"
        self.title_label.set_color("#FFFFFF")
        self.title_label.setText(title)
        self.artist_label.setText(data["artist"])
        if data["thumb"] != old_thumb:
            self.cover.set_pixmap(
                cover_pixmap(data["thumb"], 30, 5, self.devicePixelRatioF()),
                animate=old_track is not None,
            )
        self._update_play_icon(bool(data["playing"]))
        self.card.set_content(title, data["artist"], data["thumb"])

        if new_key != old_key:
            self.heart.set_liked(False)
            self.heart.setToolTip("")
            self._check_timer.start()

    def _on_play_clicked(self):
        if self._track is None:
            return
        self._optimistic_playing = not bool(self._track.get("playing"))
        self._play_lock_until = time.monotonic() + 1.2
        self._track["playing"] = self._optimistic_playing
        self._update_play_icon(self._optimistic_playing)
        self._play_lock_timer.start()
        self.worker.play_pause()

    def _end_play_lock(self):
        self._optimistic_playing = None
        self._play_lock_until = 0.0
        if self._track is None:
            return
        actual = self.worker.current_playing()
        if actual is not None and bool(self._track.get("playing")) != bool(actual):
            self._track["playing"] = bool(actual)
            self._update_play_icon(bool(actual))

    def _on_timeline(self, position, duration):
        self._timeline = (position, duration)
        if self.card.isVisible():
            self.card.set_timeline(position, duration)

    def _toggle_card(self):
        if self.card.isVisible():
            self.card.hide()
        elif self._track is not None:
            self.card.set_timeline(*self._timeline)
            self.card.open()

    # --------------------------------------------------------------- Лайк
    def _current_track(self):
        return Track(self._track["title"], self._track["artist"], self._timeline[1])

    def _check_like(self):
        token = self.settings["ym_token"]
        if token and self._track and self._track["title"]:
            self.ym.check(token, self._current_track())

    def _on_like(self):
        if not self._track or not self._track["title"]:
            return
        token = self.settings["ym_token"]
        if not token:
            self.open_settings(
                "⚠ Чтобы ставить лайки, укажите токен Яндекс Музыки.")
            return
        liked = not self.heart.is_liked()
        self.heart.set_liked(liked)
        if liked:
            self.heart.bounce()
        self.heart.setToolTip("Ставлю лайк…" if liked else "Убираю лайк…")
        self._pending_likes += 1
        self.ym.set_liked(token, self._current_track(), liked)

    def _on_like_result(self, key, liked, kind, error):
        if kind == "set":
            self._pending_likes = max(0, self._pending_likes - 1)
        if error:
            if key == self._track_key():
                self.heart.setToolTip(error)
                if kind == "set":
                    self.notify(error)
        elif key == self._track_key() and kind == "set":
            self.heart.setToolTip("Лайк поставлен" if liked else "Лайк убран")
        if not self._pending_likes and key == self._track_key():
            self.heart.set_liked(liked)

    def notify(self, message):
        self.tray.showMessage(
            "Music Bar", message, QSystemTrayIcon.MessageIcon.Warning, 3500)

    # ----------------------------------------------- Позиция и поверх окон
    def _taskbar_metrics(self):
        """Геометрия основного экрана и центр панели задач в логических px Qt."""
        screen = QApplication.primaryScreen()
        if screen is None:
            return None, 0
        full_geo = screen.geometry()
        avail_geo = screen.availableGeometry()
        tb_height = full_geo.height() - avail_geo.height()
        if tb_height <= 0:
            tb_height = 48
        target_y = full_geo.bottom() - tb_height + (tb_height - self.height()) // 2
        return full_geo, target_y

    def _startup_target(self):
        """Проверяет сохранённую позицию при старте и не даёт окну уйти за экран."""
        saved = self._position
        full_geo, target_y = self._taskbar_metrics()
        if saved is None:
            if self.settings["locked"]:
                return 175, target_y
            return default_position(self.width(), self.height())
        if full_geo is None:
            if self.settings["locked"]:
                return 175, target_y
            return default_position(self.width(), self.height())
        x, y = saved
        inside = (
            x >= full_geo.left() and y >= full_geo.top()
            and x + self.width() <= full_geo.right() + 1
            and y + self.height() <= full_geo.bottom() + 1
        )
        if not inside:
            return 175, target_y
        if self.settings["locked"]:
            x = max(0, min(x, full_geo.width() - self.width()))
            return x, target_y
        return x, y

    def _target_position(self):
        if self.settings["locked"]:
            full_geo, target_y = self._taskbar_metrics()
            if full_geo is None:
                return self.x(), self.y()
            x = max(0, min(self.x(), full_geo.width() - self.width()))
            return x, target_y
        if self._position:
            center = QPoint(self._position[0] + self.width() // 2,
                            self._position[1] + self.height() // 2)
            if QGuiApplication.screenAt(center) is not None:
                return self._position
        # Сохранённая позиция не стирается: монитор может вернуться
        return default_position(self.width(), self.height())

    def reset_position(self):
        self._position = None
        if self.settings["locked"]:
            full_geo, target_y = self._taskbar_metrics()
            x = 175
            if full_geo is not None:
                x = max(0, min(x, full_geo.width() - self.width()))
            target = (x, target_y)
        else:
            target = default_position(self.width(), self.height())
        self._position = target
        self.move(*target)
        self.save_config()

    def _keep_on_top(self):
        hwnd = int(self.winId())
        if is_fullscreen_over(hwnd):
            if not self._fullscreen_hidden:
                self._fullscreen_hidden = True
                self.card.hide()
                self.hide()
            return
        if self._fullscreen_hidden:
            self._fullscreen_hidden = False
            self.show()
        if self._drag_offset is None:
            target = self._target_position()
            if (self.x(), self.y()) != target:
                self.move(*target)
                if self.settings["locked"]:
                    self._position = target
        set_topmost(hwnd)

    def _show_menu(self, position):
        self.card.hide()
        self._window_timer.stop()
        QTimer.singleShot(0, lambda: focus_window(int(self._menu.winId())))
        try:
            self._menu.exec(position)
        finally:
            if not self._closing:
                self._window_timer.start()

    # ------------------------------------------------- Мышь: меню и Alt-драг
    def eventFilter(self, obj, event):
        kind = event.type()

        if kind == QEvent.Type.ContextMenu:
            self._show_menu(event.globalPos())
            return True

        if (kind == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton
                and not self.settings["locked"]
                and key_down(win32con.VK_MENU)):
            cursor = event.globalPosition().toPoint()
            self._drag_offset = cursor - self.pos()
            self._resizing = (
                self.mapFromGlobal(cursor).x() >= self.width() - RESIZE_MARGIN)
            self._resize_origin = (cursor.x(), self.width())
            self.card.hide()
            self.grabMouse()
            return True

        if kind == QEvent.Type.MouseMove:
            if self._drag_offset is not None:
                cursor = event.globalPosition().toPoint()
                if self._resizing:
                    start_x, start_width = self._resize_origin
                    self.apply_settings(
                        {"width": start_width + cursor.x() - start_x}, save=False)
                else:
                    self.move(cursor - self._drag_offset)
                return True
            if obj is self:
                edge = (not self.settings["locked"]
                        and key_down(win32con.VK_MENU)
                        and event.position().x() >= self.width() - RESIZE_MARGIN)
                self.setCursor(Qt.CursorShape.SizeHorCursor if edge
                               else Qt.CursorShape.ArrowCursor)

        if (kind == QEvent.Type.MouseButtonRelease
                and self._drag_offset is not None
                and event.button() == Qt.MouseButton.LeftButton):
            self._drag_offset = None
            self._resizing = False
            self.releaseMouse()
            self._position = (self.x(), self.y())
            self.save_config()
            return True

        return False

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
        painter.fillPath(path, self._background)
        painter.setPen(QPen(QColor(255, 255, 255, 20), 1))
        painter.drawPath(path)
        painter.end()

    # -------------------------------------------------------------- Выход
    def quit_app(self):
        if self._closing:
            return
        self._closing = True
        self._window_timer.stop()
        self._check_timer.stop()
        self._play_lock_timer.stop()
        self.card.hide()
        self.worker.stop()
        if not self.worker.wait(3000):
            self.worker.terminate()
        self.tray.hide()
        QApplication.quit()

    def closeEvent(self, event):
        event.accept()
        self.quit_app()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Music Bar")
    app.setQuitOnLastWindowClosed(False)
    bar = MusicBar()
    bar.show()
    if not WINRT_AVAILABLE:
        bar.notify("Не установлены пакеты winrt: трек не определяется")
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
