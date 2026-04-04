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
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.functions.messages import GetForumTopicsByIDRequest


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
MAX_SLEEP_SECONDS = 3600
DEFAULT_REMINDER_TIME = time(12, 0)
ENABLED_DISABLED = 0
ENABLED_ACTIVE = 1
ENABLED_PAUSED = 2
KIND_ONCE = "once"
KIND_EVERY = "every"
KIND_WEEKDAYS = "weekdays"
KIND_WEEKLY = "weekly"
KIND_MONTHLY = "monthly"
KIND_YEARLY = "yearly"
KIND_MULTI_WEEKLY = "multi_weekly"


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


RE_DATE = re.compile(r"^\d{4}-\d{1,2}-\d{1,2}$")
RE_TIME = re.compile(r"^\d{2}:\d{2}$")
RE_TIME_HH = re.compile(r"^\d{1,2}$")
RE_TIME_HHMM = re.compile(r"^\d{3,4}$")
RE_IN_ENG = re.compile(r"^(in)$", re.IGNORECASE)
RE_IN_RU = re.compile(r"^(через)$", re.IGNORECASE)
RE_TOMORROW = re.compile(r"^(tomorrow|завтра)$", re.IGNORECASE)
RE_TODAY = re.compile(r"^(today|сегодня)$", re.IGNORECASE)
RE_NOW = re.compile(r"^(now|сейчас)$", re.IGNORECASE)
RE_EVERY_EN = re.compile(r"^(every)$", re.IGNORECASE)
RE_EVERY_RU = re.compile(r"^кажд(ый|ая|ое|ые|ую|ое|е|и)?$", re.IGNORECASE)
RE_WEEKDAY_RU = re.compile(
    r"^(понедельник|пн|вторник|вт|среда|ср|четверг|чт|пятница|пт|суббота|сб|воскресенье|вс)$",
    re.IGNORECASE,
)
RE_WEEKDAY_EN = re.compile(
    r"^(monday|mon|tuesday|tue|tues|wednesday|wed|thursday|thu|thur|thurs|friday|fri|saturday|sat|sunday|sun)$",
    re.IGNORECASE,
)
RE_AT_RU = re.compile(r"^(в)$", re.IGNORECASE)
RE_AT_EN = re.compile(r"^(at)$", re.IGNORECASE)
RE_DAY_AFTER_TOMORROW_RU = re.compile(r"^(послезавтра)$", re.IGNORECASE)
RE_DAY_AFTER_TOMORROW_EN = re.compile(r"^(overmorrow)$", re.IGNORECASE)
RE_HALF_RU = re.compile(r"^(полчаса|пол-?часа)$", re.IGNORECASE)
RE_HALF_HOUR_EN = re.compile(r"^(half)$", re.IGNORECASE)  # "in half hour"
RE_WEEK_RU = re.compile(r"^(неделю|недели|недель)$", re.IGNORECASE)
RE_WEEK_EN = re.compile(r"^(week|weeks)$", re.IGNORECASE)
RE_MONTH_UNIT_RU = re.compile(r"^(месяц|месяца|месяцев)$", re.IGNORECASE)
RE_MONTH_UNIT_EN = re.compile(r"^(month|months)$", re.IGNORECASE)
RE_ONE_AND_HALF_RU = re.compile(r"^(полтора)$", re.IGNORECASE)
RE_MONTHLY_RU = re.compile(r"^числа?$", re.IGNORECASE)  # "каждый 15 числа"
RE_YEARLY_RU = re.compile(r"^(год|года|лет)$", re.IGNORECASE)
RE_YEARLY_EN = re.compile(r"^(year|years|yearly|annually)$", re.IGNORECASE)
RE_MULTI_WEEKDAY_RU = re.compile(
    r"^((?:пн|вт|ср|чт|пт|сб|вс)(?:[,/](?:пн|вт|ср|чт|пт|сб|вс))+)$",
    re.IGNORECASE,
)
RE_MULTI_WEEKDAY_EN = re.compile(
    r"^((?:mon|tue|wed|thu|fri|sat|sun)(?:[,/](?:mon|tue|wed|thu|fri|sat|sun))+)$",
    re.IGNORECASE,
)
WEEKDAYS_RU_MAP: dict[str, int] = {
    "понедельник": 0, "пн": 0,
    "вторник": 1, "вт": 1,
    "среда": 2, "ср": 2,
    "четверг": 3, "чт": 3,
    "пятница": 4, "пт": 4,
    "суббота": 5, "сб": 5,
    "воскресенье": 6, "вс": 6,
}
WEEKDAYS_EN_MAP: dict[str, int] = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}
RU_MONTHS_GEN = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля",
    5: "мая", 6: "июня", 7: "июля", 8: "августа",
    9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}
RU_MONTHS_MAP: dict[str, int] = {
    "январь": 1, "января": 1, "янв": 1, "янв.": 1,
    "февраль": 2, "февраля": 2, "фев": 2, "фев.": 2,
    "март": 3, "марта": 3, "мар": 3, "мар.": 3,
    "апрель": 4, "апреля": 4, "апр": 4, "апр.": 4,
    "май": 5, "мая": 5,
    "июнь": 6, "июня": 6, "июн": 6, "июн.": 6,
    "июль": 7, "июля": 7, "июл": 7, "июл.": 7,
    "август": 8, "августа": 8, "авг": 8, "авг.": 8,
    "сентябрь": 9, "сентября": 9, "сен": 9, "сен.": 9, "сент": 9, "сент.": 9,
    "октябрь": 10, "октября": 10, "окт": 10, "окт.": 10,
    "ноябрь": 11, "ноября": 11, "ноя": 11, "ноя.": 11,
    "декабрь": 12, "декабря": 12, "дек": 12, "дек.": 12,
}
UNITS_MAP: dict[str, int] = {
    "second": 1, "seconds": 1, "sec": 1, "s": 1,
    "с": 1, "сек": 1, "сек.": 1,
    "секунда": 1, "секунды": 1, "секунд": 1, "секунду": 1,
    "minute": 60, "minutes": 60, "min": 60, "m": 60,
    "м": 60, "мин": 60, "минута": 60, "минут": 60, "минуты": 60, "минуту": 60,
    "hour": 3600, "hours": 3600, "h": 3600,
    "ч": 3600, "час": 3600, "часа": 3600, "часов": 3600,
    "day": 86400, "days": 86400, "d": 86400,
    "д": 86400, "день": 86400, "дня": 86400, "дней": 86400,
    # NEW: week / month units for interval reminders
    "week": 604800, "weeks": 604800, "w": 604800,
    "неделя": 604800, "неделю": 604800, "недели": 604800, "недель": 604800, "нед": 604800,
}

def normalize_time_token(token: str) -> str:
    s = token.strip()
    if RE_TIME.match(s):
        return s
    if RE_TIME_HHMM.match(s):
        digits = s.zfill(4)
        hh, mm = int(digits[:2]), int(digits[2:])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError("time")
        return f"{hh:02d}:{mm:02d}"
    if RE_TIME_HH.match(s):
        hh = int(s)
        if not (0 <= hh <= 23):
            raise ValueError("time")
        return f"{hh:02d}:00"
    raise ValueError("time")


def _looks_like_time_token(token: str) -> bool:
    try:
        normalize_time_token(token)
        return True
    except ValueError:
        return False


def parse_hhmm(time_s: str) -> time:
    return datetime.strptime(time_s, "%H:%M").time()


def parse_time_token(token: str) -> time:
    return parse_hhmm(normalize_time_token(token))


def normalize_iso_date_token(token: str) -> str:
    s = token.strip()
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
    if not m:
        raise ValueError("date")
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        datetime(y, mo, d)
    except ValueError:
        raise ValueError("date")
    return f"{y}-{mo:02d}-{d:02d}"


def normalize_unit_token(unit: str) -> str:
    s = unit.strip().lower().replace("ё", "е")
    s = re.sub(r"[\s.]", "", s)
    if s in UNITS_MAP:
        return s
    if s.startswith("мин") or s.startswith("мину") or s.startswith("минут"):
        return "минут"
    if s.startswith("час"):
        return "час"
    if s.startswith("дн") or s.startswith("ден"):
        return "день"
    if s.startswith("недел") or s.startswith("нед"):
        return "неделю"
    return s


def _normalize_weekday_token(token: str) -> str:
    return token.strip().lower().replace("ё", "е").replace(".", "")


def weekday_number(token: str) -> int:
    key = _normalize_weekday_token(token)
    if key in WEEKDAYS_RU_MAP:
        return WEEKDAYS_RU_MAP[key]
    if key in WEEKDAYS_EN_MAP:
        return WEEKDAYS_EN_MAP[key]
    raise ValueError("weekday")


def parse_multi_weekdays(token: str) -> list[int]:
    parts = re.split(r"[,/]", token.strip().lower())
    result = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        result.append(weekday_number(p))
    if not result:
        raise ValueError("multi_weekday")
    return sorted(set(result))


def _normalize_month_token(token: str) -> str:
    return token.strip().lower().replace("ё", "е")


def month_number_from_ru(token: str) -> int:
    key = _normalize_month_token(token)
    m = RU_MONTHS_MAP.get(key)
    if m is None:
        raise ValueError("month")
    return int(m)


def normalize_args_optional_at(args: list[str]) -> list[str]:
    if not args:
        return args
    out = list(args)
    scan_upto = min(3, len(out) - 1)
    for i in range(scan_upto):
        if (RE_AT_RU.match(out[i]) or RE_AT_EN.match(out[i])) and _looks_like_time_token(out[i + 1]):
            del out[i]
            break
    return out


# ─────────────────────────────────────────────
#  Date / time computation helpers
# ─────────────────────────────────────────────


def next_weekday_at(now_local: datetime, target_weekday: int, target_t: time) -> datetime:
    tz = now_local.tzinfo or TZ
    base = datetime.combine(now_local.date(), target_t, tzinfo=tz)
    days_ahead = (int(target_weekday) - int(now_local.weekday())) % 7
    candidate = base + timedelta(days=days_ahead)
    if candidate <= now_local:
        candidate += timedelta(days=7)
    return candidate


def next_weekday_occurrence(now_local: datetime, target_t: time) -> datetime:
    tz = now_local.tzinfo or TZ
    base = datetime.combine(now_local.date(), target_t, tzinfo=tz)
    candidate = base if base > now_local else base + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


def next_multi_weekday_at(now_local: datetime, weekdays: list[int], target_t: time) -> datetime:
    tz = now_local.tzinfo or TZ
    best: Optional[datetime] = None
    for wd in weekdays:
        candidate = next_weekday_at(now_local, wd, target_t)
        if best is None or candidate < best:
            best = candidate
    assert best is not None
    return best


def next_monthly_at(now_local: datetime, day_of_month: int, target_t: time) -> datetime:
    tz = now_local.tzinfo or TZ
    year, month = now_local.year, now_local.month
    for _ in range(13):
        max_day = calendar.monthrange(year, month)[1]
        actual_day = min(day_of_month, max_day)
        candidate = datetime(year, month, actual_day, target_t.hour, target_t.minute, tzinfo=tz)
        if candidate > now_local:
            return candidate
        month += 1
        if month > 12:
            month = 1
            year += 1
    raise ValueError("monthly: could not find next occurrence")


def next_yearly_at(now_local: datetime, month: int, day: int, target_t: time) -> datetime:
    tz = now_local.tzinfo or TZ
    year = now_local.year
    for _ in range(5):
        max_day = calendar.monthrange(year, month)[1]
        actual_day = min(day, max_day)
        candidate = datetime(year, month, actual_day, target_t.hour, target_t.minute, tzinfo=tz)
        if candidate > now_local:
            return candidate
        year += 1
    raise ValueError("yearly: could not find next occurrence")


def encode_weekly_spec(weekday: int, hhmm: str) -> str:
    if not (0 <= int(weekday) <= 6):
        raise ValueError("weekday")
    _ = parse_time_token(hhmm)
    return f"{int(weekday)}|{hhmm}"


def decode_weekly_spec(spec: str) -> tuple[int, time]:
    s = (spec or "").strip()
    m = re.match(r"^([0-6])\|(\d{2}:\d{2})$", s)
    if not m:
        raise ValueError("weekly_spec")
    wd = int(m.group(1))
    t = parse_time_token(m.group(2))
    return wd, t


def encode_multi_weekly_spec(weekdays: list[int], hhmm: str) -> str:
    _ = parse_time_token(hhmm)
    wd_str = ",".join(str(w) for w in sorted(set(weekdays)))
    return f"{wd_str}|{hhmm}"


def decode_multi_weekly_spec(spec: str) -> tuple[list[int], time]:
    s = (spec or "").strip()
    m = re.match(r"^([\d,]+)\|(\d{2}:\d{2})$", s)
    if not m:
        raise ValueError("multi_weekly_spec")
    weekdays = [int(w) for w in m.group(1).split(",")]
    t = parse_time_token(m.group(2))
    return weekdays, t


def encode_monthly_spec(day_of_month: int, hhmm: str) -> str:
    _ = parse_time_token(hhmm)
    return f"{day_of_month}|{hhmm}"


def decode_monthly_spec(spec: str) -> tuple[int, time]:
    s = (spec or "").strip()
    m = re.match(r"^(\d{1,2})\|(\d{2}:\d{2})$", s)
    if not m:
        raise ValueError("monthly_spec")
    day = int(m.group(1))
    t = parse_time_token(m.group(2))
    return day, t


def encode_yearly_spec(month: int, day: int, hhmm: str) -> str:
    _ = parse_time_token(hhmm)
    return f"{month}-{day}|{hhmm}"


def decode_yearly_spec(spec: str) -> tuple[int, int, time]:
    s = (spec or "").strip()
    m = re.match(r"^(\d{1,2})-(\d{1,2})\|(\d{2}:\d{2})$", s)
    if not m:
        raise ValueError("yearly_spec")
    month, day = int(m.group(1)), int(m.group(2))
    t = parse_time_token(m.group(3))
    return month, day, t


def interval_seconds(n: int, unit: str) -> int:
    u = normalize_unit_token(unit)
    if u in UNITS_MAP:
        return int(n) * int(UNITS_MAP[u])
    if u == "минут":
        return int(n) * 60
    if u == "час":
        return int(n) * 3600
    if u == "день":
        return int(n) * 86400
    if u == "неделю":
        return int(n) * 604800
    raise ValueError("unit")


def parse_date_time_local(date_s: str, time_s: str, tz: ZoneInfo = TZ) -> datetime:
    d = datetime.strptime(date_s, "%Y-%m-%d").date()
    t = datetime.strptime(time_s, "%H:%M").time()
    return datetime.combine(d, t, tzinfo=tz)


def parse_ru_day_month_year(
    day_s: str,
    month_s: str,
    year_s: Optional[str],
    tz: ZoneInfo = TZ,
) -> tuple[int, int, int, bool]:
    day = int(day_s)
    month = month_number_from_ru(month_s)
    if year_s is not None:
        return int(year_s), month, day, True
    return datetime.now(tz=tz).year, month, day, False


def _is_year_token(token: str, now_year: int) -> bool:
    s = token.strip()
    if not (s.isdigit() and len(s) == 4):
        return False
    if _looks_like_time_token(s):
        return False
    y = int(s)
    return 1900 <= y <= 2100


# ─────────────────────────────────────────────
#  Formatting helpers
# ─────────────────────────────────────────────


def format_duration_hm(delta: timedelta) -> str:
    total_seconds = max(0, int(delta.total_seconds()))
    total_minutes = total_seconds // 60
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours}h{minutes:02d}m"


def utc_ts_to_local_str(utc_ts: int, tz: ZoneInfo = TZ) -> str:
    dt = datetime.fromtimestamp(utc_ts, tz=UTC).astimezone(tz)
    return dt.strftime("%Y-%m-%d %H:%M")


def _format_interval(seconds: int) -> str:
    if seconds % 604800 == 0 and seconds >= 604800:
        return f"{seconds // 604800}нед"
    if seconds % 86400 == 0:
        return f"{seconds // 86400}д"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}ч"
    if seconds % 60 == 0:
        return f"{seconds // 60}мин"
    return f"{seconds}с"


def escape_md(s: str) -> str:
    return re.sub(r"([_*\[\]()~`>#+\-=|{}.!\\])", r"\\\1", s)


def preview_btn(s: str, max_len: int = 18) -> str:
    t = re.sub(r"\s+", " ", s.strip().replace("\n", " "))
    if not t:
        return "…"
    return t if len(t) <= max_len else t[: max_len - 1] + "…"


# ─────────────────────────────────────────────
#  Data model
# ─────────────────────────────────────────────


@dataclass(frozen=True)
class ReminderRow:
    id: int
    chat_id: int
    user_id: int
    thread_id: Optional[int]
    text: str
    kind: str
    interval_seconds: Optional[int]
    weekday_time_hhmm: Optional[str]
    next_run_utc_ts: int
    enabled: int
    created_at_utc_ts: int


class Db:

    def __init__(self, path: Path) -> None:
        self._path = path
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = asyncio.Lock()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, params)

    def _exec_commit(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur

    @staticmethod
    def _row_to_model(r: sqlite3.Row) -> ReminderRow:
        return ReminderRow(
            id=int(r["id"]),
            chat_id=int(r["chat_id"]),
            user_id=int(r["user_id"]),
            thread_id=int(r["thread_id"]) if r["thread_id"] is not None else None,
            text=str(r["text"]),
            kind=str(r["kind"]),
            interval_seconds=int(r["interval_seconds"]) if r["interval_seconds"] is not None else None,
            weekday_time_hhmm=str(r["weekday_time_hhmm"]) if r["weekday_time_hhmm"] is not None else None,
            next_run_utc_ts=int(r["next_run_utc_ts"]),
            enabled=int(r["enabled"]),
            created_at_utc_ts=int(r["created_at_utc_ts"]),
        )

    def _exec_fetchall(self, sql: str, params: tuple) -> list:
        return self._conn.execute(sql, params).fetchall()

    def _exec_fetchone(self, sql: str, params: tuple):
        return self._conn.execute(sql, params).fetchone()

    async def _fetch_rows(self, sql: str, params: tuple = ()) -> list[ReminderRow]:
        async with self._lock:
            data = await asyncio.to_thread(self._exec_fetchall, sql, params)
        return [self._row_to_model(r) for r in data]

    async def _fetch_scalar(self, sql: str, params: tuple = ()) -> Optional[int]:
        async with self._lock:
            row = await asyncio.to_thread(self._exec_fetchone, sql, params)
        if row is None or row[0] is None:
            return None
        return int(row[0])

    async def _insert(self, sql: str, params: tuple) -> int:
        async with self._lock:
            cur = await asyncio.to_thread(self._exec_commit, sql, params)
            return int(cur.lastrowid)

    async def _update(self, sql: str, params: tuple) -> int:
        async with self._lock:
            cur = await asyncio.to_thread(self._exec_commit, sql, params)
            return int(cur.rowcount)


    async def init(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._exec, "PRAGMA journal_mode=WAL;")
            await asyncio.to_thread(self._exec, "PRAGMA synchronous=NORMAL;")
            await asyncio.to_thread(
                self._exec,
                """
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    thread_id INTEGER NULL,
                    text TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    interval_seconds INTEGER NULL,
                    weekday_time_hhmm TEXT NULL,
                    next_run_utc_ts INTEGER NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at_utc_ts INTEGER NOT NULL
                );
                """,
            )
            await asyncio.to_thread(
                self._exec,
                "CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(enabled, next_run_utc_ts);",
            )
            await asyncio.to_thread(
                self._exec,
                "CREATE INDEX IF NOT EXISTS idx_reminders_chat ON reminders(chat_id, enabled);",
            )
            await asyncio.to_thread(
                self._exec,
                """
                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id INTEGER PRIMARY KEY,
                    timezone TEXT NOT NULL DEFAULT 'Europe/Moscow'
                );
                """,
            )
            await asyncio.to_thread(self._conn.commit)

    async def aclose(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._conn.close)


    async def get_user_tz(self, user_id: int) -> str:
        async with self._lock:
            cur = await asyncio.to_thread(
                self._exec,
                "SELECT timezone FROM user_settings WHERE user_id = ?;",
                (user_id,),
            )
            row = await asyncio.to_thread(cur.fetchone)
        if row is None:
            return DEFAULT_TZ_KEY
        return str(row[0])

    async def set_user_tz(self, user_id: int, tz_key: str) -> None:
        async with self._lock:
            await asyncio.to_thread(
                self._exec_commit,
                "INSERT OR REPLACE INTO user_settings (user_id, timezone) VALUES (?, ?);",
                (user_id, tz_key),
            )

    async def load_all_user_tz(self) -> dict[int, str]:
        async with self._lock:
            cur = await asyncio.to_thread(self._exec, "SELECT user_id, timezone FROM user_settings;")
            rows = await asyncio.to_thread(cur.fetchall)
        return {int(r[0]): str(r[1]) for r in rows}


    async def get_due(self, now_utc_ts_value: int, limit: int) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE enabled = ? AND next_run_utc_ts <= ? "
            "ORDER BY next_run_utc_ts ASC, id ASC LIMIT ?;",
            (ENABLED_ACTIVE, int(now_utc_ts_value), int(limit)),
        )

    async def get_by_id(self, reminder_id: int) -> Optional[ReminderRow]:
        rows = await self._fetch_rows(
            "SELECT * FROM reminders WHERE id = ? LIMIT 1;",
            (reminder_id,),
        )
        return rows[0] if rows else None

    async def get_next_run_utc_ts_by_id(self, reminder_id: int) -> Optional[int]:
        return await self._fetch_scalar(
            "SELECT next_run_utc_ts FROM reminders WHERE id = ? LIMIT 1;",
            (int(reminder_id),),
        )

    async def get_next_enabled_run_utc_ts(self) -> Optional[int]:
        return await self._fetch_scalar(
            "SELECT MIN(next_run_utc_ts) FROM reminders WHERE enabled = ?;",
            (ENABLED_ACTIVE,),
        )

    async def get_next_enabled_run_utc_ts_by_chat(self, chat_id: int) -> Optional[int]:
        return await self._fetch_scalar(
            "SELECT MIN(next_run_utc_ts) FROM reminders WHERE chat_id = ? AND enabled = ?;",
            (chat_id, ENABLED_ACTIVE),
        )

    async def count_active_by_chat(self, chat_id: int) -> int:
        val = await self._fetch_scalar(
            "SELECT COUNT(*) FROM reminders WHERE chat_id = ? AND enabled = ?;",
            (chat_id, ENABLED_ACTIVE),
        )
        return val or 0

    async def count_active_global(self) -> int:
        val = await self._fetch_scalar(
            "SELECT COUNT(*) FROM reminders WHERE enabled = ?;",
            (ENABLED_ACTIVE,),
        )
        return val or 0


    def _scope_where(self, chat_id: int, thread_id: Optional[int], enabled: int) -> tuple[str, tuple]:
        if thread_id is None:
            return (
                "chat_id = ? AND enabled = ? AND thread_id IS NULL",
                (chat_id, enabled),
            )
        return (
            "chat_id = ? AND enabled = ? AND thread_id = ?",
            (chat_id, enabled, thread_id),
        )

    async def list_enabled_by_chat(self, chat_id: int) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE chat_id = ? AND enabled = ? "
            "ORDER BY next_run_utc_ts ASC, id ASC LIMIT 200;",
            (chat_id, ENABLED_ACTIVE),
        )
    
    async def list_paused_by_chat(self, chat_id: int) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE chat_id = ? AND enabled = ? "
            "ORDER BY next_run_utc_ts ASC, id ASC LIMIT 200;",
            (chat_id, ENABLED_PAUSED),
        )
    

    async def list_next_by_chat(self, chat_id: int, limit: int) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE chat_id = ? AND enabled = ? "
            "ORDER BY next_run_utc_ts ASC, id ASC LIMIT ?;",
            (chat_id, ENABLED_ACTIVE, limit),
        )

    async def list_enabled_by_scope(self, chat_id: int, thread_id: Optional[int]) -> list[ReminderRow]:
        where, params = self._scope_where(chat_id, thread_id, ENABLED_ACTIVE)
        return await self._fetch_rows(
            f"SELECT * FROM reminders WHERE {where} ORDER BY next_run_utc_ts ASC, id ASC LIMIT 200;",
            params,
        )

    async def list_next_by_scope(self, chat_id: int, thread_id: Optional[int], limit: int) -> list[ReminderRow]:
        where, params = self._scope_where(chat_id, thread_id, ENABLED_ACTIVE)
        return await self._fetch_rows(
            f"SELECT * FROM reminders WHERE {where} ORDER BY next_run_utc_ts ASC, id ASC LIMIT ?;",
            params + (limit,),
        )

    async def list_paused_by_scope(self, chat_id: int, thread_id: Optional[int]) -> list[ReminderRow]:
        where, params = self._scope_where(chat_id, thread_id, ENABLED_PAUSED)
        return await self._fetch_rows(
            f"SELECT * FROM reminders WHERE {where} ORDER BY id ASC LIMIT 200;",
            params,
        )

    async def list_all_by_user(self, user_id: int) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE user_id = ? AND enabled IN (?, ?) "
            "ORDER BY next_run_utc_ts ASC, id ASC LIMIT 500;",
            (user_id, ENABLED_ACTIVE, ENABLED_PAUSED),
        )

    _INSERT_SQL = (
        "INSERT INTO reminders "
        "(chat_id, user_id, thread_id, text, kind, interval_seconds, weekday_time_hhmm, "
        "next_run_utc_ts, enabled, created_at_utc_ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?);"
    )

    async def add_once(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, next_run_utc_ts: int, created_at_utc_ts: int,
    ) -> int:
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_ONCE, None, None,
            next_run_utc_ts, created_at_utc_ts,
        ))

    async def add_every(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, interval_seconds: int, next_run_utc_ts: int, created_at_utc_ts: int,
    ) -> int:
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_EVERY, interval_seconds, None,
            next_run_utc_ts, created_at_utc_ts,
        ))

    async def add_weekdays(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, weekday_time_hhmm: str, next_run_utc_ts: int, created_at_utc_ts: int,
    ) -> int:
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_WEEKDAYS, None, weekday_time_hhmm,
            next_run_utc_ts, created_at_utc_ts,
        ))

    async def add_weekly(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, weekly_spec: str, next_run_utc_ts: int, created_at_utc_ts: int,
    ) -> int:
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_WEEKLY, None, weekly_spec,
            next_run_utc_ts, created_at_utc_ts,
        ))

    async def add_monthly(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, monthly_spec: str, next_run_utc_ts: int, created_at_utc_ts: int,
    ) -> int:
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_MONTHLY, None, monthly_spec,
            next_run_utc_ts, created_at_utc_ts,
        ))

    async def add_yearly(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, yearly_spec: str, next_run_utc_ts: int, created_at_utc_ts: int,
    ) -> int:
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_YEARLY, None, yearly_spec,
            next_run_utc_ts, created_at_utc_ts,
        ))

    async def add_multi_weekly(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, multi_weekly_spec: str, next_run_utc_ts: int, created_at_utc_ts: int,
    ) -> int:
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_MULTI_WEEKLY, None, multi_weekly_spec,
            next_run_utc_ts, created_at_utc_ts,
        ))

    # -- updates -------------------------------------------------------

    async def disable_by_id_for_user(self, chat_id: int, user_id: int, reminder_id: int) -> bool:
        cnt = await self._update(
            "UPDATE reminders SET enabled = ? "
            "WHERE id = ? AND chat_id = ? AND user_id = ? AND enabled IN (?, ?);",
            (
                ENABLED_DISABLED,
                reminder_id,
                chat_id,
                user_id,
                ENABLED_ACTIVE,
                ENABLED_PAUSED,
            ),
        )
        return cnt > 0

    async def disable_all_for_user(self, chat_id: int, user_id: int) -> int:
        return await self._update(
            "UPDATE reminders SET enabled = ? "
            "WHERE chat_id = ? AND user_id = ? AND enabled IN (?, ?);",
            (
                ENABLED_DISABLED,
                chat_id,
                user_id,
                ENABLED_ACTIVE,
                ENABLED_PAUSED,
            ),
        )

    async def disable_topic_for_user(self, chat_id: int, user_id: int, thread_id: int) -> int:
        return await self._update(
            "UPDATE reminders SET enabled = ? "
            "WHERE chat_id = ? AND user_id = ? AND thread_id = ? AND enabled IN (?, ?);",
            (
                ENABLED_DISABLED,
                chat_id,
                user_id,
                thread_id,
                ENABLED_ACTIVE,
                ENABLED_PAUSED,
            ),
        )

    async def pause_by_id_for_user(self, chat_id: int, user_id: int, reminder_id: int) -> bool:
        cnt = await self._update(
            "UPDATE reminders SET enabled = ? WHERE id = ? AND chat_id = ? AND user_id = ? AND enabled = ?;",
            (ENABLED_PAUSED, reminder_id, chat_id, user_id, ENABLED_ACTIVE),
        )
        return cnt > 0

    async def resume_by_id_for_user(
        self,
        chat_id: int,
        user_id: int,
        reminder_id: int,
        next_run_utc_ts: int,
    ) -> bool:
        cnt = await self._update(
            "UPDATE reminders SET enabled = ?, next_run_utc_ts = ? "
            "WHERE id = ? AND chat_id = ? AND user_id = ? AND enabled = ?;",
            (
                ENABLED_ACTIVE,
                int(next_run_utc_ts),
                reminder_id,
                chat_id,
                user_id,
                ENABLED_PAUSED,
            ),
        )
        return cnt > 0

    async def snooze_by_id_for_user(self, chat_id: int, user_id: int, reminder_id: int, delta_seconds: int) -> bool:
        next_ts = now_utc_ts() + max(1, int(delta_seconds))
        cnt = await self._update(
            "UPDATE reminders SET next_run_utc_ts = ?, enabled = ? WHERE id = ? AND chat_id = ? AND user_id = ? AND enabled IN (?, ?);",
            (next_ts, ENABLED_ACTIVE, reminder_id, chat_id, user_id, ENABLED_ACTIVE, ENABLED_PAUSED),
        )
        return cnt > 0

    async def shift_by_id_for_user(self, chat_id: int, user_id: int, reminder_id: int, delta_seconds: int) -> bool:
        ts = now_utc_ts()
        cnt = await self._update(
            "UPDATE reminders SET next_run_utc_ts = CASE "
            "WHEN (next_run_utc_ts + ?) <= ? THEN ? ELSE (next_run_utc_ts + ?) END, "
            "enabled = ? WHERE id = ? AND chat_id = ? AND user_id = ?;",
            (
                int(delta_seconds), int(ts), int(ts + 1), int(delta_seconds),
                ENABLED_ACTIVE, int(reminder_id), int(chat_id), int(user_id),
            ),
        )
        return cnt > 0

    async def update_next_or_disable(self, reminder_id: int, next_run_utc_ts: Optional[int], enabled: int) -> None:
        await self._update(
            "UPDATE reminders SET next_run_utc_ts = COALESCE(?, next_run_utc_ts), enabled = ? WHERE id = ?;",
            (next_run_utc_ts, enabled, reminder_id),
        )

    async def update_text_by_id_for_user(
        self, chat_id: int, user_id: int, reminder_id: int, new_text: str,
    ) -> bool:
        cnt = await self._update(
            "UPDATE reminders SET text = ? WHERE id = ? AND chat_id = ? AND user_id = ?;",
            (new_text, reminder_id, chat_id, user_id),
        )
        return cnt > 0


# ─────────────────────────────────────────────
#  Thread-id extraction
# ─────────────────────────────────────────────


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


# ─────────────────────────────────────────────
#  Telegram message helpers
# ─────────────────────────────────────────────


async def send_to_context(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    md: bool = False,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    chat = update.effective_chat
    if chat is None:
        return
    await context.bot.send_message(
        chat_id=chat.id,
        text=text,
        message_thread_id=thread_id_from_update(update),
        parse_mode=ParseMode.MARKDOWN_V2 if md else None,
        disable_web_page_preview=True,
        reply_markup=reply_markup,
    )


async def try_delete_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None:
        return
    try:
        await context.bot.delete_message(chat_id=chat.id, message_id=msg.message_id)
    except TelegramError as e:
        logging.info(
            "delete command failed | chat_id=%s | message_id=%s | err=%r",
            chat.id, getattr(msg, "message_id", None), e,
        )


def _message_text_or_caption(msg: Optional[Message]) -> str:
    if msg is None:
        return ""
    for attr in ("text", "caption"):
        val = getattr(msg, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _timer_key(update: Update) -> tuple[int, Optional[int], int]:
    chat = update.effective_chat
    user = update.effective_user
    if chat is None or user is None:
        raise ValueError("chat/user")
    return int(chat.id), thread_id_from_update(update), int(user.id)


# ─────────────────────────────────────────────
#  Rendering: reminder rows → text / keyboards
# ─────────────────────────────────────────────

RU_WD_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def render_kind(r: ReminderRow) -> str:
    if r.kind == KIND_ONCE:
        return "once"
    if r.kind == KIND_EVERY:
        interval_str = _format_interval(r.interval_seconds) if r.interval_seconds else "?"
        return f"каждые {interval_str}"
    if r.kind == KIND_WEEKDAYS:
        return f"будни {r.weekday_time_hhmm}"
    if r.kind == KIND_WEEKLY and r.weekday_time_hhmm:
        try:
            wd, t = decode_weekly_spec(r.weekday_time_hhmm)
            return f"еженед {RU_WD_NAMES[wd]} {t.strftime('%H:%M')}"
        except ValueError:
            return f"weekly {r.weekday_time_hhmm}"
    if r.kind == KIND_MONTHLY and r.weekday_time_hhmm:
        try:
            day, t = decode_monthly_spec(r.weekday_time_hhmm)
            return f"ежемес {day}-е {t.strftime('%H:%M')}"
        except ValueError:
            return f"monthly {r.weekday_time_hhmm}"
    if r.kind == KIND_YEARLY and r.weekday_time_hhmm:
        try:
            month, day, t = decode_yearly_spec(r.weekday_time_hhmm)
            return f"ежегод {day} {RU_MONTHS_GEN.get(month, '?')} {t.strftime('%H:%M')}"
        except ValueError:
            return f"yearly {r.weekday_time_hhmm}"
    if r.kind == KIND_MULTI_WEEKLY and r.weekday_time_hhmm:
        try:
            wds, t = decode_multi_weekly_spec(r.weekday_time_hhmm)
            wd_str = ",".join(RU_WD_NAMES[w] for w in wds)
            return f"еженед {wd_str} {t.strftime('%H:%M')}"
        except ValueError:
            return f"multi_weekly {r.weekday_time_hhmm}"
    return r.kind


def render_rows_with_numbers(
    rows: list[ReminderRow],
    limit: int,
    tz: ZoneInfo = TZ,
) -> str:
    lines: list[str] = []
    for i, r in enumerate(rows[:limit], start=1):
        tid = f", topic={r.thread_id}" if r.thread_id is not None else ""
        full_text = re.sub(r"\s+", " ", r.text.strip()) or "Без текста"
        lines.append(
            f"{i}) [{utc_ts_to_local_str(r.next_run_utc_ts, tz)}] ({render_kind(r)}{tid})\n"
            f"   {full_text}"
        )
    return "\n".join(lines)


def reminder_position(rows: list[ReminderRow], reminder_id: int) -> Optional[int]:
    for i, r in enumerate(rows, start=1):
        if r.id == reminder_id:
            return i
    return None


def build_rows_kb_numbered(rows: list[ReminderRow], limit: int = 10) -> Optional[InlineKeyboardMarkup]:
    kb_rows: list[list[InlineKeyboardButton]] = []
    for i, r in enumerate(rows[:limit], start=1):
        kb_rows.append([
            InlineKeyboardButton(f"🗑 {i}", callback_data=f"del:{r.id}"),
            InlineKeyboardButton(f"⏸ {i}", callback_data=f"pause:{r.id}"),
            InlineKeyboardButton(f"✏️ {i}", callback_data=f"edit:{r.id}"),
        ])
        kb_rows.append([
            InlineKeyboardButton("−10м", callback_data=f"shift:{r.id}:-600"),
            InlineKeyboardButton("+10м", callback_data=f"shift:{r.id}:600"),
            InlineKeyboardButton("−1м", callback_data=f"shift:{r.id}:-60"),
            InlineKeyboardButton("+1м", callback_data=f"shift:{r.id}:60"),
        ])
    return InlineKeyboardMarkup(kb_rows) if kb_rows else None

def build_mixed_rows_kb_numbered(
    active_rows: list[ReminderRow],
    paused_rows: list[ReminderRow],
    active_limit: int = 10,
    paused_limit: int = 10,
) -> Optional[InlineKeyboardMarkup]:
    kb_rows: list[list[InlineKeyboardButton]] = []

    for i, r in enumerate(active_rows[:active_limit], start=1):
        kb_rows.append([
            InlineKeyboardButton(f"🗑 {i}", callback_data=f"del:{r.id}"),
            InlineKeyboardButton(f"⏸ {i}", callback_data=f"pause:{r.id}"),
            InlineKeyboardButton(f"✏️ {i}", callback_data=f"edit:{r.id}"),
        ])
        kb_rows.append([
            InlineKeyboardButton("−10м", callback_data=f"shift:{r.id}:-600"),
            InlineKeyboardButton("+10м", callback_data=f"shift:{r.id}:600"),
            InlineKeyboardButton("−1м", callback_data=f"shift:{r.id}:-60"),
            InlineKeyboardButton("+1м", callback_data=f"shift:{r.id}:60"),
        ])

    for i, r in enumerate(paused_rows[:paused_limit], start=1):
        kb_rows.append([
            InlineKeyboardButton(f"▶️ {i}", callback_data=f"resume:{r.id}"),
            InlineKeyboardButton(f"🗑 {i}", callback_data=f"del:{r.id}"),
            InlineKeyboardButton(f"✏️ {i}", callback_data=f"edit:{r.id}"),
        ])

    return InlineKeyboardMarkup(kb_rows) if kb_rows else None

def reminder_actions_kb(
    reminder_id: int,
    reminder_text: str,
    enabled: int = ENABLED_ACTIVE,
    *,
    include_hide: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]]

    if enabled == ENABLED_PAUSED:
        rows = [
            [
                InlineKeyboardButton("🗑 Удалить", callback_data=f"del:{reminder_id}"),
                InlineKeyboardButton("▶️ Возобновить", callback_data=f"resume:{reminder_id}"),
                InlineKeyboardButton("✏️ Текст", callback_data=f"edit:{reminder_id}"),
            ],
        ]
    else:
        rows = [
            [
                InlineKeyboardButton("🗑 Удалить", callback_data=f"del:{reminder_id}"),
                InlineKeyboardButton("⏸ Пауза", callback_data=f"pause:{reminder_id}"),
                InlineKeyboardButton("✏️ Текст", callback_data=f"edit:{reminder_id}"),
            ],
            [
                InlineKeyboardButton("−10м", callback_data=f"shift:{reminder_id}:-600"),
                InlineKeyboardButton("+10м", callback_data=f"shift:{reminder_id}:600"),
                InlineKeyboardButton("−1м", callback_data=f"shift:{reminder_id}:-60"),
                InlineKeyboardButton("+1м", callback_data=f"shift:{reminder_id}:60"),
            ],
        ]

    if include_hide:
        rows.append([
            InlineKeyboardButton("🙈 Скрыть", callback_data=f"hide_confirm:{reminder_id}"),
        ])

    return InlineKeyboardMarkup(rows)


def fired_reminder_kb(reminder_id: int, is_recurring: bool) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("5м.", callback_data=f"snooze:{reminder_id}:300"),
            InlineKeyboardButton("15м.", callback_data=f"snooze:{reminder_id}:900"),
            InlineKeyboardButton("30м.", callback_data=f"snooze:{reminder_id}:1800"),
            InlineKeyboardButton("1ч.", callback_data=f"snooze:{reminder_id}:3600"),
            InlineKeyboardButton("3ч.", callback_data=f"snooze:{reminder_id}:10800"),
        ],
        [
            InlineKeyboardButton("⏱ Указать минуты", callback_data=f"snooze_custom:{reminder_id}"),
        ],
    ]
    rows.append([InlineKeyboardButton("✅ Понял", callback_data=f"dismiss:{reminder_id}")])
    return InlineKeyboardMarkup(rows)


def _bot_build_today_text(now_local: datetime) -> str:
    date_str = now_local.strftime("%d.%m.%Y")
    return "\n".join([
        date_str, "",
        "До созвона:",
        "1.", "2.", "3.", "4.", "5.", "",
        "После созвона:",
        "1.", "2.", "3.", "4.", "5.",
    ])


# ─────────────────────────────────────────────
#  Callback helper: refresh list in-place
# ─────────────────────────────────────────────

def resolve_resume_next_run_utc_ts(
    reminder: Optional[ReminderRow],
    user_tz: ZoneInfo,
) -> int:
    fallback_utc_ts = now_utc_ts() + 60
    if reminder is None:
        return fallback_utc_ts

    now_local = datetime.now(tz=user_tz)

    try:
        if reminder.kind == KIND_ONCE:
            return max(fallback_utc_ts, int(reminder.next_run_utc_ts))

        if reminder.kind == KIND_EVERY and reminder.interval_seconds is not None:
            next_local = now_local + timedelta(seconds=int(reminder.interval_seconds))
            return int(next_local.astimezone(UTC).timestamp())

        if reminder.kind == KIND_WEEKDAYS and reminder.weekday_time_hhmm is not None:
            target_t = parse_time_token(reminder.weekday_time_hhmm)
            next_local = next_weekday_occurrence(now_local, target_t)
            return int(next_local.astimezone(UTC).timestamp())

        if reminder.kind == KIND_WEEKLY and reminder.weekday_time_hhmm is not None:
            weekday, target_t = decode_weekly_spec(reminder.weekday_time_hhmm)
            next_local = next_weekday_at(now_local, weekday, target_t)
            return int(next_local.astimezone(UTC).timestamp())

        if reminder.kind == KIND_MONTHLY and reminder.weekday_time_hhmm is not None:
            day_of_month, target_t = decode_monthly_spec(reminder.weekday_time_hhmm)
            next_local = next_monthly_at(now_local, day_of_month, target_t)
            return int(next_local.astimezone(UTC).timestamp())

        if reminder.kind == KIND_YEARLY and reminder.weekday_time_hhmm is not None:
            month, day, target_t = decode_yearly_spec(reminder.weekday_time_hhmm)
            next_local = next_yearly_at(now_local, month, day, target_t)
            return int(next_local.astimezone(UTC).timestamp())

        if reminder.kind == KIND_MULTI_WEEKLY and reminder.weekday_time_hhmm is not None:
            weekdays, target_t = decode_multi_weekly_spec(reminder.weekday_time_hhmm)
            next_local = next_multi_weekday_at(now_local, weekdays, target_t)
            return int(next_local.astimezone(UTC).timestamp())
    except ValueError:
        return fallback_utc_ts

    return fallback_utc_ts

async def _refresh_list_in_message(
    q,
    db: Db,
    chat_id: int,
    scope_tid: Optional[int],
    *,
    include_paused: bool = False,
    fallback_to_chat: bool = False,
    tz: ZoneInfo = TZ,
) -> None:
    rows = await db.list_enabled_by_scope(chat_id, scope_tid)
    paused = await db.list_paused_by_scope(chat_id, scope_tid) if include_paused else []

    parts: list[str] = []
    if rows:
        parts.append(render_rows_with_numbers(rows, limit=30, tz=tz))
    if paused:
        parts.append("⏸ На паузе:\n" + render_rows_with_numbers(paused, limit=10, tz=tz))

    if parts:
        kb = (
            build_mixed_rows_kb_numbered(rows, paused, active_limit=10, paused_limit=10)
            if include_paused
            else build_rows_kb_numbered(rows, limit=10)
        )
        await q.edit_message_text(
            text=escape_md("\n\n".join(parts)),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=kb,
        )
        return

    if fallback_to_chat:
        rows_all = await db.list_enabled_by_chat(chat_id)
        if rows_all:
            out = "Активные напоминания в чате:\n" + render_rows_with_numbers(rows_all, limit=30, tz=tz)
            kb = build_rows_kb_numbered(rows_all, limit=10)
            await q.edit_message_text(
                text=escape_md(out),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=kb,
            )
            return

    await q.edit_message_text("Активных напоминаний больше нет.", reply_markup=None)

# ─────────────────────────────────────────────
#  Natural-language parsing: when + text
# ─────────────────────────────────────────────


def parse_weekly_weekday_time_and_text(
    args: list[str],
    *,
    default_text: str,
    require_text: bool,
) -> tuple[int, time, str]:
    if not args:
        raise ValueError("args")
    args = normalize_args_optional_at(args)
    if not (RE_EVERY_EN.match(args[0]) or RE_EVERY_RU.match(args[0])):
        raise ValueError("not_every")
    if len(args) < 2:
        raise ValueError("format")
    if not (RE_WEEKDAY_RU.match(args[1]) or RE_WEEKDAY_EN.match(args[1])):
        raise ValueError("not_weekday")
    wd = weekday_number(args[1])

    if len(args) >= 3 and _looks_like_time_token(args[2]):
        hhmm = normalize_time_token(args[2])
        t = parse_hhmm(hhmm)
        text_tokens = args[3:]
    else:
        t = DEFAULT_REMINDER_TIME
        text_tokens = args[2:]

    text = " ".join(text_tokens).strip() or default_text.strip()
    if require_text and not text:
        raise ValueError("text")
    return wd, t, text


def parse_multi_weekly_time_and_text(
    args: list[str],
    *,
    default_text: str,
    require_text: bool,
) -> tuple[list[int], time, str]:
    if not args:
        raise ValueError("args")
    args = normalize_args_optional_at(args)
    if not (RE_EVERY_EN.match(args[0]) or RE_EVERY_RU.match(args[0])):
        raise ValueError("not_every")
    if len(args) < 2:
        raise ValueError("format")
    if not (RE_MULTI_WEEKDAY_RU.match(args[1]) or RE_MULTI_WEEKDAY_EN.match(args[1])):
        raise ValueError("not_multi_weekday")
    weekdays = parse_multi_weekdays(args[1])

    if len(args) >= 3 and _looks_like_time_token(args[2]):
        hhmm = normalize_time_token(args[2])
        t = parse_hhmm(hhmm)
        text_tokens = args[3:]
    else:
        t = DEFAULT_REMINDER_TIME
        text_tokens = args[2:]

    text = " ".join(text_tokens).strip() or default_text.strip()
    if require_text and not text:
        raise ValueError("text")
    return weekdays, t, text


def parse_monthly_day_time_and_text(
    args: list[str],
    *,
    default_text: str,
    require_text: bool,
) -> tuple[int, time, str]:
    if not args:
        raise ValueError("args")
    args = normalize_args_optional_at(args)
    if not (RE_EVERY_EN.match(args[0]) or RE_EVERY_RU.match(args[0])):
        raise ValueError("not_every")
    if len(args) < 2:
        raise ValueError("format")
    # every 15 числа / every 15th
    day_token = args[1].rstrip("thstndr")  # strip English ordinal suffixes
    if not day_token.isdigit():
        raise ValueError("not_day")
    day = int(day_token)
    if not (1 <= day <= 31):
        raise ValueError("day_range")
    # Optional "числа" token
    idx = 2
    if idx < len(args) and RE_MONTHLY_RU.match(args[idx]):
        idx += 1
    # Optional time
    if idx < len(args) and _looks_like_time_token(args[idx]):
        hhmm = normalize_time_token(args[idx])
        t = parse_hhmm(hhmm)
        idx += 1
    else:
        t = DEFAULT_REMINDER_TIME

    text = " ".join(args[idx:]).strip() or default_text.strip()
    if require_text and not text:
        raise ValueError("text")
    return day, t, text


def parse_yearly_spec_and_text(
    args: list[str],
    *,
    default_text: str,
    require_text: bool,
) -> tuple[int, int, time, str]:
    if not args:
        raise ValueError("args")
    args = normalize_args_optional_at(args)
    if not (RE_EVERY_EN.match(args[0]) or RE_EVERY_RU.match(args[0])):
        raise ValueError("not_every")
    if len(args) < 2:
        raise ValueError("format")
    # Check for "год" / "year" token
    idx = 1
    if idx < len(args) and (RE_YEARLY_RU.match(args[idx]) or RE_YEARLY_EN.match(args[idx])):
        idx += 1
    else:
        raise ValueError("not_yearly")
    # Day + Month
    if idx + 1 >= len(args):
        raise ValueError("format")
    if not args[idx].isdigit():
        raise ValueError("not_day")
    day = int(args[idx])
    idx += 1
    month = month_number_from_ru(args[idx])
    idx += 1
    # Optional time
    if idx < len(args) and _looks_like_time_token(args[idx]):
        hhmm = normalize_time_token(args[idx])
        t = parse_hhmm(hhmm)
        idx += 1
    else:
        t = DEFAULT_REMINDER_TIME

    text = " ".join(args[idx:]).strip() or default_text.strip()
    if require_text and not text:
        raise ValueError("text")
    return month, day, t, text


def parse_every_interval_and_text(
    args: list[str],
    *,
    default_text: str,
    require_text: bool,
) -> tuple[int, Optional[str], str]:
    """Returns (interval_seconds, anchor_hhmm_or_None, text).

    anchor_hhmm is set when the user specifies a clock time right after the
    interval unit (e.g. «каждый день 20:00 текст»). The caller should use it
    to pin the first occurrence to that time-of-day instead of «now + interval».
    """
    if not args:
        raise ValueError("args")
    if not (RE_EVERY_EN.match(args[0]) or RE_EVERY_RU.match(args[0])):
        raise ValueError("not_every")
    rest = args[1:]

    def _finalize(sec: int, text_tokens: list[str]) -> tuple[int, Optional[str], str]:
        # If the very next token looks like HH:MM, treat it as anchor time,
        # not as part of the reminder text.
        anchor_hhmm: Optional[str] = None
        if text_tokens and _looks_like_time_token(text_tokens[0]):
            anchor_hhmm = normalize_time_token(text_tokens[0])
            text_tokens = text_tokens[1:]
        text = " ".join(text_tokens).strip() or default_text.strip()
        if require_text and not text:
            raise ValueError("text")
        return sec, anchor_hhmm, text

    if len(rest) >= 2 and rest[0].isdigit():
        n = int(rest[0])
        if n <= 0:
            raise ValueError("n")
        return _finalize(interval_seconds(n, rest[1]), rest[2:])
    if len(rest) >= 1:
        return _finalize(interval_seconds(1, rest[0]), rest[1:])
    raise ValueError("format")


def parse_natural_when_and_text(
    args: list[str],
    *,
    default_text: str,
    require_text: bool,
    user_tz: ZoneInfo = TZ,
) -> tuple[datetime, str]:
    if not args:
        raise ValueError("args")
    args = normalize_args_optional_at(args)
    now_local = datetime.now(tz=user_tz)

    def _finalize(dt_local: datetime, text_tokens: list[str]) -> tuple[datetime, str]:
        text = " ".join(text_tokens).strip() or default_text.strip()
        if require_text and not text:
            raise ValueError("text")
        return dt_local, text

    def _default_time_str() -> str:
        return f"{DEFAULT_REMINDER_TIME.hour:02d}:{DEFAULT_REMINDER_TIME.minute:02d}"

    # YYYY-MM-DD [HH:MM] text
    if len(args) >= 1 and RE_DATE.match(args[0]):
        date_s = normalize_iso_date_token(args[0])
        if len(args) >= 2 and _looks_like_time_token(args[1]):
            hhmm = normalize_time_token(args[1])
            return _finalize(parse_date_time_local(date_s, hhmm, user_tz), args[2:])
        return _finalize(parse_date_time_local(date_s, _default_time_str(), user_tz), args[1:])

    # через/in полчаса text  (NEW)
    if len(args) >= 2 and (RE_IN_ENG.match(args[0]) or RE_IN_RU.match(args[0])):
        if RE_HALF_RU.match(args[1]):
            return _finalize(now_local + timedelta(minutes=30), args[2:])

        if RE_HALF_HOUR_EN.match(args[1]):
            if len(args) >= 4 and args[2].lower() == "an" and args[3].lower() == "hour":
                return _finalize(now_local + timedelta(minutes=30), args[4:])
            if len(args) >= 3 and args[2].lower() == "hour":
                return _finalize(now_local + timedelta(minutes=30), args[3:])

        if RE_ONE_AND_HALF_RU.match(args[1]) and len(args) >= 3:
            unit_lower = args[2].lower()
            if unit_lower.startswith("час"):
                return _finalize(now_local + timedelta(minutes=90), args[3:])
            if unit_lower.startswith("мин"):
                return _finalize(now_local + timedelta(seconds=90), args[3:])

        if RE_WEEK_RU.match(args[1]) or RE_WEEK_EN.match(args[1]):
            return _finalize(now_local + timedelta(weeks=1), args[2:])

        if RE_MONTH_UNIT_RU.match(args[1]) or RE_MONTH_UNIT_EN.match(args[1]):
            return _finalize(now_local + timedelta(days=30), args[2:])

    # через/in N единиц text
    if len(args) >= 3 and (RE_IN_ENG.match(args[0]) or RE_IN_RU.match(args[0])):
        n = int(args[1])
        if n <= 0:
            raise ValueError("n")
        # "через N недель" / "in N weeks" (NEW)
        if RE_WEEK_RU.match(args[2]) or RE_WEEK_EN.match(args[2]):
            return _finalize(now_local + timedelta(weeks=n), args[3:])
        # "через N месяцев" (NEW)
        if RE_MONTH_UNIT_RU.match(args[2]) or RE_MONTH_UNIT_EN.match(args[2]):
            return _finalize(now_local + timedelta(days=n * 30), args[3:])
        sec = interval_seconds(n, args[2])
        return _finalize(now_local + timedelta(seconds=sec), args[3:])

    # послезавтра [HH:MM] text (NEW)
    if len(args) >= 1 and (RE_DAY_AFTER_TOMORROW_RU.match(args[0]) or RE_DAY_AFTER_TOMORROW_EN.match(args[0])):
        base_date = now_local.date() + timedelta(days=2)
        if len(args) >= 2 and _looks_like_time_token(args[1]):
            hhmm = normalize_time_token(args[1])
            t = parse_hhmm(hhmm)
            dt_local = datetime.combine(base_date, t, tzinfo=user_tz)
            return _finalize(dt_local, args[2:])
        dt_local = datetime.combine(base_date, DEFAULT_REMINDER_TIME, tzinfo=user_tz)
        return _finalize(dt_local, args[1:])

    # завтра/сегодня через/in N единиц text
    if (
        len(args) >= 5
        and (RE_TOMORROW.match(args[0]) or RE_TODAY.match(args[0]))
        and (RE_IN_ENG.match(args[1]) or RE_IN_RU.match(args[1]))
        and args[2].isdigit()
    ):
        base = now_local + timedelta(days=1) if RE_TOMORROW.match(args[0]) else now_local
        n = int(args[2])
        if n <= 0:
            raise ValueError("n")
        sec = interval_seconds(n, args[3])
        return _finalize(base + timedelta(seconds=sec), args[4:])

    # завтра/сегодня [HH:MM] text
    if len(args) >= 1 and (RE_TOMORROW.match(args[0]) or RE_TODAY.match(args[0])):
        base_date = now_local.date()
        if RE_TOMORROW.match(args[0]):
            base_date += timedelta(days=1)
        if len(args) >= 2 and _looks_like_time_token(args[1]):
            hhmm = normalize_time_token(args[1])
            t = parse_hhmm(hhmm)
            dt_local = datetime.combine(base_date, t, tzinfo=user_tz)
            if dt_local <= now_local:
                dt_local += timedelta(days=1)
            return _finalize(dt_local, args[2:])
        dt_local = datetime.combine(base_date, DEFAULT_REMINDER_TIME, tzinfo=user_tz)
        if dt_local <= now_local:
            dt_local += timedelta(days=1)
        return _finalize(dt_local, args[1:])

    # понедельник/monday [HH:MM] text
    if len(args) >= 1 and (RE_WEEKDAY_RU.match(args[0]) or RE_WEEKDAY_EN.match(args[0])):
        wd = weekday_number(args[0])
        if len(args) >= 2 and _looks_like_time_token(args[1]):
            hhmm = normalize_time_token(args[1])
            t = parse_hhmm(hhmm)
            return _finalize(next_weekday_at(now_local, wd, t), args[2:])
        return _finalize(next_weekday_at(now_local, wd, DEFAULT_REMINDER_TIME), args[1:])

    # 1 января [2026] [HH:MM] text
    if len(args) >= 2 and args[0].isdigit():
        try:
            _ = month_number_from_ru(args[1])
        except ValueError:
            _ = None
        if _ is not None:
            now_year = datetime.now(tz=user_tz).year
            if len(args) >= 4 and _is_year_token(args[2], now_year):
                year_s: Optional[str] = args[2]
                explicit_year = True
                after_year = args[3:]
            else:
                year_s = None
                explicit_year = False
                after_year = args[2:]
            if after_year and _looks_like_time_token(after_year[0]):
                hhmm = normalize_time_token(after_year[0])
                t = parse_hhmm(hhmm)
                year, month, day, _ = parse_ru_day_month_year(args[0], args[1], year_s, user_tz)
                dt_local = datetime(year, month, day, t.hour, t.minute, tzinfo=user_tz)
                if not explicit_year and dt_local <= now_local:
                    dt_local = dt_local.replace(year=dt_local.year + 1)
                return _finalize(dt_local, after_year[1:])
            year, month, day, _ = parse_ru_day_month_year(args[0], args[1], year_s, user_tz)
            dt_local = datetime(year, month, day, DEFAULT_REMINDER_TIME.hour, DEFAULT_REMINDER_TIME.minute, tzinfo=user_tz)
            if not explicit_year and dt_local <= now_local:
                dt_local = dt_local.replace(year=dt_local.year + 1)
            return _finalize(dt_local, after_year)

    # HH:MM text
    if len(args) >= 1:
        try:
            t = parse_time_token(args[0])
        except ValueError:
            t = None
        if t is not None:
            dt_local = datetime.combine(now_local.date(), t, tzinfo=user_tz)
            if dt_local <= now_local:
                dt_local += timedelta(days=1)
            return _finalize(dt_local, args[1:])

    # сейчас/now
    if len(args) >= 1 and RE_NOW.match(args[0]):
        return _finalize(now_local + timedelta(minutes=1), args[1:])

    raise ValueError("format")


# ─────────────────────────────────────────────
#  Command handlers
# ─────────────────────────────────────────────


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = "\n".join([
        "📖 Справка по командам",
        "═══════════════════════",
        "",
        "━━━ 🤖 Бот напоминаний (Bot.py) ━━━",
        "",
        "🔔 Одноразовое напоминание (/rem):",
        "/rem завтра 09:00 Текст",
        "/rem послезавтра 14:00 Текст",
        "/rem через 30 минут Текст",
        "/rem через полчаса Текст",
        "/rem через неделю Текст",
        "/rem через полтора часа Текст",
        "/rem 2026-01-15 10:00 Текст",
        "/rem понедельник 09:00 Текст",
        "/rem 1 января 12:00 Текст",
        "",
        "🔄 Повторяющиеся напоминания:",
        "/rem каждые 30 минут Текст",
        "/rem каждый час Текст",
        "/rem every 2 hours Text",
        "/rem каждое воскресенье 10:00 Текст",
        "/rem каждые пн,ср,пт 09:00 Текст",
        "/rem каждый 15 числа 10:00 Текст",
        "/rem каждый год 1 января 12:00 Текст",
        "",
        "/rem_every N minutes|hours|days ТЕКСТ",
        "/rem_weekdays HH:MM ТЕКСТ — по будням",
        "",
        "📋 Списки:",
        "/list — активные (текущий контекст)",
        "/list_all — активные по всей группе",
        "/next — ближайшие 5",
        "/next_all — ближайшие 5 по всей группе",
        "",
        "🛠 Управление:",
        "/del ID — удалить напоминание",
        "/del_all — удалить все свои",
        "/del_topic — удалить все в текущей теме",
        "/pause ID — поставить на паузу",
        "/resume [ID] — возобновить",
        "/clone ID — дублировать напоминание",
        "/info ID — подробности о напоминании",
        "",
        "⚙️ Настройки:",
        "/tz Часовой_пояс — задать часовой пояс",
        "  Пример: /tz Europe/Moscow, /tz Asia/Tokyo",
        "/tz — показать текущий часовой пояс",
        "",
        "📊 Статус и прочее:",
        "/status — статистика и uptime",
        "/ping_bot — проверить, что бот на связи",
        "/ping_meet — статус relay_meetings",
        "/meet — ссылка на созвон",
        "/export — выгрузить все напоминания текстом",
        "",
        "⏱ Счетчик:",
        "/start — запустить",
        "/stop — показать прошедшее время",
        "",
        "💡 Можно использовать ответом на сообщение — текст берётся из replied.",
        "💡 При срабатывании напоминания кнопки откладывания (snooze).",
        "",
        "━━━ 📝 Шаблоны (Today_userbot) ━━━",
        "",
        "/today — шаблон дня (до/после созвона)",
        "/upd — шаблон UPD-записи (база, проблема, результат)",
        "/data — заголовок-разделитель с текущей датой",
        "/shop — список покупок на 10 позиций",
        "",
        "━━━ 📡 Мониторинг созвонов (relay) ━━━",
        "",
        "Работает автоматически — без команд.",
        "Пересылает сообщения о созвонах/встречах",
        "из прослушиваемого чата + отправляет ссылку.",
    ])
    await send_to_context(update, context, text)


async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message
    logging.info(
        "ping | chat_id=%s | thread_id=%s",
        getattr(chat, "id", None),
        getattr(msg, "message_thread_id", None),
    )
    user_tz = _user_tz(context.application.bot_data, int(user.id)) if user else TZ
    now_local = datetime.now(tz=user_tz)
    now_utc = datetime.now(tz=UTC)
    text = "\n".join([
        "✅ OK",
        f"Local: {now_local.strftime('%Y-%m-%d %H:%M:%S')} ({user_tz.key})",
        f"UTC:   {now_utc.strftime('%Y-%m-%d %H:%M:%S')} (UTC)",
    ])
    await send_to_context(update, context, text)

async def cmd_ping_meet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    relay_status = context.application.bot_data.get("relay_status")
    relay_task = context.application.bot_data.get("relay_task")

    if not isinstance(relay_status, dict):
        await send_to_context(update, context, "⚠️ Статус relay_meetings недоступен.")
        return

    configured = bool(relay_status.get("configured"))
    running = bool(relay_status.get("running"))

    if isinstance(relay_task, asyncio.Task) and relay_task.done():
        running = False

    if not configured:
        await send_to_context(
            update,
            context,
            "⚠️ relay_meetings не настроен.\n"
            "Проверьте файлы: tg_api_id.txt, tg_api_hash.txt, source_chat_id.txt, "
            "dest_chat_id.txt, dest_topic_id.txt, bot_token.txt.",
        )
        return

    source_chat_id = relay_status.get("source_chat_id")
    source_title = relay_status.get("source_title")
    source_resolved_id = relay_status.get("source_resolved_id")
    dest_chat_id = relay_status.get("dest_chat_id")
    dest_chat_title = relay_status.get("dest_chat_title")
    dest_topic_id = relay_status.get("dest_topic_id")
    dest_topic_title = relay_status.get("dest_topic_title")
    account_id = relay_status.get("account_id")
    account_username = relay_status.get("account_username")
    last_error = relay_status.get("last_error")

    if account_username:
        account_line = f"Аккаунт: @{account_username} (id={account_id})"
    elif account_id is not None:
        account_line = f"Аккаунт: id={account_id}"
    else:
        account_line = "Аккаунт: не определён"

    source_name = source_title or "<не удалось определить>"
    source_line = f"Слушает: {source_name} | raw_id={source_chat_id}"
    if source_resolved_id is not None:
        source_line += f" | resolved_id={source_resolved_id}"

    dest_group_name = dest_chat_title or "<не удалось определить>"
    dest_line = f"Пересылает в группу: {dest_group_name} | chat_id={dest_chat_id}"
    if dest_topic_id is not None:
        dest_topic_name = dest_topic_title or "<не удалось определить>"
        dest_line += f" | тема: {dest_topic_name} | topic_id={dest_topic_id}"
    else:
        dest_line += " | тема: <общий чат>"

    lines = [
        "✅ relay_meetings работает" if running else "❌ relay_meetings не работает",
        account_line,
        source_line,
        dest_line,
    ]
    if last_error and not running:
        lines.append(f"Последняя ошибка: {last_error}")

    await send_to_context(update, context, "\n".join(lines))


async def cmd_meet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    logging.info(
        "cmd=/meet | chat_id=%s | user_id=%s | thread_id=%s | text=%r",
        ctx.chat_id, ctx.user_id, ctx.thread_id, ctx.message.text,
    )
    meet_url = str(context.application.bot_data.get("meet_url", "")).strip()
    if not meet_url:
        await send_to_context(update, context, "MEET_URL не задан. Проверьте meet_url.txt рядом с Bot.py.")
        return
    await send_to_context(update, context, meet_url)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_tz = _user_tz(context.application.bot_data, int(update.effective_user.id)) if update.effective_user else TZ
    now_local = datetime.now(tz=user_tz)
    key = _timer_key(update)
    timers: dict = context.application.bot_data.setdefault("timers", {})
    timers[key] = now_local
    await send_to_context(update, context, "Счетчик запущен")


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_tz = _user_tz(context.application.bot_data, int(update.effective_user.id)) if update.effective_user else TZ
    now_local = datetime.now(tz=user_tz)
    key = _timer_key(update)
    timers: dict = context.application.bot_data.setdefault("timers", {})
    started_at = timers.get(key)
    if started_at is None:
        await send_to_context(update, context, "Сначала вызовите /start.")
        return
    await send_to_context(update, context, format_duration_hm(now_local - started_at))


# ─── /tz — per-user timezone ─────────────────


async def cmd_tz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    db: Db = context.application.bot_data["db"]
    args = context.args

    if not args:
        current = await db.get_user_tz(ctx.user_id)
        now_local = datetime.now(tz=ZoneInfo(current))
        await send_to_context(
            update, context,
            f"Ваш часовой пояс: {current}\nТекущее время: {now_local.strftime('%Y-%m-%d %H:%M:%S')}",
        )
        return

    tz_key = args[0].strip()
    try:
        test_tz = ZoneInfo(tz_key)
        _ = datetime.now(tz=test_tz)
    except Exception:
        await send_to_context(
            update, context,
            f"Неизвестный часовой пояс: {tz_key}\n"
            "Примеры: Europe/Moscow, US/Eastern, Asia/Tokyo, UTC",
        )
        return

    await db.set_user_tz(ctx.user_id, tz_key)
    # Update in-memory cache
    user_tz_map: dict = context.application.bot_data.setdefault("user_tz", {})
    user_tz_map[ctx.user_id] = tz_key
    now_local = datetime.now(tz=ZoneInfo(tz_key))
    await send_to_context(
        update, context,
        f"Часовой пояс установлен: {tz_key}\nТекущее время: {now_local.strftime('%Y-%m-%d %H:%M:%S')}",
    )


# ─── /export ─────────────────────────────────


async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return

    db: Db = context.application.bot_data["db"]
    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    rows = await db.list_all_by_user(ctx.user_id)

    if not rows:
        await send_to_context(update, context, "У вас нет активных или приостановленных напоминаний.")
        return

    lines = [f"📋 Экспорт напоминаний ({len(rows)} шт.)", ""]
    for i, r in enumerate(rows, start=1):
        status = "⏸" if r.enabled == ENABLED_PAUSED else "✅"
        tid = f" [topic={r.thread_id}]" if r.thread_id is not None else ""
        lines.append(
            f"{i}. {status} #{r.id} | {render_kind(r)} | "
            f"след: {utc_ts_to_local_str(r.next_run_utc_ts, user_tz)}{tid}\n"
            f"   {r.text}"
        )

    text = "\n".join(lines)
    if len(text) <= 4000:
        await send_to_context(update, context, text)
        return

    for i in range(0, len(text), 4000):
        await send_to_context(update, context, text[i:i + 4000])

async def cmd_clone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    if len(args) != 1:
        await send_to_context(update, context, "Формат: /clone ID")
        return
    try:
        rid = int(args[0])
        if rid <= 0:
            raise ValueError("id")
    except ValueError:
        await send_to_context(update, context, "ID должен быть числом > 0.")
        return
    db: Db = context.application.bot_data["db"]
    orig = await db.get_by_id(rid)
    if orig is None or orig.user_id != ctx.user_id:
        await send_to_context(update, context, "Напоминание не найдено или создано не вами.")
        return

    created = now_utc_ts()
    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    now_local = datetime.now(tz=user_tz)

    # Recalculate next_run based on kind
    if orig.kind == KIND_ONCE:
        next_ts = max(orig.next_run_utc_ts, now_utc_ts() + 60)
        new_id = await db.add_once(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, next_ts, created)
    elif orig.kind == KIND_EVERY and orig.interval_seconds:
        next_ts = now_utc_ts() + orig.interval_seconds
        new_id = await db.add_every(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.interval_seconds, next_ts, created)
    elif orig.kind == KIND_WEEKDAYS and orig.weekday_time_hhmm:
        t = parse_hhmm(orig.weekday_time_hhmm)
        nxt = next_weekday_occurrence(now_local, t)
        new_id = await db.add_weekdays(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.weekday_time_hhmm, int(nxt.astimezone(UTC).timestamp()), created)
    elif orig.kind == KIND_WEEKLY and orig.weekday_time_hhmm:
        wd, t = decode_weekly_spec(orig.weekday_time_hhmm)
        nxt = next_weekday_at(now_local, wd, t)
        new_id = await db.add_weekly(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.weekday_time_hhmm, int(nxt.astimezone(UTC).timestamp()), created)
    elif orig.kind == KIND_MONTHLY and orig.weekday_time_hhmm:
        day, t = decode_monthly_spec(orig.weekday_time_hhmm)
        nxt = next_monthly_at(now_local, day, t)
        new_id = await db.add_monthly(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.weekday_time_hhmm, int(nxt.astimezone(UTC).timestamp()), created)
    elif orig.kind == KIND_YEARLY and orig.weekday_time_hhmm:
        mo, d, t = decode_yearly_spec(orig.weekday_time_hhmm)
        nxt = next_yearly_at(now_local, mo, d, t)
        new_id = await db.add_yearly(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.weekday_time_hhmm, int(nxt.astimezone(UTC).timestamp()), created)
    elif orig.kind == KIND_MULTI_WEEKLY and orig.weekday_time_hhmm:
        wds, t = decode_multi_weekly_spec(orig.weekday_time_hhmm)
        nxt = next_multi_weekday_at(now_local, wds, t)
        new_id = await db.add_multi_weekly(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.weekday_time_hhmm, int(nxt.astimezone(UTC).timestamp()), created)
    else:
        next_ts = max(orig.next_run_utc_ts, now_utc_ts() + 60)
        new_id = await db.add_once(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, next_ts, created)

    await wake_poller(context.application)
    await send_to_context(
        update, context,
        f"Напоминание #{rid} скопировано → #{new_id}.",
        reply_markup=reminder_actions_kb(new_id, orig.text, include_hide=True),
    )


# ─── /info ───────────────────────────────────


async def cmd_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return

    args = context.args
    if len(args) != 1:
        await send_to_context(update, context, "Формат: /info ID")
        return

    try:
        rid = int(args[0])
    except ValueError:
        await send_to_context(update, context, "ID должен быть числом.")
        return

    db: Db = context.application.bot_data["db"]
    r = await db.get_by_id(rid)
    if r is None or r.user_id != ctx.user_id or r.chat_id != ctx.chat_id:
        await send_to_context(update, context, "Напоминание не найдено.")
        return

    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    status_map = {
        ENABLED_ACTIVE: "✅ Активно",
        ENABLED_PAUSED: "⏸ На паузе",
        ENABLED_DISABLED: "🗑 Удалено",
    }
    status = status_map.get(r.enabled, f"? ({r.enabled})")
    created_str = utc_ts_to_local_str(r.created_at_utc_ts, user_tz)
    next_str = utc_ts_to_local_str(r.next_run_utc_ts, user_tz)
    tid = str(r.thread_id) if r.thread_id is not None else "—"

    lines = [
        f"📌 Напоминание #{r.id}",
        f"Статус: {status}",
        f"Тип: {render_kind(r)}",
        f"Текст: {r.text}",
        f"Следующее: {next_str}",
        f"Создано: {created_str}",
        f"Chat: {r.chat_id} | User: {r.user_id} | Topic: {tid}",
    ]

    if r.interval_seconds is not None:
        lines.append(f"Интервал: {_format_interval(r.interval_seconds)}")
    if r.weekday_time_hhmm:
        lines.append(f"Спецификация: {r.weekday_time_hhmm}")

    await send_to_context(
        update,
        context,
        "\n".join(lines),
        reply_markup=reminder_actions_kb(rid, r.text, enabled=r.enabled),
    )


# ─── /rem ────────────────────────────────────


_REM_RECURRING_HELP = "\n".join([
    "Форматы /rem для повторяющихся:",
    "/rem каждое воскресенье [в] HH:MM ТЕКСТ",
    "/rem каждый пн [в] 1600 ТЕКСТ",
    "/rem every sunday at 16:00 TEXT",
    "/rem каждые пн,ср,пт 09:00 ТЕКСТ",
    "",
    "/rem каждые N секунд|минут|часов|дней|недель ТЕКСТ",
    "/rem каждую секунду|минуту ТЕКСТ",
    "/rem every N seconds|minutes|hours|days|weeks TEXT",
    "",
    "/rem каждый 15 числа [в] 10:00 ТЕКСТ  — ежемесячно",
    "/rem каждый год 1 января [в] 12:00 ТЕКСТ  — ежегодно",
    "",
    "Можно ответом на сообщение — тогда ТЕКСТ можно не писать.",
])

_REM_ONCE_HELP = "\n".join([
    "Форматы /rem:",
    "/rem YYYY-MM-DD HH:MM ТЕКСТ",
    "/rem завтра [в] HH:MM ТЕКСТ",
    "/rem послезавтра HH:MM ТЕКСТ",
    "/rem сегодня HH:MM ТЕКСТ",
    "/rem HH:MM ТЕКСТ",
    "/rem через N минут|часов|дней|недель ТЕКСТ",
    "/rem через полчаса ТЕКСТ",
    "/rem через неделю ТЕКСТ",
    "/rem через полтора часа ТЕКСТ",
    "/rem in N minutes|hours|days|weeks TEXT",
    "/rem 1 января HH:MM ТЕКСТ",
    "/rem понедельник HH:MM ТЕКСТ",
    "",
    "Повторяющиеся через /rem:",
    "/rem каждое воскресенье [в] HH:MM ТЕКСТ",
    "/rem каждые пн,ср,пт 09:00 ТЕКСТ",
    "/rem каждые N минут|часов|дней|недель ТЕКСТ",
    "/rem каждый 15 числа 10:00 ТЕКСТ",
    "/rem каждый год 1 января 12:00 ТЕКСТ",
    "",
    "Можно использовать ответом на сообщение — тогда текст можно не писать.",
])


async def cmd_rem(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    reply_src = getattr(ctx.message, "reply_to_message", None)
    replied_text = _message_text_or_caption(reply_src)
    db: Db = context.application.bot_data["db"]
    created = now_utc_ts()
    user_tz = _user_tz(context.application.bot_data, ctx.user_id)

    is_every = bool(args) and (RE_EVERY_EN.match(args[0]) or RE_EVERY_RU.match(args[0]))
    if is_every:
        # Try yearly first (NEW)
        try:
            mo, day, t, yearly_text = parse_yearly_spec_and_text(
                args, default_text=replied_text, require_text=True,
            )
            now_local = datetime.now(tz=user_tz)
            next_local = next_yearly_at(now_local, mo, day, t)
            next_utc = int(next_local.astimezone(UTC).timestamp())
            spec = encode_yearly_spec(mo, day, t.strftime("%H:%M"))
            rid = await db.add_yearly(
                chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                text=yearly_text, yearly_spec=spec,
                next_run_utc_ts=next_utc, created_at_utc_ts=created,
            )
            await wake_poller(context.application)
            await send_to_context(
                update, context,
                f"Создано ежегодное напоминание ({day} {RU_MONTHS_GEN.get(mo, '?')} в {t.strftime('%H:%M')}). "
                f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}).",
                reply_markup=reminder_actions_kb(rid, yearly_text, include_hide=True),
            )
            await try_delete_user_command(update, context)
            return
        except (ValueError, KeyError):
            pass

        # Try monthly (NEW)
        try:
            day, t, monthly_text = parse_monthly_day_time_and_text(
                args, default_text=replied_text, require_text=True,
            )
            now_local = datetime.now(tz=user_tz)
            next_local = next_monthly_at(now_local, day, t)
            next_utc = int(next_local.astimezone(UTC).timestamp())
            spec = encode_monthly_spec(day, t.strftime("%H:%M"))
            rid = await db.add_monthly(
                chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                text=monthly_text, monthly_spec=spec,
                next_run_utc_ts=next_utc, created_at_utc_ts=created,
            )
            await wake_poller(context.application)
            await send_to_context(
                update, context,
                f"Создано ежемесячное напоминание (каждое {day}-е число в {t.strftime('%H:%M')}). "
                f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}).",
                reply_markup=reminder_actions_kb(rid, monthly_text, include_hide=True),
            )
            await try_delete_user_command(update, context)
            return
        except (ValueError, KeyError):
            pass

        # Try multi-weekday (NEW)
        try:
            weekdays, t, mw_text = parse_multi_weekly_time_and_text(
                args, default_text=replied_text, require_text=True,
            )
            now_local = datetime.now(tz=user_tz)
            next_local = next_multi_weekday_at(now_local, weekdays, t)
            next_utc = int(next_local.astimezone(UTC).timestamp())
            spec = encode_multi_weekly_spec(weekdays, t.strftime("%H:%M"))
            rid = await db.add_multi_weekly(
                chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                text=mw_text, multi_weekly_spec=spec,
                next_run_utc_ts=next_utc, created_at_utc_ts=created,
            )
            await send_to_context(
                update,
                context,
                f"Создано напоминание по дням ({wd_str} в {t.strftime('%H:%M')}). "
                f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}).",
                reply_markup=reminder_actions_kb(rid, mw_text, include_hide=True),
            )
            await wake_poller(context.application)
            wd_str = ",".join(RU_WD_NAMES[w] for w in weekdays)
            await send_to_context(
                update, context,
                f"Создано напоминание по дням ({wd_str} в {t.strftime('%H:%M')}). "
                f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}).",
                reply_markup=reminder_actions_kb(rid, yearly_text, include_hide=True),
            )
            await try_delete_user_command(update, context)
            return
        except (ValueError, KeyError):
            pass

        # Try weekly (single weekday)
        try:
            wd, t, weekly_text = parse_weekly_weekday_time_and_text(
                args, default_text=replied_text, require_text=True,
            )
            now_local = datetime.now(tz=user_tz)
            next_local = next_weekday_at(now_local, wd, t)
            next_utc = int(next_local.astimezone(UTC).timestamp())
            spec = encode_weekly_spec(wd, t.strftime("%H:%M"))
            rid = await db.add_weekly(
                chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                text=weekly_text, weekly_spec=spec,
                next_run_utc_ts=next_utc, created_at_utc_ts=created,
            )
            await wake_poller(context.application)
            await send_to_context(
                update, context,
                f"Создано еженедельное напоминание. Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}).",
                reply_markup=reminder_actions_kb(rid, weekly_text, include_hide=True),
            )
            await try_delete_user_command(update, context)
            return
        except (ValueError, KeyError):
            pass

        # Try interval every
        try:
            sec, anchor_hhmm, text = parse_every_interval_and_text(
                args, default_text=replied_text, require_text=True,
            )
        except (ValueError, KeyError):
            await send_to_context(update, context, _REM_RECURRING_HELP)
            return

        now_local = datetime.now(tz=user_tz)
        if anchor_hhmm is not None:
            # User specified a clock time, e.g. «каждый день 20:00».
            # Pin the first occurrence to that time-of-day; if it has already
            # passed today, push it by one interval period.
            anchor_t = parse_hhmm(anchor_hhmm)
            next_local = datetime.combine(now_local.date(), anchor_t, tzinfo=user_tz)
            if next_local <= now_local:
                next_local += timedelta(seconds=sec)
        else:
            next_local = now_local + timedelta(seconds=sec)
        next_utc = int(next_local.astimezone(UTC).timestamp())
        rid = await db.add_every(
            chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
            text=text, interval_seconds=int(sec),
            next_run_utc_ts=next_utc, created_at_utc_ts=created,
        )
        await wake_poller(context.application)
        await send_to_context(
            update, context,
            f"Создано повторяющееся напоминание на каждые {_format_interval(sec)}. "
            f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}).",
            reply_markup=reminder_actions_kb(rid, text, include_hide=True),
        )
        await try_delete_user_command(update, context)
        return

    try:
        dt_local, text = parse_natural_when_and_text(
            args, default_text=replied_text, require_text=True, user_tz=user_tz,
        )
    except (ValueError, KeyError):
        await send_to_context(update, context, _REM_ONCE_HELP)
        return

    if dt_local <= datetime.now(tz=user_tz):
        await send_to_context(update, context, f"Время должно быть в будущем ({user_tz.key}).")
        return

    final_text = f"Напоминаю: {text}"
    rid = await db.add_once(
        chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
        text=final_text,
        next_run_utc_ts=int(dt_local.astimezone(UTC).timestamp()),
        created_at_utc_ts=created,
    )
    await wake_poller(context.application)
    await send_to_context(
        update, context,
        f"Создано напоминание на {dt_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}).",
        reply_markup=reminder_actions_kb(rid, final_text, include_hide=True),
    )
    await try_delete_user_command(update, context)


# ─── /add_every, /add_weekdays ───────────────


async def cmd_add_every(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    if len(args) < 3:
        await send_to_context(update, context, "Формат: /rem_every N minutes|hours|days|weeks текст")
        return

    n_s, unit = args[0], args[1]
    text = " ".join(args[2:]).strip()
    if not text:
        await send_to_context(update, context, "Текст напоминания не должен быть пустым.")
        return

    try:
        n = int(n_s)
        if n <= 0:
            raise ValueError("n")
        sec = interval_seconds(n, unit)
    except (ValueError, KeyError):
        await send_to_context(update, context, "Интервал неверный. Пример: /rem_every 30 minutes Текст")
        return

    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    now_local = datetime.now(tz=user_tz)
    next_local = now_local + timedelta(seconds=sec)
    next_utc = int(next_local.astimezone(UTC).timestamp())
    db: Db = context.application.bot_data["db"]
    created = now_utc_ts()

    rid = await db.add_every(
        chat_id=ctx.chat_id,
        user_id=ctx.user_id,
        thread_id=ctx.thread_id,
        text=text,
        interval_seconds=sec,
        next_run_utc_ts=next_utc,
        created_at_utc_ts=created,
    )

    await wake_poller(context.application)
    logging.info(
        "add every | id=%s chat_id=%s user_id=%s thread_id=%s interval_s=%s next_at=%s text=%r",
        rid,
        ctx.chat_id,
        ctx.user_id,
        ctx.thread_id,
        sec,
        next_local.isoformat(),
        text,
    )

    rows = await db.list_enabled_by_scope(ctx.chat_id, ctx.thread_id)
    pos = reminder_position(rows, rid)
    shown = f"{pos}" if pos is not None else f"{rid}"

    await send_to_context(
        update,
        context,
        f"Создано повторяющееся напоминание №{shown}: каждые {n} {unit}. "
        f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}).",
        reply_markup=reminder_actions_kb(rid, text, include_hide=True),
    )


async def cmd_add_weekdays(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    if len(args) < 2:
        await send_to_context(update, context, "Формат: /rem_weekdays HH:MM текст")
        return
    try:
        hhmm = normalize_time_token(args[0])
        t = parse_hhmm(hhmm)
    except ValueError:
        await send_to_context(update, context, "Не удалось распарсить время. Формат: HH:MM или HHMM (например 1820).")
        return
    text = " ".join(args[1:]).strip()
    if not text:
        await send_to_context(update, context, "Текст напоминания не должен быть пустым.")
        return

    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    now_local = datetime.now(tz=user_tz)
    next_local = next_weekday_occurrence(now_local, t)
    next_utc = int(next_local.astimezone(UTC).timestamp())
    db: Db = context.application.bot_data["db"]
    created = now_utc_ts()
    rid = await db.add_weekdays(
        chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
        text=text, weekday_time_hhmm=hhmm,
        next_run_utc_ts=next_utc, created_at_utc_ts=created,
    )
    await wake_poller(context.application)
    logging.info(
        "add weekdays | id=%s chat_id=%s user_id=%s thread_id=%s hhmm=%s next_at=%s text=%r",
        rid, ctx.chat_id, ctx.user_id, ctx.thread_id, hhmm, next_local.isoformat(), text,
    )
    rows = await db.list_enabled_by_scope(ctx.chat_id, ctx.thread_id)
    pos = reminder_position(rows, rid)
    shown = f"{pos}" if pos is not None else f"{rid}"
    await send_to_context(
        update, context,
        f"Создано напоминание по будням №{shown} в {hhmm}. "
        f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}).",
        reply_markup=reminder_actions_kb(rid, text, include_hide=True),
    )


# ─── /list, /next ────────────────────────────


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None:
        return

    user = update.effective_user
    user_tz = _user_tz(context.application.bot_data, int(user.id)) if user is not None else TZ
    scope_tid = thread_id_from_update(update)
    db: Db = context.application.bot_data["db"]
    rows = await db.list_enabled_by_scope(int(chat.id), scope_tid)

    if not rows:
        msg = "Активных напоминаний в общем чате нет." if scope_tid is None else "Активных напоминаний в этой теме нет."
        await send_to_context(update, context, msg)
        return

    out = render_rows_with_numbers(rows, limit=30, tz=user_tz)
    kb = build_rows_kb_numbered(rows, limit=10)
    await send_to_context(update, context, escape_md(out), md=True, reply_markup=kb)


async def cmd_list_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None:
        return

    user = update.effective_user
    user_tz = _user_tz(context.application.bot_data, int(user.id)) if user is not None else TZ
    db: Db = context.application.bot_data["db"]
    active_rows = await db.list_enabled_by_chat(int(chat.id))
    paused_rows = await db.list_paused_by_chat(int(chat.id))

    if not active_rows and not paused_rows:
        await send_to_context(update, context, "Напоминаний нет.")
        return

    parts: list[str] = []
    if active_rows:
        parts.append("✅ Активные:\n" + render_rows_with_numbers(active_rows, limit=30, tz=user_tz))
    if paused_rows:
        parts.append("⏸ На паузе:\n" + render_rows_with_numbers(paused_rows, limit=30, tz=user_tz))

    out = "\n\n".join(parts)
    kb = build_mixed_rows_kb_numbered(active_rows, paused_rows, active_limit=10, paused_limit=10)
    await send_to_context(update, context, escape_md(out), md=True, reply_markup=kb)


async def cmd_next(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None:
        return

    user = update.effective_user
    user_tz = _user_tz(context.application.bot_data, int(user.id)) if user is not None else TZ
    scope_tid = thread_id_from_update(update)
    db: Db = context.application.bot_data["db"]
    rows = await db.list_next_by_scope(int(chat.id), scope_tid, limit=5)

    if not rows:
        msg = "Активных напоминаний в общем чате нет." if scope_tid is None else "Активных напоминаний в этой теме нет."
        await send_to_context(update, context, msg)
        return

    out = render_rows_with_numbers(rows, limit=5, tz=user_tz)
    kb = build_rows_kb_numbered(rows, limit=5)
    await send_to_context(update, context, escape_md(out), md=True, reply_markup=kb)


async def cmd_next_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None:
        return

    user = update.effective_user
    user_tz = _user_tz(context.application.bot_data, int(user.id)) if user is not None else TZ
    db: Db = context.application.bot_data["db"]
    rows = await db.list_next_by_chat(int(chat.id), limit=5)

    if not rows:
        await send_to_context(update, context, "Активных напоминаний нет.")
        return

    out = render_rows_with_numbers(rows, limit=5, tz=user_tz)
    kb = build_rows_kb_numbered(rows, limit=5)
    await send_to_context(update, context, escape_md(out), md=True, reply_markup=kb)


# ─── /del, /del_all, /del_topic ──────────────


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    if len(args) != 1:
        await send_to_context(update, context, "Формат: /del ID")
        return
    try:
        rid = int(args[0])
        if rid <= 0:
            raise ValueError("id")
    except ValueError:
        await send_to_context(update, context, "ID должен быть числом > 0.")
        return
    db: Db = context.application.bot_data["db"]
    ok = await db.disable_by_id_for_user(ctx.chat_id, ctx.user_id, rid)
    if ok:
        await wake_poller(context.application)
    logging.info("del | id=%s chat_id=%s user_id=%s ok=%s", rid, ctx.chat_id, ctx.user_id, ok)
    if ok:
        await send_to_context(update, context, f"Напоминание #{rid} отключено.")
        await cmd_list(update, context)
    else:
        await send_to_context(update, context, "Не найдено напоминание с таким ID (или оно создано не вами).")


async def cmd_del_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    db: Db = context.application.bot_data["db"]
    count = await db.disable_all_for_user(ctx.chat_id, ctx.user_id)
    if count > 0:
        await wake_poller(context.application)
    logging.info("del_all | chat_id=%s user_id=%s count=%s", ctx.chat_id, ctx.user_id, count)
    await send_to_context(update, context, f"Отключено напоминаний: {count}")
    await cmd_list_all(update, context)


async def cmd_del_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    if ctx.thread_id is None:
        await send_to_context(update, context, "Команда /del_topic работает только внутри темы (forum topic).")
        return
    db: Db = context.application.bot_data["db"]
    count = await db.disable_topic_for_user(ctx.chat_id, ctx.user_id, ctx.thread_id)
    if count > 0:
        await wake_poller(context.application)
    logging.info("del_topic | chat_id=%s user_id=%s thread_id=%s count=%s", ctx.chat_id, ctx.user_id, ctx.thread_id, count)
    await send_to_context(update, context, f"Отключено напоминаний в этой теме: {count}")
    await cmd_list(update, context)


# ─── /pause, /resume ─────────────────────────


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    if len(args) != 1:
        await send_to_context(update, context, "Формат: /pause ID")
        return
    try:
        rid = int(args[0])
        if rid <= 0:
            raise ValueError("id")
    except ValueError:
        await send_to_context(update, context, "ID должен быть числом > 0.")
        return
    db: Db = context.application.bot_data["db"]
    ok = await db.pause_by_id_for_user(ctx.chat_id, ctx.user_id, rid)
    if ok:
        await wake_poller(context.application)
    logging.info("pause | id=%s chat_id=%s user_id=%s ok=%s", rid, ctx.chat_id, ctx.user_id, ok)
    if ok:
        await send_to_context(update, context, f"⏸ Напоминание #{rid} поставлено на паузу. Возобновить: /resume {rid}")
    else:
        await send_to_context(update, context, "Не найдено активное напоминание с таким ID (или оно создано не вами).")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return

    args = context.args
    db: Db = context.application.bot_data["db"]
    user_tz = _user_tz(context.application.bot_data, ctx.user_id)

    if len(args) != 1:
        paused = await db.list_paused_by_scope(ctx.chat_id, ctx.thread_id)
        if not paused:
            await send_to_context(update, context, "Нет напоминаний на паузе. Формат: /resume ID")
        else:
            out = "⏸ На паузе:\n" + render_rows_with_numbers(paused, limit=20, tz=user_tz)
            kb = build_mixed_rows_kb_numbered([], paused, active_limit=0, paused_limit=10)
            await send_to_context(update, context, escape_md(out), md=True, reply_markup=kb)
        return

    try:
        rid = int(args[0])
        if rid <= 0:
            raise ValueError("id")
    except ValueError:
        await send_to_context(update, context, "ID должен быть числом > 0.")
        return

    reminder = await db.get_by_id(rid)
    next_run_utc_ts = resolve_resume_next_run_utc_ts(reminder, user_tz)
    ok = await db.resume_by_id_for_user(ctx.chat_id, ctx.user_id, rid, next_run_utc_ts)

    if ok:
        await wake_poller(context.application)

    logging.info("resume | id=%s chat_id=%s user_id=%s ok=%s", rid, ctx.chat_id, ctx.user_id, ok)

    if ok:
        if reminder is not None:
            await send_to_context(
                update,
                context,
                f"▶️ Напоминание #{rid} возобновлено.",
                reply_markup=reminder_actions_kb(rid, reminder.text, enabled=ENABLED_ACTIVE),
            )
        else:
            await send_to_context(update, context, f"▶️ Напоминание #{rid} возобновлено.")
    else:
        await send_to_context(update, context, "Не найдено напоминание на паузе с таким ID (или оно создано не вами).")


# ─── /status ─────────────────────────────────


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None:
        return

    user = update.effective_user
    user_tz = _user_tz(context.application.bot_data, int(user.id)) if user is not None else TZ

    try:
        db: Db = context.application.bot_data["db"]
        chat_id = int(chat.id)
        count = await db.count_active_by_chat(chat_id)
        count_global = await db.count_active_global()
        next_ts = await db.get_next_enabled_run_utc_ts_by_chat(chat_id)
        ts = now_utc_ts()

        uptime_delta = datetime.now(tz=UTC) - BOT_START_TIME
        uptime_total_minutes = int(uptime_delta.total_seconds()) // 60
        uptime_hours, uptime_minutes = divmod(uptime_total_minutes, 60)
        uptime_days, uptime_hours = divmod(uptime_hours, 24)

        if uptime_days > 0:
            uptime_str = f"{uptime_days}д {uptime_hours}ч {uptime_minutes}мин"
        elif uptime_hours > 0:
            uptime_str = f"{uptime_hours}ч {uptime_minutes}мин"
        else:
            uptime_str = f"{uptime_minutes}мин"

        body_lines = [
            f"⏰ Активных в этом чате: {count}",
            f"🌍 Активных всего: {count_global}",
        ]

        if next_ts is not None:
            secs_until = next_ts - ts
            next_dt = datetime.fromtimestamp(next_ts, tz=UTC).astimezone(user_tz)
            next_str = f"{next_dt.day:02d} {RU_MONTHS_GEN[next_dt.month]} {next_dt.strftime('%H:%M')}"
            if secs_until <= 0:
                body_lines.append(f"⚡ Следующее: прямо сейчас — {next_str}")
            else:
                total_minutes = secs_until // 60
                hours, minutes = divmod(total_minutes, 60)
                when_str = f"через {hours}ч {minutes}мин" if hours > 0 else f"через {minutes}мин"
                body_lines.append(f"⚡ Следующее: {when_str} — {next_str}")
        else:
            body_lines.append("😴 Нет запланированных напоминаний")

        body_lines.append(f"🤖 Uptime: {uptime_str}")

        text = "📊 Статус бота\n─────────────────\n" + "\n".join(body_lines)
        await send_to_context(update, context, text)
    except Exception as exc:
        logging.exception("cmd_status error: %r", exc)
        err_msg = f"⚠️ Ошибка при получении статуса:\n{type(exc).__name__}: {exc}"
        try:
            await send_to_context(update, context, err_msg)
        except Exception:
            pass


# ─── Callback query handler ──────────────────


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    chat = update.effective_chat
    user = update.effective_user
    if q is None or chat is None or user is None:
        return

    data = q.data or ""
    chat_id = int(chat.id)
    user_id = int(user.id)
    user_tz = _user_tz(context.application.bot_data, user_id)
    scope_tid = thread_id_from_update(update)
    db: Db = context.application.bot_data["db"]

    m_dismiss = re.match(r"^dismiss:(\d+)$", data)
    if m_dismiss:
        rid = int(m_dismiss.group(1))
        await q.answer("✅", show_alert=False)
        logging.info("cb dismiss | id=%s chat_id=%s user_id=%s", rid, chat_id, user_id)
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return

    m_hide_confirm = re.match(r"^hide_confirm:(\d+)$", data)
    if m_hide_confirm:
        rid = int(m_hide_confirm.group(1))
        await q.answer("Скрыто.", show_alert=False)
        logging.info("cb hide confirm | id=%s chat_id=%s user_id=%s", rid, chat_id, user_id)
        try:
            if q.message is not None:
                await q.message.delete()
            else:
                await q.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return

    m_edit = re.match(r"^edit:(\d+)$", data)
    if m_edit:
        rid = int(m_edit.group(1))
        context.user_data["pending_edit_id"] = rid
        context.user_data["pending_edit_at"] = now_utc_ts()
        context.user_data["pending_edit_chat_id"] = chat_id
        context.user_data["pending_edit_thread_id"] = scope_tid
        context.user_data.pop("pending_snooze_id", None)
        context.user_data.pop("pending_snooze_at", None)
        context.user_data.pop("pending_snooze_chat_id", None)
        context.user_data.pop("pending_snooze_thread_id", None)
        await q.answer("Отправьте новый текст напоминания следующим сообщением.", show_alert=True)
        logging.info("cb edit prompt | id=%s chat_id=%s user_id=%s", rid, chat_id, user_id)
        return

    m_snooze_custom = re.match(r"^snooze_custom:(\d+)$", data)
    if m_snooze_custom:
        rid = int(m_snooze_custom.group(1))
        context.user_data["pending_snooze_id"] = rid
        context.user_data["pending_snooze_at"] = now_utc_ts()
        context.user_data["pending_snooze_chat_id"] = chat_id
        context.user_data["pending_snooze_thread_id"] = scope_tid
        context.user_data.pop("pending_edit_id", None)
        context.user_data.pop("pending_edit_at", None)
        context.user_data.pop("pending_edit_chat_id", None)
        context.user_data.pop("pending_edit_thread_id", None)
        await q.answer("Введите количество минут следующим сообщением.", show_alert=True)
        logging.info("cb snooze custom prompt | id=%s chat_id=%s user_id=%s", rid, chat_id, user_id)
        return

    m_pause = re.match(r"^pause:(\d+)$", data)
    if m_pause:
        rid = int(m_pause.group(1))
        ok = await db.pause_by_id_for_user(chat_id, user_id, rid)
        if ok:
            await wake_poller(context.application)
        logging.info("cb pause | id=%s chat_id=%s user_id=%s ok=%s", rid, chat_id, user_id, ok)
        await q.answer("⏸ Поставлено на паузу." if ok else "Не найдено.", show_alert=False)
        try:
            await _refresh_list_in_message(
                q,
                db,
                chat_id,
                scope_tid,
                include_paused=True,
                tz=user_tz,
            )
        except TelegramError:
            pass
        return

    m_resume = re.match(r"^resume:(\d+)$", data)
    if m_resume:
        rid = int(m_resume.group(1))
        reminder = await db.get_by_id(rid)
        next_run_utc_ts = resolve_resume_next_run_utc_ts(reminder, user_tz)
        ok = await db.resume_by_id_for_user(chat_id, user_id, rid, next_run_utc_ts)
        if ok:
            await wake_poller(context.application)
        logging.info("cb resume | id=%s chat_id=%s user_id=%s ok=%s", rid, chat_id, user_id, ok)
        await q.answer("▶️ Возобновлено." if ok else "Не найдено.", show_alert=False)
        try:
            await _refresh_list_in_message(
                q,
                db,
                chat_id,
                scope_tid,
                include_paused=True,
                fallback_to_chat=True,
                tz=user_tz,
            )
        except TelegramError:
            pass
        return

    m = re.match(r"^(del|snooze|shift):(\d+)(?::(-?\d+))?$", data)
    if not m:
        await q.answer("Неизвестное действие.", show_alert=False)
        return

    action = m.group(1)
    rid = int(m.group(2))
    delta = int(m.group(3)) if m.group(3) is not None else 0

    if action == "del":
        ok = await db.disable_by_id_for_user(chat_id, user_id, rid)
        if ok:
            await wake_poller(context.application)
        logging.info("cb del | id=%s chat_id=%s user_id=%s ok=%s", rid, chat_id, user_id, ok)
        await q.answer("Удалено." if ok else "Не найдено.", show_alert=False)
        try:
            await _refresh_list_in_message(
                q,
                db,
                chat_id,
                scope_tid,
                include_paused=True,
                fallback_to_chat=True,
                tz=user_tz,
            )
        except TelegramError:
            pass
        return

    if action == "snooze":
        if delta <= 0:
            await q.answer("Некорректный интервал.", show_alert=False)
            return

        ok = await db.snooze_by_id_for_user(chat_id, user_id, rid, delta)
        if ok:
            await wake_poller(context.application)

        logging.info(
            "cb snooze | id=%s chat_id=%s user_id=%s delta=%s ok=%s",
            rid,
            chat_id,
            user_id,
            delta,
            ok,
        )

        mins = delta // 60
        label = f"{mins}мин" if mins < 60 else f"{mins // 60}ч"
        await q.answer(f"Отложено на {label}." if ok else "Не найдено.", show_alert=False)

        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return

    if action == "shift":
        if delta == 0:
            await q.answer("Сдвиг не задан.", show_alert=False)
            return

        before_ts = await db.get_next_run_utc_ts_by_id(rid)
        ok = await db.shift_by_id_for_user(chat_id, user_id, rid, delta)
        if ok:
            await wake_poller(context.application)
        after_ts = await db.get_next_run_utc_ts_by_id(rid)

        if ok and after_ts is not None:
            after_local = utc_ts_to_local_str(after_ts, user_tz)
            if before_ts is not None and after_ts <= now_utc_ts() + 2 and delta < 0:
                await q.answer(
                    f"Ушло в прошлое → поставлено на ближайшее время: {after_local}",
                    show_alert=False,
                )
            else:
                sign = "+" if delta > 0 else "−"
                mins = abs(delta) // 60
                await q.answer(f"{sign}{mins} мин → {after_local}", show_alert=False)
        else:
            await q.answer("Не удалось изменить напоминание.", show_alert=False)

        logging.info(
            "cb shift | id=%s chat_id=%s user_id=%s delta=%s ok=%s",
            rid,
            chat_id,
            user_id,
            delta,
            ok,
        )

        try:
            await _refresh_list_in_message(q, db, chat_id, scope_tid, tz=user_tz)
        except TelegramError:
            pass
        return


# ─── Text message handler (edit flow) ────────


async def on_edit_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return

    db: Db = context.application.bot_data["db"]
    text_value = (ctx.message.text or "").strip()

    pending_snooze_id = context.user_data.get("pending_snooze_id")
    if pending_snooze_id is not None:
        pending_snooze_chat_id = context.user_data.get("pending_snooze_chat_id")
        pending_snooze_thread_id = context.user_data.get("pending_snooze_thread_id")
        if pending_snooze_chat_id != ctx.chat_id or pending_snooze_thread_id != ctx.thread_id:
            return

        pending_snooze_at = context.user_data.get("pending_snooze_at", 0)
        if (now_utc_ts() - pending_snooze_at) > 300:
            context.user_data.pop("pending_snooze_id", None)
            context.user_data.pop("pending_snooze_at", None)
            context.user_data.pop("pending_snooze_chat_id", None)
            context.user_data.pop("pending_snooze_thread_id", None)
            await send_to_context(update, context, "Время ожидания ввода минут истекло. Нажмите кнопку ещё раз.")
            return

        if not text_value:
            await send_to_context(update, context, "Введите целое количество минут, например: 25")
            return

        if not text_value.isdigit():
            await send_to_context(update, context, "Нужно ввести только целое число минут, например: 25")
            return

        minutes = int(text_value)
        if minutes <= 0:
            await send_to_context(update, context, "Количество минут должно быть больше нуля.")
            return
        if minutes > 10080:
            await send_to_context(update, context, "Слишком большой интервал. Максимум — 10080 минут (7 дней).")
            return

        context.user_data.pop("pending_snooze_id", None)
        context.user_data.pop("pending_snooze_at", None)
        context.user_data.pop("pending_snooze_chat_id", None)
        context.user_data.pop("pending_snooze_thread_id", None)

        delta_seconds = minutes * 60
        ok = await db.snooze_by_id_for_user(
            ctx.chat_id,
            ctx.user_id,
            int(pending_snooze_id),
            delta_seconds,
        )

        if ok:
            await wake_poller(context.application)
            await send_to_context(
                update,
                context,
                f"⏱ Напоминание #{pending_snooze_id} отложено на {minutes} мин.",
            )
            logging.info(
                "custom snooze | id=%s chat_id=%s user_id=%s minutes=%s ok=%s",
                pending_snooze_id,
                ctx.chat_id,
                ctx.user_id,
                minutes,
                ok,
            )
        else:
            await send_to_context(
                update,
                context,
                "Не удалось отложить напоминание — оно не найдено или создано не вами.",
            )
        return

    rid = context.user_data.get("pending_edit_id")
    if rid is None:
        return

    pending_edit_chat_id = context.user_data.get("pending_edit_chat_id")
    pending_edit_thread_id = context.user_data.get("pending_edit_thread_id")
    if pending_edit_chat_id != ctx.chat_id or pending_edit_thread_id != ctx.thread_id:
        return

    pending_at = context.user_data.get("pending_edit_at", 0)
    if (now_utc_ts() - pending_at) > 300:
        context.user_data.pop("pending_edit_id", None)
        context.user_data.pop("pending_edit_at", None)
        context.user_data.pop("pending_edit_chat_id", None)
        context.user_data.pop("pending_edit_thread_id", None)
        await send_to_context(update, context, "Время ожидания нового текста истекло. Нажмите кнопку ещё раз.")
        return

    new_text = text_value
    if not new_text:
        await send_to_context(update, context, "Текст не может быть пустым. Попробуйте ещё раз.")
        return

    context.user_data.pop("pending_edit_id", None)
    context.user_data.pop("pending_edit_at", None)
    context.user_data.pop("pending_edit_chat_id", None)
    context.user_data.pop("pending_edit_thread_id", None)

    ok = await db.update_text_by_id_for_user(ctx.chat_id, ctx.user_id, int(rid), new_text)
    logging.info("edit text | id=%s chat_id=%s user_id=%s ok=%s", rid, ctx.chat_id, ctx.user_id, ok)

    if ok:
        updated = await db.get_by_id(int(rid))
        enabled = updated.enabled if updated is not None else ENABLED_ACTIVE
        await send_to_context(
            update,
            context,
            f"✅ Текст напоминания #{rid} обновлён:\n{new_text}",
            reply_markup=reminder_actions_kb(
                int(rid),
                new_text,
                enabled=enabled,
                include_hide=True,
            ),
        )
    else:
        await send_to_context(update, context, "Не удалось обновить — напоминание не найдено или создано не вами.")


# ─────────────────────────────────────────────
#  Poller
# ─────────────────────────────────────────────


async def poller(app: Application) -> None:
    db: Db = app.bot_data["db"]
    bot = app.bot
    wake: PollerWake = app.bot_data["poller_wake"]
    token = wake.token()

    while True:
        try:
            ts = now_utc_ts()
            due = await db.get_due(ts, limit=50)
            if due:
                now_local = datetime.now(tz=TZ)
                for r in due:
                    # Determine if recurring for snooze keyboard
                    is_recurring = r.kind in (KIND_EVERY, KIND_WEEKDAYS, KIND_WEEKLY, KIND_MONTHLY, KIND_YEARLY, KIND_MULTI_WEEKLY)
                    kb = fired_reminder_kb(r.id, is_recurring)

                    # Send with snooze buttons (NEW)
                    try:
                        await bot.send_message(
                            chat_id=r.chat_id,
                            text=r.text,
                            message_thread_id=r.thread_id,
                            disable_web_page_preview=True,
                            reply_markup=kb,
                        )
                        logging.info(
                            "send | id=%s chat_id=%s user_id=%s thread_id=%s kind=%s",
                            r.id, r.chat_id, r.user_id, r.thread_id, r.kind,
                        )
                    except Exception as e:
                        logging.exception("send error | id=%s chat_id=%s err=%r", r.id, r.chat_id, e)

                    # Reschedule
                    try:
                        user_tz_key = app.bot_data.get("user_tz", {}).get(r.user_id, DEFAULT_TZ_KEY)
                        try:
                            u_tz = ZoneInfo(user_tz_key)
                        except Exception:
                            u_tz = TZ
                        now_u = datetime.now(tz=u_tz)

                        if r.kind == KIND_ONCE:
                            await db.update_next_or_disable(r.id, next_run_utc_ts=None, enabled=ENABLED_DISABLED)
                        elif r.kind == KIND_EVERY and r.interval_seconds is not None:
                            next_ts = max(r.next_run_utc_ts + r.interval_seconds, ts + 1)
                            await db.update_next_or_disable(r.id, next_run_utc_ts=next_ts, enabled=ENABLED_ACTIVE)
                        elif r.kind == KIND_WEEKDAYS and r.weekday_time_hhmm is not None:
                            t = parse_hhmm(r.weekday_time_hhmm)
                            nxt = next_weekday_occurrence(now_u, t)
                            await db.update_next_or_disable(r.id, next_run_utc_ts=int(nxt.astimezone(UTC).timestamp()), enabled=ENABLED_ACTIVE)
                        elif r.kind == KIND_WEEKLY and r.weekday_time_hhmm is not None:
                            wd, t = decode_weekly_spec(r.weekday_time_hhmm)
                            nxt = next_weekday_at(now_u, wd, t)
                            await db.update_next_or_disable(r.id, next_run_utc_ts=int(nxt.astimezone(UTC).timestamp()), enabled=ENABLED_ACTIVE)
                        elif r.kind == KIND_MONTHLY and r.weekday_time_hhmm is not None:
                            day, t = decode_monthly_spec(r.weekday_time_hhmm)
                            nxt = next_monthly_at(now_u, day, t)
                            await db.update_next_or_disable(r.id, next_run_utc_ts=int(nxt.astimezone(UTC).timestamp()), enabled=ENABLED_ACTIVE)
                        elif r.kind == KIND_YEARLY and r.weekday_time_hhmm is not None:
                            mo, d, t = decode_yearly_spec(r.weekday_time_hhmm)
                            nxt = next_yearly_at(now_u, mo, d, t)
                            await db.update_next_or_disable(r.id, next_run_utc_ts=int(nxt.astimezone(UTC).timestamp()), enabled=ENABLED_ACTIVE)
                        elif r.kind == KIND_MULTI_WEEKLY and r.weekday_time_hhmm is not None:
                            wds, t = decode_multi_weekly_spec(r.weekday_time_hhmm)
                            nxt = next_multi_weekday_at(now_u, wds, t)
                            await db.update_next_or_disable(r.id, next_run_utc_ts=int(nxt.astimezone(UTC).timestamp()), enabled=ENABLED_ACTIVE)
                        else:
                            await db.update_next_or_disable(r.id, next_run_utc_ts=None, enabled=ENABLED_DISABLED)
                    except Exception as e:
                        logging.exception("reschedule error | id=%s err=%r", r.id, e)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.exception("poller error | err=%r", e)

        # Sleep until next reminder (or wake signal)
        try:
            ts = now_utc_ts()
            next_ts = await db.get_next_enabled_run_utc_ts()
            if next_ts is None:
                timeout = float(IDLE_SLEEP_SECONDS)
            else:
                timeout = float(max(1, min(MAX_SLEEP_SECONDS, int(next_ts) - int(ts))))
        except Exception as e:
            logging.exception("poller schedule error | err=%r", e)
            timeout = float(POLL_INTERVAL_SECONDS)
        token = await wake.wait(token, timeout)


# ─────────────────────────────────────────────
#  Error handler
# ─────────────────────────────────────────────


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logging.exception("handler error | err=%r", context.error)


# ─────────────────────────────────────────────
#  Application lifecycle
# ─────────────────────────────────────────────


async def post_init(app: Application) -> None:
    db = Db(DB_PATH)
    await db.init()
    app.bot_data["db"] = db
    app.bot_data["poller_wake"] = PollerWake()
    app.bot_data["poller_task"] = asyncio.create_task(poller(app))
    app.bot_data["relay_status"] = {
        "configured": False,
        "running": False,
        "source_chat_id": None,
        "source_title": None,
        "source_resolved_id": None,
        "dest_chat_id": None,
        "dest_chat_title": None,
        "dest_topic_id": None,
        "dest_topic_title": None,
        "account_id": None,
        "account_username": None,
        "last_error": None,
    }
    app.bot_data["relay_task"] = None

    # Load user timezones into memory
    user_tz_map = await db.load_all_user_tz()
    app.bot_data["user_tz"] = user_tz_map

    meet_path = _meet_url_store_path()
    if not meet_path.exists():
        meet_path.write_text("", encoding="utf-8")
    app.bot_data["meet_url"] = load_meet_url_from_file(default="")
    logging.info("init | db ready | poller started | user_tz loaded (%d entries)", len(user_tz_map))
    await _send_startup_status(app)


async def post_shutdown(app: Application) -> None:
    task: Optional[asyncio.Task] = app.bot_data.get("poller_task")
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    db = app.bot_data.get("db")
    if isinstance(db, Db):
        await db.aclose()
    logging.info("shutdown | poller stopped")


def build_app(token: str) -> Application:
    app = (
        Application.builder()
        .token(token)
        .http_version("1.1")
        .connect_timeout(20.0)
        .read_timeout(60.0)
        .write_timeout(20.0)
        .pool_timeout(20.0)
        .connection_pool_size(32)
        .get_updates_http_version("1.1")
        .get_updates_connect_timeout(20.0)
        .get_updates_read_timeout(60.0)
        .get_updates_write_timeout(20.0)
        .get_updates_pool_timeout(20.0)
        .get_updates_connection_pool_size(1)
        .build()
    )
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("ping_bot", cmd_ping))
    app.add_handler(CommandHandler("ping_meet", cmd_ping_meet))
    app.add_handler(CommandHandler("meet", cmd_meet))
    app.add_handler(CommandHandler("rem", cmd_rem))
    app.add_handler(CommandHandler("rem_every", cmd_add_every))
    app.add_handler(CommandHandler("rem_weekdays", cmd_add_weekdays))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("remember", cmd_list))
    app.add_handler(CommandHandler("remember_all", cmd_list_all))
    app.add_handler(CommandHandler("next", cmd_next))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CommandHandler("del_all", cmd_del_all))
    app.add_handler(CommandHandler("list_all", cmd_list_all))
    app.add_handler(CommandHandler("next_all", cmd_next_all))
    app.add_handler(CommandHandler("del_topic", cmd_del_topic))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("tz", cmd_tz))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CommandHandler("clone", cmd_clone))
    app.add_handler(CommandHandler("info", cmd_info))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_edit_text_message))
    app.add_error_handler(on_error)
    return app


# ─────────────────────────────────────────────
#  Token / URL management
# ─────────────────────────────────────────────


def _token_store_path() -> Path:
    return BASE_DIR / "bot_token.txt"


def _meet_url_store_path() -> Path:
    return BASE_DIR / "meet_url.txt"


def _normalize_meet_url(raw: str) -> str:
    return raw.strip()


def load_meet_url_from_file(*, default: str = "") -> str:
    path = _meet_url_store_path()
    if not path.exists():
        return _normalize_meet_url(default)
    return _normalize_meet_url(path.read_text(encoding="utf-8"))


def _token_validation_error(token: str) -> Optional[str]:
    t = token.strip()
    if not t:
        return "пустая строка"
    if ":" not in t:
        return "нет символа ':'"
    left, right = t.split(":", 1)
    if not left.isdigit():
        return "до ':' должна быть числовая часть (ID бота)"
    if not right:
        return "после ':' пусто"
    if len(right) < 20:
        return "секретная часть слишком короткая (возможно, вставилось не полностью)"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", right):
        return "секретная часть содержит недопустимые символы"
    return None


def _extract_telegram_token(raw: str) -> str:
    s = raw.strip()
    m = re.search(r"bot(\d+:[A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    m = re.search(r"(\d+:[A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    if "=" in s:
        left, right = s.split("=", 1)
        if left.strip().upper() in {"BOT_TOKEN", "TOKEN"}:
            s = right.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {"'", '"'}:
        s = s[1:-1].strip()
    return s


def load_or_prompt_bot_token() -> str:
    env_raw = os.environ.get("BOT_TOKEN", "")
    env_token = _extract_telegram_token(env_raw)
    if env_token:
        err = _token_validation_error(env_token)
        if err is None:
            return env_token
        raise RuntimeError(f"BOT_TOKEN из окружения некорректен: {err}")
    token_path = _token_store_path()
    if token_path.exists():
        raw = token_path.read_text(encoding="utf-8").strip()
        stored = _extract_telegram_token(raw)
        if stored:
            err = _token_validation_error(stored)
            if err is None:
                return stored
            raise RuntimeError(f"BOT_TOKEN в файле {token_path} некорректен: {err}")
    if not getattr(sys.stdin, "isatty", lambda: False)():
        raise RuntimeError(
            "BOT_TOKEN не задан. Запустите Bot.py из терминала для ввода токена "
            "или задайте переменную окружения BOT_TOKEN."
        )
    raw_in = input("Введите BOT_TOKEN (можно вставить целиком, даже BOT_TOKEN=... или ссылку): ").strip()
    token = _extract_telegram_token(raw_in)
    err = _token_validation_error(token)
    if err is not None:
        raise ValueError(f"Введённый токен некорректен: {err}")
    try:
        token_path.write_text(token + "\n", encoding="utf-8")
    except OSError as e:
        raise RuntimeError(f"Не удалось сохранить токен в файл: {token_path}") from e
    try:
        token_path.chmod(0o600)
    except Exception:
        pass
    return token


def _meet_url_validation_error(url: str) -> Optional[str]:
    u = url.strip()
    if not u:
        return "пустая строка"
    if not re.match(r"^https?://", u, flags=re.IGNORECASE):
        return "ожидается ссылка, начинающаяся с http:// или https://"
    return None


def load_or_prompt_meet_url() -> str:
    path = _meet_url_store_path()
    if path.exists():
        raw = path.read_text(encoding="utf-8").strip()
        err = _meet_url_validation_error(raw)
        if err is None:
            return raw
        raise RuntimeError(f"MEET_URL в файле {path} некорректен: {err}")
    if not getattr(sys.stdin, "isatty", lambda: False)():
        raise RuntimeError(
            "MEET_URL не задан. Создайте meet_url.txt рядом с Bot.py "
            "или запустите Bot.py из терминала для ввода ссылки."
        )
    raw_in = input("Введите MEET_URL (ссылка на созвон): ").strip()
    err = _meet_url_validation_error(raw_in)
    if err is not None:
        raise ValueError(f"Введённый MEET_URL некорректен: {err}")
    try:
        path.write_text(raw_in + "\n", encoding="utf-8")
    except OSError as e:
        raise RuntimeError(f"Не удалось сохранить MEET_URL в файл: {path}") from e
    try:
        path.chmod(0o600)
    except Exception:
        pass
    return raw_in


# ═════════════════════════════════════════════
#  PART 2 — relay_meetings (Telethon userbot)
# ═════════════════════════════════════════════

# ---------------------------------------------------------------------------
# Relay: Paths
# ---------------------------------------------------------------------------
RELAY_LISTEN_DIR: Final[Path] = BASE_DIR / "Listen"
RELAY_SESSION: Final[str] = str(RELAY_LISTEN_DIR / "Listen_session")
RELAY_LOG_FILE: Final[Path] = RELAY_LISTEN_DIR / "relay.log"

CONFIG_API_ID_FILE: Final[Path] = BASE_DIR / "tg_api_id.txt"
CONFIG_API_HASH_FILE: Final[Path] = BASE_DIR / "tg_api_hash.txt"
CONFIG_SOURCE_CHAT_ID_FILE: Final[Path] = BASE_DIR / "source_chat_id.txt"
CONFIG_DEST_CHAT_ID_FILE: Final[Path] = BASE_DIR / "dest_chat_id.txt"
CONFIG_DEST_TOPIC_ID_FILE: Final[Path] = BASE_DIR / "dest_topic_id.txt"
CONFIG_BOT_TOKEN_FILE: Final[Path] = BASE_DIR / "bot_token.txt"
CONFIG_ZOOM_LINK_FILE: Final[Path] = BASE_DIR / "meet_url.txt"

RELAY_KEYWORDS_RE: Final[re.Pattern[str]] = re.compile(
    r"(?iu)"
    r"(?=.*\bв\b)"
    r"(?=.*\b(?:"
    r"(?:созвон|созван|звон|встреч|зум|план[её]рк)\w*"
    r"|колл"
    r"|call|meet|meeting|zoom"
    r")\b)"
)

_RELAY_BOT_API_MAX_RETRIES: Final[int] = 3
_RELAY_BOT_API_RETRY_BASE_DELAY: Final[float] = 1.0

relay_log = logging.getLogger("relay")


@dataclass(frozen=True, slots=True)
class RelayConfig:

    api_id: int
    api_hash: str
    source_chat_id: int
    dest_chat_id: int
    dest_topic_id: int | None
    bot_token: str
    zoom_link: str | None

    @classmethod
    def load(cls) -> RelayConfig:
        _relay_ensure_required_files_exist()
        return cls(
            api_id=_relay_read_required_int(CONFIG_API_ID_FILE, "TG_API_ID"),
            api_hash=_relay_read_required_text(CONFIG_API_HASH_FILE, "TG_API_HASH"),
            source_chat_id=_relay_read_required_chat_id(CONFIG_SOURCE_CHAT_ID_FILE, "TG_SOURCE_CHAT_ID"),
            dest_chat_id=_relay_read_required_chat_id(CONFIG_DEST_CHAT_ID_FILE, "TG_DEST_CHAT_ID"),
            dest_topic_id=_relay_read_optional_int(CONFIG_DEST_TOPIC_ID_FILE),
            bot_token=_relay_read_required_text(CONFIG_BOT_TOKEN_FILE, "TG_BOT_TOKEN"),
            zoom_link=_relay_read_optional_text(CONFIG_ZOOM_LINK_FILE),
        )


# ---------------------------------------------------------------------------
# Relay: File helpers
# ---------------------------------------------------------------------------
def _relay_read_text_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as e:
        raise FileNotFoundError(str(path)) from e


def _relay_read_required_text(path: Path, label: str) -> str:
    raw = _relay_read_text_file(path)
    if not raw:
        raise ValueError(f"Файл пустой: {path} ({label})")
    return raw


def _relay_read_required_int(path: Path, label: str) -> int:
    raw = _relay_read_required_text(path, label)
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(
            f"Ожидалось целое число в {path} ({label}), получено: {raw!r}"
        ) from e


def _relay_parse_chat_id(raw: str) -> int:
    s = raw.strip()
    if not s:
        raise ValueError("chat_id")
    m = re.search(r"-100\d{5,}", s)
    if m:
        return int(m.group(0))
    m = re.search(r"\b-?\d{5,}\b", s)
    if m:
        return int(m.group(0))
    raise ValueError(f"Не удалось распарсить chat_id из: {raw!r}")


def _relay_read_required_chat_id(path: Path, label: str) -> int:
    raw = _relay_read_required_text(path, label)
    try:
        return _relay_parse_chat_id(raw)
    except ValueError as e:
        raise ValueError(f"Некорректный {label} в {path}: {raw!r}") from e


def _relay_read_optional_text(path: Path) -> str | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return raw or None


def _relay_read_optional_int(path: Path) -> int | None:
    raw = _relay_read_optional_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(
            f"Ожидалось целое число в {path}, получено: {raw!r}"
        ) from e


def _relay_ensure_required_files_exist() -> None:
    required = [
        CONFIG_API_ID_FILE,
        CONFIG_API_HASH_FILE,
        CONFIG_SOURCE_CHAT_ID_FILE,
        CONFIG_DEST_CHAT_ID_FILE,
        CONFIG_DEST_TOPIC_ID_FILE,
        CONFIG_BOT_TOKEN_FILE,
    ]
    missing = [p for p in required if not p.exists()]
    if not missing:
        return
    names = ", ".join(p.name for p in missing)
    raise SystemExit(
        "Не найдены обязательные конфигурационные файлы в папке Data рядом со скриптом: "
        f"{names}. Создайте их в Data/ и заполните значениями."
    )


def _relay_can_load_config() -> bool:
    required = [
        CONFIG_API_ID_FILE,
        CONFIG_API_HASH_FILE,
        CONFIG_SOURCE_CHAT_ID_FILE,
        CONFIG_DEST_CHAT_ID_FILE,
        CONFIG_DEST_TOPIC_ID_FILE,
        CONFIG_BOT_TOKEN_FILE,
    ]
    return all(p.exists() for p in required)

class _RelayDeduplicatedSet:
    __slots__ = ("_deque", "_set")

    def __init__(self, maxlen: int = 500) -> None:
        self._deque: deque[int] = deque(maxlen=maxlen)
        self._set: set[int] = set()

    def add_if_new(self, value: int) -> bool:
        if value in self._set:
            return False
        self._deque.append(value)
        self._set.add(value)
        if len(self._set) > len(self._deque):
            self._set = set(self._deque)
        return True


_relay_keyword_seen = _RelayDeduplicatedSet()
_relay_reply_seen = _RelayDeduplicatedSet()

# selected messages: source_msg_id -> (author_id, preview, dest_msg_id)
_relay_selected: dict[int, tuple[int, str, int]] = {}
_relay_selected_order: deque[int] = deque(maxlen=500)


def relay_remember_selected(
    source_msg_id: int, author_id: int, preview: str, dest_msg_id: int
) -> None:
    _relay_selected[source_msg_id] = (author_id, preview[:300], dest_msg_id)
    _relay_selected_order.append(source_msg_id)
    if len(_relay_selected) > len(_relay_selected_order) + 10:
        alive = set(_relay_selected_order)
        for k in list(_relay_selected):
            if k not in alive:
                del _relay_selected[k]


# ---------------------------------------------------------------------------
# Relay: Bot API (sync HTTP wrapped in asyncio.to_thread + retry)
# ---------------------------------------------------------------------------
class RelayBotApiError(RuntimeError):
    pass


def _relay_bot_api_request(token: str, method: str, payload: dict[str, str]) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RelayBotApiError(body or f"HTTPError {e.code}: {e.reason}") from e
    except urllib.error.URLError as e:
        raise RelayBotApiError(f"URLError: {e}") from e

    try:
        parsed: dict[str, Any] = json.loads(raw)
    except json.JSONDecodeError as e:
        raise RelayBotApiError(f"Non-JSON response: {raw!r}") from e

    if not isinstance(parsed, dict) or not parsed.get("ok"):
        raise RelayBotApiError(raw)
    return parsed


async def relay_bot_send_message(
    token: str,
    chat_id: int,
    text: str,
    thread_id: int | None,
    reply_to_message_id: int | None,
) -> int:
    if not token:
        raise RelayBotApiError("bot_token is empty")

    payload: dict[str, str] = {
        "chat_id": str(chat_id),
        "text": text,
        "disable_web_page_preview": "true",
    }
    if thread_id is not None:
        payload["message_thread_id"] = str(thread_id)
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = str(reply_to_message_id)
        payload["allow_sending_without_reply"] = "true"

    last_err: Exception | None = None
    for attempt in range(_RELAY_BOT_API_MAX_RETRIES):
        try:
            resp = await asyncio.to_thread(_relay_bot_api_request, token, "sendMessage", payload)
        except RelayBotApiError:
            raise
        except Exception as e:
            last_err = e
            delay = _RELAY_BOT_API_RETRY_BASE_DELAY * (2 ** attempt)
            relay_log.warning("Bot API transient error (attempt %d/%d): %s — retrying in %.1fs",
                        attempt + 1, _RELAY_BOT_API_MAX_RETRIES, e, delay)
            await asyncio.sleep(delay)
            continue

        message_id = resp.get("result", {}).get("message_id")
        if not isinstance(message_id, int):
            raise RelayBotApiError(f"Unexpected Bot API response: {resp}")
        return message_id

    raise RelayBotApiError(f"All {_RELAY_BOT_API_MAX_RETRIES} retries failed: {last_err}")


async def relay_safe_bot_send(
    token: str,
    dest_chat: int,
    text: str,
    thread_id: int | None,
    reply_to_message_id: int | None,
) -> int | None:
    try:
        return await relay_bot_send_message(token, dest_chat, text, thread_id, reply_to_message_id)
    except RelayBotApiError as e:
        relay_log.error("BotApiError: %s", e)
        return None


# ---------------------------------------------------------------------------
# Relay: Helpers
# ---------------------------------------------------------------------------
def _relay_as_channel_chat_id(raw_id: int) -> int:
    s = str(raw_id)
    if s.startswith("-100"):
        return raw_id
    return int(f"-100{abs(raw_id)}")


def _relay_format_listening_stop_message(
    *,
    me_username: str | None,
    me_id: int,
    reason: str,
    dest_chat_id: int,
    dest_chat_title: str | None,
    dest_topic_id: int | None,
    dest_topic_title: str | None,
) -> str:
    username_part = f"@{me_username}" if me_username else "<no_username>"
    safe_reason = (reason or "<unknown>").strip()
    if len(safe_reason) > 400:
        safe_reason = safe_reason[:400] + "…"

    dest_group_part = dest_chat_title or "<не удалось определить>"
    if dest_topic_id is None:
        destination_part = (
            f"Назначение: {dest_group_part} (chat_id={dest_chat_id}), "
            "тема: <общий чат>"
        )
    else:
        topic_part = dest_topic_title or "<не удалось определить>"
        destination_part = (
            f"Назначение: {dest_group_part} (chat_id={dest_chat_id}), "
            f"тема: {topic_part} (topic_id={dest_topic_id})"
        )

    return (
        "🛑 Скрипт остановлен\n"
        f"Аккаунт: {username_part} (id={me_id})\n"
        f"Причина: {safe_reason}\n"
        f"{destination_part}"
    )


def _relay_format_listening_start_message(
    *,
    me_username: str | None,
    me_id: int,
    source_raw_id: int,
    source_resolved_id: int | None,
    source_title: str,
    source_kind: str,
    dest_chat_id: int,
    dest_chat_title: str | None,
    dest_topic_id: int | None,
    dest_topic_title: str | None,
) -> str:
    username_part = f"@{me_username}" if me_username else "<no_username>"
    resolved_part = str(source_resolved_id) if source_resolved_id is not None else "<unknown>"

    dest_group_part = dest_chat_title or "<не удалось определить>"
    if dest_topic_id is None:
        destination_part = (
            f"Назначение: {dest_group_part} (chat_id={dest_chat_id}), "
            "тема: <общий чат>"
        )
    else:
        topic_part = dest_topic_title or "<не удалось определить>"
        destination_part = (
            f"Назначение: {dest_group_part} (chat_id={dest_chat_id}), "
            f"тема: {topic_part} (topic_id={dest_topic_id})"
        )

    return (
        "✅ Скрипт запущен\n"
        f"Аккаунт: {username_part} (id={me_id})\n"
        f"Слушаю: {source_title}\n"
        f"Источник: raw_id={source_raw_id}, resolved_id={resolved_part}, type={source_kind}\n"
        f"{destination_part}"
    )


async def relay_resolve_source_entity(client: TelegramClient, raw_id: int) -> Any:
    try:
        return await client.get_entity(raw_id)
    except ValueError:
        pass
    try:
        return await client.get_entity(_relay_as_channel_chat_id(raw_id))
    except ValueError:
        pass
    dialogs = await client.get_dialogs(limit=200)
    for d in dialogs:
        ent = d.entity
        ent_id = getattr(ent, "id", None)
        if ent_id == raw_id or ent_id == abs(raw_id):
            return ent
    raise ValueError(
        f"source_chat_id={raw_id} не удалось резолвить как entity. "
        f"Укажи -100... для канала/группы или username (например, @name), "
        f"либо убедись, что у аккаунта есть диалог/доступ."
    )


async def relay_resolve_dest_titles(
    client: TelegramClient,
    dest_chat_id: int,
    dest_topic_id: int | None,
) -> tuple[str | None, str | None]:
    dest_entity: Any = None
    dest_chat_title: str | None = None
    dest_topic_title: str | None = None

    try:
        dest_entity = await relay_resolve_source_entity(client, dest_chat_id)
        dest_chat_title = (
            getattr(dest_entity, "title", None)
            or getattr(dest_entity, "username", None)
            or str(getattr(dest_entity, "id", dest_chat_id))
        )
    except Exception as e:
        relay_log.warning("Failed to resolve destination chat title: %s", e)

    if dest_topic_id is None or dest_entity is None:
        return dest_chat_title, dest_topic_title

    try:
        forum_topics = await client(
            GetForumTopicsByIDRequest(
                peer=dest_entity,
                topics=[int(dest_topic_id)],
            )
        )
        topics = getattr(forum_topics, "topics", None) or []
        if topics:
            topic = topics[0]
            dest_topic_title = (
                getattr(topic, "title", None)
                or getattr(topic, "name", None)
            )
    except Exception as e:
        relay_log.warning(
            "Failed to resolve destination topic title | chat_id=%s | topic_id=%s | err=%s",
            dest_chat_id,
            dest_topic_id,
            e,
        )

    return dest_chat_title, dest_topic_title


async def _relay_send_with_topic_fallback(
    token: str,
    dest_chat_id: int,
    text: str,
    dest_topic_id: int | None,
    reply_to_message_id: int | None = None,
) -> int | None:
    sent = await relay_safe_bot_send(token, dest_chat_id, text, dest_topic_id, reply_to_message_id)
    if sent is None and dest_topic_id is not None:
        sent = await relay_safe_bot_send(
            token,
            dest_chat_id,
            text + "\n⚠️ Не удалось отправить в topic, отправил в общий чат.",
            None,
            reply_to_message_id,
        )
    return sent

async def relay_main(
    cfg: RelayConfig,
    stop_event: asyncio.Event,
    relay_status: dict[str, Any],
) -> None:
    """Run the relay_meetings Telethon client until stop_event is set."""
    RELAY_LISTEN_DIR.mkdir(parents=True, exist_ok=True)

    relay_status.update(
        {
            "configured": True,
            "running": False,
            "source_chat_id": int(cfg.source_chat_id),
            "source_title": None,
            "source_resolved_id": None,
            "dest_chat_id": int(cfg.dest_chat_id),
            "dest_chat_title": None,
            "dest_topic_id": cfg.dest_topic_id,
            "dest_topic_title": None,
            "account_id": None,
            "account_username": None,
            "last_error": None,
        }
    )

    client = TelegramClient(
        RELAY_SESSION,
        cfg.api_id,
        cfg.api_hash,
        device_model="Relay_meetings",
        system_version="Windows",
        app_version="1.0",
        lang_code="ru",
        system_lang_code="ru",
    )
    await client.start()

    me = await client.get_me()
    relay_log.info("Relay running. Logged in as: %s (%s)", me.username, me.id)

    src = await relay_resolve_source_entity(client, cfg.source_chat_id)
    src_title = (
        getattr(src, "title", None)
        or getattr(src, "username", None)
        or str(getattr(src, "id", cfg.source_chat_id))
    )
    src_kind = src.__class__.__name__
    relay_log.info(
        "Listening chat: %s | raw_id=%s | resolved=%s | type=%s",
        src_title, cfg.source_chat_id, getattr(src, "id", None), src_kind,
    )

    dest_chat_title, dest_topic_title = await relay_resolve_dest_titles(
        client,
        int(cfg.dest_chat_id),
        cfg.dest_topic_id,
    )

    relay_status.update(
        {
            "running": True,
            "source_title": str(src_title),
            "source_resolved_id": getattr(src, "id", None),
            "dest_chat_title": dest_chat_title,
            "dest_topic_title": dest_topic_title,
            "account_id": int(me.id),
            "account_username": getattr(me, "username", None),
            "last_error": None,
        }
    )

    if _startup_messages_enabled():
        start_text = _relay_format_listening_start_message(
            me_username=getattr(me, "username", None),
            me_id=int(me.id),
            source_raw_id=int(cfg.source_chat_id),
            source_resolved_id=getattr(src, "id", None),
            source_title=str(src_title),
            source_kind=str(src_kind),
            dest_chat_id=int(cfg.dest_chat_id),
            dest_chat_title=dest_chat_title,
            dest_topic_id=cfg.dest_topic_id,
            dest_topic_title=dest_topic_title,
        )
        await _relay_send_with_topic_fallback(
            cfg.bot_token,
            cfg.dest_chat_id,
            start_text,
            cfg.dest_topic_id,
        )
    else:
        relay_log.info("relay startup status disabled -> skip")

    # -- Event handlers --
    @client.on(events.NewMessage(chats=src))
    async def on_new_message(event: events.NewMessage.Event) -> None:
        msg = event.message
        text = ((msg.message or "") if msg else "").strip()
        if not text:
            return
        if not RELAY_KEYWORDS_RE.search(text):
            return
        if not _relay_keyword_seen.add_if_new(msg.id):
            return

        out = f"🔔{text}"
        dest_message_id = await relay_safe_bot_send(
            cfg.bot_token, cfg.dest_chat_id, out,
            thread_id=cfg.dest_topic_id, reply_to_message_id=None,
        )
        if dest_message_id is None:
            return

        if cfg.zoom_link:
            await relay_safe_bot_send(
                cfg.bot_token, cfg.dest_chat_id, cfg.zoom_link,
                thread_id=cfg.dest_topic_id, reply_to_message_id=None,
            )

        if msg.sender_id:
            relay_remember_selected(msg.id, int(msg.sender_id), text, int(dest_message_id))

        relay_log.info(
            "Forwarded msg_id=%s -> dest_msg_id=%s | dest_chat_id=%s | dest_topic_id=%s (bot)%s",
            msg.id, dest_message_id, cfg.dest_chat_id, cfg.dest_topic_id,
            " + meet_url sent" if cfg.zoom_link else "",
        )

    @client.on(events.NewMessage(chats=src))
    async def on_reply_from_author(event: events.NewMessage.Event) -> None:
        msg = event.message
        if not msg or not msg.is_reply:
            return

        replied_id: int | None = None
        try:
            if msg.reply_to:
                replied_id = msg.reply_to.reply_to_msg_id
        except Exception:
            replied_id = None

        if replied_id is None:
            replied_id = getattr(msg, "reply_to_msg_id", None)

        if not replied_id:
            return
        if replied_id not in _relay_selected:
            return

        author_id, preview, dest_msg_id = _relay_selected[replied_id]
        if not msg.sender_id or int(msg.sender_id) != int(author_id):
            return
        if not _relay_reply_seen.add_if_new(msg.id):
            return

        source_text = (preview or "").strip()
        reply_text = (msg.message or "").strip()

        if not source_text:
            source_text = "<<без текста>>"

        if reply_text:
            out = f"↩️ В ответ на:\n{source_text}\n\n{reply_text}"
        else:
            out = f"↩️ В ответ на:\n{source_text}"

        sent_id = await relay_safe_bot_send(
            cfg.bot_token,
            cfg.dest_chat_id,
            out,
            thread_id=cfg.dest_topic_id,
            reply_to_message_id=dest_msg_id,
        )
        if sent_id is None:
            return

        relay_log.info(
            "Replied in DEST: source_reply_msg_id=%s -> dest_msg_id=%s (bot reply to dest_msg_id=%s)",
            msg.id,
            sent_id,
            dest_msg_id,
        )

    relay_log.info("Relay listening source_chat_id=%s ...", cfg.source_chat_id)

    # -- Run until disconnected or signal --
    stop_reason = "disconnected"
    try:
        run_task = asyncio.create_task(client.run_until_disconnected())
        stop_task = asyncio.create_task(stop_event.wait())
        done, pending = await asyncio.wait(
            {run_task, stop_task}, return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        if stop_task in done:
            stop_reason = "signal (graceful shutdown)"
        else:
            exc = run_task.exception() if not run_task.cancelled() else None
            if exc:
                stop_reason = f"{type(exc).__name__}: {exc}"
    except asyncio.CancelledError:
        stop_reason = "cancelled"
        raise
    except Exception as e:
        stop_reason = f"{type(e).__name__}: {e}"
        raise
    finally:
        relay_status["running"] = False
        relay_status["last_error"] = stop_reason

        stop_text = _relay_format_listening_stop_message(
            me_username=getattr(me, "username", None),
            me_id=int(me.id),
            reason=stop_reason,
            dest_chat_id=int(cfg.dest_chat_id),
            dest_chat_title=dest_chat_title,
            dest_topic_id=103,
            dest_topic_title=None,
        )
        try:
            await asyncio.shield(
                _relay_send_with_topic_fallback(
                    cfg.bot_token, cfg.dest_chat_id, stop_text, 103,
                )
            )
        except Exception as e:
            relay_log.error("Failed to send shutdown message: %s", e)

        with contextlib.suppress(Exception):
            await client.disconnect()

USERBOT_LOG_FILE: Final[Path] = BASE_DIR / "today_userbot.log"
userbot_log = logging.getLogger("today_userbot")
def userbot_build_date_header_text(now_local: datetime) -> str:
    date_str = now_local.strftime("%d.%m.%Y")
    return f"═══ {date_str} ═══"


def userbot_build_shop_text(now_local: datetime) -> str:
    date_str = now_local.strftime("%d.%m.%Y")
    header = f"═══ {date_str} ═══"
    items = "\n".join(f"{i}." for i in range(1, 11))
    return f"{header}\n{items}"


def userbot_build_today_text(now_local: datetime) -> str:
    date_str = now_local.strftime("%d.%m.%Y")
    return "\n".join(
        [
            f"```{date_str}```",
            "",
            "До созвона:",
            "1. ",
            "2. ",
            "3. ",
            "4. ",
            "5. ",
            "",
            "После созвона:",
            "1. ",
            "2. ",
            "3. ",
            "4. ",
            "5. ",
        ]
    )


def userbot_build_upd_text(now_local: datetime) -> str:
    date_str = now_local.strftime("%d.%m.%Y")
    return "\n".join(
        [
            f"UPD {date_str}",
            "База: ",
            "Пользователь проверки: ",
            "Проблема: ",
            "Результат: ",
            "Детали: ",
        ]
    )


# ---------------------------------------------------------------------------
# Userbot: Env helpers
# ---------------------------------------------------------------------------
def _userbot_env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "y", "on"}


def _userbot_env_int(name: str) -> Optional[int]:
    v = os.environ.get(name)
    if v is None or not v.strip():
        return None
    try:
        return int(v.strip())
    except ValueError:
        userbot_log.warning("bad int env %s=%r", name, v)
        return None


# ---------------------------------------------------------------------------
# Userbot: Handler logic
# ---------------------------------------------------------------------------
def _userbot_resolve_topic_id(
    event: events.NewMessage.Event,
    allow_topic_id: Optional[int],
) -> Optional[int]:
    reply = getattr(event.message, "reply_to", None)
    reply_to_top_id = getattr(reply, "reply_to_top_id", None) if reply else None
    reply_to_msg_id = getattr(reply, "reply_to_msg_id", None) if reply else None

    for candidate in (
        reply_to_top_id,
        reply_to_msg_id,
        getattr(event.message, "reply_to_top_id", None),
        getattr(event.message, "reply_to_msg_id", None),
    ):
        if candidate is not None:
            return candidate

    return allow_topic_id


async def _userbot_handle_command(
    event: events.NewMessage.Event,
    *,
    client: TelegramClient,
    get_me_id: Callable[[], int | None],
    tz: ZoneInfo,
    delete_command: bool,
    allow_chat_id: Optional[int],
    allow_topic_id: Optional[int],
    build_text_fn: Callable[[datetime], str],
    command_name: str,
    parse_mode: Optional[str] = None,
) -> None:
    sender = await event.get_sender()
    sender_id = getattr(sender, "id", None)
    me_id = await get_me_id()

    userbot_log.info(
        "hit /%s | chat_id=%s | sender_id=%s | me_id=%s",
        command_name, event.chat_id, sender_id, me_id,
    )

    if me_id is None or sender_id is None or int(sender_id) != int(me_id):
        userbot_log.info("skip: not my message")
        return

    chat_id = event.chat_id
    if chat_id is None:
        userbot_log.info("skip: chat_id is None")
        return

    if allow_chat_id is not None and int(chat_id) != int(allow_chat_id):
        userbot_log.info("skip: allow_chat_id mismatch (%s != %s)", chat_id, allow_chat_id)
        return

    top_id = _userbot_resolve_topic_id(event, allow_topic_id)

    userbot_log.info(
        "topic detect | msg_id=%s | top_id=%s",
        event.message.id, top_id,
    )

    now_local = datetime.now(tz=tz)
    text = build_text_fn(now_local)

    send_kwargs: dict = {"entity": chat_id, "message": text}
    if top_id is not None:
        send_kwargs["reply_to"] = int(top_id)
    if parse_mode is not None:
        send_kwargs["parse_mode"] = parse_mode

    await client.send_message(**send_kwargs)
    userbot_log.info("sent %s | chat_id=%s | topic_id=%s", command_name, chat_id, top_id)

    if delete_command:
        try:
            await event.delete()
            userbot_log.info("deleted /%s", command_name)
        except Exception as e:
            userbot_log.warning("delete /%s failed: %r", command_name, e)


# ---------------------------------------------------------------------------
# Userbot: Startup status
# ---------------------------------------------------------------------------
async def _userbot_send_startup_status(
    client: TelegramClient,
    me,
    status_chat_id: int,
    status_topic_id: Optional[int],
) -> None:
    if not _startup_messages_enabled():
        userbot_log.info("startup status disabled -> skip")
        return

    username = getattr(me, "username", None)
    account_str = f"Аккаунт: @{username}" if username else f"Аккаунт: id={getattr(me, 'id', None)}"
    text = "\n".join(
        [
            "✅ Today_userbot запущен",
            account_str,
            "Слушаю команды: /today, /upd, /data, /shop",
        ]
    )

    try:
        send_kwargs: dict = {"entity": int(status_chat_id), "message": text}
        if status_topic_id is not None:
            send_kwargs["reply_to"] = int(status_topic_id)
        await client.send_message(**send_kwargs)
        userbot_log.info(
            "startup status sent | chat_id=%s | topic_id=%s",
            status_chat_id,
            status_topic_id,
        )
    except Exception as e:
        if status_topic_id is not None and "Message thread not found" in str(e):
            userbot_log.info(
                "startup status: topic_id invalid -> fallback to main chat | topic_id=%s",
                status_topic_id,
            )
            try:
                await client.send_message(
                    entity=int(status_chat_id),
                    message=text + "\n⚠️ Не удалось отправить в тему, отправлено в общий чат.",
                )
                userbot_log.info("startup status sent (fallback) | chat_id=%s", status_chat_id)
            except Exception as e2:
                userbot_log.exception("startup status send failed (fallback): %r", e2)
        else:
            userbot_log.exception("startup status send failed: %r", e)


def _userbot_can_load_config() -> bool:
    return CONFIG_API_ID_FILE.exists() and CONFIG_API_HASH_FILE.exists()

async def userbot_main(stop_event: asyncio.Event) -> None:
    api_id = _relay_read_required_int(CONFIG_API_ID_FILE, "TG_API_ID")
    api_hash = _relay_read_required_text(CONFIG_API_HASH_FILE, "TG_API_HASH")

    tz_key = os.environ.get("TZ", "Europe/Moscow").strip()
    tz = ZoneInfo(tz_key)
    delete_command = _userbot_env_bool("TODAY_DELETE_COMMAND", True)
    allow_chat_id = _userbot_env_int("TODAY_ALLOW_CHAT_ID")
    allow_topic_id = _userbot_env_int("TODAY_ALLOW_TOPIC_ID")
    session_base = os.environ.get("TG_SESSION", "me_session").strip()
    session_path = str(BASE_DIR / session_base)

    client = TelegramClient(
        session_path,
        api_id,
        api_hash,
        device_model="Today_userbot",
    )

    _me_cache: dict = {}

    async def _get_cached_me_id() -> Optional[int]:
        if "id" not in _me_cache:
            me_obj = await client.get_me()
            _me_cache["id"] = getattr(me_obj, "id", None)
            _me_cache["obj"] = me_obj
        return _me_cache["id"]

    common = dict(
        client=client,
        get_me_id=_get_cached_me_id,
        tz=tz,
        delete_command=delete_command,
        allow_chat_id=allow_chat_id,
        allow_topic_id=allow_topic_id,
    )

    @client.on(events.NewMessage(pattern=r"^/today(@\w+)?(\s|$)"))
    async def on_today(event: events.NewMessage.Event) -> None:
        try:
            await _userbot_handle_command(
                event,
                **common,
                build_text_fn=userbot_build_today_text,
                command_name="today",
                parse_mode="md",
            )
        except Exception as e:
            userbot_log.exception("handler /today error: %r", e)

    @client.on(events.NewMessage(pattern=r"^/upd(@\w+)?(\s|$)"))
    async def on_upd(event: events.NewMessage.Event) -> None:
        try:
            await _userbot_handle_command(
                event,
                **common,
                build_text_fn=userbot_build_upd_text,
                command_name="upd",
                parse_mode="md",
            )
        except Exception as e:
            userbot_log.exception("handler /upd error: %r", e)

    @client.on(events.NewMessage(pattern=r"^/data(@\w+)?(\s|$)"))
    async def on_data(event: events.NewMessage.Event) -> None:
        try:
            await _userbot_handle_command(
                event,
                **common,
                build_text_fn=userbot_build_date_header_text,
                command_name="data",
            )
        except Exception as e:
            userbot_log.exception("handler /data error: %r", e)

    @client.on(events.NewMessage(pattern=r"^/shop(@\w+)?(\s|$)"))
    async def on_shop(event: events.NewMessage.Event) -> None:
        try:
            await _userbot_handle_command(
                event,
                **common,
                build_text_fn=userbot_build_shop_text,
                command_name="shop",
            )
        except Exception as e:
            userbot_log.exception("handler /shop error: %r", e)

    await client.start()

    await _get_cached_me_id()
    me = _me_cache["obj"]

    status_chat_id = _read_optional_int_file(STATUS_CHAT_ID_FILE)
    status_topic_id = _read_optional_int_file(STATUS_TOPIC_ID_FILE)

    userbot_log.info(
        "Today_userbot started | me=%s (%s) | session=%s",
        getattr(me, "username", None),
        getattr(me, "id", None),
        session_path,
    )

    if status_chat_id is not None:
        await _userbot_send_startup_status(client, me, status_chat_id, status_topic_id)

    # Run until disconnected or stop event
    try:
        run_task = asyncio.create_task(client.run_until_disconnected())
        stop_task = asyncio.create_task(stop_event.wait())
        done, pending = await asyncio.wait(
            {run_task, stop_task}, return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
    except asyncio.CancelledError:
        raise
    except Exception as e:
        userbot_log.exception("Today_userbot error: %r", e)
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()
        userbot_log.info("Today_userbot stopped")


# ═════════════════════════════════════════════
#  PART 4 — Combined Entrypoint
# ═════════════════════════════════════════════


def _configure_utf8_stdio() -> None:
    def _wrap(stream: TextIO) -> TextIO:
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
            return stream
        buffer = getattr(stream, "buffer", None)
        if buffer is None:
            return stream
        return io.TextIOWrapper(
            buffer, encoding="utf-8", errors="replace", line_buffering=True
        )

    sys.stdout = _wrap(sys.stdout)
    sys.stderr = _wrap(sys.stderr)


async def _run_combined() -> None:
    token = load_or_prompt_bot_token()
    meet_url = load_or_prompt_meet_url()
    app = build_app(token)
    app.bot_data["meet_url"] = meet_url

    logging.info("combined | starting PTB reminder bot (long polling)")
    async with app:
        await post_init(app)
        try:
            await app.start()
            await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)

            stop_event = asyncio.Event()

            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, stop_event.set)

            relay_status = app.bot_data.setdefault("relay_status", {})

            relay_task: Optional[asyncio.Task] = None
            if _relay_can_load_config():
                try:
                    relay_cfg = RelayConfig.load()
                    relay_status.update(
                        {
                            "configured": True,
                            "running": False,
                            "source_chat_id": int(relay_cfg.source_chat_id),
                            "source_title": None,
                            "source_resolved_id": None,
                            "dest_chat_id": int(relay_cfg.dest_chat_id),
                            "dest_chat_title": None,
                            "dest_topic_id": relay_cfg.dest_topic_id,
                            "dest_topic_title": None,
                            "account_id": None,
                            "account_username": None,
                            "last_error": None,
                        }
                    )
                    relay_task = asyncio.create_task(
                        relay_main(relay_cfg, stop_event, relay_status)
                    )
                    app.bot_data["relay_task"] = relay_task
                    logging.info("combined | relay_meetings started")
                except Exception as e:
                    relay_status.update(
                        {
                            "configured": True,
                            "running": False,
                            "last_error": f"{type(e).__name__}: {e}",
                        }
                    )
                    app.bot_data["relay_task"] = None
                    logging.warning("combined | relay_meetings config error, skipping: %s", e)
            else:
                relay_status.update(
                    {
                        "configured": False,
                        "running": False,
                        "last_error": "config files not found",
                    }
                )
                app.bot_data["relay_task"] = None
                logging.info("combined | relay_meetings config files not found, skipping")

            userbot_task: Optional[asyncio.Task] = None
            if _userbot_can_load_config():
                try:
                    userbot_task = asyncio.create_task(userbot_main(stop_event))
                    logging.info("combined | Today_userbot started")
                except Exception as e:
                    logging.warning("combined | Today_userbot config error, skipping: %s", e)
            else:
                logging.info("combined | Today_userbot config files not found, skipping")

            logging.info("combined | all services running. Press Ctrl+C to stop.")
            await stop_event.wait()
            logging.info("combined | stop signal received, shutting down…")

            for label, task in [("relay", relay_task), ("userbot", userbot_task)]:
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    logging.info("combined | %s stopped", label)

            await app.updater.stop()
            await app.stop()
        finally:
            await post_shutdown(app)


def main() -> None:
    _configure_utf8_stdio()
    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=handlers,
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.info("combined | v3 three-in-one launcher")

    try:
        asyncio.run(_run_combined())
    except FloodWaitError as e:
        raise SystemExit(f"FloodWaitError: sleep {e.seconds} sec") from e
    except KeyboardInterrupt:
        logging.info("combined | interrupted by user")


if __name__ == "__main__":
    main()