"""Персональные настройки доставки уведомлений NPCore.

Файл данных общий для dashboard и telegram-bot. Значения по умолчанию
совместимы с поведением, существовавшим до появления центра уведомлений.
"""
from __future__ import annotations

import copy
import fcntl
import json
import os
import tempfile
from pathlib import Path

PREFERENCES_PATH = Path("/root/telegram_bot/Data/notification_preferences.json")

DEFAULTS = {
    "birthday_enabled": True,
    "birthday_time": "",
    "birthday_days": [0, 1, 2, 3, 4, 7],
    "weekend_digest_time": "",
    "reminder_sound": True,
    "shared_sound": True,
    "quiet_days": [0, 1, 2, 3, 4, 5, 6],
    "quiet_escalated_sound": False,
    "shared_changes_enabled": True,
    "shared_manual_nudges_enabled": True,
    "shared_invites_enabled": True,
    "system_delivery_errors_enabled": True,
    "system_delivery_errors_sound": True,
}
BOOLEAN_FIELDS = {"birthday_enabled", "reminder_sound", "shared_sound",
                  "quiet_escalated_sound", "shared_changes_enabled",
                  "shared_manual_nudges_enabled", "shared_invites_enabled",
                  "system_delivery_errors_enabled", "system_delivery_errors_sound"}
TIME_FIELDS = {"birthday_time", "weekend_digest_time"}
DAYS_FIELDS = {"birthday_days", "quiet_days"}
ALLOWED_BIRTHDAY_DAYS = {0, 1, 2, 3, 4, 7}


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".notification-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def normalize_changes(changes: dict) -> dict:
    if not isinstance(changes, dict):
        raise ValueError("Ожидается объект настроек")
    unknown = set(changes) - set(DEFAULTS)
    if unknown:
        raise ValueError("Неизвестные параметры: " + ", ".join(sorted(unknown)))
    result = {}
    for key, value in changes.items():
        if key in BOOLEAN_FIELDS:
            if type(value) is not bool:
                raise ValueError("Ожидается переключатель: " + key)
        elif key in TIME_FIELDS:
            if not isinstance(value, str):
                raise ValueError("Некорректное время: " + key)
            if value:
                parts = value.split(":")
                if (len(parts) != 2 or not all(p.isdigit() and len(p) == 2 for p in parts)
                        or not 0 <= int(parts[0]) < 24 or not 0 <= int(parts[1]) < 60):
                    raise ValueError("Некорректное время: " + key)
        elif key in DAYS_FIELDS:
            allowed = ALLOWED_BIRTHDAY_DAYS if key == "birthday_days" else set(range(7))
            if (not isinstance(value, list) or any(type(day) is not int or day not in allowed for day in value)
                    or len(set(value)) != len(value) or len(value) > len(allowed)):
                raise ValueError("Некорректные дни: " + key)
            value = sorted(value)
        result[key] = value
    return result


def user_preferences(user_id: int, path: Path | None = None) -> dict:
    all_data = _read(path or PREFERENCES_PATH)
    values = all_data.get(str(int(user_id)))
    result = copy.deepcopy(DEFAULTS)
    if isinstance(values, dict):
        for key in DEFAULTS:
            if key in values:
                try:
                    result.update(normalize_changes({key: values[key]}))
                except ValueError:
                    pass
    return result


def update_preferences(user_id: int, changes: dict, path: Path | None = None) -> dict:
    path = path or PREFERENCES_PATH
    normalized = normalize_changes(changes)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        data = _read(path)
        uid = str(int(user_id))
        previous = data.get(uid)
        previous = previous if isinstance(previous, dict) else {}
        data[uid] = {**previous, **normalized}
        _write_atomic(path, data)
    return user_preferences(user_id, path)
