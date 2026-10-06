"""Управление именованными местами для гео-напоминаний.

Команды:
  /places                       — список всех твоих мест
  /place_add <имя>              — в ответ на Telegram Location: сохранить место
  /place_add <имя> <lat>,<lon>  — добавить вручную по координатам
  /place_del <имя>              — удалить место
  /place_search <запрос>        — найти место через OpenStreetMap (Nominatim)
"""
from __future__ import annotations

import json
import logging
import asyncio
import sqlite3
import subprocess
import time
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from utils import safe_edit
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler, filters,
    CallbackQueryHandler, ApplicationHandlerStop,
)
import httpx

from config import is_allowed

log = logging.getLogger("places_addon")
DB_PATH = "/root/telegram_bot/Data/reminders.db"


# ─── DB helpers (синхронные, через sqlite3) ───

def _find_place_id(conn, user_id: int, name: str) -> int | None:
    """Регистронезависимый поиск id места по точному совпадению имени.
    Делает в Python, потому что SQLite LOWER() не работает с кириллицей."""
    target = name.strip().lower()
    rows = conn.execute(
        "SELECT id, name FROM places WHERE user_id = ?", (user_id,)
    ).fetchall()
    for rid, rname in rows:
        if rname.strip().lower() == target:
            return rid
    return None

_PLACES_SCHEMA = """CREATE TABLE IF NOT EXISTS places (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL,
    lat REAL NOT NULL, lon REAL NOT NULL, address TEXT, created_at INTEGER NOT NULL,
    radius_m INTEGER NOT NULL DEFAULT 200, UNIQUE(user_id, name))"""


def _conn():
    # Таблицы не было ни в одной миграции — на новой базе (переезд, восстановление) /places падал.
    conn = sqlite3.connect(DB_PATH)
    conn.execute(_PLACES_SCHEMA)
    return conn


def add_place(user_id: int, name: str, lat: float, lon: float, address: str | None = None, radius_m: int = 200) -> int:
    """Добавить или обновить место. Возвращает ID записи."""
    conn = _conn()
    try:
        cur = conn.execute(
            """INSERT INTO places (user_id, name, lat, lon, address, created_at, radius_m)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id, name) DO UPDATE SET
                 lat=excluded.lat, lon=excluded.lon, address=excluded.address,
                 radius_m=excluded.radius_m""",
            (user_id, name.strip(), lat, lon, address, int(time.time()), radius_m),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def set_place_radius(user_id: int, name: str, radius_m: int) -> bool:
    """Изменить радиус существующего места. True если обновлено."""
    conn = _conn()
    try:
        rid = _find_place_id(conn, user_id, name)
        if rid is None:
            return False
        conn.execute("UPDATE places SET radius_m = ? WHERE id = ?", (radius_m, rid))
        conn.commit()
        return True
    finally:
        conn.close()


def list_places(user_id: int) -> list[dict]:
    """Список точек user'a с догрузкой алиасов одним запросом."""
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT id, name, lat, lon, address, radius_m FROM places WHERE user_id = ? ORDER BY name",
            (user_id,),
        ).fetchall()
        places = [
            {"id": r[0], "name": r[1], "lat": r[2], "lon": r[3],
             "address": r[4], "radius_m": r[5], "aliases": []}
            for r in rows
        ]
        if not places:
            return places
        place_ids = [p["id"] for p in places]
        placeholders = ",".join("?" * len(place_ids))
        alias_rows = conn.execute(
            f"SELECT place_id, alias FROM place_aliases "
            f"WHERE place_id IN ({placeholders}) ORDER BY alias",
            place_ids,
        ).fetchall()
        aliases_by_place: dict = {}
        for pid, alias in alias_rows:
            aliases_by_place.setdefault(pid, []).append(alias)
        for p in places:
            p["aliases"] = aliases_by_place.get(p["id"], [])
        return places
    finally:
        conn.close()


def _lemma_normalize(s: str) -> str:
    """Лемматизированная форма строки для поиска по алиасам.

    «домой» → «дом», «работа» → «работа», «моя работа» → «мой работа».
    Lazy import lemma_utils, чтобы не блочить старт бота на инициализации pymorphy3.
    """
    s = (s or "").strip().lower()
    if not s:
        return ""
    try:
        from lemma_utils import lemmatize_text
        return " ".join(lemmatize_text(s))
    except Exception:
        return s


def find_place(user_id: int, name: str) -> dict | None:
    """Найти место по имени (точно, case-insensitive) либо по алиасу (лемматизированно).
    SQLite LOWER() не работает с кириллицей — фильтруем в Python."""
    conn = _conn()
    try:
        target = name.strip().lower()
        rows = conn.execute(
            "SELECT id, name, lat, lon, address, radius_m FROM places WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        # 1) Точное совпадение имени
        for row in rows:
            if row[1].strip().lower() == target:
                return {"id": row[0], "name": row[1], "lat": row[2], "lon": row[3], "address": row[4], "radius_m": row[5]}
        # 2) По лемматизированному алиасу
        query_lemma = _lemma_normalize(name)
        if not query_lemma or not rows:
            return None
        place_ids = [r[0] for r in rows]
        placeholders = ",".join("?" * len(place_ids))
        alias_rows = conn.execute(
            f"SELECT place_id FROM place_aliases "
            f"WHERE place_id IN ({placeholders}) AND alias_lemma = ? LIMIT 1",
            place_ids + [query_lemma],
        ).fetchall()
        if not alias_rows:
            return None
        pid = alias_rows[0][0]
        for row in rows:
            if row[0] == pid:
                return {"id": row[0], "name": row[1], "lat": row[2], "lon": row[3], "address": row[4], "radius_m": row[5]}
        return None
    finally:
        conn.close()


def update_place(user_id: int, name: str, lat: float, lon: float) -> bool:
    """Обновить координаты существующего места. True если обновлено, False если не найдено."""
    conn = _conn()
    try:
        cur = conn.execute(
            "UPDATE places SET lat = ?, lon = ? WHERE id = ?",
            (lat, lon, _find_place_id(conn, user_id, name) or -1),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_place(user_id: int, name: str) -> bool:
    """Удаляет точку и все её алиасы. SQLite FK CASCADE требует включения
    PRAGMA foreign_keys=ON на каждом подключении — делаем явно для надёжности."""
    conn = _conn()
    try:
        place_id = _find_place_id(conn, user_id, name)
        if not place_id:
            return False
        conn.execute("DELETE FROM place_aliases WHERE place_id = ?", (place_id,))
        cur = conn.execute("DELETE FROM places WHERE id = ?", (place_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ───── Aliases CRUD ─────

def add_alias(user_id: int, name: str, alias: str) -> tuple[bool, str]:
    """Добавить алиас к точке. Возвращает (ok, message)."""
    alias = (alias or "").strip()
    if not alias:
        return False, "Алиас не может быть пустым"
    alias_lemma = _lemma_normalize(alias)
    if not alias_lemma:
        return False, "Не удалось лемматизировать алиас"
    conn = _conn()
    try:
        place_id = _find_place_id(conn, user_id, name)
        if not place_id:
            return False, f"Точка «{name}» не найдена"
        # Конфликт: лемма уже привязана к другой точке этого user-а
        conflict = conn.execute(
            "SELECT p.name FROM place_aliases a JOIN places p ON p.id = a.place_id "
            "WHERE p.user_id = ? AND a.alias_lemma = ? AND p.id != ? LIMIT 1",
            (user_id, alias_lemma, place_id),
        ).fetchone()
        if conflict:
            return False, f"Алиас «{alias}» уже привязан к «{conflict[0]}»"
        # Конфликт: лемма совпадает с именем другой точки
        other_names = conn.execute(
            "SELECT name FROM places WHERE user_id = ? AND id != ?",
            (user_id, place_id),
        ).fetchall()
        for (other_name,) in other_names:
            if _lemma_normalize(other_name) == alias_lemma:
                return False, f"Алиас совпадает с именем другой точки «{other_name}»"
        try:
            conn.execute(
                "INSERT INTO place_aliases (place_id, alias, alias_lemma, created_at) "
                "VALUES (?, ?, ?, ?)",
                (place_id, alias, alias_lemma, int(time.time())),
            )
            conn.commit()
            return True, f"Алиас «{alias}» добавлен к «{name}»"
        except sqlite3.IntegrityError:
            return False, f"Алиас «{alias}» уже есть у точки «{name}»"
    finally:
        conn.close()


def del_alias(user_id: int, name: str, alias: str) -> tuple[bool, str]:
    alias = (alias or "").strip()
    if not alias:
        return False, "Укажи алиас для удаления"
    alias_lemma = _lemma_normalize(alias)
    conn = _conn()
    try:
        place_id = _find_place_id(conn, user_id, name)
        if not place_id:
            return False, f"Точка «{name}» не найдена"
        cur = conn.execute(
            "DELETE FROM place_aliases WHERE place_id = ? AND alias_lemma = ?",
            (place_id, alias_lemma),
        )
        conn.commit()
        if cur.rowcount > 0:
            return True, f"Алиас «{alias}» удалён из «{name}»"
        return False, f"Алиас «{alias}» не найден у «{name}»"
    finally:
        conn.close()


def _split_name_and_extras(user_id: int, args: list[str]) -> tuple[str | None, list[str]]:
    """Smart parsing: пробует разделить args на (name, extras), где name —
    реально существующая точка. Имя может быть многословным («Дом в Ногинске»).
    Идём от самого длинного варианта к самому короткому."""
    for split in range(len(args), 0, -1):
        name_candidate = " ".join(args[:split]).strip()
        if find_place(user_id, name_candidate):
            return name_candidate, args[split:]
    return None, args


# ─── Nominatim (OpenStreetMap) поиск через proxychains+curl ───
# ─── Async-обёртки для вызова из command-хендлеров ───
async def add_alias_async(*a, **kw): return await asyncio.to_thread(add_alias, *a, **kw)
async def del_alias_async(*a, **kw): return await asyncio.to_thread(del_alias, *a, **kw)
async def split_name_and_extras_async(*a, **kw): return await asyncio.to_thread(_split_name_and_extras, *a, **kw)
async def add_place_async(*a, **kw): return await asyncio.to_thread(add_place, *a, **kw)
async def list_places_async(*a, **kw): return await asyncio.to_thread(list_places, *a, **kw)
async def find_place_async(*a, **kw): return await asyncio.to_thread(find_place, *a, **kw)
async def update_place_async(*a, **kw): return await asyncio.to_thread(update_place, *a, **kw)
async def delete_place_async(*a, **kw): return await asyncio.to_thread(delete_place, *a, **kw)
async def set_place_radius_async(*a, **kw): return await asyncio.to_thread(set_place_radius, *a, **kw)
async def nominatim_search_async(*a, **kw): return await asyncio.to_thread(nominatim_search, *a, **kw)


def nominatim_search(query: str, limit: int = 3) -> list[dict]:
    """Поиск места через бесплатный OpenStreetMap Nominatim API."""
    import urllib.parse
    q = urllib.parse.quote(query)
    url = f"https://nominatim.openstreetmap.org/search?q={q}&format=json&limit={limit}&accept-language=ru"
    try:
        proc = subprocess.run(
            [
                "proxychains4", "-q", "curl", "-s",
                "--max-time", "10",
                "-A", "NPostnov-Bot/1.0",
                url,
            ],
            capture_output=True, text=True, timeout=15,
        )
        if proc.returncode != 0 or not proc.stdout:
            return []
        data = json.loads(proc.stdout)
        return [
            {
                "name": r.get("display_name", "")[:100],
                "lat": float(r["lat"]),
                "lon": float(r["lon"]),
                "type": r.get("type", ""),
            }
            for r in data
        ]
    except Exception as e:
        log.warning("nominatim error: %r", e)
        return []


# ─── Команды ───
async def cmd_places(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    places = await list_places_async(user_id)
    if not places:
        await update.message.reply_text(
            "📍 У тебя нет сохранённых мест.\n\n"
            "Как добавить:\n"
            "1) Отправь Telegram Location и ответь на него: <code>/place_add имя</code>\n"
            "2) Или: <code>/place_add имя 55.7558,37.6173</code>\n"
            "3) Или ищи: <code>/place_search Пятёрочка Тверская</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    lines = [f"📍 <b>Твои места ({len(places)}):</b>\n"]
    for p in places:
        addr = f"\n   {p['address']}" if p["address"] else ""
        aliases = p.get("aliases") or []
        alias_line = f"\n   🔖 {', '.join(aliases)}" if aliases else ""
        lines.append(
            f"• <b>{p['name']}</b> — {p['lat']:.4f}, {p['lon']:.4f} "
            f"· 🎯 {p.get('radius_m') or 200}м{addr}{alias_line}"
        )
    lines.append(f"\nАлиас: <code>/place_alias имя синоним [син2 ...]</code>")
    lines.append(f"Удалить: <code>/place_del имя</code>")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# ───── /place_alias и /place_alias_del ─────

async def cmd_place_alias(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Добавить один или несколько алиасов к существующей точке.
    Имя точки может быть многословным — бот сам определит границу через smart-split."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "Использование: <code>/place_alias имя синоним [синоним2 ...]</code>\n"
            "Пример: <code>/place_alias Дом в Ногинске домой дом</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    name, aliases = await split_name_and_extras_async(user_id, args)
    if name is None or not aliases:
        await update.message.reply_text(
            "Не удалось определить имя точки. Проверь её существование через /places."
        )
        return
    results = []
    for alias in aliases:
        ok, msg = await add_alias_async(user_id, name, alias)
        results.append(("✅ " if ok else "❌ ") + msg)
    await update.message.reply_text("\n".join(results))


async def cmd_place_alias_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Удалить конкретный алиас у точки."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "Использование: <code>/place_alias_del имя синоним</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    name, aliases = await split_name_and_extras_async(user_id, args)
    if name is None or len(aliases) != 1:
        await update.message.reply_text(
            "Команда удаляет один алиас за раз.\n"
            "Пример: <code>/place_alias_del Дом в Ногинске домой</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    ok, msg = await del_alias_async(user_id, name, aliases[0])
    await update.message.reply_text(("✅ " if ok else "❌ ") + msg)


# ───── Reverse-geocode helper для confirmation UX ─────

async def _dadata_reverse(lat: float, lon: float) -> str | None:
    """Reverse-geocode через DaData (приоритет для РФ).

    Точнее Photon/Pelias для российских адресов: правильный муниципалитет
    + улица + дом + корпус/строение. Лимит free 10k запросов/день.
    Ключ читается из Data/dadata_key.txt — если файла нет, функция вернёт None.
    """
    try:
        key_path = Path("/root/telegram_bot/Data/dadata_key.txt")
        if not key_path.exists():
            return None
        api_key = key_path.read_text().strip()
        if not api_key:
            return None
        url = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/geolocate/address"
        headers = {
            "Authorization": f"Token {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload = {"lat": lat, "lon": lon, "count": 1}
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(url, headers=headers, json=payload)
            r.raise_for_status()
            data = r.json()
        suggestions = data.get("suggestions", [])
        if suggestions:
            value = suggestions[0].get("value")
            if value:
                return value
    except Exception as e:
        log.warning("dadata reverse failed: %r", e)
    return None


async def _reverse_geocode_address(lat: float, lon: float) -> str | None:
    """Реверс координат → строковый адрес.

    Приоритет геокодеров:
    1. DaData (precise для РФ, 10k/день free) — если есть ключ.
    2. Photon (free, OSM-based, мир) — fallback.
    3. Pelias через ORS key — последний шанс.
    """
    # 1) DaData first (best for RU)
    result = await _dadata_reverse(lat, lon)
    if result:
        return result

    # 1) Photon
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                "https://photon.komoot.io/reverse",
                params={"lat": lat, "lon": lon, "lang": "ru"},
                headers={"User-Agent": "telegram-bot-reverse/1.0"},
            )
            r.raise_for_status()
            data = r.json()
        feats = data.get("features", [])
        if feats:
            p = feats[0].get("properties", {})
            parts = []
            city = p.get("city") or p.get("town") or p.get("village")
            if city:
                parts.append(city)
            if p.get("district") and p.get("district") != city:
                parts.append(p["district"])
            if p.get("street"):
                s = p["street"]
                if p.get("housenumber"):
                    s += f", {p['housenumber']}"
                parts.append(s)
            if parts:
                return ", ".join(parts)
    except Exception as e:
        log.warning("photon reverse failed: %r", e)

    # 2) Pelias fallback
    try:
        ors_key_path = Path("/root/telegram_bot/Data/ors_key.txt")
        if ors_key_path.exists():
            ors_key = ors_key_path.read_text().strip()
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(
                    "https://api.openrouteservice.org/geocode/reverse",
                    params={
                        "api_key": ors_key,
                        "point.lon": lon,
                        "point.lat": lat,
                        "size": 1,
                        "boundary.country": "RU",
                    },
                )
                r.raise_for_status()
                data = r.json()
            feats = data.get("features", [])
            if feats:
                p = feats[0]["properties"]
                parts = []
                if p.get("locality"):
                    parts.append(p["locality"])
                elif p.get("region"):
                    parts.append(p["region"])
                if p.get("street"):
                    s = p["street"]
                    if p.get("housenumber"):
                        s += f", {p['housenumber']}"
                    parts.append(s)
                if parts:
                    return ", ".join(parts)
    except Exception as e:
        log.warning("pelias reverse failed: %r", e)

    return None


def _pa_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("\u2705 Сохранить", callback_data="pa:ok")],
        [InlineKeyboardButton("\u270f\ufe0f Свой адрес", callback_data="pa:edit")],
        [InlineKeyboardButton("\u274c Отмена", callback_data="pa:cancel")],
    ])


def _pa_pending_text(name: str, lat: float, lon: float, address: str | None) -> str:
    addr_line = (f"\n\U0001f3e0 Адрес: {address}" if address
                 else "\n\U0001f3e0 Адрес не определён")
    return (
        "\U0001f4cd Сохранить точку?\n"
        f"Название: <b>{name}</b>\n"
        f"Координаты: <code>{lat:.5f}, {lon:.5f}</code>"
        f"{addr_line}"
    )


# ───── /place_add ─────

async def cmd_place_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []

    name: str | None = None
    lat: float | None = None
    lon: float | None = None

    # Вариант 1: ответ на Location
    reply = update.message.reply_to_message if update.message else None
    if reply and reply.location and args:
        name = " ".join(args).strip()
        lat = reply.location.latitude
        lon = reply.location.longitude

    # Вариант 2: /place_add имя lat,lon (с пробелом или без)
    elif len(args) >= 2:
        # Пробуем 2 варианта: последний arg как "lat,lon" ИЛИ последние два как "lat,"+"lon"
        candidates = [(args[-1], args[:-1])]
        if len(args) >= 3:
            joined = args[-2] + args[-1]  # "55.5," + "37.5" → "55.5,37.5"
            candidates.insert(0, (joined, args[:-2]))
        parsed = False
        for coords_str, name_parts in candidates:
            if "," not in coords_str:
                continue
            try:
                lat_s, lon_s = coords_str.split(",", 1)
                _lat = float(lat_s.strip())
                _lon = float(lon_s.strip())
                if not (-90 <= _lat <= 90 and -180 <= _lon <= 180):
                    continue
                _name = " ".join(name_parts).strip()
                if not _name:
                    continue
                name = _name
                lat = _lat
                lon = _lon
                parsed = True
                break
            except ValueError:
                continue
        if not parsed and any("," in a for a in args[-2:]):
            await update.message.reply_text("\u274c Не понял координаты. Формат: 55.7558,37.6173")
            return

    if name is None or lat is None or lon is None:
        await update.message.reply_text(
            "Использование:\n"
            "1) Ответь на Location-сообщение: <code>/place_add дом</code>\n"
            "2) С координатами: <code>/place_add дом 55.7558,37.6173</code>\n"
            "3) Поиск адреса: <code>/place_search Пятёрочка Тверская</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    # Reverse-геокодим для подсказки адреса
    suggested = await _reverse_geocode_address(lat, lon)

    # Pending state
    context.user_data["pending_place_add"] = {
        "name": name,
        "lat": lat,
        "lon": lon,
        "suggested_address": suggested,
        "ts": int(time.time()),
        "chat_id": update.effective_chat.id,
        "thread_id": update.message.message_thread_id,
        "awaiting_address": False,
    }

    await update.message.reply_text(
        _pa_pending_text(name, lat, lon, suggested),
        parse_mode=ParseMode.HTML,
        reply_markup=_pa_kb(),
    )


# ───── Inline-кнопки /place_add ─────

async def on_place_add_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data or not q.data.startswith("pa:"):
        return
    await q.answer()

    user_id = q.from_user.id
    action = q.data.split(":", 1)[1]
    pending = context.user_data.get("pending_place_add")

    if not pending:
        try:
            await q.edit_message_text("\u23f3 Запрос устарел. Запусти /place_add заново.")
        except Exception:
            pass
        return

    # Таймаут 10 минут
    if int(time.time()) - pending.get("ts", 0) > 600:
        context.user_data.pop("pending_place_add", None)
        try:
            await q.edit_message_text("\u23f3 Время ожидания истекло.")
        except Exception:
            pass
        return

    if action == "cancel":
        context.user_data.pop("pending_place_add", None)
        await q.edit_message_text("\u274c Сохранение отменено.")
        return

    if action == "ok":
        name = pending["name"]
        lat = pending["lat"]
        lon = pending["lon"]
        addr = pending.get("suggested_address")
        context.user_data.pop("pending_place_add", None)
        place_id = await add_place_async(user_id, name, lat, lon, address=addr)
        addr_line = f"\n\U0001f3e0 {addr}" if addr else ""
        await q.edit_message_text(
            f"\u2705 Место «{name}» сохранено\n"
            f"\U0001f4cd {lat:.5f}, {lon:.5f}{addr_line}\n"
            f"ID: {place_id}"
        )
        return

    if action == "edit":
        pending["awaiting_address"] = True
        pending["ts"] = int(time.time())  # обновляем чтобы дать 5 мин на ввод
        context.user_data["pending_place_add"] = pending
        await q.edit_message_text(
            f"\u270f\ufe0f Введи адрес для точки «{pending['name']}» одним сообщением.\n"
            f"Или отправь /cancel для отмены."
        )
        return


# ───── FSM: ввод кастомного адреса ─────

async def on_place_add_address_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE,
) -> None:
    pending = context.user_data.get("pending_place_add")
    if not pending or not pending.get("awaiting_address"):
        return  # не наш case — пропускаем дальше (в edit_text / catchall)

    msg = update.message
    if not msg or not msg.text:
        return

    if (pending.get("chat_id") != update.effective_chat.id
            or pending.get("thread_id") != msg.message_thread_id):
        return

    text = msg.text.strip()
    user_id = update.effective_user.id

    if text in ("/cancel", "/отмена"):
        context.user_data.pop("pending_place_add", None)
        await msg.reply_text("\u274c Отменено.")
        raise ApplicationHandlerStop

    if text.startswith("/"):
        return  # другая команда — пропускаем дальше

    # Таймаут 5 мин
    if int(time.time()) - pending.get("ts", 0) > 300:
        context.user_data.pop("pending_place_add", None)
        await msg.reply_text("\u23f3 Время ожидания истекло. Запусти /place_add заново.")
        raise ApplicationHandlerStop

    if not text:
        await msg.reply_text("Адрес не может быть пустым. Попробуй ещё раз.")
        raise ApplicationHandlerStop

    name = pending["name"]
    lat = pending["lat"]
    lon = pending["lon"]
    context.user_data.pop("pending_place_add", None)

    place_id = await add_place_async(user_id, name, lat, lon, address=text)
    await msg.reply_text(
        f"\u2705 Место «{name}» сохранено\n"
        f"\U0001f4cd {lat:.5f}, {lon:.5f}\n"
        f"\U0001f3e0 {text}\n"
        f"ID: {place_id}"
    )
    raise ApplicationHandlerStop


async def cmd_place_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    if not context.args:
        await update.message.reply_text("Использование: /place_del <имя>")
        return
    name = " ".join(context.args).strip()
    if await delete_place_async(user_id, name):
        await update.message.reply_text(f"🗑 Место «{name}» удалено")
    else:
        await update.message.reply_text(f"❌ Место «{name}» не найдено")


async def cmd_place_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    if not context.args:
        await update.message.reply_text(
            "Использование: <code>/place_search запрос</code>\n\n"
            "Пример: <code>/place_search Пятёрочка Москва</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    query = " ".join(context.args).strip()
    msg = await update.message.reply_text(f"🔍 Ищу «{query}» через OpenStreetMap...")
    results = await nominatim_search_async(query, limit=5)
    if not results:
        await safe_edit(msg, f"❌ Ничего не найдено по запросу «{query}»")
        return
    lines = [f"📍 <b>Найдено {len(results)} мест:</b>\n"]
    for i, r in enumerate(results, 1):
        lines.append(
            f"<b>{i}.</b> {r['name'][:80]}\n"
            f"   📍 {r['lat']:.4f}, {r['lon']:.4f}\n"
            f"   Сохранить: <code>/place_add имя {r['lat']:.4f},{r['lon']:.4f}</code>"
        )
    await safe_edit(msg, "\n\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_place_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Изменить координаты места."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []

    # Вариант 1: ответ на Location
    reply = update.message.reply_to_message if update.message else None
    if reply and reply.location and args:
        name = " ".join(args).strip()
        if not await find_place_async(user_id, name):
            await update.message.reply_text(
                f"❌ Место «{name}» не найдено. Используй /place_add для нового."
            )
            return
        lat = reply.location.latitude
        lon = reply.location.longitude
        await update_place_async(user_id, name, lat, lon)
        await update.message.reply_text(
            f"✅ Координаты «{name}» обновлены\n📍 {lat:.4f}, {lon:.4f}"
        )
        return

    # Вариант 2: /place_edit имя lat,lon
    if len(args) >= 2:
        coords_str = args[-1]
        name = " ".join(args[:-1]).strip()
        if not await find_place_async(user_id, name):
            await update.message.reply_text(
                f"❌ Место «{name}» не найдено. Используй /place_add для нового."
            )
            return
        try:
            if "," in coords_str:
                lat_s, lon_s = coords_str.split(",", 1)
                lat = float(lat_s.strip())
                lon = float(lon_s.strip())
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    raise ValueError("Координаты вне диапазона")
                await update_place_async(user_id, name, lat, lon)
                await update.message.reply_text(
                    f"✅ Координаты «{name}» обновлены\n📍 {lat:.4f}, {lon:.4f}"
                )
                return
        except ValueError as e:
            await update.message.reply_text(f"❌ Не понял координаты: {e}")
            return

    await update.message.reply_text(
        "Использование:\n"
        "1) Ответь на Location: <code>/place_edit дом</code>\n"
        "2) С координатами: <code>/place_edit дом 55.7558,37.6173</code>",
        parse_mode=ParseMode.HTML,
    )



async def cmd_place_radius(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "Использование: /place_radius <имя> <метров>\n"
            "Пример: /place_radius Дом 100\n"
            "Радиус по умолчанию: 200м, минимум 50м, максимум 5000м."
        )
        return
    try:
        radius = int(args[-1])
    except ValueError:
        await update.message.reply_text("❌ Радиус должен быть числом в метрах.")
        return
    if not (50 <= radius <= 5000):
        await update.message.reply_text("❌ Радиус должен быть от 50 до 5000 метров.")
        return
    name = " ".join(args[:-1]).strip()
    ok = await set_place_radius_async(user_id, name, radius)
    if ok:
        await update.message.reply_text(f"✅ Радиус места «{name}» обновлён: {radius}м")
    else:
        await update.message.reply_text(f"❌ Место «{name}» не найдено. /places — список твоих мест.")


def setup(app: Application) -> None:
    app.add_handler(CommandHandler("places", cmd_places))
    app.add_handler(CommandHandler("place_add", cmd_place_add))
    app.add_handler(CommandHandler("place_del", cmd_place_del))
    app.add_handler(CommandHandler("place_edit", cmd_place_edit))
    app.add_handler(CommandHandler("place_radius", cmd_place_radius))
    app.add_handler(CommandHandler("place_search", cmd_place_search))
    app.add_handler(CommandHandler("place_alias", cmd_place_alias))
    app.add_handler(CommandHandler("place_alias_del", cmd_place_alias_del))
    # Inline-кнопки + FSM для подтверждения адреса в /place_add
    app.add_handler(
        CallbackQueryHandler(on_place_add_callback, pattern=r"^pa:"),
        group=-1,
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_place_add_address_message),
        group=-1,
    )
    log.info("places_addon | registered: /places /place_add /place_edit /place_del /place_search /place_alias /place_alias_del")
