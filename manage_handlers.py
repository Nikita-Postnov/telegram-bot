"""
manage_handlers.py — обработчики /del, /del_all, /del_topic, /pause, /resume, /status.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from config import (
    TZ, UTC, BOT_START_TIME,
    ENABLED_ACTIVE, ENABLED_PAUSED,
    now_utc_ts, _user_tz, _extract_context,
    wake_poller,
)
from utils import RU_MONTHS_GEN, escape_md
from db import Db, ReminderRow
from bot_helpers import send_to_context, thread_id_from_update, resolve_rid
from bot_render import (
    render_rows_with_numbers,
    build_rows_kb_numbered, build_mixed_rows_kb_numbered,
    reminder_actions_kb,
)

# Import for cross-reference
from list_handlers import cmd_list, cmd_list_all


# ─── /del, /del_all, /del_topic ──────────────


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    if len(args) != 1:
        await send_to_context(update, context, "Формат: /del ID")
        return
    rid = resolve_rid(context, args[0])
    if rid is None:
        await send_to_context(update, context, "Укажи номер из /list (или ID).")
        return
    db: Db = context.application.bot_data["db"]
    ok = await db.disable_by_id_for_user(ctx.chat_id, ctx.user_id, rid)
    if ok:
        await wake_poller(context.application)
    logging.info("del | id=%s chat_id=%s user_id=%s ok=%s", rid, ctx.chat_id, ctx.user_id, ok)
    if ok:
        await send_to_context(update, context, f"Напоминание #{rid} отключено.")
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


def parse_pause_deadline(value: str, tz: ZoneInfo, now_ts: Optional[int] = None) -> Optional[int]:
    raw = value.strip()
    relative = re.fullmatch(r"(?:на|через)\\s+(\\d+)\\s*(минут[уы]?|мин|час(?:а|ов)?|д(?:ень|ня|ней)|дн(?:я|ей)?)", raw.casefold())
    if relative:
        amount = int(relative.group(1))
        unit = relative.group(2)
        if not 1 <= amount <= 36500:
            return None
        seconds = amount * (60 if unit.startswith("мин") else 3600 if unit.startswith("час") else 86400)
        return (now_utc_ts() if now_ts is None else now_ts) + seconds
    formats = ("%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M", "%d.%m.%Y", "%Y-%m-%d")
    dt = None
    for fmt in formats:
        try:
            dt = datetime.strptime(raw, fmt)
            break
        except ValueError:
            continue
    if dt is None:
        return None
    if len(raw) == 10:
        dt = dt.replace(hour=9)
    local = dt.replace(tzinfo=tz)
    ts = int(local.timestamp())
    if datetime.fromtimestamp(ts, tz).replace(tzinfo=None) != dt:
        return None
    return ts if ts > (now_utc_ts() if now_ts is None else now_ts) else None


# ─── /pause, /resume ─────────────────────────


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    if len(args) < 1:
        await send_to_context(update, context, "Формат: /pause ID [ДД.ММ.ГГГГ ЧЧ:ММ]. Без даты — бессрочно.")
        return
    rid = resolve_rid(context, args[0])
    if rid is None:
        await send_to_context(update, context, "Укажи номер из /list (или ID).")
        return
    db: Db = context.application.bot_data["db"]
    pause_until = None
    if len(args) > 1:
        pause_until = parse_pause_deadline(" ".join(args[1:]), _user_tz(context.application.bot_data, ctx.user_id))
        if pause_until is None:
            await send_to_context(update, context, "Некорректная дата или время. Пример: /pause 42 15.11.2026 09:00 (дата должна быть в будущем).")
            return
    ok = await db.pause_by_id_for_user(ctx.chat_id, ctx.user_id, rid, pause_until)
    if ok:
        await wake_poller(context.application)
    logging.info("pause | id=%s chat_id=%s user_id=%s ok=%s", rid, ctx.chat_id, ctx.user_id, ok)
    if ok:
        deadline_text = (f" до {datetime.fromtimestamp(pause_until, _user_tz(context.application.bot_data, ctx.user_id)):%d.%m.%Y %H:%M}" if pause_until else " бессрочно")
        await send_to_context(update, context, f"⏸ Напоминание #{rid} поставлено на паузу{deadline_text}. Возобновить: /resume {rid}")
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
            if context.user_data is not None:
                context.user_data["rem_pos"] = {i: r.id for i, r in enumerate(paused[:20], 1)}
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

    from bot_callbacks import resolve_resume_next_run_utc_ts
    reminder = await db.get_by_id(rid)
    next_run_utc_ts = resolve_resume_next_run_utc_ts(reminder, user_tz)
    ok = await db.resume_by_id_for_user(ctx.chat_id, ctx.user_id, rid, next_run_utc_ts)

    if ok:
        await wake_poller(context.application)

    logging.info("resume | id=%s chat_id=%s user_id=%s ok=%s", rid, ctx.chat_id, ctx.user_id, ok)

    if ok:
        if reminder is not None:
            await send_to_context(
                update, context,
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

        issue_count = 0
        #НП: Проблемы доставки показываем только владельцу напоминаний в личном чате.
        if (
            user is not None
            and chat.type == "private"
            and int(chat.id) == int(user.id)
        ):
            try:
                issue_count = await db.count_delivery_issues(int(user.id))
                if issue_count:
                    body_lines.append(
                        f"⚠️ Требуют проверки доставки: {issue_count}"
                    )
                uncertain_count = await db.count_uncertain_delivery_recoveries(
                    int(user.id)
                )
                if uncertain_count:
                    body_lines.append(
                        "⚠️ Неизвестен результат повторной доставки: "
                        f"{uncertain_count}"
                    )
                pending_count = await db.count_pending_delivery_recoveries(
                    int(user.id)
                )
                if pending_count:
                    body_lines.append(
                        f"🔁 Ожидают повторной отправки: {pending_count}"
                    )
            except Exception:
                logging.exception("status delivery diagnostics failed")
        body_lines.append(f"🤖 Uptime: {uptime_str}")

        text = "📊 Статус бота\n─────────────────\n" + "\n".join(body_lines)
        markup = None
        if (
            user is not None
            and chat.type == "private"
            and int(chat.id) == int(user.id)
            and issue_count > 0
        ):
            from delivery_recovery_addon import status_keyboard
            markup = status_keyboard()
        await send_to_context(
            update, context, text, reply_markup=markup
        )
    except Exception as exc:
        logging.exception("cmd_status error: %r", exc)
        err_msg = f"⚠️ Ошибка при получении статуса:\n{type(exc).__name__}: {exc}"
        try:
            await send_to_context(update, context, err_msg)
        except Exception:
            pass
