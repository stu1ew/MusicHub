"""Модели данных: снимок трека и утилиты нормализации."""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass, field


def normalize_text(value: str) -> str:
    """Приводит строки к удобному для сравнения виду (кириллицу не теряем)."""
    value = unicodedata.normalize("NFKC", value or "").lower()
    value = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", value)
    value = re.sub(r"\b(feat|ft|prod|remaster(ed)?|version|radio edit)\b\.?", " ", value)
    value = re.sub(r"[^\w\s]", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


@dataclass(frozen=True)
class TrackSnapshot:
    """Что известно о текущем воспроизведении в конкретный момент."""

    title: str
    artists: tuple[str, ...] = ()
    album: str = ""
    duration: float = 0.0
    position: float = 0.0
    playing: bool = True
    source: str = ""
    track_id: str | None = None
    speed: float = 1.0
    updated: float = field(default_factory=time.monotonic)

    @property
    def artist(self) -> str:
        return ", ".join(a for a in self.artists if a)

    @property
    def key(self) -> str:
        """Стабильный ключ трека: по нему кэшируются тексты."""
        artist = normalize_text(self.artists[0]) if self.artists else ""
        duration = int(round(self.duration / 5.0) * 5) if self.duration else 0
        return f"{normalize_text(self.title)}|{artist}|{duration}"

    def position_at(self, now: float | None = None) -> float:
        if not self.playing:
            return max(0.0, self.position)
        now = time.monotonic() if now is None else now
        speed = self.speed or 1.0
        position = self.position + (now - self.updated) * speed
        if self.duration:
            position = min(position, self.duration)
        return max(0.0, position)
