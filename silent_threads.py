"""Общий блэклист thread_id где бот не запускает автотриггеры."""
import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)

_PATH = Path("/root/telegram_bot/Data/silent_threads.json")
_cache = None  # set[int] | None


def _load():
    global _cache
    if _cache is not None:
        return _cache
    try:
        data = json.loads(_PATH.read_text(encoding="utf-8"))
        _cache = {int(x) for x in data.get("ignored", [])}
        log.info("silent threads loaded: %d", len(_cache))
    except FileNotFoundError:
        _cache = set()
    except Exception as e:
        log.warning("silent_threads load failed: %r", e)
        _cache = set()
    return _cache


def is_silent(thread_id) -> bool:
    if thread_id is None:
        return False
    try:
        return int(thread_id) in _load()
    except (TypeError, ValueError):
        return False


def reload() -> None:
    global _cache
    _cache = None
