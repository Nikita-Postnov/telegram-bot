"""
onec_addon.py — /1c: универсальный помощник по 1С:Предприятие (BSL, запросы, СКД).
Уровень ответов — начинающий (как в Яндекс.Практикуме).
Кнопка «🔰 Объясни проще» переспрашивает AI максимально простым языком.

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
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from utils import safe_edit
from telegram.ext import ContextTypes, CommandHandler, CallbackQueryHandler
from groq import AsyncGroq

log = logging.getLogger(__name__)
_GROQ_KEY_PATH = "/root/telegram_bot/Data/groq_key.txt"

_BASE_RULES = """\
Помогаешь со всем: код на встроенном языке (BSL), объяснение готового кода,
язык запросов, СКД (система компоновки данных), работа в Конфигураторе.

Правила:
- Код давай на русском встроенном языке 1С (Процедура/Функция/КонецПроцедуры, Запрос, и т.д.).
- ВЕСЬ код (BSL, запросы) ОБЯЗАТЕЛЬНО оборачивай в тройные кавычки ``` ``` отдельным блоком.
- Никогда не вставляй код просто текстом в строку — только в блоке ``` ```.
- Если просят написать код — давай рабочий пример + кратко поясни ключевые строки.
- Если про Конфигуратор — опиши шаги через визуальные инструменты.
- Не выдумывай несуществующие методы платформы. Если не уверен — честно скажи.
- Отвечай по-русски.
- Контекст ученика (учитывай, ЕСЛИ релевантно; не выводи списком без надобности): курс Яндекс.Практикум, тренировочная конфигурация «ГрумингСалон» (Номенклатура, СтатьиЗатрат, регистры остатков и затрат, ПоступлениеУслуг, учёт по СрокГодности/FEFO).
- Грабли СКД (применяй при вопросах по СКД/запросам): итоги по вычисляемым полям в группировках — через ВЫЧИСЛИТЬВЫРАЖЕНИЕ; ПРЕДСТАВЛЕНИЕ() ломает порядок строк в ОБЪЕДИНИТЬ; активный, но пустой отбор молча отсекает все строки; левый флажок на строке параметра управляет его применением; перебор результата запроса — Выбрать().Следующий(), а не ПолучитьПоследнее().
"""

_SYSTEM_PROMPT = (
    "Ты — наставник по 1С:Предприятие 8.3 для НАЧИНАЮЩИХ (уровень курса Яндекс.Практикум).\n"
    + _BASE_RULES +
    "- Объясняй простым языком, раскрывай термины при первом упоминании.\n"
    "- Отвечай кратко и по делу, без лишней воды."
)

_SIMPLE_PROMPT = (
    "Ты — наставник по 1С:Предприятие 8.3. Объясни МАКСИМАЛЬНО ПРОСТО, "
    "как будто рассказываешь человеку, который вообще не программист.\n"
    + _BASE_RULES +
    "- Используй бытовые аналогии из жизни (полка, ящик, тетрадь, список покупок и т.п.).\n"
    "- Избегай терминов; если термин неизбежен — сразу объясни его одним простым предложением.\n"
    "- Пиши короткими предложениями. Главное — чтобы было понятно с нуля."
)

_ERR_EMPTY = (
    "Использование:\n"
    "<code>/1c как создать справочник Клиенты с реквизитом Телефон</code>\n"
    "<code>/1c объясни код: Сообщить(\"Привет\")</code>\n"
    "<code>/1c запрос по регистру Продажи с группировкой по номенклатуре</code>"
)

_SIMPLE_KB = InlineKeyboardMarkup([[
    InlineKeyboardButton("🔰 Объясни проще", callback_data="1c_simple"),
]])


def _md_to_html(text: str) -> str:
    """Преобразует ```блоки``` в <pre>, экранируя HTML-спецсимволы."""
    parts = text.split("```")
    out = []
    for i, part in enumerate(parts):
        if i % 2 == 1:
            lines = part.split("\n")
            if lines and lines[0].strip().lower() in ("bsl", "1c", "1с", "sql", ""):
                lines = lines[1:]
            code = html.escape("\n".join(lines).strip("\n"))
            out.append(f"<pre>{code}</pre>")
        else:
            out.append(html.escape(part))
    return "".join(out)


async def _ask_1c(body: str, simple: bool = False) -> str:
    """Запрос к Groq. Возвращает готовый HTML или текст ошибки."""
    try:
        with open(_GROQ_KEY_PATH) as f:
            key = f.read().strip()
    except Exception:
        return "❌ Groq ключ не найден."
    client = AsyncGroq(api_key=key, timeout=25.0)
    prompt = _SIMPLE_PROMPT if simple else _SYSTEM_PROMPT
    resp = await asyncio.wait_for(
        groq_call(client.chat.completions.create,
            model="llama-3.3-70b-versatile",
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": body},
            ],
            max_tokens=1400,
            temperature=0.3,
        ),
        timeout=35.0,
    )
    result = resp.choices[0].message.content.strip()
    out = _md_to_html(result)
    header = ("🟡 <b>1С:Предприятие</b> (просто)\n\n" if simple
              else "🟡 <b>1С:Предприятие</b>\n\n")
    footer = "\n\n<i>⚠️ AI может ошибаться — сверяй код с платформой/учебником.</i>"
    max_body = 4000 - len(header) - len(footer)
    if len(out) > max_body:
        out = out[:max_body - 15] + "\n…(обрезано)"
    return header + out + footer


async def cmd_1c(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    body = re.sub(r"^/1c\S*\s*", "", text, count=1).strip()
    if not body and update.message.reply_to_message:
        body = (update.message.reply_to_message.text or "").strip()
    if not body or len(body) < 3:
        await update.message.reply_text(_ERR_EMPTY, parse_mode="HTML")
        return
    msg = await update.message.reply_text("⏳ Думаю над 1С...")
    try:
        full = await _ask_1c(body, simple=False)
        await safe_edit(msg, full, parse_mode="HTML", reply_markup=_SIMPLE_KB)
        # Запоминаем исходный вопрос для кнопки «проще»
        context.bot_data[f"1cq:{msg.message_id}"] = body
    except Exception as e:
        log.exception("1c error: %r", e)
        await safe_edit(msg, "❌ Ошибка генерации, попробуй ещё раз.")


async def cb_1c_simple(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    body = context.bot_data.get(f"1cq:{query.message.message_id}")
    if not body:
        await query.answer("Исходный вопрос устарел, задай /1c заново.", show_alert=True)
        return
    try:
        full = await _ask_1c(body, simple=True)
        # убираем кнопку, чтобы не плодить уровни
        await query.edit_message_text(full, parse_mode="HTML")
        context.bot_data.pop(f"1cq:{query.message.message_id}", None)
    except Exception as e:
        log.exception("1c simple error: %r", e)
        await query.answer("Ошибка, попробуй ещё раз.", show_alert=True)


def register(app) -> None:
    app.add_handler(CommandHandler("1c", cmd_1c))
    app.add_handler(CallbackQueryHandler(cb_1c_simple, pattern=r"^1c_simple$"), group=-1)
