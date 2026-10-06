import asyncio
from telegram import Update
from utils import safe_edit, safe_send, ai_html, h
from telegram.ext import ContextTypes, CommandHandler
from groq import AsyncGroq

async def _get_groq_key():
    try:
        with open("/root/telegram_bot/Data/groq_key.txt") as f:
            return f.read().strip()
    except Exception:
        return None

async def cmd_idea(update: Update, context: ContextTypes.DEFAULT_TYPE):
    topic = " ".join(context.args).strip() if context.args else ""
    if not topic:
        await safe_send(update.message, "Использование: /idea тема\nПример: /idea подарок другу на день рождения")
        return

    key = await _get_groq_key()
    if not key:
        await safe_send(update.message, "❌ Groq ключ не найден")
        return

    msg = await safe_send(update.message, "💡 Генерирую идеи...")
    client = AsyncGroq(api_key=key, timeout=15.0)

    try:
        resp = await asyncio.wait_for(
            client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Ты генератор идей. Дай ровно 5 конкретных, практичных и разнообразных идей по теме. "
                            "Формат: нумерованный список, каждая идея — одно-два предложения. "
                            "Отвечай только по-русски, без вступлений и пояснений."
                        )
                    },
                    {"role": "user", "content": topic}
                ],
                max_tokens=600,
                temperature=0.9,
            ),
            timeout=18.0
        )
        result = resp.choices[0].message.content.strip()
        await safe_edit(msg, f"💡 <b>{h(topic)}</b>\n\n{ai_html(result)}", parse_mode="HTML")
    except Exception:
        await safe_edit(msg, "❌ Ошибка генерации, попробуй ещё раз")

def register(app):
    app.add_handler(CommandHandler("idea", cmd_idea))
