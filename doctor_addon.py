"""doctor_addon.py — /doctor: рантайм-проверка целостности данных.
Чекеры в doctor_core (чистые функции). /doctor fix — автофикс тегов (с бэкапом)."""
from __future__ import annotations
import asyncio
import json
import logging
import shutil
import time
from pathlib import Path

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from config import is_allowed
from utils import safe_send
import notes_storage as NS
import doctor_core as core

log = logging.getLogger(__name__)
_DATA = Path(__file__).with_name("Data")
_OWNER_ID = 507121583


def _load_json(name: str, default):
    try:
        return json.loads((_DATA / name).read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("doctor: load %s failed: %r", name, e)
        return default


def _run_checks_sync(db_rows: list, db_ids: set, fts_ids: set, geo_kinds: set, now_ts: int) -> dict:
    """Все чекеры на данных. Каждый в try — сбой одного не роняет остальные."""
    notes = _load_json("notes.json", [])
    bdays = _load_json("birthdays.json", [])
    todos = _load_json("todos.json", {})
    sections = {}

    def _safe(title, fn):
        try:
            sections[title] = fn()
        except Exception as e:
            sections[title] = [core.Issue("crit", "checker_error", f"{title}: {e!r}")]

    _safe("Напоминания", lambda: core.check_reminders(db_rows, now_ts))
    _safe("FTS-индекс", lambda: core.check_fts_orphans(db_ids, fts_ids))
    import geocode_cache as _gc
    _safe("Geocode-кэш", lambda: core.check_geocode_cache(geo_kinds, set(_gc.TTL)))
    _safe("Заметки", lambda: core.check_notes(notes, NS.normalize_tag, NS.dedupe_note_tags))
    _safe("Дни рождения", lambda: core.check_birthdays(bdays))
    _safe("Задачи", lambda: core.check_todos(todos))
    return sections


def _fix_tags_sync() -> int:
    """Автофикс: неканоничные/дубли теги в notes.json. Бэкап + возврат числа изменённых."""
    path = _DATA / "notes.json"
    try:
        notes = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("doctor fix: load notes failed: %r", e)
        return 0
    changed = 0
    for n in notes:
        old = n.get("tags") or []
        new = NS.dedupe_note_tags(old)  # нормализует + дедупит
        if old != new:
            n["tags"] = new
            changed += 1
    if changed:
        bak = path.with_name(f"notes.json.bak.{time.strftime('%Y%m%d_%H%M%S')}")
        shutil.copy2(path, bak)
        path.write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("doctor fix: %d заметок, бэкап %s", changed, bak.name)
    return changed


def _fix_notes_user_sync() -> int:
    """Заметки без user_id → _OWNER_ID (единственный владелец; гостей-заметок нет). Бэкап."""
    path = _DATA / "notes.json"
    try:
        notes = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("doctor fix notes-user: load failed: %r", e)
        return 0
    changed = 0
    for n in notes:
        if n.get("user_id") in (None, ""):
            n["user_id"] = _OWNER_ID
            changed += 1
    if changed:
        bak = path.with_name(f"notes.json.bak.{time.strftime('%Y%m%d_%H%M%S')}")
        shutil.copy2(path, bak)
        path.write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("doctor fix notes-user: %d заметок → owner, бэкап %s", changed, bak.name)
    return changed


def _fix_todos_shape_sync() -> int:
    """Убрать мусорные верхнеуровневые ключи todos: не user_id (не .isdigit()) И пустой
    список. Непустые НЕ трогаем (требуют решения). Бэкап."""
    path = _DATA / "todos.json"
    try:
        todos = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("doctor fix todos-shape: load failed: %r", e)
        return 0
    if not isinstance(todos, dict):
        return 0
    junk = [k for k, v in todos.items()
            if not str(k).isdigit() and isinstance(v, list) and len(v) == 0]
    for k in junk:
        del todos[k]
    if junk:
        bak = path.with_name(f"todos.json.bak.{time.strftime('%Y%m%d_%H%M%S')}")
        shutil.copy2(path, bak)
        path.write_text(json.dumps(todos, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("doctor fix todos-shape: убрано ключей %s, бэкап %s", junk, bak.name)
    return len(junk)


async def cmd_doctor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/doctor [fix] — проверка целостности данных; fix чинит теги."""
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    do_fix = bool(context.args) and context.args[0].lower() == "fix"
    msg = await update.message.reply_text("🩺 Проверяю…")

    db = context.application.bot_data["db"]
    try:
        rows = await db.fetch_all_reminders_raw()
        fts_ids = await db.fetch_fts_reminder_ids()
        geo_kinds = await db.fetch_geocode_kinds()
    except Exception as e:
        log.warning("doctor: db fetch failed: %r", e)
        rows, fts_ids, geo_kinds = [], set(), set()

    db_ids = {r.get("id") for r in rows if r.get("id") is not None}
    now_ts = int(time.time())
    sections = await asyncio.to_thread(_run_checks_sync, rows, db_ids, fts_ids, geo_kinds, now_ts)
    text = core.format_report(sections)

    if do_fix:
        fixed_tags = await asyncio.to_thread(_fix_tags_sync)
        fixed_users = await asyncio.to_thread(_fix_notes_user_sync)
        fixed_todos = await asyncio.to_thread(_fix_todos_shape_sync)
        text += (f"\n\n🔧 Исправлено: "
                 f"тегов {fixed_tags}, "
                 f"заметок→owner {fixed_users}, "
                 f"todos-ключей {fixed_todos}")

    try:
        await msg.edit_text(text)
    except Exception:
        await safe_send(update.message, text)


def register(app: Application) -> None:
    app.add_handler(CommandHandler("doctor", cmd_doctor))
    log.info("doctor_addon | registered: /doctor")
