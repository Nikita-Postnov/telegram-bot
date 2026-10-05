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
USE = "Спроси про расписание: /agenda что у меня завтра? · /agenda на этой неделе · /agenda в пятницу"
WATCH = "🔎 Смотрю расписание…"
_SYS = 'Ты — помощник по расписанию. Отвечай кратко на русском только по переданному списку напоминаний. Не выдумывай того, чего нет в списке.'


async def _key():
    try:
        return open("/root/telegram_bot/Data/groq_key.txt").read().strip()
    except Exception:
        return None


async def answer_agenda(q, tz, db, key, uid):
    """Ядро: вопрос → текст ответа. Без update/context. Для команды И голоса."""
    now = datetime.now(tz)
    win = ask_core.resolve_window(q, now)
    if win is None:
        start, end, label = now, now + timedelta(days=7), "\u0431\u043b\u0438\u0436\u0430\u0439\u0448\u0438\u0435 7 \u0434\u043d\u0435\u0439"
    else:
        start, end, label = win
    # только напоминания спросившего (в базе — все пользователи)
    rows = [r for r in await db.fetch_all_reminders_raw() if r.get("user_id") == int(uid)]
    sel = ask_core.select_reminders(rows, int(start.timestamp()), int(end.timestamp()))
    ctx = ask_core.format_context(sel, tz)
    if not key or not sel:
        return f"\U0001f4c5 {label}:\n{ctx}"
    try:
        client = AsyncGroq(api_key=key, timeout=30.0)
        resp = await groq_call(
            client.chat.completions.create,
            model="openai/gpt-oss-120b",
            messages=[{"role": "system", "content": _SYS},
                      {"role": "user", "content": f"{q}\n\n({label}):\n{ctx}"}],
            max_tokens=800, temperature=0.3)
        return f"\U0001f4c5 {resp.choices[0].message.content.strip()}"
    except Exception as e:
        log.warning("agenda groq failed: %r", e)
        return f"\U0001f4c5 {label}:\n{ctx}"


async def cmd_agenda(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_allowed(uid, context.bot_data):
        return
    q = " ".join(context.args).strip() if context.args else ""
    if not q:
        await update.message.reply_text(USE)
        return
    tz = _user_tz(context.bot_data, uid)
    msg = await update.message.reply_text(WATCH)
    db = context.application.bot_data["db"]
    answer = await answer_agenda(q, tz, db, await _key(), uid)
    await safe_edit(msg, answer)


def register(app: Application):
    app.add_handler(CommandHandler("agenda", cmd_agenda))
    log.info("agenda_addon registered")
