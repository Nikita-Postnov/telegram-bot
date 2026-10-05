"""check_addon.py — /check: универсальные чек-листы с галочками + напоминания.

/check [название]  — создать/открыть чек-лист (по умолчанию «Чек-лист»).
/checks            — все чек-листы + кнопки открыть/удалить.
Позиции добавляются текстом или голосом.
Кнопки позиции: ☐/✅ (отметить), ✏️ (изменить), 🗑 (удалить).
«✅ Отметить всё» — проставить все галочки.
«⏰ Напомнить» — создать напоминание (разовое или ежедневное); при срабатывании
                  присылает живой чек-лист с актуальными галочками и кнопками.
«Готово» — закрывает чек-лист, сохраняя отметки (ничего не удаляет).
Хранение per-user в Data/checklists.json:
  {user_id: {name: [{"t": str, "d": bool}, ...]}}.
Напоминание ссылается на список через поле reminders.checklist = {"cl_ref": name}.
"""
import json
import logging
from datetime import datetime
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import (
    ContextTypes, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ApplicationHandlerStop,
)
from config import _extract_context, UTC, now_utc_ts, _user_tz, wake_poller
from bot_parsers import parse_natural_when_and_text
from bot_helpers import send_to_context, try_delete_user_command

log = logging.getLogger(__name__)
_CHECKS_PATH = Path("/root/telegram_bot/Data/checklists.json")
_DEFAULT_NAME = "Чек-лист"


def _load() -> dict:
    try:
        return json.loads(_CHECKS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(data: dict) -> None:
    tmp = _CHECKS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_CHECKS_PATH)


def _get_items(user_id: int, name: str) -> list:
    data = _load()
    u = data.get(str(user_id), {})
    if not isinstance(u, dict):
        return []
    v = u.get(name, [])
    return v if isinstance(v, list) else []


def _set_items(user_id: int, name: str, items: list) -> None:
    data = _load()
    u = data.get(str(user_id))
    if not isinstance(u, dict):
        u = {}
    u[name] = items
    data[str(user_id)] = u
    _save(data)


def _drop_list(user_id: int, name: str) -> None:
    data = _load()
    u = data.get(str(user_id))
    if isinstance(u, dict) and name in u:
        del u[name]
        data[str(user_id)] = u
        _save(data)


def _name_of(context) -> str:
    return context.user_data.get("check_name") or _DEFAULT_NAME


def _format_text(name: str, items: list) -> str:
    if not items:
        return (
            f"📋 {name}\n\n"
            "Пусто. Отправь пункт сообщением или голосом — добавлю в список."
        )
    lines = [f"📋 {name}:", ""]
    for i, it in enumerate(items, 1):
        mark = "✅" if it.get("d") else "▫️"
        lines.append(f"{mark} {i}. {it.get('t', '')}")
    done = sum(1 for it in items if it.get("d"))
    lines.append("")
    lines.append(f"Выполнено: {done}/{len(items)}")
    return "\n".join(lines)


def _build_kb(items: list) -> InlineKeyboardMarkup:
    rows = []
    for i, it in enumerate(items):
        mark = "✅" if it.get("d") else "☐"
        label = it.get("t", "")
        if len(label) > 24:
            label = label[:24] + "…"
        rows.append([
            InlineKeyboardButton(f"{mark} {label}", callback_data=f"cl:tog:{i}"),
            InlineKeyboardButton("✏️", callback_data=f"cl:edit:{i}"),
            InlineKeyboardButton("🗑", callback_data=f"cl:del:{i}"),
        ])
    if items:
        rows.append([
            InlineKeyboardButton("✅ Отметить всё", callback_data="cl:allon"),
        ])
        rows.append([
            InlineKeyboardButton("⏰ Напомнить", callback_data="cl:remind"),
            InlineKeyboardButton("📋 Все списки", callback_data="cl:all"),
        ])
        rows.append([
            InlineKeyboardButton("🧹 Очистить", callback_data="cl:clear"),
            InlineKeyboardButton("✅ Готово", callback_data="cl:done"),
        ])
    else:
        rows.append([
            InlineKeyboardButton("📋 Все списки", callback_data="cl:all"),
        ])
    return InlineKeyboardMarkup(rows)


def _build_fired_kb(rid: int, items: list) -> InlineKeyboardMarkup:
    """Клавиатура для сработавшего напоминания — несёт rid в callback."""
    rows = []
    for i, it in enumerate(items):
        mark = "✅" if it.get("d") else "☐"
        label = it.get("t", "")
        if len(label) > 28:
            label = label[:28] + "…"
        rows.append([InlineKeyboardButton(f"{mark} {label}", callback_data=f"clf:{rid}:tog:{i}")])
    rows.append([
        InlineKeyboardButton("✅ Отметить всё", callback_data=f"clf:{rid}:allon"),
        InlineKeyboardButton("☑️ Готово", callback_data=f"clf:{rid}:done"),
    ])
    return InlineKeyboardMarkup(rows)


def _lists_overview(user_id: int):
    """Сводка всех чек-листов + кнопки открыть/удалить. -> (text, markup|None)."""
    data = _load()
    u = data.get(str(user_id), {})
    blocks = []
    rows = []
    if isinstance(u, dict):
        for name, items in u.items():
            if not isinstance(items, list) or not items:
                continue
            done = sum(1 for it in items if it.get("d"))
            blocks.append(f"📋 {name} — {done}/{len(items)}")
            rows.append([
                InlineKeyboardButton(f"✏️ {name}", callback_data=f"cl:open:{name}"),
                InlineKeyboardButton(f"🗑 {name}", callback_data=f"cl:dropall:{name}"),
            ])
    if not blocks:
        return "📋 Чек-листов нет. /check чтобы создать.", None
    return "📋 Чек-листы:\n\n" + "\n".join(blocks), InlineKeyboardMarkup(rows)


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    await try_delete_user_command(update, context)
    name = " ".join(context.args).strip() if context.args else _DEFAULT_NAME
    if not name:
        name = _DEFAULT_NAME
    context.user_data["pending_check"] = True
    context.user_data["check_name"] = name
    user_id = update.effective_user.id
    items = _get_items(user_id, name)
    await send_to_context(update, context, _format_text(name, items) + "\n\nОтправляй пункты по одному. /stop_typing — закончить ввод.", reply_markup=_build_kb(items))


async def cmd_checks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    await try_delete_user_command(update, context)
    user_id = update.effective_user.id
    text, kb = _lists_overview(user_id)
    await send_to_context(update, context, text, reply_markup=kb)


async def _cb_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data  # cl:action[:arg]
    user_id = update.effective_user.id
    parts = data.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""

    if action == "open":
        name = arg
        context.user_data["check_name"] = name
        context.user_data["pending_check"] = True
        items = _get_items(user_id, name)
        await query.edit_message_text(_format_text(name, items), reply_markup=_build_kb(items))
        return

    if action == "dropall":
        name = arg
        _drop_list(user_id, name)
        text, kb = _lists_overview(user_id)
        await query.edit_message_text(text, reply_markup=kb)
        return

    if action == "all":
        text, kb = _lists_overview(user_id)
        await query.edit_message_text(text, reply_markup=kb if kb else None)
        return

    name = _name_of(context)
    items = _get_items(user_id, name)

    if action == "add":
        context.user_data["pending_check"] = True
        try:
            await query.edit_message_text(
                _format_text(name, items) + "\n\n➕ Отправь текст пункта:",
                reply_markup=_build_kb(items),
            )
        except BadRequest:
            await query.answer("➕ Отправь текст пункта", show_alert=False)
        return

    if action == "allon":
        for it in items:
            it["d"] = True
        _set_items(user_id, name, items)
        try:
            await query.edit_message_text(_format_text(name, items), reply_markup=_build_kb(items))
        except BadRequest:
            await query.answer("Уже всё отмечено", show_alert=False)
        return

    if action == "remind":
        context.user_data["pending_check_remind"] = name
        await query.edit_message_text(
            f"⏰ Напоминание для «{name}».\nВведи время сообщением, например:\n"
            "• завтра 18:00\n"
            "• сегодня 21:30\n"
            "• через 30 минут\n"
            "• каждый день 09:00",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Отмена", callback_data="cl:remindcancel")
            ]])
        )
        return

    if action == "remindcancel":
        context.user_data.pop("pending_check_remind", None)
        await query.edit_message_text(_format_text(name, items), reply_markup=_build_kb(items))
        return

    if action == "tog":
        idx = int(arg)
        if 0 <= idx < len(items):
            items[idx]["d"] = not items[idx].get("d", False)
            _set_items(user_id, name, items)
        await query.edit_message_text(_format_text(name, items), reply_markup=_build_kb(items))

    elif action == "del":
        idx = int(arg)
        if 0 <= idx < len(items):
            items.pop(idx)
            _set_items(user_id, name, items)
        await query.edit_message_text(_format_text(name, items), reply_markup=_build_kb(items))

    elif action == "edit":
        idx = int(arg)
        context.user_data["check_edit_idx"] = idx
        context.user_data["pending_check"] = True
        label = items[idx].get("t", "") if 0 <= idx < len(items) else "?"
        await query.edit_message_text(
            f"✏️ Редактирую пункт {idx+1}: «{label}»\nОтправь новый текст:",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Отмена", callback_data="cl:editcancel")
            ]])
        )

    elif action == "editcancel":
        context.user_data.pop("check_edit_idx", None)
        await query.edit_message_text(_format_text(name, items), reply_markup=_build_kb(items))

    elif action == "clear":
        _set_items(user_id, name, [])
        items = []
        await query.edit_message_text(_format_text(name, items), reply_markup=_build_kb(items))

    elif action == "done":
        context.user_data.pop("pending_check", None)
        context.user_data.pop("check_name", None)
        context.user_data.pop("check_edit_idx", None)
        done = sum(1 for it in items if it.get("d"))
        _txt = f"✅ Чек-лист «{name}» сохранён. Выполнено {done}/{len(items)}."
        if items:
            _txt += "\n\n" + "\n".join(
                f"{('✅' if it.get('d') else '▫️')} {it.get('t', '')}" for it in items
            )
        await query.edit_message_text(_txt)


async def _cb_check_fired(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Клики по кнопкам сработавшего напоминания-чеклиста (clf:rid:action[:idx])."""
    query = update.callback_query
    await query.answer()
    parts = (query.data or "").split(":", 3)
    if len(parts) < 3:
        return
    try:
        rid = int(parts[1])
    except ValueError:
        return
    action = parts[2]
    arg = parts[3] if len(parts) > 3 else ""

    db = context.application.bot_data["db"]
    rem = await db.get_by_id(rid)
    # номер в кнопке можно подделать: только своё или из этого же чата
    try:
        if rem is not None and int(rem.user_id) != int(update.effective_user.id) \
                and int(rem.chat_id) != int(update.effective_chat.id):
            return
    except Exception:
        return
    name = None
    if rem is not None and getattr(rem, "checklist", None):
        try:
            ref = json.loads(rem.checklist)
            if isinstance(ref, dict):
                name = ref.get("cl_ref")
        except Exception:
            name = None
    if not name:
        await query.answer("Список не найден", show_alert=False)
        return

    user_id = rem.user_id
    items = _get_items(user_id, name)

    if action == "tog":
        try:
            i = int(arg)
        except ValueError:
            return
        if 0 <= i < len(items):
            items[i]["d"] = not items[i].get("d", False)
            _set_items(user_id, name, items)
    elif action == "allon":
        for it in items:
            it["d"] = True
        _set_items(user_id, name, items)
    elif action == "done":
        done = sum(1 for it in items if it.get("d"))
        _txt = f"✅ «{name}» — выполнено {done}/{len(items)}."
        if items:
            _txt += "\n\n" + "\n".join(
                f"{('✅' if it.get('d') else '▫️')} {it.get('t', '')}" for it in items
            )
        # Гасим эскалацию: разовое — отключаем, повторяющееся — перепланируем.
        try:
            from config import KIND_ONCE, ENABLED_DISABLED
            if getattr(rem, "kind", None) == KIND_ONCE:
                await db.update_next_or_disable(rid, None, ENABLED_DISABLED)
            await db.reset_escalation(rid)
        except Exception as _e:
            logging.warning("clf done: escalation reset failed id=%s: %s", rid, _e)
        await query.edit_message_text(_txt)
        return

    try:
        await query.edit_message_text(
            "⏰ " + _format_text(name, items),
            reply_markup=_build_fired_kb(rid, items),
        )
    except BadRequest:
        pass


async def _create_check_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE, name: str) -> None:
    """Создаёт напоминание со ссылкой на чек-лист name по введённому времени."""
    ctx = _extract_context(update)
    if ctx is None:
        return
    text_spec = (update.message.text or "").strip()
    if not text_spec:
        context.user_data["pending_check_remind"] = name
        return
    import re as _rp
    text_spec = _rp.sub(r"^(?:разовое|ежедневно|ежедневное|повторное)\s*[:：]\s*", "", text_spec, flags=_rp.IGNORECASE).strip()
    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    db = context.application.bot_data["db"]
    ref_json = json.dumps({"cl_ref": name}, ensure_ascii=False)

    import re as _re
    daily = _re.match(r"^(?:каждый день|ежедневно)\s+(\d{1,2})[:.](\d{2})$", text_spec, _re.IGNORECASE)
    if daily:
        h, m = int(daily.group(1)), int(daily.group(2))
        if not (0 <= h < 24 and 0 <= m < 60):
            await send_to_context(update, context, "Неверное время, формат HH:MM.")
            context.user_data["pending_check_remind"] = name
            return
        from croniter import croniter
        cron = f"{m} {h} * * *"
        nxt = croniter(cron, datetime.now(tz=user_tz)).get_next(datetime)
        rid = await db.add_cron(
            chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
            text=f"📋 {name}", cron_expr=cron,
            next_run_utc_ts=int(nxt.astimezone(UTC).timestamp()),
            created_at_utc_ts=now_utc_ts(),
        )
        await db.update_checklist(rid, ref_json)
        await wake_poller(context.application)
        await send_to_context(
            update, context,
            f"✅ Ежедневное напоминание в {h:02d}:{m:02d} для «{name}» (ID {rid})."
        )
        return

    try:
        dt_local, _title = parse_natural_when_and_text(
            text_spec.split(), default_text=name, require_text=False, user_tz=user_tz,
        )
    except (ValueError, KeyError):
        await send_to_context(
            update, context,
            "Не разобрал время. Пример: «завтра 18:00» или «каждый день 09:00»."
        )
        context.user_data["pending_check_remind"] = name
        return

    if dt_local <= datetime.now(tz=user_tz):
        await send_to_context(update, context, f"Время должно быть в будущем ({user_tz.key}).")
        context.user_data["pending_check_remind"] = name
        return

    rid = await db.add_once(
        chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
        text=f"📋 {name}",
        next_run_utc_ts=int(dt_local.astimezone(UTC).timestamp()),
        created_at_utc_ts=now_utc_ts(),
    )
    await db.update_checklist(rid, ref_json)
    await wake_poller(context.application)
    when = dt_local.strftime("%d.%m.%Y %H:%M")
    await send_to_context(update, context, f"✅ Напоминание на {when} для «{name}» (ID {rid}).")


async def _msg_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Перехватывает текст когда активна сессия чек-листа или ожидается время напоминания."""
    rname = context.user_data.pop("pending_check_remind", None)
    if rname:
        await _create_check_reminder(update, context, rname)
        raise ApplicationHandlerStop

    if not context.user_data.get("pending_check"):
        return
    user_id = update.effective_user.id
    name = _name_of(context)
    text = (update.message.text or "").strip()
    if not text:
        return

    items = _get_items(user_id, name)

    edit_idx = context.user_data.pop("check_edit_idx", None)
    if edit_idx is not None and 0 <= edit_idx < len(items):
        items[edit_idx]["t"] = text
    else:
        items.append({"t": text, "d": False})

    _set_items(user_id, name, items)
    await send_to_context(update, context, _format_text(name, items), reply_markup=_build_kb(items))
    raise ApplicationHandlerStop


async def cmd_stop_typing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    had = context.user_data.pop("pending_check", None)
    had_order = context.user_data.pop("pending_order", None)
    context.user_data.pop("pending_check_remind", None)
    context.user_data.pop("check_edit_idx", None)
    context.user_data.pop("order_edit_idx", None)
    if had or had_order:
        await send_to_context(update, context, "✅ Ввод пунктов завершён.")
    else:
        await send_to_context(update, context, "Нет активного ввода.")


async def cmd_shop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/shop — список покупок (чек-лист «Покупки»)."""
    context.args = ["Покупки"]
    await cmd_check(update, context)


def register(app):
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CommandHandler("shop", cmd_shop))
    app.add_handler(CommandHandler("stop_typing", cmd_stop_typing))
    app.add_handler(CommandHandler("checks", cmd_checks))
    app.add_handler(CallbackQueryHandler(_cb_check, pattern=r"^cl:"), group=-1)
    app.add_handler(CallbackQueryHandler(_cb_check_fired, pattern=r"^clf:"), group=-1)
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, _msg_check),
        group=6,
    )
    log.info("check_addon registered")
