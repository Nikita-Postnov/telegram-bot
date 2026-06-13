"""
qa_checklist_addon.py — /checklist и /testcase: генерация чек-листов и тест-кейсов через AI (Groq).

/checklist
Форма авторизации с email и паролем

/testcase
Загрузка аватара пользователя (jpg/png, до 5МБ)
"""
from __future__ import annotations
from net_utils import groq_call
import re
import html
import logging
import asyncio
from telegram import Update
from utils import safe_edit
from telegram.ext import ContextTypes, CommandHandler
from groq import AsyncGroq

log = logging.getLogger(__name__)
_GROQ_KEY_PATH = "/root/telegram_bot/Data/groq_key.txt"

_CHECKLIST_PROMPT = """\
Ты — senior QA-инженер. По описанию фичи составь чек-лист тестирования.
Сгруппируй проверки по разделам с эмодзи-заголовками:
Функциональные, Негативные, Граничные значения, UI/UX, Безопасность, Производительность.
Правила:
- Каждый пункт — короткая проверяемая формулировка, начинай с "- "
- Только релевантные разделы (неприменимый — пропусти)
- Не придумывай функционал сверх описания, но учитывай типовые риски
- Без вступлений и заключений, только чек-лист
- Отвечай по-русски
"""

_TESTCASE_PROMPT = """\
Ты — senior QA-инженер. По описанию составь детальные тест-кейсы.
Для каждого кейса используй формат:
TC-<номер>: <краткое название>
Приоритет: High/Medium/Low
Предусловия: <или прочерк>
Шаги:
1. <шаг>
2. <шаг>
Ожидаемый результат: <результат>
Между кейсами — строка-разделитель.
Правила:
- 4-8 кейсов: позитивные, негативные, граничные
- Конкретные шаги, без воды
- Не придумывай факты сверх описания
- Без вступлений, только кейсы
- Отвечай по-русски
"""

_ERR_TOOSHORT = (
    "Ошибка: слишком короткое описание.\n"
    "Опишите фичу подробнее (хотя бы одно предложение)."
)


async def _run_ai(update, command, prompt, max_tokens, header):
    text = update.message.text or ""
    body = re.sub(rf"^/{command}\S*\s*", "", text, count=1).strip()
    if not body or len(body) < 8:
        await update.message.reply_text(_ERR_TOOSHORT)
        return
    msg = await update.message.reply_text("⏳ Генерирую...")
    try:
        with open(_GROQ_KEY_PATH) as f:
            key = f.read().strip()
    except Exception:
        await safe_edit(msg, "❌ Groq ключ не найден.")
        return
    client = AsyncGroq(api_key=key, timeout=20.0)
    try:
        resp = await asyncio.wait_for(
            groq_call(client.chat.completions.create,
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": body},
                ],
                max_tokens=max_tokens,
                temperature=0.3,
            ),
            timeout=30.0,
        )
        result = html.escape(resp.choices[0].message.content.strip())
        out = f"{header}\n\n{result}"
        if len(out) > 4000:
            out = out[:3990] + "\n…(обрезано)"
        await safe_edit(msg, out, parse_mode="HTML")
    except Exception as e:
        log.exception("%s error: %r", command, e)
        await safe_edit(msg, "❌ Ошибка генерации, попробуй ещё раз.")


async def cmd_checklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_ai(update, "checklist", _CHECKLIST_PROMPT, 900, "📋 <b>Чек-лист тестирования</b>")


async def cmd_testcase(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _run_ai(update, "testcase", _TESTCASE_PROMPT, 1100, "🧪 <b>Тест-кейсы</b>")


def register(app) -> None:
    app.add_handler(CommandHandler("checklist", cmd_checklist))
    app.add_handler(CommandHandler("testcase", cmd_testcase))
