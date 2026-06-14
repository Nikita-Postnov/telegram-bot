# work_addon.py — /work: вопросы в контексте платёжных решений и POS-инфраструктуры
import asyncio
import logging
import re
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes, CommandHandler

logger = logging.getLogger("work_addon")

_GROQ_KEY = Path("/root/telegram_bot/Data/groq_key.txt")
_MODEL = "llama-3.3-70b-versatile"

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


async def _ask(question: str) -> str:
    try:
        key = _GROQ_KEY.read_text(encoding="utf-8").strip()
    except Exception:
        return "AI недоступен: нет ключа Groq."
    if not key:
        return "AI недоступен: пустой ключ Groq."
    try:
        from groq import AsyncGroq
        from net_utils import groq_call
        client = AsyncGroq(api_key=key, timeout=45.0)
        resp = await asyncio.wait_for(
            groq_call(
                client.chat.completions.create,
                model=_MODEL,
                messages=[
                    {"role": "system", "content": _SYSTEM},
                    {"role": "user", "content": question},
                ],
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
            "Пример: /work что такое PID?"
        )
        return
    thinking = await msg.reply_text("💳 Думаю…")
    answer = await _ask(question)
    try:
        from utils import safe_edit
        await safe_edit(thinking, answer)
    except Exception:
        await msg.reply_text(answer)
