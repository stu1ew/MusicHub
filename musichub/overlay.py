"""Полноэкранный прозрачный оверлей: слова/строки летят по экрану в такт песне.

Два режима раскладки:
  * ``lines``   — несколько строк блоком; чётные блоки появляются горизонтально,
                  нечётные — уже повёрнутыми на 90°;
  * ``scatter`` — каждое слово в случайном месте, со своим углом и размером.

Текст печатается по буквам, со свечением и белой обводкой.
"""

from __future__ import annotations

import math
import random
import sys
import time
import zlib
from dataclasses import dataclass, field

from PyQt6.QtCore import QPointF, QRect, QRectF, QSizeF, Qt
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTransform,
)
from PyQt6.QtWidgets import QApplication, QWidget

from .config import Settings
from .lyrics import SyncedLyrics

MODE_LINES = "lines"
MODE_SCATTER = "scatter"

# Профиль «свечения»: (ширина пера как доля кегля, альфа).
_GLOW = ((0.08, 95), (0.18, 48), (0.32, 20), (0.50, 10))

_WEIGHTS = {
    "normal": QFont.Weight.Normal,
    "medium": QFont.Weight.Medium,
    "demibold": QFont.Weight.DemiBold,
    "bold": QFont.Weight.Bold,
    "black": QFont.Weight.Black,
}


def _clamp01(value: float) -> float:
    return 0.0 if value < 0.0 else 1.0 if value > 1.0 else value


def _ease_out_cubic(p: float) -> float:
    p = _clamp01(p)
    return 1.0 - (1.0 - p) ** 3


def _ease_out_back(p: float) -> float:
    p = _clamp01(p)
    c1 = 1.70158
    c3 = c1 + 1.0
    return 1.0 + c3 * (p - 1.0) ** 3 + c1 * (p - 1.0) ** 2


def _ease_in_out_cubic(p: float) -> float:
    p = _clamp01(p)
    return 4.0 * p**3 if p < 0.5 else 1.0 - (-2.0 * p + 2.0) ** 3 / 2.0


@dataclass
class Sprite:
    path: QPainterPath
    x: float
    y: float
    angle: float
    appear: float
    vanish: float
    phase: float
    size: float
    text: str = ""
    widths: list[float] = field(default_factory=list)  # ширины префиксов строки
    bbox: QRectF | None = None
    type_duration: float = 0.0
    pixmap: QPixmap | None = None
    pix_scale: float = 1.0
    pix_offset: QPointF | None = None
    pix_size: QSizeF | None = None
    slide_angle: float = 0.0
    slide_dist: float = 0.0
    spin: float = 0.0
    accent: QColor | None = None


@dataclass
class Visual:
    index: int
    start: float
    end: float
    vanish: float
    sprites: list[Sprite] = field(default_factory=list)
    origin: QPointF | None = None
    rotate_start: float = 0.0
    rotate_duration: float = 0.0
    rotate_from: float = 0.0
    rotate_to: float = 0.0


@dataclass
class Block:
    lines: tuple[int, ...]
    start: float
    end: float


class LyricOverlay(QWidget):
    """Окно поверх всех, сквозное для мыши, без рамки и фокуса."""

    def __init__(self, settings: Settings):
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint
        )
        super().__init__(None, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setWindowTitle("MusicHub")

        self._settings = settings
        self._mode = MODE_LINES if settings.layout_mode == MODE_LINES else MODE_SCATTER
        self._family = self._resolve_family(settings)
        self._weight = _WEIGHTS.get((settings.font_weight or "bold").lower(), QFont.Weight.Bold)

        self._lyrics: SyncedLyrics | None = None
        self._blocks: list[Block] = []
        self._track_key = ""
        self._position: float | None = None
        self._active_index = -1
        self._visuals: list[Visual] = []
        self._hidden = False
        self._unit_h = 1080.0

        # Плашка «сейчас играет» и полоска прогресса.
        self._duration = 0.0
        self._toast_text = ""
        self._toast_start = 0.0
        self._toast_duration = 0.0

        self._refresh_geometry()
        self._install_display_hooks()

    # ------------------------------------------------------------------ #
    # Шрифт
    # ------------------------------------------------------------------ #
    @staticmethod
    def _resolve_family(settings: Settings) -> str:
        available = QFontDatabase.families()
        wanted = (settings.font_family or "system").strip()
        if wanted and wanted.lower() != "system":
            if wanted in available:
                return wanted
            for family in available:
                if family.lower() == wanted.lower():
                    return family
        # «Системный» шрифт: если в системе стоит майнкрафтовский — берём его.
        for family in available:
            if "minecraft" in family.lower():
                return family
        app = QApplication.instance()
        if app is not None:
            return app.font().family()
        return "Segoe UI"

    # ------------------------------------------------------------------ #
    # Геометрия / виндовые трюки
    # ------------------------------------------------------------------ #
    @staticmethod
    def _virtual_rect() -> QRect:
        rect = QRect()
        for screen in QGuiApplication.screens():
            rect = rect.united(screen.geometry())
        return rect

    def _refresh_geometry(self) -> None:
        rect = self._virtual_rect()
        if rect.isValid():
            self.setGeometry(rect)
        screens = QGuiApplication.screens()
        self._unit_h = float(
            min((screen.geometry().height() for screen in screens), default=self.height()) or 1080
        )
        self._visuals.clear()
        self._active_index = -1

    def _install_display_hooks(self) -> None:
        app = QGuiApplication.instance()
        if app is None:
            return
        app.primaryScreenChanged.connect(lambda _screen: self._refresh_geometry())
        for screen in QGuiApplication.screens():
            screen.geometryChanged.connect(lambda _rect: self._refresh_geometry())

    def showEvent(self, event):  # noqa: N802 (Qt API)
        super().showEvent(event)
        self._refresh_geometry()
        self._make_click_through()

    def _make_click_through(self) -> None:
        """Дополнительно к Qt ставим нативные стили — надёжнее на Windows 10/11."""
        if sys.platform != "win32":
            return
        try:
            import ctypes

            hwnd = int(self.winId())
            gwl_exstyle = -20
            ws_ex_transparent = 0x00000020
            ws_ex_noactivate = 0x08000000
            ws_ex_toolwindow = 0x00000080
            user32 = ctypes.windll.user32
            style = user32.GetWindowLongW(hwnd, gwl_exstyle)
            user32.SetWindowLongW(
                hwnd,
                gwl_exstyle,
                style | ws_ex_transparent | ws_ex_noactivate | ws_ex_toolwindow,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # Содержимое
    # ------------------------------------------------------------------ #
    def set_content(self, track_key: str, lyrics: SyncedLyrics | None) -> None:
        self._lyrics = lyrics
        self._track_key = track_key
        self._blocks = self._build_blocks() if lyrics else []
        self._visuals.clear()
        self._active_index = -1
        self.update()

    def clear(self) -> None:
        if self._lyrics is None and not self._visuals and self._position is None:
            return
        self._lyrics = None
        self._blocks = []
        self._track_key = ""
        self._visuals.clear()
        self._active_index = -1
        self._position = None
        self.update()

    def hide_words(self) -> None:
        self._position = None
        self._visuals.clear()
        self._active_index = -1
        self._toast_text = ""
        self._duration = 0.0
        self.update()

    def set_mode(self, mode: str) -> None:
        mode = MODE_LINES if mode == MODE_LINES else MODE_SCATTER
        if mode == self._mode:
            return
        self._mode = mode
        self._visuals.clear()
        self._active_index = -1
        self.update()

    @property
    def mode(self) -> str:
        return self._mode

    # ------------------------------------------------------------------ #
    # Плашка «сейчас играет», прогресс, смена оформления
    # ------------------------------------------------------------------ #
    def set_now_playing(
        self,
        artist: str,
        title: str,
        duration: float = 0.0,
        toast: bool = True,
    ) -> None:
        """Запоминает длительность и показывает плашку с названием трека."""
        self._duration = max(0.0, float(duration or 0.0))
        if toast and self._settings.toast:
            name = " — ".join(part.strip() for part in (artist, title) if part and part.strip())
            if name:
                self.show_toast(f"♪ {name}")
        self.update()

    def set_track_duration(self, duration: float) -> None:
        duration = max(0.0, float(duration or 0.0))
        if abs(duration - self._duration) > 0.2:
            self._duration = duration
            self.update()

    def show_toast(self, text: str, duration: float | None = None) -> None:
        self._toast_text = text
        self._toast_start = time.monotonic()
        self._toast_duration = max(
            0.6, float(duration if duration is not None else self._settings.toast_duration)
        )
        self.update()

    def _toast_alpha(self) -> float:
        if not self._toast_text:
            return 0.0
        age = time.monotonic() - self._toast_start
        if age >= self._toast_duration:
            self._toast_text = ""
            return 0.0
        fade_in = _clamp01(age / 0.25)
        fade_out = _clamp01((self._toast_duration - age) / 0.6)
        return min(fade_in, fade_out)

    def toast_active(self) -> bool:
        return self._toast_alpha() > 0.0

    def _progress_visible(self) -> bool:
        return (
            self._settings.progress_bar
            and self._duration > 0.5
            and self._position is not None
            and (self._lyrics is not None or self.toast_active())
        )

    def refresh_style(self) -> None:
        """Сбрасывает кэш отрисованного текста (после смены темы/цветов)."""
        self._visuals.clear()
        self._active_index = -1
        self.update()

    def set_position(self, position: float, playing: bool = True) -> None:
        self._position = max(0.0, position)
        if self._lyrics is None or not self._lyrics.lines:
            if self._toast_text or self._progress_visible():
                self.update()
            return
        index = self._current_index(self._position)
        if index != self._active_index:
            self._sync(index)
        if playing or self._has_visible():
            self.update()

    def toggle(self) -> bool:
        self._hidden = not self._hidden
        self.setVisible(not self._hidden)
        return not self._hidden

    def debug_counts(self) -> dict[str, int]:
        return {
            "линий": len(self._visuals),
            "слов": sum(len(visual.sprites) for visual in self._visuals),
            "видимых": sum(
                1
                for visual in self._visuals
                for sprite in visual.sprites
                if self._sprite_alpha(sprite) > 0.01
            ),
            "режим": 1 if self._mode == MODE_LINES else 0,
        }

    # ------------------------------------------------------------------ #
    # Индексация
    # ------------------------------------------------------------------ #
    def _build_blocks(self) -> list[Block]:
        assert self._lyrics is not None
        lines = self._lyrics.lines
        size = max(1, int(self._settings.lines_per_block))
        groups: list[tuple[int, ...]] = []
        index = 0
        while index < len(lines):
            group: list[int] = []
            while index < len(lines) and len(group) < size:
                if lines[index].words:
                    group.append(index)
                index += 1
            if group:
                groups.append(tuple(group))

        blocks: list[Block] = []
        for position, group in enumerate(groups):
            start = lines[group[0]].start
            if position + 1 < len(groups):
                end = lines[groups[position + 1][0]].start
            else:
                end = max(self._lyrics.duration, lines[group[-1]].end, start + 1.0)
            blocks.append(Block(group, start, end))
        return blocks

    def _current_index(self, position: float) -> int:
        if self._mode == MODE_SCATTER:
            assert self._lyrics is not None
            return self._lyrics.index_at(position)

        index = -1
        for number, block in enumerate(self._blocks):
            if block.start <= position + 0.001:
                index = number
            else:
                break
        return index

    # ------------------------------------------------------------------ #
    # Синхронизация раскладки
    # ------------------------------------------------------------------ #
    def _sync(self, index: int) -> None:
        assert self._lyrics is not None
        position = self._position or 0.0
        self._visuals = [
            visual
            for visual in self._visuals
            if index - 2 <= visual.index <= index and visual.vanish > position - 1.0
        ]
        known = {visual.index for visual in self._visuals}
        if index >= 0 and index not in known:
            if self._mode == MODE_SCATTER:
                visual = self._build_scatter(index)
            else:
                visual = self._build_block(index)
            if visual is not None:
                self._visuals.append(visual)
        self._active_index = index

    def _area(self) -> QRectF:
        settings = self._settings
        return QRectF(self.rect()).adjusted(
            self.width() * settings.horizontal_margin,
            self.height() * settings.vertical_margin,
            -self.width() * settings.horizontal_margin,
            -self.height() * settings.vertical_margin,
        )

    def _typing_schedule(
        self,
        texts: list[str],
        start: float,
        window: float,
    ) -> list[tuple[float, float]]:
        """Когда начинать печать каждой строки и сколько секунд её печатать."""
        settings = self._settings
        count = len(texts)
        if count <= 0:
            return []
        if not settings.typing:
            return [(start + row * 0.09, 0.0) for row in range(count)]

        durations = [
            max(0.12, min(settings.type_max, len(text) / max(1.0, settings.type_speed)))
            for text in texts
        ]
        gap = 0.10
        total = sum(durations) + gap * (count - 1)
        available = max(0.5, window * 0.85)
        if total > available:
            scale = available / total
            durations = [max(0.10, duration * scale) for duration in durations]

        schedule: list[tuple[float, float]] = []
        cursor = start
        for duration in durations:
            schedule.append((cursor, duration))
            cursor += duration + gap
        return schedule

    def _block_vanish(self, index: int) -> float:
        """Старый блок живёт, пока новый не напечатается, и только потом тает."""
        assert self._lyrics is not None
        settings = self._settings
        block = self._blocks[index]
        if index + 1 < len(self._blocks):
            following = self._blocks[index + 1]
            texts = [
                self._lyrics.lines[number].text.strip()
                for number in following.lines
                if self._lyrics.lines[number].text.strip()
            ]
            window = max(0.5, following.end - following.start)
            schedule = self._typing_schedule(texts, following.start, window)
            typing_end = max((start + duration for start, duration in schedule), default=following.start)
            return max(block.end, typing_end) + settings.hold_extra
        return max(block.end, self._lyrics.duration) + settings.hold_extra

    # ------------------------------------------------------------------ #
    # Режим 1: блок строк + поворот на 90°
    # ------------------------------------------------------------------ #
    def _build_block(self, index: int) -> Visual | None:
        assert self._lyrics is not None
        block = self._blocks[index]
        settings = self._settings
        lines = [self._lyrics.lines[number] for number in block.lines]
        texts = [line.text for line in lines if line.text.strip()]
        if not texts:
            return None

        area = self._area()
        if area.width() <= 60 or area.height() <= 60:
            return None

        max_width = min(area.width() * 0.94, self._unit_h * settings.block_max_width)
        probe = QFont(self._family)
        probe.setPixelSize(100)
        probe.setWeight(self._weight)
        metrics = QFontMetricsF(probe)
        scale = 1e9
        for text in texts:
            width = metrics.horizontalAdvance(text)
            if width > 0:
                scale = min(scale, max_width / width)
        size = min(100.0 * scale, self._unit_h * settings.font_size)
        size = max(16.0, size)

        font = QFont(self._family)
        font.setPixelSize(max(8, int(round(size))))
        font.setWeight(self._weight)
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
        line_metrics = QFontMetricsF(font)
        line_height = line_metrics.height() * 1.38

        block_height = line_height * len(texts)
        block_width = 0.0
        sprites: list[Sprite] = []
        rng = random.Random(zlib.crc32(f"{self._track_key}:block:{index}".encode("utf-8")))
        accent_palette = [QColor(value) for value in settings.palette]

        duration = max(0.5, block.end - block.start)
        typed_rows = [(row, line) for row, line in enumerate(lines) if line.text.strip()]
        schedule = self._typing_schedule(
            [line.text.strip() for _row, line in typed_rows], block.start, duration
        )
        vanish = self._block_vanish(index)

        for slot, (row, line) in enumerate(typed_rows):
            text = line.text.strip()
            width = line_metrics.horizontalAdvance(text)
            block_width = max(block_width, width)
            path = QPainterPath()
            path.addText(
                -width / 2.0,
                (line_metrics.ascent() - line_metrics.descent()) / 2.0,
                font,
                text,
            )
            widths = [line_metrics.horizontalAdvance(text[:length]) for length in range(len(text) + 1)]
            appear, type_duration = (
                schedule[slot] if slot < len(schedule) else (block.start, 0.0)
            )
            sprites.append(
                Sprite(
                    path=path,
                    x=0.0,
                    y=-block_height / 2.0 + line_height * (row + 0.5),
                    angle=0.0,
                    appear=appear,
                    vanish=vanish,
                    phase=rng.uniform(0.0, math.tau),
                    size=size,
                    text=text,
                    widths=widths,
                    bbox=path.boundingRect(),
                    type_duration=type_duration,
                    slide_angle=-math.pi / 2.0,
                    slide_dist=rng.uniform(10.0, 22.0),
                    spin=rng.uniform(-3.0, 3.0),
                    accent=rng.choice(accent_palette) if rng.random() < 0.22 else None,
                )
            )

        # Поворачивается уже следующий блок: чётные — горизонтально, нечётные — на 90°.
        rotated = settings.rotate_mode == "every" or (
            settings.rotate_mode == "alternate" and index % 2 == 1
        )
        if rotated:
            half_x = half_y = max(block_width, block_height) / 2.0 + size * 0.14
        else:
            half_x = block_width / 2.0 + size * 0.2
            half_y = block_height / 2.0 + size * 0.2

        candidates: list[QPointF] = []
        for _ in range(10):
            x = area.center().x()
            y = area.center().y()
            if area.left() + half_x <= area.right() - half_x:
                x = rng.uniform(area.left() + half_x, area.right() - half_x)
            if area.top() + half_y <= area.bottom() - half_y:
                y = rng.uniform(area.top() + half_y, area.bottom() - half_y)
            candidates.append(QPointF(x, y))

        previous = self._visuals[-1].origin if self._visuals else None
        if previous is not None:
            center = max(
                candidates,
                key=lambda point: (point.x() - previous.x()) ** 2
                + (point.y() - previous.y()) ** 2,
            )
        else:
            center = candidates[0]

        rotate_duration = settings.rotate_duration if rotated else 0.0
        direction = 1.0 if index % 2 == 1 else -1.0

        return Visual(
            index=index,
            start=block.start,
            end=block.end,
            vanish=vanish,
            sprites=sprites,
            origin=center,
            rotate_start=block.start + 0.02 if rotated else 0.0,
            rotate_duration=rotate_duration,
            rotate_from=0.0,
            rotate_to=settings.rotate_angle * direction if rotated else 0.0,
        )

    # ------------------------------------------------------------------ #
    # Режим 2: разброс слов
    # ------------------------------------------------------------------ #
    def _build_scatter(self, index: int) -> Visual | None:
        assert self._lyrics is not None
        line = self._lyrics.lines[index]
        settings = self._settings
        words = [word for word in line.words if word.text.strip()][: settings.max_words]
        if not words:
            return None

        rng = random.Random(zlib.crc32(f"{self._track_key}:{index}".encode("utf-8")))
        area = self._area()
        if area.width() <= 40 or area.height() <= 40:
            return None

        count = len(words)
        cols = 4 if count <= 8 else 5
        rows = 3 if count <= 12 else 4
        cells = [(col, row) for row in range(rows) for col in range(cols)]
        rng.shuffle(cells)
        cell_w = area.width() / cols
        cell_h = area.height() / rows

        end = line.end if line.end > line.start else line.start + 4.0
        vanish = end + settings.hold_extra

        accent_palette = [QColor(value) for value in settings.palette]
        placed: list[tuple[float, float, float, float]] = []
        sprites: list[Sprite] = []

        for word, (col, row) in zip(words, cells):
            angle = self._pick_angle(rng)
            size = self._unit_h * rng.uniform(settings.font_scale_min, settings.font_scale_max)
            if count <= 3:
                size *= 1.25
            size *= rng.uniform(0.85, 1.1)
            size = max(
                12.0,
                min(
                    size,
                    cell_w * 1.02 / max(1.0, 0.56 * len(word.text)),
                    cell_h * 0.8,
                ),
            )

            path, width, height, widths, bbox = self._make_word(word.text, size, angle)
            radius_x, radius_y = width / 2.0, height / 2.0

            x = y = 0.0
            for _ in range(18):
                x = area.left() + (col + rng.uniform(0.2, 0.8)) * cell_w
                y = area.top() + (row + rng.uniform(0.2, 0.8)) * cell_h
                x = min(max(x, area.left() + radius_x), area.right() - radius_x)
                y = min(max(y, area.top() + radius_y), area.bottom() - radius_y)
                if all(
                    abs(x - other_x) > 0.62 * (radius_x + other_rx)
                    or abs(y - other_y) > 0.62 * (radius_y + other_ry)
                    for other_x, other_y, other_rx, other_ry in placed
                ):
                    break
            placed.append((x, y, radius_x, radius_y))

            sprites.append(
                Sprite(
                    path=path,
                    x=x,
                    y=y,
                    angle=angle,
                    appear=max(word.start, line.start),
                    vanish=vanish,
                    phase=rng.uniform(0.0, math.tau),
                    size=size,
                    text=word.text,
                    widths=widths,
                    bbox=bbox,
                    type_duration=self._type_duration(word.text, 0.55),
                    slide_angle=rng.uniform(0.0, math.tau),
                    slide_dist=rng.uniform(14.0, 40.0),
                    spin=rng.uniform(-14.0, 14.0),
                    accent=rng.choice(accent_palette) if rng.random() < 0.3 else None,
                )
            )

        return Visual(index=index, start=line.start, end=end, vanish=vanish, sprites=sprites)

    def _pick_angle(self, rng: random.Random) -> float:
        limit = self._settings.rotation_max
        if limit <= 0:
            return 0.0
        angle = rng.uniform(-limit, limit)
        for _ in range(6):
            if abs(angle) > max(5.0, limit * 0.2):
                break
            angle = rng.uniform(-limit, limit)
        return angle

    def _type_duration(self, text: str, cap: float) -> float:
        if not self._settings.typing or not text:
            return 0.0
        return max(0.12, min(cap, len(text) / max(1.0, self._settings.type_speed)))

    def _make_word(
        self,
        text: str,
        size: float,
        angle: float,
    ) -> tuple[QPainterPath, float, float, list[float], QRectF]:
        font = QFont(self._family)
        font.setPixelSize(max(8, int(round(size))))
        font.setWeight(self._weight)
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)

        metrics = QFontMetricsF(font)
        width = metrics.horizontalAdvance(text)
        path = QPainterPath()
        path.addText(-width / 2.0, (metrics.ascent() - metrics.descent()) / 2.0, font, text)
        widths = [metrics.horizontalAdvance(text[:length]) for length in range(len(text) + 1)]
        bbox = path.boundingRect()
        box = QTransform().rotate(angle).mapRect(bbox)
        return path, box.width(), box.height(), widths, bbox

    # ------------------------------------------------------------------ #
    # Анимация / отрисовка
    # ------------------------------------------------------------------ #
    def _sprite_alpha(self, sprite: Sprite) -> float:
        if self._position is None:
            return 0.0
        position = self._position
        if position < sprite.appear or position >= sprite.vanish:
            return 0.0
        settings = self._settings
        incoming = (position - sprite.appear) / max(0.02, settings.fade_in)
        outgoing = (sprite.vanish - position) / max(0.02, settings.fade_out)
        return max(0.0, min(incoming * 1.6, outgoing, 1.0))

    def _has_visible(self) -> bool:
        if self._position is None:
            return False
        return any(
            self._sprite_alpha(sprite) > 0.01
            for visual in self._visuals
            for sprite in visual.sprites
        )

    @staticmethod
    def _block_angle(visual: Visual, position: float) -> float:
        if not visual.rotate_duration:
            return visual.rotate_to
        progress = _clamp01((position - visual.rotate_start) / visual.rotate_duration)
        return visual.rotate_from + (visual.rotate_to - visual.rotate_from) * _ease_in_out_cubic(progress)

    def paintEvent(self, event):  # noqa: N802 (Qt API)
        toast_alpha = self._toast_alpha()
        progress = self._progress_visible()
        has_visuals = self._position is not None and bool(self._visuals)
        if not has_visuals and not toast_alpha and not progress:
            return

        settings = self._settings
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        if has_visuals:
            for visual in sorted(self._visuals, key=lambda item: item.index):
                painter.save()
                if visual.origin is not None:
                    painter.translate(visual.origin)
                    painter.rotate(self._block_angle(visual, self._position))
                    breathe = 1.0 + 0.008 * math.sin(self._position * 0.8 + visual.index)
                    painter.scale(breathe, breathe)
                for sprite in visual.sprites:
                    self._paint_sprite(painter, sprite)
                painter.restore()

        if progress:
            self._paint_progress(painter)
        if toast_alpha > 0.0:
            self._paint_toast(painter, toast_alpha)

        painter.end()

    # ------------------------------------------------------------------ #
    # Плашка и полоска прогресса
    # ------------------------------------------------------------------ #
    def _paint_progress(self, painter: QPainter) -> None:
        settings = self._settings
        position = self._position or 0.0
        fraction = _clamp01(position / self._duration) if self._duration > 0 else 0.0

        width = self.width() * max(0.15, min(0.85, settings.progress_width))
        height = max(3.0, self._unit_h * 0.0038)
        radius = height / 2.0
        x = (self.width() - width) / 2.0
        y = self.height() - self.height() * 0.085

        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 90))
        painter.drawRoundedRect(QRectF(x, y, width, height), radius, radius)

        filled = max(height, width * fraction)
        if fraction > 0.0:
            accent = QColor(settings.palette[0]) if settings.palette else QColor(settings.outline_color)
            accent.setAlpha(240)
            painter.setBrush(accent)
            painter.drawRoundedRect(QRectF(x, y, filled, height), radius, radius)

            knob = QColor(settings.outline_color)
            knob.setAlpha(245)
            painter.setBrush(knob)
            painter.drawEllipse(
                QPointF(x + filled - radius * 0.2, y + radius),
                radius * 1.25,
                radius * 1.25,
            )
        painter.restore()

    def _paint_toast(self, painter: QPainter, alpha: float) -> None:
        settings = self._settings
        text = self._toast_text
        if not text:
            return

        size = max(15, int(self._unit_h * 0.026))
        font = QFont(self._family)
        font.setPixelSize(size)
        font.setWeight(QFont.Weight.Bold)
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        metrics = QFontMetricsF(font)

        text_width = metrics.horizontalAdvance(text)
        pad_x = size * 0.95
        pad_y = size * 0.5
        width = text_width + pad_x * 2.0
        height = metrics.height() + pad_y * 2.0
        x = (self.width() - width) / 2.0
        y = self.height() * 0.06 - (1.0 - alpha) * size * 0.9

        accent = QColor(settings.palette[0]) if settings.palette else QColor(settings.outline_color)
        accent.setAlpha(220)

        painter.save()
        painter.setOpacity(alpha)
        painter.setPen(QPen(accent, max(1.5, size * 0.055)))
        painter.setBrush(QColor(8, 10, 16, 195))
        painter.drawRoundedRect(QRectF(x, y, width, height), height / 2.0, height / 2.0)

        painter.setPen(QColor("#ffffff"))
        painter.setFont(font)
        painter.drawText(QRectF(x, y, width, height), Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()

    def _ensure_pixmap(self, sprite: Sprite) -> QPixmap:
        """Один раз рисуем текст со свечением в картинку — дальше только выводим её."""
        if sprite.pixmap is not None:
            return sprite.pixmap

        settings = self._settings
        bbox = sprite.bbox if sprite.bbox is not None else sprite.path.boundingRect()
        sprite.bbox = bbox

        outline_width = (
            max(settings.outline_min, sprite.size * settings.outline_scale)
            if settings.outline
            else 0.0
        )
        glow_width = 0.0
        if settings.glow and settings.glow_layers > 0:
            widest = _GLOW[min(settings.glow_layers, len(_GLOW)) - 1][0] * 2.0
            glow_width = sprite.size * widest
        pad = glow_width / 2.0 + outline_width + 6.0
        rect = bbox.adjusted(-pad, -pad, pad, pad)

        density = 1.5
        pixmap = QPixmap(
            max(1, int(math.ceil(rect.width() * density))),
            max(1, int(math.ceil(rect.height() * density))),
        )
        pixmap.fill(Qt.GlobalColor.transparent)

        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.scale(density, density)
        painter.translate(-rect.left(), -rect.top())

        if settings.shadow:
            painter.save()
            painter.translate(settings.shadow_dx, settings.shadow_dy)
            painter.fillPath(sprite.path, QColor(0, 0, 0, settings.shadow_alpha))
            painter.restore()

        if settings.glow and settings.glow_layers > 0:
            glow_color = QColor(settings.glow_color)
            halo = QColor(sprite.accent) if sprite.accent is not None else glow_color
            for layer, (width_factor, layer_alpha) in enumerate(_GLOW[: settings.glow_layers]):
                color = QColor(halo)
                if layer and sprite.accent is not None:
                    # Внутренние слои подсветки возвращаем к белому — так читаемее.
                    color = QColor(glow_color)
                color.setAlpha(int(_clamp01(layer_alpha / 255.0 * settings.glow_strength) * 255))
                pen = QPen(color)
                pen.setWidthF(max(1.0, sprite.size * width_factor * 2.0))
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.strokePath(sprite.path, pen)

        if settings.outline:
            color = QColor(settings.outline_color)
            color.setAlpha(settings.outline_alpha)
            pen = QPen(color)
            pen.setWidthF(outline_width)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.strokePath(sprite.path, pen)

        painter.fillPath(sprite.path, QColor(settings.fill_color))
        painter.end()

        sprite.pixmap = pixmap
        sprite.pix_scale = density
        sprite.pix_offset = QPointF(rect.left(), rect.top())
        sprite.pix_size = QSizeF(rect.width(), rect.height())
        return pixmap

    def _paint_sprite(
        self,
        painter: QPainter,
        sprite: Sprite,
    ) -> None:
        assert self._position is not None
        position = self._position
        alpha = self._sprite_alpha(sprite)
        if alpha <= 0.01:
            return

        settings = self._settings
        age = position - sprite.appear
        animate = settings.animate
        progress = _clamp01(age / 0.34) if animate else 1.0
        eased = _ease_out_back(progress) if animate else 1.0
        scale = 0.72 + 0.28 * eased if animate else 1.0

        slide = (1.0 - _ease_out_cubic(progress)) * sprite.slide_dist if animate else 0.0
        offset_x = math.cos(sprite.slide_angle) * slide
        offset_y = math.sin(sprite.slide_angle) * slide

        drift = math.sin(position * 0.9 + sprite.phase) * settings.drift
        wobble = math.sin(position * 0.7 + sprite.phase) * 1.5 if settings.animate else 0.0
        spin = (1.0 - eased) * sprite.spin if animate else 0.0

        painter.save()
        painter.setOpacity(alpha)
        painter.translate(sprite.x + offset_x, sprite.y + offset_y + drift)
        painter.rotate(sprite.angle + spin + wobble)
        painter.scale(scale, scale)

        pixmap = self._ensure_pixmap(sprite)
        bbox = sprite.bbox if sprite.bbox is not None else sprite.path.boundingRect()
        offset = sprite.pix_offset or QPointF(0.0, 0.0)
        pix_size = sprite.pix_size or QSizeF(1.0, 1.0)

        typed_width: float | None = None
        if settings.typing and sprite.text and sprite.type_duration > 0.0:
            type_progress = _clamp01(age / sprite.type_duration)
            if type_progress < 1.0:
                count = int(type_progress * len(sprite.text))
                typed_width = (
                    sprite.widths[min(count, len(sprite.widths) - 1)] if count > 0 else 0.0
                )

        if typed_width is None:
            painter.drawPixmap(
                QRectF(offset, pix_size),
                pixmap,
                QRectF(0.0, 0.0, float(pixmap.width()), float(pixmap.height())),
            )
        elif typed_width > 0.0:
            left_pad = bbox.left() - offset.x()
            visible_width = min(pix_size.width(), typed_width + left_pad)
            source_width = min(float(pixmap.width()), visible_width * sprite.pix_scale)
            painter.drawPixmap(
                QRectF(offset.x(), offset.y(), visible_width, pix_size.height()),
                pixmap,
                QRectF(0.0, 0.0, source_width, float(pixmap.height())),
            )

        # Короткая вспышка в момент появления (когда текст не печатается).
        if not settings.typing and settings.flash and age < 0.22:
            flash_color = (
                QColor(sprite.accent) if sprite.accent is not None else QColor(255, 255, 255)
            )
            flash_color.setAlpha(int(150 * (1.0 - age / 0.22)))
            painter.fillPath(sprite.path, flash_color)

        # Мигающий курсор «печатной машинки».
        if (
            settings.caret
            and settings.typing
            and sprite.text
            and sprite.type_duration > 0.0
            and age < sprite.type_duration
            and int(age * 7.0) % 2 == 0
        ):
            typed = sprite.widths[
                min(int(_clamp01(age / sprite.type_duration) * len(sprite.text)), len(sprite.widths) - 1)
            ]
            caret_color = QColor(settings.outline_color)
            caret_color.setAlpha(settings.outline_alpha)
            caret_width = max(2.0, sprite.size * 0.07)
            painter.fillRect(
                QRectF(bbox.left() + typed, bbox.top(), caret_width, bbox.height()),
                caret_color,
            )

        painter.restore()
