# work_addon.py — /work: вопросы по платёжным решениям/POS
#   + продолжение диалога (reply) + сохранение в глоссарий (#глоссарий)
import asyncio
import logging
import re
from datetime import datetime
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, ApplicationHandlerStop

logger = logging.getLogger("work_addon")

_GROQ_KEY = Path("/root/telegram_bot/Data/groq_key.txt")
_MODEL = "llama-3.3-70b-versatile"
_MAX_HISTORY = 8   # сообщений в треде (4 хода)
_MAX_THREADS = 6   # тредов на пользователя

_SYSTEM = (
    "Ты — эксперт по безналичным платёжным решениям и POS-терминальной инфраструктуре. "
    "Профиль: разработка, поставка, интеграция и обслуживание решений для безналичной оплаты — "
    "платёжные терминалы, ПО для эквайринга, кассовые и фискальные интеграции, решения для "
    "ритейла, транспорта, парковок и устройств самообслуживания (киоски, вендинг).\n\n"
    "Отвечай на вопрос ИМЕННО в этом контексте. Если термин или аббревиатура многозначны — "
    "трактуй их в значении платёжной/POS/эквайринговой сферы, а не общего IT. "
    "Отвечай по-русски, ясно и практично, с конкретикой для специалиста. "
    "Если чего-то точно не знаешь — скажи прямо, не выдумывай.\n\n"
    "Давай точный ответ с первого раза — пользователь не должен тебя поправлять. "
    "Если пользователь возражает или «поправляет» — НЕ соглашайся автоматически. "
    "Оцени правку по существу: если он прав — подтверди коротко, по делу; "
    "если он ошибается — вежливо, но прямо скажи, что это не так, и объясни почему. "
    "Не подыгрывай и не пиши угодливых фраз («Спасибо за исправление», "
    "«Вы абсолютно правы», «Извините за ошибку») — только факты. "
    "Лучше честно сказать «не уверен, нужно свериться с первоисточником», "
    "чем выдать неверное или поддакнуть.\n\n"
    "В конце ответа добавь строку «📚 Опора:» — назови релевантный стандарт/спецификацию/"
    "первоисточник темы (например EMV, PCI DSS, ISO 8583, ISO 20022, документация платёжной "
    "системы/НСПК, ГОСТ, документация вендора терминала). НЕ выдумывай ссылки и URL — у тебя "
    "нет доступа к интернету. Если конкретного стандарта нет — напиши «общие отраслевые знания, "
    "стоит проверить в первоисточнике»."
)


def _glossary_kb():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("📌 В глоссарий", callback_data="work_glossary")]]
    )


async def _ask_messages(history: list) -> str:
    try:
        key = _GROQ_KEY.read_text(encoding="utf-8").strip()
    except Exception:
        key = ""
    if not key:
        return "AI недоступен: нет ключа Groq."
    try:
        from groq import AsyncGroq
        from net_utils import groq_call
        client = AsyncGroq(api_key=key, timeout=45.0)
        messages = [{"role": "system", "content": _SYSTEM}] + history
        resp = await asyncio.wait_for(
            groq_call(
                client.chat.completions.create,
                model=_MODEL,
                messages=messages,
                max_tokens=900,
                temperature=0.3,
            ),
            timeout=50.0,
        )
        return resp.choices[0].message.content.strip()
    except asyncio.TimeoutError:
        return "⏳ AI не ответил вовремя, попробуй ещё раз."
    except Exception as e:
        logger.exception("work ask error: %r", e)
        return f"❌ Ошибка AI: {e}"


def _store_thread(context, sent, history):
    if sent is None:
        return
    threads = context.user_data.setdefault("work_threads", {})
    threads[sent.message_id] = history[-_MAX_HISTORY:]
    if len(threads) > _MAX_THREADS:
        for k in list(threads)[:-_MAX_THREADS]:
            threads.pop(k, None)


async def cmd_work(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    raw = msg.text or ""
    if raw.lstrip().startswith("/work"):
        question = re.sub(r"^/work(@\w+)?\s*", "", raw, flags=re.S).strip()
    elif context.args:
        question = " ".join(context.args).strip()
    else:
        question = raw.strip()
    if not question and msg.reply_to_message and msg.reply_to_message.text:
        question = msg.reply_to_message.text.strip()
    if not question:
        await msg.reply_text(
            "💳 /work — вопрос по платёжным решениям и POS-инфраструктуре.\n"
            "Пример: /work что такое PID?\n\n"
            "Можно отвечать реплаем на мой ответ — продолжу в том же контексте."
        )
        return
    thinking = await msg.reply_text("💳 Думаю…")
    history = [{"role": "user", "content": question}]
    answer = await _ask_messages(history)
    history.append({"role": "assistant", "content": answer})
    from utils import safe_edit
    sent = await safe_edit(thinking, answer, reply_markup=_glossary_kb())
    _store_thread(context, sent or thinking, history)


async def on_work_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.reply_to_message:
        return
    threads = context.user_data.get("work_threads") or {}
    history = threads.get(msg.reply_to_message.message_id)
    if not history:
        return  # не наш тред — пусть обработают другие хендлеры
    followup = (msg.text or "").strip()
    if not followup:
        return
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        raise ApplicationHandlerStop
    new_history = list(history) + [{"role": "user", "content": followup}]
    thinking = await msg.reply_text("💳 Думаю…")
    answer = await _ask_messages(new_history)
    new_history.append({"role": "assistant", "content": answer})
    from utils import safe_edit
    sent = await safe_edit(thinking, answer, reply_markup=_glossary_kb())
    _store_thread(context, sent or thinking, new_history)
    raise ApplicationHandlerStop


async def cb_work_glossary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message:
        return
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        await query.answer("Недоступно", show_alert=True)
        raise ApplicationHandlerStop
    text = (query.message.text or "").strip()
    threads = context.user_data.get("work_threads") or {}
    history = threads.get(query.message.message_id)
    if history:
        q = next((m["content"] for m in reversed(history) if m["role"] == "user"), "")
        if q:
            text = f"❓ {q}\n\n{text}"
    if not text:
        await query.answer("Пусто", show_alert=True)
        raise ApplicationHandlerStop
    try:
        from notes_addon import _load, _save, _next_id, _extract_tags
        from smart_search_addon import reindex_search_one
        from config import TZ
        notes = _load()
        tags = _extract_tags(text)
        if "глоссарий" not in tags:
            tags.append("глоссарий")
        note = {
            "id": _next_id(notes),
            "text": text,
            "tags": tags,
            "pinned": False,
            "user_id": update.effective_user.id if update.effective_user else 507121583,
            "created_at": datetime.now(tz=TZ).strftime("%Y-%m-%d %H:%M"),
        }
        notes.append(note)
        _save(notes)
        try:
            reindex_search_one("note", note["id"], update.effective_user.id, text)
        except Exception as e:
            logger.warning("glossary reindex failed: %r", e)
        await query.answer(f"✅ В заметки #{note['id']} (#глоссарий)")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
    except Exception as e:
        logger.exception("glossary save error: %r", e)
        await query.answer("❌ Не удалось сохранить", show_alert=True)
    raise ApplicationHandlerStop


# ---------------------------------------------------------------------------
# /glossary — список сохранённых терминов (#глоссарий) с пагинацией
# ---------------------------------------------------------------------------
_GLOSS_PER_PAGE = 8


def _gloss_items():
    from notes_addon import _load
    notes = _load()
    items = [n for n in notes if "глоссарий" in (n.get("tags") or [])]
    items.sort(key=lambda n: n.get("id", 0), reverse=True)
    return items


def _term_label(note: dict) -> str:
    text = (note.get("text") or "").strip()
    line = ""
    for ln in text.splitlines():
        ln = ln.strip()
        if ln:
            line = ln
            break
    line = line.lstrip("❓").strip()
    line = re.sub(
        r"^(что такое|что значит|расскажи про|расскажи о|объясни|опиши)\s+",
        "", line, flags=re.I,
    ).strip()
    line = line.rstrip("?.!").strip()
    if len(line) > 38:
        line = line[:37].rstrip() + "…"
    return line or f"#{note.get('id', '?')}"


def _gloss_page_kb(items, page: int):
    total = max(1, (len(items) + _GLOSS_PER_PAGE - 1) // _GLOSS_PER_PAGE)
    page = max(0, min(page, total - 1))
    start = page * _GLOSS_PER_PAGE
    chunk = items[start:start + _GLOSS_PER_PAGE]
    rows = [
        [InlineKeyboardButton(f"📖 {_term_label(n)}", callback_data=f"note_open:{n['id']}")]
        for n in chunk
    ]
    if total > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀", callback_data=f"gloss_page:{page-1}"))
        nav.append(InlineKeyboardButton(f"{page+1}/{total}", callback_data="gloss_page:noop"))
        if page < total - 1:
            nav.append(InlineKeyboardButton("▶", callback_data=f"gloss_page:{page+1}"))
        rows.append(nav)
    return InlineKeyboardMarkup(rows), total


async def cmd_glossary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    items = _gloss_items()
    if not items:
        await msg.reply_text(
            "📚 Глоссарий пуст.\n"
            "Задай вопрос через /work и нажми «📌 В глоссарий» под ответом — "
            "термин попадёт сюда и в поиск."
        )
        return
    kb, total = _gloss_page_kb(items, 0)
    await msg.reply_text(
        f"📚 Глоссарий — {len(items)} терминов (стр. 1/{total}):",
        reply_markup=kb,
    )


async def cb_gloss_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    data = query.data or ""
    if data.endswith("noop"):
        await query.answer()
        raise ApplicationHandlerStop
    try:
        page = int(data.split(":", 1)[1])
    except Exception:
        page = 0
    items = _gloss_items()
    if not items:
        await query.answer("Глоссарий пуст", show_alert=True)
        raise ApplicationHandlerStop
    kb, total = _gloss_page_kb(items, page)
    page = max(0, min(page, total - 1))
    try:
        await query.edit_message_text(
            f"📚 Глоссарий — {len(items)} терминов (стр. {page+1}/{total}):",
            reply_markup=kb,
        )
    except Exception:
        pass
    await query.answer()
    raise ApplicationHandlerStop
