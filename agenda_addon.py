import logging
from datetime import datetime, timedelta
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from groq import AsyncGroq
from config import is_allowed, _user_tz
from utils import safe_edit
from net_utils import groq_call
import ask_core

log = logging.getLogger(__name__)
_SYS = 'Ты — помощник по расписанию. Отвечай кратко на русском только по переданному списку напоминаний. Не выдумывай того, чего нет в списке.'


async def _key():
    try:
        return open("/root/telegram_bot/Data/groq_key.txt").read().strip()
    except Exception:
        return None


async def cmd_agenda(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_allowed(uid, context.bot_data):
        return
    q = " ".join(context.args).strip() if context.args else ""
    if not q:
        await update.message.reply_text('Использование: /agenda <вопрос>. Пример: /agenda что на выходных')
        return
    tz = _user_tz(context.bot_data, uid)
    now = datetime.now(tz)
    win = ask_core.resolve_window(q, now)
    if win is None:
        start, end, label = now, now + timedelta(days=7), 'ближайшие 7 дней'
    else:
        start, end, label = win
    msg = await update.message.reply_text('📅 Смотрю…')
    rows = await context.application.bot_data["db"].fetch_all_reminders_raw()
    sel = ask_core.select_reminders(rows, int(start.timestamp()), int(end.timestamp()))
    ctx = ask_core.format_context(sel, tz)
    key = await _key()
    if not key or not sel:
        await safe_edit(msg, f"📅 {label}:\n{ctx}")
        return
    try:
        client = AsyncGroq(api_key=key, timeout=30.0)
        resp = await groq_call(
            client.chat.completions.create,
            model="llama-3.3-70b-versatile",
            messages=[{"role": "system", "content": _SYS},
                      {"role": "user", "content": f"{q}\n\n({label}):\n{ctx}"}],
            max_tokens=800, temperature=0.3)
        await safe_edit(msg, f"📅 {resp.choices[0].message.content.strip()}")
    except Exception as e:
        log.warning("agenda groq failed: %r", e)
        await safe_edit(msg, f"📅 {label}:\n{ctx}")


def register(app: Application):
    app.add_handler(CommandHandler("agenda", cmd_agenda))
    log.info("agenda_addon registered")
