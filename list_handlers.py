"""
list_handlers.py — обработчики команд /list, /list_all, /next, /next_all.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from config import (
    TZ, UTC,
    ENABLED_ACTIVE, ENABLED_PAUSED,
    _user_tz, _extract_context, is_allowed,
)
from utils import escape_md
from db import Db, ReminderRow
from bot_helpers import send_to_context, thread_id_from_update
from bot_render import (
    render_rows_with_numbers,
    build_rows_kb_numbered, build_mixed_rows_kb_numbered,
)


def _filter_birthday_reminders(rows, user_tz):
    """Скрыть birthday-напоминания не текущего месяца."""
    now_month = datetime.now(tz=user_tz).month
    filtered = []
    for r in rows:
        text = r.get("text", "") if isinstance(r, dict) else getattr(r, "text", "")
        next_ts = r.get("next_run_utc_ts", 0) if isinstance(r, dict) else getattr(r, "next_run_utc_ts", 0)
        if "\U0001f382" in text or "День рождения" in text:
            r_dt = datetime.fromtimestamp(next_ts, tz=UTC)
            r_dt_local = r_dt.astimezone(user_tz)
            if r_dt_local.month != now_month:
                continue
        filtered.append(r)
    return filtered


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None:
        return

    user = update.effective_user
    if user is None or not is_allowed(user.id, context.bot_data):
        return
    user_tz = _user_tz(context.application.bot_data, int(user.id)) if user is not None else TZ
    scope_tid = thread_id_from_update(update)
    db: Db = context.application.bot_data["db"]
    rows = await db.list_enabled_by_scope(int(chat.id), scope_tid)
    rows = _filter_birthday_reminders(rows, user_tz)

    if not rows:
        msg = "Активных напоминаний в общем чате нет." if scope_tid is None else "Активных напоминаний в этой теме нет."
        await send_to_context(update, context, msg)
        return

    PAGE = 10
    page  = int(context.args[0]) if context.args and context.args[0].isdigit() else 0
    total = len(rows)
    pages = (total + PAGE - 1) // PAGE
    page  = max(0, min(page, pages - 1))
    slice_rows = rows[page * PAGE:(page + 1) * PAGE]
    if context.user_data is not None:
        context.user_data["rem_pos"] = {i: r.id for i, r in enumerate(rows, 1)}

    out    = render_rows_with_numbers(slice_rows, limit=PAGE, tz=user_tz, start=page * PAGE + 1)
    header = f"Напоминания {page*PAGE+1}–{min((page+1)*PAGE, total)} из {total}\n\n"

    kb_rows = []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("← Назад", callback_data=f"list_page:{page-1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Вперёд →", callback_data=f"list_page:{page+1}"))
    if nav:
        kb_rows.append(nav)
    action_kb = build_rows_kb_numbered(slice_rows, limit=PAGE, start=page * PAGE + 1)
    if action_kb:
        kb_rows += action_kb.inline_keyboard
    kb = InlineKeyboardMarkup(kb_rows) if kb_rows else None
    await send_to_context(update, context, escape_md(header + out), md=True, reply_markup=kb)


async def cmd_list_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None:
        return
    user = update.effective_user
    if user is None or not is_allowed(user.id, context.bot_data):
        return
    user_tz = _user_tz(context.application.bot_data, int(user.id))
    db: Db = context.application.bot_data["db"]
    all_rows = await db.list_all_global(int(user.id))
    active_rows = _filter_birthday_reminders([r for r in all_rows if r.enabled == ENABLED_ACTIVE], user_tz)
    paused_rows = [r for r in all_rows if r.enabled == ENABLED_PAUSED]
    if not active_rows and not paused_rows:
        await send_to_context(update, context, "Напоминаний нет.")
        return
    parts: list[str] = []
    if active_rows:
        tg_rows = [r for r in active_rows if getattr(r, "source", "tg") == "tg"]
        vk_rows = [r for r in active_rows if getattr(r, "source", "tg") == "vk"]
        if tg_rows:
            parts.append("✅ Активные [TG]:\n" + render_rows_with_numbers(tg_rows, limit=30, tz=user_tz))
        if vk_rows:
            parts.append("✅ Активные [VK]:\n" + render_rows_with_numbers(vk_rows, limit=30, tz=user_tz))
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
    all_rows = await db.list_next_by_scope(int(chat.id), scope_tid, limit=20)
    import time as _t
    _max_ts = int(_t.time()) + 30 * 86400  # 30 дней вперёд
    rows = [r for r in all_rows if r.next_run_utc_ts <= _max_ts][:5]

    if not rows:
        msg = "Активных напоминаний в общем чате нет." if scope_tid is None else "Активных напоминаний в этой теме нет."
        await send_to_context(update, context, msg)
        return

    if context.user_data is not None:
        context.user_data["rem_pos"] = {i: r.id for i, r in enumerate(rows, 1)}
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

    if context.user_data is not None:
        context.user_data["rem_pos"] = {i: r.id for i, r in enumerate(rows, 1)}
    out = render_rows_with_numbers(rows, limit=5, tz=user_tz)
    kb = build_rows_kb_numbered(rows, limit=5)
    await send_to_context(update, context, escape_md(out), md=True, reply_markup=kb)
