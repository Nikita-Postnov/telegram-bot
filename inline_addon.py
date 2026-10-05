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
    if user_id is not None and int(user_id) == 507121583:
        all_notes.extend(_load_desktop_notes())   # заметки с компьютера — владельца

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
        model="openai/gpt-oss-120b",
        messages=[
            {"role": "system", "content": "Ты — полезный AI-ассистент. "
                                          "Отвечай кратко и по делу на русском, без Markdown."},
            {"role": "user", "content": prompt},
        ],
        max_tokens=1500,
        temperature=0.6,
    )
    return _extract_ai_text(resp)


# тексты будущих заметок: токен -> текст
_NOTE_PENDING = {}


def _add_note_sync(text, user_id):
    """Создаёт заметку тем же способом, что и /note."""
    from datetime import datetime
    import notes_addon
    notes = notes_addon._load()
    try:
        tags = notes_addon._extract_tags(text)
    except Exception:
        tags = []
    try:
        created = datetime.now(tz=notes_addon.TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        created = datetime.now().strftime("%Y-%m-%d %H:%M")
    note = {
        "id": notes_addon._next_id(notes),
        "text": text,
        "tags": tags,
        "pinned": False,
        "user_id": user_id,
        "created_at": created,
    }
    notes.append(note)
    notes_addon._save(notes)
    try:
        from smart_search_addon import reindex_search_one
        reindex_search_one("note", note["id"], user_id, text)
    except Exception as e:
        log.warning("inline note reindex failed: %r", e)
    return note["id"]


async def _create_note_from_inline(ch, context):
    import asyncio
    text = _NOTE_PENDING.pop((ch.result_id or "")[5:], None)
    if not text:
        return
    note_id = None
    try:
        note_id = await asyncio.to_thread(_add_note_sync, text, ch.from_user.id)
    except Exception as e:
        log.warning("inline note create failed: %r", e)
    if not ch.inline_message_id:
        return
    body = ("\u2705 Заметка #%s создана" % note_id) if note_id \
        else "\u274c Не удалось создать заметку"
    try:
        await context.bot.edit_message_text(
            inline_message_id=ch.inline_message_id,
            text="\U0001F4DD %s\n\n%s" % (text[:900], body),
            reply_markup=None)
    except Exception as e:
        log.warning("inline note edit failed: %r", e)


async def on_chosen_inline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Дописывает ответ AI в уже отправленное inline-сообщение."""
    ch = getattr(update, "chosen_inline_result", None)
    if ch is None:
        return
    rid = ch.result_id or ""
    if not (rid.startswith("gpt:") or rid.startswith("note:")):
        return
    try:
        if not is_allowed(ch.from_user.id, context.bot_data):
            return
    except Exception:
        return
    if rid.startswith("note:"):
        await _create_note_from_inline(ch, context)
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


# Единый список inline-команд: используется и в подсказках, и в справке.
_INLINE_HINTS = [
    ("\U0001F50D", "поиск", "<слово>", "Заметки, задачи, напоминания, чек-листы"),
    ("\U0001F4B1", "курсы", "курс", "USD, EUR, GBP, CNY, TRY, KZT"),
    ("\U0001F9EE", "конвертация", "курс 100 usd", "Перевод суммы в рубли"),
    ("\U0001F514", "напоминания", "нап", "Ближайшие активные"),
    ("\U0001F4DD", "заметка", "+ текст", "Создать заметку"),
    ("\u2600\ufe0f", "погода", "погода Москва", "Погода в любом городе"),
    ("\U0001F916", "AI", "gpt <вопрос>", "Ответ допишется в сообщение"),
    ("\u2753", "справка", "?", "Этот список"),
]

_CUR_ALIASES = {
    "usd": "USD", "$": "USD", "долл": "USD", "доллар": "USD", "долларов": "USD",
    "eur": "EUR", "евро": "EUR",
    "gbp": "GBP", "фунт": "GBP", "фунтов": "GBP",
    "cny": "CNY", "юань": "CNY", "юаней": "CNY",
    "try": "TRY", "лира": "TRY", "лир": "TRY",
    "kzt": "KZT", "тенге": "KZT",
}


def _hint_prefill(usage):
    """Из 'gpt <вопрос>' делает 'gpt ' — то, что подставится в поле ввода."""
    head = usage.split("<")[0].strip()
    if not head:
        return ""
    return head + " " if head not in ("?",) else head


def _build_hint_results():
    """Подсказки по inline-командам.

    К каждой прицеплена кнопка switch_inline_query_current_chat:
    тап по ней подставляет команду в поле ввода этого же чата.
    """
    from telegram import InlineKeyboardMarkup, InlineKeyboardButton
    out = []
    for emoji, name, usage, desc in _INLINE_HINTS:
        out.append(InlineQueryResultArticle(
            id=str(uuid.uuid4()),
            title="%s %s — %s" % (emoji, name, usage),
            description=desc,
            input_message_content=InputTextMessageContent(
                "%s %s\n%s" % (emoji, usage, desc)),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "\u21aa\ufe0f Подставить: %s" % usage,
                    switch_inline_query_current_chat=_hint_prefill(usage))]])))
    return out


def _parse_amount_currency(parts):
    """Из ['100','usd'] вытаскивает (100.0, 'USD'). Порядок слов не важен."""
    amount = None
    code = None
    for p in parts:
        token = p.strip().lower().rstrip(".,")
        if not token:
            continue
        try:
            amount = float(token.replace(",", "."))
            continue
        except ValueError:
            pass
        c = _CUR_ALIASES.get(token)
        if c:
            code = c
    return amount, code


def _build_convert_result(amount, code):
    try:
        from info_addon import _get_rates, CURRENCY_NAMES
        rates = _get_rates()
        if not rates or code not in rates:
            return None
        rub = amount * rates[code]
        name = CURRENCY_NAMES.get(code, code)
        text = "%g %s = %.2f RUB\n(курс %.2f \u00b7 %s)" % (
            amount, code, rub, rates[code], name)
        return InlineQueryResultArticle(
            id=str(uuid.uuid4()),
            title="%g %s = %.2f RUB" % (amount, code, rub),
            description="По курсу %.2f" % rates[code],
            input_message_content=InputTextMessageContent(text))
    except Exception as e:
        log.warning("inline convert error: %r", e)
        return None


_REM_ICONS = {
    "once": "\U0001F514", "every": "\U0001F504",
    "weekdays": "\U0001F4C5", "geo": "\U0001F4CD",
}


def _build_next_reminders(user_id, limit=10):
    """Ближайшие активные напоминания пользователя."""
    import sqlite3
    from datetime import datetime, timezone
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Moscow")
    except Exception:
        tz = timezone.utc
    now_ts = int(datetime.now(timezone.utc).timestamp())
    try:
        conn = sqlite3.connect("/root/telegram_bot/Data/reminders.db")
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, text, kind, next_run_utc_ts FROM reminders "
            "WHERE user_id=? AND enabled=1 AND next_run_utc_ts >= ? "
            "ORDER BY next_run_utc_ts ASC LIMIT ?",
            (user_id, now_ts, limit)).fetchall()
        conn.close()
    except Exception as e:
        log.warning("inline reminders error: %r", e)
        return []
    out, lines = [], []
    for r in rows:
        dt = datetime.fromtimestamp(r["next_run_utc_ts"], tz=timezone.utc).astimezone(tz)
        when = dt.strftime("%d.%m %H:%M")
        icon = _REM_ICONS.get(str(r["kind"] or ""), "\U0001F514")
        text = str(r["text"] or "").strip()
        if not text:
            continue
        line = "%s %s — %s" % (icon, when, text)
        lines.append(line)
        out.append(InlineQueryResultArticle(
            id=str(uuid.uuid4()),
            title="%s %s" % (icon, text[:60]),
            description=when,
            input_message_content=InputTextMessageContent(line[:3900])))
    if lines:
        out.insert(0, InlineQueryResultArticle(
            id=str(uuid.uuid4()),
            title="\U0001F4CB Все ближайшие (%d)" % len(lines),
            description="Отправить списком",
            input_message_content=InputTextMessageContent(
                "\U0001F514 Ближайшие напоминания:\n" + "\n".join(lines)[:3900])))
    return out


async def _safe_answer(inline_query, results):
    """Telegram даёт ~10с на ответ. Пока идёт запрос, пользователь
    дописывает текст — старый id протухает. Это норма, не ошибка."""
    from telegram.error import BadRequest
    try:
        await inline_query.answer(results, cache_time=10, is_personal=True)  # без is_personal Telegram отдаёт кеш другим
    except BadRequest as e:
        log.debug("inline answer skipped: %s", e)


async def on_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import asyncio
    query = (update.inline_query.query or "").strip()
    user_id = update.inline_query.from_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    results = []
    if not query:
        await _safe_answer(update.inline_query, _build_hint_results())
        return
    q_lower = query.lower()
    if q_lower in ("нап", "напоминания", "rem", "reminders"):
        results = await asyncio.to_thread(_build_next_reminders, user_id)
        if not results:
            results = [InlineQueryResultArticle(
                id=str(uuid.uuid4()),
                title="\U0001F514 Ближайших напоминаний нет",
                description="Всё выполнено",
                input_message_content=InputTextMessageContent(
                    "\U0001F514 Ближайших напоминаний нет"))]
    elif q_lower in ("?", "help", "помощь", "справка"):
        results = _build_hint_results()
    elif q_lower.startswith(("курс", "rate", "валют")):
        amount, code = _parse_amount_currency(query.split()[1:])
        if amount is not None and code:
            try:
                r = await asyncio.wait_for(asyncio.to_thread(
                    _build_convert_result, amount, code), timeout=6)
            except Exception:
                r = None
            results = [r] if r else []
        else:
            try:
                results = await asyncio.wait_for(
                    asyncio.to_thread(_build_rate_results), timeout=6)
            except Exception:
                results = []
    elif q_lower.startswith(("погода", "weather")):
        parts = query.split(maxsplit=1)
        city = (parts[1] if len(parts) > 1 else "Москва").strip()
        if len(city) < 3:
            results = [InlineQueryResultArticle(
                id=str(uuid.uuid4()),
                title="\u2600\ufe0f Погода — допишите город",
                description="Например: погода Ногинск",
                input_message_content=InputTextMessageContent(
                    "\u2600\ufe0f погода <город>"))]
        else:
            try:
                r = await asyncio.wait_for(
                    asyncio.to_thread(_build_weather_result, city), timeout=6)
            except Exception as e:
                log.warning("inline weather timeout: %r", e)
                r = None
            if r:
                results = [r]
    elif query.startswith("+"):
        from telegram import InlineKeyboardMarkup, InlineKeyboardButton
        note_text = query[1:].strip()
        if note_text:
            token = uuid.uuid4().hex[:16]
            if len(_NOTE_PENDING) > 200:
                _NOTE_PENDING.clear()
            _NOTE_PENDING[token] = note_text
            results = [InlineQueryResultArticle(
                id="note:" + token,
                title="\U0001F4DD Создать заметку",
                description=note_text[:80],
                input_message_content=InputTextMessageContent(
                    "\U0001F4DD %s" % note_text[:900]),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Сохраняю\u2026",
                                         url="https://t.me/NPostnov_bot")]]))]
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
    await _safe_answer(update.inline_query, results)


def setup(app: Application):
    app.add_handler(InlineQueryHandler(on_inline_query))
    from telegram.ext import ChosenInlineResultHandler
    app.add_handler(ChosenInlineResultHandler(on_chosen_inline))
    log.info("inline_addon | registered: inline mode")
