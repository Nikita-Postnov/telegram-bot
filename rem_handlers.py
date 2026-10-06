"""
rem_handlers.py — обработчики команд /rem, /rem_every, /rem_weekdays.
Включает AI-парсинг через Groq.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, time
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import Update
from utils import safe_edit
from telegram.ext import ContextTypes

from config import (
    TZ, UTC,
    now_utc_ts, _user_tz, _extract_context,
    wake_poller, is_allowed,
)
from utils import (
    RU_MONTHS_GEN, _format_interval,
    parse_hhmm, parse_time_token, normalize_time_token,
    next_weekday_at, next_weekday_occurrence,
    next_multi_weekday_at, next_monthly_at, next_yearly_at,
    encode_weekly_spec,
    encode_multi_weekly_spec,
    encode_monthly_spec,
    encode_yearly_spec,
    interval_seconds,
    RE_EVERY_EN, RE_EVERY_RU,
)
from bot_parsers import (
    parse_weekly_weekday_time_and_text,
    parse_multi_weekly_time_and_text,
    parse_monthly_day_time_and_text,
    parse_yearly_spec_and_text,
    parse_every_interval_and_text,
    parse_natural_when_and_text,
)
from db import Db, ReminderRow
from bot_helpers import send_to_context, thread_id_from_update, _message_text_or_caption, try_delete_user_command
from bot_render import (
    RU_WD_NAMES,
    reminder_position, reminder_actions_kb,
)


# ── Help texts ────────────────────────────────────────────

_REM_RECURRING_HELP = "\n".join([
    "Форматы /rem для повторяющихся:",
    "/rem каждое воскресенье [в] HH:MM ТЕКСТ",
    "/rem каждый пн [в] 1600 ТЕКСТ",
    "/rem every sunday at 16:00 TEXT",
    "/rem каждые пн,ср,пт 09:00 ТЕКСТ",
    "",
    "/rem каждые N секунд|минут|часов|дней|недель ТЕКСТ",
    "/rem каждую секунду|минуту ТЕКСТ",
    "/rem every N seconds|minutes|hours|days|weeks TEXT",
    "",
    "/rem каждый 15 числа [в] 10:00 ТЕКСТ  — ежемесячно",
    "/rem каждый год 1 января [в] 12:00 ТЕКСТ  — ежегодно",
    "",
    "Можно ответом на сообщение — тогда ТЕКСТ можно не писать.",
])

_REM_ONCE_HELP = "\n".join([
    "Форматы /rem:",
    "/rem YYYY-MM-DD HH:MM ТЕКСТ",
    "/rem завтра [в] HH:MM ТЕКСТ",
    "/rem послезавтра HH:MM ТЕКСТ",
    "/rem сегодня HH:MM ТЕКСТ",
    "/rem HH:MM ТЕКСТ",
    "/rem через N минут|часов|дней|недель ТЕКСТ (дни/недели — в это же время)",
    "/rem через полчаса ТЕКСТ",
    "/rem через неделю ТЕКСТ",
    "/rem через полтора часа ТЕКСТ",
    "/rem in N minutes|hours|days|weeks TEXT",
    "/rem 1 января HH:MM ТЕКСТ",
    "/rem понедельник HH:MM ТЕКСТ",
    "",
    "Повторяющиеся через /rem:",
    "/rem каждое воскресенье [в] HH:MM ТЕКСТ",
    "/rem каждые пн,ср,пт 09:00 ТЕКСТ",
    "/rem каждые N минут|часов|дней|недель ТЕКСТ",
    "/rem каждый 15 числа 10:00 ТЕКСТ",
    "/rem каждый год 1 января 12:00 ТЕКСТ",
    "",
    "Можно использовать ответом на сообщение — тогда текст можно не писать.",
])


# ── AI reminder parsing (Groq) ──────────────────────────────
_groq_key_cache: Optional[str] = None


def _get_groq_key() -> str:
    global _groq_key_cache
    if _groq_key_cache is None:
        from pathlib import Path as _Path
        _groq_key_cache = _Path("/root/telegram_bot/Data/groq_key.txt").read_text(encoding="utf-8").strip()
    return _groq_key_cache


_ONCE_SYSTEM = (
    "You are a date/time parser for reminders. User writes in Russian or English.\n"
    "Current datetime: {now}\nTimezone: {tz}\n\n"
    "Parse the user message and return ONLY valid JSON (no markdown, no backticks, no explanation):\n"
    '{{"text": "reminder text", "year": YYYY, "month": MM, "day": DD, "hour": HH, "minute": MM, "past": false}}\n\n'
    "Rules:\n"
    "- \"text\" is what to remind about, cleaned up, in the same language as input\n"
    "- If no explicit time given, use 09:00\n"
    "- \"завтра\"/\"tomorrow\" = next day\n"
    "- \"послезавтра\" = day after tomorrow\n"
    "- \"через N часов/минут\" = add N hours/minutes to current time\n"
    "- \"через полчаса\" = +30 minutes, \"через полтора часа\" = +90 minutes\n"
    "- \"через неделю\" = +7 days\n"
    "- \"вечером\"/\"evening\" = 19:00, \"утром\"/\"morning\" = 09:00, \"в обед\"/\"днём\" = 13:00, \"ночью\" = 23:00\n"
    "- \"ближе к вечеру\" = 17:00, \"ближе к обеду\" = 12:00, \"поздно вечером\" = 22:00, \"рано утром\" = 07:00\n"
    "- Day-of-week names (понедельник..воскресенье, monday..sunday) = next occurrence of that day\n"
    "- Russian month names: \"января\"=1, \"февраля\"=2, ... \"декабря\"=12\n"
    "- \"N числа\"/\"N-ого числа\"/\"N-го числа\" = day N of the current month; if that day already passed this month, use next month\n"
    "- IMPORTANT: a message may contain TWO times: the time the user wants to BE reminded (near напомни/напомнить/remind, e.g. \"19 числа в 17 напомни ...\") and a time that belongs to the EVENT being described (inside the \"о том что ...\" / \"that ...\" clause, e.g. \"... что 20 числа в 14:00 встреча\"). The fire datetime is ALWAYS the REMIND time; the entire event description, including its own date/time, must stay inside \"text\". Never use the event time as the fire time.\n"
    "- Example (now is 2026-06-13): input \"19 числа в 17 напомнить о том что 20-ого числа к 14:00 встреча со Светланой по адресу X\" -> {{\"text\": \"20-ого числа к 14:00 встреча со Светланой по адресу X\", \"year\": 2026, \"month\": 6, \"day\": 19, \"hour\": 17, \"minute\": 0}}\n"
    "- If the user explicitly refers to a PAST date or day (\"\u0432\u0447\u0435\u0440\u0430\", \"\u043f\u043e\u0437\u0430\u0432\u0447\u0435\u0440\u0430\", \"yesterday\", a past weekday/date already gone), set \"past\": true and still fill year/month/day/hour/minute with that past datetime. Do NOT shift it into the future.\n"    "- Otherwise resulting datetime must be in the future; set \"past\": false\n"
    "- Return ONLY the JSON object, nothing else"
)

_RECURRING_SYSTEM = (
    "You are a schedule parser for recurring reminders. User writes in Russian or English.\n"
    "Current datetime: {now}\nTimezone: {tz}\n\n"
    "Parse the user message and return ONLY valid JSON (no markdown, no backticks):\n"
    "For weekly (single day): {{\"kind\": \"weekly\", \"weekday\": N, \"hour\": HH, \"minute\": MM, \"text\": \"...\"}}\n"
    "  weekday: 0=Mon, 1=Tue, 2=Wed, 3=Thu, 4=Fri, 5=Sat, 6=Sun\n"
    "For multi-weekly: {{\"kind\": \"multi_weekly\", \"weekdays\": [0,2,4], \"hour\": HH, \"minute\": MM, \"text\": \"...\"}}\n"
    "For interval: {{\"kind\": \"every\", \"seconds\": N, \"text\": \"...\"}}\n"
    "  Common intervals: минуту=60, час=3600, день=86400, неделю=604800\n"
    "For monthly: {{\"kind\": \"monthly\", \"day\": D, \"hour\": HH, \"minute\": MM, \"text\": \"...\"}}\n"
    "For yearly: {{\"kind\": \"yearly\", \"month\": M, \"day\": D, \"hour\": HH, \"minute\": MM, \"text\": \"...\"}}\n\n"
    "Rules:\n"
    "- \"text\" is what to remind about, in the same language as input\n"
    "- If no time specified, use 09:00\n"
    "- \"каждый день\" = every, seconds=86400\n"
    "- \"каждый час\" = every, seconds=3600\n"
    "- \"каждые пн,ср,пт\" = multi_weekly, weekdays=[0,2,4]\n"
    "- \"каждое воскресенье\" = weekly, weekday=6\n"
    "- \"каждый месяц 15 числа\" = monthly, day=15\n"
    "- \"каждый год 1 января\" = yearly, month=1, day=1\n"
    "- Russian weekday map: пн=0, вт=1, ср=2, чт=3, пт=4, сб=5, вс=6\n"
    "  Full names: понедельник=0, вторник=1, среда=2, четверг=3, пятница=4, суббота=5, воскресенье=6\n"
    "- Return ONLY JSON, nothing else"
)


def _clean_ai_json(raw: str) -> str:
    """Strip markdown fences and whitespace from AI response."""
    s = raw.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[-1].rsplit("```", 1)[0]
    return s.strip()


async def _ai_call_groq(system: str, user_text: str) -> dict:
    """Call Groq and return parsed JSON dict with hard 15s timeout."""
    import json as _json
    from groq import AsyncGroq

    async def _do_call():
        client = AsyncGroq(api_key=_get_groq_key(), timeout=15.0)
        resp = await client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user_text},
            ],
            max_tokens=300, temperature=0,
        )
        return resp

    resp = await asyncio.wait_for(_do_call(), timeout=18.0)
    raw = resp.choices[0].message.content
    return _json.loads(_clean_ai_json(raw))


async def _ai_parse_reminder(raw_text, user_tz, default_text):
    """AI fallback for one-time reminders."""
    now_local = datetime.now(tz=user_tz)
    system = _ONCE_SYSTEM.format(
        now=now_local.strftime("%Y-%m-%d %H:%M %A"), tz=str(user_tz))
    data = await _ai_call_groq(system, raw_text)
    reminder_text = data.get("text", "").strip() or (default_text or "").strip()
    dt_local = datetime(
        year=data["year"], month=data["month"], day=data["day"],
        hour=data["hour"], minute=data["minute"], tzinfo=user_tz)
    if data.get("past"):
        raise ValueError("past")
    return dt_local, reminder_text


async def _ai_parse_recurring(raw_text, user_tz, default_text):
    """AI fallback for recurring reminders. Returns (kind, data_dict, text)."""
    now_local = datetime.now(tz=user_tz)
    system = _RECURRING_SYSTEM.format(
        now=now_local.strftime("%Y-%m-%d %H:%M %A"), tz=str(user_tz))
    data = await _ai_call_groq(system, raw_text)
    text = data.get("text", "").strip() or (default_text or "").strip()
    kind = data.get("kind", "every")
    return kind, data, text


# ── /rem ──────────────────────────────────────────────────


async def _dup_suffix(db, user_id, text, exclude_id=None):
    """Вернуть предупреждение о дублях для текста напоминания (или пустую строку)."""
    try:
        dups = await db.find_same_text(user_id, text, exclude_id)
    except Exception:
        return ""
    if dups:
        ids = ", ".join(f"#{r.id} — {r.text[:40]}" for r in dups)
        return f"\n⚠️ Похожее уже есть: {ids}"
    return ""


async def cmd_rem(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _u = update.effective_user
    if _u is None or not is_allowed(_u.id, context.bot_data):
        return
    ctx = _extract_context(update)
    _dup_warn = ""
    if ctx is None:
        return
    args = context.args
    # Синонимы годовой периодичности: "ежегодно" → "каждый год" (до диспетчера is_every)
    if args and re.match(r"(?i)^(ежегодно|ежегодный|ежегодная|yearly|annually)$", args[0]):
        args = ["каждый", "год"] + list(args[1:])
    # Гео-маркеры: фразу про МЕСТО (без явного времени) проксируем в /remind,
    # который умеет создавать гео-напоминания.
    _GEO_MARKERS = (
        "когда буду", "когда приду", "когда вернусь", "когда вернётся",
        "когда уйду", "когда выйду", "когда покину", "когда зайду",
        "когда поеду", "когда окажусь",
    )
    if args:
        _raw_lower = " ".join(args).lower()
        if any(m in _raw_lower for m in _GEO_MARKERS):
            try:
                from remind_addon import cmd_remind as _cmd_remind
                await _cmd_remind(update, context)
                return
            except Exception as _e:
                logging.warning("geo proxy to /remind failed: %r — falling through to /rem", _e)
    reply_src = getattr(ctx.message, "reply_to_message", None)
    replied_text = _message_text_or_caption(reply_src)
    # Фото с "/rem <время>" без текста: on_photo кладёт дефолт в chat_data,
    # чтобы парсер не упал на require_text (фото = содержание напоминания).
    if not replied_text:
        _rd = context.chat_data.get("_rem_default_text") if context.chat_data else None
        if _rd:
            replied_text = _rd
    _attachment_file_id = None
    _attachment_type = None
    # Источник вложения: reply ИЛИ само сообщение (фото/файл с командой в подписи).
    # Источник вложения: если в САМОМ сообщении есть медиа (фото/файл с командой
    # в подписи) — берём его; иначе reply (ответ на сообщение с медиа).
    _self_has_media = bool(
        getattr(ctx.message, "photo", None)
        or getattr(ctx.message, "document", None)
        or getattr(ctx.message, "video", None)
    )
    _att_src = ctx.message if _self_has_media else reply_src
    if _att_src:
        if getattr(_att_src, "photo", None):
            _attachment_file_id = _att_src.photo[-1].file_id
            _attachment_type = "photo"
        elif getattr(_att_src, "document", None):
            _attachment_file_id = _att_src.document.file_id
            _attachment_type = "document"
        elif getattr(_att_src, "video", None):
            _attachment_file_id = _att_src.video.file_id
            _attachment_type = "video"
    db: Db = context.application.bot_data["db"]
    created = now_utc_ts()
    user_tz = _user_tz(context.application.bot_data, ctx.user_id)

    is_every = bool(args) and (RE_EVERY_EN.match(args[0]) or RE_EVERY_RU.match(args[0]))
    if is_every:
        # Try yearly first (NEW)
        try:
            mo, day, t, yearly_text = parse_yearly_spec_and_text(
                args, default_text=replied_text, require_text=True,
            )
            now_local = datetime.now(tz=user_tz)
            next_local = next_yearly_at(now_local, mo, day, t)
            next_utc = int(next_local.astimezone(UTC).timestamp())
            spec = encode_yearly_spec(mo, day, t.strftime("%H:%M"))
            rid = await db.add_yearly(
                chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                text=yearly_text, yearly_spec=spec,
                next_run_utc_ts=next_utc, created_at_utc_ts=created,
                attachment_file_id=_attachment_file_id, attachment_type=_attachment_type,
            )
            await wake_poller(context.application)
            await send_to_context(
                update, context,
                f"✅ Ежегодное напоминание ({day} {RU_MONTHS_GEN.get(mo, '?')} в {t.strftime('%H:%M')}). "
                f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key})." + await _dup_suffix(db, ctx.user_id, yearly_text, rid),
                reply_markup=reminder_actions_kb(rid, yearly_text, include_hide=True),
            )
            await try_delete_user_command(update, context)
            return
        except (ValueError, KeyError):
            pass

        # Try interval every (before monthly: "2 часа" != "2-е число")
        try:
            sec, anchor_hhmm, text = parse_every_interval_and_text(
                args, default_text=replied_text, require_text=True,
            )
        except (ValueError, KeyError):
            pass
        else:
            now_local = datetime.now(tz=user_tz)
            if anchor_hhmm is not None:
                anchor_t = parse_hhmm(anchor_hhmm)
                next_local = datetime.combine(now_local.date(), anchor_t, tzinfo=user_tz)
                if next_local <= now_local:
                    next_local += timedelta(seconds=sec)
            else:
                next_local = now_local + timedelta(seconds=sec)
            next_utc = int(next_local.astimezone(UTC).timestamp())
            rid = await db.add_every(
                chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                text=text, interval_seconds=int(sec),
                next_run_utc_ts=next_utc, created_at_utc_ts=created,
                attachment_file_id=_attachment_file_id, attachment_type=_attachment_type,
            )
            await wake_poller(context.application)
            await send_to_context(
                update, context,
                f"✅ Повторяющееся напоминание на каждые {_format_interval(sec)}. "
                f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key})." + await _dup_suffix(db, ctx.user_id, text, rid),
                reply_markup=reminder_actions_kb(rid, text, include_hide=True),
            )
            await try_delete_user_command(update, context)
            return

        # Try monthly (NEW)
        try:
            day, t, monthly_text = parse_monthly_day_time_and_text(
                args, default_text=replied_text, require_text=True,
            )
            now_local = datetime.now(tz=user_tz)
            next_local = next_monthly_at(now_local, day, t)
            next_utc = int(next_local.astimezone(UTC).timestamp())
            spec = encode_monthly_spec(day, t.strftime("%H:%M"))
            rid = await db.add_monthly(
                chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                text=monthly_text, monthly_spec=spec,
                next_run_utc_ts=next_utc, created_at_utc_ts=created,
                attachment_file_id=_attachment_file_id, attachment_type=_attachment_type,
            )
            await wake_poller(context.application)
            await send_to_context(
                update, context,
                f"✅ Ежемесячное напоминание (каждое {day}-е число в {t.strftime('%H:%M')}). "
                f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key})." + await _dup_suffix(db, ctx.user_id, monthly_text, rid),
                reply_markup=reminder_actions_kb(rid, monthly_text, include_hide=True),
            )
            await try_delete_user_command(update, context)
            return
        except (ValueError, KeyError):
            pass

        # Try multi-weekday (NEW)
        try:
            weekdays, t, mw_text = parse_multi_weekly_time_and_text(
                args, default_text=replied_text, require_text=True,
            )
            now_local = datetime.now(tz=user_tz)
            next_local = next_multi_weekday_at(now_local, weekdays, t)
            next_utc = int(next_local.astimezone(UTC).timestamp())
            spec = encode_multi_weekly_spec(weekdays, t.strftime("%H:%M"))
            rid = await db.add_multi_weekly(
                chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                text=mw_text, multi_weekly_spec=spec,
                next_run_utc_ts=next_utc, created_at_utc_ts=created,
                attachment_file_id=_attachment_file_id, attachment_type=_attachment_type,
            )
            await wake_poller(context.application)
            # раньше: сообщение падало на неопределённом wd_str и дублировалось
            wd_str = ",".join((RU_WD_NAMES[w] if 0 <= w < len(RU_WD_NAMES) else str(w)) for w in weekdays)
            await send_to_context(
                update,
                context,
                f"Создано напоминание по дням ({wd_str} в {t.strftime('%H:%M')}). "
                f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key})." + await _dup_suffix(db, ctx.user_id, mw_text, rid),
                reply_markup=reminder_actions_kb(rid, mw_text, include_hide=True),
            )
            await try_delete_user_command(update, context)
            return
        except (ValueError, KeyError):
            pass

        # Try weekly (single weekday)
        try:
            wd, t, weekly_text = parse_weekly_weekday_time_and_text(
                args, default_text=replied_text, require_text=True,
            )
            now_local = datetime.now(tz=user_tz)
            next_local = next_weekday_at(now_local, wd, t)
            next_utc = int(next_local.astimezone(UTC).timestamp())
            spec = encode_weekly_spec(wd, t.strftime("%H:%M"))
            rid = await db.add_weekly(
                chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                text=weekly_text, weekly_spec=spec,
                next_run_utc_ts=next_utc, created_at_utc_ts=created,
                attachment_file_id=_attachment_file_id, attachment_type=_attachment_type,
            )
            await wake_poller(context.application)
            await send_to_context(
                update, context,
                f"✅ Еженедельное напоминание. Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key})." + await _dup_suffix(db, ctx.user_id, weekly_text, rid),
                reply_markup=reminder_actions_kb(rid, weekly_text, include_hide=True),
            )
            await try_delete_user_command(update, context)
            return
        except (ValueError, KeyError):
            pass

        # Try interval every
        try:
            sec, anchor_hhmm, text = parse_every_interval_and_text(
                args, default_text=replied_text, require_text=True,
            )
        except (ValueError, KeyError):
            # AI fallback for recurring reminders
            thinking_msg = await context.bot.send_message(chat_id=update.effective_chat.id, text="⏳ Распознаю через AI...", message_thread_id=thread_id_from_update(update))
            try:
                kind, ai_data, ai_text = await _ai_parse_recurring(
                    " ".join(args), user_tz, replied_text)
                try:
                    if thinking_msg:
                        await context.bot.delete_message(chat_id=thinking_msg.chat_id, message_id=thinking_msg.message_id)
                except Exception:
                    pass
            except Exception as _ai_err:
                logging.warning('AI recurring fallback failed: %r', _ai_err)
                if thinking_msg:
                    try: await safe_edit(thinking_msg, "❌ AI не смог распознать формат.\n\n" + _REM_RECURRING_HELP)
                    except Exception: await send_to_context(update, context, _REM_RECURRING_HELP)
                else:
                    await send_to_context(update, context, _REM_RECURRING_HELP)
                return

            now_local = datetime.now(tz=user_tz)
            ai_hour = ai_data.get("hour", 9)
            ai_minute = ai_data.get("minute", 0)
            ai_time = time(ai_hour, ai_minute)

            if kind == "weekly":
                wd = ai_data["weekday"]
                next_local = next_weekday_at(now_local, wd, ai_time)
                next_utc = int(next_local.astimezone(UTC).timestamp())
                spec = encode_weekly_spec(wd, f"{ai_hour:02d}:{ai_minute:02d}")
                rid = await db.add_weekly(
                    chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                    text=ai_text, weekly_spec=spec,
                    next_run_utc_ts=next_utc, created_at_utc_ts=created)
                await wake_poller(context.application)
                wd_name = (RU_WD_NAMES[wd] if 0 <= wd < len(RU_WD_NAMES) else str(wd))
                await send_to_context(update, context,
                    f"✅ Еженедельно ({wd_name} {ai_hour:02d}:{ai_minute:02d}). "
                    f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}). [AI]",
                    reply_markup=reminder_actions_kb(rid, ai_text, include_hide=True))

            elif kind == "multi_weekly":
                weekdays = ai_data["weekdays"]
                next_local = next_multi_weekday_at(now_local, weekdays, ai_time)
                next_utc = int(next_local.astimezone(UTC).timestamp())
                spec = encode_multi_weekly_spec(weekdays, f"{ai_hour:02d}:{ai_minute:02d}")
                rid = await db.add_multi_weekly(
                    chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                    text=ai_text, multi_weekly_spec=spec,
                    next_run_utc_ts=next_utc, created_at_utc_ts=created)
                await wake_poller(context.application)
                wd_str = ",".join((RU_WD_NAMES[w] if 0 <= w < len(RU_WD_NAMES) else str(w)) for w in weekdays)
                await send_to_context(update, context,
                    f"✅ По дням ({wd_str} {ai_hour:02d}:{ai_minute:02d}). "
                    f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}). [AI]",
                    reply_markup=reminder_actions_kb(rid, ai_text, include_hide=True))

            elif kind == "monthly":
                day = ai_data["day"]
                next_local = next_monthly_at(now_local, day, ai_time)
                next_utc = int(next_local.astimezone(UTC).timestamp())
                spec = encode_monthly_spec(day, f"{ai_hour:02d}:{ai_minute:02d}")
                rid = await db.add_monthly(
                    chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                    text=ai_text, monthly_spec=spec,
                    next_run_utc_ts=next_utc, created_at_utc_ts=created)
                await wake_poller(context.application)
                await send_to_context(update, context,
                    f"✅ Ежемесячно ({day}-е число {ai_hour:02d}:{ai_minute:02d}). "
                    f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}). [AI]",
                    reply_markup=reminder_actions_kb(rid, ai_text, include_hide=True))

            elif kind == "yearly":
                mo = ai_data["month"]
                day = ai_data["day"]
                next_local = next_yearly_at(now_local, mo, day, ai_time)
                next_utc = int(next_local.astimezone(UTC).timestamp())
                spec = encode_yearly_spec(mo, day, f"{ai_hour:02d}:{ai_minute:02d}")
                rid = await db.add_yearly(
                    chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                    text=ai_text, yearly_spec=spec,
                    next_run_utc_ts=next_utc, created_at_utc_ts=created)
                await wake_poller(context.application)
                await send_to_context(update, context,
                    f"✅ Ежегодно ({day}.{mo:02d} {ai_hour:02d}:{ai_minute:02d}). "
                    f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}). [AI]",
                    reply_markup=reminder_actions_kb(rid, ai_text, include_hide=True))

            else:  # "every" — interval
                sec = int(ai_data.get("seconds", 86400))
                next_local = now_local + timedelta(seconds=sec)
                next_utc = int(next_local.astimezone(UTC).timestamp())
                rid = await db.add_every(
                    chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
                    text=ai_text, interval_seconds=sec,
                    next_run_utc_ts=next_utc, created_at_utc_ts=created)
                await wake_poller(context.application)
                await send_to_context(update, context,
                    f"✅ Каждые {_format_interval(sec)}. "
                    f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}). [AI]",
                    reply_markup=reminder_actions_kb(rid, ai_text, include_hide=True))

            await try_delete_user_command(update, context)
            return

        now_local = datetime.now(tz=user_tz)
        if anchor_hhmm is not None:
            anchor_t = parse_hhmm(anchor_hhmm)
            next_local = datetime.combine(now_local.date(), anchor_t, tzinfo=user_tz)
            if next_local <= now_local:
                next_local += timedelta(seconds=sec)
        else:
            next_local = now_local + timedelta(seconds=sec)
        next_utc = int(next_local.astimezone(UTC).timestamp())
        rid = await db.add_every(
            chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
            text=text, interval_seconds=int(sec),
            next_run_utc_ts=next_utc, created_at_utc_ts=created,
        )
        await wake_poller(context.application)
        await send_to_context(
            update, context,
            f"✅ Повторяющееся напоминание на каждые {_format_interval(sec)}. "
            f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key})." + await _dup_suffix(db, ctx.user_id, text, rid),
            reply_markup=reminder_actions_kb(rid, text, include_hide=True),
        )
        await try_delete_user_command(update, context)
        return

    if not args and not replied_text and not _attachment_file_id:
        # REMEMPTY v1: пустая /rem — подсказка; раньше пустая строка уходила в ИИ, и после полуночи
        # выдуманное им «09:00» оказывалось в будущем — создавалось напоминание из ничего
        await send_to_context(update, context, _REM_ONCE_HELP)
        return
    try:
        dt_local, text = parse_natural_when_and_text(
            args, default_text=replied_text, require_text=True, user_tz=user_tz,
        )
        # If fuzzy time phrases remain, AI will do better
        _raw_lower = " ".join(args).lower()
        _fuzzy_hints = ["ближе к", "примерно в", "около", "поздно", "рано утром", "под вечер", "к вечеру", "к обеду", "к утру", "к ночи", "числа", "числе", "ого числа", "го числа"]
        if any(h in _raw_lower for h in _fuzzy_hints):
            raise ValueError("fuzzy-time-detected")
    except (ValueError, KeyError):
        # AI fallback with thinking indicator
        thinking_msg = await context.bot.send_message(chat_id=update.effective_chat.id, text="⏳ Распознаю через AI...", message_thread_id=thread_id_from_update(update))
        try:
            dt_local, text = await _ai_parse_reminder(
                " ".join(args), user_tz, replied_text)
            try:
                if thinking_msg:
                    await context.bot.delete_message(chat_id=thinking_msg.chat_id, message_id=thinking_msg.message_id)
            except Exception:
                pass
        except Exception as _ai_err:
            logging.warning('AI remind fallback failed: %r', _ai_err)
            if thinking_msg:
                try: await safe_edit(thinking_msg, "❌ AI не смог распознать формат.\n\n" + _REM_ONCE_HELP)
                except Exception: await send_to_context(update, context, _REM_ONCE_HELP)
            else:
                await send_to_context(update, context, _REM_ONCE_HELP)
            return

    if dt_local <= datetime.now(tz=user_tz):
        # Возможно парсер неправильно понял "2 часа дня" как 02:00 — пробуем AI
        thinking_msg = await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="⏳  Уточняю время через AI...",
            message_thread_id=thread_id_from_update(update),
        )
        try:
            dt_local, text = await _ai_parse_reminder(" ".join(args), user_tz, replied_text)
            try:
                if thinking_msg:
                    await context.bot.delete_message(chat_id=thinking_msg.chat_id, message_id=thinking_msg.message_id)
            except Exception:
                pass
        except Exception:
            if thinking_msg:
                try: await safe_edit(thinking_msg, f"❌  Время должно быть в будущем ({user_tz.key}).")
                except Exception: await send_to_context(update, context, f"❌  Время должно быть в будущем ({user_tz.key}).")
            else:
                await send_to_context(update, context, f"Время должно быть в будущем ({user_tz.key}).")
            return
        if dt_local <= datetime.now(tz=user_tz):
            await send_to_context(update, context, f"Время должно быть в будущем ({user_tz.key}).")
            return

    _dups = await db.find_same_text(ctx.user_id, f"Напоминаю: {text}")
    if _dups:
        _ids = ", ".join(f"#{r.id} — {r.text[:40]}" for r in _dups)
        _dup_warn = f"\n⚠️ Похожее уже есть: {_ids}"
    final_text = f"Напоминаю: {text}"
    rid = await db.add_once(
        chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
        text=final_text,
        next_run_utc_ts=int(dt_local.astimezone(UTC).timestamp()),
        created_at_utc_ts=created,
        attachment_file_id=_attachment_file_id, attachment_type=_attachment_type,
    )
    await wake_poller(context.application)
    import undo_addon
    undo_addon.record(ctx.user_id, "rem_create", {"id": rid, "chat_id": ctx.chat_id}, f"#{rid}: {final_text[:50]}")
    _card_msg = await send_to_context(
        update, context,
        f"✅  Напоминание на {dt_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key}):\n{final_text}\n\nID: {rid}" + _dup_warn,
        reply_markup=reminder_actions_kb(rid, final_text, include_hide=True),
    )
    try:
        _cmd_mid = update.effective_message.message_id if update.effective_message else None
        _card_mid = _card_msg.message_id if _card_msg else None
        await db.set_reminder_msg_ids(rid, _cmd_mid, _card_mid)
    except Exception as _e:
        logging.warning("set_reminder_msg_ids failed | rid=%s err=%r", rid, _e)
    await try_delete_user_command(update, context)


# ─── /add_every, /add_weekdays ───────────────


async def cmd_add_every(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    if len(args) < 3:
        await send_to_context(update, context, "Формат: /rem_every N minutes|hours|days|weeks текст")
        return

    n_s, unit = args[0], args[1]
    text = " ".join(args[2:]).strip()
    if not text:
        await send_to_context(update, context, "Текст напоминания не должен быть пустым.")
        return

    try:
        n = int(n_s)
        if n <= 0:
            raise ValueError("n")
        sec = interval_seconds(n, unit)
    except (ValueError, KeyError):
        await send_to_context(update, context, "Интервал неверный. Пример: /rem_every 30 minutes Текст")
        return

    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    now_local = datetime.now(tz=user_tz)
    next_local = now_local + timedelta(seconds=sec)
    next_utc = int(next_local.astimezone(UTC).timestamp())
    db: Db = context.application.bot_data["db"]
    created = now_utc_ts()

    rid = await db.add_every(
        chat_id=ctx.chat_id,
        user_id=ctx.user_id,
        thread_id=ctx.thread_id,
        text=text,
        interval_seconds=sec,
        next_run_utc_ts=next_utc,
        created_at_utc_ts=created,
    )

    await wake_poller(context.application)
    logging.info(
        "add every | id=%s chat_id=%s user_id=%s thread_id=%s interval_s=%s next_at=%s text=%r",
        rid, ctx.chat_id, ctx.user_id, ctx.thread_id, sec, next_local.isoformat(), text,
    )

    rows = await db.list_enabled_by_scope(ctx.chat_id, ctx.thread_id)
    pos = reminder_position(rows, rid)
    shown = f"{pos}" if pos is not None else f"{rid}"

    await send_to_context(
        update, context,
        f"Создано повторяющееся напоминание №{shown}: каждые {n} {unit}. "
        f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key})." + await _dup_suffix(db, ctx.user_id, text, rid),
        reply_markup=reminder_actions_kb(rid, text, include_hide=True),
    )


async def cmd_add_weekdays(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    if len(args) < 2:
        await send_to_context(update, context, "Формат: /rem_weekdays HH:MM текст")
        return
    try:
        hhmm = normalize_time_token(args[0])
        t = parse_hhmm(hhmm)
    except ValueError:
        await send_to_context(update, context, "Не удалось распарсить время. Формат: HH:MM или HHMM (например 1820).")
        return
    text = " ".join(args[1:]).strip()
    if not text:
        await send_to_context(update, context, "Текст напоминания не должен быть пустым.")
        return

    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    now_local = datetime.now(tz=user_tz)
    next_local = next_weekday_occurrence(now_local, t)
    next_utc = int(next_local.astimezone(UTC).timestamp())
    db: Db = context.application.bot_data["db"]
    created = now_utc_ts()
    rid = await db.add_weekdays(
        chat_id=ctx.chat_id, user_id=ctx.user_id, thread_id=ctx.thread_id,
        text=text, weekday_time_hhmm=hhmm,
        next_run_utc_ts=next_utc, created_at_utc_ts=created,
    )
    await wake_poller(context.application)
    logging.info(
        "add weekdays | id=%s chat_id=%s user_id=%s thread_id=%s hhmm=%s next_at=%s text=%r",
        rid, ctx.chat_id, ctx.user_id, ctx.thread_id, hhmm, next_local.isoformat(), text,
    )
    rows = await db.list_enabled_by_scope(ctx.chat_id, ctx.thread_id)
    pos = reminder_position(rows, rid)
    shown = f"{pos}" if pos is not None else f"{rid}"
    await send_to_context(
        update, context,
        f"Создано напоминание по будням №{shown} в {hhmm}. "
        f"Ближайшее: {next_local.strftime('%Y-%m-%d %H:%M')} ({user_tz.key})." + await _dup_suffix(db, ctx.user_id, text, rid),
        reply_markup=reminder_actions_kb(rid, text, include_hide=True),
    )
