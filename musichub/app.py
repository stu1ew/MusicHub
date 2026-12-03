"""Сборка приложения: оверлей + монитор трека + загрузка текстов + трей."""

from __future__ import annotations

import ctypes
import logging
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QAbstractNativeEventFilter, Qt, QTimer
from PyQt6.QtGui import QAction, QActionGroup, QColor, QFont, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from .config import THEMES, Settings, apply_theme, save_settings
from .lyrics import LyricsService, SyncedLyrics, parse_lrc
from .models import TrackSnapshot
from .overlay import LyricOverlay
from .sources import DemoMonitor, TrackMonitor

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Горячие клавиши (Win32 RegisterHotKey)
# --------------------------------------------------------------------------- #
WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000

HOTKEY_LABELS = {
    1: "Ctrl+Alt+L — показать/скрыть текст",
    2: "Ctrl+Alt+M — сменить режим",
    3: "Ctrl+Alt+T — сменить тему",
}

# --------------------------------------------------------------------------- #
# Автозапуск с Windows (HKCU\...\Run)
# --------------------------------------------------------------------------- #
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "MusicHub"


def _autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    script = Path(__file__).resolve().parent.parent / "main.py"
    python = Path(sys.executable)
    if python.name.lower() == "python.exe":
        pythonw = python.with_name("pythonw.exe")
        if pythonw.exists():
            python = pythonw
    return f'"{python}" "{script}"'


def _autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, AUTOSTART_NAME)
        return bool(value)
    except OSError:
        return False


def _set_autostart(enabled: bool) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                winreg.SetValueEx(
                    key, AUTOSTART_NAME, 0, winreg.REG_SZ, _autostart_command()
                )
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        log.exception("Не удалось изменить автозапуск")
        return False


class _HotkeyFilter(QAbstractNativeEventFilter):
    """Ловит WM_HOTKEY, которые Windows шлёт окну оверлея."""

    def __init__(self, callback: Callable[[int], None]):
        super().__init__()
        self._callback = callback

    def nativeEventFilter(self, event_type, message):  # noqa: N802 (Qt API)
        try:
            if bytes(event_type) == b"windows_generic_MSG":
                from ctypes import wintypes

                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY:
                    self._callback(int(msg.wParam))
        except Exception:
            pass
        return False, 0


def _tray_icon(color: str) -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    painter.drawRoundedRect(4, 4, 56, 56, 16, 16)
    painter.setPen(QColor("#ffffff"))
    painter.setFont(QFont("Segoe UI", 30, QFont.Weight.Black))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "M")
    painter.end()
    return QIcon(pixmap)


# Состояние значка в трее: зелёный — текст есть, красный — текста нет.
TRAY_COLORS = {
    "green": "#22c55e",
    "red": "#ef4444",
    "amber": "#f59e0b",
    "gray": "#6b7280",
}


class MusicHubApp:
    def __init__(self, settings: Settings, demo: bool = False, tray: bool = True):
        self.settings = settings
        self._demo = demo
        self._lyrics: SyncedLyrics | None = None
        self._demo_lyrics: SyncedLyrics | None = None
        self._current_key = ""
        self._pending_key = ""
        self._future: Future | None = None
        self._paused_since: float | None = None
        self._last_position: float = -1.0
        self._sprite_logged = False
        self._tray_state = ""
        self._tray_tip = ""
        self._hotkey_ids: list[int] = []
        self._hotkey_actions: dict[int, Callable[[], None]] = {}
        self._hotkey_filter: _HotkeyFilter | None = None
        self._autostart_action: QAction | None = None
        self._progress_action: QAction | None = None

        self.overlay = LyricOverlay(settings)
        self.overlay.show()

        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="lyrics")
        self.service = LyricsService(enabled=True)

        if demo:
            from .demo import DEMO_DURATION, DEMO_LRC

            monitor: TrackMonitor | DemoMonitor = DemoMonitor(DEMO_LRC, DEMO_DURATION)
            self._demo_lyrics = parse_lrc(DEMO_LRC, DEMO_DURATION)
        else:
            monitor = TrackMonitor(settings)
        self.monitor = monitor
        self.monitor.start()

        self._timer = QTimer()
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(max(5, int(round(1000 / settings.fps))))
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        self.tray: QSystemTrayIcon | None = None
        if tray and QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = self._build_tray()
            self._set_tray("gray", "MusicHub — запуск…")

        if settings.hotkeys:
            self._install_hotkeys()

    # ------------------------------------------------------------------ #
    def _build_tray(self) -> QSystemTrayIcon:
        tray = QSystemTrayIcon(_tray_icon(TRAY_COLORS["gray"]), QApplication.instance())
        tray.setToolTip("MusicHub — текст поверх всех окон")

        menu = QMenu()
        toggle = QAction("Показать / скрыть текст", menu)
        toggle.triggered.connect(self._toggle_overlay)
        menu.addAction(toggle)
        menu.addSeparator()

        modes = QMenu("Режим отображения", menu)
        group = QActionGroup(menu)
        group.setExclusive(True)
        self._mode_actions: dict[str, QAction] = {}
        for key, label in (
            ("lines", "Строчками + поворот"),
            ("scatter", "Разброс слов"),
        ):
            action = QAction(label, menu)
            action.setCheckable(True)
            action.setChecked(self.overlay.mode == key)
            action.triggered.connect(lambda _checked=False, mode=key: self.set_mode(mode))
            group.addAction(action)
            modes.addAction(action)
            self._mode_actions[key] = action
        menu.addMenu(modes)

        themes = QMenu("Тема оформления", menu)
        theme_group = QActionGroup(menu)
        theme_group.setExclusive(True)
        self._theme_actions: dict[str, QAction] = {}
        for key, preset in THEMES.items():
            action = QAction(str(preset["label"]), menu)
            action.setCheckable(True)
            action.setChecked(self.settings.theme == key)
            action.triggered.connect(lambda _checked=False, name=key: self.set_theme(name))
            theme_group.addAction(action)
            themes.addAction(action)
            self._theme_actions[key] = action
        menu.addMenu(themes)

        autostart = QAction("Запускать с Windows", menu)
        autostart.setCheckable(True)
        autostart.setChecked(_autostart_enabled())
        autostart.toggled.connect(self._toggle_autostart)
        menu.addAction(autostart)
        self._autostart_action = autostart

        progress = QAction("Полоса прогресса", menu)
        progress.setCheckable(True)
        progress.setChecked(self.settings.progress_bar)
        progress.toggled.connect(self._toggle_progress)
        menu.addAction(progress)
        self._progress_action = progress
        menu.addSeparator()

        quit_action = QAction("Выход", menu)
        quit_action.triggered.connect(self._quit)
        menu.addAction(quit_action)

        tray.setContextMenu(menu)
        tray.show()
        return tray

    # ------------------------------------------------------------------ #
    # Темы и горячие клавиши
    # ------------------------------------------------------------------ #
    def set_theme(self, name: str) -> None:
        self.settings.theme = apply_theme(self.settings, name)
        self.overlay.refresh_style()
        for key, action in getattr(self, "_theme_actions", {}).items():
            action.setChecked(key == self.settings.theme)
        save_settings(self.settings)
        log.info("Тема оформления: %s", self.settings.theme)
        if self.tray is not None:
            label = THEMES.get(self.settings.theme, {}).get("label", self.settings.theme)
            self.tray.showMessage("MusicHub", f"Тема: {label}", self.tray.icon(), 1500)

    def _cycle_theme(self) -> None:
        order = list(THEMES)
        current = self.settings.theme if self.settings.theme in order else order[0]
        self.set_theme(order[(order.index(current) + 1) % len(order)])

    def _cycle_mode(self) -> None:
        self.set_mode("scatter" if self.settings.layout_mode == "lines" else "lines")
        if self.tray is not None:
            label = "Разброс слов" if self.settings.layout_mode == "scatter" else "Строчками + поворот"
            self.tray.showMessage("MusicHub", f"Режим: {label}", self.tray.icon(), 1500)

    def _install_hotkeys(self) -> None:
        if sys.platform != "win32":
            return
        try:
            hwnd = int(self.overlay.winId())
            user32 = ctypes.windll.user32
            bindings = (
                (1, ord("L"), self._toggle_overlay),
                (2, ord("M"), self._cycle_mode),
                (3, ord("T"), self._cycle_theme),
            )
            for ident, key, callback in bindings:
                ok = user32.RegisterHotKey(
                    hwnd, ident, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, key
                )
                if ok:
                    self._hotkey_ids.append(ident)
                    self._hotkey_actions[ident] = callback
                else:
                    log.warning("Не удалось занять сочетание: %s", HOTKEY_LABELS.get(ident, ident))
            if not self._hotkey_ids:
                return
            self._hotkey_filter = _HotkeyFilter(self._on_hotkey)
            QApplication.instance().installNativeEventFilter(self._hotkey_filter)
            log.info("Горячие клавиши включены: %s", ", ".join(HOTKEY_LABELS[i] for i in self._hotkey_ids))
        except Exception:
            log.exception("Горячие клавиши недоступны")

    def _on_hotkey(self, ident: int) -> None:
        callback = self._hotkey_actions.get(ident)
        if callback is not None:
            callback()

    def _release_hotkeys(self) -> None:
        if self._hotkey_filter is not None:
            try:
                app = QApplication.instance()
                if app is not None:
                    app.removeNativeEventFilter(self._hotkey_filter)
            except Exception:
                pass
            self._hotkey_filter = None
        if sys.platform == "win32" and self._hotkey_ids:
            try:
                hwnd = int(self.overlay.winId())
                user32 = ctypes.windll.user32
                for ident in self._hotkey_ids:
                    user32.UnregisterHotKey(hwnd, ident)
            except Exception:
                pass
        self._hotkey_ids.clear()
        self._hotkey_actions.clear()

    def _toggle_progress(self, checked: bool) -> None:
        self.settings.progress_bar = bool(checked)
        self.overlay.update()
        save_settings(self.settings)
        log.info("Полоса прогресса: %s", "вкл" if checked else "выкл")

    def _toggle_autostart(self, checked: bool) -> None:
        if _set_autostart(checked):
            log.info("Автозапуск: %s", "включён" if checked else "выключен")
            if self.tray is not None:
                text = "Автозапуск включён" if checked else "Автозапуск выключен"
                self.tray.showMessage("MusicHub", text, self.tray.icon(), 1500)
        elif self._autostart_action is not None:
            action = self._autostart_action
            action.blockSignals(True)
            action.setChecked(not checked)
            action.blockSignals(False)
            if self.tray is not None:
                self.tray.showMessage("MusicHub", "Не удалось изменить автозапуск", self.tray.icon(), 2500)

    def set_mode(self, mode: str) -> None:
        self.settings.layout_mode = "scatter" if mode == "scatter" else "lines"
        self.overlay.set_mode(self.settings.layout_mode)
        self._last_position = -1.0
        for key, action in getattr(self, "_mode_actions", {}).items():
            action.setChecked(key == self.settings.layout_mode)
        save_settings(self.settings)
        log.info("Режим отображения: %s", self.settings.layout_mode)

    def _toggle_overlay(self) -> None:
        visible = self.overlay.toggle()
        if self.tray is not None:
            self.tray.setToolTip(
                "MusicHub — текст на экране" if visible else "MusicHub — текст скрыт"
            )

    def _set_tray(self, state: str, tooltip: str) -> None:
        if self.tray is None:
            return
        if state != self._tray_state:
            self._tray_state = state
            self.tray.setIcon(_tray_icon(TRAY_COLORS.get(state, TRAY_COLORS["gray"])))
        if tooltip != self._tray_tip:
            self._tray_tip = tooltip
            self.tray.setToolTip(tooltip)

    def _quit(self) -> None:
        self.shutdown()
        QApplication.quit()

    # ------------------------------------------------------------------ #
    def _tick(self) -> None:
        snapshot = self.monitor.latest()
        now = time.monotonic()

        if snapshot is None:
            self._paused_since = None
            self.overlay.hide_words()
            self._set_tray("gray", "MusicHub — музыка не играет")
            return

        key = snapshot.key
        if key != self._current_key:
            self._switch_track(key, snapshot)

        self._poll_future(key)

        position = snapshot.position_at(now)
        if not snapshot.playing:
            self._paused_since = self._paused_since or now
            if now - self._paused_since > self.settings.hide_after_pause:
                self.overlay.hide_words()
                return
        else:
            self._paused_since = None

        self.overlay.set_track_duration(snapshot.duration)
        self.overlay.set_position(position, snapshot.playing)
        self._last_position = position

        if self._lyrics is None:
            return

        if not self._sprite_logged and self.settings.log_level.upper() == "DEBUG":
            self._sprite_logged = True
            log.debug("Слова на экране: %s", self.overlay.debug_counts())

    def _switch_track(self, key: str, snapshot: TrackSnapshot) -> None:
        self._current_key = key
        self._last_position = -1.0
        self.overlay.clear()
        self.overlay.set_now_playing(snapshot.artist, snapshot.title, snapshot.duration)

        if self._demo_lyrics is not None:
            self._lyrics = self._demo_lyrics
            self.overlay.set_content(key, self._lyrics)
            self._set_tray("green", f"MusicHub — демо ({len(self._lyrics.lines)} строк)")
            return

        self._lyrics = None
        self._pending_key = key
        log.info(
            "Новый трек: %s — %s (%.0f c, %s)",
            snapshot.artist,
            snapshot.title,
            snapshot.duration,
            snapshot.source,
        )
        self._set_tray("amber", f"MusicHub — ищу текст: {snapshot.artist} — {snapshot.title}")
        self._future = self._pool.submit(self.service.fetch, snapshot)

    def _poll_future(self, key: str) -> None:
        future = self._future
        if future is None or not future.done():
            return
        self._future = None
        try:
            lyrics = future.result()
        except Exception:
            log.exception("Ошибка загрузки текста")
            lyrics = None

        if key != self._current_key or self._pending_key != key:
            return

        self._lyrics = lyrics
        if lyrics is None:
            log.info("Для этого трека синхронного текста не нашлось")
            self.overlay.clear()
            self._set_tray("red", "MusicHub — для этого трека нет синхронного текста")
        else:
            log.info("Строк в тексте: %d", len(lyrics.lines))
            self.overlay.set_content(key, lyrics)
            self._set_tray("green", f"MusicHub — текст на экране ({len(lyrics.lines)} строк)")

    # ------------------------------------------------------------------ #
    def shutdown(self) -> None:
        self._timer.stop()
        self._release_hotkeys()
        self.monitor.stop()
        self._pool.shutdown(wait=False, cancel_futures=True)
        if self.tray is not None:
            self.tray.hide()


def run(settings: Settings, demo: bool = False, tray: bool = True, smoke: float | None = None,
        on_ready: Callable[[MusicHubApp], None] | None = None) -> int:
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("MusicHub")

    hub = MusicHubApp(settings, demo=demo, tray=tray and not smoke)
    if on_ready is not None:
        on_ready(hub)
    if smoke:
        QTimer.singleShot(int(smoke * 1000), hub._quit)

    app.aboutToQuit.connect(hub.shutdown)
    return app.exec()
