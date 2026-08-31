"""
users_registry.py — реестр пользователей бота (Этап 1 мультипользовательской системы).

Хранение: Data/users.json — {uid_str: {role, chat_id, name, added_by, added_at}}.
Роли: "owner" (супер-админ, видит всё) и "admin" (полный доступ к СВОИМ данным).

ПРЕДОХРАНИТЕЛЬ: пока _ISOLATION_READY = False, доступ к боту (is_registered_active)
получают ТОЛЬКО owner и уже существовавший гость. Новые /add_admin регистрируются
в реестре, но НЕ пускаются — чтобы до готовности изоляции (Этап 2) никто не увидел
чужих заметок. После Этапа 2 флаг переключается на True.
"""
from __future__ import annotations
import json
import time
from pathlib import Path

_BASE = Path("/root/telegram_bot/Data")
_USERS_PATH = _BASE / "users.json"

_OWNER_ID = 507121583
# гость, существовавший ДО мультипользователя (ДР + свои напоминания) — пускаем всегда
_LEGACY_GUEST_ID = 993665110

# ── ПРЕДОХРАНИТЕЛЬ изоляции ──────────────────────────────────────────────────
# False -> is_registered_active пускает только owner + legacy guest.
# Переключить на True ТОЛЬКО когда изоляция чтения (Этап 2) готова и протестирована.
_ISOLATION_READY = False


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def load_users() -> dict:
    """Читает реестр. Сбой чтения -> пустой dict (fail-safe; owner всё равно
    захардкожен в is_registered_active, так что сам себя не заблокирует)."""
    try:
        d = json.loads(_USERS_PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_users(d: dict) -> None:
    import os, tempfile
    fd, tmp = tempfile.mkstemp(dir=str(_BASE), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, str(_USERS_PATH))


def migrate_if_needed() -> dict:
    """Одноразовая миграция: если users.json нет — создать из текущего состояния.
    owner 507121583 + legacy guest 993665110 (admin)."""
    if _USERS_PATH.exists():
        return load_users()
    d = {
        str(_OWNER_ID): {
            "role": "owner", "chat_id": None, "name": "Никита",
            "added_by": None, "added_at": _now(),
        },
        str(_LEGACY_GUEST_ID): {
            "role": "admin", "chat_id": None, "name": "Гость (legacy)",
            "added_by": _OWNER_ID, "added_at": _now(),
        },
    }
    _save_users(d)
    return d


def is_registered(uid) -> bool:
    """Есть ли uid в реестре (без учёта предохранителя)."""
    try:
        return str(int(uid)) in load_users()
    except Exception:
        return False


def is_registered_active(uid) -> bool:
    """Пускать ли uid в бот СЕЙЧАС, с учётом предохранителя изоляции.
    Пока _ISOLATION_READY=False — только owner + legacy guest."""
    try:
        u = int(uid)
    except Exception:
        return False
    if u == _OWNER_ID:
        return True
    if not _ISOLATION_READY:
        # предохранитель: до готовности изоляции пускаем только legacy guest
        return u == _LEGACY_GUEST_ID
    return is_registered(u)


def is_owner(uid) -> bool:
    try:
        u = int(uid)
    except Exception:
        return False
    if u == _OWNER_ID:
        return True
    return load_users().get(str(u), {}).get("role") == "owner"


def user_role(uid):
    return load_users().get(str(uid), {}).get("role")


def user_chat(uid):
    return load_users().get(str(uid), {}).get("chat_id")


def set_user_chat(uid, chat_id) -> None:
    d = load_users()
    key = str(uid)
    if key in d:
        d[key]["chat_id"] = int(chat_id)
        _save_users(d)


def add_user(uid, role="admin", added_by=None, name="") -> dict:
    """Добавить/обновить пользователя. role: admin|owner."""
    d = load_users()
    key = str(int(uid))
    d[key] = {
        "role": role if role in ("admin", "owner") else "admin",
        "chat_id": d.get(key, {}).get("chat_id"),
        "name": name or d.get(key, {}).get("name", ""),
        "added_by": added_by,
        "added_at": d.get(key, {}).get("added_at") or _now(),
    }
    _save_users(d)
    return d[key]


def del_user(uid) -> bool:
    d = load_users()
    key = str(int(uid))
    if key == str(_OWNER_ID):
        return False  # owner нельзя удалить
    if key in d:
        del d[key]
        _save_users(d)
        return True
    return False


def all_users() -> list:
    """Список (uid, info) для /users."""
    d = load_users()
    out = []
    for k, v in d.items():
        out.append((int(k), v))
    out.sort(key=lambda t: (t[1].get("role") != "owner", t[0]))
    return out
