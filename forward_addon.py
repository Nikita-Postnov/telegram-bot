from __future__ import annotations

import json
import logging
from datetime import datetime

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    Application, MessageHandler, CallbackQueryHandler, ContextTypes,
    ApplicationHandlerStop
)
from telegram.ext import filters


from config import TZ, is_allowed
from notes_addon import _notes_keyboard
from notes_storage import load_notes as _load, save_notes as _save, next_note_id as _next_id, extract_tags as _extract_tags
import undo_addon

log = logging.getLogger(__name__)

def _format_source(msg) -> str:
    """Extract and format source from a forwarded message."""
    origin = getattr(msg, "forward_origin", None)
    if origin:
        cls = origin.__class__.__name__
        if cls == "MessageOriginChannel":
            chat = origin.chat
            title = chat.title or "Канал"
            if chat.username:
                link = f"https://t.me/{chat.username}/{origin.message_id}"
                return f"{title}\n{link}"
            return title
        elif cls == "MessageOriginChat":
            chat = origin.sender_chat
            title = chat.title or "Чат"
            return title
        elif cls == "MessageOriginUser":
            u = origin.sender_user
            name = u.full_name or (f"@{u.username}" if u.username else "Пользователь")
            return name
        elif cls == "MessageOriginHiddenUser":
            return origin.sender_user_name or "Скрытый профиль"
    
    # Legacy fallback для старых версий Bot API
    if msg.forward_from_chat:
        chat = msg.forward_from_chat
        title = chat.title or "Канал"
        if chat.username and msg.forward_from_message_id:
            link = f"https://t.me/{chat.username}/{msg.forward_from_message_id}"
            return f"{title}\n{link}"
        return title
    if msg.forward_from:
        u = msg.forward_from
        return u.full_name or "Пользователь"
    if msg.forward_sender_name:
        return msg.forward_sender_name
    
    return "Пересланное сообщение"


async def on_forward(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle forwarded text messages → auto-save to notes."""
    msg = update.message
    log.info("on_forward called | text=%s | forward_origin=%s | forward_from=%s", 
             msg.text[:30] if msg and msg.text else "NO_TEXT",
             "YES" if msg and getattr(msg, "forward_origin", None) else "NO",
             "YES" if msg and getattr(msg, "forward_from", None) else "NO")
    if not msg or not msg.text:
        return
    # Проверяем, форвард ли это
    if not (getattr(msg, "forward_origin", None) or getattr(msg, "forward_from", None) or getattr(msg, "forward_from_chat", None)):
        log.info("on_forward | NOT a forward, returning")
        return
    
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    
    body = msg.text.strip()
    if not body:
        return
    
    try:
        source_str = _format_source(msg)
        full_text = f"{body}\n\n📨 Источник: {source_str}"
        
        notes = _load()
        tags = _extract_tags(full_text)
        if "форвард" not in tags:
            tags.append("форвард")
        
        note = {
            "id": _next_id(notes),
            "text": full_text,
            "tags": tags,
            "pinned": False,
            "created_at": datetime.now(tz=TZ).strftime("%Y-%m-%d %H:%M"),
            "source": "forward",
            "user_id": user_id,
        }
        
        notes.append(note)
        _save(notes)
        
        undo_addon.record(
            user_id, "note_create",
            {"id": note["id"]},
            f"Форвард #{note['id']}: {body[:40]}"
        )
        
        await msg.reply_text(
            f"📨 Сохранено в заметки #{note['id']}",
            reply_markup=_notes_keyboard(note["id"], False),
        )
        
        log.info("forward saved | note_id=%s user=%s source=%s", note["id"], user_id, source_str[:30])
        raise ApplicationHandlerStop
    
    except ApplicationHandlerStop:
        raise
    except Exception as e:
        log.error("forward save failed: %r", e)
        await msg.reply_text(f"⚠️ Ошибка сохранения: {str(e)[:50]}")
        raise ApplicationHandlerStop


def setup(app: Application) -> None:
    """Register forward capture handler."""
    app.add_handler(
        MessageHandler(filters.FORWARDED & filters.TEXT, on_forward),
        group=-3
    )
    log.info("forward_addon loaded")
