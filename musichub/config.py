"""Настройки MusicHub: значения по умолчанию + чтение/запись config.json."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

log = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = APP_DIR / "config.json"

# Акцентные цвета для вспышек (основной текст чёрный, обводка белая).
ACCENT_PALETTE = [
    "#ff3b3b",
    "#3bd4ff",
    "#ffd23b",
    "#7dff6b",
    "#c77dff",
    "#ff8a3b",
    "#5b8cff",
]

FONTS = ["Minecraft Rus", "Segoe UI Black", "Bahnschrift", "Impact"]

# Пресеты внешнего вида: меняют цвета текста, обводки, свечения и акцентов.
THEMES: dict[str, dict[str, object]] = {
    "ink": {
        "label": "Чернила",
        "fill_color": "#000000",
        "outline_color": "#ffffff",
        "outline_alpha": 245,
        "glow_color": "#ffffff",
        "glow_strength": 1.0,
        "palette": [
            "#ff3b3b",
            "#3bd4ff",
            "#ffd23b",
            "#7dff6b",
            "#c77dff",
            "#ff8a3b",
            "#5b8cff",
        ],
    },
    "neon": {
        "label": "Неон",
        "fill_color": "#03111a",
        "outline_color": "#00e5ff",
        "outline_alpha": 255,
        "glow_color": "#00e5ff",
        "glow_strength": 1.3,
        "palette": ["#00e5ff", "#ff2bd6", "#7cff00", "#ffd400", "#7a5cff"],
    },
    "paper": {
        "label": "Бумага",
        "fill_color": "#ffffff",
        "outline_color": "#000000",
        "outline_alpha": 250,
        "glow_color": "#000000",
        "glow_strength": 0.9,
        "palette": ["#ff3b3b", "#1e4d5c", "#2b2a6e", "#3f2a4d", "#5c1633"],
    },
    "acid": {
        "label": "Кислота",
        "fill_color": "#000000",
        "outline_color": "#b6ff00",
        "outline_alpha": 255,
        "glow_color": "#b6ff00",
        "glow_strength": 1.2,
        "palette": ["#b6ff00", "#00ffc3", "#ff00a8", "#ffe600", "#9d4dff"],
    },
}


def data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    path = Path(base) / "MusicHub"
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class Settings:
    # ---- режим ----
    layout_mode: str = "lines"  # "lines" (строки + поворот) | "scatter" (разброс слов)
    lines_per_block: int = 3
    block_max_width: float = 0.88  # ширина блока как доля высоты экрана
    rotate_mode: str = "alternate"  # "alternate" | "every" | "none"
    rotate_duration: float = 1.1
    rotate_angle: float = 90.0

    # ---- анимация текста ----
    typing: bool = True  # текст печатается по буквам
    type_speed: float = 30.0  # символов в секунду
    type_max: float = 2.4  # максимум секунд на печать одной строки
    caret: bool = True  # мигающий курсор при печати

    # ---- шрифт ----
    font_family: str = "system"  # "system" | точное имя шрифта
    font_weight: str = "bold"  # normal | medium | demibold | bold | black
    font_size: float = 0.085  # для режима строк: предел размера, доля высоты экрана
    font_scale_min: float = 0.045  # для разброса: доля высоты экрана
    font_scale_max: float = 0.115
    rotation_max: float = 28.0  # для разброса: максимальный угол
    max_words: int = 14

    # ---- цвета ----
    theme: str = "ink"  # ink | neon | paper | acid
    fill_color: str = "#000000"
    outline: bool = True
    outline_color: str = "#ffffff"
    outline_alpha: int = 245
    outline_scale: float = 0.055  # толщина обводки как доля кегля
    outline_min: float = 1.8
    palette: list[str] = field(default_factory=lambda: list(ACCENT_PALETTE))

    # ---- эффекты ----
    glow: bool = True
    glow_color: str = "#ffffff"
    glow_strength: float = 1.0
    glow_layers: int = 3
    flash: bool = True
    animate: bool = True
    shadow: bool = False
    shadow_alpha: int = 60
    shadow_dx: float = 3.0
    shadow_dy: float = 4.0
    drift: float = 2.5
    opacity: float = 1.0

    # ---- тайминги ----
    hold_extra: float = 0.8  # сколько строка живёт после своего конца
    fade_in: float = 0.18
    fade_out: float = 0.45
    fps: int = 60
    horizontal_margin: float = 0.035
    vertical_margin: float = 0.05

    # ---- фишки ----
    toast: bool = True  # плашка с названием трека при переключении
    toast_duration: float = 4.5  # сколько секунд висит плашка
    progress_bar: bool = True  # полоска прогресса песни внизу экрана
    progress_width: float = 0.42  # ширина полоски как доля экрана
    hotkeys: bool = True  # глобальные горячие клавиши

    # ---- поведение ----
    hide_after_pause: float = 10.0
    poll_interval: float = 0.5
    ynison_interval: float = 2.5
    allow_any_source: bool = False
    yandex_token: str | None = None
    cache_lyrics: bool = True
    log_level: str = "INFO"


def apply_theme(settings: Settings, name: str) -> str:
    """Применяет цветовой пресет. Возвращает фактическое имя темы."""
    theme = THEMES.get(name) or THEMES["ink"]
    for key, value in theme.items():
        if key == "label":
            continue
        setattr(settings, key, list(value) if isinstance(value, list) else value)
    settings.theme = name if name in THEMES else "ink"
    return settings.theme


def load_settings(path: Path = CONFIG_PATH) -> Settings:
    settings = Settings()
    if not path.exists():
        save_settings(settings, path)
        return settings
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        log.warning("Не удалось прочитать %s: %s", path, exc)
        return settings

    known = {f.name for f in fields(Settings)}
    values = {k: v for k, v in raw.items() if k in known}
    for key, value in values.items():
        setattr(settings, key, value)

    # Мягкая валидация: не даём конфигу сломать рендер.
    settings.layout_mode = "scatter" if settings.layout_mode == "scatter" else "lines"
    settings.theme = settings.theme if settings.theme in THEMES else "ink"
    settings.rotate_mode = (
        settings.rotate_mode if settings.rotate_mode in ("alternate", "every", "none") else "alternate"
    )
    settings.lines_per_block = max(1, min(6, int(settings.lines_per_block)))
    settings.font_scale_min = max(0.008, float(settings.font_scale_min))
    settings.font_scale_max = max(settings.font_scale_min, float(settings.font_scale_max))
    settings.font_size = max(0.01, min(0.5, float(settings.font_size)))
    settings.fps = max(5, min(144, int(settings.fps)))
    settings.type_speed = max(5.0, min(120.0, float(settings.type_speed)))
    settings.type_max = max(0.2, min(10.0, float(settings.type_max)))
    settings.toast_duration = max(1.0, min(15.0, float(settings.toast_duration)))
    settings.progress_width = max(0.1, min(0.9, float(settings.progress_width)))
    settings.rotation_max = max(0.0, min(180.0, float(settings.rotation_max)))
    settings.max_words = max(1, int(settings.max_words))
    settings.glow_layers = max(0, min(4, int(settings.glow_layers)))
    settings.outline_scale = max(0.0, float(settings.outline_scale))
    if not settings.palette:
        settings.palette = list(ACCENT_PALETTE)
    return settings


def save_settings(settings: Settings, path: Path = CONFIG_PATH) -> None:
    try:
        path.write_text(
            json.dumps(asdict(settings), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        log.warning("Не удалось сохранить %s: %s", path, exc)
