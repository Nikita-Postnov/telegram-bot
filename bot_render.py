"""
bot_render.py
"""
from __future__ import annotations
import re
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from config import (
    TZ, ENABLED_ACTIVE, ENABLED_PAUSED,
    KIND_ONCE, KIND_EVERY, KIND_WEEKDAYS, KIND_WEEKLY,
    KIND_MONTHLY, KIND_YEARLY, KIND_MULTI_WEEKLY, KIND_GEO,
)
from utils import (
    RU_MONTHS_GEN, _format_interval, utc_ts_to_local_str,
    decode_weekly_spec, decode_monthly_spec,
    decode_yearly_spec, decode_multi_weekly_spec,
)
from db import ReminderRow

RU_WD_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def render_kind(r: ReminderRow) -> str:
    if r.kind == KIND_GEO:
        place = r.geo_place_name or "?"
        if r.trigger_type == "exit":
            label = f"🚪➡️ из «{place}»"
        else:
            label = f"🚪⬅️ «{place}»"
        if r.geo_radius_m and r.geo_radius_m != 200:
            label += f" · 🎯{r.geo_radius_m}м"
        if r.not_before_local_hhmm and r.not_after_local_hhmm:
            label += f" · ⏰{r.not_before_local_hhmm}–{r.not_after_local_hhmm}"
        elif r.not_before_local_hhmm:
            label += f" · ⏰с {r.not_before_local_hhmm}"
        elif r.not_after_local_hhmm:
            label += f" · ⏰до {r.not_after_local_hhmm}"
        return label
    if r.kind == KIND_ONCE:
        return "once"
    if r.kind == KIND_EVERY:
        interval_str = _format_interval(r.interval_seconds) if r.interval_seconds else "?"
        return f"каждые {interval_str}"
    if r.kind == KIND_WEEKDAYS:
        return f"будни {r.weekday_time_hhmm}"
    if r.kind == KIND_WEEKLY and r.weekday_time_hhmm:
        try:
            wd, t = decode_weekly_spec(r.weekday_time_hhmm)
            return f"еженед {RU_WD_NAMES[wd]} {t.strftime('%H:%M')}"
        except ValueError:
            return f"weekly {r.weekday_time_hhmm}"
    if r.kind == KIND_MONTHLY and r.weekday_time_hhmm:
        try:
            day, t = decode_monthly_spec(r.weekday_time_hhmm)
            return f"ежемес {day}-е {t.strftime('%H:%M')}"
        except ValueError:
            return f"monthly {r.weekday_time_hhmm}"
    if r.kind == KIND_YEARLY and r.weekday_time_hhmm:
        try:
            month, day, t = decode_yearly_spec(r.weekday_time_hhmm)
            return f"ежегод {day} {RU_MONTHS_GEN.get(month, '?')} {t.strftime('%H:%M')}"
        except ValueError:
            return f"yearly {r.weekday_time_hhmm}"
    if r.kind == KIND_MULTI_WEEKLY and r.weekday_time_hhmm:
        try:
            wds, t = decode_multi_weekly_spec(r.weekday_time_hhmm)
            wd_str = ",".join(RU_WD_NAMES[w] for w in wds)
            return f"еженед {wd_str} {t.strftime('%H:%M')}"
        except ValueError:
            return f"multi_weekly {r.weekday_time_hhmm}"
    return r.kind


def render_rows_with_numbers(
    rows: list[ReminderRow],
    limit: int,
    tz: ZoneInfo = TZ,
    start: int = 1,
) -> str:
    lines: list[str] = []
    for i, r in enumerate(rows[:limit], start=start):
        tid = f", topic={r.thread_id}" if r.thread_id is not None else ""
        full_text = re.sub(r"\s+", " ", r.text.strip()) or "Без текста"
        if r.kind == KIND_GEO:
            head = f"{i}) 📍 ({render_kind(r)}{tid})"
        else:
            head = f"{i}) [{utc_ts_to_local_str(r.next_run_utc_ts, tz)}] ({render_kind(r)}{tid})"
        pause_until = getattr(r, "pause_until_utc_ts", None)
        if r.enabled == ENABLED_PAUSED and pause_until:
            head += f" · ⏸ до {utc_ts_to_local_str(pause_until, tz)}"
        lines.append(f"{head}\n   {full_text}")
    return "\n".join(lines)


def reminder_position(rows: list[ReminderRow], reminder_id: int) -> Optional[int]:
    for i, r in enumerate(rows, start=1):
        if r.id == reminder_id:
            return i
    return None


def build_rows_kb_numbered(rows: list[ReminderRow], limit: int = 10, start: int = 1) -> Optional[InlineKeyboardMarkup]:
    kb_rows: list[list[InlineKeyboardButton]] = []
    for i, r in enumerate(rows[:limit], start=start):
        kb_rows.append([
            InlineKeyboardButton(f"🗑 {i}", callback_data=f"del:{r.id}"),
            InlineKeyboardButton(f"⏸ {i}", callback_data=f"pause:{r.id}"),
            InlineKeyboardButton(f"📅 {i}", callback_data=f"pause_until:{r.id}"),
            InlineKeyboardButton(f"✏️ {i}", callback_data=f"edit:{r.id}"),
        ])
        # Сдвиги времени бессмысленны для гео-напоминаний — пропускаем
        if r.kind != KIND_GEO:
            kb_rows.append([
                InlineKeyboardButton("−10м", callback_data=f"shift:{r.id}:-600"),
                InlineKeyboardButton("+10м", callback_data=f"shift:{r.id}:600"),
                InlineKeyboardButton("−1м", callback_data=f"shift:{r.id}:-60"),
                InlineKeyboardButton("+1м", callback_data=f"shift:{r.id}:60"),
            ])
    return InlineKeyboardMarkup(kb_rows) if kb_rows else None

def build_mixed_rows_kb_numbered(
    active_rows: list[ReminderRow],
    paused_rows: list[ReminderRow],
    active_limit: int = 10,
    paused_limit: int = 10,
) -> Optional[InlineKeyboardMarkup]:
    kb_rows: list[list[InlineKeyboardButton]] = []

    for i, r in enumerate(active_rows[:active_limit], start=1):
        kb_rows.append([
            InlineKeyboardButton(f"🗑 {i}", callback_data=f"del:{r.id}"),
            InlineKeyboardButton(f"⏸ {i}", callback_data=f"pause:{r.id}"),
            InlineKeyboardButton(f"📅 {i}", callback_data=f"pause_until:{r.id}"),
            InlineKeyboardButton(f"✏️ {i}", callback_data=f"edit:{r.id}"),
        ])
        if r.kind != KIND_GEO:
            kb_rows.append([
                InlineKeyboardButton("−10м", callback_data=f"shift:{r.id}:-600"),
                InlineKeyboardButton("+10м", callback_data=f"shift:{r.id}:600"),
                InlineKeyboardButton("−1м", callback_data=f"shift:{r.id}:-60"),
                InlineKeyboardButton("+1м", callback_data=f"shift:{r.id}:60"),
            ])

    for i, r in enumerate(paused_rows[:paused_limit], start=1):
        kb_rows.append([
            InlineKeyboardButton(f"▶️ {i}", callback_data=f"resume:{r.id}"),
            InlineKeyboardButton(f"🗑 {i}", callback_data=f"del:{r.id}"),
            InlineKeyboardButton(f"✏️ {i}", callback_data=f"edit:{r.id}"),
        ])

    return InlineKeyboardMarkup(kb_rows) if kb_rows else None

def reminder_actions_kb(
    reminder_id: int,
    reminder_text: str,
    enabled: int = ENABLED_ACTIVE,
    *,
    include_hide: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]]

    if enabled == ENABLED_PAUSED:
        rows = [
            [
                InlineKeyboardButton("🗑 Удалить", callback_data=f"del:{reminder_id}"),
                InlineKeyboardButton("▶️ Возобновить", callback_data=f"resume:{reminder_id}"),
            ],
            [
                InlineKeyboardButton("✏️ Текст", callback_data=f"edit:{reminder_id}"),
                InlineKeyboardButton("🕐 Время", callback_data=f"edittime:{reminder_id}"),
            ],
        ]
    else:
        rows = [
            [
                InlineKeyboardButton("🗑 Удалить", callback_data=f"del:{reminder_id}"),
                InlineKeyboardButton("⏸ Пауза", callback_data=f"pause:{reminder_id}"),
                InlineKeyboardButton("📅 До даты", callback_data=f"pause_until:{reminder_id}"),
            ],
            [
                InlineKeyboardButton("✏️ Текст", callback_data=f"edit:{reminder_id}"),
                InlineKeyboardButton("🕐 Время", callback_data=f"edittime:{reminder_id}"),
            ],
            [
                InlineKeyboardButton("− 1 час", callback_data=f"shift:{reminder_id}:-3600"),
                InlineKeyboardButton("+ 1 час", callback_data=f"shift:{reminder_id}:3600"),
            ],
            [
                InlineKeyboardButton("− 10 мин", callback_data=f"shift:{reminder_id}:-600"),
                InlineKeyboardButton("+ 10 мин", callback_data=f"shift:{reminder_id}:600"),
            ],
            [
                InlineKeyboardButton("− 1 мин", callback_data=f"shift:{reminder_id}:-60"),
                InlineKeyboardButton("+ 1 мин", callback_data=f"shift:{reminder_id}:60"),
            ],
            [
                InlineKeyboardButton("− 1 день", callback_data=f"shift:{reminder_id}:-86400"),
                InlineKeyboardButton("+ 1 день", callback_data=f"shift:{reminder_id}:86400"),
            ],
        ]

    if include_hide:
        rows.append([
            InlineKeyboardButton("🙈 Скрыть", callback_data=f"hide_confirm:{reminder_id}"),
        ])

    return InlineKeyboardMarkup(rows)


def fired_reminder_kb(reminder_id: int, is_recurring: bool) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("5м.", callback_data=f"snooze:{reminder_id}:300"),
            # Постнов Никита
            # Быстрый перенос уведомления на десять минут.
            InlineKeyboardButton("10м.", callback_data=f"snooze:{reminder_id}:600"),
            InlineKeyboardButton("15м.", callback_data=f"snooze:{reminder_id}:900"),
            InlineKeyboardButton("30м.", callback_data=f"snooze:{reminder_id}:1800"),
            InlineKeyboardButton("1ч.", callback_data=f"snooze:{reminder_id}:3600"),
            InlineKeyboardButton("3ч.", callback_data=f"snooze:{reminder_id}:10800"),
        ],
        [
            InlineKeyboardButton("🌅 Завтра 9:00",  callback_data=f"snooze_tomorrow:{reminder_id}:9"),
            InlineKeyboardButton("🌆 Завтра 14:00", callback_data=f"snooze_tomorrow:{reminder_id}:14"),
            InlineKeyboardButton("🌙 Завтра 20:00", callback_data=f"snooze_tomorrow:{reminder_id}:20"),
        ],
        [
            InlineKeyboardButton("⏱ Указать минуты", callback_data=f"snooze_custom:{reminder_id}"),
            # Постнов Никита
            # Перенос на произвольную дату через существующий обработчик.
            InlineKeyboardButton("📅 Перенести", callback_data=f"edittime:{reminder_id}"),
        ],
    ]
    rows.append([InlineKeyboardButton("✅ Сделано", callback_data=f"dismiss:{reminder_id}")])
    return InlineKeyboardMarkup(rows)


def _bot_build_today_text(now_local: datetime) -> str:
    date_str = now_local.strftime("%d.%m.%Y")
    return "\n".join([
        date_str, "",
        "До созвона:",
        "1.", "2.", "3.", "4.", "5.", "",
        "После созвона:",
        "1.", "2.", "3.", "4.", "5.",
    ])
