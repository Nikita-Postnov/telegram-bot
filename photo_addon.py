"""photo_addon.py — обработка фото в личке: 4 кнопки (Заметка / Vision / Edit / Cancel).

Без локального хранения файлов — только Telegram file_id в notes.json.
Vision: временное скачивание в tempfile + base64 + Groq llama-4-scout, потом удаление файла.
"""
from __future__ import annotations
import json
import logging
import os
import time
import tempfile
import base64
from datetime import datetime
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, ContextTypes, MessageHandler, CallbackQueryHandler, filters,
)
from telegram.error import BadRequest

log = logging.getLogger(__name__)

NOTES_PATH = Path("/root/telegram_bot/Data/notes.json")
GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")
VISION_MODEL = "meta-llama/llama-4-scout-17b-16e-instruct"
PHOTO_TTL = 600  # 10 мин на pending state

_PHOTO_KB = InlineKeyboardMarkup([
    [
        InlineKeyboardButton("\U0001f4dd Заметка", callback_data="ph:note"),
        InlineKeyboardButton("\U0001f441 Vision", callback_data="ph:vision"),
    ],
    [
        InlineKeyboardButton("\U0001f4dd Текст с фото → заметка", callback_data="ph:ocr"),
    ],
    [
        InlineKeyboardButton("\u2702\ufe0f Редактировать", callback_data="ph:edit"),
        InlineKeyboardButton("\U0001f5d1 Отмена", callback_data="ph:cancel"),
    ],
])


def _load_notes() -> list:
    if NOTES_PATH.exists():
        try:
            return json.loads(NOTES_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("notes load failed: %r", e)
    return []


def _save_notes(notes: list) -> None:
    NOTES_PATH.write_text(
        json.dumps(notes, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _next_note_id(notes: list) -> int:
    ids = [n.get("id", 0) for n in notes if isinstance(n.get("id"), int)]
    return max(ids, default=0) + 1


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reply на фото пользователя — inline-клавиатура с 4 действиями."""
    msg = update.message
    if not msg or not msg.photo:
        return
    caption = (msg.caption or "").strip()
    text = "\U0001f4f8 Что сделать с фото?"
    if caption:
        snippet = caption[:120] + ("…" if len(caption) > 120 else "")
        text += f"\n\n<i>Подпись: {snippet}</i>"
    try:
        await msg.reply_text(text, parse_mode="HTML", reply_markup=_PHOTO_KB)
    except BadRequest as e:
        # Race: оригинальное сообщение могло быть удалено
        if "Message to be replied not found" in str(e):
            await context.bot.send_message(
                chat_id=msg.chat.id,
                text=text,
                parse_mode="HTML",
                reply_markup=_PHOTO_KB,
                message_thread_id=getattr(msg, "message_thread_id", None),
            )
        else:
            raise


def _extract_src_photo(query) -> tuple[str, str] | None:
    """Из callback вытаскиваем file_id оригинального фото и caption."""
    src = query.message.reply_to_message
    if not src or not src.photo:
        return None
    return src.photo[-1].file_id, (src.caption or "").strip()


async def _vision_describe(context, file_id: str, prompt: str, max_tokens: int = 800, temperature: float = 0.3) -> str:
    """Скачать фото из TG, base64, отправить в Groq Vision, вернуть текст."""
    try:
        key = GROQ_KEY_PATH.read_text(encoding="utf-8").strip()
    except Exception:
        raise RuntimeError("groq_key.txt не найден")
    if not key:
        raise RuntimeError("groq_key.txt пуст")
    f = await context.bot.get_file(file_id)
    fd, tmp_path = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        await f.download_to_drive(tmp_path)
        with open(tmp_path, "rb") as img:
            b64 = base64.b64encode(img.read()).decode("ascii")
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
    from groq import AsyncGroq
    client = AsyncGroq(api_key=key, timeout=45.0)
    resp = await client.chat.completions.create(
        model=VISION_MODEL,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt or "Опиши что на фото подробно. Если есть текст — процитируй."},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ],
        }],
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return resp.choices[0].message.content.strip()


async def on_photo_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """note / vision / edit / cancel."""
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]

    src = _extract_src_photo(query)
    if not src:
        try:
            await query.edit_message_text("\u274c Исходное фото уже не найдено.")
        except Exception:
            pass
        return
    file_id, caption = src

    if action == "cancel":
        try:
            await query.delete_message()
        except Exception:
            try:
                await query.edit_message_text("\U0001f5d1 Отменено.")
            except Exception:
                pass
        return

    if action == "note":
        notes = _load_notes()
        new_id = _next_note_id(notes)
        note = {
            "id": new_id,
            "text": caption or "\U0001f4f8 Фото",
            "photo_file_id": file_id,
            "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "tags": [],
            "pinned": False,
            "source": "photo",
        }
        notes.append(note)
        _save_notes(notes)
        preview = (caption or "\U0001f4f8 Фото")[:80]
        await query.edit_message_text(
            f"\U0001f4dd Заметка #{new_id} сохранена\n<i>{preview}</i>",
            parse_mode="HTML",
        )
        return

    if action == "ocr":
        try:
            await query.edit_message_text("🔎 Распознаю текст…")
        except Exception:
            pass
        try:
            ocr_text = await _vision_describe(
                context, file_id,
                "Это фото документа или записки — текст может быть ПЕЧАТНЫМ или РУКОПИСНЫМ. "
                "Внимательно разбери почерк и транскрибируй ВЕСЬ текст дословно, строку за строкой, "
                "сохраняя порядок и переносы строк. Не описывай изображение и не добавляй комментарии. "
                "Выведи только сам текст. Если текста нет — напиши: (текст не найден).",
                max_tokens=2000, temperature=0.0,
            )
        except Exception as e:
            log.warning("ocr error: %r", e)
            try:
                await query.edit_message_text(f"❌ OCR не сработал: {e}")
            except Exception:
                pass
            return
        ocr_text = (ocr_text or "").strip()
        notes = _load_notes()
        new_id = _next_note_id(notes)
        notes.append({
            "id": new_id,
            "text": ocr_text or "(текст не распознан)",
            "photo_file_id": file_id,
            "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "tags": [],
            "pinned": False,
            "source": "photo_ocr",
        })
        _save_notes(notes)
        await query.edit_message_text(
            f"📝 Заметка #{new_id} создана из распознанного текста:\n\n{(ocr_text or '(пусто)')[:600]}"
        )
        return
    if action == "vision":
        try:
            await query.edit_message_text("\U0001f441 Анализирую фото…")
        except Exception:
            pass
        try:
            description = await _vision_describe(context, file_id, caption)
        except Exception as e:
            log.warning("vision error: %r", e)
            try:
                await query.edit_message_text(f"\u274c Vision не сработал: {e}")
            except Exception:
                pass
            return
        # State для последующей кнопки "Сохранить с описанием"
        context.user_data["photo_vision_pending"] = {
            "file_id": file_id,
            "description": description,
            "ts": time.time(),
        }
        save_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("\U0001f4dd Сохранить с описанием", callback_data="ph:savevision"),
        ]])
        body = description[:3500]
        try:
            await query.edit_message_text(
                f"\U0001f441 <b>Vision:</b>\n\n{body}",
                parse_mode="HTML",
                reply_markup=save_kb,
            )
        except BadRequest as e:
            # Если HTML escape сломался на спецсимволах в описании — отправим без parse_mode
            log.warning("vision edit_message_text failed: %r", e)
            try:
                await query.edit_message_text(
                    f"\U0001f441 Vision:\n\n{body}",
                    reply_markup=save_kb,
                )
            except Exception:
                pass
        return

    if action == "edit":
        # Stability AI: 1 кредит остался, 3 кредита/картинка → заглушка
        await query.edit_message_text(
            "\u2702\ufe0f Stability AI: на балансе 1 кредит, минимум 3 для генерации.\n"
            "Пополни на platform.stability.ai → потом /pe с подписью."
        )
        return


async def on_photo_savevision_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка после Vision — сохранить описание как заметку с фото."""
    query = update.callback_query
    await query.answer()
    pending = context.user_data.get("photo_vision_pending")
    if not pending or time.time() - pending.get("ts", 0) > PHOTO_TTL:
        context.user_data.pop("photo_vision_pending", None)
        try:
            await query.edit_message_text("\u274c Описание устарело (>10 мин).")
        except Exception:
            pass
        return
    notes = _load_notes()
    new_id = _next_note_id(notes)
    note = {
        "id": new_id,
        "text": pending["description"][:3000],
        "photo_file_id": pending["file_id"],
        "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "tags": ["vision"],
        "pinned": False,
        "source": "photo_vision",
    }
    notes.append(note)
    _save_notes(notes)
    context.user_data.pop("photo_vision_pending", None)
    try:
        await query.edit_message_text(f"\U0001f4dd Заметка #{new_id} сохранена с Vision-описанием")
    except Exception:
        pass


def setup(app: Application, group: int = 0) -> None:
    """Меню по фото во всех чатах (бот персональный, доступ через middleware)."""
    app.add_handler(
        MessageHandler(filters.PHOTO, on_photo),
        group=-1,
    )
    app.add_handler(
        CallbackQueryHandler(on_photo_callback, pattern=r"^ph:(note|vision|edit|cancel|ocr)$"),
        group=-1,
    )
    app.add_handler(
        CallbackQueryHandler(on_photo_savevision_cb, pattern=r"^ph:savevision$"),
        group=-1,
    )
