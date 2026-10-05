"""Маршруты между двумя точками: ORS + deeplinks Яндекс/Google + выбор из вариантов."""
import os
import re
import asyncio
import logging
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from utils import safe_edit
from telegram.ext import ContextTypes, CommandHandler, CallbackQueryHandler, MessageHandler, filters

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


def _lemmatize(text: str) -> str:
    """Нормальная форма фразы (через shared lemma_utils)."""
    from lemma_utils import lemmatize_text
    return lemmatize_text(text)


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
        from lemma_utils import lemmatize_text
        augmented = {}
        lemma_count = 0
        for k, v in result.items():
            lemma = lemmatize_text(k)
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


def _backup_aliases():
    """Снимок aliases JSON перед записью. Хранит до 10 последних."""
    if not ALIASES_PATH.exists():
        return None
    import shutil
    import datetime
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = ALIASES_PATH.with_name(f"{ALIASES_PATH.name}.bak.{ts}")
    try:
        shutil.copy2(ALIASES_PATH, bak)
    except Exception as e:
        log.warning("aliases backup failed: %r", e)
        return None
    log.info("aliases backup: %s", bak.name)
    backups = sorted(
        ALIASES_PATH.parent.glob(f"{ALIASES_PATH.name}.bak.*"),
        reverse=True,
    )
    for old in backups[10:]:
        try:
            old.unlink()
        except Exception:
            pass
    return bak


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


_ADDR_MARKERS = (
    "улиц", "ул.",
    "пр-т", "пр-кт", "проспект",
    "переулк", "пер.",
    "шоссе", "ш.",
    "наб.", "набережн",
    "пл.", "площад",
    "бульвар", "б-р",
    "корп.", "корпус",
    "стр.", "строени",
)


def _is_address_query(s: str) -> bool:
    """True если запрос содержит маркеры структурированного адреса.

    Подстрочные маркеры покрывают склонённые формы («улица»/«улицы»/«улице»).
    Также детектит паттерны «д. 28» / «дом 28»."""
    s_lower = s.lower()
    if any(m in s_lower for m in _ADDR_MARKERS):
        return True
    import re as _re
    if _re.search(r"\bд\.?\s*\d", s_lower, _re.UNICODE):
        return True
    if _re.search(r"\bдом\s+\d", s_lower, _re.UNICODE):
        return True
    # Слово (3+ букв) + число — "Тверская 1", "Доброслободская 5 стр 2", "Революции 1905"
    if _re.search(r"\b[а-яё][а-яё-]{2,}\s+\d", s_lower, _re.UNICODE):
        return True
    return False


def _decide_chosen(opts: list, high_confidence: bool, raw_query: str):
    """Auto-pick top option, or return None to force user selection."""
    if not opts:
        return None
    if len(opts) == 1:
        return opts[0]
    # Адресный запрос:
    # - Если опции от Pelias (structured geocoder) — берём топ, он точный
    # - Если от Photon — форсим ручной выбор (Photon ненадёжен на адресах)
    if _is_address_query(raw_query):
        if opts and opts[0].get("_source") == "pelias":
            return opts[0]
        return None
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


_COORD_RE = re.compile(r'^(-?\d{1,3}\.\d+)\s*[,;\s]\s*(-?\d{1,3}\.\d+)$')

def _try_parse_coords(name: str):
    """Возвращает (lat, lon) если строка похожа на координаты, иначе None.

    Принимает: '55.75,37.61', '55.75, 37.61', '55.75 37.61'.
    Требует точку как десятичный разделитель — чтобы не путать с обычными названиями."""
    s = name.strip()
    m = _COORD_RE.match(s)
    if not m:
        return None
    try:
        lat = float(m.group(1))
        lon = float(m.group(2))
    except ValueError:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return (lat, lon)


_HERE_ALIASES = {
    "тут", "здесь", "сейчас", "тута",
    "here", "current",
    "от меня", "моя точка", "моё место", "мое место",
    "мое местоположение", "моё местоположение",
}

def _is_here_alias(s: str) -> bool:
    return s.strip().lower() in _HERE_ALIASES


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
    parts = t.split()
    if len(parts) == 2:
        return _strip_origin_prefix(parts[0]), parts[1].strip()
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
    """Photon (komoot) — список топ-N вариантов. С SQLite-кэшем (TTL 30 дней)."""
    import httpx
    cache_key = f"{query}|{limit}"
    try:
        import geocode_cache
        cached = geocode_cache.get("photon", cache_key)
        if cached is not None:
            log.debug("photon cache hit: %r", query)
            return cached
    except Exception:
        pass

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

    # Кэшируем только непустой успешный результат
    if out:
        try:
            import geocode_cache
            geocode_cache.put("photon", cache_key, out)
        except Exception:
            pass
    return out


def _normalize_address(s: str) -> str:
    """Чистит адрес для Pelias: «г./ул./д./пр-т» и пр. сокращения.

    Pelias-search лучше работает со строкой типа «Изюмская улица 28 Москва»,
    чем «г. Москва, ул. Изюмская, д. 28»."""
    import re as _re
    s = _re.sub(r"\bг\.\s*", "", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bул\.\s*", "", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bпр-?т\.?\s*", "", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bпр-?кт\.?\s*", "", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bпер\.\s*", "", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bш\.\s*", "", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bнаб\.\s*", "", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bпл\.\s*", "", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bб-р\s*", "", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bд\.\s*(\d)", r"\1", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bдом\s+(\d)", r"\1", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bкорп\.\s*", "к", s, flags=_re.IGNORECASE)
    s = _re.sub(r"\bстр\.\s*", "с", s, flags=_re.IGNORECASE)
    s = _re.sub(r"[,;]+", " ", s)
    s = _re.sub(r"\s+", " ", s).strip()
    return s


async def _pelias_search(query: str, limit: int = 5) -> list[dict]:
    """ORS Pelias — точнее Photon на структурированных русских адресах.

    Возвращает ТОЛЬКО результаты с layer=address (конкретные дома).
    Используется только для address-like запросов (см. _is_address_query).
    С SQLite-кэшем (TTL 30 дней)."""
    key = _load_key()
    if not key:
        return []
    import httpx
    normalized = _normalize_address(query)
    if not normalized:
        return []
    cache_key = f"{normalized}|{limit}"
    try:
        import geocode_cache
        cached = geocode_cache.get("pelias", cache_key)
        if cached is not None:
            log.debug("pelias cache hit: %r", normalized)
            return cached
    except Exception:
        pass

    url = "https://api.openrouteservice.org/geocode/search"
    params = {
        "api_key": key,
        "text": normalized,
        "boundary.country": "RU",
        "focus.point.lat": MSK_LAT,
        "focus.point.lon": MSK_LON,
        "size": limit,
    }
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
                props = f.get("properties", {})
                if props.get("layer") != "address":
                    continue  # отбрасываем locality/region — для маршрута не годятся
                lon, lat = f["geometry"]["coordinates"]
                label = (props.get("label") or normalized)[:80]
                out.append({
                    "lat": float(lat),
                    "lon": float(lon),
                    "display": f"\U0001f3e0 {label}",
                    "osm_key": "building",
                    "osm_value": "house",
                    "type": "house",
                    "name": label,
                    "_source": "pelias",
                })
            except Exception:
                continue
    except Exception as e:
        log.warning("Pelias %r failed: %r", query, e)

    if out:
        try:
            import geocode_cache
            geocode_cache.put("pelias", cache_key, out)
        except Exception:
            pass
    return out


async def _dadata_forward(query: str, limit: int = 5) -> list[dict]:
    """DaData forward-geocoding — точнее Pelias/Photon на русских адресах.

    /suggest/address (нужен только Token, не Secret). Free tier 10000/день.
    Возвращает только candidates с geo_lat/geo_lon (regions/cities без точки отбрасываем)."""
    try:
        key = Path("/root/telegram_bot/Data/dadata_key.txt").read_text(encoding="utf-8").strip()
    except Exception:
        return []
    if not key:
        return []
    import httpx
    normalized = _normalize_address(query)
    if not normalized:
        return []
    cache_key = f"{normalized}|{limit}"
    try:
        import geocode_cache
        cached = geocode_cache.get("dadata_fwd", cache_key)
        if cached is not None:
            log.debug("dadata_fwd cache hit: %r", normalized)
            return cached
    except Exception:
        pass

    url = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/suggest/address"
    headers = {
        "Authorization": f"Token {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": UA,
    }
    payload = {"query": normalized, "count": limit}
    proxy = os.environ.get("ALL_PROXY")
    out = []
    try:
        async with httpx.AsyncClient(proxy=proxy, timeout=10.0, headers=headers) as cli:
            r = await cli.post(url, json=payload)
            r.raise_for_status()
            data = r.json()
        for s in data.get("suggestions", []):
            d = s.get("data") or {}
            lat_raw = d.get("geo_lat")
            lon_raw = d.get("geo_lon")
            if not lat_raw or not lon_raw:
                continue
            try:
                lat = float(lat_raw)
                lon = float(lon_raw)
            except (TypeError, ValueError):
                continue
            value = (s.get("value") or normalized).strip()
            out.append({
                "lat": lat,
                "lon": lon,
                "display": f"\U0001f3e0 {value[:80]}",
                "osm_key": "building",
                "osm_value": "house",
                "type": "house",
                "name": value,
                "_source": "dadata",
            })
    except Exception as e:
        log.warning("dadata_fwd %r failed: %r", query, e)
    if out:
        try:
            import geocode_cache
            geocode_cache.put("dadata_fwd", cache_key, out)
        except Exception:
            pass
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


async def _resolve_options(user_id: int, name: str, context=None) -> tuple[list[dict], bool]:
    """Возвращает (опции, high_confidence).

    Порядок: координаты → "здесь" (shared location) → /places → алиас+Photon."""
    # 0. Координаты "55.75, 37.61"
    coords = _try_parse_coords(name)
    if coords:
        lat, lon = coords
        return ([{
            "lat": lat,
            "lon": lon,
            "display": f"\U0001f4cd {lat:.5f}, {lon:.5f}",
            "_score": 999.0,
        }], True)
    # 0b. "здесь/тут/here" → последняя shared location пользователя
    if _is_here_alias(name):
        if context is not None:
            loc = context.user_data.get("route_origin_location")
            if loc:
                import time as _t
                age = int(_t.time() - loc.get("ts", 0))
                if age < 3600:  # 1 час свежести
                    return ([{
                        "lat": loc["lat"],
                        "lon": loc["lon"],
                        "display": f"\U0001f4cd Твоя позиция ({age // 60}\u043c назад)",
                        "_score": 999.0,
                    }], True)
        return ([], False)
    # 1. /places — оригинальный запрос
    try:
        from places_addon import find_place_async
        place = await find_place_async(user_id, name)
        if place:
            return ([{
                "lat": place["lat"],
                "lon": place["lon"],
                "display": place["name"],
                "address": (place.get("address") or "").strip() or None,
                "_source": "places",
                "_score": 999.0,
            }], True)
    except Exception as e:
        log.warning("find_place: %r", e)
    # 1b. Адресный запрос → сначала Pelias (structured, лучше для русских адресов)
    if _is_address_query(name):
        # DaData первичный — РФ-специализированный, точнее Pelias и Photon на структурированных адресах
        dd_opts = await _dadata_forward(name, limit=5)
        if dd_opts:
            for o in dd_opts:
                o["_score"] = _score_opt(o)
            log.info("dadata hit for address %r: %d opts", name, len(dd_opts))
            return dd_opts, True
        pelias_opts = await _pelias_search(name, limit=5)
        if pelias_opts:
            for o in pelias_opts:
                o["_score"] = _score_opt(o)
            log.info("pelias hit for address %r: %d opts", name, len(pelias_opts))
            return pelias_opts, True
    # 2. Алиас → расширенный запрос для Photon
    # псевдонимы (route_aliases.json) — общие адреса владельца, гостям не подставляем
    try:
        from config import _OWNER_ID as _RO
        _own = int(user_id) == _RO
    except Exception:
        _own = False
    expanded, alias_used = _apply_alias(name) if _own else (name, False)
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
    # Cache key: координаты округлены до 4 знаков (~10м точность)
    cache_key = f"{profile}|{a['lat']:.4f},{a['lon']:.4f}|{b['lat']:.4f},{b['lon']:.4f}"
    try:
        import geocode_cache
        cached = geocode_cache.get("ors", cache_key)
        if cached is not None:
            log.debug("ors cache hit: %s", cache_key)
            return cached
    except Exception:
        pass

    import httpx
    url = f"https://api.openrouteservice.org/v2/directions/{profile}"
    headers = {"Authorization": key, "User-Agent": UA}
    body = {
        "coordinates": [[a["lon"], a["lat"]], [b["lon"], b["lat"]]],
        "instructions": False,
    }
    proxy = os.environ.get("ALL_PROXY")
    result = None
    try:
        async with httpx.AsyncClient(proxy=proxy, timeout=15.0) as cli:
            r = await cli.post(url, json=body, headers=headers)
            r.raise_for_status()
            data = r.json()
        s = data["routes"][0]["summary"]
        result = {"distance_m": s["distance"], "duration_s": s["duration"]}
    except Exception as e:
        log.warning("ORS %s: %r", profile, e)
        return None

    if result is not None:
        try:
            import geocode_cache
            geocode_cache.put("ors", cache_key, result)
        except Exception:
            pass
    return result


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


def _waypoint_text(p: dict) -> str:
    """Координаты для deeplink-карт. Address текст в rtext не используем:
    мобильное приложение Yandex Maps ломается на текстовых waypoints с
    запятыми ("Ногинск, 2-я улица...") — точка A теряется и маршрут не
    строится. Координаты надёжны на всех платформах; auto-label генерится
    самим Yandex'ом через reverse-geocode (на вебе подпись приличная,
    на мобиле — стандартная).
    """
    return f"{p['lat']:.6f},{p['lon']:.6f}"


def _google_dir(a: dict, b: dict, mode: str) -> str:
    """Google Maps Directions deeplink. mode = driving|walking|bicycling|transit.
    Android-приложение Google Maps уважает travelmode при intent-перехвате."""
    return (
        f"https://www.google.com/maps/dir/?api=1"
        f"&origin={a['lat']:.6f},{a['lon']:.6f}"
        f"&destination={b['lat']:.6f},{b['lon']:.6f}"
        f"&travelmode={mode}"
    )


def _dgis(a: dict, b: dict, rstype: str) -> str:
    """2GIS deeplink. Не перехватывается Яндекс.Навигатором, корректно открывает pedestrian/transit."""
    # 2GIS использует lon,lat (порядок reversed от Яндекс). rstype = car|pedestrian|transit|bicycle.
    return (
        f"https://2gis.ru/routeSearch/rsType/{rstype}"
        f"/from/{a['lon']:.6f},{a['lat']:.6f}"
        f"/to/{b['lon']:.6f},{b['lat']:.6f}"
    )


def _yandex(a: dict, b: dict, rtt: str) -> str:
    from urllib.parse import quote
    pa = quote(_waypoint_text(a), safe=",")
    pb = quote(_waypoint_text(b), safe=",")
    return f"https://yandex.ru/maps/?rtext={pa}~{pb}&rtt={rtt}"


def _google(a: dict, b: dict, mode: str) -> str:
    from urllib.parse import quote
    pa = quote(_waypoint_text(a), safe=",")
    pb = quote(_waypoint_text(b), safe=",")
    return f"https://www.google.com/maps/dir/?api=1&origin={pa}&destination={pb}&travelmode={mode}"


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
    lines.append("\U0001f5fa Открой маршрут в 2ГИС \u2193")

    rows = [
        [InlineKeyboardButton("\U0001f697 2ГИС — авто", url=_dgis(a, b, "car"))],
        [InlineKeyboardButton("\U0001f6b6 Пешком", url=_dgis(a, b, "pedestrian"))],
        [InlineKeyboardButton("\U0001f6b2 Велик", url=_dgis(a, b, "bicycle"))],
    ]
    await safe_edit(message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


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
        await safe_edit(message, 
            f"\u2753 Уточни точку \u00abА\u00bb \u2014 «{pending['a_query']}»:",
            reply_markup=_build_choice_kb("a", pending["a_opts"]),
        )
        return
    if pending["b_chosen"] is None:
        await safe_edit(message, 
            f"\u2705 А: {pending['a_chosen']['display'][:60]}\n\n"
            f"\u2753 Уточни точку \u00abБ\u00bb \u2014 «{pending['b_query']}»:",
            reply_markup=_build_choice_kb("b", pending["b_opts"]),
        )
        return
    # Оба выбраны
    await safe_edit(message, 
        f"\U0001f5fa Считаю маршрут\u2026\n"
        f"\u2705 А: {pending['a_chosen']['display'][:60]}\n"
        f"\u2705 Б: {pending['b_chosen']['display'][:60]}"
    )
    await _build_and_send(message, pending["a_chosen"], pending["b_chosen"])
    uid = pending.get("user_id")
    if uid:
        _add_to_history(uid, pending["a_chosen"], pending["b_chosen"])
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

    a_opts, a_hc = await _resolve_options(user.id, a_name, context=context)
    b_opts, b_hc = await _resolve_options(user.id, b_name, context=context)
    def _err(nm):
        if _is_here_alias(nm):
            return ("\U0001f4cd Не вижу твоей геопозиции. Пришли location share "
                    "или используй координаты:\n/route 55.75,37.61 to МГУ")
        return f"\u274c Не нашёл «{nm}»"
    if not a_opts:
        await safe_edit(msg, _err(a_name))
        return
    if not b_opts:
        await safe_edit(msg, _err(b_name))
        return

    pending = {
        "user_id": user.id,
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
    _backup_aliases()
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
    _backup_aliases()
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


async def on_user_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Запоминает последнюю shared-локацию пользователя для /route с «здесь»."""
    msg = update.message
    if not msg or not msg.location:
        return
    loc = msg.location
    import time as _t
    context.user_data["route_origin_location"] = {
        "lat": loc.latitude,
        "lon": loc.longitude,
        "ts": int(_t.time()),
    }
    # Молча. geo_monitor_addon уже шлёт свои уведомления при необходимости.


ROUTE_HISTORY_PATH = Path("/root/telegram_bot/Data/route_history.json")
ROUTE_HISTORY_LIMIT = 5


def _load_history() -> dict:
    """Загружает историю маршрутов. Возвращает {} при любой проблеме."""
    if not ROUTE_HISTORY_PATH.exists():
        return {}
    import json as _j
    try:
        return _j.loads(ROUTE_HISTORY_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("route history load: %r", e)
        return {}


def _save_history(data: dict) -> None:
    import json as _j
    ROUTE_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with ROUTE_HISTORY_PATH.open("w", encoding="utf-8") as f:
            _j.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.warning("route history save: %r", e)


def _add_to_history(user_id: int, a: dict, b: dict) -> None:
    """Добавляет маршрут. Дедупит подряд идущие одинаковые. Cap = ROUTE_HISTORY_LIMIT."""
    data = _load_history()
    uid = str(user_id)
    entries = data.get(uid, [])
    import time as _t
    new_entry = {
        "a": {"lat": a["lat"], "lon": a["lon"], "display": a.get("display", "")},
        "b": {"lat": b["lat"], "lon": b["lon"], "display": b.get("display", "")},
        "ts": int(_t.time()),
    }
    if entries and entries[0].get("a", {}).get("display") == new_entry["a"]["display"] \
            and entries[0].get("b", {}).get("display") == new_entry["b"]["display"]:
        entries[0]["ts"] = new_entry["ts"]
    else:
        entries.insert(0, new_entry)
        entries = entries[:ROUTE_HISTORY_LIMIT]
    data[uid] = entries
    _save_history(data)


def _format_ago(ts: int) -> str:
    import time as _t
    delta = max(0, int(_t.time() - ts))
    if delta < 60:
        return f"{delta}с назад"
    if delta < 3600:
        return f"{delta // 60}м назад"
    if delta < 86400:
        return f"{delta // 3600}ч назад"
    return f"{delta // 86400}д назад"


async def cmd_route_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/route_history — последние N маршрутов с кнопками повтора и реверса."""
    user = update.effective_user
    if user is None:
        return
    data = _load_history()
    entries = data.get(str(user.id), [])
    if not entries:
        await update.message.reply_text(
            "\U0001f5fa История пуста. Построй маршрут через /route — он сюда попадёт."
        )
        return
    lines = ["\U0001f5fa Последние маршруты:"]
    rows = []
    for i, e in enumerate(entries):
        a_disp = e.get("a", {}).get("display", "?")[:50]
        b_disp = e.get("b", {}).get("display", "?")[:50]
        ago = _format_ago(e.get("ts", 0))
        lines.append(f"\n{i+1}. {a_disp} \u2192 {b_disp}  ({ago})")
        rows.append([
            InlineKeyboardButton(f"\U0001f501 #{i+1}", callback_data=f"rh:r:{i}"),
            InlineKeyboardButton(f"\U0001f504 #{i+1} обр", callback_data=f"rh:rev:{i}"),
        ])
    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def on_route_history_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Callback для /route_history: rh:r:idx (повтор) или rh:rev:idx (обратно)."""
    q = update.callback_query
    if not q or not q.data or not q.data.startswith("rh:"):
        return
    await q.answer()
    parts = q.data.split(":")
    if len(parts) < 3:
        return
    action = parts[1]
    try:
        idx = int(parts[2])
    except ValueError:
        return
    user = update.effective_user
    if user is None:
        return
    data = _load_history()
    entries = data.get(str(user.id), [])
    if idx < 0 or idx >= len(entries):
        await q.message.reply_text("\u23f1 Запись устарела или удалена.")
        return
    e = entries[idx]
    if action == "rev":
        a, b = e["b"], e["a"]
        label = "обратно"
    else:
        a, b = e["a"], e["b"]
        label = "повтор"
    msg = await q.message.reply_text(
        f"\U0001f5fa Считаю маршрут ({label})...\n"
        f"\u2705 А: {a.get('display','?')[:60]}\n"
        f"\u2705 Б: {b.get('display','?')[:60]}"
    )
    await _build_and_send(msg, a, b)
    _add_to_history(user.id, a, b)


async def cmd_route_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/route_stats — статистика кэша Photon + ORS."""
    try:
        import geocode_cache
        s = geocode_cache.stats()
    except Exception as e:
        await update.message.reply_text(f"❌ Ошибка: {e}")
        return

    if not s:
        await update.message.reply_text("📊 Geocode cache пуст")
        return

    try:
        ttls = geocode_cache.TTL
    except Exception:
        ttls = {}

    lines = ["📊 <b>Geocode cache</b>"]
    for kind in ("photon", "ors"):
        if kind not in s:
            continue
        info = s[kind]
        ttl_days = ttls.get(kind, 0) // 86400
        oldest = _format_ago(info["oldest"])
        newest = _format_ago(info["newest"])
        lines.append(
            f"\n<b>{kind}</b> · {info['count']} записей · TTL {ttl_days}д\n"
            f"  свежайшая: {newest}\n"
            f"  старейшая: {oldest}"
        )

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


def register(app):
    app.add_handler(CommandHandler("route", cmd_route))
    app.add_handler(CommandHandler("route_alias_add", cmd_route_alias_add))
    app.add_handler(CommandHandler("route_alias_del", cmd_route_alias_del))
    app.add_handler(CommandHandler("route_aliases", cmd_route_aliases))
    app.add_handler(CommandHandler("route_history", cmd_route_history))
    # group=-1 чтобы наш callback сработал ДО общего bot_callbacks
    app.add_handler(CommandHandler("route_stats", cmd_route_stats))
    app.add_handler(CallbackQueryHandler(on_route_cb, pattern=r"^rt:"), group=-1)
    app.add_handler(CallbackQueryHandler(on_route_history_cb, pattern=r"^rh:"), group=-1)
    # group=-2 чтобы наш location-хендлер сработал ДО geo_monitor (не мешая ему)
    app.add_handler(MessageHandler(filters.LOCATION, on_user_location), group=-2)
