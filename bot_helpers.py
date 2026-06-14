"""
bot_helpers.py — вспомогательные функции для Telegram-бота.
"""
from __future__ import annotations
import logging
from typing import Optional
from telegram import InlineKeyboardMarkup, Message, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes


# ─────────────────────────────────────────────
#  Thread-id extraction
# ─────────────────────────────────────────────


def _thread_id_from_message(msg: Optional[Message]) -> Optional[int]:
    if msg is None:
        return None
    thread_id = getattr(msg, "message_thread_id", None)
    if isinstance(thread_id, int):
        return thread_id
    reply = getattr(msg, "reply_to_message", None)
    thread_id = getattr(reply, "message_thread_id", None)
    return thread_id if isinstance(thread_id, int) else None


def thread_id_from_update(update: Update) -> Optional[int]:
    tid = _thread_id_from_message(update.effective_message)
    if tid is not None:
        return tid
    q = getattr(update, "callback_query", None)
    return _thread_id_from_message(getattr(q, "message", None))


# ─────────────────────────────────────────────
#  Telegram message helpers
# ─────────────────────────────────────────────


async def send_to_context(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    md: bool = False,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Optional[Message]:
    chat = update.effective_chat
    if chat is None:
        return None
    return await context.bot.send_message(
        chat_id=chat.id,
        text=text,
        message_thread_id=thread_id_from_update(update),
        parse_mode=ParseMode.MARKDOWN_V2 if md else None,
        disable_web_page_preview=True,
        reply_markup=reply_markup,
    )


async def try_delete_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    return  # отключено: не удаляем сообщения пользователя
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None:
        return
    try:
        await context.bot.delete_message(chat_id=chat.id, message_id=msg.message_id)
    except TelegramError as e:
        logging.info(
            "delete command failed | chat_id=%s | message_id=%s | err=%r",
            chat.id, getattr(msg, "message_id", None), e,
        )


def _message_text_or_caption(msg: Optional[Message]) -> str:
    if msg is None:
        return ""
    for attr in ("text", "caption"):
        val = getattr(msg, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _timer_key(update: Update) -> tuple[int, Optional[int], int]:
    chat = update.effective_chat
    user = update.effective_user
    if chat is None or user is None:
        raise ValueError("chat/user")
    return int(chat.id), thread_id_from_update(update), int(user.id)


def resolve_rid(context: ContextTypes.DEFAULT_TYPE, raw: str):
    """Позиция из последнего /list (context.user_data['rem_pos']) → реальный id.
    «#N» — всегда реальный id (явно). Голое «N» — позиция из последнего /list,
    иначе трактуем как реальный id (обратная совместимость)."""
    if not raw:
        return None
    raw = raw.strip()
    force_id = raw.startswith("#")
    raw = raw.lstrip("#")
    if not raw.isdigit():
        return None
    n = int(raw)
    if n <= 0:
        return None
    if force_id:
        return n
    pos_map = (getattr(context, "user_data", None) or {}).get("rem_pos") or {}
    return pos_map.get(n, n)
