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

_LIVE_WARN_TS: dict[int, int] = {}
_LIVE_WARN_COOLDOWN_SEC = 6 * 3600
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


def _within_window(app, user_id: int, not_before: str | None, not_after: str | None) -> bool:
    """True если сейчас в локальном времени пользователя попадаем в окно [not_before..not_after].
    Если оба None — окно не задано, всегда True."""
    if not not_before and not not_after:
        return True
    try:
        from config import _user_tz
        from datetime import datetime
        tz = _user_tz(app.bot_data, user_id)
        now_local = datetime.now(tz=tz)
        cur = now_local.hour * 60 + now_local.minute
        def _to_min(s):
            h, m = s.split(":")
            return int(h) * 60 + int(m)
        nb = _to_min(not_before) if not_before else None
        na = _to_min(not_after) if not_after else None
        if nb is not None and na is not None:
            if nb <= na:
                return nb <= cur <= na
            return cur >= nb or cur <= na
        if nb is not None:
            return cur >= nb
        if na is not None:
            return cur <= na
        return True
    except Exception as e:
        log.warning("_within_window failed user=%d: %r", user_id, e)
        return True


async def _warn_stale_users(app, conn, now_ts: int) -> None:
    """Если у юзера есть активные гео-напоминания но Live Location устарела/нет — предупредить.
    Не чаще _LIVE_WARN_COOLDOWN_SEC."""
    try:
        rows = conn.execute(
            """SELECT DISTINCT r.user_id, r.chat_id, r.thread_id
               FROM reminders r
               WHERE r.kind = 'geo' AND r.enabled = 1"""
        ).fetchall()
        for user_id, chat_id, thread_id in rows:
            last = _LIVE_WARN_TS.get(user_id, 0)
            if now_ts - last < _LIVE_WARN_COOLDOWN_SEC:
                continue
            loc = conn.execute(
                "SELECT updated_at, live_location_until FROM user_locations WHERE user_id = ?",
                (user_id,)
            ).fetchone()
            stale = False
            if loc is None:
                stale = True
            else:
                updated_at, live_until = loc
                if not live_until or live_until <= now_ts:
                    stale = True
                elif now_ts - (updated_at or 0) > 600:
                    stale = True
            if stale:
                cnt = conn.execute(
                    "SELECT COUNT(*) FROM reminders WHERE user_id=? AND kind='geo' AND enabled=1",
                    (user_id,)
                ).fetchone()[0]
                kwargs = dict(
                    chat_id=chat_id,
                    text=(
                        f"⚠️ Live Location не активна, а у тебя {cnt} активн"
                        + ("ое гео-напоминание" if cnt == 1 else "ых гео-напоминания(й)")
                        + ". Чтобы они срабатывали, поделись геопозицией: 📎 → Геопозиция → Транслировать."
                    ),
                    parse_mode="HTML",
                )
                if thread_id:
                    kwargs["message_thread_id"] = thread_id
                try:
                    await app.bot.send_message(**kwargs)
                    _LIVE_WARN_TS[user_id] = now_ts
                    log.info("Live Location stale warn sent | user=%d cnt=%d", user_id, cnt)
                except Exception as e:
                    log.warning("Live warn failed user=%d: %r", user_id, e)
    except Exception as e:
        log.warning("_warn_stale_users failed: %r", e)


# ─── Фоновый монитор ───
async def _check_geo_reminders(app: Application) -> None:
    """Один проход проверки. Если кто-то в радиусе — отправить уведомление."""
    conn = sqlite3.connect(DB_PATH)
    try:
        # Берём пользователей с актуальной локацией (обновлено в последние 5 мин)
        now = int(time.time())
        # Проверяем юзеров с активными гео-напоминаниями но без свежей локации
        await _warn_stale_users(app, conn, now)
        users = conn.execute(
            """SELECT user_id, lat, lon FROM user_locations
               WHERE updated_at > ?""",
            (now - 300,),  # 5 минут — таймаут устаревания
        ).fetchall()

        for user_id, ulat, ulon in users:
            # Активные гео-напоминания этого пользователя
            rems = conn.execute(
                """SELECT id, text, geo_lat, geo_lon, geo_radius_m, geo_place_name,
                          chat_id, thread_id, trigger_type, was_in_zone,
                          not_before_local_hhmm, not_after_local_hhmm
                   FROM reminders
                   WHERE user_id = ? AND enabled = 1
                     AND geo_lat IS NOT NULL AND geo_lon IS NOT NULL""",
                (user_id,),
            ).fetchall()

            hits = []
            for (rid, text, glat, glon, radius, place_name,
                 chat_id, thread_id, trig, was_in,
                 not_before, not_after) in rems:
                dist = haversine_m(ulat, ulon, glat, glon)
                radius = radius or 200
                in_zone = 1 if dist <= radius else 0

                fired = False
                if trig == "enter" and in_zone == 1 and was_in == 0:
                    fired = True
                elif trig == "exit" and in_zone == 0 and was_in == 1:
                    fired = True

                # Проверка временного окна — если задано
                in_window = _within_window(app, user_id, not_before, not_after)
                if fired and not in_window:
                    log.info("Geo trigger (%s) #%d skipped: outside time window [%s..%s]",
                             trig, rid, not_before, not_after)
                    fired = False
                    # Состояние НЕ обновляем — так на следующем тике в нужное время
                    # переход состояния всё ещё будет виден
                    continue

                if fired:
                    hits.append((rid, text, place_name, dist, chat_id, thread_id, trig))
                    log.info("Geo trigger (%s): rem #%d, user=%d, dist=%.0fm",
                             trig, rid, user_id, dist)
                    conn.execute(
                        "UPDATE reminders SET enabled = ? WHERE id = ?",
                        (ENABLED_DISABLED, rid),
                    )
                else:
                    if in_zone != was_in:
                        conn.execute(
                            "UPDATE reminders SET was_in_zone = ? WHERE id = ?",
                            (in_zone, rid),
                        )
            if hits or any(True for _ in rems):
                conn.commit()
            if hits:
                await _trigger_reminders_batch(app, user_id, hits)
    finally:
        conn.close()


async def _trigger_reminders_batch(
    app: Application,
    user_id: int,
    hits: list,  # [(rid, text, place_name, dist, chat_id, thread_id), ...]
) -> None:
    """Отправить одно сообщение со всеми сработавшими напоминаниями."""
    if not hits:
        return
    if len(hits) == 1:
        rid, text, place_name, dist, chat_id, thread_id, trig = hits[0]
        await _trigger_reminder(app, user_id, rid, text, place_name, dist, chat_id, thread_id, trig)
        return

    # Несколько в радиусе — единое сообщение
    # Группируем по (chat_id, thread_id) на случай если у разных напоминаний разные чаты
    from collections import defaultdict
    by_chat = defaultdict(list)
    for hit in hits:
        rid, text, place_name, dist, chat_id, thread_id, trig = hit
        by_chat[(chat_id, thread_id)].append(hit)
    for (chat_id, thread_id), group in by_chat.items():
        if len(group) == 1:
            rid, text, place_name, dist, _, _, trig = group[0]
            await _trigger_reminder(app, user_id, rid, text, place_name, dist, chat_id, thread_id, trig)
            continue
        place_name = group[0][2] or "место"
        avg_dist = sum(h[3] for h in group) / len(group)
        lines = [f"🎯 <b>Гео-напоминания</b> · 📍 {place_name} · ~{avg_dist:.0f}м", ""]
        for rid, text, _, dist, _, _, _ in group:
            lines.append(f"• #{rid}: {text}")
        body = "\n".join(lines)
        kb_rows = [[
            InlineKeyboardButton(f"✅ #{rid}", callback_data=f"geo_done:{rid}")
            for rid, *_ in group[:4]
        ]]
        if len(group) > 4:
            kb_rows.append([
                InlineKeyboardButton(f"✅ #{rid}", callback_data=f"geo_done:{rid}")
                for rid, *_ in group[4:8]
            ])
        try:
            kwargs = dict(chat_id=chat_id, text=body,
            reply_markup=InlineKeyboardMarkup(kb_rows),
            parse_mode="HTML")
            if thread_id:
                kwargs["message_thread_id"] = thread_id
            await app.bot.send_message(**kwargs)
        except Exception as e:
            log.warning("Failed to send batch geo reminder to chat=%s thread=%s: %r",
                        chat_id, thread_id, e)


async def _trigger_reminder(
    app: Application,
    user_id: int,
    rid: int,
    text: str,
    place_name: Optional[str],
    distance_m: float,
    chat_id: Optional[int] = None,
    thread_id: Optional[int] = None,
    trigger_type: str = "enter",
) -> None:
    """Отправить уведомление с кнопками Сделано / Через час."""
    place_str = f"📍 {place_name}" if place_name else f"📍 место"
    if trigger_type == "exit":
        header = f"👋 <b>Уходишь от места</b>"
    else:
        header = f"🎯 <b>Подходишь к месту</b>"
    body = (
        f"{header}\n"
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
    target_chat = chat_id if chat_id is not None else user_id
    kwargs = dict(chat_id=target_chat, text=body, reply_markup=kb, parse_mode="HTML")
    if thread_id:
        kwargs["message_thread_id"] = thread_id
    try:
        await app.bot.send_message(**kwargs)
    except Exception as e:
        log.warning("Failed to send geo reminder #%d (chat=%s thread=%s): %r",
                    rid, target_chat, thread_id, e)


# ─── Callback кнопок ───
async def cb_geo_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data:
        return
    await q.answer()
    rid = int(q.data.split(":", 1)[1])
    marker = "✅ Отмечено как сделанное"
    if q.message and q.message.text and marker in q.message.text:
        return
    try:
        await q.edit_message_text(
            (q.message.text or "") + f"\n\n{marker}",
            parse_mode=None,
            reply_markup=None,
        )
    except Exception as e:
        log.debug("cb_geo_done edit failed (rid=%d): %r", rid, e)


async def cb_geo_snooze(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data:
        return
    await q.answer("⏰ Напомню через час")
    rid = int(q.data.split(":", 1)[1])
    marker_s = "🔄 Напомню через час"
    if q.message and q.message.text and marker_s in q.message.text:
        return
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
    try:
        await q.edit_message_text(
            (q.message.text or "") + f"\n\n{marker_s}",
            parse_mode=None,
            reply_markup=None,
        )
    except Exception as e:
        log.debug("cb_geo_snooze edit failed (rid=%d): %r", rid, e)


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
    # Обычные Location и первое сообщение Live Location
    app.add_handler(MessageHandler(filters.LOCATION, on_location))
    # Live Location updates (Telegram присылает их как edited_message каждые ~15-60с)
    app.add_handler(MessageHandler(
        filters.LOCATION & filters.UpdateType.EDITED_MESSAGE,
        on_location,
    ))
    # Callbacks
    # group=-1 чтобы pattern-matched callbacks матчили РАНЬШЕ общего on_callback в bot.py
    app.add_handler(CallbackQueryHandler(cb_geo_done, pattern=r"^geo_done:\d+$"), group=-1)
    app.add_handler(CallbackQueryHandler(cb_geo_snooze, pattern=r"^geo_snooze:\d+$"), group=-1)

    # Запуск фонового цикла (setup вызывается уже в работающем event loop)
    app.bot_data["geo_monitor_task"] = asyncio.create_task(_geo_loop(app))
    log.info("geo_monitor_addon | registered: location handler + 30s loop + callbacks")
