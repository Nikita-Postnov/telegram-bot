"""
export_addon.py — экспорт напоминаний в .ics для Google Calendar.

Команды:
  /export_ics          — все активные напоминания
  /export_ics birthday — только дни рождения
"""
from __future__ import annotations

import io
import logging
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import Update
from utils import safe_edit
from telegram.ext import Application, CommandHandler, ContextTypes

from config import DB_PATH, TZ, UTC, is_allowed

log = logging.getLogger("export_addon")


def _fmt_dt(dt: datetime) -> str:
    """Форматирует datetime в формат iCalendar."""
    return dt.strftime("%Y%m%dT%H%M%SZ")


def _make_ics(events: list[dict]) -> str:
    """Генерирует .ics файл из списка событий."""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//NPostnov Bot//RU",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]

    for e in events:
        uid      = f"{e['id']}@npostnov_bot"
        dtstart  = _fmt_dt(e["start"])
        dtend    = _fmt_dt(e["start"] + timedelta(hours=1))
        summary  = e["text"].replace(",", "\\,").replace(";", "\\;")
        created  = _fmt_dt(e.get("created", datetime.now(tz=UTC)))
        rrule    = e.get("rrule", "")

        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTART:{dtstart}",
            f"DTEND:{dtend}",
            f"SUMMARY:{summary}",
            f"CREATED:{created}",
        ]
        if rrule:
            lines.append(f"RRULE:{rrule}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines)


def _get_reminders(user_id: int, tz: ZoneInfo, only_birthdays: bool = False) -> list[dict]:
    """Читает напоминания из БД."""
    try:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, text, kind, next_run_utc_ts, created_at_utc_ts, "
            "interval_seconds, weekday_time_hhmm "
            "FROM reminders WHERE user_id=? AND enabled=1 "
            "ORDER BY next_run_utc_ts ASC",
            (user_id,)
        ).fetchall()
        conn.close()
    except Exception as e:
        log.exception("get_reminders error: %r", e)
        return []

    events = []
    for r in rows:
        text = r["text"]

        if only_birthdays and "день рождения" not in text.lower() and "🎂" not in text:
            continue

        start   = datetime.fromtimestamp(r["next_run_utc_ts"], tz=UTC)
        created = datetime.fromtimestamp(r["created_at_utc_ts"], tz=UTC) if r["created_at_utc_ts"] else datetime.now(tz=UTC)
        kind    = r["kind"]

        # RRULE для повторяющихся
        rrule = ""
        if kind == "every" and r["interval_seconds"]:
            secs = r["interval_seconds"]
            if secs % 86400 == 0:
                rrule = f"FREQ=DAILY;INTERVAL={secs // 86400}"
            elif secs % 3600 == 0:
                rrule = f"FREQ=HOURLY;INTERVAL={secs // 3600}"
        elif kind == "weekly":
            rrule = "FREQ=WEEKLY"
        elif kind == "monthly":
            rrule = "FREQ=MONTHLY"
        elif kind == "yearly":
            rrule = "FREQ=YEARLY"
        elif kind == "weekdays" and r["weekday_time_hhmm"]:
            days_map = {0: "MO", 1: "TU", 2: "WE", 3: "TH", 4: "FR", 5: "SA", 6: "SU"}
            try:
                parts   = r["weekday_time_hhmm"].split(",")
                wd_nums = [int(p.split(":")[0]) for p in parts]
                byday   = ",".join(days_map.get(d, "MO") for d in wd_nums)
                rrule   = f"FREQ=WEEKLY;BYDAY={byday}"
            except Exception:
                pass

        events.append({
            "id":      r["id"],
            "text":    text,
            "start":   start,
            "created": created,
            "rrule":   rrule,
        })

    return events


async def cmd_export_ics(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/export_ics — экспорт напоминаний в .ics файл."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    args           = context.args or []
    only_birthdays = len(args) > 0 and args[0].lower() in ("birthday", "birthdays", "др", "дни")

    db = context.application.bot_data.get("db")
    tz = TZ
    if db:
        try:
            tz = ZoneInfo(await db.get_user_tz(user_id))
        except Exception:
            pass

    msg = await update.message.reply_text("📅 Генерирую файл...")

    events = _get_reminders(user_id, tz, only_birthdays)

    if not events:
        await safe_edit(msg, "Нет активных напоминаний для экспорта.")
        return

    ics_content = _make_ics(events)
    ics_bytes   = ics_content.encode("utf-8")
    ics_file    = io.BytesIO(ics_bytes)
    ics_file.name = "reminders.ics"

    label = "дней рождения" if only_birthdays else "напоминаний"
    await msg.delete()
    await update.message.reply_document(
        document=ics_file,
        filename="reminders.ics",
        caption=f"📅 Экспорт {len(events)} {label}\nИмпортируй в Google Calendar или Outlook"
    )
    log.info("export_ics | user=%s | events=%s | birthdays=%s", user_id, len(events), only_birthdays)


def setup(app: Application) -> None:
    app.add_handler(CommandHandler("export_ics", cmd_export_ics))
    log.info("export_addon | registered: /export_ics")
