"""extras_addon.py — /read, /youtube, /debate, /paper."""
from __future__ import annotations
import html
from pathlib import Path
import httpx
import asyncio
import logging
import os
import re
import tempfile
import aiohttp
from telegram import Update
from utils import safe_edit, safe_send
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
        await safe_send(msg, "Использование: /read https://example.com")
        return

    status = await safe_send(msg, "⏳ Загружаю страницу...")
    html = await _fetch_url(url)
    if not html:
        await safe_edit(status, "❌ Не удалось загрузить.")
        return
    text = _extract_text(html, url)
    if len(text) < 100:
        await safe_edit(status, "❌ Текст не найден.")
        return

    chunks = _split_into_chunks(text)[:MAX_CHUNKS]
    total_chunks = min(len(_split_into_chunks(text)), MAX_CHUNKS)
    await safe_edit(status, f"🔊 Озвучиваю {total_chunks} частей (~{len(text)} симв)...")

    from tts_addon import _tts
    for i, chunk in enumerate(chunks, 1):
        path = await _tts(chunk)
        if not path:
            await safe_send(msg, f"❌ Ошибка на части {i}")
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
        await safe_send(msg, "Использование: /youtube https://youtube.com/watch?v=...")
        return
    video_id = m_id.group(1)

    status = await safe_send(msg, "⏳ Загружаю транскрипцию...")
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
            await safe_edit(status, "❌ Нет субтитров для этого видео.")
            return
        full_text = " ".join(item["text"] for item in transcript)
    except ImportError:
        await safe_edit(status, "❌ youtube-transcript-api не установлен.")
        return
    except Exception as e:
        await safe_edit(status, f"❌ Ошибка: {e}")
        return

    await safe_edit(status, f"⚡ Делаю резюме ({len(full_text)} симв)...")
    try:
        from gpt_addon import _ask
        prompt = f"Сделай краткое резюме видео (3-5 ключевых мыслей, на русском):\n\n{full_text[:8000]}"
        summary = await _ask(update.effective_user.id, prompt, context, keep_history=False)
        await safe_edit(status, f"🎬 <b>Резюме видео</b>\n{url}\n\n{summary}", parse_mode="HTML", disable_web_page_preview=True)
    except Exception as e:
        await safe_edit(status, f"❌ AI: {e}")


# ═══ /debate (multi-model) ═════════════════

# Модели для multi-model дебатов через Groq. Меняй здесь, если каталог Groq поменялся.
PRO_MODEL     = "llama-3.3-70b-versatile"
CONTRA_MODEL  = "llama-3.1-8b-instant"
JUDGE_MODEL   = "qwen/qwen3-32b"
GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")


def _build_payload(model: str, prompt: str, max_tokens: int) -> dict:
    """Сборка payload + отключение reasoning_effort для reasoning-моделей."""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.7,
        "max_tokens": max_tokens,
    }
    # Reasoning-модели на Groq поддерживают reasoning_effort=none
    if any(x in model.lower() for x in ("qwen3", "qwq", "deepseek-r1", "kimi-k2")):
        payload["reasoning_effort"] = "none"
    return payload


async def _groq_chat(model: str, prompt: str, max_tokens: int = 800) -> str:
    """Прямой запрос к Groq Chat Completions с указанной моделью."""
    key = GROQ_KEY_PATH.read_text(encoding="utf-8").strip()
    async with httpx.AsyncClient(timeout=60.0) as cli:
        r = await cli.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json=_build_payload(model, prompt, max_tokens),
        )
        r.raise_for_status()
        data = r.json()
        return data["choices"][0]["message"]["content"].strip()




def _strip_think(text: str) -> str:
    """Убрать <think>...</think> блоки + незакрытые <think>... до конца текста."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    if "<think>" in text:
        # Незакрытый тег: всё что до него — финальный ответ модели
        text = text.split("<think>", 1)[0]
    return text.strip() or "(модель не выдала финальный ответ помимо thinking-блока)"


def _safe_html(text: str) -> str:
    """Подготовка ответа модели для Telegram parse_mode=HTML."""
    return html.escape(_strip_think(text))


async def cmd_debate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/debate тема — multi-model дебаты (PRO + CONTRA + JUDGE на разных моделях Groq)."""
    msg = update.message
    topic = " ".join(context.args).strip() if context.args else ""
    if not topic:
        await safe_send(msg, 
            "Использование: /debate удалённая работа vs офис\n\n"
            f"PRO: {PRO_MODEL}\n"
            f"CONTRA: {CONTRA_MODEL}\n"
            f"JUDGE: {JUDGE_MODEL}"
        )
        return

    status = await safe_send(msg, "⚖️ Запускаю PRO и CONTRA параллельно...")

    pro_prompt = (
        f"Ты — адвокат идеи. Дай 3-4 СИЛЬНЫХ аргумента ЗА: «{topic}».\n"
        "Только ЗА, без оговорок и контраргументов. Каждый аргумент — 1-2 предложения. "
        "Язык: русский. Формат: маркированный список."
    )
    contra_prompt = (
        f"Ты — критик. Дай 3-4 СИЛЬНЫХ аргумента ПРОТИВ: «{topic}».\n"
        "Только ПРОТИВ, без оговорок и согласий. Каждый аргумент — 1-2 предложения. "
        "Язык: русский. Формат: маркированный список."
    )

    try:
        pro_text, contra_text = await asyncio.gather(
            _groq_chat(PRO_MODEL, pro_prompt),
            _groq_chat(CONTRA_MODEL, contra_prompt),
        )

        await safe_edit(status, "⚖️ PRO и CONTRA готовы. Жду вердикт JUDGE...")

        judge_prompt = (
            f"Тема дебатов: «{topic}»\n\n"
            f"АРГУМЕНТЫ ЗА (от {PRO_MODEL}):\n{pro_text}\n\n"
            f"АРГУМЕНТЫ ПРОТИВ (от {CONTRA_MODEL}):\n{contra_text}\n\n"
            "Ты — нейтральный судья. Оцени, чья позиция аргументированнее, "
            "что упустили обе стороны, и дай свой вердикт в 2-3 предложениях. "
            "Язык: русский."
        )
        verdict = await _groq_chat(JUDGE_MODEL, judge_prompt, max_tokens=400)

        head          = f"⚖️ <b>Дебаты: {topic}</b>"
        pro_block     = f"🟢 <b>ЗА</b> <i>({PRO_MODEL})</i>\n{_safe_html(pro_text)}"
        contra_block  = f"🔴 <b>ПРОТИВ</b> <i>({CONTRA_MODEL})</i>\n{_safe_html(contra_text)}"
        verdict_block = f"⚖️ <b>ВЕРДИКТ</b> <i>({JUDGE_MODEL})</i>\n{_safe_html(verdict)}"
        full = f"{head}\n\n{pro_block}\n\n{contra_block}\n\n{verdict_block}"

        if len(full) <= 4000:
            await safe_edit(status, full, parse_mode="HTML")
        else:
            await safe_edit(status, head, parse_mode="HTML")
            await safe_send(msg, pro_block, parse_mode="HTML")
            await safe_send(msg, contra_block, parse_mode="HTML")
            await safe_send(msg, verdict_block, parse_mode="HTML")

    except httpx.HTTPStatusError as e:
        await safe_edit(status, 
            f"❌ Groq HTTP {e.response.status_code}: {e.response.text[:300]}"
        )
    except Exception as e:
        await safe_edit(status, f"❌ {type(e).__name__}: {e}")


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
        await safe_send(msg, "Использование: /paper https://arxiv.org/abs/...")
        return
    status = await safe_send(msg, "⏳ Загружаю статью...")
    html = await _fetch_url(url)
    if not html:
        await safe_edit(status, "❌ Не удалось загрузить.")
        return
    text = _extract_text(html, url)
    if len(text) < 200:
        await safe_edit(status, "❌ Текст не найден.")
        return

    await safe_edit(status, f"⚡ Анализирую статью ({len(text)} симв)...")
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
        await safe_edit(status, f"📄 <b>Резюме статьи</b>\n{url}\n\n{summary}", parse_mode="HTML", disable_web_page_preview=True)
    except Exception as e:
        await safe_edit(status, f"❌ AI: {e}")


def setup(app):
    app.add_handler(CommandHandler("read", cmd_read))
    app.add_handler(CommandHandler("youtube", cmd_youtube))
    app.add_handler(CommandHandler("debate", cmd_debate))
    app.add_handler(CommandHandler("paper", cmd_paper))
