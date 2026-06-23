"""
genpass_addon.py — /genpass: криптостойкий генератор паролей.

НИЧЕГО НЕ ХРАНИТ — генерирует случайное значение по запросу через secrets
(не random), отдаёт в чат и забывает. Доступ под is_allowed (только владелец).

Использование:
  /genpass            — 16 символов, буквы+цифры, без похожих (0/O/1/l/I), без спецсимволов
  /genpass 24         — длиной 24
  /genpass pin        — PIN (только цифры, по умолчанию 4)
  /genpass pin 6      — PIN длиной 6
  /genpass spec       — добавить спецсимволы
  /genpass x3         — три варианта сразу
  комбинации: /genpass 20 x3 spec, /genpass pin 6 x3
"""
from __future__ import annotations

import logging
import secrets

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

from config import is_allowed

log = logging.getLogger("genpass_addon")

# Наборы символов
_LETTERS = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ"  # без похожих l,I,O
_DIGITS_SAFE = "23456789"          # без 0 и 1
_DIGITS_ALL = "0123456789"         # для PIN
_SPEC = "!@#$%^&*-_=+?"

_DEFAULT_LEN = 16
_DEFAULT_PIN = 4
_MIN_LEN = 4
_MAX_LEN = 64
_MAX_COUNT = 10


def _gen_one(length: int, use_spec: bool) -> str:
    """Случайный пароль: буквы без похожих + цифры без 0/1 (+ спецсимволы)."""
    alphabet = _LETTERS + _DIGITS_SAFE
    if use_spec:
        alphabet += _SPEC
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _gen_pin(length: int) -> str:
    return "".join(secrets.choice(_DIGITS_ALL) for _ in range(length))


def _parse_args(args: list[str]):
    """Разбор аргументов. Возвращает (mode, length, count, use_spec)."""
    mode = "pass"
    length = None
    count = 1
    use_spec = False
    for a in args:
        a = a.lower().strip()
        if a == "pin":
            mode = "pin"
        elif a in ("spec", "spc", "sym"):
            use_spec = True
        elif a.startswith("x") and a[1:].isdigit():
            count = int(a[1:])
        elif a.isdigit():
            length = int(a)
    # дефолты длины
    if length is None:
        length = _DEFAULT_PIN if mode == "pin" else _DEFAULT_LEN
    # границы
    length = max(_MIN_LEN, min(_MAX_LEN, length))
    count = max(1, min(_MAX_COUNT, count))
    return mode, length, count, use_spec


async def cmd_genpass(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if user is None or msg is None:
        return
    if not is_allowed(user.id, context.bot_data):
        return

    mode, length, count, use_spec = _parse_args(context.args or [])

    if mode == "pin":
        items = [_gen_pin(length) for _ in range(count)]
        header = f"🔢 PIN ({length} цифр){' ×' + str(count) if count > 1 else ''}:"
    else:
        items = [_gen_one(length, use_spec) for _ in range(count)]
        spec_note = " +спец" if use_spec else ""
        header = f"🔐 Пароль ({length} симв{spec_note}){' ×' + str(count) if count > 1 else ''}:"

    # каждый пароль в `code`-блоке — копируется тапом в Telegram
    body = "\n".join(f"`{p}`" for p in items)
    text = f"{header}\n\n{body}"

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🗑 Удалить", callback_data="genpass_del")
    ]])
    await msg.reply_text(text, parse_mode="Markdown", reply_markup=kb)
    # НЕ логируем сами значения — только факт вызова
    log.info("genpass | user=%s mode=%s len=%s count=%s", user.id, mode, length, count)


async def cb_genpass_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка «Удалить» — убирает сообщение с паролем из чата."""
    q = update.callback_query
    if q is None:
        return
    user = q.from_user
    if user is None or not is_allowed(user.id, context.bot_data):
        await q.answer()
        return
    try:
        await q.message.delete()
    except Exception:
        try:
            await q.answer("Не удалось удалить", show_alert=False)
        except Exception:
            pass


def register(app: Application) -> None:
    app.add_handler(CommandHandler("genpass", cmd_genpass))
    app.add_handler(CommandHandler("passgen", cmd_genpass))  # алиас
    app.add_handler(CallbackQueryHandler(cb_genpass_del, pattern=r"^genpass_del$"), group=-1)
    log.info("genpass_addon | registered: /genpass, /passgen")
