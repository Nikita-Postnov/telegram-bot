"""
birthday_addon.py — дни рождения с автоповторением каждый год.

Команды:
  /birthday_add Имя ДД.ММ — добавить день рождения
  /birthday_add Имя ДД.ММ.ГГГГ — с годом рождения (покажет сколько лет)
  /birthdays — список всех дней рождения
  /birthday_del Имя — удалить
"""
from __future__ import annotations

import json
import json_storage
import logging
from datetime import datetime, date, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, CallbackQueryHandler

from config import TZ, UTC, DB_PATH, is_allowed

log = logging.getLogger("birthday_addon")

_ALLOWED_PATH   = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
_BIRTHDAY_PATH  = Path("/root/telegram_bot/Data/birthdays.json")
_BDAY_GUESTS_PATH = Path("/root/telegram_bot/Data/bday_guests.txt")


def _bday_guests() -> set[int]:
    """Множество user_id, кому разрешён доступ к функции дней рождения
    (помимо владельца). Один user_id на строку. Сбой чтения = пустой набор."""
    try:
        ids = set()
        for line in _BDAY_GUESTS_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                ids.add(int(line))
        return ids
    except Exception:
        return set()


def _bday_allowed(user_id) -> bool:
    """Доступ к дням рождения: владелец (через is_allowed) ИЛИ гость из списка."""
    try:
        uid = int(user_id)
    except Exception:
        return False
    if uid in _bday_guests():
        return True
    # владелец определяется штатной is_allowed (она же fail-closed)
    return is_allowed(uid, {})


def _bday_guests_write(ids: set) -> None:
    """Перезаписывает файл-список гостей (по одному id на строку)."""
    lines = ["# гости с доступом к дням рождения (один user_id на строку)"]
    lines += [str(i) for i in sorted(ids)]
    _BDAY_GUESTS_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def cmd_add_guest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/add_guest <id> — добавить гостя (только владелец)."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    if not args or not args[0].lstrip("-").isdigit():
        await (update.message or update.effective_message).reply_text(
            "Использование: /add_guest 123456789"
        )
        return
    gid = int(args[0])
    guests = _bday_guests()
    if gid in guests:
        await (update.message or update.effective_message).reply_text(
            f"Гость {gid} уже в списке."
        )
        return
    guests.add(gid)
    _bday_guests_write(guests)
    try:
        from telegram import BotCommand, BotCommandScopeChat
        _gm = [
            BotCommand("birthdays", "Дни рождения"),
            BotCommand("id", "Мой Telegram ID"),
            BotCommand("help", "Помощь"),
        ]
        await context.bot.set_my_commands(_gm, scope=BotCommandScopeChat(chat_id=gid))
        log.info("guest menu set for new guest %s", gid)
    except Exception as _e:
        log.warning("set guest menu for %s failed: %r", gid, _e)
    await (update.message or update.effective_message).reply_text(
        f"✅ Гость {gid} добавлен. Всего гостей: {len(guests)}."
    )


async def cmd_del_guest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/del_guest <id> — убрать гостя (только владелец)."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    if not args or not args[0].lstrip("-").isdigit():
        await (update.message or update.effective_message).reply_text(
            "Использование: /del_guest 123456789"
        )
        return
    gid = int(args[0])
    guests = _bday_guests()
    if gid not in guests:
        await (update.message or update.effective_message).reply_text(
            f"Гостя {gid} нет в списке."
        )
        return
    guests.discard(gid)
    _bday_guests_write(guests)
    # Сбрасываем персональное меню бывшего гостя — вернётся общее.
    try:
        from telegram import BotCommandScopeChat
        await context.bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=gid))
        log.info("guest menu reset for removed guest %s", gid)
    except Exception as _e:
        log.warning("reset guest menu for %s failed: %r", gid, _e)
    await (update.message or update.effective_message).reply_text(
        f"🗑 Гость {gid} удалён. Осталось гостей: {len(guests)}."
    )


async def cmd_guests(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/guests — показать список гостей (только владелец)."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    guests = sorted(_bday_guests())
    if not guests:
        await (update.message or update.effective_message).reply_text(
            "Список гостей пуст.\nДобавить: /add_guest 123456789"
        )
        return
    lines = [f"👥 Гостей: {len(guests)}"] + [f" • {g}" for g in guests]
    from bot_helpers import split_by_lines
    for _chunk in split_by_lines("\n".join(lines)):          # много ДР не влезало в одно сообщение
        await (update.message or update.effective_message).reply_text(_chunk)
_NOTIFY_HOUR    = 7   # время уведомления
_NOTIFY_MINUTE  = 0

MONTHS_RU = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля",
    5: "мая", 6: "июня", 7: "июля", 8: "августа",
    9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}


def _allowed(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed = context.bot_data.get("gpt_allowed_user_id")
    if allowed is None:
        try:
            allowed = int(_ALLOWED_PATH.read_text(encoding="utf-8").strip())
            context.bot_data["gpt_allowed_user_id"] = allowed
        except Exception:
            return True
    return int(user_id) == int(allowed)


# ── Хранилище ─────────────────────────────────────────────────────────────────

def _load() -> list[dict]:
    return json_storage.read(_BIRTHDAY_PATH, expected_type=list)


def _save(data: list[dict]) -> None:
    json_storage.write(_BIRTHDAY_PATH, data)


# ── Расчёт следующего дня рождения ───────────────────────────────────────────

def _next_birthday_ts(day: int, month: int, tz: ZoneInfo) -> int:
    """UTC timestamp следующего дня рождения в 09:00 по TZ."""
    now_local = datetime.now(tz=tz)
    year      = now_local.year

    try:
        candidate = datetime(year, month, day, _NOTIFY_HOUR, _NOTIFY_MINUTE, tzinfo=tz)
    except ValueError:
        # 29 февраля в невисокосный год — берём 28 февраля
        candidate = datetime(year, 2, 28, _NOTIFY_HOUR, _NOTIFY_MINUTE, tzinfo=tz)

    if candidate <= now_local:
        year += 1
        try:
            candidate = datetime(year, month, day, _NOTIFY_HOUR, _NOTIFY_MINUTE, tzinfo=tz)
        except ValueError:
            candidate = datetime(year, 2, 28, _NOTIFY_HOUR, _NOTIFY_MINUTE, tzinfo=tz)

    return int(candidate.astimezone(UTC).timestamp())


def _days_until(day: int, month: int, tz: ZoneInfo) -> int:
    now_local = datetime.now(tz=tz).date()
    year      = now_local.year
    try:
        bd = date(year, month, day)
    except ValueError:
        bd = date(year, 2, 28)
    if bd < now_local:
        try:
            bd = date(year + 1, month, day)
        except ValueError:
            bd = date(year + 1, 2, 28)
    return (bd - now_local).days


# ── Команды ───────────────────────────────────────────────────────────────────

_morph_instance = None


def _normalize_birthday_name(name: str) -> str:
    """Преобразовывает ФИО в формат "ДР <Genitive>". Если уже с префиксом — оставить.

    С стратегия: petrovich (алгоритмическое склонение ФИО) → fallback pymorphy3.
    "Илья Михалин"   → "ДР Ильи Михалина"
    "Анна Суровцева" → "ДР Анны Суровцевой"
    "ДР Иван"        → "ДР Иван" (не трогаем)
    Ворядок слов: 1=имя; 2=имя+фамилия; 3=имя+отчество+фамилия
    """
    s = (name or "").strip()
    if not s:
        return s
    low = s.lower()
    # Если уже есть префикс ДР — склоняем то, что после негп
    if low.startswith("др "):
        rest = s[3:].strip()
        if not rest:
            return s
        # Если все слова уже в родительном (Name/Surn/Patr gent) — не пересклоняем
        try:
            import pymorphy3 as _pm3
            _m = _pm3.MorphAnalyzer()
            def _tag_case(w):
                for v in _m.parse(w):
                    t = str(v.tag)
                    if any(x in t for x in ("Surn","Name","Patr")):
                        return "gent" if "gent" in t else ("nomn" if "nomn" in t else "other")
                return "other"
            cases = [_tag_case(w) for w in rest.split()]
            if cases and cases[0] == "gent":
                return "ДР " + rest
        except Exception:
            pass
        return _normalize_birthday_name(rest)
    if low.startswith("д.р.") or low.startswith("др_") or low == "др":
        return s

    global _morph_instance
    if _morph_instance is None:
        try:
            import pymorphy3
            _morph_instance = pymorphy3.MorphAnalyzer()
        except Exception:
            return f"ДР {s}"
    morph = _morph_instance

    # Определяем пол по`первому слову с тегом Name (через pymorphy3)
    gender = None
    for w in s.split():
        for v in morph.parse(w):
            tag = str(v.tag)
            if "Name" in tag:
                if "masc" in tag:
                    gender = "male"
                elif "femn" in tag:
                    gender = "female"
                break
        if gender:
            break

    # --- petrovich: специализированное склонение ФИО ---
    try:
        from petrovich.main import Petrovich
        from petrovich.enums import Case, Gender as PGender
        p = Petrovich()
        pg = PGender.FEMALE if gender == "female" else PGender.MALE

        words = s.split()

        def _pet(w, wtype):
            try:
                if wtype == "first":
                    r = p.firstname(w, Case.GENITIVE, pg)
                elif wtype == "last":
                    r = p.lastname(w, Case.GENITIVE, pg)
                else:
                    r = p.middlename(w, Case.GENITIVE, pg)
                return r if r else w
            except Exception:
                return w

        if len(words) == 1:
            r = _pet(words[0], "first")
            if r == words[0]:
                r = _pet(words[0], "last")
            out = [r]
        elif len(words) == 2:
            out = [_pet(words[0], "first"), _pet(words[1], "last")]
        elif len(words) == 3:
            out = [_pet(words[0], "first"), _pet(words[1], "middle"), _pet(words[2], "last")]
        else:
            out = [_pet(words[0], "first")] + [_pet(w, "last") for w in words[1:]]

        result = []
        for orig, new in zip(words, out):
            # Если petrovich не склонил слово — fallback pymorphy3
            if new == orig:
                try:
                    variants = morph.parse(orig)
                    chosen = next(
                        (v for v in variants if any(t in str(v.tag) for t in ("Surn", "Name", "Patr"))),
                        variants[0],
                    )
                    inflected = chosen.inflect({"gent"})
                    if inflected and inflected.word:
                        new = inflected.word
                except Exception:
                    pass
            if orig and orig[0].isupper() and new:
                new = new.capitalize()
            result.append(new if new else orig)
        return "ДР " + " ".join(result)
    except Exception:
        pass

    # --- Fallback: pymorphy3 с приоритетом Surn/Name/Patr ---
    out_words = []
    for w in s.split():
        try:
            variants = morph.parse(w)
            chosen = next(
                (v for v in variants if any(t in str(v.tag) for t in ("Surn", "Name", "Patr"))),
                variants[0],
            )
            inflected = chosen.inflect({"gent"})
            if inflected and inflected.word:
                new_w = inflected.word
                if w[0].isupper():
                    new_w = new_w.capitalize()
                out_words.append(new_w)
            else:
                out_words.append(w)
        except Exception:
            out_words.append(w)
    return "ДР " + " ".join(out_words)


async def cmd_birthday_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/birthday_add Имя ДД.ММ или ДД.ММ.ГГГГ"""
    user_id = update.effective_user.id
    if not _bday_allowed(user_id):
        return

    args = context.args or []
    if not args:
        await (update.message or update.effective_message).reply_text(
            "Использование:\n"
            "/birthday_add Иван 15.03\n"
            "/birthday_add Иван Иванов 15.03\n"
            "/birthday_add Иван 15.03.1990 — с годом рождения\n"
            "/birthday_add Маша 5 июня — русский формат\n"
            "/birthday_add Папа 1 января 1960 — с годом"
        )
        return

    # Ищем дату — последний аргумент вида ДД.ММ или ДД.ММ.ГГГГ
    import re
    full_text = " ".join(args).strip()
    # Поддержка "сегодня" / "завтра" как даты
    _today_words = {"сегодня": 0, "today": 0, "завтра": 1, "tomorrow": 1}
    _ft_lower = full_text.lower().split()
    if _ft_lower and _ft_lower[-1] in _today_words:
        from datetime import datetime as _dtnow, timedelta as _td
        _delta = _today_words[_ft_lower[-1]]
        _d = (_dtnow.now(tz=TZ) + _td(days=_delta))
        full_text = " ".join(full_text.split()[:-1]) + f" {_d.day:02d}.{_d.month:02d}"

    # Поддержка русских месяцев: "5 июня", "15 марта 1990"
    _MONTHS_RU = {
        "января": 1, "февраля": 2, "марта": 3, "апреля": 4,
        "мая": 5, "июня": 6, "июля": 7, "августа": 8,
        "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
        "январь": 1, "февраль": 2, "март": 3, "апрель": 4,
        "май": 5, "июнь": 6, "июль": 7, "август": 8,
        "сентябрь": 9, "октябрь": 10, "ноябрь": 11, "декабрь": 12,
    }
    ru_match = re.search(r"(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря|январь|февраль|март|апрель|май|июнь|июль|август|сентябрь|октябрь|ноябрь|декабрь)(?:\s+(\d{4}))?\s*$", full_text, re.IGNORECASE)
    if ru_match:
        _day = int(ru_match.group(1))
        _month = _MONTHS_RU[ru_match.group(2).lower()]
        _year = int(ru_match.group(3)) if ru_match.group(3) else None
        date_str = f"{_day:02d}.{_month:02d}" + (f".{_year}" if _year else "")
        name = full_text[:ru_match.start()].strip()
        if not name:
            await (update.message or update.effective_message).reply_text("Не указано имя.")
            return
        name = _normalize_birthday_name(name)
        date_match = re.search(r"(\d{1,2}\.\d{1,2}(?:\.\d{4})?)\s*$", name + " " + date_str)

    if not ru_match:
        date_match = re.search(r"(\d{1,2}\.\d{1,2}(?:\.\d{4})?)\s*$", full_text)
    if not date_match:
        await (update.message or update.effective_message).reply_text(
            "Не найдена дата. Пример:\n"
            "/birthday_add Иван Иванов 15.03\n"
            "/birthday_add Папа 01.01.1960"
        )
        return
    date_str = date_match.group(1).strip()
    name     = full_text[:date_match.start()].strip()
    if not name:
        await (update.message or update.effective_message).reply_text("Не указано имя.")
        return
    name = _normalize_birthday_name(name)

    # Парсим дату
    birth_year = None
    parts = date_str.split(".")
    if len(parts) == 2:
        try:
            day, month = int(parts[0]), int(parts[1])
        except ValueError:
            await (update.message or update.effective_message).reply_text("Неверный формат даты. Пример: 15.03 или 15.03.1990")
            return
    elif len(parts) == 3:
        try:
            day, month, birth_year = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            await (update.message or update.effective_message).reply_text("Неверный формат даты. Пример: 15.03.1990")
            return
    else:
        await (update.message or update.effective_message).reply_text("Неверный формат даты. Пример: 15.03 или 15.03.1990")
        return

    # Проверяем корректность
    try:
        date(2000, month, day)  # проверка месяца и дня
    except ValueError:
        await (update.message or update.effective_message).reply_text(f"Некорректная дата: {day}.{month}")
        return

    # Создаём напоминание через БД
    from config import now_utc_ts, wake_poller
    import sqlite3

    db  = context.application.bot_data.get("db")
    tz  = TZ
    if db:
        try:
            tz_key = await db.get_user_tz(user_id)
            tz     = ZoneInfo(tz_key)
        except Exception:
            pass

    fire_ts   = _next_birthday_ts(day, month, tz)
    days_left = _days_until(day, month, tz)
    chat_id   = update.effective_chat.id
    thread_id = getattr(update.effective_message, "message_thread_id", None)

    # Текст напоминания
    if birth_year:
        age_next = datetime.now(tz=tz).year - birth_year
        if days_left == 0:
            age_next_str = f" — исполняется {age_next} лет!"
        else:
            age_next_str = f" — исполнится {age_next} лет"
        text = f"Сегодня:\n\n🎂 {name}"
    else:
        text = f"Сегодня:\n\n🎂 {name}"

    # Сохраняем pending и показываем кнопки подтверждения
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    context.bot_data[f'bd_pending:{user_id}'] = {
        'name': name, 'day': day, 'month': month, 'birth_year': birth_year,
        'chat_id': chat_id, 'thread_id': thread_id, 'user_id': user_id,
        'text': text, 'days_left': days_left, 'fire_ts': fire_ts,
    }
    date_display = f'{day} {MONTHS_RU[month]}' + (f' {birth_year} г.' if birth_year else '')
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ Да', callback_data=f'bd_confirm:yes:{user_id}'),
        InlineKeyboardButton('❌ Нет', callback_data=f'bd_confirm:no:{user_id}'),
    ]])
    await (update.message or update.effective_message).reply_text(
        f'Добавить день рождения?\n🎂 {name}\n📅 {date_display}',
        reply_markup=keyboard,
    )

MONTH_NAMES_RU = {
    "январь": 1, "января": 1, "янв": 1,
    "февраль": 2, "февраля": 2, "фев": 2,
    "март": 3, "марта": 3, "мар": 3,
    "апрель": 4, "апреля": 4, "апр": 4,
    "май": 5, "мая": 5,
    "июнь": 6, "июня": 6, "июн": 6,
    "июль": 7, "июля": 7, "июл": 7,
    "август": 8, "августа": 8, "авг": 8,
    "сентябрь": 9, "сентября": 9, "сен": 9,
    "октябрь": 10, "октября": 10, "окт": 10,
    "ноябрь": 11, "ноября": 11, "ноя": 11,
    "декабрь": 12, "декабря": 12, "дек": 12,
}

async def cmd_birthdays(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/birthdays [месяц] — список дней рождения (опционально фильтр по месяцу)."""
    user_id = update.effective_user.id
    if not _bday_allowed(user_id):
        return

    filter_month = None
    args = context.args or []
    if args:
        arg = args[0].lower()
        if arg.isdigit() and 1 <= int(arg) <= 12:
            filter_month = int(arg)
        elif arg in MONTH_NAMES_RU:
            filter_month = MONTH_NAMES_RU[arg]

    birthdays = _load()
    # Каждый видит только свои дни рождения.
    birthdays = [b for b in birthdays if b.get("user_id") == user_id]
    if not birthdays:
        await (update.message or update.effective_message).reply_text(
            "Дней рождения нет.\n"
            "Добавить: /birthday_add Иван 15.03"
        )
        return

    if filter_month:
        birthdays = [b for b in birthdays if b.get("month") == filter_month]
        if not birthdays:
            await (update.message or update.effective_message).reply_text(f"В {MONTHS_RU[filter_month]} дней рождения нет.")
            return

    tz = TZ
    db = context.application.bot_data.get("db")
    if db:
        try:
            tz = ZoneInfo(await db.get_user_tz(user_id))
        except Exception:
            pass

    # Сортируем по дням до ближайшего
    sorted_bd = sorted(birthdays, key=lambda b: _days_until(b["day"], b["month"], tz))

    header = f"🎂 Дни рождения за {MONTHS_RU[filter_month]} ({len(sorted_bd)}):" if filter_month else f"🎂 Дни рождения ({len(sorted_bd)}):"
    lines = [header, ""]
    for b in sorted_bd:
        days_left = _days_until(b["day"], b["month"], tz)
        name      = b["name"]
        day       = b["day"]
        month     = b["month"]
        year      = b.get("birth_year")

        if days_left == 0:
            when = "сегодня! 🎉"
        elif days_left == 1:
            when = f"завтра ({day} {MONTHS_RU[month]})"
        elif days_left <= 7:
            when = f"через {days_left} дней ({day} {MONTHS_RU[month]})"
        elif days_left <= 30:
            when = f"{day} {MONTHS_RU[month]} — через {days_left} дней"
        else:
            when = f"{day} {MONTHS_RU[month]} — через {days_left} дней"

        age_str = ""
        if year:
            age = datetime.now(tz=tz).year - year
            age_str = f" ({age} лет)"

        # Ищем напоминания для этого ДР в БД
        remind_info = []
        if db:
            try:
                import sqlite3 as _sq
                from config import DB_PATH, UTC as _UTC
                conn = _sq.connect(str(DB_PATH))
                conn.row_factory = _sq.Row
                # Ищем точное совпадение — имя должно быть после ": " и перед " —" или концом
                rows = conn.execute(
                    "SELECT next_run_utc_ts FROM reminders "
                    "WHERE user_id=? AND enabled=1 AND ("
                    "text LIKE ? OR text LIKE ?)",
                    (user_id, f"%: {name} —%", f"%: {name}!%")
                ).fetchall()
                conn.close()
                for r in rows:
                    dt = datetime.fromtimestamp(r["next_run_utc_ts"], tz=_UTC).astimezone(tz)
                    remind_info.append(f"    🔔 {dt.strftime('%d.%m %H:%M')}")
            except Exception:
                pass
        lines.append(f"• {name}{age_str} — {when}")
        lines += remind_info

    from bot_helpers import split_by_lines
    for _chunk in split_by_lines("\n".join(lines)):          # много ДР не влезало в одно сообщение
        await (update.message or update.effective_message).reply_text(_chunk)


async def cmd_birthday_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/birthday_del Имя — удалить день рождения."""
    user_id = update.effective_user.id
    if not _bday_allowed(user_id):
        return

    name = " ".join(context.args or []).strip()
    import re
    # отрезаем хвостовую дату (ДД.ММ или ДД.ММ.ГГГГ), чтобы матчинг шёл по чистому имени
    name = re.sub(r"\s*\d{1,2}\.\d{1,2}(?:\.\d{4})?\s*$", "", name).strip()
    if not name:
        await (update.message or update.effective_message).reply_text("Использование: /birthday_del Иван")
        return

    all_bd = _load()

    def _name_matches(stored: str, query: str) -> bool:
        """Сравниваем имена, игнорируя префикс ДР и регистр.
        Дополнительно сравниваем нормализованные (склонённые) формы, чтобы
        удаление по именительному падежу матчило сохранённое склонённое имя:
        ввод "Маша Иванова" находит запись "ДР Маши Ивановой"."""
        s = stored.lower().removeprefix("др ").strip()
        q = query.lower().removeprefix("др ").strip()
        if s == q or stored.lower() == q:
            return True
        try:
            return (_normalize_birthday_name(stored).lower()
                    == _normalize_birthday_name(query).lower())
        except Exception:
            return False

    # Работаем ТОЛЬКО со своими записями; чужие (других user_id) не трогаем.
    mine   = [b for b in all_bd if b.get("user_id") == user_id]
    others = [b for b in all_bd if b.get("user_id") != user_id]
    deleted   = [b for b in mine if _name_matches(b["name"], name)]
    mine_kept = [b for b in mine if not _name_matches(b["name"], name)]

    if not deleted:
        await (update.message or update.effective_message).reply_text(f"День рождения «{name}» не найден.")
        return

    _save(others + mine_kept)

    # Отключаем напоминания в БД
    if deleted:
        import sqlite3 as _sq
        from config import DB_PATH as _DB
        try:
            conn = _sq.connect(str(_DB))
            for b in deleted:
                conn.execute(
                    "UPDATE reminders SET enabled=0 WHERE user_id=? AND text LIKE ?",
                    (user_id, f"%{b['name']}%")
                )
            conn.commit()
            conn.close()
        except Exception as e:
            log.exception("birthday_del db cleanup: %r", e)

    await (update.message or update.effective_message).reply_text(f"🗑 День рождения «{name}» удалён.")



async def cmd_birthday_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/birthday_edit Старое_имя поле=значение — редактировать день рождения.
    
    Примеры:
    /birthday_edit Иван имя=Ваня
    /birthday_edit Иван дата=20.05
    /birthday_edit Иван имя=Ваня дата=20.05
    """
    user_id = update.effective_user.id
    if not _bday_allowed(user_id):
        return

    args = context.args or []
    if not args:
        await (update.message or update.effective_message).reply_text(
            "Использование:\n"
            "/birthday_edit Иван имя=Ваня\n"
            "/birthday_edit ДР Мартышки имя=ДР Андрея\n"
            "/birthday_edit Иван дата=20.05\n"
            "/birthday_edit Иван имя=Ваня дата=20.05"
        )
        return

    # Ищем поля вида ключ=значение — всё до первого из них это имя
    import re as _re
    full_text = " ".join(args).strip()
    field_match = _re.search(r"\s+(имя|дата)=", full_text)
    if not field_match:
        await (update.message or update.effective_message).reply_text(
            "Не найдены поля для изменения.\n"
            "Пример: /birthday_edit ДР Мартышки имя=ДР Андрея"
        )
        return
    old_name = full_text[:field_match.start()].strip()
    params   = full_text[field_match.start():].strip()

    birthdays = _load()
    def _name_matches_edit(stored, query):
        s = stored.lower().removeprefix("др ").strip()
        q = query.lower().removeprefix("др ").strip()
        return s == q or stored.lower() == q
    entry = next((b for b in birthdays
                  if b.get("user_id") == user_id and _name_matches_edit(b['name'], old_name)), None)
    if not entry:
        await (update.message or update.effective_message).reply_text(f"День рождения «{old_name}» не найден.\nСписок: /birthdays")
        return

    # Парсим параметры
    import re
    changes = []

    # Новое имя
    name_match = re.search(r"имя=(\S+)", params, re.IGNORECASE)
    if name_match:
        new_name = name_match.group(1).strip()
        entry["name"] = new_name
        changes.append(f"имя: {old_name} → {new_name}")

    # Новая дата
    date_match = re.search(r"дата=(\d{1,2})\.(\d{1,2})", params, re.IGNORECASE)
    if date_match:
        new_day   = int(date_match.group(1))
        new_month = int(date_match.group(2))
        try:
            date(2000, new_month, new_day)
        except ValueError:
            await (update.message or update.effective_message).reply_text(f"Некорректная дата: {new_day}.{new_month:02d}")
            return
        old_date = f"{entry['day']}.{entry['month']:02d}"
        entry["day"]   = new_day
        entry["month"] = new_month
        changes.append(f"дата: {old_date} → {new_day}.{new_month:02d}")

    if not changes:
        await (update.message or update.effective_message).reply_text(
            "Не удалось распознать что менять.\n"
            "Пример: /birthday_edit Иван имя=Ваня дата=20.05"
        )
        return

    # Обновляем текст напоминания
    entry["reminder_text"] = f"Сегодня:\n\n🎂 {entry['name']}"

    _save(birthdays)

    # ДР хранится в birthdays.json; дублирующее yearly в reminders не создаём. # no reminder-dupe
    db = context.application.bot_data.get("db")
    if False:
        from config import now_utc_ts, wake_poller, UTC
        from zoneinfo import ZoneInfo
        from utils import encode_yearly_spec

        tz = TZ
        try:
            tz = ZoneInfo(await db.get_user_tz(user_id))
        except Exception:
            pass

        fire_ts = _next_birthday_ts(entry["day"], entry["month"], tz)
        spec    = encode_yearly_spec(entry["month"], entry["day"], "07:00")

        # Создаём новое напоминание
        await db.add_yearly(
            chat_id=entry.get("chat_id", update.effective_chat.id),
            user_id=user_id,
            thread_id=entry.get("thread_id"),
            text=entry["reminder_text"],
            yearly_spec=spec,
            next_run_utc_ts=fire_ts,
            created_at_utc_ts=now_utc_ts(),
        )
        await wake_poller(context.application)

    changes_str = "\n".join(f"  • {c}" for c in changes)
    await (update.message or update.effective_message).reply_text(
        f"✅ День рождения обновлён:\n{changes_str}\n\n"
        f"Теперь: {entry['name']} — {entry['day']} {MONTHS_RU[entry['month']]}"
    )


async def cmd_birthday_remind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/birthday_remind Имя дней [ЧЧ:ММ] — напоминание за N дней до ДР.
    
    Примеры:
    /birthday_remind Иван 3 — за 3 дня в 08:00
    /birthday_remind Иван 7 10:00 — за 7 дней в 10:00
    /birthday_remind Иван 0 09:00 — в день рождения в 09:00
    """
    user_id = update.effective_user.id
    if not _bday_allowed(user_id):
        return

    args = context.args or []
    if len(args) < 2:
        await (update.message or update.effective_message).reply_text(
            "Использование:\n"
            "/birthday_remind Иван 3 — за 3 дня в 08:00\n"
            "/birthday_remind Иван 7 10:00 — за 7 дней в 10:00\n"
            "/birthday_remind Иван 0 09:00 — в день рождения\n"
            "/birthday_remind Папа 1 — за день до дня рождения"
        )
        return

    # Парсим аргументы — имя может быть из нескольких слов
    import re
    full_text = " ".join(args).strip()

    # Ищем время ЧЧ:ММ в конце
    time_match = re.search(r"(\d{1,2}:\d{2})\s*$", full_text)
    notify_time = "08:00"
    if time_match:
        notify_time = time_match.group(1)
        full_text = full_text[:time_match.start()].strip()

    # Ищем число дней (последнее число)
    days_match = re.search(r"(\d+)\s*$", full_text)
    if not days_match:
        await (update.message or update.effective_message).reply_text("Не найдено количество дней. Пример: /birthday_remind Иван 3")
        return

    days_before = int(days_match.group(1))
    name        = full_text[:days_match.start()].strip()

    if not name:
        await (update.message or update.effective_message).reply_text("Не указано имя.")
        return

    # Находим день рождения
    birthdays = _load()
    entry = next((b for b in birthdays
                  if b.get("user_id") == user_id and b["name"].lower() == name.lower()), None)
    if not entry:
        await (update.message or update.effective_message).reply_text(
            f"День рождения «{name}» не найден.\n"
            f"Список: /birthdays"
        )
        return

    # Вычисляем дату напоминания
    from config import now_utc_ts, wake_poller, UTC
    from zoneinfo import ZoneInfo
    from utils import encode_yearly_spec

    db = context.application.bot_data.get("db")
    tz = TZ
    if db:
        try:
            tz = ZoneInfo(await db.get_user_tz(user_id))
        except Exception:
            pass

    day   = entry["day"]
    month = entry["month"]
    h, m  = map(int, notify_time.split(":"))

    now_local = datetime.now(tz=tz)
    year      = now_local.year

    # Находим следующую дату ДР
    try:
        bd = datetime(year, month, day, h, m, tzinfo=tz) - timedelta(days=days_before)
    except ValueError:
        bd = datetime(year, 2, 28, h, m, tzinfo=tz) - timedelta(days=days_before)

    if bd <= now_local:
        year += 1
        try:
            bd = datetime(year, month, day, h, m, tzinfo=tz) - timedelta(days=days_before)
        except ValueError:
            bd = datetime(year, 2, 28, h, m, tzinfo=tz) - timedelta(days=days_before)

    fire_ts   = int(bd.astimezone(UTC).timestamp())
    chat_id   = update.effective_chat.id
    thread_id = getattr(update.effective_message, "message_thread_id", None)

    # Текст напоминания
    if days_before == 0:
        remind_text = f"Сегодня:\n\n🎂 {name}"
    elif days_before == 1:
        remind_text = f"🎂 Завтра день рождения: {name}! ({day} {MONTHS_RU[month]})"
    else:
        remind_text = f"🎂 Через {days_before} дней день рождения: {name} ({day} {MONTHS_RU[month]})"

    if db:
        # Создаём ежегодное напоминание
        # Дата напоминания = ДР - days_before дней
        remind_month = bd.month
        remind_day   = bd.day
        spec = encode_yearly_spec(remind_month, remind_day, notify_time)
        rid  = await db.add_yearly(
            chat_id=chat_id,
            user_id=user_id,
            thread_id=thread_id,
            text=remind_text,
            yearly_spec=spec,
            next_run_utc_ts=fire_ts,
            created_at_utc_ts=now_utc_ts(),
        )
        await wake_poller(context.application)

        days_left = (bd.date() - now_local.date()).days
        if days_left == 0:
            when = "сегодня"
        elif days_left == 1:
            when = "завтра"
        else:
            when = f"через {days_left} дней"

        await (update.message or update.effective_message).reply_text(
            f"✅ Напоминание #{rid} создано!\n"
            f"👤 {name} — {day} {MONTHS_RU[month]}\n"
            f"⏰ За {days_before} дн. в {notify_time}\n"
            f"📅 Первое напоминание: {when} ({bd.strftime('%d.%m.%Y')})"
        )
        log.info("birthday_remind | id=%s user=%s name=%s days_before=%s", rid, user_id, name, days_before)
    else:
        await (update.message or update.effective_message).reply_text("❌ БД недоступна.")

# ── Регистрация ───────────────────────────────────────────────────────────────



async def cmd_birthday_confirm_cb(update, context):
    """Callback для подтверждения добавления ДР."""
    from telegram.ext import ContextTypes
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")
    action = parts[1]
    owner_id = int(parts[2])
    user_id = query.from_user.id
    if user_id != owner_id:
        await query.answer("Это не ваш запрос.", show_alert=True)
        return
    pending = context.bot_data.pop(f"bd_pending:{user_id}", None)
    if not pending:
        await query.edit_message_text("⏱ Запрос устарел.")
        return
    if action == "no":
        await query.edit_message_text("❌ Отменено.")
        return
    # Сохраняем
    from config import now_utc_ts, wake_poller
    name        = pending["name"]
    day         = pending["day"]
    month       = pending["month"]
    birth_year  = pending["birth_year"]
    chat_id     = pending["chat_id"]
    thread_id   = pending["thread_id"]
    text        = pending["text"]
    days_left   = pending["days_left"]
    fire_ts     = pending["fire_ts"]
    birthdays = _load()
    # Дедуп по имени — ТОЛЬКО среди своих записей, чужие не трогаем.
    birthdays = [b for b in birthdays
                 if not (b.get("user_id") == user_id and b["name"].lower() == name.lower())]
    birthdays.append({
        "name": name, "day": day, "month": month, "birth_year": birth_year,
        "reminder_text": text, "chat_id": chat_id, "thread_id": thread_id, "user_id": user_id,
    })
    _save(birthdays)
    # ДР сохранён в birthdays.json; рассылку делает check_birthdays_daily. # no reminder-dupe
    if days_left == 0:
        when_str = "сегодня! 🎉"
    elif days_left == 1:
        when_str = "завтра"
    else:
        when_str = f"через {days_left} дней"
    date_display = f"{day} {MONTHS_RU[month]}" + (f" {birth_year} г." if birth_year else "")
    await query.edit_message_text(
        f"🎂 Добавлен день рождения!\n"
        f"Имя: {name}\nДата: {date_display}\n"
        f"День рождения: {when_str}"
    )

async def cmd_birthday_test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/birthday_test — превью ближайших ДР (4..0 дней) + ручной запуск рассылки."""
    user_id = update.effective_user.id
    if not _bday_allowed(user_id):
        return
    import json
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    reply = (update.message or update.effective_message).reply_text

    # Строим превью прямо в текущем чате
    try:
        bdays = json.loads(_BIRTHDAY_PATH.read_text(encoding="utf-8"))
    except Exception:
        bdays = []
    # Превью — только свои ДР.
    bdays = [b for b in bdays if b.get("user_id") == user_id]
    now = datetime.now(tz=ZoneInfo("Europe/Moscow"))
    labels = {0: "🎂 Сегодня", 1: "⏰ Завтра", 2: "📅 Послезавтра",
              3: "📅 Через 3 дня", 4: "📅 Через 4 дня"}
    out = ["🔎 <b>Проверка ДР (ближайшие 4 дня)</b>", ""]
    found = False
    for delta in range(5):
        d = (now + timedelta(days=delta)).date()
        hits = [b for b in bdays if b.get("day") == d.day and b.get("month") == d.month]
        if hits:
            found = True
            out.append(f"<b>{labels[delta]}</b> ({d.day:02d}.{d.month:02d}):")
            for b in hits:
                yr = b.get("birth_year")
                age = f" ({d.year - yr})" if yr else ""
                out.append(f"  🎂 {b.get('name','?')}{age}" + _gift_lines(b))
    if not found:
        out.append("Нет ДР в ближайшие 4 дня.")

    # НП: Тестовая команда не сбрасывает общую историю рассылки и не затрагивает чужие чаты.
    sent_note = ""
    try:
        sent = await check_birthdays_daily(
            context.application, only_user_id=user_id, force=True
        )
        sent_note = f"\n\n📤 Тестовая отправка: {sent} сообщений. История ежедневной рассылки не изменена."
    except Exception as e:
        sent_note = f"\n\n❌ Ошибка тестовой рассылки: {e}"

    await reply("\n".join(out) + sent_note, parse_mode="HTML")

def setup(app: Application) -> None:
    app.add_handler(CommandHandler("birthday_add",    cmd_birthday_add))
    app.add_handler(CommandHandler("birthdays",       cmd_birthdays))
    app.add_handler(CommandHandler("birthday_del",    cmd_birthday_del))
    app.add_handler(CommandHandler("birthday_edit",   cmd_birthday_edit))
    app.add_handler(CommandHandler("birthday_remind", cmd_birthday_remind))
    app.add_handler(CommandHandler("add_guest", cmd_add_guest))
    app.add_handler(CommandHandler("del_guest", cmd_del_guest))
    app.add_handler(CommandHandler("guests",    cmd_guests))
    app.add_handler(CommandHandler("birthday_test", cmd_birthday_test))
    app.add_handler(CallbackQueryHandler(cmd_birthday_confirm_cb, pattern=r"^bd_confirm:"), group=-1)
    log.info("birthday_addon | registered: /birthday_add /birthdays /birthday_del /birthday_edit /birthday_remind")


# ═══ Ежедневная автопроверка ДР ═══

_birthday_auto_state_path = __import__("pathlib").Path("/root/telegram_bot/Data/birthday_auto.json")

def _gifts_of(b) -> list[str]:
    """BDAYGIFT v1: идеи подарков, записанные в MiniApp (поле gifts)."""
    g = b.get("gifts") if isinstance(b, dict) else None
    if not isinstance(g, list):
        return []
    return [" ".join(str(x).split())[:200] for x in g if isinstance(x, str) and x.strip()][:20]


def _gift_lines(b) -> str:
    import html as _h
    g = _gifts_of(b)
    if not g:
        return ""
    more = f" …и ещё {len(g) - 5}" if len(g) > 5 else ""
    return "\n    \U0001f381 " + "; ".join(_h.escape(x) for x in g[:5]) + more


def _persist_birthday_auto_state(state: dict) -> None:
    # НП: Сохраняем подтверждённые отправки до обработки следующего получателя.
    import os
    import tempfile
    path = _birthday_auto_state_path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".birthday-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


async def check_birthdays_daily(app, *, due_only=False, only_user_id=None, force=False) -> int:
    """Рассылка ДР из birthdays.json, персонально и без дублей в течение дня."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from notification_preferences import user_preferences
    from features_addon import is_quiet_now

    try:
        state = json.loads(_birthday_auto_state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}
    users_sent = state.get("users")
    legacy_state = not isinstance(users_sent, dict)
    users_sent = users_sent if isinstance(users_sent, dict) else {}

    bdays_path = Path("/root/telegram_bot/Data/birthdays.json")
    try:
        bdays = json.loads(bdays_path.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(bdays, list):
        return 0

    message_count = 0

    months = {1: "января", 2: "февраля", 3: "марта", 4: "апреля", 5: "мая",
              6: "июня", 7: "июля", 8: "августа", 9: "сентября",
              10: "октября", 11: "ноября", 12: "декабря"}
    labels = {
        0: "\U0001f382 <b>Сегодня день рождения:</b>",
        1: "\u23f0 <b>Завтра день рождения:</b>",
        2: "\U0001f4c5 <b>Послезавтра день рождения:</b>",
        3: "\U0001f4c5 <b>Через 3 дня день рождения:</b>",
        4: "\U0001f4c5 <b>Через 4 дня день рождения:</b>",
        7: "\U0001f381 <b>Через неделю день рождения — время выбрать подарок:</b>",
    }

    def format_birthday(b, year):
        name = b.get("name", "?")
        birth_year = b.get("birth_year")
        age = f" ({year - birth_year} лет)" if isinstance(birth_year, int) else ""
        return f"\U0001f382 {name}{age}" + _gift_lines(b)

    by_owner = {}
    for b in bdays:
        if not isinstance(b, dict) or not b.get("chat_id"):
            continue
        try:
            uid = int(b.get("user_id") or _OWNER_ID_STR)
        except (ValueError, TypeError):
            continue
        by_owner.setdefault(uid, []).append(b)

    for uid, mine in by_owner.items():
        if only_user_id is not None and uid != int(only_user_id):
            continue
        tz = ZoneInfo("Europe/Moscow")
        try:
            tz_map = getattr(app, "bot_data", {}).get("user_tz", {})
            tz = ZoneInfo(tz_map.get(uid, "Europe/Moscow"))
        except (ValueError, KeyError, TypeError):
            pass
        now = datetime.now(tz=tz)
        today = now.strftime("%Y-%m-%d")
        key = str(uid)
        if not force and users_sent.get(key) == today:
            continue
        # НП: Старый глобальный маркер предотвращает повторную рассылку в день миграции.
        if not force and legacy_state and str(state.get("last", "")).startswith(today):
            users_sent[key] = today
            continue

        prefs = user_preferences(uid)
        if due_only and not force:
            digest_time = _notify_time_for_user(uid)
            setting = prefs["birthday_time"] or digest_time
            hh, mm = map(int, setting.split(":"))
            if (now.hour, now.minute) < (hh, mm):
                continue

        if not prefs["birthday_enabled"] and not force:
            continue

        by_chat = {}
        for delta in prefs["birthday_days"]:
            day = now.date() + timedelta(days=delta)
            for b in mine:
                if b.get("day") != day.day or b.get("month") != day.month:
                    continue
                if delta == 7 and not _gifts_of(b):
                    continue
                cid = b["chat_id"]
                slot = by_chat.setdefault(cid, {"tid": b.get("thread_id"), "by_delta": {}})
                slot["by_delta"].setdefault(delta, (day.year, []))[1].append(b)

        # НП: У каждого чата отдельное подтверждение, чтобы сбой одного чата
        # НП: не вызвал повторную отправку уже доставленного другому чату.
        chat_mark = f"{uid}:{today}"
        sent_chats = state.get("sent_chats")
        if not isinstance(sent_chats, dict):
            sent_chats = {}
        delivered = set(str(value) for value in sent_chats.get(chat_mark, []))
        failed = False
        for cid, slot in by_chat.items():
            if not force and str(cid) in delivered:
                continue
            lines = []
            for delta in prefs["birthday_days"]:
                if delta not in slot["by_delta"]:
                    continue
                year, matched = slot["by_delta"][delta]
                lines.extend([labels[delta], ""])
                lines.extend(format_birthday(b, year) for b in matched)
                lines.append("")
            message = "\n".join(lines).strip()
            if not message:
                continue
            try:
                await app.bot.send_message(
                    chat_id=cid,
                    message_thread_id=slot["tid"] if int(cid) < 0 else None,
                    text=message,
                    parse_mode="HTML",
                    disable_notification=is_quiet_now(uid),
                )
                message_count += 1
                if not force:
                    delivered.add(str(cid))
                    sent_chats[chat_mark] = sorted(delivered)
                    state["sent_chats"] = sent_chats
                    _persist_birthday_auto_state(state)
            except Exception as exc:
                failed = True
                log.error("birthday send error for uid=%s chat=%s: %r", uid, cid, exc)
        if not failed and not force:
            users_sent[key] = today

    if not force:
        state["users"] = users_sent
        state["last"] = datetime.now(tz=ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d")
        _persist_birthday_auto_state(state)
    return message_count


def _notify_time_for_user(user_id: int) -> str:
    """Время ДР по умолчанию следует за временем дайджеста этого пользователя."""
    try:
        config = json.loads(_DIGEST_CFG_PATH.read_text(encoding="utf-8"))
        value = config.get(str(user_id), {}).get("time", "07:30")
        hour, minute = map(int, value.split(":"))
        if 0 <= hour < 24 and 0 <= minute < 60:
            return f"{hour:02d}:{minute:02d}"
    except Exception:
        pass
    return "07:30"


_DIGEST_CFG_PATH = Path("/root/telegram_bot/Data/digest_config.json")
_OWNER_ID_STR    = "507121583"

def _notify_time() -> tuple[int, int]:
    """Время утренних уведомлений (общее с дайджестом) из digest_config.json. Дефолт 07:30."""
    try:
        cfg = json.loads(_DIGEST_CFG_PATH.read_text(encoding="utf-8"))
        t   = cfg.get(_OWNER_ID_STR, {}).get("time", "07:30")
        hh, mm = map(int, t.split(":"))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    except Exception:
        pass
    return 7, 30


async def schedule_birthday_check(app: Application) -> None:
    """Проверка пользовательского времени ДР; уже отправленные сутки не дублируем."""
    import asyncio

    async def _loop():
        while True:
            try:
                await check_birthdays_daily(app, due_only=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("birthday_check error: %r", exc)
            await asyncio.sleep(30)

    app.bot_data["birthday_check_task"] = asyncio.create_task(_loop())
    log.info("birthday_addon | personal notification times enabled")
