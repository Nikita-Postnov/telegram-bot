from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import re
import signal
import calendar
import sqlite3
import sys
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Final, NamedTuple, Optional, TextIO
from zoneinfo import ZoneInfo
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


BASE_DIR = Path(__file__).resolve().parent / "Data"
BASE_DIR.mkdir(parents=True, exist_ok=True)
STATUS_CHAT_ID_FILE = BASE_DIR / "status_chat_id.txt"
STARTUP_MESSAGES_ENABLED_FILE = BASE_DIR / "startup_messages_enabled.txt"
STATUS_TOPIC_ID_FILE = BASE_DIR / "status_topic_id.txt"
DB_PATH = BASE_DIR / "reminders.db"
LOG_PATH = BASE_DIR / "bot.log"
DEFAULT_TZ_KEY = "Europe/Moscow"
TZ = ZoneInfo(DEFAULT_TZ_KEY)
UTC = ZoneInfo("UTC")
BOT_START_TIME: datetime = datetime.now(tz=UTC)
POLL_INTERVAL_SECONDS = 10
IDLE_SLEEP_SECONDS = 300
MAX_SLEEP_SECONDS = 300  # дашборд будит поллер через POST 127.0.0.1:9102/wake после вставки
DEFAULT_REMINDER_TIME = time(12, 0)
ENABLED_DISABLED = 0
ENABLED_ACTIVE = 1
ENABLED_PAUSED = 2
KIND_ONCE = "once"
KIND_EVERY = "every"
KIND_GEO = "geo"
KIND_WEEKDAYS = "weekdays"
KIND_WEEKLY = "weekly"
KIND_MONTHLY = "monthly"
KIND_YEARLY = "yearly"
KIND_MULTI_WEEKLY = "multi_weekly"
KIND_CRON = "cron"


def now_utc_ts() -> int:
    return int(datetime.now(tz=UTC).timestamp())


def _user_tz(app_bot_data: dict, user_id: int) -> ZoneInfo:
    user_tz_map: dict = app_bot_data.get("user_tz", {})
    tz_key = user_tz_map.get(user_id, DEFAULT_TZ_KEY)
    try:
        return ZoneInfo(tz_key)
    except Exception:
        return ZoneInfo(DEFAULT_TZ_KEY)


def _read_optional_int_file(path: Path) -> Optional[int]:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(f"Ожидалось целое число в {path}, получено: {raw!r}") from e

def _read_optional_bool_file(path: Path, default: bool = True) -> bool:
    try:
        raw = path.read_text(encoding="utf-8").strip().lower()
    except FileNotFoundError:
        return default

    if not raw:
        return default

    if raw in {"1", "true", "yes", "y", "on", "да"}:
        return True
    if raw in {"0", "false", "no", "n", "off", "нет"}:
        return False

    raise ValueError(
        f"Ожидалось булево значение в {path}: "
        f"1/0, true/false, yes/no, on/off, да/нет; получено: {raw!r}"
    )


def _startup_messages_enabled() -> bool:
    try:
        return _read_optional_bool_file(STARTUP_MESSAGES_ENABLED_FILE, default=True)
    except ValueError as e:
        logging.warning(
            "startup messages config invalid | path=%s | err=%s | fallback=True",
            STARTUP_MESSAGES_ENABLED_FILE,
            e,
        )
        return True

class _UpdateContext(NamedTuple):
    chat_id: int
    user_id: int
    thread_id: Optional[int]
    message: Message


def _thread_id_from_message(msg: Optional[Message]) -> Optional[int]:
    if msg is None:
        return None
    thread_id = getattr(msg, "message_thread_id", None)
    if isinstance(thread_id, int):
        return thread_id
    reply = getattr(msg, "reply_to_message", None)
    thread_id = getattr(reply, "message_thread_id", None)
    return thread_id if isinstance(thread_id, int) else None


def thread_id_from_update(update: Update) -> Optional[int]:
    tid = _thread_id_from_message(update.effective_message)
    if tid is not None:
        return tid
    q = getattr(update, "callback_query", None)
    return _thread_id_from_message(getattr(q, "message", None))


def _extract_context(update: Update) -> Optional[_UpdateContext]:
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message
    if chat is None or user is None or msg is None:
        return None
    return _UpdateContext(
        chat_id=int(chat.id),
        user_id=int(user.id),
        thread_id=thread_id_from_update(update),
        message=msg,
    )

async def _send_startup_status(app: Application) -> None:
    if not _startup_messages_enabled():
        logging.info("startup status disabled -> skip")
        return

    chat_id = _read_optional_int_file(STATUS_CHAT_ID_FILE)
    topic_id = _read_optional_int_file(STATUS_TOPIC_ID_FILE)
    if chat_id is None:
        logging.info("startup status: status_chat_id.txt not set -> skip")
        return

    me = await app.bot.get_me()
    text = "\n".join(
        [
            "✅ Bot запущен",
            f"Бот: @{me.username}" if me.username else f"Бот: id={me.id}",
            "Состояние: long polling активен",
        ]
    )

    try:
        await app.bot.send_message(
            chat_id=chat_id,
            text=text,
            message_thread_id=topic_id,
            disable_web_page_preview=True,
        )
        logging.info("startup status sent | chat_id=%s | topic_id=%s", chat_id, topic_id)
    except TelegramError as e:
        msg = str(e)
        if topic_id is not None and "Message thread not found" in msg:
            logging.info(
                "startup status: topic_id invalid -> fallback to main chat | topic_id=%s",
                topic_id,
            )
            try:
                await app.bot.send_message(
                    chat_id=chat_id,
                    text=text + "\n⚠️ Не удалось отправить в тему, отправлено в общий чат.",
                    disable_web_page_preview=True,
                )
                logging.info("startup status sent (fallback) | chat_id=%s", chat_id)
                return
            except TelegramError as e2:
                logging.info("startup status send failed (fallback) | err=%r", e2)
                return
        logging.info("startup status send failed | err=%r", e)


class PollerWake:
    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._token = 0

    def token(self) -> int:
        return self._token

    async def bump(self) -> None:
        async with self._cond:
            self._token += 1
            self._cond.notify_all()

    async def wait(self, last_token: int, timeout: float) -> int:
        async with self._cond:
            if self._token != last_token:
                return self._token
            try:
                await asyncio.wait_for(
                    self._cond.wait_for(lambda: self._token != last_token),
                    timeout=max(0.0, float(timeout)),
                )
            except asyncio.TimeoutError:
                pass
            return self._token


async def wake_poller(app: Application) -> None:
    wake = app.bot_data.get("poller_wake")
    if isinstance(wake, PollerWake):
        await wake.bump()



# ── Проверка доступа (общая для всех addon) ───────────────────────────────────
_ALLOWED_USER_PATH = BASE_DIR / "gpt_allowed_user_id.txt"  # BASE_DIR уже = .../Data

# Жёсткий фолбэк: владелец бота. Используется, если файл-список недоступен,
# чтобы НИКОГДА не открывать бота всем при сбое чтения (fail-closed).
_OWNER_ID = 507121583


def is_allowed(user_id: int, bot_data: dict) -> bool:
    """Проверяет, что user_id входит в список разрешённых.

    ВАЖНО: при любой ошибке чтения списка доступ ЗАКРЫВАЕТСЯ (fail-closed),
    а не открывается. Владелец (_OWNER_ID) разрешён всегда, чтобы сбой файла
    не заблокировал и его самого.
    """
    try:
        uid = int(user_id)
    except Exception:
        return False

    # владелец — всегда разрешён, независимо от файла
    if uid == _OWNER_ID:
        return True

    # Реестр: пускаем зарегистрированных активных (предохранитель _ISOLATION_READY
    # внутри держит owner+legacy). Fallback на старый txt при сбое.
    try:
        import users_registry as _ur
        if _ur.is_registered_active(uid):
            return True
    except Exception:
        pass

    allowed = bot_data.get("gpt_allowed_user_id")
    if allowed is None:
        try:
            allowed = int(_ALLOWED_USER_PATH.read_text(encoding="utf-8").strip())
            bot_data["gpt_allowed_user_id"] = allowed
        except Exception:
            return False  # fail-closed: нет списка -> пускаем только владельца (выше)
    try:
        return uid == int(allowed)
    except Exception:
        return False
