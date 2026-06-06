"""order_addon.py — /order: набор заказа в кафе построчно.

/order [имя]  — старт сессии заказа для человека (по умолчанию «Никита»).
Пока сессия активна, каждое текстовое сообщение = новая позиция.
Кнопки: ☐/✅ (заказано), ✏️ (редактировать), 🗑 (удалить),
🧹 Очистить, ✅ Готово (закрыть сессию).
Хранение per-user в Data/orders.json: {user_id: {person: [{"t": str, "d": bool}, ...]}}.
"""
import json
import logging
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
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
            InlineKeyboardButton("🧹 Очистить", callback_data="ord:clear"),
            InlineKeyboardButton("✅ Готово", callback_data="ord:done"),
        ])
    return InlineKeyboardMarkup(rows)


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
    context.user_data.pop("pending_order_edit", None)
    items = _get_items(ctx.user_id, person)
    await send_to_context(
        update, context, _format_text(person, items), reply_markup=_build_kb(items),
    )
    raise ApplicationHandlerStop


async def on_order_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.user_data.get("pending_order"):
        return
    ctx = _extract_context(update)
    if ctx is None:
        return
    text = (ctx.message.text or "").strip()
    if not text:
        return
    person = _person_of(context)
    items = _get_items(ctx.user_id, person)
    edit_idx = context.user_data.pop("pending_order_edit", None)
    if edit_idx is not None and 0 <= edit_idx < len(items):
        items[edit_idx]["t"] = text
    else:
        items.append({"t": text, "d": False})
    _set_items(ctx.user_id, person, items)
    await send_to_context(
        update, context, _format_text(person, items), reply_markup=_build_kb(items),
    )
    raise ApplicationHandlerStop


async def cb_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    ctx = _extract_context(update)
    if ctx is None:
        await q.answer()
        return
    data = q.data or ""
    person = _person_of(context)
    items = _get_items(ctx.user_id, person)

    if data == "ord:clear":
        _set_items(ctx.user_id, person, [])
        await q.answer("Очищено")
        try:
            await q.edit_message_text(
                _format_text(person, []), reply_markup=_build_kb([]),
            )
        except Exception:
            pass
        raise ApplicationHandlerStop

    if data == "ord:done":
        context.user_data.pop("pending_order", None)
        context.user_data.pop("pending_order_edit", None)
        await q.answer("Список закреплён — зачитай официанту")
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        raise ApplicationHandlerStop

    parts = data.split(":")
    if len(parts) == 3:
        action, idx_s = parts[1], parts[2]
        try:
            idx = int(idx_s)
        except ValueError:
            await q.answer()
            raise ApplicationHandlerStop
        if 0 <= idx < len(items):
            if action == "tog":
                items[idx]["d"] = not items[idx].get("d")
                _set_items(ctx.user_id, person, items)
                await q.answer()
            elif action == "del":
                removed = items.pop(idx)
                _set_items(ctx.user_id, person, items)
                await q.answer(f"Удалено: {removed.get('t', '')[:30]}")
            elif action == "edit":
                context.user_data["pending_order"] = True
                context.user_data["pending_order_edit"] = idx
                await q.answer(
                    f"Отправь новый текст для «{items[idx].get('t', '')[:40]}»",
                    show_alert=True,
                )
                raise ApplicationHandlerStop
            try:
                await q.edit_message_text(
                    _format_text(person, items), reply_markup=_build_kb(items),
                )
            except Exception:
                pass
    else:
        await q.answer()
    raise ApplicationHandlerStop


async def cmd_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/orders — показать все заказы (по всем людям), без сессии."""
    ctx = _extract_context(update)
    if ctx is None:
        return
    await try_delete_user_command(update, context)
    data = _load()
    u = data.get(str(ctx.user_id), {})
    blocks = []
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
    if not blocks:
        await send_to_context(update, context, "🍽 Заказов нет. /order чтобы начать.")
        raise ApplicationHandlerStop
    await send_to_context(update, context, "\n\n".join(blocks))
    raise ApplicationHandlerStop


def setup(app) -> None:
    app.add_handler(CommandHandler("order", cmd_order))
    app.add_handler(CommandHandler("orders", cmd_orders))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_order_text), group=-2,
    )
    app.add_handler(CallbackQueryHandler(cb_order, pattern=r"^ord:"), group=-1)
