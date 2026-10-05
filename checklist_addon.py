"""Checklist reminders: /rem_check creates a reminder with tickable items.

Format:
    /rem_check 18:00 Собрать сумку | ключи | зарядка | документы

First "|"-segment = time-spec + title, the rest = checklist items.
Items are stored in reminders.checklist as JSON: [{"t": "...", "d": false}, ...]
"""
import json
import logging
from datetime import datetime

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ContextTypes, CommandHandler, CallbackQueryHandler, ApplicationHandlerStop,
)

from config import UTC, now_utc_ts, _user_tz, _extract_context, wake_poller
from bot_parsers import parse_natural_when_and_text
from bot_helpers import send_to_context, try_delete_user_command

log = logging.getLogger(__name__)

_USAGE = (
    "Формат: /rem_check ВРЕМЯ Заголовок | пункт1 | пункт2 | ...\n\n"
    "Пример:\n"
    "/rem_check 18:00 Собрать сумку | ключи | зарядка | документы"
)


def _format_text(title: str, items: list) -> str:
    lines = [f"📋 {title}", ""]
    for it in items:
        mark = "✅" if it.get("d") else "☐"
        lines.append(f"{mark} {it.get('t', '')}")
    done = sum(1 for it in items if it.get("d"))
    lines.append("")
    lines.append(f"Отмечено: {done}/{len(items)}")
    return "\n".join(lines)


def _build_kb(rid: int, items: list) -> InlineKeyboardMarkup:
    rows = []
    for i, it in enumerate(items):
        mark = "✅" if it.get("d") else "☐"
        label = f"{mark} {it.get('t', '')}"
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"chk:{rid}:{i}")])
    _done = sum(1 for it in items if it.get("d"))
    _total = len(items)
    _label = "✅ Готово" if (_total and _done == _total) else f"Завершить ({_done}/{_total})"
    rows.append([InlineKeyboardButton(_label, callback_data=f"chkdone:{rid}")])
    return InlineKeyboardMarkup(rows)


async def cmd_rem_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    raw = (update.message.text or "")
    # strip the command itself (handles /rem_check and /rem_check@bot)
    parts = raw.split(maxsplit=1)
    body = parts[1].strip() if len(parts) > 1 else ""
    if not body or "|" not in body:
        await send_to_context(update, context, _USAGE)
        return

    segments = [s.strip() for s in body.split("|")]
    head = segments[0]
    items_raw = [s for s in segments[1:] if s]
    if not items_raw:
        await send_to_context(update, context, "Нужен хотя бы один пункт после «|».\n\n" + _USAGE)
        return

    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    import re as _re
    _daily = _re.match(r"^(?:каждый день|ежедневно)\s+(\d{1,2})[:.](\d{2})\s+(.+)$", head, _re.IGNORECASE)
    if _daily:
        _h, _m, _title = int(_daily.group(1)), int(_daily.group(2)), _daily.group(3).strip()
        if not (0 <= _h < 24 and 0 <= _m < 60):
            await send_to_context(update, context, "Неверное время, формат HH:MM.")
            return
        from croniter import croniter as _croniter
        _cron = f"{_m} {_h} * * *"
        _now = datetime.now(tz=user_tz)
        _nxt = _croniter(_cron, _now).get_next(datetime)
        _items = [{"t": t, "d": False} for t in items_raw]
        _db = context.application.bot_data["db"]
        _rid = await _db.add_cron(
            chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
            text=_title, cron_expr=_cron,
            next_run_utc_ts=int(_nxt.astimezone(UTC).timestamp()),
            created_at_utc_ts=now_utc_ts(),
        )
        await _db.update_checklist(_rid, json.dumps(_items, ensure_ascii=False))
        await wake_poller(context.application)
        await send_to_context(
            update, context,
            f"✅ Ежедневный чек-лист в {_h:02d}:{_m:02d} ({user_tz.key}), ID {_rid}:\n\n" + _format_text(_title, _items),
            reply_markup=_build_kb(_rid, _items),
        )
        await try_delete_user_command(update, context)
        return
    try:
        dt_local, title = parse_natural_when_and_text(
            head.split(), default_text="", require_text=True, user_tz=user_tz,
        )
    except (ValueError, KeyError):
        await send_to_context(update, context, "Не разобрал время/заголовок.\n\n" + _USAGE)
        return

    if dt_local <= datetime.now(tz=user_tz):
        await send_to_context(update, context, f"Время должно быть в будущем ({user_tz.key}).")
        return

    items = [{"t": t, "d": False} for t in items_raw]
    db = context.application.bot_data["db"]
    created = now_utc_ts()
    rid = await db.add_once(
        chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
        text=title,
        next_run_utc_ts=int(dt_local.astimezone(UTC).timestamp()),
        created_at_utc_ts=created,
    )
    await db.update_checklist(rid, json.dumps(items, ensure_ascii=False))
    await wake_poller(context.application)

    when = dt_local.strftime("%d.%m.%Y %H:%M")
    await send_to_context(
        update, context,
        f"✅ Чек-лист на {when} ({user_tz.key}), ID {rid}:\n\n" + _format_text(title, items),
        reply_markup=_build_kb(rid, items),
    )
    await try_delete_user_command(update, context)


def _mine(r, update) -> bool:
    """Номер в кнопке можно подделать: свой чек-лист или тот, что в этом же чате."""
    try:
        return (int(r.user_id) == int(update.effective_user.id)
                or int(r.chat_id) == int(update.effective_chat.id))
    except Exception:
        return False


async def cb_checklist_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    try:
        _, rid_s, idx_s = q.data.split(":")
        rid, idx = int(rid_s), int(idx_s)
    except (ValueError, AttributeError):
        await q.answer()
        raise ApplicationHandlerStop
    db = context.application.bot_data["db"]
    r = await db.get_by_id(rid)
    if r is not None and not _mine(r, update):
        r = None
    if not r or not getattr(r, "checklist", None):
        await q.answer("Чек-лист не найден")
        raise ApplicationHandlerStop
    items = json.loads(r.checklist)
    if 0 <= idx < len(items):
        items[idx]["d"] = not items[idx].get("d", False)
        await db.update_checklist(rid, json.dumps(items, ensure_ascii=False))
    await q.answer()
    try:
        await q.edit_message_text(_format_text(r.text, items), reply_markup=_build_kb(rid, items))
    except Exception:
        pass
    raise ApplicationHandlerStop


async def cb_checklist_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    try:
        _, rid_s = q.data.split(":")
        rid = int(rid_s)
    except (ValueError, AttributeError):
        await q.answer()
        raise ApplicationHandlerStop
    db = context.application.bot_data["db"]
    r = await db.get_by_id(rid)
    if r is not None and not _mine(r, update):
        await q.answer("Чек-лист не найден")
        raise ApplicationHandlerStop
    items = json.loads(r.checklist) if (r and getattr(r, "checklist", None)) else []
    title = r.text if r else ""
    done = sum(1 for it in items if it.get("d"))
    lines = [f"✅ {title} — выполнено {done}/{len(items)}", ""]
    for it in items:
        mark = "✅" if it.get("d") else "☐"
        lines.append(f"{mark} {it.get('t', '')}")
    await q.answer("Готово")
    try:
        await q.edit_message_text("\n".join(lines), reply_markup=None)
    except Exception:
        pass
    raise ApplicationHandlerStop


def setup(app) -> None:
    app.add_handler(CommandHandler("rem_check", cmd_rem_check))
    app.add_handler(CallbackQueryHandler(cb_checklist_toggle, pattern=r"^chk:"), group=-1)
    app.add_handler(CallbackQueryHandler(cb_checklist_done, pattern=r"^chkdone:"), group=-1)
    log.info("checklist_addon | registered: /rem_check + chk/chkdone callbacks")
