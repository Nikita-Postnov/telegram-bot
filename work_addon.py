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
