import json
from html import escape as _esc
import os
import logging
import notes_storage as _note_storage
from notes_storage import next_note_id, extract_tags
from datetime import datetime
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from utils import safe_edit, safe_send
try:
    from telegram import CopyTextButton
    _HAS_COPY = True
except ImportError:
    _HAS_COPY = False
from telegram.ext import ContextTypes, MessageHandler, filters, CallbackQueryHandler
from telegram.error import BadRequest

logger = logging.getLogger(__name__)

NOTES_PATH = os.path.join(os.path.dirname(__file__), "Data", "notes.json")
_GROQ_KEY = Path("/root/telegram_bot/Data/groq_key.txt")


def load_notes() -> list:
    return _note_storage.load_notes(NOTES_PATH)


def save_notes(notes: list):
    return _note_storage.save_notes(notes, NOTES_PATH)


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
        import asyncio
        from groq import AsyncGroq
        from net_utils import groq_call
        client = AsyncGroq(api_key=key, timeout=8.0)
        resp = await asyncio.wait_for(
            groq_call(client.chat.completions.create,
                model="openai/gpt-oss-120b",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=800,
                temperature=0.0,
            ),
            timeout=10.0,
        )
        raw = (resp.choices[0].message.content or "").strip()
        import re as _re
        # gpt-oss (reasoning) может вернуть текст+JSON или ```json обёртку — вытаскиваем последний {...}
        _cands = _re.findall(r"\{[^{}]*\}", raw, _re.S)
        result = None
        for _c in reversed(_cands):
            try:
                result = json.loads(_c)
                break
            except Exception:
                continue
        # запасной вариант: по ключевым словам в тексте
        if result is None:
            _low = raw.lower()
            for _t in ("reminder", "todo", "note"):
                if _t in _low:
                    result = {"type": _t, "text": text}
                    break
        if result and result.get("type") in ("note", "reminder", "todo"):
            result.setdefault("text", text)
            return result
    except Exception as e:
        logger.debug("classify error: %r", e)

    return {"type": "note", "text": text}


async def _save_as_note(update, context, text):
    """Сохранить как заметку."""
    notes = load_notes()
    new_id = next_note_id(notes, NOTES_PATH)
    note = {
        "id": new_id,
        "text": text,
        "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "tags": [],
        "pinned": False,
        "source": "auto",
        "user_id": update.effective_user.id if update.effective_user else None,
    }
    notes.append(note)
    save_notes(notes)
    try:
        import semantic_addon
        semantic_addon.index_note(new_id, text)
    except Exception as _se:
        import logging
        logging.getLogger(__name__).warning("semantic index_note failed: %r", _se)
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✏️ Изменить", callback_data=f"catchall_edit:{new_id}"),
        InlineKeyboardButton("🗑 Удалить", callback_data=f"catchall_del:{new_id}")
    ]])
    preview = _esc(text[:60]) + ("…" if len(text) > 60 else "")
    try:
        await safe_send(update.message, 
            f"📝 Заметка:\n<i>{preview}</i>",
            parse_mode="HTML",
            reply_markup=keyboard,
        )
    except BadRequest as e:
        if "Message to be replied not found" in str(e):
            # Оригинал удалён за время сохранения — отправим без reply
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"📝 Заметка:\n<i>{preview}</i>",
                parse_mode="HTML",
                reply_markup=keyboard,
                message_thread_id=getattr(update.message, "message_thread_id", None),
            )
        else:
            raise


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
        from rem_handlers import cmd_rem
        context.args = text.split()
        await cmd_rem(update, context)
    except Exception as e:
        logger.error("remind save error: %r", e)
        await _save_as_note(update, context, text)


async def catchall_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    # Барьер доступа: посторонние не пишут в заметки/задачи владельца.
    try:
        from config import is_allowed
        if not is_allowed(update.effective_user.id if update.effective_user else None, context.bot_data):
            return
    except Exception:
        return
    text = update.message.text.strip()
    if not text:
        return

    # === Если пользователь редактирует/создаёт макрос — перехват ===
    try:
        from config import _OWNER_ID as _MO
        if update.effective_user.id != _MO:
            raise LookupError  # макросы — общие, только владельцу
        from macros_addon import on_macro_input
        if await on_macro_input(update, context):
            return
    except Exception:
        pass

    # === Проверка макросов (до сохранения в notes) ===
    try:
        from config import _OWNER_ID as _MO
        if update.effective_user.id != _MO:
            raise LookupError  # макросы — общие, только владельцу
        from macros_addon import try_execute_macro
        if await try_execute_macro(update, context, text):
            return
    except Exception:
        pass

    user_id = update.effective_user.id
    thread_id = getattr(update.message, "message_thread_id", None) or 0
    # Централизованный блэклист (см. Data/silent_threads.json)
    from silent_threads import is_silent
    if is_silent(thread_id):
        return
    # Игнорируем тексты кнопок quickmenu (попадают как обычные сообщения)
    IGNORED_TEXTS = {
        "🔔 Напомнить", "📋 Напоминания", "🌤 Погода",
        "💱 Курсы", "🤖 GPT", "📊 Статистика",
        "🎮 Игра", "⏱ Таймер", "🧮 Калькулятор",
    }
    # Динамический список лейблов quickmenu (актуален после любых переименований)
    try:
        from quickmenu_addon import BUTTON_TO_ACTION as _QM_BTA
        if update.message.text.strip() in _QM_BTA:
            return
    except Exception:
        pass
    if update.message.text.strip() in IGNORED_TEXTS:
        return

    # === edit-mode: ловим новый текст после нажатия ✏️ ===
    import time as _t_edit
    _pending_edit = context.user_data.get("pending_catchall_edit")
    if _pending_edit:
        # TTL 10 мин
        if _t_edit.time() - _pending_edit.get("ts", 0) > 600:
            context.user_data.pop("pending_catchall_edit", None)
        else:
            note_id = _pending_edit["note_id"]
            context.user_data.pop("pending_catchall_edit", None)
            notes = load_notes()
            note = next((n for n in notes if n.get("id") == note_id and _mine(n, update.effective_user.id)), None)
            if not note:
                await safe_send(update.message, f"❌ Заметка #{note_id} не найдена (удалена?)")
                return
            note["text"] = text
            note["edited_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
            save_notes(notes)
            preview = _esc(text[:80]) + ("…" if len(text) > 80 else "")
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("✏️ Изменить", callback_data=f"catchall_edit:{note_id}"),
                InlineKeyboardButton("🗑 Удалить", callback_data=f"catchall_del:{note_id}")
            ]])
            await safe_send(update.message, 
                f"✅ Заметка #{note_id} обновлена:\n<i>{preview}</i>",
                parse_mode="HTML",
                reply_markup=kb,
            )
            return

    if context.bot_data.get("gpt_chat_active", {}).get(f"{user_id}:{thread_id}", False):
        return
    pending_keys = [k for k in context.user_data if k.startswith("pending_") or k.endswith("_pending")]
    if pending_keys:
        return

    # В групповом топике reply на чужое сообщение — диалоговый контекст, не заметка
    if update.message.is_topic_message and update.message.reply_to_message:
        rt = update.message.reply_to_message
        # В форум-топиках TG цепляет корневое сообщение топика как reply_to —
        # это НЕ настоящий ответ (его message_id == message_thread_id).
        is_topic_root = (rt.message_id == update.message.message_thread_id) or bool(getattr(rt, "forum_topic_created", None))
        rt_from = getattr(rt, "from_user", None)
        if not is_topic_root and rt_from and rt_from.id != context.bot.id:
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


def _mine(note: dict, uid) -> bool:
    """Заметка принадлежит пользователю (кнопки несут номер — его можно подделать)."""
    try:
        return int(note.get("user_id")) == int(uid)
    except Exception:
        return False


async def catchall_del_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        from config import is_allowed
        if not is_allowed(update.effective_user.id if update.effective_user else None, context.bot_data):
            await query.answer("Нет доступа", show_alert=False)
            return
    except Exception:
        await query.answer("Нет доступа", show_alert=False)
        return
    await query.answer()
    try:
        note_id = int(query.data.split(":")[1])
    except (ValueError, IndexError):
        await query.edit_message_text("❌ Ошибка: неверный индекс.")
        return
    notes = load_notes()
    matches = [n for n in notes if n.get("id") == note_id]
    if len(matches) > 1 and any(_mine(n, update.effective_user.id) for n in matches):
        await query.edit_message_text("Номер заметки неоднозначен. Удаление отменено.")
        return
    note = matches[0] if len(matches) == 1 and _mine(matches[0], update.effective_user.id) else None
    if note:
        notes.remove(note)
        save_notes(notes)
        try:
            import semantic_addon
            semantic_addon.remove_item(f"note:{note_id}")
        except Exception as _se:
            import logging
            logging.getLogger(__name__).warning("semantic remove_item failed: %r", _se)
        try:
            await query.delete_message()
        except Exception:
            pass
    else:
        await query.edit_message_text("❌ Заметка не найдена (уже удалена?).")


async def catchall_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """✏️ Нажатие кнопки Изменить — ставит pending state, слёт цитату с кнопкой copy."""
    import time
    query = update.callback_query
    try:
        from config import is_allowed
        if not is_allowed(update.effective_user.id if update.effective_user else None, context.bot_data):
            await query.answer("Нет доступа", show_alert=False)
            return
    except Exception:
        await query.answer("Нет доступа", show_alert=False)
        return
    await query.answer()
    try:
        note_id = int(query.data.split(":")[1])
    except (ValueError, IndexError):
        return
    notes = load_notes()
    note = next((n for n in notes if n.get("id") == note_id and _mine(n, update.effective_user.id)), None)
    if not note:
        try:
            await query.edit_message_text("❌ Заметка не найдена")
        except Exception:
            pass
        return
    old_text = note.get("text", "")
    context.user_data["pending_catchall_edit"] = {"note_id": note_id, "ts": time.time()}
    try:
        await query.delete_message()
    except Exception:
        pass
    rows = []
    # Telegram: copy_text не длиннее 256 символов и не пустой,
    # иначе BadRequest: Button_copy_text_invalid.
    _copy_src = (old_text or "").strip()
    if _HAS_COPY and _copy_src:
        rows.append([InlineKeyboardButton(
            "📋 Скопировать старый текст",
            copy_text=CopyTextButton(text=_copy_src[:256]),
        )])
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="catchall_edit_cancel")])
    preview = _esc(old_text)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"✏️ <b>Редактирование заметки #{note_id}</b>\n\n<blockquote>{preview}</blockquote>\n\n📝 Отправьте новый текст следующим сообщением (10 мин).",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(rows),
        message_thread_id=getattr(update.effective_message, "message_thread_id", None),
    )


async def catchall_edit_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("Отменено")
    context.user_data.pop("pending_catchall_edit", None)
    try:
        await query.delete_message()
    except Exception:
        pass




def setup(app, group: int = 0):
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, catchall_handler),
        group=group,
    )
    app.add_handler(
        CallbackQueryHandler(catchall_del_callback, pattern=r"^catchall_del:\d+$"),
        group=-1,
    )
    app.add_handler(
        CallbackQueryHandler(catchall_edit_callback, pattern=r"^catchall_edit:\d+$"),
        group=-1,
    )
    app.add_handler(
        CallbackQueryHandler(catchall_edit_cancel, pattern=r"^catchall_edit_cancel$"),
        group=-1,
    )
