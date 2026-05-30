"""smoke_addon.py — /smoke: запускает smoke-тест и шлёт результат в чат (только админ)."""
from __future__ import annotations
import asyncio
import html
import logging
from telegram import Update
from telegram.ext import ContextTypes, CommandHandler

log = logging.getLogger(__name__)
_ADMIN_ID = 507121583
_SCRIPT = "/root/telegram_bot/smoke_test.py"
_PYTHON = "/root/telegram_bot/venv/bin/python"


async def cmd_smoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != _ADMIN_ID:
        return
    msg = await update.message.reply_text("⏳ Запускаю smoke-тест…")
    try:
        proc = await asyncio.create_subprocess_exec(
            _PYTHON, _SCRIPT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=90)
        text = out.decode("utf-8", errors="replace").strip()
        head = "✅ SMOKE OK" if proc.returncode == 0 else "❌ SMOKE FAIL"
        body = html.escape(text[-3500:])
        await msg.edit_text(f"{head}\n\n<pre>{body}</pre>", parse_mode="HTML")
    except asyncio.TimeoutError:
        await msg.edit_text("❌ Smoke-тест превысил таймаут (90с).")
    except Exception as e:
        log.exception("smoke error: %r", e)
        await msg.edit_text(f"❌ Ошибка: {e}")


def register(app) -> None:
    app.add_handler(CommandHandler("smoke", cmd_smoke))
