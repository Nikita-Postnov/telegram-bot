"""
ask_addon.py — команда /ask для анализа любого сообщения через AI.

Использование:
  /ask вопрос                        — прямой вопрос
  /ask вопрос (reply на сообщение)   — вопрос про конкретное сообщение
  reply на сообщение с текстом /ask вопрос — то же самое
"""
from __future__ import annotations
from net_utils import groq_call

import logging
import os
import tempfile
from pathlib import Path
from typing import Optional

from telegram import Update, Message
from utils import safe_edit, safe_send
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

log = logging.getLogger("ask_addon")

_ALLOWED_PATH  = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
_GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")
_OPENAI_KEY_PATH = Path("/root/telegram_bot/Data/openai_key.txt")


def _allowed(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed = context.bot_data.get("gpt_allowed_user_id")
    if allowed is None:
        try:
            allowed = int(_ALLOWED_PATH.read_text(encoding="utf-8").strip())
            context.bot_data["gpt_allowed_user_id"] = allowed
        except Exception:
            return True
    return int(user_id) == int(allowed)


def _read_key(path: Path) -> Optional[str]:
    try:
        v = path.read_text(encoding="utf-8").strip()
        return v if v else None
    except FileNotFoundError:
        return None


# ── Транскрипция голосового ───────────────────────────────────────────────────

async def _transcribe_voice(file_id: str, context: ContextTypes.DEFAULT_TYPE) -> Optional[str]:
    key = _read_key(_GROQ_KEY_PATH)
    if not key:
        return None
    try:
        from groq import AsyncGroq
        tg_file = await context.bot.get_file(file_id)
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            tmp_path = tmp.name
        await tg_file.download_to_drive(tmp_path)
        client = AsyncGroq(api_key=key, timeout=45.0)
        with open(tmp_path, "rb") as f:
            response = await groq_call(client.audio.transcriptions.create, 
                file=(os.path.basename(tmp_path), f),
                model="whisper-large-v3",
                language="ru",
                response_format="text",
            )
        os.unlink(tmp_path)
        return str(response).strip() if response else None
    except Exception as e:
        log.exception("transcribe error: %r", e)
        return None


# ── Описание фото через AI ────────────────────────────────────────────────────

async def _describe_photo(file_id: str, question: str, context: ContextTypes.DEFAULT_TYPE) -> str:
    """Анализ фото через OpenRouter Vision (google/gemma-4-26b-a4b-it:free).
    Groq больше не имеет vision-моделей.
    """
    try:
        with open("/root/telegram_bot/Data/openrouter_key.txt", encoding="utf-8") as f:
            or_key = f.read().strip()
    except Exception:
        or_key = ""
    if not or_key:
        return "❌ Нет ключа OpenRouter для анализа фото."
    try:
        import base64
        import httpx
        tg_file = await context.bot.get_file(file_id)
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            tmp_path = tmp.name
        await tg_file.download_to_drive(tmp_path)
        with open(tmp_path, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode()
        os.unlink(tmp_path)
        prompt = question if question else "Что изображено на фото? Опиши кратко на русском."
        proxy = None
        try:
            from proxy_config import PROXY_URL as proxy
        except Exception:
            proxy = None
        body = {
            "model": "google/gemma-4-26b-a4b-it:free",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                ],
            }],
            "max_tokens": 600,
        }
        _kw = {"timeout": 60}
        if proxy:
            _kw["proxy"] = proxy
        async with httpx.AsyncClient(**_kw) as cli:
            r = await cli.post("https://openrouter.ai/api/v1/chat/completions",
                               json=body,
                               headers={"Authorization": "Bearer " + or_key,
                                        "Content-Type": "application/json"})
        if r.status_code != 200:
            return f"❌ Ошибка анализа фото: {r.status_code}"
        data = r.json()
        return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        log.exception("describe_photo error: %r", e)
        return f"❌ Ошибка анализа фото: {e}"


# ── Основной AI-запрос ────────────────────────────────────────────────────────

async def _ask_ai(prompt: str) -> str:
    groq_key   = _read_key(_GROQ_KEY_PATH)
    openai_key = _read_key(_OPENAI_KEY_PATH)
    try:
        if groq_key:
            from groq import AsyncGroq
            client   = AsyncGroq(api_key=groq_key, timeout=45.0)
            response = await groq_call(client.chat.completions.create, 
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": "Ты умный помощник. Отвечай кратко и по делу на русском языке."},
                    {"role": "user",   "content": prompt},
                ],
                max_tokens=800,
                temperature=0.5,
            )
        elif openai_key:
            from openai import AsyncOpenAI
            client   = AsyncOpenAI(api_key=openai_key)
            response = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": "Ты умный помощник. Отвечай кратко и по делу."},
                    {"role": "user",   "content": prompt},
                ],
                max_tokens=800,
            )
        else:
            return "❌ Нет API ключа."
        return response.choices[0].message.content.strip()
    except Exception as e:
        log.exception("ask_ai error: %r", e)
        return f"❌ Ошибка AI: {e}"


# ── Извлечение контента из сообщения ─────────────────────────────────────────

async def _extract_message_content(msg: Message, context: ContextTypes.DEFAULT_TYPE) -> tuple[str, str]:
    """Возвращает (тип, контент) сообщения."""
    if msg.text:
        return "text", msg.text

    if msg.voice:
        text = await _transcribe_voice(msg.voice.file_id, context)
        return "voice", text or "[не удалось распознать голосовое]"

    if msg.photo:
        # Берём фото наилучшего качества
        return "photo", msg.photo[-1].file_id

    if msg.caption:
        return "text", msg.caption

    return "unknown", ""


# ── Хендлер /ask ──────────────────────────────────────────────────────────────

async def cmd_ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ask [вопрос] — задать вопрос про сообщение (reply) или напрямую."""
    user = update.effective_user
    if user is None or not _allowed(user.id, context):
        return

    question = " ".join(context.args or []).strip()
    reply    = update.message.reply_to_message

    # Случай 1: /ask без reply и без вопроса
    if not reply and not question:
        await safe_send(update.message, 
            "Использование:\n"
            "• /ask вопрос — прямой вопрос\n"
            "• Reply на сообщение + /ask вопрос — спросить про сообщение\n"
            "• Reply на фото + /ask что на фото? — анализ фото\n"
            "• Reply на голосовое + /ask — транскрипция + ответ"
        )
        return

    msg = await safe_send(update.message, "⏳ Думаю...")

    try:
        # Случай 2: /ask без reply — прямой вопрос
        if not reply:
            answer = await _ask_ai(question)
            await safe_edit(msg, answer)
            return

        # Случай 3: reply на сообщение
        content_type, content = await _extract_message_content(reply, context)

        if content_type == "photo":
            # Анализ фото
            await safe_edit(msg, "🖼 Анализирую фото...")
            answer = await _describe_photo(content, question, context)
            await safe_edit(msg, answer)
            return

        if content_type == "voice":
            # Транскрипция + вопрос
            if question:
                prompt = f"Текст голосового сообщения:\n{content}\n\nВопрос: {question}"
            else:
                prompt = f"Транскрипция голосового:\n{content}\n\nКратко объясни о чём речь."
            await safe_edit(msg, f"🎤 Распознано: {content}\n\n⏳ Отвечаю...")
            answer = await _ask_ai(prompt)
            await safe_edit(msg, f"🎤 *Распознано:* {content}\n\n💬 {answer}", parse_mode="Markdown")
            return

        if content_type == "text" and content:
            if question:
                prompt = f"Сообщение:\n{content}\n\nВопрос: {question}"
            else:
                prompt = f"Кратко объясни или резюмируй это сообщение:\n{content}"
            answer = await _ask_ai(prompt)
            await safe_edit(msg, answer)
            return

        if question and not content:
            await safe_edit(msg, "⏳ Отвечаю...")
            answer = await _ask_ai(question)
            await safe_edit(msg, answer)
            return

        await safe_edit(msg, 
            "❌ Не могу обработать этот тип сообщения.\n"
            "Использование: /ask <вопрос> или ответом на текст/голосовое сообщение."
        )

    except Exception as e:
        log.exception("cmd_ask error: %r", e)
        await safe_edit(msg, f"❌ Ошибка: {e}")


# ── Регистрация ───────────────────────────────────────────────────────────────

def setup(app: Application) -> None:
    # /ask removed — функционал перенесён в /gpt
    log.info("ask_addon | /ask disabled, use /gpt instead")
