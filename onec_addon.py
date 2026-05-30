"""
onec_addon.py — /1c: универсальный помощник по 1С:Предприятие (BSL, запросы, СКД).
Уровень ответов — начинающий (как в Яндекс.Практикуме).

/1c как создать справочник Клиенты с реквизитом Телефон
/1c объясни этот код: Сообщить("Привет")
/1c напиши запрос по регистру Продажи с группировкой по номенклатуре
"""
from __future__ import annotations
from net_utils import groq_call
import re
import html
import logging
import asyncio
from telegram import Update
from telegram.ext import ContextTypes, CommandHandler
from groq import AsyncGroq

log = logging.getLogger(__name__)
_GROQ_KEY_PATH = "/root/telegram_bot/Data/groq_key.txt"

_SYSTEM_PROMPT = """\
Ты — наставник по 1С:Предприятие 8.3 для НАЧИНАЮЩИХ (уровень курса Яндекс.Практикум).
Помогаешь со всем: код на встроенном языке (BSL), объяснение готового кода,
язык запросов, СКД (система компоновки данных), работа в Конфигураторе.

Правила:
- Объясняй простым языком, как новичку. Раскрывай термины при первом упоминании.
- Код давай на русском встроенном языке 1С (Процедура/Функция/КонецПроцедуры, Запрос, и т.д.).
- ВЕСЬ код (BSL, запросы) ОБЯЗАТЕЛЬНО оборачивай в тройные кавычки ``` ``` отдельным блоком.
- Никогда не вставляй код просто текстом в строку — только в блоке ``` ```.
- Если просят написать код — давай рабочий пример + кратко поясни ключевые строки.
- Если просят объяснить код — разбери построчно, что делает каждая важная строка.
- Если про запрос/СКД — покажи текст запроса и поясни конструкции (ВЫБРАТЬ, ИЗ, СГРУППИРОВАТЬ ПО и т.д.).
- Если про Конфигуратор — опиши шаги через визуальные инструменты (новичок предпочитает не лезть в код руками).
- Не выдумывай несуществующие методы платформы. Если не уверен — честно скажи.
- Отвечай по-русски, кратко и по делу, без лишней воды.
"""

_ERR_EMPTY = (
    "Использование:\n"
    "<code>/1c как создать справочник Клиенты с реквизитом Телефон</code>\n"
    "<code>/1c объясни код: Сообщить(\"Привет\")</code>\n"
    "<code>/1c запрос по регистру Продажи с группировкой по номенклатуре</code>"
)


async def cmd_1c(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    body = re.sub(r"^/1c\S*\s*", "", text, count=1).strip()
    # Если пусто, но есть реплай — берём текст из него
    if not body and update.message.reply_to_message:
        body = (update.message.reply_to_message.text or "").strip()
    if not body or len(body) < 3:
        await update.message.reply_text(_ERR_EMPTY, parse_mode="HTML")
        return
    msg = await update.message.reply_text("⏳ Думаю над 1С...")
    try:
        with open(_GROQ_KEY_PATH) as f:
            key = f.read().strip()
    except Exception:
        await msg.edit_text("❌ Groq ключ не найден.")
        return
    client = AsyncGroq(api_key=key, timeout=25.0)
    try:
        resp = await asyncio.wait_for(
            groq_call(client.chat.completions.create,
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": body},
                ],
                max_tokens=1400,
                temperature=0.3,
            ),
            timeout=35.0,
        )
        result = resp.choices[0].message.content.strip()
        # Конвертируем markdown-блоки кода в HTML <pre>, остальное экранируем
        out = _md_to_html(result)
        header = "🟡 <b>1С:Предприятие</b>\n\n"
        footer = "\n\n<i>⚠️ AI может ошибаться — сверяй код с платформой/учебником.</i>"
        max_body = 4000 - len(header) - len(footer)
        if len(out) > max_body:
            out = out[:max_body - 15] + "\n…(обрезано)"
        full = header + out + footer
        await msg.edit_text(full, parse_mode="HTML")
    except Exception as e:
        log.exception("1c error: %r", e)
        await msg.edit_text("❌ Ошибка генерации, попробуй ещё раз.")


def _md_to_html(text: str) -> str:
    """Преобразует ```блоки``` в <pre>, экранируя HTML-спецсимволы."""
    parts = text.split("```")
    out = []
    for i, part in enumerate(parts):
        if i % 2 == 1:
            # внутри блока кода — убираем язык в первой строке если есть
            lines = part.split("\n")
            if lines and lines[0].strip().lower() in ("bsl", "1c", "1с", "sql", ""):
                lines = lines[1:]
            code = html.escape("\n".join(lines).strip("\n"))
            out.append(f"<pre>{code}</pre>")
        else:
            out.append(html.escape(part))
    return "".join(out)


def register(app) -> None:
    app.add_handler(CommandHandler("1c", cmd_1c))
