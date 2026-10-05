"""
shopping_addon.py — список покупок (общий с Mini App).

Команды:
  /buy текст     — добавить покупку
  /shop          — показать список
  /bought N      — отметить купленным
  /shop_clear    — убрать купленное

Данные: Data/shopping.json — тот же файл, что читает дашборд.
Формат элемента: {id, text, done, created_at, done_at?}
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

from config import _OWNER_ID, TZ, is_allowed

log = logging.getLogger("shopping_addon")

_SHOP_PATH = Path("/root/telegram_bot/Data/shopping.json")


def _load() -> list:
    try:
        data = json.loads(_SHOP_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save(items: list) -> None:
    _SHOP_PATH.write_text(
        json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _next_id(items: list) -> int:
    return max((i.get("id", 0) for i in items if isinstance(i, dict)), default=0) + 1


def _mine(i, uid) -> bool:
    """Как в MiniApp: свой пункт; «ничьи» (старые, без user_id) — владельца."""
    if not isinstance(i, dict):
        return False
    ou = i.get("user_id")
    return int(ou) == int(uid) if ou is not None else int(uid) == _OWNER_ID


def _now() -> str:
    # TZ из config — уже готовый ZoneInfo, оборачивать повторно нельзя
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M")


async def cmd_buy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/buy хлеб, молоко — добавить (через запятую можно несколько)."""
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    raw = " ".join(context.args).strip()
    if not raw:
        await update.message.reply_text("Что купить? Например: /buy хлеб, молоко")
        return

    items = _load()
    added = []
    for part in raw.split(","):
        text = part.strip()
        if not text:
            continue
        items.append({
            "id": _next_id(items),
            "text": text,
            "done": False,
            "created_at": _now(),
            "user_id": int(update.effective_user.id),
        })
        added.append(text)

    if not added:
        await update.message.reply_text("Пустой список.")
        return

    _save(items)
    active = sum(1 for i in items if _mine(i, update.effective_user.id) and not i.get("done"))
    lines = "\n".join("\u2022 " + t for t in added)
    await update.message.reply_text(
        "\U0001f6d2 Добавлено:\n" + lines + f"\n\nВсего в списке: {active}"
    )


async def cmd_shop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/shop — показать список покупок."""
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    items = [i for i in _load() if _mine(i, update.effective_user.id)]
    active = [i for i in items if not i.get("done")]
    done = [i for i in items if i.get("done")]

    if not items:
        await update.message.reply_text("\U0001f6d2 Список покупок пуст.")
        return

    parts = ["\U0001f6d2 <b>Список покупок</b>", ""]
    if active:
        for i in active:
            parts.append(f"<code>{i['id']}</code>. {i['text']}")
    else:
        parts.append("<i>Всё куплено!</i>")

    if done:
        parts.append("")
        parts.append(f"<i>Куплено: {len(done)}</i>")

    parts.append("")
    parts.append("<i>/bought N — отметить купленным</i>")

    await update.message.reply_text("\n".join(parts), parse_mode=ParseMode.HTML)


async def cmd_bought(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/bought 3 — отметить купленным (можно несколько: /bought 1 3 5)."""
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    if not context.args:
        await update.message.reply_text("Укажите номер: /bought 3")
        return

    ids = set()
    for a in context.args:
        if a.isdigit():
            ids.add(int(a))
    if not ids:
        await update.message.reply_text("Номера должны быть числами.")
        return

    items = _load()
    marked = []
    for i in items:
        if _mine(i, update.effective_user.id) and i.get("id") in ids and not i.get("done"):
            i["done"] = True
            i["done_at"] = _now()
            marked.append(i["text"])

    if not marked:
        await update.message.reply_text("Не нашёл таких позиций (или уже куплены).")
        return

    _save(items)
    left = sum(1 for i in items if _mine(i, update.effective_user.id) and not i.get("done"))
    await update.message.reply_text(
        "\u2705 Куплено: " + ", ".join(marked) + f"\n\nОсталось: {left}"
    )


async def cmd_shop_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/shop_clear — убрать купленные позиции."""
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    items = _load()
    uid = update.effective_user.id
    done = [i for i in items if _mine(i, uid) and i.get("done")]
    if not done:
        await update.message.reply_text("Нечего убирать — купленного нет.")
        return

    left = [i for i in items if not (_mine(i, uid) and i.get("done"))]   # чужие не трогаем
    _save(left)
    await update.message.reply_text(
        f"\U0001f9f9 Убрано купленных: {len(done)}\nОсталось в списке: {sum(1 for i in left if _mine(i, uid))}"
    )


def setup(app: Application) -> None:
    app.add_handler(CommandHandler("buy", cmd_buy))
    app.add_handler(CommandHandler("shop", cmd_shop))
    app.add_handler(CommandHandler("bought", cmd_bought))
    app.add_handler(CommandHandler("shop_clear", cmd_shop_clear))
    log.info("shopping_addon | registered: /buy /shop /bought /shop_clear")
