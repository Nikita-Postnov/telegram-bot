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
from utils import safe_edit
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



# ─── Геопривязка ───
async def _ai_parse_geo_reminder(text: str) -> dict | None:
    """Анализирует текст и пытается извлечь упоминание места.

    Возвращает {"action_text": "купи хлеб", "place_query": "магазин"}
    или None если фраза не гео-зависимая.
    """
    import json
    from groq import AsyncGroq

    prompt = f"""Проанализируй текст напоминания. Если в нём упоминается МЕСТО — извлеки место, действие, тип триггера и опционально временное окно (когда напоминание разрешено сработать).

ВЕРНИ ТОЛЬКО JSON:
- Если ГЕО: {{"is_geo": true, "action": "...", "place": "...", "trigger": "enter"|"exit", "not_before": "HH:MM"|null, "not_after": "HH:MM"|null}}
- Если ВРЕМЕННАЯ: {{"is_geo": false}}
- Если непонятно: {{"is_geo": false}}

trigger:
- "enter" — когда ПРИДЁТ/БУДЕТ В месте (по умолчанию)
- "exit" — когда УЙДЁТ/ВЫЙДЕТ ИЗ места ("когда уйду из X", "когда выйду из Y", "когда покину Z")

not_before / not_after — границы времени суток (локальное время пользователя), null если без ограничения:
- "вечером" → not_before="18:00", not_after=null
- "утром" → not_before="06:00", not_after="11:00"
- "днём" → not_before="11:00", not_after="17:00"
- "после обеда" → not_before="14:00", not_after=null
- "после 18" / "не раньше 6 вечера" → not_before="18:00", not_after=null
- "до обеда" → not_before=null, not_after="13:00"

Примеры:
"купи хлеб когда буду в магазине" -> {{"is_geo": true, "action": "купи хлеб", "place": "магазин", "trigger": "enter", "not_before": null, "not_after": null}}
"полить цветы когда вернусь домой вечером" -> {{"is_geo": true, "action": "полить цветы", "place": "дом", "trigger": "enter", "not_before": "18:00", "not_after": null}}
"когда уйду с работы написать жене" -> {{"is_geo": true, "action": "написать жене", "place": "работа", "trigger": "exit", "not_before": null, "not_after": null}}
"когда буду дома утром позвонить бабушке" -> {{"is_geo": true, "action": "позвонить бабушке", "place": "дом", "trigger": "enter", "not_before": "06:00", "not_after": "11:00"}}
"когда буду дома но не раньше 6 вечера сделать зарядку" -> {{"is_geo": true, "action": "сделать зарядку", "place": "дом", "trigger": "enter", "not_before": "18:00", "not_after": null}}
"забрать вещи в химчистке" -> {{"is_geo": true, "action": "забрать вещи", "place": "химчистка", "trigger": "enter", "not_before": null, "not_after": null}}
"позвонить маме завтра в 18:00" -> {{"is_geo": false}}
"сделать отчёт через час" -> {{"is_geo": false}}

Текст: "{text}"
JSON:"""

    try:
        client = AsyncGroq(api_key=_GROQ_KEY_PATH.read_text(encoding="utf-8").strip(), timeout=45.0)
        resp = await client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=150,
            temperature=0,
        )
        raw = resp.choices[0].message.content.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
        data = json.loads(raw)
        if data.get("is_geo") and data.get("place") and data.get("action"):
            trig = data.get("trigger", "enter")
            if trig not in ("enter", "exit"):
                trig = "enter"
            import re as _re
            def _norm_hhmm(v):
                if not v or not isinstance(v, str):
                    return None
                v = v.strip()
                if not _re.fullmatch(r"\d{1,2}:\d{2}", v):
                    return None
                h, m = v.split(":")
                if not (0 <= int(h) < 24 and 0 <= int(m) < 60):
                    return None
                return f"{int(h):02d}:{int(m):02d}"
            return {
                "action_text": data["action"].strip(),
                "place_query": data["place"].strip(),
                "trigger_type": trig,
                "not_before": _norm_hhmm(data.get("not_before")),
                "not_after": _norm_hhmm(data.get("not_after")),
            }
    except Exception as e:
        log.warning("ai_parse_geo: %r", e)
    return None

async def _resolve_place(db, user_id: int, place_query: str) -> dict | None:
    """Найти координаты для запроса. Сначала в places, потом через Nominatim.

    Возвращает {"lat": float, "lon": float, "name": str} или None.
    """
    import re
    q_norm = place_query.strip().lower()
    _ENDINGS = ("ами","ями","ого","его","ому","ему","ыми","ими","ах","ях","ам","ям","ом","ем","ой","ей","ою","ею","ую","юю","ые","ие","ый","ий","ой","ая","яя","ое","ее","ы","и","а","я","у","ю","о","е")
    def _stem(w: str) -> str:
        for end in _ENDINGS:
            if len(w) > len(end) + 2 and w.endswith(end):
                return w[:-len(end)]
        return w
    words = [_stem(w) for w in re.findall(r"\w{3,}", q_norm)]

    # 1) Поиск в сохранённых местах (через async DB)
    all_places = await db.list_user_places(user_id)

    def _match(name_lc: str) -> bool:
        if q_norm and q_norm in name_lc:
            return True
        if words and any(w in name_lc for w in words):
            return True
        return False

    matches = [
        {"name": n, "lat": la, "lon": lo, "radius_m": r, "source": "saved"}
        for n, la, lo, r in all_places if _match(n.lower())
    ]

    # Точное совпадение по полному имени имеет приоритет (если "Дом" совпало точно — это оно)
    exact = [m for m in matches if m["name"].strip().lower() == q_norm]
    if exact:
        matches = exact

    # Последняя известная локация пользователя — пригодится и для приоритизации, и для Nominatim ниже
    loc = await db.get_user_last_location(user_id)

    if matches:
        if len(matches) == 1:
            return matches[0]
        # Несколько матчей: выбираем ближайший к текущей локации
        if loc:
            from geo_monitor_addon import haversine_m
            ulat, ulon = loc
            matches.sort(key=lambda m: haversine_m(ulat, ulon, m["lat"], m["lon"]))
            chosen = matches[0]
            log.info("resolve_place: %d matches, picked nearest %r (others: %s)",
                     len(matches), chosen["name"],
                     [m["name"] for m in matches[1:]])
            return chosen
        # Локации нет — самое короткое имя (более общее, типа "Дом" vs "Дом в Ногинске")
        chosen = min(matches, key=lambda m: len(m["name"]))
        log.info("resolve_place: %d matches, no user_location, picked shortest %r",
                 len(matches), chosen["name"])
        return chosen

    # 3) Поиск через Nominatim рядом с пользователем
    try:
        from places_addon import nominatim_search
        # Запрос с уточнением (если знаем где пользователь — добавим контекст в виде viewbox)
        results = nominatim_search(place_query, limit=1)
        if results:
            r = results[0]
            # Если есть локация юзера — выбираем ближайший
            if loc:
                import math
                ulat, ulon = loc
                best = None
                best_dist = float("inf")
                # Запросим больше и выберем ближайший
                more = nominatim_search(place_query, limit=5)
                for cand in more:
                    R = 6371000
                    p1 = math.radians(ulat); p2 = math.radians(cand["lat"])
                    dp = math.radians(cand["lat"] - ulat)
                    dl = math.radians(cand["lon"] - ulon)
                    a = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
                    d = 2 * R * math.asin(math.sqrt(a))
                    if d < best_dist:
                        best_dist = d
                        best = cand
                MAX_KM = 50
                if best and best_dist <= MAX_KM * 1000:
                    return {"name": best["name"][:50], "lat": best["lat"], "lon": best["lon"], "source": "nominatim", "distance_m": int(best_dist)}
                # если все кандидаты дальше MAX_KM — не возвращаем мусор
                log.info("nominatim: all candidates >%dkm, skip (best=%dм)", MAX_KM, int(best_dist) if best else -1)
                return None
            return {"name": r["name"][:50], "lat": r["lat"], "lon": r["lon"], "source": "nominatim"}
    except Exception as e:
        log.warning("resolve_place nominatim: %r", e)

    return None


async def _create_geo_reminder(update, context, action_text: str, place_query: str, trigger_type: str = "enter", not_before: str | None = None, not_after: str | None = None) -> bool:
    """Создаёт гео-напоминание. Возвращает True если создано."""
    user_id = update.effective_user.id
    ctx = _extract_context(update)
    log.info("geo_reminder: user=%s place_query=%r action=%r", user_id, place_query, action_text)
    db = context.application.bot_data["db"]
    place = await _resolve_place(db, user_id, place_query)
    if not place:
        await update.message.reply_text(
            f"❌ Не нашёл место «{place_query}». Сохрани его через /place_add или попробуй /place_search."
        )
        return False

    rid = await db.add_geo(
        chat_id=ctx.chat_id, user_id=user_id, thread_id=ctx.thread_id,
        text=action_text,
        geo_lat=place["lat"], geo_lon=place["lon"],
        geo_place_name=place["name"],
        geo_radius_m=place.get("radius_m") or 200,
        trigger_type=trigger_type,
        not_before_local_hhmm=not_before,
        not_after_local_hhmm=not_after,
        created_at_utc_ts=now_utc_ts(),
    )

    src_emoji = "💾" if place["source"] == "saved" else "🌍"
    dist_str = f" (~{place['distance_m']}м от тебя)" if place.get("distance_m") else ""
    if trigger_type == "exit":
        trig_label = "🚪➡️ При выходе из зоны"
        hint = "Сработает когда выйдешь из места."
    else:
        trig_label = "🚪⬅️ При входе в зону"
        hint = "Сработает когда подойдёшь к месту."
    if not_before and not_after:
        win_label = f"\n⏰ Окно: {not_before}–{not_after}"
    elif not_before:
        win_label = f"\n⏰ С {not_before}"
    elif not_after:
        win_label = f"\n⏰ До {not_after}"
    else:
        win_label = ""
    # Проверка свежести Live Location
    live_warning = ""
    try:
        import sqlite3 as _sq, time as _t
        _conn = _sq.connect("/root/telegram_bot/Data/reminders.db")
        try:
            row = _conn.execute(
                "SELECT updated_at, live_location_until FROM user_locations WHERE user_id = ?",
                (user_id,)
            ).fetchone()
        finally:
            _conn.close()
        now_ts = int(_t.time())
        if row is None:
            live_warning = "\n\n⚠️ <b>Live Location не активна.</b> Чтобы напоминание сработало, поделись своей геопозицией в этом чате (📎 → Геопозиция → Транслировать)."
        else:
            updated_at, live_until = row
            if not live_until or live_until <= now_ts:
                live_warning = "\n\n⚠️ <b>Live Location не активна.</b> Чтобы напоминание сработало, поделись своей геопозицией в этом чате (📎 → Геопозиция → Транслировать)."
            elif live_until - now_ts < 1800:  # < 30 мин до истечения
                mins_left = (live_until - now_ts) // 60
                live_warning = f"\n\n⏳ Live Location истекает через {mins_left} мин. Возможно стоит продлить."
    except Exception as _e:
        log.debug("live_location check failed: %r", _e)

    await update.message.reply_text(
        f"📍 <b>Гео-напоминание #{rid}</b>\n"
        f"{action_text}\n\n"
        f"{src_emoji} Место: {place['name']}{dist_str}\n"
        f"🎯 Радиус: {place.get('radius_m') or 200}м\n"
        f"{trig_label}{win_label}{live_warning}\n\n"
        f"<i>{hint} Шарь Live Location чтобы бот видел твою позицию.</i>",
        parse_mode="HTML",
    )
    return True


async def create_reminder_from_text(application, chat_id, user_id, thread_id, raw_text):
    """AI-парсинг свободного текста -> одноразовое напоминание. Возвращает (rid, dt_local, text)."""
    user_tz = _user_tz(application.bot_data, user_id)
    now_local = datetime.now(tz=user_tz)
    from groq import AsyncGroq
    client = AsyncGroq(api_key=_GROQ_KEY_PATH.read_text(encoding="utf-8").strip(), timeout=45.0)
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
    db = application.bot_data["db"]
    rid = await db.add_once(chat_id=chat_id, user_id=user_id, thread_id=thread_id,
                            text=text, next_run_utc_ts=dt_utc_ts, created_at_utc_ts=created)
    await wake_poller(application)
    return rid, dt_local, text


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

    # ─── Сначала проверяем — может это гео-напоминание ───
    try:
        geo = await _ai_parse_geo_reminder(raw_text)
        if geo:
            await _create_geo_reminder(
                update, context, geo["action_text"], geo["place_query"],
                trigger_type=geo.get("trigger_type", "enter"),
                not_before=geo.get("not_before"),
                not_after=geo.get("not_after"),
            )
            try:
                await msg.delete()
            except Exception:
                pass
            return
    except Exception as e:
        log.warning("geo check failed, falling back to time parse: %r", e)

    try:
        from groq import AsyncGroq
        client = AsyncGroq(api_key=_GROQ_KEY_PATH.read_text(encoding="utf-8").strip(), timeout=45.0)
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
        await safe_edit(msg, 
            f"Reminder created:\n{dt_display} ({user_tz.key})\n{text}",
            reply_markup=reminder_actions_kb(rid, text, include_hide=True))
    except json.JSONDecodeError:
        log.warning("remind parse failed: %s", raw_text)
        _err = "Could not parse. Try:\n/remind tomorrow at 9 call mom\n\nOr use /rem for exact format."
        try:
            await safe_edit(msg, _err)
        except Exception:
            await update.effective_message.reply_text(_err)
    except Exception as e:
        log.exception("remind error: %r", e)
        try:
            await safe_edit(msg, f"Error: {e}")
        except Exception:
            try:
                await update.effective_message.reply_text(f"⚠️ {e}")
            except Exception:
                pass


def setup(app: Application):
    app.add_handler(CommandHandler("remind", cmd_remind))
    log.info("remind_addon | registered: /remind")
