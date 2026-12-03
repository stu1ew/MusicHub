"""Синхронные тексты: LRCLIB, разбор LRC, кэш на диске."""

from __future__ import annotations

import difflib
import json
import logging
import re
import time
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path

import requests

from .config import data_dir
from .models import TrackSnapshot, normalize_text

log = logging.getLogger(__name__)

LRCLIB_BASE = "https://lrclib.net/api"
USER_AGENT = "MusicHub/1.0 (local lyric overlay)"

_LINE_TS = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_WORD_TS = re.compile(r"<(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?>")


# --------------------------------------------------------------------------- #
# Модель
# --------------------------------------------------------------------------- #
@dataclass
class TimedWord:
    text: str
    start: float
    end: float


@dataclass
class LyricLine:
    start: float
    end: float
    words: list[TimedWord] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


@dataclass
class SyncedLyrics:
    lines: list[LyricLine]
    duration: float
    origin: str = ""

    @property
    def starts(self) -> list[float]:
        return [line.start for line in self.lines]

    def index_at(self, position: float) -> int:
        if not self.lines:
            return -1
        index = bisect_right(self.starts, position + 0.001) - 1
        return index if index >= 0 else -1


# --------------------------------------------------------------------------- #
# LRC
# --------------------------------------------------------------------------- #
def _seconds(minutes: str, seconds: str, fraction: str | None) -> float:
    value = int(minutes) * 60 + int(seconds)
    if fraction:
        value += int(fraction) / (10 ** len(fraction))
    return float(value)


def _split_words(text: str) -> list[str]:
    return [chunk for chunk in re.split(r"\s+", text.strip()) if chunk]


def _distribute(words: list[str], start: float, end: float) -> list[TimedWord]:
    """Равномерно растягивает слова между двумя моментами (пропорционально длине)."""
    if not words:
        return []
    end = max(end, start + 0.25)
    weights = [max(1, len(word)) for word in words]
    total = float(sum(weights))
    span = end - start
    cursor = start
    result: list[TimedWord] = []
    for word, weight in zip(words, weights):
        length = span * weight / total
        result.append(TimedWord(word, cursor, cursor + length))
        cursor += length
    return result


def parse_lrc(raw: str, duration: float) -> SyncedLyrics:
    """Разбирает обычный и расширенный (word-level) LRC."""
    entries: list[tuple[float, str]] = []
    for line in raw.splitlines():
        stamps = list(_LINE_TS.finditer(line))
        if not stamps:
            continue
        content = _LINE_TS.sub("", line)
        for stamp in stamps:
            entries.append((_seconds(*stamp.groups()), content))

    if not entries:
        return SyncedLyrics([], duration, "lrc")

    entries.sort(key=lambda item: item[0])
    # Убираем дубли одного и того же момента (переводы, повторы тегов).
    deduped: list[tuple[float, str]] = []
    for moment, content in entries:
        if deduped and abs(deduped[-1][0] - moment) < 0.03:
            continue
        deduped.append((moment, content))

    lines: list[LyricLine] = []
    for index, (moment, content) in enumerate(deduped):
        next_start = deduped[index + 1][0] if index + 1 < len(deduped) else max(
            duration or 0.0, moment + 6.0
        )
        words = _words_from_content(content, moment, next_start)
        lines.append(LyricLine(moment, next_start, words))
    return SyncedLyrics(lines, duration, "lrc")


def _words_from_content(content: str, start: float, end: float) -> list[TimedWord]:
    """Если внутри строки есть <таймкоды> — используем их, иначе делим по длине."""
    marks = list(_WORD_TS.finditer(content))
    if not marks:
        # Без word-таймкодов: слова проявляются в первые ~80% строки,
        # чтобы последнее слово успело пожить на экране.
        spread_end = start + max(0.5, (end - start) * 0.8)
        return _distribute(_split_words(content), start, spread_end)

    result: list[TimedWord] = []
    for index, mark in enumerate(marks):
        word_start = _seconds(*mark.groups())
        segment_end = (
            _seconds(*marks[index + 1].groups()) if index + 1 < len(marks) else end
        )
        segment = content[
            mark.end() : marks[index + 1].start() if index + 1 < len(marks) else len(content)
        ]
        result.extend(_distribute(_split_words(segment), word_start, segment_end))

    # Текст до первого таймкода тоже не теряем.
    if marks[0].start() > 0:
        preamble = _split_words(content[: marks[0].start()])
        result = _distribute(preamble, start, _seconds(*marks[0].groups())) + result
    return result


# --------------------------------------------------------------------------- #
# LRCLIB
# --------------------------------------------------------------------------- #
def _duration_penalty(item: dict, duration: float) -> float:
    item_duration = item.get("duration") or 0
    if not duration or not item_duration:
        return 0.0
    return min(3.0, abs(item_duration - duration) / 4.0)


def _similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, normalize_text(a), normalize_text(b)).ratio()


class LyricsService:
    """Ищет синхронный текст и кэширует его, чтобы не дёргать сеть повторно."""

    def __init__(self, cache_file: Path | None = None, enabled: bool = True):
        self.enabled = enabled
        self.cache_file = cache_file or (data_dir() / "lyrics_cache.json")
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self._cache: dict[str, dict] = self._load_cache()
        self._dirty = False
        self._last_save = 0.0

    # -- кэш ---------------------------------------------------------------
    def _load_cache(self) -> dict[str, dict]:
        try:
            raw = json.loads(self.cache_file.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_cache(self) -> None:
        if not self._dirty:
            return
        try:
            self.cache_file.write_text(
                json.dumps(self._cache, ensure_ascii=False), encoding="utf-8"
            )
            self._dirty = False
            self._last_save = time.time()
        except OSError as exc:
            log.warning("Не удалось сохранить кэш текстов: %s", exc)

    # -- API ---------------------------------------------------------------
    def _get(self, path: str, params: dict) -> dict | list | None:
        try:
            response = self.session.get(
                LRCLIB_BASE + path, params={k: v for k, v in params.items() if v}, timeout=8
            )
        except requests.RequestException as exc:
            log.warning("LRCLIB недоступен: %s", exc)
            return None
        if response.status_code == 404:
            return None
        if not response.ok:
            log.warning("LRCLIB %s -> %s", path, response.status_code)
            return None
        try:
            return response.json()
        except ValueError:
            return None

    def fetch(self, track: TrackSnapshot, force: bool = False) -> SyncedLyrics | None:
        if not self.enabled:
            return None

        cached = None if force else self._cache.get(track.key)
        if cached is not None:
            if cached.get("lrc"):
                return parse_lrc(cached["lrc"], track.duration)
            if time.time() - cached.get("ts", 0) < 1800:
                return None

        lrc = self._request(track)
        self._cache[track.key] = {
            "lrc": lrc,
            "ts": time.time(),
            "title": track.title,
            "artist": track.artist,
        }
        self._dirty = True
        if time.time() - self._last_save > 20:
            self._save_cache()

        return parse_lrc(lrc, track.duration) if lrc else None

    def _request(self, track: TrackSnapshot) -> str | None:
        artists = [a for a in track.artists if a][:2]
        base = {"track_name": track.title, "duration": int(track.duration) or None}

        for artist in artists:
            data = self._get(
                "/get", dict(base, artist_name=artist, album_name=track.album or None)
            )
            if isinstance(data, dict) and data.get("syncedLyrics"):
                log.info("Текст найден (get): %s — %s", data.get("artistName"), data.get("trackName"))
                return data["syncedLyrics"]

        candidates: list[dict] = []
        for artist in artists or [""]:
            data = self._get("/search", {"track_name": track.title, "artist_name": artist})
            if isinstance(data, list):
                candidates.extend(item for item in data if item.get("syncedLyrics"))

        if not candidates:
            query = f"{track.title} {artists[0] if artists else ''}".strip()
            data = self._get("/search", {"q": query})
            if isinstance(data, list):
                candidates.extend(item for item in data if item.get("syncedLyrics"))

        if not candidates:
            log.info("Синхронного текста нет: %s — %s", track.artist, track.title)
            return None

        def score(item: dict) -> float:
            title = _similarity(item.get("trackName", ""), track.title)
            artist = max(
                (_similarity(item.get("artistName", ""), a) for a in artists or [""]),
                default=0.0,
            )
            return title * 2.0 + artist * 1.5 - _duration_penalty(item, track.duration)

        best = max(candidates, key=score)
        if score(best) < 1.0:
            log.info("Совпадение слабое (%.2f), пропускаю: %s", score(best), track.title)
            return None
        log.info("Текст найден (search): %s — %s", best.get("artistName"), best.get("trackName"))
        return best.get("syncedLyrics")

    def warm_up(self) -> None:
        """Небольшая загрузка кэша/соединения в фоновом потоке."""
        try:
            self.session.get("https://lrclib.net/api/ping", timeout=5)
        except requests.RequestException:
            pass
