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


_KIND_META = {
    "note": ("\U0001F4DD", "Заметка"),
    "todo": ("\u2705", "Задача"),
    "reminder": ("\U0001F514", "Напоминание"),
    "check": ("\U0001F4CB", "Чек-лист"),
    "checklist": ("\U0001F4CB", "Чек-лист"),
}

# prompt'ы для inline-AI: токен -> текст вопроса
_GPT_PENDING = {}


def _build_search_results(query, user_id):
    """Единый поиск по всем сущностям через FTS5-индекс."""
    out = []
    try:
        from smart_search_addon import _fts5_search
        rows = _fts5_search(query, user_id, limit=20) or []
    except Exception as e:
        log.warning("inline fts5 failed: %r", e)
        rows = []
    for r in rows[:10]:
        kind = str(r.get("kind") or "")
        emoji, label = _KIND_META.get(kind, ("\u2022", kind or "Запись"))
        text = str(r.get("text") or "").strip()
        if not text:
            continue
        first = text.split("\n", 1)[0][:80]
        snippet = text[:60].replace("\n", " ")
        out.append(InlineQueryResultArticle(
            id=str(uuid.uuid4()),
            title="%s %s" % (emoji, first),
            description="%s · %s" % (label, snippet),
            input_message_content=InputTextMessageContent(text[:3900])))
    return out


def _groq_key_inline():
    with open("/root/telegram_bot/Data/groq_key.txt", encoding="utf-8") as f:
        return f.read().strip()


def _extract_ai_text(resp):
    try:
        return (resp.choices[0].message.content or "").strip()
    except Exception:
        pass
    try:
        return (resp["choices"][0]["message"]["content"] or "").strip()
    except Exception:
        return ""


async def _inline_gpt_answer(prompt: str) -> str:
    from groq import AsyncGroq
    from net_utils import groq_call
    client = AsyncGroq(api_key=_groq_key_inline(), timeout=45.0)
    resp = await groq_call(
        client.chat.completions.create,
        model="llama-3.3-70b-versatile",
        messages=[
            {"role": "system", "content": "Ты — полезный AI-ассистент. "
                                          "Отвечай кратко и по делу на русском, без Markdown."},
            {"role": "user", "content": prompt},
        ],
        max_tokens=1500,
        temperature=0.6,
    )
    return _extract_ai_text(resp)


async def on_chosen_inline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Дописывает ответ AI в уже отправленное inline-сообщение."""
    ch = getattr(update, "chosen_inline_result", None)
    if ch is None:
        return
    rid = ch.result_id or ""
    if not rid.startswith("gpt:"):
        return
    try:
        if not is_allowed(ch.from_user.id, context.bot_data):
            return
    except Exception:
        return
    prompt = _GPT_PENDING.pop(rid[4:], None)
    # inline_message_id приходит только если у результата была клавиатура
    if not prompt or not ch.inline_message_id:
        return
    try:
        answer = await _inline_gpt_answer(prompt)
    except Exception as e:
        log.warning("inline gpt failed: %r", e)
        answer = ""
    body = answer or "\u274c AI недоступен"
    text = "\U0001F916 %s\n\n%s" % (prompt, body)
    try:
        await context.bot.edit_message_text(
            inline_message_id=ch.inline_message_id,
            text=text[:4000],
            reply_markup=None)
    except Exception as e:
        log.warning("inline gpt edit failed: %r", e)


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
        results.append(InlineQueryResultArticle(
            id=str(uuid.uuid4()), title="\U0001F916 AI — введи 'gpt вопрос'",
            description="Ответ подтянется в сообщение",
            input_message_content=InputTextMessageContent("@npostnov_notesbot gpt ")))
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
    elif q_lower.startswith(("gpt ", "гпт ", "ai ", "аи ")):
        from telegram import InlineKeyboardMarkup, InlineKeyboardButton
        prompt = query.split(maxsplit=1)[1].strip()
        if prompt:
            token = uuid.uuid4().hex[:16]
            if len(_GPT_PENDING) > 200:
                _GPT_PENDING.clear()
            _GPT_PENDING[token] = prompt
            results = [InlineQueryResultArticle(
                id="gpt:" + token,
                title="\U0001F916 Спросить AI",
                description=prompt[:80],
                input_message_content=InputTextMessageContent(
                    "\U0001F916 %s\n\n…" % prompt[:900]),
                # клавиатура обязательна: без неё Telegram не даёт
                # inline_message_id и ответ некуда будет вписать
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Думаю…", url="https://t.me/NPostnov_bot")]]))]
    else:
        results = _build_search_results(query, user_id)
        if len(results) < 5:
            notes = _search_notes(query, user_id=user_id)
            results += _build_note_results(notes)
    if not results:
        results.append(InlineQueryResultArticle(
            id=str(uuid.uuid4()), title=f"Ничего не найдено: {query}",
            description="Попробуй другой запрос",
            input_message_content=InputTextMessageContent(f"Поиск: {query} — ничего не найдено")))
    await update.inline_query.answer(results, cache_time=10)


def setup(app: Application):
    app.add_handler(InlineQueryHandler(on_inline_query))
    from telegram.ext import ChosenInlineResultHandler
    app.add_handler(ChosenInlineResultHandler(on_chosen_inline))
    log.info("inline_addon | registered: inline mode")
