"""tts_addon.py — голосовые ответы бота через Edge TTS."""
from __future__ import annotations
import asyncio
import logging
import os
import tempfile

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

log = logging.getLogger(__name__)

VOICE = "ru-RU-SvetlanaNeural"  # или ru-RU-DmitryNeural


async def _tts(text: str) -> str | None:
    """Генерирует MP3 из текста, возвращает путь к файлу."""
    try:
        import edge_tts
        tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
        tmp.close()
        communicate = edge_tts.Communicate(text, VOICE)
        await communicate.save(tmp.name)
        if os.path.getsize(tmp.name) < 100:
            os.unlink(tmp.name)
            return None
        return tmp.name
    except Exception as e:
        log.exception("TTS error: %r", e)
        return None


async def cmd_tts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.info("TTS called! args=%r", context.args)
    """Команда /tts текст — озвучить текст."""
    msg = update.message
    text = " ".join(context.args) if context.args else ""

    # Реплай на сообщение
    if not text and msg.reply_to_message and msg.reply_to_message.text:
        text = msg.reply_to_message.text

    if not text:
        await msg.reply_text("Использование: /tts текст\nИли реплай на сообщение.")
        return

    if len(text) > 2000:
        text = text[:2000]

    status = await msg.reply_text("🔊 Генерирую голос...")
    path = await _tts(text)
    if not path:
        await status.edit_text("❌ Не удалось озвучить.")
        return

    try:
        with open(path, "rb") as f:
            await msg.reply_voice(voice=f, caption=f"🔊 {text[:50]}...")
        await status.delete()
    except Exception as e:
        await status.edit_text(f"❌ Ошибка: {e}")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


async def cmd_voice_set(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /voice_set м|ж — сменить голос TTS."""
    global VOICE
    arg = (context.args[0] if context.args else "").lower()
    if arg in ("м", "m", "male", "дмитрий"):
        VOICE = "ru-RU-DmitryNeural"
        await update.message.reply_text("🔊 Голос: Дмитрий (мужской)")
    elif arg in ("ж", "f", "female", "светлана"):
        VOICE = "ru-RU-SvetlanaNeural"
        await update.message.reply_text("🔊 Голос: Светлана (женский)")
    else:
        current = "Светлана" if "Svetlana" in VOICE else "Дмитрий"
        await update.message.reply_text(
            f"Текущий голос: {current}\n"
            f"/voice_set м — мужской (Дмитрий)\n"
            f"/voice_set ж — женский (Светлана)"
        )


def setup(app):
    app.add_handler(CommandHandler("tts", cmd_tts))
    app.add_handler(CommandHandler("voice_set", cmd_voice_set))
