"""Этап 4: фоновый монитор гео-напоминаний.

- Принимает Telegram Live Location → обновляет user_locations
- Раз в 30 сек проверяет: попал ли пользователь в радиус гео-напоминания
- При срабатывании отправляет уведомление с кнопками
"""
from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import time
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, ContextTypes, MessageHandler, filters

from config import is_allowed

log = logging.getLogger("geo_monitor")
DB_PATH = "/root/telegram_bot/Data/reminders.db"
CHECK_INTERVAL_SEC = 30
ENABLED_DISABLED = 0  # совпадает с константой в db.py


# ─── Haversine ───
def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние между двумя точками в метрах."""
    R = 6371000  # радиус Земли, м
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


# ─── Live Location handler ───
async def on_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Принимает обычные Location и Live Location обновления."""
    msg = update.effective_message
    if not msg or not msg.location:
        return
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    loc = msg.location
    now = int(time.time())
    # Live Location: live_period — длительность шеринга в секундах
    live_until = None
    if loc.live_period:
        live_until = now + loc.live_period

    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            """INSERT INTO user_locations (user_id, lat, lon, updated_at, live_location_until)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                 lat=excluded.lat, lon=excluded.lon,
                 updated_at=excluded.updated_at,
                 live_location_until=excluded.live_location_until""",
            (user_id, loc.latitude, loc.longitude, now, live_until),
        )
        conn.commit()
    finally:
        conn.close()

    # Тихо обновили; ответим только на разовый Location, чтобы не спамить
    if not loc.live_period:
        await msg.reply_text(
            f"📍 Локация обновлена: {loc.latitude:.4f}, {loc.longitude:.4f}",
            disable_notification=True,
        )


# ─── Фоновый монитор ───
async def _check_geo_reminders(app: Application) -> None:
    """Один проход проверки. Если кто-то в радиусе — отправить уведомление."""
    conn = sqlite3.connect(DB_PATH)
    try:
        # Берём пользователей с актуальной локацией (обновлено в последние 5 мин)
        now = int(time.time())
        users = conn.execute(
            """SELECT user_id, lat, lon FROM user_locations
               WHERE updated_at > ?""",
            (now - 300,),  # 5 минут — таймаут устаревания
        ).fetchall()

        for user_id, ulat, ulon in users:
            # Активные гео-напоминания этого пользователя
            rems = conn.execute(
                """SELECT id, text, geo_lat, geo_lon, geo_radius_m, geo_place_name
                   FROM reminders
                   WHERE user_id = ? AND enabled = 1
                     AND geo_lat IS NOT NULL AND geo_lon IS NOT NULL""",
                (user_id,),
            ).fetchall()

            for rid, text, glat, glon, radius, place_name in rems:
                dist = haversine_m(ulat, ulon, glat, glon)
                radius = radius or 200
                if dist <= radius:
                    # Триггер!
                    log.info("Geo trigger: rem #%d, user=%d, dist=%.0fm", rid, user_id, dist)
                    await _trigger_reminder(app, user_id, rid, text, place_name, dist)
                    # Дисэйблим напоминание чтобы не повторялось
                    conn.execute(
                        "UPDATE reminders SET enabled = ? WHERE id = ?",
                        (ENABLED_DISABLED, rid),
                    )
                    conn.commit()
    finally:
        conn.close()


async def _trigger_reminder(
    app: Application,
    user_id: int,
    rid: int,
    text: str,
    place_name: Optional[str],
    distance_m: float,
) -> None:
    """Отправить уведомление с кнопками Сделано / Через час."""
    place_str = f"📍 {place_name}" if place_name else f"📍 место"
    body = (
        f"🎯 <b>Гео-напоминание</b>\n"
        f"{place_str} · {distance_m:.0f}м\n\n"
        f"{text}"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Сделано", callback_data=f"geo_done:{rid}"),
                InlineKeyboardButton("🔄 Через час", callback_data=f"geo_snooze:{rid}"),
            ]
        ]
    )
    try:
        await app.bot.send_message(
            chat_id=user_id, text=body, reply_markup=kb, parse_mode="HTML"
        )
    except Exception as e:
        log.warning("Failed to send geo reminder #%d to %d: %r", rid, user_id, e)


# ─── Callback кнопок ───
async def cb_geo_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data:
        return
    await q.answer()
    rid = int(q.data.split(":", 1)[1])
    # Уже дисэйблено в _check_geo_reminders, просто подтверждаем UI
    await q.edit_message_text(
        q.message.text + "\n\n✅ Отмечено как сделано", parse_mode=None
    )


async def cb_geo_snooze(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data:
        return
    await q.answer("⏰ Напомню через час")
    rid = int(q.data.split(":", 1)[1])
    # Реактивируем напоминание + ставим next_run через час
    conn = sqlite3.connect(DB_PATH)
    try:
        new_ts = int(time.time()) + 3600
        conn.execute(
            "UPDATE reminders SET enabled = 1, next_run_utc_ts = ? WHERE id = ?",
            (new_ts, rid),
        )
        conn.commit()
    finally:
        conn.close()
    await q.edit_message_text(
        q.message.text + "\n\n🔄 Напомню снова через час", parse_mode=None
    )


# ─── Фоновый цикл ───
async def _geo_loop(app: Application) -> None:
    log.info("geo_monitor loop started (interval=%ds)", CHECK_INTERVAL_SEC)
    while True:
        try:
            await asyncio.sleep(CHECK_INTERVAL_SEC)
            await _check_geo_reminders(app)
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("geo_monitor error: %r", e)


def setup(app: Application) -> None:
    # Handler для Location (обычные + Live)
    app.add_handler(MessageHandler(filters.LOCATION, on_location))
    # Callbacks
    app.add_handler(CallbackQueryHandler(cb_geo_done, pattern=r"^geo_done:\d+$"))
    app.add_handler(CallbackQueryHandler(cb_geo_snooze, pattern=r"^geo_snooze:\d+$"))

    # Запуск фонового цикла
    async def _start_loop(application):
        asyncio.create_task(_geo_loop(application))

    if app.post_init is None:
        app.post_init = _start_loop
    else:
        original = app.post_init

        async def _combined(application):
            await original(application)
            await _start_loop(application)

        app.post_init = _combined

    log.info("geo_monitor_addon | registered: location handler + 30s loop + callbacks")
