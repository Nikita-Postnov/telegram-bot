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

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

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


async def cmd_place_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []

    # Вариант 1: ответ на Location
    reply = update.message.reply_to_message if update.message else None
    if reply and reply.location and args:
        name = " ".join(args).strip()
        lat = reply.location.latitude
        lon = reply.location.longitude
        place_id = await add_place_async(user_id, name, lat, lon)
        await update.message.reply_text(
            f"✅ Место «{name}» сохранено\n📍 {lat:.4f}, {lon:.4f}\nID: {place_id}"
        )
        return

    # Вариант 2: /place_add имя lat,lon
    if len(args) >= 2:
        coords_str = args[-1]  # последний аргумент — координаты
        name = " ".join(args[:-1]).strip()
        try:
            if "," in coords_str:
                lat_s, lon_s = coords_str.split(",", 1)
                lat = float(lat_s.strip())
                lon = float(lon_s.strip())
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    raise ValueError("Координаты вне диапазона")
                place_id = await add_place_async(user_id, name, lat, lon)
                await update.message.reply_text(
                    f"✅ Место «{name}» сохранено\n📍 {lat:.4f}, {lon:.4f}\nID: {place_id}"
                )
                return
        except ValueError as e:
            await update.message.reply_text(f"❌ Не понял координаты: {e}")
            return

    await update.message.reply_text(
        "Использование:\n"
        "1) Ответь на Location-сообщение: <code>/place_add дом</code>\n"
        "2) С координатами: <code>/place_add дом 55.7558,37.6173</code>\n"
        "3) Поиск адреса: <code>/place_search Пятёрочка Тверская</code>",
        parse_mode=ParseMode.HTML,
    )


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
    log.info("places_addon | registered: /places /place_add /place_edit /place_del /place_search")
