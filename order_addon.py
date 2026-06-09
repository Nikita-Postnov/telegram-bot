"""order_addon.py — /order: набор заказа в кафе построчно. /orders: сводка всех.

/order [имя]  — старт сессию заказа для человека (по умолчанию «Никита»).
/orders       — показать все заказы (по всем людям) + кнопки открыть/удалить.
Кнопки позиции: ☐/✅ (заказано), ✏️ (редактировать), 🗑 (удалить).
Хранение per-user в Data/orders.json: {user_id: {person: [{"t": str, "d": bool}, ...]}}.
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
_ORDERS_PATH = Path("/root/telegram_bot/Data/orders.json")
_DEFAULT_PERSON = "Никита"


def _load() -> dict:
    try:
        return json.loads(_ORDERS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(data: dict) -> None:
    tmp = _ORDERS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_ORDERS_PATH)


def _get_items(user_id: int, person: str) -> list:
    data = _load()
    u = data.get(str(user_id), {})
    if not isinstance(u, dict):
        return []
    v = u.get(person, [])
    return v if isinstance(v, list) else []


def _set_items(user_id: int, person: str, items: list) -> None:
    data = _load()
    u = data.get(str(user_id))
    if not isinstance(u, dict):
        u = {}
    u[person] = items
    data[str(user_id)] = u
    _save(data)


def _drop_person(user_id: int, person: str) -> None:
    data = _load()
    u = data.get(str(user_id))
    if isinstance(u, dict) and person in u:
        del u[person]
        data[str(user_id)] = u
        _save(data)


def _person_of(context) -> str:
    return context.user_data.get("order_person") or _DEFAULT_PERSON


def _format_text(person: str, items: list) -> str:
    if not items:
        return (
            f"🍽 Заказ — {person}\n\n"
            "Пусто. Отправь позицию сообщением — добавлю в список."
        )
    lines = [f"🍽 Заказ — {person}:", ""]
    for i, it in enumerate(items, 1):
        mark = "✅" if it.get("d") else "▫️"
        lines.append(f"{mark} {i}. {it.get('t', '')}")
    done = sum(1 for it in items if it.get("d"))
    lines.append("")
    lines.append(f"Отмечено: {done}/{len(items)}")
    return "\n".join(lines)


def _build_kb(items: list) -> InlineKeyboardMarkup:
    rows = []
    for i, it in enumerate(items):
        mark = "✅" if it.get("d") else "☐"
        label = it.get("t", "")
        if len(label) > 24:
            label = label[:24] + "…"
        rows.append([
            InlineKeyboardButton(f"{mark} {label}", callback_data=f"ord:tog:{i}"),
            InlineKeyboardButton("✏️", callback_data=f"ord:edit:{i}"),
            InlineKeyboardButton("🗑", callback_data=f"ord:del:{i}"),
        ])
    if items:
        rows.append([
            InlineKeyboardButton("➕ Добавить", callback_data="ord:add"),
        ])
        rows.append([
            InlineKeyboardButton("🧹 Очистить", callback_data="ord:clear"),
            InlineKeyboardButton("📋 Все заказы", callback_data="ord:all"),
        ])
        rows.append([
            InlineKeyboardButton("✅ Готово", callback_data="ord:done"),
        ])
    else:
        rows.append([
            InlineKeyboardButton("➕ Добавить", callback_data="ord:add"),
            InlineKeyboardButton("📋 Все заказы", callback_data="ord:all"),
        ])
    return InlineKeyboardMarkup(rows)


def _orders_overview(user_id: int):
    """Сводка всех заказов + кнопки открыть/удалить по людям. -> (text, markup|None)."""
    data = _load()
    u = data.get(str(user_id), {})
    blocks = []
    rows = []
    if isinstance(u, dict):
        for person, items in u.items():
            if not isinstance(items, list) or not items:
                continue
            lines = [f"🍽 {person}:"]
            for i, it in enumerate(items, 1):
                mark = "✅" if it.get("d") else "▫️"
                lines.append(f"{mark} {i}. {it.get('t', '')}")
            done = sum(1 for it in items if it.get("d"))
            lines.append(f"— {done}/{len(items)}")
            blocks.append("\n".join(lines))
            rows.append([
                InlineKeyboardButton(f"✏️ {person}", callback_data=f"ord:open:{person}"),
                InlineKeyboardButton(f"🗑 {person}", callback_data=f"ord:dropall:{person}"),
            ])
    if not blocks:
        return "🍽 Заказов нет. /order чтобы начать.", None
    return "\n\n".join(blocks), InlineKeyboardMarkup(rows)


async def cmd_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    await try_delete_user_command(update, context)
    person = " ".join(context.args).strip() if context.args else _DEFAULT_PERSON
    if not person:
        person = _DEFAULT_PERSON
    context.user_data["pending_order"] = True
    context.user_data["order_person"] = person
    user_id = update.effective_user.id
    items = _get_items(user_id, person)
    text = _format_text(person, items)
    kb = _build_kb(items)
    await send_to_context(update, context, text, reply_markup=kb)


async def cmd_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    await try_delete_user_command(update, context)
    user_id = update.effective_user.id
    text, kb = _orders_overview(user_id)
    await send_to_context(update, context, text, reply_markup=kb)


async def _cb_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data  # ord:action[:arg]
    user_id = update.effective_user.id
    parts = data.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""

    # --- открыть чужой заказ из обзора ---
    if action == "open":
        person = arg
        context.user_data["order_person"] = person
        items = _get_items(user_id, person)
        await query.edit_message_text(_format_text(person, items), reply_markup=_build_kb(items))
        return

    # --- удалить всё по имени из обзора ---
    if action == "dropall":
        person = arg
        _drop_person(user_id, person)
        text, kb = _orders_overview(user_id)
        await query.edit_message_text(text, reply_markup=kb)
        return

    # --- обзор всех заказов ---
    if action == "all":
        text, kb = _orders_overview(user_id)
        await query.edit_message_text(text, reply_markup=kb if kb else None)
        return

    # --- дальше работаем с текущим person ---
    person = _person_of(context)
    items = _get_items(user_id, person)

    if action == "add":
        context.user_data["pending_order"] = True
        try:
            await query.edit_message_text(
                _format_text(person, items) + "\n\n➕ Отправь текст позиции:",
                reply_markup=_build_kb(items),
            )
        except BadRequest:
            await query.answer("➕ Отправь текст позиции", show_alert=False)
        return

    if action == "tog":
        idx = int(arg)
        if 0 <= idx < len(items):
            items[idx]["d"] = not items[idx].get("d", False)
            _set_items(user_id, person, items)
        await query.edit_message_text(_format_text(person, items), reply_markup=_build_kb(items))

    elif action == "del":
        idx = int(arg)
        if 0 <= idx < len(items):
            items.pop(idx)
            _set_items(user_id, person, items)
        await query.edit_message_text(_format_text(person, items), reply_markup=_build_kb(items))

    elif action == "edit":
        idx = int(arg)
        context.user_data["order_edit_idx"] = idx
        context.user_data["pending_order"] = True
        label = items[idx].get("t", "") if 0 <= idx < len(items) else "?"
        await query.edit_message_text(
            f"✏️ Редактирую позицию {idx+1}: «{label}»\nОтправь новый текст:",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ Отмена", callback_data="ord:editcancel")
            ]])
        )

    elif action == "editcancel":
        context.user_data.pop("order_edit_idx", None)
        await query.edit_message_text(_format_text(person, items), reply_markup=_build_kb(items))

    elif action == "clear":
        _set_items(user_id, person, [])
        items = []
        await query.edit_message_text(_format_text(person, items), reply_markup=_build_kb(items))

    elif action == "done":
        done = sum(1 for it in items if it.get("d"))
        total = len(items)
        remaining = [it for it in items if not it.get("d")]
        if remaining:
            # выданные убираем, продолжаем с оставшимися
            _set_items(user_id, person, remaining)
            _txt = _format_text(person, remaining)
            if done:
                _txt += f"\n\n✅ Выдано {done}, осталось {len(remaining)}."
            try:
                await query.edit_message_text(_txt, reply_markup=_build_kb(remaining))
            except BadRequest:
                await query.answer("Нет отмеченных позиций")
        else:
            _drop_person(user_id, person)
            context.user_data.pop("pending_order", None)
            context.user_data.pop("order_person", None)
            context.user_data.pop("order_edit_idx", None)
            await query.edit_message_text(f"✅ Заказ закрыт — {person}. Выдано {done}/{total}.")


async def _msg_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Перехватывает текстовые сообщения когда активна сессия заказа."""
    if not context.user_data.get("pending_order"):
        return
    user_id = update.effective_user.id
    person = _person_of(context)
    text = (update.message.text or "").strip()
    if not text:
        return

    items = _get_items(user_id, person)

    edit_idx = context.user_data.pop("order_edit_idx", None)
    if edit_idx is not None and 0 <= edit_idx < len(items):
        items[edit_idx]["t"] = text
    else:
        items.append({"t": text, "d": False})

    _set_items(user_id, person, items)
    context.user_data["pending_order"] = False  # одноразовый захват
    await send_to_context(update, context, _format_text(person, items), reply_markup=_build_kb(items))
    raise ApplicationHandlerStop


def register(app):
    app.add_handler(CommandHandler("order", cmd_order))
    app.add_handler(CommandHandler("orders", cmd_orders))
    app.add_handler(CallbackQueryHandler(_cb_order, pattern=r"^ord:"), group=-1)
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, _msg_order),
        group=5,
    )
    log.info("order_addon registered")
