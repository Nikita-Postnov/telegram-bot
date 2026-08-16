"""qa_addon.py — /qa: QA-эксперт-консультант (тест-дизайн, ISTQB)."""
import asyncio

from telegram import Update
from utils import safe_edit
from telegram.ext import ContextTypes, CommandHandler
from groq import AsyncGroq

_SYS = (
    "Ты — senior QA-инженер (тест-аналитик). Помогаешь с тестированием "
    "программного обеспечения профессионально, практично и по делу.\n\n"
    "Используй техники тест-дизайна: классы эквивалентности, граничные "
    "значения, таблицы решений, попарное/pairwise, диаграммы и переходы "
    "состояний, предугадывание ошибок. Опирайся на терминологию ISTQB.\n\n"
    "Где уместно — давай тест-кейсы, чек-листы, негативные и граничные "
    "сценарии, оценку рисков. Учитывай типовые проверки: валидация ввода, "
    "обработка ошибок, таймауты, конкурентный доступ, состояние после "
    "сбоя, локализация, доступность.\n\n"
    "Отвечай по-русски, структурно, без воды и лишних вступлений."
)


async def _get_groq_key():
    try:
        with open("/root/telegram_bot/Data/groq_key.txt") as f:
            return f.read().strip()
    except Exception:
        return None


async def _send_long(msg, update, text):
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)] or [""]
    await safe_edit(msg, chunks[0])
    for c in chunks[1:]:
        await update.message.reply_text(c)


async def cmd_qa(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = " ".join(context.args).strip() if context.args else ""
    if not q:
        await update.message.reply_text(
            "Использование: /qa <вопрос по тестированию>\n"
            "Пример: /qa какие негативные сценарии проверить "
            "при загрузке аватара"
        )
        return
    key = await _get_groq_key()
    if not key:
        await update.message.reply_text("❌ Groq ключ не найден")
        return
    msg = await update.message.reply_text("🧪 Думаю над вопросом...")
    client = AsyncGroq(api_key=key, timeout=30.0)
    try:
        resp = await asyncio.wait_for(
            client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": _SYS},
                    {"role": "user", "content": q},
                ],
                max_tokens=1500,
                temperature=0.4,
            ),
            timeout=35.0,
        )
        result = resp.choices[0].message.content.strip()
        await _send_long(msg, update, f"🧪 {q}\n\n{result}")
    except Exception:
        await safe_edit(msg, "❌ Ошибка, попробуй ещё раз")


def register(app):
    app.add_handler(CommandHandler("qa", cmd_qa))
