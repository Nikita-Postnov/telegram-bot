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


ALIASES_PATH = Path("/root/telegram_bot/Data/route_aliases.json")

# === Re-ranking: Photon отдаёт admin/landuse для коротких POI-запросов
# (например, "МГУ" -> centroid Раменок). Штрафуем admin, бустим POI.
SCORE_PENALTY = {
    ("place", "suburb"): -50,
    ("place", "quarter"): -50,
    ("place", "neighbourhood"): -50,
    ("place", "city_district"): -40,
    ("place", "district"): -35,
    ("place", "borough"): -30,
    ("place", "town"): -25,
    ("place", "village"): -25,
    ("place", "hamlet"): -25,
    ("place", "locality"): -20,
    ("place", "region"): -40,
    ("place", "state"): -50,
    ("place", "county"): -40,
    ("landuse", "residential"): -50,
    ("landuse", "commercial"): -30,
    ("landuse", "industrial"): -30,
    ("boundary", "administrative"): -40,
    ("boundary", "political"): -40,
}

SCORE_BOOST = {
    ("amenity", "university"): 60,
    ("amenity", "college"): 50,
    ("amenity", "school"): 30,
    ("amenity", "hospital"): 35,
    ("amenity", "library"): 30,
    ("amenity", "theatre"): 40,
    ("amenity", "cinema"): 30,
    ("amenity", "marketplace"): 30,
    ("amenity", "place_of_worship"): 35,
    ("amenity", "restaurant"): 15,
    ("amenity", "cafe"): 10,
    ("amenity", "bar"): 10,
    ("amenity", "pub"): 10,
    ("amenity", "townhall"): 35,
    ("amenity", "courthouse"): 30,
    ("amenity", "embassy"): 30,
    ("amenity", "fountain"): 20,
    ("tourism", "museum"): 60,
    ("tourism", "attraction"): 60,
    ("tourism", "monument"): 50,
    ("tourism", "artwork"): 35,
    ("tourism", "viewpoint"): 35,
    ("tourism", "theme_park"): 45,
    ("tourism", "gallery"): 40,
    ("tourism", "hotel"): 25,
    ("tourism", "zoo"): 40,
    ("historic", "monument"): 50,
    ("historic", "memorial"): 45,
    ("historic", "castle"): 60,
    ("historic", "fort"): 50,
    ("historic", "ruins"): 35,
    ("historic", "archaeological_site"): 35,
    ("historic", "church"): 40,
    ("leisure", "park"): 25,
    ("leisure", "stadium"): 40,
    ("leisure", "sports_centre"): 25,
    ("leisure", "garden"): 25,
    ("leisure", "nature_reserve"): 25,
    ("railway", "station"): 40,
    ("aeroway", "aerodrome"): 50,
    ("aeroway", "terminal"): 45,
    ("public_transport", "station"): 35,
    ("shop", "mall"): 30,
    ("shop", "department_store"): 25,
    ("office", "government"): 35,
}

_aliases_cache: dict[str, str] | None = None


_morph_analyzer = None
_morph_unavailable = False


def _get_morph():
    """Ленивая инициализация pymorphy3 анализатора. None если недоступен."""
    global _morph_analyzer, _morph_unavailable
    if _morph_unavailable:
        return None
    if _morph_analyzer is not None:
        return _morph_analyzer
    try:
        import pymorphy3
        _morph_analyzer = pymorphy3.MorphAnalyzer()
        log.info("pymorphy3 loaded for /route alias lemmatization")
    except Exception as e:
        log.warning("pymorphy3 unavailable: %r — лемматизация отключена", e)
        _morph_unavailable = True
        return None
    return _morph_analyzer


def _lemmatize_with(morph, text: str) -> str:
    """Лемматизирует фразу пословно с уже загруженным анализатором."""
    if not text:
        return text
    words = text.split()
    lemmas = []
    for w in words:
        try:
            lemmas.append(morph.parse(w)[0].normal_form)
        except Exception:
            lemmas.append(w)
    return " ".join(lemmas)


def _lemmatize(text: str) -> str:
    """Нормальная форма фразы. Без pymorphy — возвращает исходник."""
    morph = _get_morph()
    if morph is None:
        return text
    return _lemmatize_with(morph, text)


def _load_aliases() -> dict[str, str]:
    """Lazy-load aliases JSON. Returns {} on any failure.

    Если pymorphy3 доступен — словарь дополняется лемматизированными вариантами
    ключей (напр. для «большой театр» лемма та же, а для «третьяковка» появится
    «третьяковка», но для многословных алиасов с косвенными падежами — лемма
    отличается)."""
    global _aliases_cache
    if _aliases_cache is not None:
        return _aliases_cache
    import json as _j
    try:
        raw = _j.loads(ALIASES_PATH.read_text(encoding="utf-8"))
        result = {
            k.lower().strip(): v
            for k, v in raw.items()
            if not k.startswith("_")
        }
        morph = _get_morph()
        lemma_count = 0
        if morph is not None:
            augmented = {}
            for k, v in result.items():
                lemma = _lemmatize_with(morph, k)
                if lemma and lemma != k and lemma not in result:
                    augmented[lemma] = v
                    lemma_count += 1
            result.update(augmented)
        _aliases_cache = result
        log.info("route aliases loaded: %d raw + %d lemmas",
                 len(result) - lemma_count, lemma_count)
    except FileNotFoundError:
        _aliases_cache = {}
    except Exception as e:
        log.warning("aliases load: %r", e)
        _aliases_cache = {}
    return _aliases_cache


def _apply_alias(query: str) -> tuple[str, bool]:
    """Returns (expanded_query, alias_matched).

    Сначала точный матч. Если не нашли — пробуем лемматизированный запрос
    (напр. «кремля» → «кремль», «большого театра» → «большой театр»)."""
    aliases = _load_aliases()
    key = query.strip().lower()
    if key in aliases:
        return aliases[key], True
    lemma_key = _lemmatize(key)
    if lemma_key and lemma_key != key and lemma_key in aliases:
        log.info("alias via lemma: %r -> %r", key, lemma_key)
        return aliases[lemma_key], True
    return query, False


def _score_opt(opt: dict) -> float:
    """Photon-result score. Higher = POI-like, lower = admin/area."""
    key = opt.get("osm_key", "")
    val = opt.get("osm_value", "")
    score = float(SCORE_PENALTY.get((key, val), 0) + SCORE_BOOST.get((key, val), 0))
    if opt.get("name"):
        score += 5
    t = opt.get("type", "")
    if t in ("house", "street"):
        score += 5
    elif t in ("city", "region", "country", "locality", "district"):
        score -= 15
    return score


def _decide_chosen(opts: list, high_confidence: bool, raw_query: str):
    """Auto-pick top option, or return None to force user selection."""
    if not opts:
        return None
    if len(opts) == 1:
        return opts[0]
    if high_confidence:
        return opts[0]
    top = opts[0]
    top_score = top.get("_score", 0.0)
    second_score = opts[1].get("_score", 0.0) if len(opts) > 1 else top_score - 100
    gap = top_score - second_score
    word_count = len(raw_query.strip().split())
    if word_count <= 2:
        # Короткий запрос — форсим выбор, кроме случая абсолютного доминанта
        if top_score >= 30 and gap >= 30:
            return top
        return None
    # Длинный запрос — доверяем топу, если он не в минусе
    if top_score >= 0:
        return top
    return None


def _load_key() -> str | None:
    try:
        return ORS_KEY_PATH.read_text(encoding="utf-8").strip() or None
    except Exception:
        return None


def _strip_origin_prefix(s: str) -> str:
    """Снимает 'от/из/from' с начала фразы (для голосовых маршрутов)."""
    s = s.strip()
    low = s.lower()
    for prefix in ("от ", "из ", "from "):
        if low.startswith(prefix):
            return s[len(prefix):].strip()
    return s


def _parse_args(text: str) -> tuple[str, str] | None:
    if not text:
        return None
    t = text.strip()
    for sep in [" to ", " To ", " TO ", "→", "->", " до ", ";"]:
        if sep in t:
            a, b = t.split(sep, 1)
            a, b = _strip_origin_prefix(a), b.strip()
            if a and b:
                return a, b
    if t.count(",") == 1:
        a, b = t.split(",", 1)
        a, b = _strip_origin_prefix(a), b.strip()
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


async def _photon_one(query: str, limit: int = 5) -> list[dict]:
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
                    "osm_key": props.get("osm_key", ""),
                    "osm_value": props.get("osm_value", ""),
                    "type": props.get("type", ""),
                    "name": props.get("name", ""),
                })
            except Exception:
                continue
    except Exception as e:
        log.warning("Photon %r failed: %r", query, e)
    return out


async def _photon_search(query: str, limit: int = 5) -> list[dict]:
    """Двойной запрос: оригинал + '+ Москва' для коротких. Слив с дедупликацией."""
    queries = [query]
    ql = query.lower()
    if len(query.split()) <= 2 and "москва" not in ql and "moscow" not in ql:
        queries.append(f"{query} Москва")
    results = await asyncio.gather(*[_photon_one(q, limit) for q in queries])
    seen, merged = set(), []
    for lst in results:
        for o in lst:
            k = (round(o["lat"], 3), round(o["lon"], 3))
            if k in seen:
                continue
            seen.add(k)
            merged.append(o)
    return merged[:limit + 2]


async def _resolve_options(user_id: int, name: str) -> tuple[list[dict], bool]:
    """Возвращает (опции, high_confidence).

    high_confidence=True если найдено в /places ИЛИ успешно сработал алиас.
    Опции отсортированы по убыванию _score (POI > admin/area)."""
    # 1. /places — оригинальный запрос
    try:
        from places_addon import find_place_async
        place = await find_place_async(user_id, name)
        if place:
            return ([{
                "lat": place["lat"],
                "lon": place["lon"],
                "display": place["name"],
                "_score": 999.0,
            }], True)
    except Exception as e:
        log.warning("find_place: %r", e)
    # 2. Алиас → расширенный запрос для Photon
    expanded, alias_used = _apply_alias(name)
    if alias_used:
        log.info("route alias: %r -> %r", name, expanded)
    # 3. Photon (+ фолбэк на оригинал, если алиас дал пусто)
    opts = await _photon_search(expanded, limit=5)
    effective_hc = alias_used
    if not opts and alias_used:
        log.info("alias gave 0 results, retrying with original %r", name)
        opts = await _photon_search(name, limit=5)
        effective_hc = False
    if not opts:
        return ([], False)
    # Дедуп по округлённым координатам + скоринг
    seen = set()
    uniq = []
    for o in opts:
        k = (round(o["lat"], 3), round(o["lon"], 3))
        if k in seen:
            continue
        seen.add(k)
        o["_score"] = _score_opt(o)
        uniq.append(o)
    # POI/landmark наверх, admin/area вниз
    uniq.sort(key=lambda x: x["_score"], reverse=True)
    return (uniq, effective_hc)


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
            "Формат: /route ОТ to ДО\n\n"
            "Примеры:\n"
            "  /route Москва to Подольск\n"
            "  /route Дом to Работа (из /places)\n"
            "  /route Кремль до МГУ"
        )
        return
    a_name, b_name = parsed
    msg = await update.message.reply_text(f"\U0001f50d Ищу «{a_name}» и «{b_name}»\u2026")

    a_opts, a_hc = await _resolve_options(user.id, a_name)
    b_opts, b_hc = await _resolve_options(user.id, b_name)
    if not a_opts:
        await msg.edit_text(f"\u274c Не нашёл «{a_name}»")
        return
    if not b_opts:
        await msg.edit_text(f"\u274c Не нашёл «{b_name}»")
        return

    pending = {
        "a_query": a_name, "b_query": b_name,
        "a_opts": a_opts, "b_opts": b_opts,
        "a_chosen": _decide_chosen(a_opts, a_hc, a_name),
        "b_chosen": _decide_chosen(b_opts, b_hc, b_name),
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


async def cmd_route_alias_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/route_alias_add ключ | расширенный запрос — добавить/обновить алиас."""
    raw = " ".join(context.args) if context.args else ""
    if "|" not in raw:
        await update.message.reply_text(
            "\U0001f4d6 Формат:\n"
            "/route_alias_add <ключ> | <расширенный запрос>\n\n"
            "Пример:\n"
            "/route_alias_add бкл | Большая кольцевая линия метро Москва"
        )
        return
    key, expanded = raw.split("|", 1)
    key = key.strip().lower()
    expanded = expanded.strip()
    if not key or not expanded:
        await update.message.reply_text("\u274c Ключ и значение не должны быть пустыми")
        return
    if key.startswith("_"):
        await update.message.reply_text("\u274c Ключи на _ зарезервированы")
        return
    if len(key) > 100 or len(expanded) > 300:
        await update.message.reply_text("\u274c Слишком длинно (max 100/300)")
        return
    import json
    try:
        data = json.loads(ALIASES_PATH.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    is_update = key in data
    data[key] = expanded
    with ALIASES_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    global _aliases_cache
    _aliases_cache = None
    action = "обновлён" if is_update else "добавлен"
    await update.message.reply_text(f"\u2705 Алиас {action}:\n«{key}» \u2192 «{expanded}»")


async def cmd_route_alias_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/route_alias_del ключ — удалить алиас."""
    raw = " ".join(context.args) if context.args else ""
    key = raw.strip().lower()
    if not key:
        await update.message.reply_text("Формат: /route_alias_del <ключ>")
        return
    import json
    try:
        data = json.loads(ALIASES_PATH.read_text(encoding="utf-8"))
    except Exception:
        await update.message.reply_text("\u274c Файл алиасов не найден")
        return
    if key not in data:
        await update.message.reply_text(f"\u274c Алиас «{key}» не найден")
        return
    val = data.pop(key)
    with ALIASES_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    global _aliases_cache
    _aliases_cache = None
    await update.message.reply_text(f"\U0001f5d1 Удалён: «{key}» (был \u2192 «{val}»)")


async def cmd_route_aliases(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/route_aliases — список всех алиасов."""
    import json
    try:
        data = json.loads(ALIASES_PATH.read_text(encoding="utf-8"))
    except Exception:
        await update.message.reply_text("\u274c Файл алиасов пуст или не найден")
        return
    aliases = {k: v for k, v in data.items() if not k.startswith("_")}
    if not aliases:
        await update.message.reply_text("Алиасов нет")
        return
    lines = [f"\U0001f4da Алиасы /route ({len(aliases)}):", ""]
    for k in sorted(aliases.keys()):
        lines.append(f"• {k} \u2192 {aliases[k]}")
    msg = "\n".join(lines)
    if len(msg) > 4000:
        for i in range(0, len(msg), 4000):
            await update.message.reply_text(msg[i:i+4000])
    else:
        await update.message.reply_text(msg)


def register(app):
    app.add_handler(CommandHandler("route", cmd_route))
    app.add_handler(CommandHandler("route_alias_add", cmd_route_alias_add))
    app.add_handler(CommandHandler("route_alias_del", cmd_route_alias_del))
    app.add_handler(CommandHandler("route_aliases", cmd_route_aliases))
    # group=-1 чтобы наш callback сработал ДО общего bot_callbacks
    app.add_handler(CallbackQueryHandler(on_route_cb, pattern=r"^rt:"), group=-1)
