"""check_addon.py — /check: универсальные чек-листы с галочками.

/check [название]  — создать/открыть чек-лист (по умолчанию «Чек-лист»).
/checks            — все чек-листы + кнопки открыть/удалить.
Позиции добавляются текстом или голосом.
Кнопки позиции: ☐/✅ (отметить), ✏️ (изменить), 🗑 (удалить).
«Готово» — закрывает чек-лист, сохраняя отметки (ничего не удаляет).
Хранение per-user в Data/checklists.json:
  {user_id: {name: [{"t": str, "d": bool}, ...]}}.
"""
import json
import logging
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import (
    ContextTypes, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ApplicationHandlerStop,
)
from config import _extract_context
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
            InlineKeyboardButton("➕ Добавить", callback_data="cl:add"),
        ])
        rows.append([
            InlineKeyboardButton("🧹 Очистить", callback_data="cl:clear"),
            InlineKeyboardButton("📋 Все списки", callback_data="cl:all"),
        ])
        rows.append([
            InlineKeyboardButton("✅ Готово", callback_data="cl:done"),
        ])
    else:
        rows.append([
            InlineKeyboardButton("➕ Добавить", callback_data="cl:add"),
            InlineKeyboardButton("📋 Все списки", callback_data="cl:all"),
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
    await send_to_context(update, context, _format_text(name, items), reply_markup=_build_kb(items))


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


async def _msg_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Перехватывает текстовые сообщения когда активна сессия чек-листа."""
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
    context.user_data["pending_check"] = False  # одноразовый захват
    await send_to_context(update, context, _format_text(name, items), reply_markup=_build_kb(items))
    raise ApplicationHandlerStop


def register(app):
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CommandHandler("checks", cmd_checks))
    app.add_handler(CallbackQueryHandler(_cb_check, pattern=r"^cl:"), group=-1)
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, _msg_check),
        group=6,
    )
    log.info("check_addon registered")
