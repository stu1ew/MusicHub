"""Точка входа MusicHub.

    python main.py            — обычный запуск (оверлей + трей)
    python main.py --demo     — демо без музыки (проверить визуал)
    python main.py --probe    — диагностика: что за трек и нашёлся ли текст
    python main.py --smoke 5  — самостоятельно закрыться через 5 секунд
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from pathlib import Path

from musichub.config import Settings, data_dir, load_settings
from musichub.models import TrackSnapshot


def _setup_logging(level: str, console: bool = True) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    class _RedactToken(logging.Filter):
        pattern = re.compile(r"(OAuth\s+|Bearer\s+)[A-Za-z0-9_\-.]+")

        def filter(self, record: logging.LogRecord) -> bool:
            if isinstance(record.msg, str):
                record.msg = self.pattern.sub(r"\1***", record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self.pattern.sub(r"\1***", arg) if isinstance(arg, str) else arg
                    for arg in record.args
                )
            return True

    handlers: list[logging.Handler] = []
    log_file = data_dir() / "musichub.log"
    try:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    except OSError:
        pass
    if console:
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(
            logging.Formatter("%(asctime)s  %(levelname)-7s %(name)s: %(message)s")
        )
        handlers.append(stream)

    for handler in handlers:
        handler.addFilter(_RedactToken())

    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s  %(levelname)-7s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    # Сторонние библиотеки не должны сливать токен и мусорить в лог.
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("yandex_music").setLevel(logging.WARNING)


def _probe(settings: Settings, seconds: float) -> int:
    """Показывает, что видит программа: источник, трек, текст."""
    from musichub.lyrics import LyricsService
    from musichub.sources import TrackMonitor

    monitor = TrackMonitor(settings)
    monitor.start()
    deadline = time.time() + seconds
    seen: TrackSnapshot | None = None
    while time.time() < deadline:
        snapshot = monitor.latest()
        if snapshot is not None:
            seen = snapshot
            break
        time.sleep(0.25)

    print("->", monitor.describe())
    if seen is None:
        print("Нечего показывать: включи музыку в Яндекс Музыке и повтори.")
        monitor.stop()
        return 1

    print(f"Трек: {seen.artist} — {seen.title}")
    print(f"Длительность: {seen.duration:.1f} c, позиция: {seen.position:.1f} c")
    print(f"Источник: {seen.source}, track_id: {seen.track_id}")

    service = LyricsService()
    started = time.time()
    lyrics = service.fetch(seen)
    took = time.time() - started
    if lyrics is None:
        print(f"Синхронный текст не найден (за {took:.1f} c).")
        monitor.stop()
        return 2

    print(f"Текст найден за {took:.1f} c, строк: {len(lyrics.lines)}")
    index = max(0, lyrics.index_at(seen.position))
    for line in lyrics.lines[index : index + 5]:
        print(f"  [{line.start:7.2f}] {line.text}")
    monitor.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MusicHub — текст песни поверх всех окон")
    parser.add_argument("--demo", action="store_true", help="демо-режим без музыки")
    parser.add_argument("--probe", nargs="?", const=8.0, type=float,
                        help="диагностика источника и текста")
    parser.add_argument("--smoke", type=float, default=None,
                        help="закрыться через N секунд (для тестов)")
    parser.add_argument("--no-tray", action="store_true", help="без значка в трее")
    parser.add_argument("--mode", choices=["lines", "scatter"], default=None,
                        help="режим отображения текста")
    parser.add_argument("--debug", action="store_true", help="подробный лог")
    parser.add_argument("--config", type=Path, default=None, help="путь к config.json")
    args = parser.parse_args(argv)

    settings = load_settings(args.config) if args.config else load_settings()
    if args.mode:
        settings.layout_mode = args.mode
    if args.debug:
        settings.log_level = "DEBUG"
    _setup_logging(settings.log_level, console=args.probe is not None)

    if args.probe is not None:
        return _probe(settings, args.probe)

    from musichub.app import run

    return run(settings, demo=args.demo, tray=not args.no_tray, smoke=args.smoke)


if __name__ == "__main__":
    raise SystemExit(main())
