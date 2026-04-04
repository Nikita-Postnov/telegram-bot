"""Шаблоны /today /tomorrow /data /shop"""
from __future__ import annotations
import logging
from datetime import datetime, timedelta
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, MessageHandler, filters,
)
from config import TZ, is_allowed
log = logging.getLogger("template_addon")

DEFAULT_TOPIC = 103


def _today_text(dt: datetime) -> str:
    ds = dt.strftime("%d.%m.%Y")
    items = "\n".join(f"{i}. " for i in range(1, 11))
    return f"<b>{ds}</b>\n{items}"


def _shop_text(dt: datetime) -> str:
    header = f"═══ {dt.strftime('%d.%m.%Y')} ═══"
    items = "\n".join(f"{i}." for i in range(1, 11))
    return f"{header}\n{items}"


def _date_header_text(dt: datetime) -> str:
    return f"═══ {dt.strftime('%d.%m.%Y')} ═══"


def _today_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"В топик {DEFAULT_TOPIC}", callback_data="tpl_send_default"),
            InlineKeyboardButton("Ввести номер топика", callback_data="tpl_ask_topic"),
        ]
    ])


async def _send_template(update: Update, context: ContextTypes.DEFAULT_TYPE,
                         build_fn, parse_mode=None, with_buttons=False) -> None:
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    now = datetime.now(tz=TZ)
    text = build_fn(now)
    kwargs = {}
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    msg = update.effective_message
    topic_id = getattr(msg, "message_thread_id", None)
    if topic_id:
        kwargs["message_thread_id"] = topic_id
    if with_buttons:
        kwargs["reply_markup"] = _today_kb()
    sent = await context.bot.send_message(chat_id=msg.chat_id, text=text, **kwargs)
    if with_buttons:
        context.bot_data[f"tpl_msg_{sent.message_id}"] = {
            "text": text, "parse_mode": parse_mode, "chat_id": msg.chat_id,
        }
    try:
        await msg.delete()
    except Exception:
        pass


async def _cb_send_default(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    msg_id = query.message.message_id
    data = context.bot_data.pop(f"tpl_msg_{msg_id}", None)
    if not data:
        await query.message.edit_reply_markup(reply_markup=None)
        return
    kwargs = {}
    if data.get("parse_mode"):
        kwargs["parse_mode"] = data["parse_mode"]
    await context.bot.send_message(
        chat_id=data["chat_id"], text=data["text"],
        message_thread_id=DEFAULT_TOPIC, **kwargs)
    await query.message.edit_reply_markup(reply_markup=None)


async def _cb_ask_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    msg_id = query.message.message_id
    data = context.bot_data.get(f"tpl_msg_{msg_id}")
    if not data:
        await query.message.edit_reply_markup(reply_markup=None)
        return
    uid = query.from_user.id
    context.bot_data[f"tpl_wait_{uid}"] = {"msg_id": msg_id, "data": data}
    await query.message.edit_reply_markup(reply_markup=None)
    send_kwargs = {"chat_id": data["chat_id"], "text": "Введи номер топика:"}
    thread = getattr(query.message, "message_thread_id", None)
    if thread:
        send_kwargs["message_thread_id"] = thread
    await context.bot.send_message(**send_kwargs)


async def _on_text_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return
    uid = update.effective_user.id
    pending = context.bot_data.pop(f"tpl_wait_{uid}", None)
    if not pending:
        return
    try:
        topic_id = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("Нужно число. Отмена.")
        return
    data = pending["data"]
    kwargs = {}
    if data.get("parse_mode"):
        kwargs["parse_mode"] = data["parse_mode"]
    try:
        await context.bot.send_message(
            chat_id=data["chat_id"], text=data["text"],
            message_thread_id=topic_id, **kwargs)
        await update.message.reply_text(f"✅ Отправлено в топик {topic_id}")
    except Exception as e:
        await update.message.reply_text(f"Ошибка: {e}")
    context.bot_data.pop(f"tpl_msg_{pending['msg_id']}", None)


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_template(update, context, _today_text, parse_mode="HTML", with_buttons=True)


async def cmd_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_template(update, context, lambda dt: _today_text(dt + timedelta(days=1)),
                         parse_mode="HTML", with_buttons=True)


async def cmd_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_template(update, context, _date_header_text)


async def cmd_shop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_template(update, context, _shop_text)


def setup(app: Application) -> None:
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("tomorrow", cmd_tomorrow))
    app.add_handler(CommandHandler("data", cmd_data))
    app.add_handler(CommandHandler("shop", cmd_shop))
    app.add_handler(CallbackQueryHandler(_cb_send_default, pattern="^tpl_send_default$"), group=-1)
    app.add_handler(CallbackQueryHandler(_cb_ask_topic, pattern="^tpl_ask_topic$"), group=-1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _on_text_topic), group=-3)
    log.info("registered: /today /tomorrow /data /shop")
