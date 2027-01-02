from __future__ import annotations

import calendar
import re
from datetime import datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from config import (
    TZ, UTC, DEFAULT_TZ_KEY,
)

RE_DATE = re.compile(r"^(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-\d{4})$")
RE_TIME = re.compile(r"^\d{1,2}:\d{2}$")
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
    r"^(понедельник|пн|вторник|вт|среда|среду|ср|четверг|чт|пятница|пятницу|пт|суббота|субботу|сб|воскресенье|воскресение|вс)$",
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
        hh, mm = int(s.split(":")[0]), int(s.split(":")[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError("time")
        return f"{hh:02d}:{mm:02d}"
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
    """Normalize an explicit day-first or legacy ISO date to ISO for storage."""
    s = token.strip()
    if not RE_DATE.fullmatch(s):
        raise ValueError("date")
    first, middle, last = s.split("-")
    if len(first) == 4:
        y, mo, d = int(first), int(middle), int(last)
    else:
        d, mo, y = int(first), int(middle), int(last)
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
        # Trailing запятые/точки от голосового распознавания: "14:00," → "14:00"
        candidate = out[i + 1].rstrip(",.;!?")
        if (RE_AT_RU.match(out[i]) or RE_AT_EN.match(out[i])) and _looks_like_time_token(candidate):
            out[i + 1] = candidate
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


def ai_html(text) -> str:
    """AIHTML v1: ответ ИИ → безопасный HTML для Telegram. Сначала экранируем всё («<», «&», «_»…),
    потом превращаем частую разметку моделей в теги: ```блок```, `код`, **жирный**, # заголовок.
    Раньше ответы со «<» или «_» Telegram отвергал — человек видел сырые звёздочки и теги."""
    import html as _h
    t = _h.escape(str(text or ""), quote=False)
    blocks = []

    def _keep(m):
        blocks.append("<pre>" + m.group(1).strip("\n") + "</pre>")
        return "\x00%d\x00" % (len(blocks) - 1)
    t = re.sub(r"```[\w+-]*\n?(.*?)```", _keep, t, flags=re.S)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    t = re.sub(r"\*\*([^*\n]+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", t)
    return re.sub(r"\x00(\d+)\x00", lambda m: blocks[int(m.group(1))], t)


def h(s) -> str:
    """Экранирование пользовательского текста для parse_mode=HTML."""
    import html as _h
    return _h.escape(str(s or ""), quote=False)


def escape_md(s: str) -> str:
    return re.sub(r"([_*\[\]()~`>#+\-=|{}.!\\])", r"\\\1", s)


def preview_btn(s: str, max_len: int = 18) -> str:
    t = re.sub(r"\s+", " ", s.strip().replace("\n", " "))
    if not t:
        return "…"
    return t if len(t) <= max_len else t[: max_len - 1] + "…"


# ── Безопасная отправка/редактирование ────────────────────────────────────────
# Закрывают три класса проблем: длинные сообщения (>4096), несбалансированный
# parse_mode (Can't parse entities) и пропавшая цель edit (Message to edit not found).

async def safe_send(message, text, parse_mode=None, **kwargs):
    """Ответ: сплит на 4096, при ошибке разметки — без parse_mode. kwargs форвардятся."""
    from telegram.error import BadRequest, TelegramError
    text = text or ""
    chunks = [text[i:i + 4096] for i in range(0, len(text), 4096)] or [""]
    last = None
    n = len(chunks)
    for i2, ch in enumerate(chunks):
        kw = dict(kwargs)
        if i2 != n - 1:
            kw.pop("reply_markup", None)
        try:
            last = await message.reply_text(ch, parse_mode=parse_mode, **kw)
        except BadRequest as e:
            try:
                last = await message.reply_text(ch, **kw)
            except Exception:
                pass
        except TelegramError:
            pass
    return last


async def safe_edit(msg, text, parse_mode=None, **kwargs):
    """Правка: обрезка 4096, фолбэк без parse_mode, при 'not found' — новое сообщение. kwargs форвардятся."""
    from telegram.error import BadRequest, TelegramError
    text = text or ""
    if len(text) > 4096:
        text = text[:4090] + "\u2026"
    try:
        return await msg.edit_text(text, parse_mode=parse_mode, **kwargs)
    except BadRequest as e:
        es = str(e).lower()
        if "not modified" in es:
            return None
        if parse_mode and "parse entities" in es:
            try:
                return await msg.edit_text(text, **kwargs)
            except Exception:
                pass
        try:
            rm = {k: v for k, v in kwargs.items() if k == "reply_markup"}
            return await msg.get_bot().send_message(
                chat_id=msg.chat_id, text=text,
                message_thread_id=getattr(msg, "message_thread_id", None), **rm)
        except Exception:
            return None
    except TelegramError:
        return None
