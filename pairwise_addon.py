"""
pairwise_addon.py — генератор pairwise (all-pairs) тест-кейсов.

Использование:
    /pairwise
    ОС: Windows, Linux, Mac
    Браузер: Chrome, Firefox, Safari
    Язык: RU, EN

Или сразу:
    /pairwise ОС: Win, Linux | Браузер: Chrome, FF
"""
from __future__ import annotations

import logging
from itertools import combinations

from telegram import Update
from telegram.ext import ContextTypes, CommandHandler, MessageHandler, filters

log = logging.getLogger(__name__)

# ─── All-pairs algorithm ────────────────────────────────────────────────────

def _generate_pairs(params: dict[str, list[str]]) -> list[dict[str, str]]:
    """
    Greedy all-pairs: каждая пара (param_i=val_a, param_j=val_b)
    должна встретиться хотя бы в одном тест-кейсе.
    """
    names = list(params.keys())
    n = len(names)

    # Все пары значений для каждой пары параметров
    uncovered: set[tuple] = set()
    for i, j in combinations(range(n), 2):
        for vi in params[names[i]]:
            for vj in params[names[j]]:
                uncovered.add((i, vi, j, vj))

    test_cases: list[dict[str, str]] = []

    while uncovered:
        # Начинаем с первой непокрытой пары
        i, vi, j, vj = next(iter(uncovered))
        tc: dict[int, str] = {i: vi, j: vj}

        # Жадно заполняем оставшиеся параметры
        for pi in range(n):
            if pi in tc:
                continue
            best_val, best_score = params[names[pi]][0], -1
            for v in params[names[pi]]:
                score = 0
                for pj, vj2 in tc.items():
                    a, b = (pi, pj) if pi < pj else (pj, pi)
                    va, vb = (v, vj2) if pi < pj else (vj2, v)
                    if (a, va, b, vb) in uncovered:
                        score += 1
                if score > best_score:
                    best_score, best_val = score, v
            tc[pi] = best_val

        # Снимаем покрытые пары
        for i2, j2 in combinations(range(n), 2):
            uncovered.discard((i2, tc[i2], j2, tc[j2]))

        test_cases.append({names[pi]: tc[pi] for pi in range(n)})

    return test_cases


# ─── Formatting ─────────────────────────────────────────────────────────────

def _format_table(params: dict[str, list[str]], test_cases: list[dict[str, str]]) -> str:
    names = list(params.keys())
    # Ширины столбцов
    col_w = {name: max(len(name), max(len(v) for v in params[name])) for name in names}
    num_w = len(str(len(test_cases)))

    def row(num: str, values: list[str]) -> str:
        cells = [v.ljust(col_w[names[i]]) for i, v in enumerate(values)]
        return f"{num.rjust(num_w)} | " + " | ".join(cells)

    header = row("#", names)
    sep = "-" * len(header)
    lines = [header, sep]
    for idx, tc in enumerate(test_cases, 1):
        lines.append(row(str(idx), [tc[n] for n in names]))

    total_pairs = sum(
        len(params[a]) * len(params[b])
        for a, b in combinations(names, 2)
    )
    lines.append(sep)
    lines.append(f"Тест-кейсов: {len(test_cases)} | Пар покрыто: {total_pairs}")
    return "```\n" + "\n".join(lines) + "\n```"


# ─── Parsing ────────────────────────────────────────────────────────────────

def _parse_params(text: str) -> dict[str, list[str]] | None:
    """
    Поддерживает два формата:
      Многострочный:  ОС: Win, Linux\nБраузер: Chrome, FF
      Однострочный:   ОС: Win, Linux | Браузер: Chrome, FF
    """
    # Разбиваем по переносам или по |
    if "\n" in text:
        lines = [l.strip() for l in text.splitlines() if l.strip()]
    else:
        lines = [l.strip() for l in text.split("|") if l.strip()]

    params: dict[str, list[str]] = {}
    for line in lines:
        if ":" not in line:
            return None
        name, _, vals = line.partition(":")
        name = name.strip()
        values = [v.strip() for v in vals.split(",") if v.strip()]
        if not name or len(values) < 2:
            return None
        params[name] = values

    if len(params) < 2:
        return None
    return params


USAGE = (
    "Формат:\n"
    "<code>/pairwise</code>\n"
    "<code>ОС: Windows, Linux, Mac</code>\n"
    "<code>Браузер: Chrome, Firefox</code>\n"
    "<code>Язык: RU, EN</code>\n\n"
    "Или однострочно (параметры через |):\n"
    "<code>/pairwise ОС: Win, Linux | Браузер: Chrome, FF</code>"
)


# ─── Handlers ───────────────────────────────────────────────────────────────

async def cmd_pairwise(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Берём текст после команды (сохраняет переносы строк)
    full_text = update.message.text or ""
    raw = full_text.split(None, 1)[1].strip() if " " in full_text or "\n" in full_text else ""
    if full_text.startswith("/pairwise") and "\n" in full_text:
        raw = full_text[full_text.index("\n"):].strip()

    # Попытка разобрать inline
    if raw:
        params = _parse_params(raw)
        if params:
            await _send_table(update, params)
            return
        else:
            await update.message.reply_text(
                "❌ Не удалось разобрать параметры.\n\n" + USAGE,
                parse_mode="HTML"
            )
            return

    # Многошаговый режим
    context.user_data["pending_pairwise"] = True
    await update.message.reply_text(
        "📋 Введи параметры и значения, каждый на новой строке:\n\n"
        "<code>ОС: Windows, Linux, Mac</code>\n"
        "<code>Браузер: Chrome, Firefox</code>\n"
        "<code>Язык: RU, EN</code>",
        parse_mode="HTML"
    )


async def on_pairwise_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.user_data.get("pending_pairwise"):
        return
    context.user_data.pop("pending_pairwise")

    text = (update.message.text or "").strip()
    params = _parse_params(text)
    if not params:
        await update.message.reply_text(
            "❌ Не удалось разобрать параметры.\n\n" + USAGE,
            parse_mode="HTML"
        )
        return

    await _send_table(update, params)


async def _send_table(update: Update, params: dict[str, list[str]]) -> None:
    if len(params) > 10:
        await update.message.reply_text("❌ Максимум 10 параметров.")
        return
    for name, vals in params.items():
        if len(vals) > 10:
            await update.message.reply_text(f"❌ Максимум 10 значений для «{name}».")
            return

    try:
        test_cases = _generate_pairs(params)
        table = _format_table(params, test_cases)
        # Telegram лимит 4096 символов
        if len(table) > 4096:
            await update.message.reply_text(
                "⚠️ Таблица слишком большая для Telegram. "
                f"Тест-кейсов: {len(test_cases)}. Уменьши число параметров или значений."
            )
            return
        await update.message.reply_text(table, parse_mode="Markdown")
    except Exception as e:
        log.exception("pairwise error: %s", e)
        await update.message.reply_text("❌ Ошибка генерации таблицы.")


def register(app) -> None:
    app.add_handler(CommandHandler("pairwise", cmd_pairwise))
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            on_pairwise_input
        ),
        group=2  # после catchall (group=1)
    )
