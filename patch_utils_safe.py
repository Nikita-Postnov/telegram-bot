"""Добавляет safe_send / safe_edit в utils.py (обрезка/сплит 4096 + фолбэк parse_mode + фолбэк edit)."""
from pathlib import Path

p = Path("/root/telegram_bot/utils.py")
t = p.read_text(encoding="utf-8")

helpers = '''

# ── Безопасная отправка/редактирование ────────────────────────────────────────
# Закрывают три класса проблем: длинные сообщения (>4096), несбалансированный
# parse_mode (Can't parse entities) и пропавшая цель edit (Message to edit not found).

async def safe_send(message, text, reply_markup=None, parse_mode=None):
    """Ответить пользователю: сплит на части по 4096, при ошибке разметки — без parse_mode."""
    from telegram.error import BadRequest, TelegramError
    text = text or ""
    chunks = [text[i:i + 4096] for i in range(0, len(text), 4096)] or [""]
    last = None
    n = len(chunks)
    for idx, ch in enumerate(chunks):
        rm = reply_markup if idx == n - 1 else None
        try:
            last = await message.reply_text(ch, parse_mode=parse_mode, reply_markup=rm)
        except BadRequest as e:
            if parse_mode and "parse entities" in str(e).lower():
                try:
                    last = await message.reply_text(ch, reply_markup=rm)
                except Exception:
                    pass
            else:
                try:
                    last = await message.reply_text(ch, reply_markup=rm)
                except Exception:
                    pass
        except TelegramError:
            pass
    return last


async def safe_edit(msg, text, reply_markup=None, parse_mode=None):
    """Отредактировать сообщение: обрезка до 4096, фолбэк без parse_mode, при 'not found' — новое сообщение."""
    from telegram.error import BadRequest, TelegramError
    text = text or ""
    if len(text) > 4096:
        text = text[:4090] + "\\u2026"
    kw = {}
    if reply_markup is not None:
        kw["reply_markup"] = reply_markup
    try:
        return await msg.edit_text(text, parse_mode=parse_mode, **kw)
    except BadRequest as e:
        es = str(e).lower()
        if "not modified" in es:
            return None
        if parse_mode and "parse entities" in es:
            try:
                return await msg.edit_text(text, **kw)
            except Exception:
                pass
        try:
            return await msg.get_bot().send_message(
                chat_id=msg.chat_id, text=text,
                message_thread_id=getattr(msg, "message_thread_id", None), **kw)
        except Exception:
            return None
    except TelegramError:
        return None
'''

assert "def safe_send(" not in t, "already patched"
t = t.rstrip("\n") + "\n" + helpers

import ast
ast.parse(t)
with open(p, "w", encoding="utf-8") as f:
    f.write(t)
print("OK: safe_send / safe_edit added to utils.py")
