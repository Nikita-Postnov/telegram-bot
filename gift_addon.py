"""gift_addon.py — /gift_idea — AI предлагает идеи подарков."""
from __future__ import annotations
import logging
from telegram import Update
from utils import safe_edit, safe_send, ai_html, h
from telegram.ext import CommandHandler, ContextTypes

log = logging.getLogger(__name__)


async def cmd_gift_idea(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/gift_idea Маша 25 лет любит йогу — 5 идей подарков через AI."""
    msg = update.message
    description = " ".join(context.args).strip() if context.args else ""
    if not description:
        await safe_send(msg, 
            "🎁 Использование:\n"
            "<code>/gift_idea Маша 25 лет</code>\n"
            "<code>/gift_idea папа 60 лет любит рыбалку</code>\n"
            "<code>/gift_idea коллега ДР, бюджет 3000</code>",
            parse_mode="HTML",
        )
        return

    status = await safe_send(msg, "🎁 Подбираю идеи подарков...")
    try:
        from gpt_addon import _ask
        prompt = (
            f"Предложи 5 идей подарка для: «{description}».\n\n"
            "Формат ответа:\n"
            "1. Название подарка (≈ цена)\n"
            "   • Почему подойдёт (1 предложение)\n"
            "   • Где купить (магазин/сайт)\n\n"
            "Идеи разных типов: практичный, эмоциональный, для хобби, "
            "оригинальный, бюджетный. Без банальностей вроде 'цветы' или 'торт'. "
            "Кратко и по делу, на русском."
        )
        answer = await _ask(update.effective_user.id, prompt, context, keep_history=False)
        await safe_edit(status, 
            f"🎁 <b>Идеи подарков:</b> {h(description)}\n\n{ai_html(answer)}",
            parse_mode="HTML",
        )
    except Exception as e:
        log.exception("gift_idea error: %r", e)
        await safe_edit(status, f"❌ Ошибка: {e}")


def setup(app):
    app.add_handler(CommandHandler("gift_idea", cmd_gift_idea))
