"""
bot_parsers.py — парсеры дат, времени и повторений для напоминаний.
Выделено из bot.py при рефакторинге.
"""
from __future__ import annotations
from datetime import datetime, timedelta, time
from typing import Optional
from zoneinfo import ZoneInfo

from config import TZ, UTC, DEFAULT_REMINDER_TIME
from utils import (
    RE_DATE, RE_TIME, RE_TIME_HH, RE_TIME_HHMM,
    RE_IN_ENG, RE_IN_RU, RE_TOMORROW, RE_TODAY, RE_NOW,
    RE_EVERY_EN, RE_EVERY_RU, RE_WEEKDAY_RU, RE_WEEKDAY_EN,
    RE_AT_RU, RE_AT_EN, RE_DAY_AFTER_TOMORROW_RU, RE_DAY_AFTER_TOMORROW_EN,
    RE_HALF_RU, RE_HALF_HOUR_EN, RE_WEEK_RU, RE_WEEK_EN,
    RE_MONTH_UNIT_RU, RE_MONTH_UNIT_EN, RE_ONE_AND_HALF_RU,
    RE_MONTHLY_RU, RE_YEARLY_RU, RE_YEARLY_EN,
    RE_MULTI_WEEKDAY_RU, RE_MULTI_WEEKDAY_EN,
    normalize_time_token, _looks_like_time_token,
    parse_hhmm, parse_time_token,
    normalize_iso_date_token,
    weekday_number, parse_multi_weekdays,
    month_number_from_ru,
    normalize_args_optional_at,
    next_weekday_at, next_multi_weekday_at,
    next_monthly_at, next_yearly_at,
    interval_seconds, parse_date_time_local,
    parse_ru_day_month_year, _is_year_token,
)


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
    # Optional "в"/"at" перед временем (напр. "17 августа в 6:00")
    if idx < len(args) and (RE_AT_RU.match(args[idx]) or RE_AT_EN.match(args[idx])):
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
        if (len(text_tokens) >= 2 and text_tokens[0].lower() in ("в", "во", "at")
                and _looks_like_time_token(text_tokens[1])):
            text_tokens = text_tokens[1:]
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



def _convert_colloquial_time(args: list[str]) -> list[str]:
    """Преобразует разговорное время в HH:MM.
    Примеры:
      "2 часа дня" → "14:00"
      "7 вечера" → "19:00"
      "9 утра" → "09:00"
      "11 ночи" → "23:00"
      "2 часа дня" → "14:00"
      "в два часа дня" → "в 14:00"
    """
    if not args:
        return args
    text = " ".join(args)
    import re as _re
    NUMBER_WORDS = {
        "один": 1, "одного": 1, "одну": 1,
        "два": 2, "две": 2, "двух": 2,
        "три": 3, "трёх": 3, "трех": 3,
        "четыре": 4, "четырех": 4, "четырёх": 4,
        "пять": 5, "пяти": 5,
        "шесть": 6, "шести": 6,
        "семь": 7, "семи": 7,
        "восемь": 8, "восьми": 8,
        "девять": 9, "девяти": 9,
        "десять": 10, "десяти": 10,
        "одиннадцать": 11, "одиннадцати": 11,
        "двенадцать": 12, "двенадцати": 12,
    }
    PERIOD_SHIFT = {
        "утра": lambda h: h if h < 12 else h - 12,
        "дня": lambda h: h + 12 if h < 12 else h,
        "вечера": lambda h: h + 12 if h < 12 else h,
        "ночи": lambda h: h + 12 if 0 < h < 6 else (0 if h == 12 else h),
    }
    # Паттерн: (число/слово) [час/часа/часов] (утра/дня/вечера/ночи)
    num_pattern = r"(\d{1,2}|" + "|".join(NUMBER_WORDS.keys()) + r")"
    pattern = _re.compile(
        num_pattern + r"\s*(?:час|часа|часов|часу)?\s+(утра|дня|вечера|ночи)\b",
        _re.IGNORECASE
    )
    def _repl(m):
        num_token = m.group(1).lower()
        period = m.group(2).lower()
        # "через N дня/дней" — это интервал В СУТКАХ, а не "N часов дня".
        # Если прямо перед совпадением стоит "через" и период — "дня", не трогаем.
        prefix = text[:m.start()].rstrip()
        if period == "\u0434\u043d\u044f" and prefix.lower().endswith("\u0447\u0435\u0440\u0435\u0437"):
            return m.group(0)
        try:
            hour = int(num_token) if num_token.isdigit() else NUMBER_WORDS.get(num_token)
        except Exception:
            return m.group(0)
        if hour is None or not (0 <= hour <= 23):
            return m.group(0)
        new_hour = PERIOD_SHIFT[period](hour)
        return f"{new_hour:02d}:00"
    new_text = pattern.sub(_repl, text)

    # 2) "в N:MM" / "в N.MM" / "в N,MM" → "в HH:MM"
    _t1 = _re.compile(r"\bв\s+(\d{1,2})[.:,](\d{2})\b", _re.IGNORECASE)
    def _t1_repl(m):
        h, mm = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mm < 60:
            return f"в {h:02d}:{mm:02d}"
        return m.group(0)
    new_text = _t1.sub(_t1_repl, new_text)

    # 3) "в N" без последующих цифр и без слов "час/утр/дн/веч/ноч" → "в HH:00"
    _t2 = _re.compile(
        r"\bв\s+(\d{1,2})(?![\d:.])(?!\s*(?:час|часа|часов|часу|утр|дн|веч|ноч))",
        _re.IGNORECASE
    )
    def _t2_repl(m):
        h = int(m.group(1))
        if 0 <= h <= 23:
            return f"в {h:02d}:00"
        return m.group(0)
    new_text = _t2.sub(_t2_repl, new_text)

    # 4) "HH:MM утра/дня/вечера/ночи" → применить PERIOD_SHIFT и удалить период.
    # Это обрабатывает случаи типа "в 6.30 вечера" (после _t1 → "в 06:30 вечера").
    # Main pattern в начале функции требует "N часов", не работает с двоеточием.
    _t3 = _re.compile(
        r"\b(\d{1,2}):(\d{2})\s+(утра|дня|вечера|ночи)\b",
        _re.IGNORECASE,
    )
    def _t3_repl(m):
        h, mm = int(m.group(1)), int(m.group(2))
        period = m.group(3).lower()
        if 0 <= h <= 23 and 0 <= mm < 60:
            new_hour = PERIOD_SHIFT[period](h)
            return f"{new_hour:02d}:{mm:02d}"
        return m.group(0)
    new_text = _t3.sub(_t3_repl, new_text)

    # 5) голое наречие времени в начале (опц. после дня): 'вечером' → '19:00'
    _ADVERB_TIME = {
        "утром": "09:00", "днём": "14:00", "днем": "14:00",
        "вечером": "19:00", "ночью": "23:00",
    }
    if not _re.search(r"\d{1,2}:\d{2}", new_text):
        _adv = _re.compile(
            r"^(сегодня\s+|завтра\s+|послезавтра\s+)?(утром|днём|днем|вечером|ночью)\b",
            _re.IGNORECASE,
        )
        def _adv_repl(m):
            day = m.group(1) or ""
            return f"{day}{_ADVERB_TIME[m.group(2).lower()]}"
        new_text = _adv.sub(_adv_repl, new_text, count=1)
    return new_text.split()



# ── AI-fallback for parse_natural_when_and_text ──────────────────────
def _ai_parse_when_and_text(raw, user_tz):
    """Ask Groq to parse free-form RU reminder phrase.
    Returns (datetime, text) or None on failure."""
    import json
    import subprocess
    from datetime import datetime as _dt
    try:
        with open("/root/telegram_bot/Data/groq_key.txt", encoding="utf-8") as f:
            api_key = f.read().strip()
    except OSError:
        return None
    if not api_key:
        return None
    now_local = datetime.now(tz=user_tz)
    now_iso = now_local.strftime("%Y-%m-%d %H:%M %A")
    system_prompt = (
        "Ты парсер напоминаний на русском. Извлеки из фразы момент времени и "
        "текст напоминания. Верни СТРОГО JSON: "
        '{"datetime": "YYYY-MM-DD HH:MM", "text": "..."}. '
        "Без markdown, без пояснений. "
        "Если несколько чисел — выбери то что относится к самому событию "
        "(встреча, барбершоп и т.п.), а не к расписанию работы. "
        "Если в фразе диапазон времени ('с 12 до 14', 'с 12 часов в 14', 'с 14:00 до 16:00') — бери НАЧАЛО интервала, "
        "потому что пользователь обычно хочет напоминание к началу события. "
        "Пример: 'с 12 до 14 барбершоп' → 12:00, текст 'барбершоп'. "
        "Время отсчитывай от: " + now_iso + ". "
        "Если время не указано — ставь 09:00. "
        'Если фраза не похожа на напоминание — верни {"error": "..."}.'
    )
    body = {
        "model": "openai/gpt-oss-120b",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": raw},
        ],
        "temperature": 0.0,
        "max_tokens": 200,
        "response_format": {"type": "json_object"},
    }
    try:
        cmd = [
            "proxychains4", "-q", "curl", "-s",
            "-X", "POST",
            "https://api.groq.com/openai/v1/chat/completions",
            "-H", "Authorization: Bearer " + api_key,
            "-H", "Content-Type: application/json",
            "-d", json.dumps(body, ensure_ascii=False),
            "--max-time", "20",
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=25)
        if proc.returncode != 0:
            return None
        resp = json.loads(proc.stdout.decode("utf-8"))
        content = resp["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        if "error" in parsed:
            return None
        dt_str = (parsed.get("datetime") or "").replace("T", " ")
        text = (parsed.get("text") or "").strip()
        if not dt_str:
            return None
        dt_local = _dt.strptime(dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=user_tz)
        return dt_local, text
    except Exception:
        return None


def _parse_natural_regex(
    args: list[str],
    *,
    default_text: str,
    require_text: bool,
    user_tz: ZoneInfo = TZ,
) -> tuple[datetime, str]:
    if not args:
        raise ValueError("args")
    # ВАЖНО: convert ДО normalize, чтобы "в 14.00" → "в 14:00" → normalize выкинул "в".
    # Обратный порядок ломал парсинг колоквиального времени с точкой (баг #429).
    args = _convert_colloquial_time(args)
    args = normalize_args_optional_at(args)
    now_local = datetime.now(tz=user_tz)

    def _finalize(dt_local: datetime, text_tokens: list[str]) -> tuple[datetime, str]:
        text = " ".join(text_tokens).strip() or default_text.strip()
        if require_text and not text:
            raise ValueError("text")
        return dt_local, text

    def _default_time_str() -> str:
        return f"{DEFAULT_REMINDER_TIME.hour:02d}:{DEFAULT_REMINDER_TIME.minute:02d}"

    # DD-MM-YYYY or legacy YYYY-MM-DD [HH:MM] text
    if len(args) >= 1 and RE_DATE.match(args[0]):
        date_s = normalize_iso_date_token(args[0])
        if len(args) >= 2 and (RE_TIME.match(args[1]) or _looks_like_time_token(args[1])):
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

        # через секунду/минуту/час/день без числа = 1 единица (NEW)
        _u1 = args[1].lower()
        if _u1.startswith("секунд") or _u1.startswith("sec"):
            return _finalize(now_local + timedelta(seconds=1), args[2:])
        if _u1.startswith("минут") or _u1.startswith("min"):
            return _finalize(now_local + timedelta(minutes=1), args[2:])
        if _u1.startswith("час") or _u1.startswith("hour"):
            return _finalize(now_local + timedelta(hours=1), args[2:])
        if _u1.startswith("ден") or _u1.startswith("дн") or _u1.startswith("сут") or _u1.startswith("day"):
            return _finalize(now_local + timedelta(days=1), args[2:])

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
        # Минимум под тик поллера (10с): короткие интервалы ("через 5 секунд")
        # иначе истекают за время обработки и отбраковываются как "в прошлом".
        if sec < 10:
            sec = 10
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
        len(args) >= 4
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



# ── Public entry point: regex first, AI fallback on any failure or ambiguity ──
def parse_natural_when_and_text(
    args: list[str],
    *,
    default_text: str,
    require_text: bool,
    user_tz: ZoneInfo = TZ,
) -> tuple[datetime, str]:
    """Parse explicit dates deterministically, natural phrases with AI fallback."""
    # Explicit dates are not ambiguous. In particular, do not let an AI
    # fallback silently change an invalid date or a valid date during editing.
    if args and RE_DATE.fullmatch(args[0]):
        return _parse_natural_regex(
            args, default_text=default_text, require_text=require_text, user_tz=user_tz,
        )
    raw_full = " ".join(args).strip()
    regex_result = None
    try:
        regex_result = _parse_natural_regex(
            args,
            default_text=default_text,
            require_text=require_text,
            user_tz=user_tz,
        )
    except ValueError:
        regex_result = None

    # If regex worked AND result text doesn't contain another time token, accept it.
    if regex_result is not None:
        dt_local, text = regex_result
        import re as _re
        # ambiguity check: count standalone hour-like tokens in result text
        # (numbers 0..23 alone, or HH:MM)
        hour_like = _re.findall(r"\b(?:\d{1,2}:\d{2}|\d{1,2})\b", text)
        # filter to those that could be hours (0..24 range)
        suspicious = [t for t in hour_like
                      if (":" in t) or (t.isdigit() and 0 <= int(t) <= 24)]
        if len(suspicious) < 2:
            return dt_local, text
        # else: ambiguous — try AI, fall back to regex result if AI can't help

    # AI fallback (regex failed OR ambiguous)
    ai_result = _ai_parse_when_and_text(raw_full, user_tz)
    if ai_result is not None:
        from datetime import datetime as _dt
        dt_local, text = ai_result
        now_local = _dt.now(tz=user_tz)
        if dt_local <= now_local:
            dt_local = dt_local + timedelta(days=1)
        if not text:
            text = default_text.strip()
        if require_text and not text:
            # AI didn't extract text — keep regex result if we have one
            if regex_result is not None:
                return regex_result
            raise ValueError("text")
        return dt_local, text

    # AI also failed — use regex result if any, else raise
    if regex_result is not None:
        return regex_result
    raise ValueError("format")
