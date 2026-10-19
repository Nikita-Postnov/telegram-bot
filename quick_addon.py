"""
quick_addon.py — быстрые команды.

  /today_plan  — напоминания на сегодня по времени
  /week        — напоминания на текущую неделю
  /q       — кнопки быстрого создания напоминания
  /calc        — калькулятор с поддержкой процентов
"""
from __future__ import annotations

import logging
from rate_limiter import check_rate_limit
import math
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

from config import DB_PATH, TZ, UTC, is_allowed

log = logging.getLogger("quick_addon")

_ALLOWED_PATH = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")

WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
MONTHS_RU   = ["", "янв", "фев", "мар", "апр", "май", "июн",
                "июл", "авг", "сен", "окт", "ноя", "дек"]


def _allowed(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed = context.bot_data.get("gpt_allowed_user_id")
    if allowed is None:
        try:
            allowed = int(_ALLOWED_PATH.read_text(encoding="utf-8").strip())
            context.bot_data["gpt_allowed_user_id"] = allowed
        except Exception:
            return True
    return int(user_id) == int(allowed)


def _get_reminders_range(user_id: int, tz: ZoneInfo, days: int) -> list[dict]:
    now_local   = datetime.now(tz=tz)
    day_start   = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end     = day_start + timedelta(days=days)
    start_ts    = int(day_start.astimezone(UTC).timestamp())
    end_ts      = int(day_end.astimezone(UTC).timestamp())
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, text, kind, next_run_utc_ts FROM reminders "
            "WHERE user_id=? AND enabled=1 AND next_run_utc_ts BETWEEN ? AND ? "
            "ORDER BY next_run_utc_ts ASC",
            (user_id, start_ts, end_ts),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        log.exception("get_reminders_range: %r", e)
        return []


def _fmt_reminder_line(r: dict, tz: ZoneInfo) -> str:
    dt   = datetime.fromtimestamp(r["next_run_utc_ts"], tz=UTC).astimezone(tz)
    time = dt.strftime("%H:%M")
    text = r["text"]
    if len(text) > 55:
        text = text[:52] + "…"
    kind_icons = {
        "once": "🔔", "every": "🔄", "weekdays": "📅",
        "weekly": "📅", "monthly": "🗓", "yearly": "🎯",
        "multi_weekly": "📅",
    }
    icon = kind_icons.get(r.get("kind", "once"), "🔔")
    return f"{icon} {time} — {text}"


# ── /today_plan ───────────────────────────────────────────────────────────────

def _get_active_todos(user_id, max_items: int = 10) -> list[str]:
    """Возвращает список активных задач из /todo."""
    import json
    from pathlib import Path
    try:
        data = json.loads(Path("/root/telegram_bot/Data/todos.json").read_text(encoding="utf-8"))
    except Exception:
        return []

    priority_order = {"high": 0, "normal": 1, "low": 2}
    priority_icons = {"high": "🔴", "normal": "🟡", "low": "🟢"}
    lines = []

    def _emit(list_name, tasks):
        if not isinstance(tasks, list):
            return
        active = sorted(
            [t for t in tasks if isinstance(t, dict) and not t.get("done")],
            key=lambda t: priority_order.get(t.get("priority", "normal"), 1)
        )
        if active:
            lines.append(f"📋 {list_name}:")
            for t in active[:max_items]:
                icon = priority_icons.get(t.get("priority", "normal"), "🟡")
                _txt = t.get("text", "")
                text = _txt[:50] + "…" if len(_txt) > 50 else _txt
                lines.append(f"  {icon} {text}")

    # только задачи этого пользователя (раньше — всех пользователей файла)
    mine = data.get(str(user_id))
    if isinstance(mine, dict):
        for list_name, tasks in mine.items():
            _emit(list_name, tasks)
    if str(user_id) == "507121583":  # старый плоский формат — это задачи владельца
        for key, value in data.items():
            if isinstance(value, list):
                _emit(key, value)

    return lines


async def cmd_today_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    db = context.application.bot_data.get("db")
    tz_key = "Europe/Moscow"
    if db:
        try:
            tz_key = await db.get_user_tz(user_id)
        except Exception:
            pass
    tz        = ZoneInfo(tz_key)
    now_local = datetime.now(tz=tz)
    rows      = _get_reminders_range(user_id, tz, 1)

    weekday  = WEEKDAYS_RU[now_local.weekday()]
    date_str = now_local.strftime("%d.%m.%Y")
    lines    = [f"📋 План на сегодня — {weekday}, {date_str}", ""]

    if not rows:
        lines.append("Напоминаний на сегодня нет 🎉")
    else:
        # Группируем по периодам дня
        morning   = [r for r in rows if datetime.fromtimestamp(r["next_run_utc_ts"], tz=UTC).astimezone(tz).hour < 12]
        afternoon = [r for r in rows if 12 <= datetime.fromtimestamp(r["next_run_utc_ts"], tz=UTC).astimezone(tz).hour < 18]
        evening   = [r for r in rows if datetime.fromtimestamp(r["next_run_utc_ts"], tz=UTC).astimezone(tz).hour >= 18]

        if morning:
            lines.append("🌅 Утро:")
            lines += [f"  {_fmt_reminder_line(r, tz)}" for r in morning]
            lines.append("")
        if afternoon:
            lines.append("☀️ День:")
            lines += [f"  {_fmt_reminder_line(r, tz)}" for r in afternoon]
            lines.append("")
        if evening:
            lines.append("🌙 Вечер:")
            lines += [f"  {_fmt_reminder_line(r, tz)}" for r in evening]

        lines.append("")
        lines.append(f"Всего: {len(rows)} напоминаний")

    # Добавляем активные задачи из /todo
    todo_lines = _get_active_todos(user_id)
    if todo_lines:
        lines.append("")
        lines.append("━━━ Активные задачи ━━━")
        lines += todo_lines

    await update.message.reply_text("\n".join(lines))


# ── /week ─────────────────────────────────────────────────────────────────────

async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    db = context.application.bot_data.get("db")
    tz_key = "Europe/Moscow"
    if db:
        try:
            tz_key = await db.get_user_tz(user_id)
        except Exception:
            pass
    tz   = ZoneInfo(tz_key)
    rows = _get_reminders_range(user_id, tz, 7)

    now_local = datetime.now(tz=tz)
    lines     = [f"📅 Напоминания на неделю ({now_local.strftime('%d.%m')} — {(now_local + timedelta(days=6)).strftime('%d.%m')})", ""]

    if not rows:
        lines.append("На этой неделе напоминаний нет 🎉")
        await update.message.reply_text("\n".join(lines))
        return

    # Группируем по дням
    by_day: dict[str, list] = {}
    for r in rows:
        dt      = datetime.fromtimestamp(r["next_run_utc_ts"], tz=UTC).astimezone(tz)
        day_key = dt.strftime("%Y-%m-%d")
        by_day.setdefault(day_key, []).append(r)

    for day_key in sorted(by_day.keys()):
        day_rows  = by_day[day_key]
        dt        = datetime.strptime(day_key, "%Y-%m-%d").replace(tzinfo=tz)
        weekday   = WEEKDAYS_RU[dt.weekday()]
        month_str = MONTHS_RU[dt.month]
        is_today  = day_key == now_local.strftime("%Y-%m-%d")
        prefix    = " (сегодня)" if is_today else ""
        lines.append(f"── {weekday} {dt.day} {month_str}{prefix} ──")
        for r in day_rows:
            lines.append(f"  {_fmt_reminder_line(r, tz)}")
        lines.append("")

    lines.append(f"Всего: {len(rows)} напоминаний")
    await update.message.reply_text("\n".join(lines))


# ── /quick ────────────────────────────────────────────────────────────────────

async def cmd_quick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/q — кнопки быстрого создания напоминания."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⏱ 15 мин",  callback_data="quick:15m"),
            InlineKeyboardButton("⏱ 30 мин",  callback_data="quick:30m"),
            InlineKeyboardButton("⏱ 1 час",   callback_data="quick:1h"),
        ],
        [
            InlineKeyboardButton("⏱ 2 часа",  callback_data="quick:2h"),
            InlineKeyboardButton("⏱ 3 часа",  callback_data="quick:3h"),
            InlineKeyboardButton("⏱ 6 час",   callback_data="quick:6h"),
        ],
        [
            InlineKeyboardButton("🌅 Завтра 9:00",  callback_data="quick:tomorrow_9"),
            InlineKeyboardButton("🌆 Завтра 14:00", callback_data="quick:tomorrow_14"),
        ],
        [
            InlineKeyboardButton("📅 Через неделю",  callback_data="quick:week"),
        ],
        [
            InlineKeyboardButton("📆 Указать дату и время",  callback_data="quick:custom"),
        ],
        [
            InlineKeyboardButton("🎤 Голосом или текстом",  callback_data="quick:voice"),
        ],
    ])
    await update.message.reply_text(
        "⚡ Быстрое напоминание — выбери когда:",
        reply_markup=kb,
    )


async def on_quick_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q is None:
        return
    await q.answer()

    user_id = q.from_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    data = q.data or ""
    if not data.startswith("quick:"):
        return

    action = data[6:]

    db = context.application.bot_data.get("db")
    tz_key = "Europe/Moscow"
    if db:
        try:
            tz_key = await db.get_user_tz(user_id)
        except Exception:
            pass
    tz        = ZoneInfo(tz_key)
    now_local = datetime.now(tz=tz)
    now_ts    = int(now_local.astimezone(UTC).timestamp())

    # Вычисляем время срабатывания
    label_map = {
        "15m": ("через 15 минут", 15 * 60),
        "30m": ("через 30 минут", 30 * 60),
        "1h":  ("через 1 час",    3600),
        "2h":  ("через 2 часа",   7200),
        "3h":  ("через 3 часа",   10800),
        "6h":  ("через 6 часов",  21600),
    }

    rel_offset = None
    if action in label_map:
        label, rel_offset = label_map[action]
        fire_ts = now_ts + rel_offset
    elif action == "tomorrow_9":
        t = now_local.replace(hour=9, minute=0, second=0, microsecond=0) + timedelta(days=1)
        fire_ts = int(t.astimezone(UTC).timestamp())
        label   = "завтра в 09:00"
    elif action == "tomorrow_14":
        t = now_local.replace(hour=14, minute=0, second=0, microsecond=0) + timedelta(days=1)
        fire_ts = int(t.astimezone(UTC).timestamp())
        label   = "завтра в 14:00"
    elif action == "week":
        t = now_local + timedelta(weeks=1)
        fire_ts = int(t.astimezone(UTC).timestamp())
        label   = "через неделю"
    elif action == "voice":
        # Ждём голосовое или текст со свободной формой "когда + что"
        context.user_data["quick_voice_pending"] = {
            "chat_id":   q.message.chat.id,
            "thread_id": q.message.message_thread_id,
            "at":        now_ts,
        }
        await q.edit_message_text(
            "🎤 Запиши голосовое или напиши текстом, например:\n"
            "<code>завтра в 14:00 позвонить Маше</code>\n"
            "<code>через 30 минут чайник</code>\n"
            "<code>в пятницу к вечеру отчёт</code>",
            parse_mode="HTML",
        )
        return
    elif action == "custom":
        # Ждём ввода даты — особый pending
        context.user_data["quick_custom_pending"] = {
            "chat_id":   q.message.chat.id,
            "thread_id": q.message.message_thread_id,
            "at":        now_ts,
        }
        await q.edit_message_text(
            "📆 Введи дату и время напоминания, например:\n"
            "<code>2026-05-15 14:30</code>\n"
            "или <code>15.05.2026 14:30</code>\n"
            "или <code>15.05 14:30</code> (текущий год)",
            parse_mode="HTML",
        )
        return
    else:
        return

    # Сохраняем pending в user_data и просим текст
    context.user_data["quick_pending"] = {
        "fire_ts":    fire_ts,
        "offset_sec": rel_offset,
        "label":      label,
        "chat_id":    q.message.chat.id,
        "thread_id":  q.message.message_thread_id,
        "at":         now_ts,
    }
    await q.edit_message_text(
        f"⚡ Напоминание {label}.\n\n"
        f"Напиши текст напоминания:"
    )


async def on_quick_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ловим текст после выбора времени в /quick."""
    user_id = update.effective_user.id
    if not user_id:
        return
    allowed, error_msg = check_rate_limit(user_id)
    if not allowed:
        from bot_helpers import send_to_context  # раньше не импортировалось → падение при лимите
        await send_to_context(update, context, error_msg)
        return
    if not is_allowed(user_id, context.bot_data):
        return

    if update.message is None:
        return
    # Сначала проверяем custom_pending (ждём дату от пользователя)
    # Сначала проверяем voice_pending — свободная форма через AI
    voice_pending = context.user_data.get("quick_voice_pending")
    if voice_pending:
        from telegram.ext import ApplicationHandlerStop
        text = (update.message.text or "").strip()
        if not text or text.startswith("/"):
            return
        from config import now_utc_ts as _now_utc_ts
        if _now_utc_ts() - voice_pending["at"] > 300:
            context.user_data.pop("quick_voice_pending", None)
            return
        context.user_data.pop("quick_voice_pending", None)
        # Парсим через AI _ai_parse_reminder
        try:
            from rem_handlers import _ai_parse_reminder
            db = context.application.bot_data.get("db")
            tz_key = "Europe/Moscow"
            if db:
                try: tz_key = await db.get_user_tz(user_id)
                except Exception: pass
            tz = ZoneInfo(tz_key)
            dt_local, rem_text = await _ai_parse_reminder(text, tz, "")
            _now = datetime.now(tz=tz)
            if dt_local <= _now:
                if (_now - dt_local).total_seconds() <= 120:
                    dt_local = _now + timedelta(seconds=5)
                else:
                    await update.message.reply_text("❌ Время в прошлом. Попробуй ещё раз.")
                    return
            fire_ts = int(dt_local.astimezone(UTC).timestamp())
            #НП: Показываем черновик вместо немедленного сохранения.
            from voice_reminder_confirm import show_draft
            await show_draft(
                update, context,
                text=rem_text,
                fire_ts=fire_ts,
                chat_id=voice_pending["chat_id"],
                thread_id=voice_pending.get("thread_id"),
                tz=tz_key,
            )
        except ValueError as _ve:
            if str(_ve) == "past":
                await update.message.reply_text("❌ Время в прошлом. Попробуй ещё раз.")
            else:
                log.exception("quick voice parse error: %r", _ve)
                #НП: Не раскрываем пользователю технические сообщения исключений.
                await update.message.reply_text(
                    "❌ Не удалось разобрать напоминание. Попробуй ещё раз."
                )
        except Exception as e:
            log.exception("quick voice parse error: %r", e)
            #НП: При сбое ИИ показываем понятное сообщение вместо деталей исключения.
            await update.message.reply_text(
                "❌ Не удалось подготовить напоминание. Попробуй ещё раз."
            )
        raise ApplicationHandlerStop
    custom_pending = context.user_data.get("quick_custom_pending")
    if custom_pending:
        from telegram.ext import ApplicationHandlerStop
        text = (update.message.text or "").strip()
        if not text or text.startswith("/"):
            return
        import re as _re
        from datetime import datetime as _dt
        from config import now_utc_ts as _now_utc_ts
        if _now_utc_ts() - custom_pending["at"] > 300:
            context.user_data.pop("quick_custom_pending", None)
            return
        db = context.application.bot_data.get("db")
        tz_key = "Europe/Moscow"
        if db:
            try: tz_key = await db.get_user_tz(user_id)
            except Exception: pass
        tz = ZoneInfo(tz_key)
        now_local = datetime.now(tz=tz)
        dt_local = None
        # Нормализуем время: 1500 → 15:00, 15 00 → 15:00, 15 → 15:00
        text = _re.sub(r"\b(\d{1,2})\s+(\d{2})\b", r"\1:\2", text)
        text = _re.sub(r"\b(\d{2})(\d{2})\b(?!\.)", r"\1:\2", text)
        text = _re.sub(r"(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}(?:\.\d{4})?)\s+(\d{1,2})$", r"\1 \2:00", text)
        m1 = _re.match(r"^(\d{4})-(\d{2})-(\d{2})\s+(\d{1,2}):(\d{2})$", text)
        if m1:
            y, mo, d, h, mi = map(int, m1.groups())
            try: dt_local = _dt(y, mo, d, h, mi, tzinfo=tz)
            except ValueError: pass
        if dt_local is None:
            m2 = _re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2})$", text)
            if m2:
                d, mo, y, h, mi = map(int, m2.groups())
                try: dt_local = _dt(y, mo, d, h, mi, tzinfo=tz)
                except ValueError: pass
        if dt_local is None:
            m3 = _re.match(r"^(\d{1,2})\.(\d{1,2})\s+(\d{1,2}):(\d{2})$", text)
            if m3:
                d, mo, h, mi = map(int, m3.groups())
                year = now_local.year
                try:
                    cand = _dt(year, mo, d, h, mi, tzinfo=tz)
                    if cand <= now_local:
                        cand = _dt(year + 1, mo, d, h, mi, tzinfo=tz)
                    dt_local = cand
                except ValueError: pass
        if dt_local is None:
            await update.message.reply_text(
                "❌ Не понял дату. Форматы:\n"
                "• 2026-05-15 14:30\n"
                "• 15.05.2026 14:30\n"
                "• 15.05 14:30"
            )
            raise ApplicationHandlerStop
        if dt_local <= now_local:
            await update.message.reply_text("❌ Время должно быть в будущем.")
            raise ApplicationHandlerStop
        fire_ts = int(dt_local.astimezone(UTC).timestamp())
        label = dt_local.strftime("%d.%m.%Y %H:%M")
        context.user_data["quick_pending"] = {
            "fire_ts":   fire_ts,
            "label":     label,
            "chat_id":   custom_pending["chat_id"],
            "thread_id": custom_pending.get("thread_id"),
            "at":        _now_utc_ts(),
        }
        context.user_data.pop("quick_custom_pending", None)
        await update.message.reply_text(
            f"⚡ Напоминание на {label}.\n\nНапиши текст напоминания:"
        )
        raise ApplicationHandlerStop
    pending = context.user_data.get("quick_pending")
    log.info("on_quick_text | user=%s | pending=%s | text=%r", user_id, bool(pending), (update.message.text or "")[:30])
    if not pending:
        return

    # Если пользователь в процессе ввода UPD — не перехватываем
    upd_state = context.user_data.get("upd_state", {})
    if upd_state.get("waiting_input"):
        return

    # Таймаут 5 минут
    from config import now_utc_ts
    if now_utc_ts() - pending["at"] > 300:
        context.user_data.pop("quick_pending", None)
        return

    text = (update.message.text or "").strip()
    if not text or text.startswith("/"):
        return

    context.user_data.pop("quick_pending", None)

    db = context.application.bot_data.get("db")
    if db is None:
        await update.message.reply_text("❌ БД недоступна.")
        return

    try:
        from config import now_utc_ts
        _off = pending.get("offset_sec")
        _fire = (now_utc_ts() + _off) if _off else pending["fire_ts"]
        rid = await db.add_once(
            chat_id=pending["chat_id"],
            user_id=user_id,
            thread_id=pending.get("thread_id"),
            text=text,
            next_run_utc_ts=_fire,
            created_at_utc_ts=now_utc_ts(),
        )
        from config import wake_poller
        await wake_poller(context.application)

        db2 = context.application.bot_data.get("db")
        tz_key = "Europe/Moscow"
        if db2:
            try:
                tz_key = await db2.get_user_tz(user_id)
            except Exception:
                pass
        tz  = ZoneInfo(tz_key)
        dt  = datetime.fromtimestamp(_fire, tz=UTC).astimezone(tz)
        dt_str = dt.strftime("%d.%m.%Y %H:%M")

        await update.message.reply_text(
            f"✅ Напоминание #{rid} создано!\n"
            f"📅 {dt_str} — {text}"
        )
        log.info("quick reminder created | id=%s user=%s", rid, user_id)
    except Exception as e:
        log.exception("quick create error: %r", e)
        await update.message.reply_text(f"❌ Ошибка: {e}")
    # Блокируем catchall — не сохранять текст напоминания как заметку
    from telegram.ext import ApplicationHandlerStop
    raise ApplicationHandlerStop


# ── /calc ─────────────────────────────────────────────────────────────────────

def _normalize_spoken(s: str) -> str:
    """Словесные операторы -> символы (для голосового ввода)."""
    repl = [
        ("умножить на", "*"), ("умножь на", "*"), ("умножить", "*"), ("умножь", "*"),
        ("разделить на", "/"), ("поделить на", "/"), ("разделить", "/"),
        ("поделить", "/"), ("делить на", "/"), ("делить", "/"),
        ("в степени", "^"), ("степени", "^"), ("степень", "^"),
        ("процентов от", "% от"), ("процента от", "% от"), ("процент от", "% от"),
        ("процентов", "%"), ("процента", "%"), ("процент", "%"),
        ("плюс", "+"), ("минус", "-"),
    ]
    for a, b in repl:
        s = s.replace(a, b)
    s = re.sub(r"\s+%", "%", s)
    s = re.sub(r"(?<=\d)\s+(?=\d)", "", s)
    return s


def _calc(expr: str) -> str:
    """Вычисляет выражение с поддержкой процентов."""
    # Нормализация
    s = expr.strip().lower()
    s = _normalize_spoken(s)
    s = s.replace(",", ".").replace("х", "*").replace("×", "*").replace("÷", "/")
    s = s.replace("**", "^")  # защита от степени через **

    # Паттерны с процентами
    # "15% от 50000" → 50000 * 0.15
    m = re.match(r"^([\d.]+)%\s*от\s*([\d.]+)$", s)
    if m:
        pct, base = float(m.group(1)), float(m.group(2))
        result = base * pct / 100
        return f"{pct}% от {base:,.0f} = {result:,.2f}"

    # "50000 + 15%" → 50000 * 1.15
    m = re.match(r"^([\d.]+)\s*([+-])\s*([\d.]+)%$", s)
    if m:
        base, op, pct = float(m.group(1)), m.group(2), float(m.group(3))
        if op == "+":
            result = base * (1 + pct / 100)
            return f"{base:,.0f} + {pct}% = {result:,.2f}"
        else:
            result = base * (1 - pct / 100)
            return f"{base:,.0f} - {pct}% = {result:,.2f}"

    # Безопасное вычисление обычных выражений
    allowed = s.replace("^", "**")
    # Оставляем только безопасные символы и функции
    allowed = re.sub(r"[^0-9+\-*/().\s]", lambda m: m.group() if m.group() in "sqrtabcorundpie" else "", allowed)
    allowed = allowed.strip()
    if not allowed:
        return "❌ Не удалось распознать выражение"
    try:
        safe_globals = {"__builtins__": {}}
        safe_locals  = {
            "abs": abs, "round": round,
            "sqrt": math.sqrt, "pi": math.pi,
            "sin": math.sin, "cos": math.cos,
            "log": math.log, "floor": math.floor, "ceil": math.ceil,
        }
        result = eval(allowed, safe_globals, safe_locals)
        if isinstance(result, float) and result.is_integer():
            return f"{allowed} = {int(result):,}".replace(",", " ")
        return f"{allowed} = {result:,.4f}".rstrip("0").rstrip(".")
    except Exception:
        return "❌ Ошибка вычисления"


async def cmd_calc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/calc выражение — калькулятор."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    expr = " ".join(context.args or []).strip()
    if not expr:
        await update.message.reply_text(
            "Использование: /calc выражение\n\n"
            "Примеры:\n"
            "/calc 15% от 50000\n"
            "/calc 50000 + 20%\n"
            "/calc 1500 * 12\n"
            "/calc (100 + 200) * 3\n"
            "/calc sqrt(144)"
        )
        return

    result = _calc(expr)
    await update.message.reply_text(f"🧮 {result}")



async def cmd_random(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/random вариант1|вариант2|вариант3 — случайный выбор."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    text = " ".join(context.args or []).strip()

    if not text:
        await update.message.reply_text(
            "Использование:\n"
            "/random пицца|суши|бургер\n"
            "/random да|нет\n"
            "/random Петя|Вася|Коля — кто платит"
        )
        return

    # Разделяем по | или ,
    import random as _random
    if "|" in text:
        options = [o.strip() for o in text.split("|") if o.strip()]
    elif "," in text:
        options = [o.strip() for o in text.split(",") if o.strip()]
    else:
        options = text.split()

    if len(options) < 2:
        await update.message.reply_text("Нужно минимум 2 варианта. Разделяй через | или запятую.")
        return

    choice = _random.choice(options)
    await update.message.reply_text(
        f"🎲 Выбираю из {len(options)} вариантов...\n\n"
        f"👉 **{choice}**",
        parse_mode="Markdown"
    )

# ── Регистрация ───────────────────────────────────────────────────────────────

def setup(app: Application) -> None:
    app.add_handler(CommandHandler("today_plan", cmd_today_plan))
    app.add_handler(CommandHandler("week",       cmd_week))
    app.add_handler(CommandHandler("q",      cmd_quick))
    app.add_handler(CommandHandler("calc",       cmd_calc))
    app.add_handler(CommandHandler("random",     cmd_random))
    from telegram.ext import MessageHandler, filters
    app.add_handler(CallbackQueryHandler(on_quick_callback, pattern="^quick:"), group=-1)
    # group=-2 чтобы быть раньше всех других текстовых хендлеров
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_quick_text), group=-4)
    log.info("quick_addon | registered: /today_plan /week /q /calc")
