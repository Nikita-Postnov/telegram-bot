"""
remind_addon.py
/remind — напоминания на естественном языке через AI.
"""
from __future__ import annotations
import json, logging
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from config import TZ, UTC, is_allowed, _extract_context, _user_tz, now_utc_ts, PollerWake, wake_poller

log = logging.getLogger("remind_addon")
_GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")

_SYSTEM_PROMPT = (
    "You are a date/time parser for reminders. The user writes in Russian or English.\n"
    "Current datetime: {now}\nTimezone: {tz}\n\n"
    'Parse the user message and return ONLY valid JSON (no markdown, no backticks):\n'
    '{{"text": "reminder text", "year": YYYY, "month": MM, "day": DD, "hour": HH, "minute": MM}}\n\n'
    "Rules:\n"
    '- "text" is what to remind about, cleaned up in the same language as input\n'
    "- If no time specified, use 09:00\n"
    "- tomorrow/zavtra = next day\n"
    "- cherez X chasov = add X hours to current time\n"
    "- cherez X minut = add X minutes\n"
    "- weekday mentioned = next occurrence\n"
    "- vecherom/evening = 19:00, utrom/morning = 09:00, v obed/lunch = 13:00\n"
    "- All dates must be in the future\n"
    "- Return ONLY JSON, nothing else"
)


async def cmd_remind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    raw_text = " ".join(context.args or []).strip()
    if not raw_text:
        await update.message.reply_text(
            "Usage: /remind text\n\n"
            "Examples:\n"
            "/remind tomorrow at 9 call mom\n"
            "/remind in 2 hours check email\n"
            "/remind friday evening buy groceries\n"
            "/remind april 15 at 10:00 doctor appointment"
        )
        return
    user_tz = _user_tz(context.application.bot_data, user_id)
    now_local = datetime.now(tz=user_tz)
    msg = await update.message.reply_text("Parsing...")
    try:
        from groq import AsyncGroq
        client = AsyncGroq(api_key=_GROQ_KEY_PATH.read_text(encoding="utf-8").strip())
        system = _SYSTEM_PROMPT.format(now=now_local.strftime("%Y-%m-%d %H:%M %A"), tz=str(user_tz))
        response = await client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "system", "content": system}, {"role": "user", "content": raw_text}],
            max_tokens=200, temperature=0)
        raw = response.choices[0].message.content.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
        data = json.loads(raw)
        text = data["text"]
        dt_local = datetime(year=data["year"], month=data["month"], day=data["day"],
                            hour=data["hour"], minute=data["minute"], tzinfo=user_tz)
        if dt_local <= now_local:
            dt_local += timedelta(days=1)
        dt_utc_ts = int(dt_local.astimezone(UTC).timestamp())
        created = now_utc_ts()
        db = context.application.bot_data["db"]
        ctx = _extract_context(update)
        rid = await db.add_once(chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                                text=text, next_run_utc_ts=dt_utc_ts, created_at_utc_ts=created)
        await wake_poller(context.application)
        from bot import reminder_actions_kb
        dt_display = dt_local.strftime("%d.%m.%Y %H:%M")
        await msg.edit_text(
            f"Reminder created:\n{dt_display} ({user_tz.key})\n{text}",
            reply_markup=reminder_actions_kb(rid, text, include_hide=True))
    except json.JSONDecodeError:
        log.warning("remind parse failed: %s", raw_text)
        await msg.edit_text(
            "Could not parse. Try:\n/remind tomorrow at 9 call mom\n\nOr use /rem for exact format.")
    except Exception as e:
        log.exception("remind error: %r", e)
        await msg.edit_text(f"Error: {e}")


def setup(app: Application):
    app.add_handler(CommandHandler("remind", cmd_remind))
    log.info("remind_addon | registered: /remind")
