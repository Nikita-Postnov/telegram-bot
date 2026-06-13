"""tts_url_addon.py — /tts_url URL — озвучить основной текст страницы."""
from __future__ import annotations
import asyncio
import logging
import os
import re
import tempfile
import aiohttp
from telegram import Update
from utils import safe_edit
from telegram.ext import CommandHandler, ContextTypes

log = logging.getLogger(__name__)
MAX_TTS_CHARS = 15000  # ~10 мин речи


def _extract_main_text(html: str, url: str = "") -> str:
    """Извлекает основной текст через trafilatura (умный парсер) с fallback на regex."""
    # Попытка 1: trafilatura (умнее, пропускает навигацию/меню/cookies)
    try:
        import trafilatura
        extracted = trafilatura.extract(
            html, url=url,
            include_comments=False,
            include_tables=False,
            favor_precision=True,
        )
        if extracted and len(extracted) > 100:
            return extracted.strip()
    except Exception as e:
        log.warning("trafilatura failed: %r", e)
    # Fallback: regex
    html = re.sub(r"<(script|style|nav|footer|aside|header|form|noscript)[^>]*>.*?</\1>",
                  " ", html, flags=re.S | re.I)
    html = re.sub(r"<!--.*?-->", " ", html, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", html)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


async def _fetch_url(url: str) -> str | None:
    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; TTSBot/1.0)"}
        async with aiohttp.ClientSession(headers=headers) as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    log.warning("fetch %s status=%s", url, resp.status)
                    return None
                return await resp.text(errors="ignore")
    except Exception as e:
        log.warning("fetch error: %r", e)
        return None


async def cmd_tts_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/tts_url <URL> — озвучить основной текст страницы."""
    msg = update.message
    url = " ".join(context.args).strip() if context.args else ""
    if not url and msg.reply_to_message and msg.reply_to_message.text:
        # Берём URL из реплая если есть
        m = re.search(r"https?://\S+", msg.reply_to_message.text)
        if m:
            url = m.group(0)
    if not url or not url.startswith(("http://", "https://")):
        await msg.reply_text("Использование: /tts_url https://example.com\nИли реплай на сообщение с ссылкой.")
        return

    status = await msg.reply_text("⏳ Загружаю страницу...")
    html = await _fetch_url(url)
    if not html:
        await safe_edit(status, "❌ Не удалось загрузить страницу.")
        return

    text = _extract_main_text(html, url)
    if len(text) < 100:
        await safe_edit(status, "❌ Не удалось извлечь текст со страницы.")
        return

    # Берём только первые MAX_TTS_CHARS символов
    truncated = len(text) > MAX_TTS_CHARS
    text_for_tts = text[:MAX_TTS_CHARS]

    await safe_edit(status, f"🔊 Озвучиваю ({len(text_for_tts)} симв.)...")

    # Используем _tts из существующего tts_addon
    from tts_addon import _tts
    path = await _tts(text_for_tts)
    if not path:
        await safe_edit(status, "❌ Не удалось озвучить.")
        return

    try:
        caption = f"🔊 {url[:80]}"
        if truncated:
            caption += f"\n(обрезано до {MAX_TTS_CHARS} симв из {len(text)})"
        with open(path, "rb") as f:
            await msg.reply_voice(voice=f, caption=caption)
        await status.delete()
    except Exception as e:
        await safe_edit(status, f"❌ Ошибка: {e}")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def setup(app):
    app.add_handler(CommandHandler("tts_url", cmd_tts_url))
