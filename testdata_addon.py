"""
testdata_addon.py — /testdata: генерация тестовых данных через AI (Groq).

/testdata
Поле: email

/testdata
Поле: пароль
Контекст: регистрация
Ограничения: минимум 8 символов, нужна цифра и спецсимвол
"""
from __future__ import annotations

import re
import logging
import asyncio

from telegram import Update
from telegram.ext import ContextTypes, CommandHandler
from groq import AsyncGroq

log = logging.getLogger(__name__)

_GROQ_KEY_PATH = "/root/telegram_bot/Data/groq_key.txt"

KNOWN_TYPES = {
    "email": "email",
    "phone": "phone", "телефон": "phone", "номер телефона": "phone",
    "password": "password", "пароль": "password",
    "name": "name", "имя": "name", "фамилия": "name", "ф.и.о": "name",
    "age": "age", "возраст": "age",
    "login": "login", "логин": "login", "username": "login",
}

_SYSTEM_PROMPT = """\
Ты генератор тестовых данных. Отвечай СТРОГО по шаблону, без вступлений и пояснений.

Шаблон ответа (используй именно эти заголовки):
Валидные данные:
- пример1
- пример2
- пример3

Невалидные данные:
- пример1
- пример2
- пример3
- пример4

Граничные данные:
- пример1
- пример2

Особые случаи:
- пример1
- пример2
- пример3

Правила:
- Давай конкретные примеры, не описания
- Не смешивай валидные и невалидные
- Если ограничений нет — используй разумную базовую модель поля
- Не придумывай бизнес-правила как факт
- Отвечай только по-русски, но примеры данных — на нужном языке (например email на латинице)
"""

_ERR_NOFIELD = (
    "Ошибка: не удалось определить поле для генерации тестовых данных.\n\n"
    "Ожидаемый формат:\n"
    "<code>Поле: email</code>\n"
    "или\n"
    "<code>Поле: пароль\nКонтекст: регистрация\nОграничения: минимум 8 символов</code>"
)


def _parse_input(text: str) -> dict | None:
    """Возвращает dict с ключами field, field_type, context, constraints или None."""
    result = {}

    # Поле
    m = re.search(r"(?:Поле|Field)\s*:\s*(.+)", text, re.IGNORECASE)
    if not m:
        return None
    result["field"] = m.group(1).strip()

    # Тип поля — определяем автоматически
    field_lower = result["field"].lower()
    result["field_type"] = KNOWN_TYPES.get(field_lower, "generic string")

    # Контекст
    m = re.search(r"(?:Контекст|Context)\s*:\s*(.+)", text, re.IGNORECASE)
    result["context"] = m.group(1).strip() if m else ""

    # Ограничения
    m = re.search(r"(?:Ограничения|Constraints)\s*:\s*(.+)", text, re.IGNORECASE)
    result["constraints"] = m.group(1).strip() if m else ""

    return result


def _build_prompt(data: dict) -> str:
    parts = [f"Поле: {data['field']} (тип: {data['field_type']})"]
    if data["context"]:
        parts.append(f"Контекст: {data['context']}")
    if data["constraints"]:
        parts.append(f"Ограничения: {data['constraints']}")
    parts.append("\nСгенерируй тестовые данные по шаблону.")
    return "\n".join(parts)


async def cmd_testdata(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    body = re.sub(r"^/testdata\S*\s*", "", text, count=1).strip()

    if not body:
        await update.message.reply_text(
            "Использование:\n"
            "<code>/testdata\nПоле: email</code>\n\n"
            "или\n\n"
            "<code>/testdata\nПоле: пароль\nКонтекст: регистрация\nОграничения: минимум 8 символов</code>",
            parse_mode="HTML"
        )
        return

    parsed = _parse_input(body)
    if parsed is None:
        await update.message.reply_text(_ERR_NOFIELD, parse_mode="HTML")
        return

    msg = await update.message.reply_text("⏳ Генерирую тестовые данные...")

    try:
        with open(_GROQ_KEY_PATH) as f:
            key = f.read().strip()
    except Exception:
        await msg.edit_text("❌ Groq ключ не найден.")
        return

    prompt = _build_prompt(parsed)
    client = AsyncGroq(api_key=key, timeout=15.0)

    try:
        resp = await asyncio.wait_for(
            client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=600,
                temperature=0.4,
            ),
            timeout=20.0,
        )
        result = resp.choices[0].message.content.strip()

        header = f"<b>Поле:</b> {parsed['field']}"
        if parsed["context"]:
            header += f"\n<b>Контекст:</b> {parsed['context']}"
        if parsed["constraints"]:
            header += f"\n<b>Ограничения:</b> {parsed['constraints']}"

        await msg.edit_text(f"{header}\n\n{result}", parse_mode="HTML")

    except Exception as e:
        log.exception("testdata error: %r", e)
        await msg.edit_text("❌ Ошибка генерации, попробуй ещё раз.")


def register(app) -> None:
    app.add_handler(CommandHandler("testdata", cmd_testdata))
