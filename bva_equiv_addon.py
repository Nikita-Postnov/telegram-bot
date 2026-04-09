"""
bva_equiv_addon.py — /bva (Boundary Value Analysis) и /equiv (Equivalence Classes).

/bva
Возраст: 18..60

/equiv
Возраст: 18..60
"""
from __future__ import annotations

import re
import logging

from telegram import Update
from telegram.ext import ContextTypes, CommandHandler

log = logging.getLogger(__name__)

_ERR_FORMAT = (
    "Ошибка: не удалось распознать диапазон.\n"
    "Ожидаемый формат:\n"
    "<code>Возраст: 18..60</code>"
)

_ERR_MINMAX = "Ошибка: минимальное значение больше максимального."
_ERR_NODATA = "Ошибка: не указан диапазон.\n\nОжидаемый формат:\n<code>Возраст: 18..60</code>"


def _parse_input(text: str) -> tuple[str, int, int] | None:
    """
    Разбирает строки вида:
      Возраст: 18..60
      Поле: Возраст\nТип: integer\nДиапазон: 18..60
    Возвращает (field_name, min_val, max_val) или None.
    """
    # Ищем диапазон вида min..max
    range_match = re.search(r"(-?\d+)\s*\.\.\s*(-?\d+)", text)
    if not range_match:
        return None

    mn = int(range_match.group(1))
    mx = int(range_match.group(2))

    # Пытаемся найти имя поля
    field = "Поле"
    # Ищем "Поле: Название" или "Название: диапазон"
    field_match = re.search(r"(?:Поле|Field)\s*:\s*(.+)", text, re.IGNORECASE)
    if field_match:
        field = field_match.group(1).strip()
    else:
        # Берём первое слово перед двоеточием если там нет "Тип"/"Диапазон"
        line_match = re.match(r"^([^:\n]+?)\s*:\s*-?\d+\s*\.\.\s*-?\d+", text.strip(), re.MULTILINE)
        if line_match:
            candidate = line_match.group(1).strip()
            if candidate.lower() not in ("тип", "диапазон", "type", "range"):
                field = candidate

    return field, mn, mx


# ─── /bva ────────────────────────────────────────────────────────────────────

async def cmd_bva(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    # Убираем команду
    body = re.sub(r"^/bva\S*\s*", "", text, count=1).strip()

    if not body:
        await update.message.reply_text(
            "Использование:\n"
            "<code>/bva\nВозраст: 18..60</code>\n\n"
            "или\n\n"
            "<code>/bva\nПоле: Возраст\nТип: integer\nДиапазон: 18..60</code>",
            parse_mode="HTML"
        )
        return

    parsed = _parse_input(body)
    if parsed is None:
        await update.message.reply_text(_ERR_FORMAT, parse_mode="HTML")
        return

    field, mn, mx = parsed
    if mn > mx:
        await update.message.reply_text(_ERR_MINMAX)
        return

    values = [mn - 1, mn, mn + 1, mx - 1, mx, mx + 1]
    # Если диапазон маленький — убираем дубли и сортируем
    values = sorted(set(values))

    lines = [f"<b>Поле:</b> {field}", f"<b>Тип:</b> integer", f"<b>Диапазон:</b> {mn}..{mx}", "", "<b>Граничные значения:</b>"]
    for v in values:
        lines.append(f"- {v}")

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


# ─── /equiv ──────────────────────────────────────────────────────────────────

async def cmd_equiv(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    body = re.sub(r"^/equiv\S*\s*", "", text, count=1).strip()

    if not body:
        await update.message.reply_text(
            "Использование:\n"
            "<code>/equiv\nВозраст: 18..60</code>\n\n"
            "или\n\n"
            "<code>/equiv\nПоле: Возраст\nТип: integer\nДиапазон: 18..60</code>",
            parse_mode="HTML"
        )
        return

    parsed = _parse_input(body)
    if parsed is None:
        await update.message.reply_text(_ERR_FORMAT, parse_mode="HTML")
        return

    field, mn, mx = parsed
    if mn > mx:
        await update.message.reply_text(_ERR_MINMAX)
        return

    mid = (mn + mx) // 2

    lines = [
        f"<b>Поле:</b> {field}",
        f"<b>Тип:</b> integer",
        f"<b>Диапазон:</b> {mn}..{mx}",
        "",
        "<b>Классы эквивалентности:</b>",
        f"1. Невалидный: значение &lt; {mn}",
        f"   Пример: {mn - 1}",
        "",
        f"2. Валидный: значение от {mn} до {mx} включительно",
        f"   Пример: {mid}",
        "",
        f"3. Невалидный: значение &gt; {mx}",
        f"   Пример: {mx + 1}",
    ]

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


def register(app) -> None:
    app.add_handler(CommandHandler("bva", cmd_bva))
    app.add_handler(CommandHandler("equiv", cmd_equiv))
