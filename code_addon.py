"""/code — генерация и проверка кода через AI."""
from __future__ import annotations
import logging
from telegram import Update
from utils import safe_edit
from telegram.ext import CommandHandler, ContextTypes

log = logging.getLogger(__name__)

_SYSTEM = """Ты senior-разработчик. Отвечай кратко и по делу.
Если просят сгенерировать код — давай готовый рабочий код с комментариями.
Если просят проверить код — найди баги, предложи улучшения.
Язык ответа — русский, код — как в запросе."""


async def cmd_code(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    question = " ".join(context.args) if context.args else ""

    # Реплай на код
    reply = msg.reply_to_message
    if reply and reply.text and not question:
        question = f"Проверь этот код, найди баги и предложи улучшения:\n\n{reply.text}"
    elif reply and reply.text and question:
        question = f"Код:\n{reply.text}\n\nЗадача: {question}"

    if not question:
        await msg.reply_text(
            "Использование:\n"
            "/code напиши функцию сортировки на Python\n"
            "/code (реплай на код) — проверка и улучшение\n"
            "/code (реплай на код) добавь обработку ошибок"
        )
        return

    status = await msg.reply_text("⚡ Генерирую...")
    try:
        from gpt_addon import _ask
        answer = await _ask(update.effective_user.id, _SYSTEM + "\n\n" + question, context)
        # Split long messages
        if len(answer) > 4000:
            parts = [answer[i:i+4000] for i in range(0, len(answer), 4000)]
            await safe_edit(status, parts[0])
            for part in parts[1:]:
                await msg.reply_text(part)
        else:
            await safe_edit(status, answer)
    except Exception as e:
        await safe_edit(status, f"❌ Ошибка: {e}")


def setup(app):
    app.add_handler(CommandHandler("code", cmd_code))
