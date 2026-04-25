"""extras_addon.py — /read, /youtube, /debate, /paper."""
from __future__ import annotations
import asyncio
import logging
import os
import re
import tempfile
import aiohttp
from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

log = logging.getLogger(__name__)
CHUNK_SIZE = 5000  # для /read
MAX_CHUNKS = 5


async def _fetch_url(url: str) -> str | None:
    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; TTSBot/1.0)"}
        async with aiohttp.ClientSession(headers=headers) as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=25)) as resp:
                if resp.status != 200:
                    return None
                return await resp.text(errors="ignore")
    except Exception as e:
        log.warning("fetch error: %r", e)
        return None


def _extract_text(html: str, url: str = "") -> str:
    try:
        import trafilatura
        extracted = trafilatura.extract(
            html, url=url, include_comments=False,
            include_tables=False, favor_precision=True,
        )
        if extracted and len(extracted) > 100:
            return extracted.strip()
    except Exception as e:
        log.warning("trafilatura failed: %r", e)
    html = re.sub(r"<(script|style|nav|footer|aside|header|form|noscript)[^>]*>.*?</\1>",
                  " ", html, flags=re.S | re.I)
    html = re.sub(r"<!--.*?-->", " ", html, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", html)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _split_into_chunks(text: str, max_size: int = CHUNK_SIZE) -> list[str]:
    """Разбивает текст по границам предложений, чтобы chunk был <= max_size."""
    chunks = []
    current = ""
    # Разбиваем по предложениям (. ! ? или \n\n)
    sentences = re.split(r'(?<=[.!?])\s+|\n\n+', text)
    for sent in sentences:
        if not sent.strip():
            continue
        if len(current) + len(sent) + 1 <= max_size:
            current += (" " if current else "") + sent
        else:
            if current:
                chunks.append(current)
            # Если предложение длиннее max_size — режем принудительно
            if len(sent) > max_size:
                for i in range(0, len(sent), max_size):
                    chunks.append(sent[i:i+max_size])
                current = ""
            else:
                current = sent
    if current:
        chunks.append(current)
    return chunks


# ═══ /read ═══════════════════════════════════════════════
async def cmd_read(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/read URL — озвучить всю статью частями."""
    msg = update.message
    url = " ".join(context.args).strip() if context.args else ""
    if not url and msg.reply_to_message and msg.reply_to_message.text:
        m = re.search(r"https?://\S+", msg.reply_to_message.text)
        if m:
            url = m.group(0)
    if not url or not url.startswith(("http://", "https://")):
        await msg.reply_text("Использование: /read https://example.com")
        return

    status = await msg.reply_text("⏳ Загружаю страницу...")
    html = await _fetch_url(url)
    if not html:
        await status.edit_text("❌ Не удалось загрузить.")
        return
    text = _extract_text(html, url)
    if len(text) < 100:
        await status.edit_text("❌ Текст не найден.")
        return

    chunks = _split_into_chunks(text)[:MAX_CHUNKS]
    total_chunks = min(len(_split_into_chunks(text)), MAX_CHUNKS)
    await status.edit_text(f"🔊 Озвучиваю {total_chunks} частей (~{len(text)} симв)...")

    from tts_addon import _tts
    for i, chunk in enumerate(chunks, 1):
        path = await _tts(chunk)
        if not path:
            await msg.reply_text(f"❌ Ошибка на части {i}")
            continue
        try:
            with open(path, "rb") as f:
                await msg.reply_voice(
                    voice=f,
                    caption=f"🔊 Часть {i}/{total_chunks} — {url[:60]}"
                )
        except Exception as e:
            log.exception("read part %d error: %r", i, e)
        finally:
            try: os.unlink(path)
            except OSError: pass
    try: await status.delete()
    except Exception: pass


# ═══ /youtube ═══════════════════════════════════════════════
async def cmd_youtube(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/youtube URL — транскрипция + резюме."""
    msg = update.message
    url = " ".join(context.args).strip() if context.args else ""
    if not url and msg.reply_to_message and msg.reply_to_message.text:
        m = re.search(r"https?://\S+", msg.reply_to_message.text)
        if m:
            url = m.group(0)
    m_id = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([\w-]{11})", url)
    if not m_id:
        await msg.reply_text("Использование: /youtube https://youtube.com/watch?v=...")
        return
    video_id = m_id.group(1)

    status = await msg.reply_text("⏳ Загружаю транскрипцию...")
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        transcript = None
        for lang in ["ru", "en"]:
            try:
                transcript = YouTubeTranscriptApi.get_transcript(video_id, languages=[lang])
                break
            except Exception:
                continue
        if not transcript:
            await status.edit_text("❌ Нет субтитров для этого видео.")
            return
        full_text = " ".join(item["text"] for item in transcript)
    except ImportError:
        await status.edit_text("❌ youtube-transcript-api не установлен.")
        return
    except Exception as e:
        await status.edit_text(f"❌ Ошибка: {e}")
        return

    await status.edit_text(f"⚡ Делаю резюме ({len(full_text)} симв)...")
    try:
        from gpt_addon import _ask
        prompt = f"Сделай краткое резюме видео (3-5 ключевых мыслей, на русском):\n\n{full_text[:8000]}"
        summary = await _ask(update.effective_user.id, prompt, context, keep_history=False)
        await status.edit_text(f"🎬 <b>Резюме видео</b>\n{url}\n\n{summary}", parse_mode="HTML", disable_web_page_preview=True)
    except Exception as e:
        await status.edit_text(f"❌ AI: {e}")


# ═══ /debate ═══════════════════════════════════════════════
async def cmd_debate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/debate тема — за и против."""
    msg = update.message
    topic = " ".join(context.args).strip() if context.args else ""
    if not topic:
        await msg.reply_text("Использование: /debate удалённая работа vs офис")
        return
    status = await msg.reply_text("⚖️ Формирую дебаты...")
    try:
        from gpt_addon import _ask
        prompt = (
            f"Проведи структурированные дебаты по теме: «{topic}».\n\n"
            "Формат:\n"
            "🟢 ЗА (3-4 сильных аргумента)\n"
            "🔴 ПРОТИВ (3-4 сильных аргумента)\n"
            "⚖️ ВЫВОД (1-2 предложения нейтрально)\n\n"
            "Каждый аргумент — 1-2 предложения. Язык русский, без воды."
        )
        answer = await _ask(update.effective_user.id, prompt, context, keep_history=False)
        await status.edit_text(f"⚖️ <b>Дебаты:</b> {topic}\n\n{answer}", parse_mode="HTML")
    except Exception as e:
        await status.edit_text(f"❌ {e}")


# ═══ /paper ═══════════════════════════════════════════════
async def cmd_paper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/paper URL — резюме научной статьи."""
    msg = update.message
    url = " ".join(context.args).strip() if context.args else ""
    if not url and msg.reply_to_message and msg.reply_to_message.text:
        m = re.search(r"https?://\S+", msg.reply_to_message.text)
        if m:
            url = m.group(0)
    if not url or not url.startswith(("http://", "https://")):
        await msg.reply_text("Использование: /paper https://arxiv.org/abs/...")
        return
    status = await msg.reply_text("⏳ Загружаю статью...")
    html = await _fetch_url(url)
    if not html:
        await status.edit_text("❌ Не удалось загрузить.")
        return
    text = _extract_text(html, url)
    if len(text) < 200:
        await status.edit_text("❌ Текст не найден.")
        return

    await status.edit_text(f"⚡ Анализирую статью ({len(text)} симв)...")
    try:
        from gpt_addon import _ask
        prompt = (
            f"Проанализируй научную статью и дай структурированное резюме на русском:\n\n"
            "📋 ПРОБЛЕМА (что исследуется)\n"
            "🔬 МЕТОД (как исследуют)\n"
            "📊 КЛЮЧЕВЫЕ РЕЗУЛЬТАТЫ (3-5 пунктов)\n"
            "💡 ВЫВОДЫ (практическое значение)\n"
            "⚠️ ОГРАНИЧЕНИЯ (если видны)\n\n"
            f"Текст статьи:\n{text[:10000]}"
        )
        summary = await _ask(update.effective_user.id, prompt, context, keep_history=False)
        await status.edit_text(f"📄 <b>Резюме статьи</b>\n{url}\n\n{summary}", parse_mode="HTML", disable_web_page_preview=True)
    except Exception as e:
        await status.edit_text(f"❌ AI: {e}")


def setup(app):
    app.add_handler(CommandHandler("read", cmd_read))
    app.add_handler(CommandHandler("youtube", cmd_youtube))
    app.add_handler(CommandHandler("debate", cmd_debate))
    app.add_handler(CommandHandler("paper", cmd_paper))
