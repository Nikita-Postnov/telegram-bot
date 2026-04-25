import json
from html import escape as _esc
import os
import logging
from datetime import datetime
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, MessageHandler, filters, CallbackQueryHandler

logger = logging.getLogger(__name__)

NOTES_PATH = os.path.join(os.path.dirname(__file__), "Data", "notes.json")
_GROQ_KEY = Path("/root/telegram_bot/Data/groq_key.txt")


def _load_notes() -> list:
    if os.path.exists(NOTES_PATH):
        with open(NOTES_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def _save_notes(notes: list):
    with open(NOTES_PATH, "w", encoding="utf-8") as f:
        json.dump(notes, f, ensure_ascii=False, indent=2)


async def _classify(text: str) -> dict:
    """Через AI определяет тип: note/reminder/todo. Возвращает {"type": ..., "text": ...}."""
    try:
        key = _GROQ_KEY.read_text(encoding="utf-8").strip()
    except Exception:
        return {"type": "note", "text": text}

    prompt = f"""Определи тип сообщения. Ответь ТОЛЬКО одним JSON без пояснений.

Правила:
- "reminder" — если есть указание на время, дату, дедлайн, слова "напомни", "завтра", "через", "в понедельник", "утром", "вечером" и т.п.
- "todo" — если это задача, действие, просьба что-то сделать, слова "купить", "сделать", "починить", "позвонить", "написать" и т.п., НО без указания времени.
- "note" — всё остальное: мысли, идеи, факты, информация.

Текст: "{text}"

Формат ответа:
{{"type": "note|reminder|todo", "text": "оригинальный текст"}}"""

    try:
        from groq import AsyncGroq
        client = AsyncGroq(api_key=key)
        resp = await client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=150,
            temperature=0.0,
        )
        raw = resp.choices[0].message.content.strip()
        # Пытаемся распарсить JSON
        raw = raw.strip("`").strip()
        if raw.startswith("json"):
            raw = raw[4:].strip()
        result = json.loads(raw)
        if result.get("type") in ("note", "reminder", "todo"):
            return result
    except Exception as e:
        logger.debug("classify error: %r", e)

    return {"type": "note", "text": text}


async def _save_as_note(update, context, text):
    """Сохранить как заметку."""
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
        InlineKeyboardButton("🗑 Удалить", callback_data=f"catchall_del:{new_id}")
    ]])
    preview = _esc(text[:60]) + ("…" if len(text) > 60 else "")
    await update.message.reply_text(
        f"📝 Заметка:\n<i>{preview}</i>",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def _save_as_todo(update, context, text):
    """Сохранить как задачу."""
    try:
        from todo_addon import cmd_todo_add
        context.args = text.split()
        await cmd_todo_add(update, context)
    except Exception as e:
        logger.error("todo save error: %r", e)
        await _save_as_note(update, context, text)


async def _save_as_reminder(update, context, text):
    """Перенаправить в /remind (AI парсер даты)."""
    try:
        from remind_addon import cmd_remind
        context.args = text.split()
        await cmd_remind(update, context)
    except Exception as e:
        logger.error("remind save error: %r", e)
        await _save_as_note(update, context, text)


async def catchall_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    if not text:
        return

    user_id = update.effective_user.id
    thread_id = getattr(update.message, "message_thread_id", None) or 0
    # Игнорируем топики где пользователь не хочет автосохранения
    IGNORED_THREADS = {606}
    if thread_id in IGNORED_THREADS:
        return
    # Игнорируем тексты кнопок quickmenu (попадают как обычные сообщения)
    IGNORED_TEXTS = {
        "🔔 Напомнить", "📋 Напоминания", "🌤 Погода",
        "💱 Курсы", "🤖 GPT", "📊 Статистика",
        "🎮 Игра", "⏱ Таймер", "🧮 Калькулятор",
    }
    if update.message.text.strip() in IGNORED_TEXTS:
        return
    if context.bot_data.get("gpt_chat_active", {}).get(f"{user_id}:{thread_id}", False):
        return
    pending_keys = [k for k in context.user_data if k.startswith("pending_") or k.endswith("_pending")]
    if pending_keys:
        return

    # AI классификация
    result = await _classify(text)
    msg_type = result.get("type", "note")

    if msg_type == "reminder":
        await _save_as_reminder(update, context, text)
    elif msg_type == "todo":
        await _save_as_todo(update, context, text)
    else:
        await _save_as_note(update, context, text)


async def catchall_del_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    try:
        note_id = int(query.data.split(":")[1])
    except (ValueError, IndexError):
        await query.edit_message_text("❌ Ошибка: неверный индекс.")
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
        await query.edit_message_text("❌ Заметка не найдена (уже удалена?).")


def setup(app, group: int = 0):
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, catchall_handler),
        group=group,
    )
    app.add_handler(
        CallbackQueryHandler(catchall_del_callback, pattern=r"^catchall_del:\d+$"),
        group=-1,
    )
