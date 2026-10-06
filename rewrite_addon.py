import asyncio
from telegram import Update
from utils import safe_edit, ai_html, h
from telegram.ext import ContextTypes, CommandHandler
from groq import AsyncGroq
from net_utils import groq_call

async def _get_groq_key():
    try:
        with open("/root/telegram_bot/Data/groq_key.txt") as f:
            return f.read().strip()
    except Exception:
        return None

STYLES = {
    "формально": "Перепиши текст в формальном деловом стиле. Верни только переписанный текст, без пояснений.",
    "кратко":    "Перепиши текст максимально кратко, сохранив суть. Верни только переписанный текст, без пояснений.",
    "просто":    "Перепиши текст простым понятным языком, как будто объясняешь другу. Верни только переписанный текст, без пояснений.",
}

async def _rewrite_style(client, text, name, prompt):
    for attempt in range(2):
        try:
            resp = await asyncio.wait_for(
                groq_call(client.chat.completions.create, 
                    model="openai/gpt-oss-120b",
                    messages=[
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": text}
                    ],
                    max_tokens=500,
                    temperature=0.7,
                ),
                timeout=20.0
            )
            return name, resp.choices[0].message.content.strip()
        except Exception:
            if attempt == 1:
                return name, "❌ ошибка (таймаут)"
            await asyncio.sleep(1)

async def cmd_rewrite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = " ".join(context.args) if context.args else ""
    if not text and update.message.reply_to_message:
        text = (update.message.reply_to_message.text or "").strip()

    if not text:
        await update.message.reply_text(
            "Использование: /rewrite текст\n"
            "или ответь на сообщение командой /rewrite"
        )
        return

    key = await _get_groq_key()
    if not key:
        await update.message.reply_text("❌ Groq ключ не найден")
        return

    msg = await update.message.reply_text("✍️ Переписываю...")
    client = AsyncGroq(api_key=key, timeout=15.0)

    tasks = [_rewrite_style(client, text, name, prompt) for name, prompt in STYLES.items()]
    results = await asyncio.gather(*tasks)

    lines = [f"<b>{h(name.capitalize())}:</b>\n{ai_html(result)}" for name, result in results]
    await safe_edit(msg, "\n\n".join(lines), parse_mode="HTML")

def register(app):
    app.add_handler(CommandHandler("rewrite", cmd_rewrite))
