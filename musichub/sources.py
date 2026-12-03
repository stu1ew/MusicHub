"""Источники «что играет сейчас»: Ynison (Яндекс Музыка) и GSMTC (Windows)."""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Settings, data_dir
from .models import TrackSnapshot, normalize_text

log = logging.getLogger(__name__)

YNISON_INTERVAL = 2.5
SMTC_INTERVAL = 0.7
STALE_PLAYING = 6.0


def _read_token(settings: Settings) -> str | None:
    if settings.yandex_token:
        return settings.yandex_token.strip()
    env = os.environ.get("MUSICHUB_YANDEX_TOKEN")
    if env:
        return env.strip()
    try:
        import keyring

        token = keyring.get_password("WinYandexMusicRPC", "token")
        if token:
            return token
    except Exception:  # keyring может отсутствовать — это не критично
        pass
    return None


def _device_id() -> str:
    path: Path = data_dir() / "device_id.txt"
    try:
        if path.exists():
            value = path.read_text(encoding="utf-8").strip()
            if value:
                return value
    except OSError:
        pass
    import uuid

    value = uuid.uuid4().hex
    try:
        path.write_text(value, encoding="utf-8")
    except OSError:
        pass
    return value


def _as_utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _elapsed_since(value: Any) -> float:
    moment = _as_utc(value)
    if moment is None:
        return 0.0
    delta = (datetime.now(timezone.utc) - moment).total_seconds()
    return delta if 0.0 <= delta < 600.0 else 0.0


def _looks_like_yandex(app_id: str) -> bool:
    app_id = (app_id or "").lower()
    return "yandex" in app_id or "яндекс" in app_id


# --------------------------------------------------------------------------- #
# Windows GSMTC
# --------------------------------------------------------------------------- #
class SmtcSource:
    """Читает Windows-медиасессии (работает для приложения и браузера)."""

    def __init__(self, allow_any: bool):
        self.allow_any = allow_any
        self._manager = None
        self._failed_at = 0.0
        self._next_poll = 0.0
        self.snapshot: TrackSnapshot | None = None

    async def poll(self, now: float) -> None:
        if now < self._next_poll:
            return
        self._next_poll = now + SMTC_INTERVAL

        if self._manager is None:
            if now - self._failed_at < 10:
                return
            try:
                from winsdk.windows.media.control import (
                    GlobalSystemMediaTransportControlsSessionManager as Manager,
                )

                self._manager = await Manager.request_async()
            except Exception as exc:
                self._failed_at = now
                log.debug("GSMTC недоступен: %s", exc)
                return

        try:
            sessions = self._manager.get_sessions()
        except Exception as exc:
            log.debug("Не удалось получить сессии GSMTC: %s", exc)
            self._manager = None
            return

        best: tuple[int, TrackSnapshot] | None = None
        for session in sessions:
            try:
                app_id = session.source_app_user_model_id or ""
                relevant = _looks_like_yandex(app_id)
                if not relevant and not self.allow_any:
                    continue

                info = await session.try_get_media_properties_async()
                title = (info.title or "").strip()
                if not title:
                    continue

                playback = session.get_playback_info()
                status = playback.playback_status if playback else 0
                duration, position = self._timeline(session)
                playing = int(status) == 4  # PLAYING

                snapshot = TrackSnapshot(
                    title=title,
                    artists=tuple(
                        part.strip()
                        for part in (info.artist or info.album_artist or "").split(",")
                        if part.strip()
                    ),
                    album=(info.album_title or "").strip(),
                    duration=duration,
                    position=position,
                    playing=playing,
                    source=f"smtc:{app_id or 'unknown'}",
                )
                rank = (2 if relevant else 0) + (1 if playing else 0)
                if best is None or rank > best[0]:
                    best = (rank, snapshot)
            except Exception as exc:
                log.debug("Ошибка чтения сессии: %s", exc)

        self.snapshot = best[1] if best else self.snapshot

    @staticmethod
    def _timeline(session) -> tuple[float, float]:
        try:
            timeline = session.get_timeline_properties()
        except Exception:
            return 0.0, 0.0
        if timeline is None:
            return 0.0, 0.0
        duration = timeline.end_time.total_seconds() if timeline.end_time else 0.0
        position = timeline.position.total_seconds() if timeline.position else 0.0
        position += _elapsed_since(timeline.last_updated_time)
        if duration:
            position = min(position, duration)
        return max(0.0, duration), max(0.0, position)


# --------------------------------------------------------------------------- #
# Ynison
# --------------------------------------------------------------------------- #
class YnisonSource:
    """Опрашивает Яндекс-протокол Ynison: даёт track_id и точную позицию."""

    def __init__(self, token: str | None):
        self.token = token
        self.snapshot: TrackSnapshot | None = None
        self._client_cls = None
        self._device_id = _device_id()
        self._meta_cache: dict[str, dict] = {}
        if token:
            try:
                from yandex_music.ynison import YnisonClientAsync

                self._client_cls = YnisonClientAsync
            except ImportError as exc:
                log.warning("Ynison недоступен (не хватает зависимостей): %s", exc)

    @property
    def available(self) -> bool:
        return bool(self.token and self._client_cls)

    async def poll(self) -> None:
        if not self.available:
            return
        client = self._client_cls(
            self.token,
            device_id=self._device_id,
            device_title="MusicHub",
            max_reconnect_attempts=1,
        )
        ready = asyncio.Event()
        client.on_state(lambda _state: ready.set())
        connection = asyncio.create_task(client.connect())
        state = None
        try:
            await asyncio.wait_for(ready.wait(), timeout=8)
            state = client.latest_state
        except Exception as exc:
            log.debug("Ynison: %s", exc)
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.disconnect(), timeout=2)
            for task in (connection, getattr(client, "_redirect_task", None)):
                if task is not None:
                    task.cancel()
            await asyncio.gather(
                *(t for t in (connection,) if t is not None), return_exceptions=True
            )

        if state is None:
            return
        try:
            snapshot = await self._snapshot_from_state(state)
        except Exception as exc:
            log.debug("Ynison: не удалось разобрать состояние: %s", exc)
            return
        self.snapshot = snapshot

    async def _snapshot_from_state(self, state) -> TrackSnapshot | None:
        from yandex_music.ynison.models.ynison_state import PlayablePlayableType

        queue = state.player_state.player_queue
        index = queue.current_playable_index
        if not 0 <= index < len(queue.playable_list):
            return None
        playable = queue.playable_list[index]
        if int(playable.playable_type) != int(PlayablePlayableType.TRACK):
            return None

        track_id = str(playable.playable_id)
        meta = await self._metadata(track_id)
        status = state.player_state.status
        duration = (status.duration_ms / 1000.0) or meta.get("duration", 0.0)
        position = max(0.0, status.progress_ms / 1000.0)
        if duration:
            position = min(position, duration)

        return TrackSnapshot(
            title=meta.get("title") or "",
            artists=tuple(meta.get("artists") or ()),
            album=meta.get("album") or "",
            duration=duration,
            position=position,
            playing=not status.paused,
            source="ynison",
            track_id=track_id,
            speed=status.playback_speed or 1.0,
        )

    async def _metadata(self, track_id: str) -> dict:
        cached = self._meta_cache.get(track_id)
        if cached:
            return cached

        def fetch() -> dict:
            from yandex_music import Client

            tracks = Client(token=self.token).tracks([track_id], timeout=6)
            if not tracks:
                return {}
            track = tracks[0]
            album = ""
            if getattr(track, "albums", None):
                album = track.albums[0].title or ""
            return {
                "title": track.title or "",
                "artists": [artist.name for artist in (track.artists or []) if artist.name],
                "album": album,
                "duration": (track.duration_ms or 0) / 1000.0,
            }

        try:
            meta = await asyncio.to_thread(fetch)
        except Exception as exc:
            log.debug("Ynison: метаданные %s не получены: %s", track_id, exc)
            meta = {}

        if meta:
            if len(self._meta_cache) > 256:
                self._meta_cache.pop(next(iter(self._meta_cache)))
            self._meta_cache[track_id] = meta
        return meta


# --------------------------------------------------------------------------- #
# Общий монитор
# --------------------------------------------------------------------------- #
class TrackMonitor:
    """Фоновый поток: сводит данные Ynison и GSMTC в один снимок."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self._lock = threading.Lock()
        self._snapshot: TrackSnapshot | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._thread_main, daemon=True, name="track-monitor")
        self._smtc = SmtcSource(settings.allow_any_source)
        self._ynison = YnisonSource(_read_token(settings))
        self._ynison_task: asyncio.Task | None = None
        self._ynison_next = 0.0
        self._misses = 0

    # -- публичный интерфейс ----------------------------------------------
    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def latest(self) -> TrackSnapshot | None:
        with self._lock:
            return self._snapshot

    def describe(self) -> str:
        with self._lock:
            snapshot = self._snapshot
        ynison = "есть токен" if self._ynison.available else "нет токена"
        if snapshot is None:
            return f"нет активного воспроизведения (Ynison: {ynison})"
        state = "играет" if snapshot.playing else "пауза"
        return (
            f"{snapshot.artist} — {snapshot.title} [{state}, "
            f"{snapshot.position:.0f}/{snapshot.duration:.0f}с, {snapshot.source}] "
            f"(Ynison: {ynison})"
        )

    # -- поток -------------------------------------------------------------
    def _thread_main(self) -> None:
        try:
            asyncio.run(self._amain())
        except Exception:
            log.exception("Монитор треков упал")

    async def _amain(self) -> None:
        log.info("Монитор запущен; Ynison: %s", "да" if self._ynison.available else "нет")
        while not self._stop.is_set():
            now = time.monotonic()
            if self._ynison.available and (
                self._ynison_task is None or self._ynison_task.done()
            ):
                if now >= self._ynison_next:
                    self._ynison_task = asyncio.create_task(self._poll_ynison())
                    self._ynison_next = now + self._settings.ynison_interval

            try:
                await self._smtc.poll(now)
            except Exception as exc:
                log.debug("Ошибка опроса GSMTC: %s", exc)

            self._publish(now)
            await asyncio.sleep(self._settings.poll_interval)

    async def _poll_ynison(self) -> None:
        try:
            await self._ynison.poll()
        except Exception as exc:
            log.debug("Ошибка опроса Ynison: %s", exc)
            self._ynison_next = time.monotonic() + 5.0

    def _publish(self, now: float) -> None:
        candidates = [
            snapshot
            for snapshot in (self._smtc.snapshot, self._ynison.snapshot)
            if snapshot is not None
        ]
        if not self._smtc.allow_any:
            candidates = [
                snapshot
                for snapshot in candidates
                if snapshot.source == "ynison" or _looks_like_yandex(snapshot.source)
            ]

        fresh: list[TrackSnapshot] = []
        for snapshot in candidates:
            age = now - snapshot.updated
            if snapshot.playing and age > STALE_PLAYING:
                continue
            if not snapshot.playing and age > 900:
                continue
            fresh.append(snapshot)

        chosen: TrackSnapshot | None = None
        if fresh:
            playing = [s for s in fresh if s.playing]
            chosen = self._choose(playing or fresh)

        with self._lock:
            self._snapshot = chosen
        if chosen is None:
            self._misses += 1
            if self._misses in (1, 60):
                log.info("Источник трека: %s", self.describe())
        else:
            self._misses = 0

    @staticmethod
    def _same_track(first: TrackSnapshot, second: TrackSnapshot) -> bool:
        title = normalize_text(first.title)
        other_title = normalize_text(second.title)
        if not title or not other_title:
            return False
        if title in other_title or other_title in title:
            return True
        ratio = difflib.SequenceMatcher(None, title, other_title).ratio()
        return ratio > 0.62

    def _choose(self, options: list[TrackSnapshot]) -> TrackSnapshot:
        """Ynison точнее по позиции, SMTC быстрее замечает смену трека."""
        smtc = next((s for s in options if s.source.startswith("smtc")), None)
        ynison = next((s for s in options if s.source == "ynison"), None)

        if smtc is not None and ynison is not None:
            if smtc.playing != ynison.playing:
                return smtc if smtc.playing else ynison
            if self._same_track(smtc, ynison):
                return ynison
            # Разные треки: доверяем тому, что обновился позже.
            return smtc if smtc.updated >= ynison.updated else ynison

        return ynison or smtc or options[0]


class DemoMonitor:
    """Синтетический трек для проверки визуала без музыки."""

    def __init__(self, lrc: str, duration: float):
        self._lrc = lrc
        self._duration = duration
        self._started = time.monotonic()

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def describe(self) -> str:
        return "демо-режим"

    @property
    def lyrics(self) -> str:
        return self._lrc

    def latest(self) -> TrackSnapshot:
        elapsed = time.monotonic() - self._started
        position = elapsed % self._duration
        return TrackSnapshot(
            title="Demo — Night Drive",
            artists=("MusicHub",),
            album="Demo",
            duration=self._duration,
            position=position,
            playing=True,
            source="demo",
        )
