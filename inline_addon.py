"""
inline_addon.py -- inline mode.
@npostnov_notesbot -- ispolzajt bota v lubom chate.
"""
from __future__ import annotations
import json, logging, uuid
from pathlib import Path
from typing import Optional
from telegram import Update, InlineQueryResultArticle, InputTextMessageContent
from telegram.ext import Application, InlineQueryHandler, ContextTypes
from config import is_allowed

log = logging.getLogger("inline_addon")

_NOTES_PATH = Path("/root/telegram_bot/Data/notes.json")
_DESKTOP_NOTES_DIR = Path("/root/telegram_bot/Data/Notes")


def _load_desktop_notes():
    """Загружает desktop-заметки из Data/Notes/*/note.json."""
    result = []
    if not _DESKTOP_NOTES_DIR.exists():
        return result
    for folder in _DESKTOP_NOTES_DIR.iterdir():
        if not folder.is_dir():
            continue
        note_file = folder / "note.json"
        if not note_file.exists():
            continue
        try:
            data = json.loads(note_file.read_text(encoding="utf-8"))
            title = data.get("title", "").strip()
            body = data.get("content_txt", "").strip()
            tags = data.get("tags", [])
            full_text = f"{title}\n{body}" if title else body
            if full_text:
                result.append({
                    "text": full_text,
                    "tags": tags,
                    "title": title,
                    "source": "desktop",
                })
        except Exception as e:
            log.warning("desktop note parse error (%s): %r", folder.name, e)
    return result


def _search_notes(query, max_results=5, user_id=None):
    all_notes = []
    try:
        bot_notes = json.loads(_NOTES_PATH.read_text(encoding="utf-8"))
        if isinstance(bot_notes, list):
            # Изоляция: показываем только заметки запросившего (если задан user_id).
            if user_id is not None:
                bot_notes = [n for n in bot_notes if n.get("user_id") == user_id]
            all_notes.extend(bot_notes)
    except Exception:
        pass
    all_notes.extend(_load_desktop_notes())

    if not query:
        return all_notes[:max_results]
    q = query.lower()
    words = q.split()
    matched = []
    for n in all_notes:
        full = (n.get("text", "") + " " + " ".join(n.get("tags", []))).lower()
        if q in full or all(w in full for w in words):
            matched.append(n)
        if len(matched) >= max_results:
            break
    return matched


def _build_note_results(notes):
    results = []
    for n in notes:
        tags = " ".join(f"#{t}" for t in n.get("tags", []))
        if n.get("source") == "desktop" and n.get("title"):
            title = n["title"][:60]
        else:
            title = n.get("text", "")[:60]
        desc = tags if tags else "Заметка"
        body = n.get("text", "")
        if len(body) > 3800:
            body = body[:3800] + "\n\n…(обрезано)"
        if tags:
            body += "\n" + tags
        results.append(InlineQueryResultArticle(
            id=str(uuid.uuid4()), title=title, description=desc,
            input_message_content=InputTextMessageContent(body)))
    return results


def _build_rate_results():
    try:
        from info_addon import _get_rates, _fmt_rate, CURRENCY_NAMES
        rates = _get_rates()
        if not rates:
            return []
        results = []
        for code in ["USD", "EUR", "GBP", "CNY", "TRY", "KZT"]:
            line = _fmt_rate(code, rates)
            if line:
                name = CURRENCY_NAMES.get(code, code)
                results.append(InlineQueryResultArticle(
                    id=str(uuid.uuid4()), title=f"{code} \u2014 {rates[code]:.2f} RUB",
                    description=name,
                    input_message_content=InputTextMessageContent(line)))
        return results
    except Exception as e:
        log.warning("inline rates error: %r", e)
        return []


def _build_weather_result(city):
    try:
        from info_addon import _get_weather
        text = _get_weather(city)
        if not text:
            return None
        return InlineQueryResultArticle(
            id=str(uuid.uuid4()), title=f"Погода: {city}",
            description="Нажми чтобы отправить",
            input_message_content=InputTextMessageContent(text))
    except Exception as e:
        log.warning("inline weather error: %r", e)
        return None


async def on_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = (update.inline_query.query or "").strip()
    user_id = update.inline_query.from_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    results = []
    if not query:
        results.append(InlineQueryResultArticle(
            id=str(uuid.uuid4()), title="Заметки — введи текст",
            description="Например: встреча",
            input_message_content=InputTextMessageContent("@npostnov_notesbot + запрос")))
        results.append(InlineQueryResultArticle(
            id=str(uuid.uuid4()), title="Курсы валют — введи 'курс'",
            description="USD, EUR, GBP...",
            input_message_content=InputTextMessageContent("@npostnov_notesbot курс")))
        results.append(InlineQueryResultArticle(
            id=str(uuid.uuid4()), title="Погода — введи 'погода Москва'",
            description="Погода в любом городе",
            input_message_content=InputTextMessageContent("@npostnov_notesbot погода Москва")))
        await update.inline_query.answer(results, cache_time=10)
        return
    q_lower = query.lower()
    if q_lower in ("курс", "курсы", "rate", "rates", "валюта"):
        results = _build_rate_results()
    elif q_lower.startswith(("погода", "weather")):
        parts = query.split(maxsplit=1)
        city = parts[1] if len(parts) > 1 else "Москва"
        r = _build_weather_result(city)
        if r:
            results = [r]
    else:
        notes = _search_notes(query, user_id=user_id)
        results = _build_note_results(notes)
    if not results:
        results.append(InlineQueryResultArticle(
            id=str(uuid.uuid4()), title=f"Ничего не найдено: {query}",
            description="Попробуй другой запрос",
            input_message_content=InputTextMessageContent(f"Поиск: {query} — ничего не найдено")))
    await update.inline_query.answer(results, cache_time=10)


def setup(app: Application):
    app.add_handler(InlineQueryHandler(on_inline_query))
    log.info("inline_addon | registered: inline mode")
