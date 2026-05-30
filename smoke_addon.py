"""smoke_addon.py — /smoke: запускает smoke-тест и шлёт результат в чат (только админ)."""
from __future__ import annotations
import asyncio
import html
import logging
import subprocess
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, CommandHandler, CallbackQueryHandler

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



async def cmd_restart_tg(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != _ADMIN_ID:
        return
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Да, перезапустить", callback_data="restart_tg:yes"),
        InlineKeyboardButton("❌ Отмена", callback_data="restart_tg:no"),
    ]])
    await update.message.reply_text(
        "⚠️ Перезапустить TG-бота?\nБот будет недоступен ~10 секунд.",
        reply_markup=kb)


async def cb_restart_tg(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query.from_user.id != _ADMIN_ID:
        await query.answer("Только админ", show_alert=True)
        return
    await query.answer()
    if query.data == "restart_tg:no":
        await query.edit_message_text("❌ Перезапуск отменён.")
        return
    # запомнить чат+сообщение, чтобы после рестарта дослать подтверждение
    try:
        import json
        from config import BASE_DIR
        notify = {
            "chat_id": query.message.chat_id,
            "message_id": query.message.message_id,
            "thread_id": getattr(query.message, "message_thread_id", None),
        }
        (BASE_DIR / "restart_notify.json").write_text(json.dumps(notify), encoding="utf-8")
    except Exception as e:
        log.warning("restart_notify write failed: %r", e)
    await query.edit_message_text("🔄 Перезапускаю TG-бота… (вернусь через ~10с)")
    # systemd-run — отдельный transient unit, переживёт смерть бота
    subprocess.Popen(["systemd-run", "--no-block", "systemctl", "restart", "united_bot"])


def register(app) -> None:
    app.add_handler(CommandHandler("smoke", cmd_smoke))
    app.add_handler(CommandHandler("restart_tg", cmd_restart_tg))
    app.add_handler(CallbackQueryHandler(cb_restart_tg, pattern=r"^restart_tg:"), group=-1)
