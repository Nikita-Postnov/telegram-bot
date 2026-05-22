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

def _conn():
    return sqlite3.connect(DB_PATH)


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
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT id, name, lat, lon, address, radius_m FROM places WHERE user_id = ? ORDER BY name",
            (user_id,),
        ).fetchall()
        return [{"id": r[0], "name": r[1], "lat": r[2], "lon": r[3], "address": r[4], "radius_m": r[5]} for r in rows]
    finally:
        conn.close()


def find_place(user_id: int, name: str) -> dict | None:
    """Найти место по имени (точное совпадение, регистронезависимо).
    SQLite LOWER() не работает с кириллицей — фильтруем в Python."""
    conn = _conn()
    try:
        target = name.strip().lower()
        rows = conn.execute(
            "SELECT id, name, lat, lon, address, radius_m FROM places WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        for row in rows:
            if row[1].strip().lower() == target:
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
    conn = _conn()
    try:
        cur = conn.execute(
            "DELETE FROM places WHERE id = ?",
            (_find_place_id(conn, user_id, name) or -1,),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ─── Nominatim (OpenStreetMap) поиск через proxychains+curl ───
# ─── Async-обёртки для вызова из command-хендлеров ───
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
        lines.append(f"• <b>{p['name']}</b> — {p['lat']:.4f}, {p['lon']:.4f} · 🎯 {p.get('radius_m') or 200}м{addr}")
    lines.append(f"\nУдалить: <code>/place_del имя</code>")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# ───── Reverse-geocode helper для confirmation UX ─────

async def _reverse_geocode_address(lat: float, lon: float) -> str | None:
    """Реверс координат → 'Город, улица, дом' либо None.

    Photon first (без квоты, OSM-based, в РФ работает прилично), Pelias fallback
    через ORS key. Кэш не нужен — /place_add вызывается редко.
    """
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

    # Вариант 2: /place_add имя lat,lon
    elif len(args) >= 2:
        coords_str = args[-1]
        if "," in coords_str:
            try:
                lat_s, lon_s = coords_str.split(",", 1)
                _lat = float(lat_s.strip())
                _lon = float(lon_s.strip())
                if not (-90 <= _lat <= 90 and -180 <= _lon <= 180):
                    raise ValueError("Координаты вне диапазона")
                name = " ".join(args[:-1]).strip()
                lat = _lat
                lon = _lon
            except ValueError as e:
                await update.message.reply_text(f"\u274c Не понял координаты: {e}")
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
        await msg.edit_text(f"❌ Ничего не найдено по запросу «{query}»")
        return
    lines = [f"📍 <b>Найдено {len(results)} мест:</b>\n"]
    for i, r in enumerate(results, 1):
        lines.append(
            f"<b>{i}.</b> {r['name'][:80]}\n"
            f"   📍 {r['lat']:.4f}, {r['lon']:.4f}\n"
            f"   Сохранить: <code>/place_add имя {r['lat']:.4f},{r['lon']:.4f}</code>"
        )
    await msg.edit_text("\n\n".join(lines), parse_mode=ParseMode.HTML)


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
    # Inline-кнопки + FSM для подтверждения адреса в /place_add
    app.add_handler(
        CallbackQueryHandler(on_place_add_callback, pattern=r"^pa:"),
        group=-1,
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, on_place_add_address_message),
        group=-1,
    )
    log.info("places_addon | registered: /places /place_add /place_edit /place_del /place_search")
