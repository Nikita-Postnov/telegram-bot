import json
import os
import logging
from datetime import datetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, MessageHandler, filters, CallbackQueryHandler

logger = logging.getLogger(__name__)
NOTES_PATH = os.path.join(os.path.dirname(__file__), "Data", "notes.json")

def _load_notes() -> list:
    if os.path.exists(NOTES_PATH):
        with open(NOTES_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return []

def _save_notes(notes: list):
    with open(NOTES_PATH, "w", encoding="utf-8") as f:
        json.dump(notes, f, ensure_ascii=False, indent=2)

async def catchall_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    if not text:
        return
    # Skip if chat mode is active for this user
    user_id = update.effective_user.id
    thread_id = getattr(update.message, "message_thread_id", None) or 0
    if context.bot_data.get("gpt_chat_active", {}).get(f"{user_id}:{thread_id}", False):
        return
    pending_keys = [k for k in context.user_data if k.startswith("pending_")]
    if pending_keys:
        return

    notes = _load_notes()
    existing_ids = [n.get("id", 0) for n in notes if isinstance(n.get("id"), int)]
    new_id = max(existing_ids, default=0) + 1

    note = {
        "id": new_id,
        "text": text,
        "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "tags": [],
        "pinned": False,
        "source": "auto"
    }
    notes.append(note)
    _save_notes(notes)

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("\U0001f5d1 \u0423\u0434\u0430\u043b\u0438\u0442\u044c", callback_data=f"catchall_del:{new_id}")
    ]])
    preview = text[:60] + ("\u2026" if len(text) > 60 else "")
    await update.message.reply_text(
        f"\U0001f4dd \u0421\u043e\u0445\u0440\u0430\u043d\u0435\u043d\u043e \u0432 \u0437\u0430\u043c\u0435\u0442\u043a\u0438:\n<i>{preview}</i>",
        parse_mode="HTML",
        reply_markup=keyboard
    )

async def catchall_del_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    try:
        note_id = int(query.data.split(":")[1])
    except (ValueError, IndexError):
        await query.edit_message_text("\u274c \u041e\u0448\u0438\u0431\u043a\u0430: \u043d\u0435\u0432\u0435\u0440\u043d\u044b\u0439 \u0438\u043d\u0434\u0435\u043a\u0441.")
        return

    notes = _load_notes()
    note = next((n for n in notes if n.get("id") == note_id), None)
    if note:
        notes.remove(note)
        _save_notes(notes)
        try:
            await query.delete_message()
        except Exception:
            pass
    else:
        await query.edit_message_text("\u274c \u0417\u0430\u043c\u0435\u0442\u043a\u0430 \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u0430 (\u0443\u0436\u0435 \u0443\u0434\u0430\u043b\u0435\u043d\u0430?).")

def setup(app, group: int = 0):
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, catchall_handler),
        group=group
    )
    app.add_handler(
        CallbackQueryHandler(catchall_del_callback, pattern=r"^catchall_del:\d+$"),
        group=-1
    )
