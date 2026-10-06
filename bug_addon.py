"""
bug_addon.py — /bug: оформление баг-репорта через AI (Groq).

/bug
При пустом пароле кнопка входа активна

/bug
Контекст: форма логина
Шаги: открыть страницу, ввести email, оставить пароль пустым
Факт: кнопка Войти активна
Ожидание: кнопка должна быть неактивна
"""
from __future__ import annotations
from net_utils import groq_call

import re
import logging
import asyncio

from telegram import Update
from utils import safe_edit, safe_send, ai_html
from telegram.ext import ContextTypes, CommandHandler
from groq import AsyncGroq

log = logging.getLogger(__name__)

_GROQ_KEY_PATH = "/root/telegram_bot/Data/groq_key.txt"

_SYSTEM_PROMPT = """\
Ты помогаешь оформить баг-репорт. Отвечай СТРОГО по шаблону ниже, без вступлений.

Шаблон (используй именно эти заголовки, каждый с новой строки):
Summary:
<одна строка: объект + условие + ошибка>

Environment:
<окружение или "Не указано">

Preconditions:
<предусловия или "Не указано">

Steps to reproduce:
1. <шаг>
2. <шаг>
...

Actual result:
<что происходит>

Expected result:
<что должно происходить>

Severity:
<если указано явно — используй; иначе "Не указано">

Priority:
<если указано явно — используй; иначе "Не указано">

Правила:
- Не придумывай факты, которых нет во входных данных
- Если данных недостаточно — пиши "Не указано"
- Summary: кратко, конкретно, одна строка
- Actual и Expected не путай местами
- Отвечай только по-русски
"""

_ERR_TOOSHORT = (
    "Ошибка: недостаточно данных для оформления баг-репорта.\n"
    "Добавьте хотя бы краткое описание проблемы или шаги воспроизведения."
)


async def cmd_bug(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    body = re.sub(r"^/bug\S*\s*", "", text, count=1).strip()

    if not body or len(body) < 10:
        await safe_send(update.message, _ERR_TOOSHORT)
        return

    msg = await safe_send(update.message, "⏳ Оформляю баг-репорт...")

    try:
        with open(_GROQ_KEY_PATH) as f:
            key = f.read().strip()
    except Exception:
        await safe_edit(msg, "❌ Groq ключ не найден.")
        return

    client = AsyncGroq(api_key=key, timeout=15.0)

    try:
        resp = await asyncio.wait_for(
            groq_call(client.chat.completions.create, 
                model="openai/gpt-oss-120b",
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": body},
                ],
                max_tokens=700,
                temperature=0.2,
            ),
            timeout=20.0,
        )
        result = resp.choices[0].message.content.strip()
        await safe_edit(msg, f"🐛 <b>Bug Report</b>\n\n{ai_html(result)}", parse_mode="HTML")

    except Exception as e:
        log.exception("bug error: %r", e)
        await safe_edit(msg, "❌ Ошибка генерации, попробуй ещё раз.")


def register(app) -> None:
    app.add_handler(CommandHandler("bug", cmd_bug))
