from __future__ import annotations

import asyncio
import logging

from telegram import Update
from telegram.ext import (
    Application, ContextTypes, MessageHandler, filters,
    ApplicationHandlerStop,
)

from config import is_allowed
from cross_notify import send_vk_message_sync
from forward_addon import _format_source

log = logging.getLogger(__name__)

# \u0422\u043e\u043f\u0438\u043a "\u0412\u0445\u043e\u0434\u044f\u0449\u0438\u0435"
FWD_NOTIFY_THREAD_ID = 13146


def _kind(msg) -> str:
    if msg.photo:
        return "\u0444\u043e\u0442\u043e"
    if msg.video:
        return "\u0432\u0438\u0434\u0435\u043e"
    if msg.voice:
        return "\u0433\u043e\u043b\u043e\u0441\u043e\u0432\u043e\u0435"
    if msg.document:
        return "\u0444\u0430\u0439\u043b"
    if msg.sticker:
        return "\u0441\u0442\u0438\u043a\u0435\u0440"
    if msg.text:
        return "\u0442\u0435\u043a\u0441\u0442"
    return "\u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435"


async def on_fwd_notify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """\u0424\u043e\u0440\u0432\u0430\u0440\u0434 \u0432 \u0442\u043e\u043f\u0438\u043a \u0443\u0432\u0435\u0434\u043e\u043c\u043b\u0435\u043d\u0438\u0439 -> \u0444\u0430\u043a\u0442 \u0432 VK.

    \u0421\u043e\u0441\u0442\u0430\u0432 \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u044f \u043d\u0435 \u043f\u0435\u0440\u0435\u0434\u0430\u0451\u0442\u0441\u044f - \u0442\u043e\u043b\u044c\u043a\u043e \u043e\u0442\u043f\u0440\u0430\u0432\u0438\u0442\u0435\u043b\u044c \u0438 \u0442\u0438\u043f."""
    msg = update.message
    if msg is None:
        return
    if not is_allowed(update.effective_user.id, context.application.bot_data):
        return
    if getattr(msg, "message_thread_id", None) != FWD_NOTIFY_THREAD_ID:
        return

    src = _format_source(msg).split("\\n")[0]
    text = f"\u0412\u0445\u043e\u0434\u044f\u0449\u0435\u0435 \u0432 TG \u043e\u0442: {src} ({_kind(msg)})"
    ok = await asyncio.to_thread(send_vk_message_sync, text)
    try:
        await msg.reply_text("\u2709\ufe0f \u0412 VK" if ok else "\u26a0\ufe0f VK \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d")
    except Exception:
        pass
    log.info("fwd_notify | src=%s ok=%s", src, ok)
    raise ApplicationHandlerStop


def setup(app: Application) -> None:
    app.add_handler(MessageHandler(filters.FORWARDED, on_fwd_notify), group=-5)
    log.info("fwd_notify_addon | thread_id=%s", FWD_NOTIFY_THREAD_ID)
