"""Маршруты между двумя точками: ORS + deeplinks Яндекс/Google + выбор из вариантов."""
import os
import re
import asyncio
import logging
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, CommandHandler, CallbackQueryHandler

log = logging.getLogger(__name__)
ORS_KEY_PATH = Path("/root/telegram_bot/Data/ors_key.txt")
MSK_LAT, MSK_LON = 55.7558, 37.6173
UA = "NPostnov-Bot/1.0"


def _load_key() -> str | None:
    try:
        return ORS_KEY_PATH.read_text(encoding="utf-8").strip() or None
    except Exception:
        return None


def _parse_args(text: str) -> tuple[str, str] | None:
    if not text:
        return None
    t = text.strip()
    for sep in ["→", "->", " до ", ";"]:
        if sep in t:
            a, b = t.split(sep, 1)
            a, b = a.strip(), b.strip()
            if a and b:
                return a, b
    if t.count(",") == 1:
        a, b = t.split(",", 1)
        a, b = a.strip(), b.strip()
        if a and b:
            return a, b
    return None


def _type_emoji(osm_key: str, osm_value: str) -> str:
    """Эмодзи по типу OSM-объекта."""
    if osm_key == "historic" or osm_value in ("castle", "fort", "memorial", "monument"):
        return "🏰"  # 🏰
    if osm_key == "tourism" and osm_value == "attraction":
        return "🏛"  # 🏛
    if osm_key == "office" and osm_value == "government":
        return "🏛"  # 🏛
    if osm_key == "amenity" and osm_value == "university":
        return "🎓"  # 🎓
    if osm_key == "amenity" and osm_value == "school":
        return "🏫"  # 🏫
    if osm_key == "tourism" and osm_value == "hotel":
        return "🏨"  # 🏨
    if osm_key == "tourism" and osm_value == "museum":
        return "🏛"  # 🏛
    if osm_key == "amenity" and osm_value == "restaurant":
        return "🍽"  # 🍽
    if osm_key == "amenity" and osm_value == "cafe":
        return "☕"  # ☕
    if osm_key == "amenity" and osm_value == "bar":
        return "🍻"  # 🍻
    if osm_key == "leisure" and osm_value == "park":
        return "🌳"  # 🌳
    if osm_key == "place":
        return "🏙"  # 🏙
    if osm_key == "highway" or osm_key == "street":
        return "🛣"  # 🛣
    if osm_key == "shop":
        return "🛒"  # 🛒
    return "📍"  # 📍


def _fmt_label(props: dict, fallback: str) -> str:
    """Расширенная метка: name + район/улица + город. С эмодзи по типу."""
    name = props.get("name") or fallback
    city = props.get("city")
    state = props.get("state")
    district = props.get("district")
    street = props.get("street")
    country = props.get("country") or ""
    emoji = _type_emoji(props.get("osm_key", ""), props.get("osm_value", ""))
    parts = [name]
    # Уточнение местности — улица или район
    if street and street != name:
        parts.append(street)
    elif district and district != name:
        parts.append(district)
    # Город
    if city and city != name and city not in parts:
        parts.append(city)
    elif not city and state and state != name and state not in parts:
        parts.append(state)
    # Страна (только если не Россия — у нас фокус на РФ)
    if country and country != "Россия" and country not in parts:
        parts.append(country)
    return f"{emoji} " + ", ".join(parts)


async def _photon_search(query: str, limit: int = 3) -> list[dict]:
    """Photon (komoot) — список топ-N вариантов."""
    import httpx
    url = "https://photon.komoot.io/api/"
    params = {"q": query, "limit": limit, "lat": MSK_LAT, "lon": MSK_LON}
    proxy = os.environ.get("ALL_PROXY")
    out = []
    try:
        async with httpx.AsyncClient(proxy=proxy, timeout=10.0,
                                      headers={"User-Agent": UA}) as cli:
            r = await cli.get(url, params=params)
            r.raise_for_status()
            data = r.json()
        for f in data.get("features", []):
            try:
                lon, lat = f["geometry"]["coordinates"]
                props = f.get("properties", {})
                out.append({
                    "lat": float(lat),
                    "lon": float(lon),
                    "display": _fmt_label(props, query),
                })
            except Exception:
                continue
    except Exception as e:
        log.warning("Photon %r failed: %r", query, e)
    return out


async def _resolve_options(user_id: int, name: str) -> tuple[list[dict], str]:
    """Возвращает (опции, источник).
    - 'place' если найдено в /places (1 опция)
    - 'geocoded' если Photon (1+ опций)
    - 'none' если ничего"""
    # 1. /places
    try:
        from places_addon import find_place_async
        place = await find_place_async(user_id, name)
        if place:
            return ([{"lat": place["lat"], "lon": place["lon"],
                      "display": place["name"]}], "place")
    except Exception as e:
        log.warning("find_place: %r", e)
    # 2. Photon
    opts = await _photon_search(name, limit=5)
    if opts:
        # Уникальные по округлённым координатам
        seen = set()
        uniq = []
        for o in opts:
            k = (round(o["lat"], 3), round(o["lon"], 3))
            if k in seen:
                continue
            seen.add(k)
            uniq.append(o)
        return (uniq, "geocoded")
    return ([], "none")


async def _ors_route(profile: str, a: dict, b: dict) -> dict | None:
    key = _load_key()
    if not key:
        return None
    import httpx
    url = f"https://api.openrouteservice.org/v2/directions/{profile}"
    headers = {"Authorization": key, "User-Agent": UA}
    body = {
        "coordinates": [[a["lon"], a["lat"]], [b["lon"], b["lat"]]],
        "instructions": False,
    }
    proxy = os.environ.get("ALL_PROXY")
    try:
        async with httpx.AsyncClient(proxy=proxy, timeout=15.0) as cli:
            r = await cli.post(url, json=body, headers=headers)
            r.raise_for_status()
            data = r.json()
        s = data["routes"][0]["summary"]
        return {"distance_m": s["distance"], "duration_s": s["duration"]}
    except Exception as e:
        log.warning("ORS %s: %r", profile, e)
        return None


def _fmt_dt(m: float, s: float) -> str:
    km = m / 1000
    if km >= 10:
        km_s = f"{km:.0f} км"
    elif km >= 1:
        km_s = f"{km:.1f} км"
    else:
        km_s = f"{int(m)} м"
    mins = int(round(s / 60))
    if mins < 60:
        t = f"{mins} мин"
    else:
        h = mins // 60
        rem = mins % 60
        t = f"{h}\u0447 {rem}\u043c" if rem else f"{h}\u0447"
    return f"{t} \u00b7 {km_s}"


def _yandex(a: dict, b: dict, rtt: str) -> str:
    return f"https://yandex.ru/maps/?rtext={a['lat']:.6f},{a['lon']:.6f}~{b['lat']:.6f},{b['lon']:.6f}&rtt={rtt}"


def _google(a: dict, b: dict, mode: str) -> str:
    return f"https://www.google.com/maps/dir/?api=1&origin={a['lat']:.6f},{a['lon']:.6f}&destination={b['lat']:.6f},{b['lon']:.6f}&travelmode={mode}"


async def _build_and_send(message, a: dict, b: dict):
    """Финальное сообщение с маршрутом."""
    auto_r, walk_r, bike_r = await asyncio.gather(
        _ors_route("driving-car", a, b),
        _ors_route("foot-walking", a, b),
        _ors_route("cycling-regular", a, b),
        return_exceptions=False,
    )
    lines = [
        "\U0001f5fa Маршрут",
        f"\U0001f4cd {a['display'][:60]}",
        f"\U0001f4cd {b['display'][:60]}",
        "",
    ]
    for label, r in [("\U0001f697 Авто", auto_r),
                     ("\U0001f6b6 Пешком", walk_r),
                     ("\U0001f6b2 Велик", bike_r)]:
        lines.append(f"{label}: {_fmt_dt(r['distance_m'], r['duration_s'])}" if r else f"{label}: \u2014")
    lines.append("")
    lines.append("\U0001f68c Общественный \u2014 открой в Яндекс.Картах \u2193")

    rows = [
        [InlineKeyboardButton("\U0001f697 Яндекс — авто", url=_yandex(a, b, "auto"))],
        [InlineKeyboardButton("\U0001f68c Яндекс — общественный", url=_yandex(a, b, "mt"))],
        [InlineKeyboardButton("\U0001f6b6 Яндекс — пешком", url=_yandex(a, b, "pd"))],
        [InlineKeyboardButton("\U0001f5fa Google Maps", url=_google(a, b, "driving"))],
    ]
    await message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


def _build_choice_kb(side: str, opts: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for i, o in enumerate(opts):
        rows.append([InlineKeyboardButton(o['display'][:70],
                                          callback_data=f"rt:{side}:{i}")])
    rows.append([InlineKeyboardButton("\u274c Отмена", callback_data="rt:cancel")])
    return InlineKeyboardMarkup(rows)


async def _advance_or_build(message, context, pending: dict):
    """Если ещё нужен выбор — показать. Если оба выбраны — построить."""
    if pending["a_chosen"] is None:
        await message.edit_text(
            f"\u2753 Уточни точку \u00abА\u00bb \u2014 «{pending['a_query']}»:",
            reply_markup=_build_choice_kb("a", pending["a_opts"]),
        )
        return
    if pending["b_chosen"] is None:
        await message.edit_text(
            f"\u2705 А: {pending['a_chosen']['display'][:60]}\n\n"
            f"\u2753 Уточни точку \u00abБ\u00bb \u2014 «{pending['b_query']}»:",
            reply_markup=_build_choice_kb("b", pending["b_opts"]),
        )
        return
    # Оба выбраны
    await message.edit_text(
        f"\U0001f5fa Считаю маршрут\u2026\n"
        f"\u2705 А: {pending['a_chosen']['display'][:60]}\n"
        f"\u2705 Б: {pending['b_chosen']['display'][:60]}"
    )
    await _build_and_send(message, pending["a_chosen"], pending["b_chosen"])
    context.user_data.pop("route_pending", None)


async def cmd_route(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    raw = " ".join(context.args) if context.args else ""
    parsed = _parse_args(raw)
    if not parsed:
        await update.message.reply_text(
            "\U0001f5fa Маршрут между двумя точками.\n\n"
            "Формат: /route ОТ \u2192 ДО\n\n"
            "Примеры:\n"
            "  /route Москва \u2192 Подольск\n"
            "  /route Дом \u2192 Работа (из /places)\n"
            "  /route Кремль до МГУ"
        )
        return
    a_name, b_name = parsed
    msg = await update.message.reply_text(f"\U0001f50d Ищу «{a_name}» и «{b_name}»\u2026")

    a_opts, _ = await _resolve_options(user.id, a_name)
    b_opts, _ = await _resolve_options(user.id, b_name)
    if not a_opts:
        await msg.edit_text(f"\u274c Не нашёл «{a_name}»")
        return
    if not b_opts:
        await msg.edit_text(f"\u274c Не нашёл «{b_name}»")
        return

    pending = {
        "a_query": a_name, "b_query": b_name,
        "a_opts": a_opts, "b_opts": b_opts,
        "a_chosen": a_opts[0] if len(a_opts) == 1 else None,
        "b_chosen": b_opts[0] if len(b_opts) == 1 else None,
    }
    context.user_data["route_pending"] = pending
    await _advance_or_build(msg, context, pending)


async def on_route_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data or not q.data.startswith("rt:"):
        return
    await q.answer()
    parts = q.data.split(":")
    if len(parts) < 2:
        return
    action = parts[1]
    if action == "cancel":
        context.user_data.pop("route_pending", None)
        await q.edit_message_text("\u274c Отменено")
        return
    pending = context.user_data.get("route_pending")
    if not pending:
        await q.edit_message_text("\u23f1 Сессия истекла. Запусти /route заново.")
        return
    if action not in ("a", "b") or len(parts) < 3:
        return
    try:
        idx = int(parts[2])
    except ValueError:
        return
    opts = pending[f"{action}_opts"]
    if idx < 0 or idx >= len(opts):
        return
    pending[f"{action}_chosen"] = opts[idx]
    await _advance_or_build(q.message, context, pending)


def register(app):
    app.add_handler(CommandHandler("route", cmd_route))
    # group=-1 чтобы наш callback сработал ДО общего bot_callbacks
    app.add_handler(CallbackQueryHandler(on_route_cb, pattern=r"^rt:"), group=-1)
