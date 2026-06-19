"""Запуск shell-скриптов из чата (только для админа)."""
import asyncio
import subprocess
import logging
from telegram import Update
from telegram.ext import ContextTypes, CommandHandler
from utils import safe_edit

log = logging.getLogger(__name__)
ADMIN_USER_ID = 507121583


async def _safe_edit(msg, text: str, **kwargs) -> bool:
    """Отправка с ретраем — переживает лаги прокси (httpx.ReadError и пр.)."""
    for attempt in range(3):
        try:
            await safe_edit(msg, text, **kwargs)
            return True
        except Exception as _e:
            if attempt == 2:
                log.warning("edit_text failed after retries: %r", _e)
                return False
            await asyncio.sleep(2)
    return False


async def _run_script(update: Update, context: ContextTypes.DEFAULT_TYPE,
                       script_path: str, name: str, timeout: int = 60) -> None:
    user = update.effective_user
    if not user or user.id != ADMIN_USER_ID:
        return
    msg = await update.message.reply_text(f"\u2699\ufe0f {name}\u2026")
    try:
        # subprocess.run блокирующий — выносим в executor, чтобы не вешать event loop
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            lambda: subprocess.run(
                ["bash", script_path],
                capture_output=True, text=True, timeout=timeout,
            ),
        )
        out = (result.stdout or "").strip()
        err = (result.stderr or "").strip()
        # Убираем шум proxychains
        out_lines = [l for l in out.splitlines() if "DLL init" not in l and "proxychains" not in l.lower()]
        out = "\n".join(out_lines)
        status = "\u2705" if result.returncode == 0 else "\u26a0\ufe0f"
        body = out or ""
        if err and result.returncode != 0:
            body += f"\n\nerr:\n{err}"
        # plain text (no HTML) - safer for noisy output; show TAIL
        limit = 3500
        if len(body) > limit:
            body = "...(начало обрезано)\n" + body[-limit:]
        text = (status + " " + f"{name} (exit {result.returncode})") + ("\n\n" + body if body else "")
        await _safe_edit(msg, text)
    except subprocess.TimeoutExpired:
        await _safe_edit(msg, f"\u23f1 {name}: timeout {timeout}s")
    except Exception as e:
        log.exception("%s failed", name)
        await _safe_edit(msg, f"\u274c {name}: {e}")


def _html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def cmd_gitpush(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _run_script(update, context, "/root/gitpush.sh", "gitpush", timeout=300)


async def cmd_diagnose(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _run_script(update, context, "/root/diagnose_all.sh", "diagnose", timeout=90)


def register(app):
    app.add_handler(CommandHandler("gitpush", cmd_gitpush))
    app.add_handler(CommandHandler("diagnose", cmd_diagnose))
