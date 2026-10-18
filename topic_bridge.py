"""Связь отдельной группы NPCore с одним топиком основной группы."""
from __future__ import annotations

import logging
from typing import Any

MAIN_CHAT = -1003710661511
MAIN_TOPIC = 14708
GUEST_CHAT = -1004477306865

log = logging.getLogger(__name__)
MEDIA_FIELDS = (
    "text", "photo", "video", "document", "voice",
    "audio", "animation", "video_note", "sticker",
)


def target(message: Any) -> tuple[int, int | None] | None:
    """Разрешить передачу только между двумя согласованными адресами."""
    chat_id = getattr(message, "chat_id", None)
    thread_id = getattr(message, "message_thread_id", None)
    if chat_id == GUEST_CHAT and thread_id is None:
        return MAIN_CHAT, MAIN_TOPIC
    if chat_id == MAIN_CHAT and thread_id == MAIN_TOPIC:
        return GUEST_CHAT, None
    return None


def eligible(message: Any) -> bool:
    """Пропускать только обычные пользовательские сообщения с содержимым."""
    sender = getattr(message, "from_user", None)
    if sender is None or getattr(sender, "is_bot", False):
        return False
    if getattr(message, "sender_chat", None) is not None:
        return False
    if getattr(message, "is_automatic_forward", False):
        return False
    if getattr(message, "has_protected_content", False):
        return False
    body = getattr(message, "text", None)
    if isinstance(body, str) and body.lstrip().startswith("/"):
        return False
    return any(bool(getattr(message, field, None)) for field in MEDIA_FIELDS)


async def relay(update: Any, context: Any) -> None:
    message = getattr(update, "message", None)
    if message is None:
        return
    destination = target(message)
    if destination is None or not eligible(message):
        return
    chat_id, thread_id = destination
    request = {
        "chat_id": chat_id,
        "from_chat_id": message.chat_id,
        "message_id": message.message_id,
    }
    if thread_id is not None:
        request["message_thread_id"] = thread_id
    try:
        await context.bot.copy_message(**request)
    except Exception:
        log.exception(
            "topic_bridge copy failed from=%s message=%s to=%s",
            message.chat_id, message.message_id, chat_id,
        )


def register(app: Any) -> None:
    """Мост получает сообщения до общего барьера прав, не меняя его правил."""
    from telegram.ext import MessageHandler, filters

    app.add_handler(
        MessageHandler(filters.Chat(chat_id=[GUEST_CHAT, MAIN_CHAT]), relay),
        group=-60,
    )
