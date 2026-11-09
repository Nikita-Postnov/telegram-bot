from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from config import BASE_DIR, DB_PATH, TZ, UTC

log = logging.getLogger("features_addon")

QUIET_HOURS_FILE = BASE_DIR / "quiet_hours.json"


# ─── Тихие часы: утилиты (вызываются из bot.py) ──────────────────────────────

def _patch_quiet(uid: int, value: dict | None) -> None:
    # НП: Согласованная запись с Dashboard, без потери соседних пользователей.
    import fcntl
    import os
    import tempfile
    QUIET_HOURS_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_path = QUIET_HOURS_FILE.with_name(QUIET_HOURS_FILE.name + ".lock")
    with open(lock_path, "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        data = _load_quiet()
        if value is None:
            data.pop(str(uid), None)
        else:
            current = data.get(str(uid))
            current = current if isinstance(current, dict) else {}
            data[str(uid)] = {**current, **value}
        fd, temporary = tempfile.mkstemp(prefix=".quiet-", suffix=".tmp",
                                        dir=str(QUIET_HOURS_FILE.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, QUIET_HOURS_FILE)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)




def _load_quiet() -> dict:
    try:
        return json.loads(QUIET_HOURS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_quiet(data: dict) -> None:
    QUIET_HOURS_FILE.write_text(json.dumps(data), encoding="utf-8")


def _quiet_user_timezone(user_id: int) -> ZoneInfo:
    """Тихие часы используют персональный пояс, как и обычные напоминания."""
    try:
        if DB_PATH.exists():
            with sqlite3.connect(DB_PATH, timeout=3) as connection:
                row = connection.execute(
                    "SELECT timezone FROM user_settings WHERE user_id = ?",
                    (int(user_id),),
                ).fetchone()
            if row and row[0]:
                return ZoneInfo(row[0])
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        pass
    return TZ


def is_quiet_now(user_id: int) -> bool:
    """True, если сейчас тихие часы для данного пользователя."""
    entry = _load_quiet().get(str(user_id))
    if not entry:
        return False
    try:
        now_local = datetime.now(tz=_quiet_user_timezone(user_id))
        sh, sm = map(int, entry["start"].split(":"))
        eh, em = map(int, entry["end"].split(":"))
        now_m   = now_local.hour * 60 + now_local.minute
        start_m = sh * 60 + sm
        end_m   = eh * 60 + em
        days = entry.get("days")
        # НП: У промежутка через полночь часы после 00:00 относятся к предыдущему дню.
        weekday = now_local.weekday()
        if start_m <= end_m:
            active = start_m <= now_m < end_m
        else:
            active = now_m >= start_m or now_m < end_m
            if now_m < end_m:
                weekday = (weekday - 1) % 7
        if days is not None:
            if not isinstance(days, list) or weekday not in days:
                return False
        return active
    except Exception:
        return False


def quiet_hours_end_ts(user_id: int) -> Optional[int]:
    """UTC-timestamp окончания тихих часов (следующее наступление)."""
    entry = _load_quiet().get(str(user_id))
    if not entry:
        return None
    try:
        now_local = datetime.now(tz=_quiet_user_timezone(user_id))
        eh, em = map(int, entry["end"].split(":"))
        candidate = now_local.replace(hour=eh, minute=em, second=0, microsecond=0)
        if candidate <= now_local:
            candidate += timedelta(days=1)
        return int(candidate.astimezone(UTC).timestamp())
    except Exception:
        return None


# ─── Команды тихих часов ──────────────────────────────────────────────────────

async def cmd_quieton(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/quieton 23:00 08:00  — включить тихие часы"""
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "Использование: /quieton 23:00 08:00\n"
            "Напоминания в этот период приходят без звука."
        )
        return
    start, end = args[0], args[1]
    if not re.match(r"^\d{1,2}:\d{2}$", start) or not re.match(r"^\d{1,2}:\d{2}$", end):
        await update.message.reply_text("Неверный формат. Пример: /quieton 23:00 08:00")
        return
    from notification_preferences import user_preferences
    days = user_preferences(update.effective_user.id)["quiet_days"]
    _patch_quiet(update.effective_user.id,
                 {"start": start, "end": end, "days": days})
    await update.message.reply_text(
        f"🔕 Тихие часы установлены: {start} — {end}\n"
        "Напоминания в этот период приходят без звука."
    )


async def cmd_quietoff(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/quietoff — отключить тихие часы"""
    uid = str(update.effective_user.id)
    data = _load_quiet()
    if uid in data:
        _patch_quiet(update.effective_user.id, None)
        await update.message.reply_text("🔔 Тихие часы отключены.")
    else:
        await update.message.reply_text("Тихие часы не были установлены.")


# ─── /stats ───────────────────────────────────────────────────────────────────

async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/stats — статистика напоминаний"""
    user_id = update.effective_user.id
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row

            by_status = {
                r["enabled"]: r["cnt"]
                for r in conn.execute(
                    "SELECT enabled, COUNT(*) as cnt FROM reminders "
                    "WHERE user_id=? GROUP BY enabled",
                    (user_id,),
                ).fetchall()
            }
            by_kind = conn.execute(
                "SELECT kind, COUNT(*) as cnt FROM reminders "
                "WHERE user_id=? GROUP BY kind",
                (user_id,),
            ).fetchall()
            total_ever = conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE user_id=?",
                (user_id,),
            ).fetchone()[0]

        active = by_status.get(1, 0)
        paused = by_status.get(2, 0)
        done   = by_status.get(0, 0)

        kind_names = {
            "once": "Разовые",         "every": "Интервальные",
            "weekdays": "По будням",   "weekly": "Еженедельные",
            "monthly": "Ежемесячные",  "yearly": "Ежегодные",
            "multi_weekly": "Многодневные",
        }
        kind_lines = [
            f"  {kind_names.get(r['kind'], r['kind'])}: {r['cnt']}"
            for r in by_kind
        ]

        quiet = _load_quiet().get(str(user_id))
        quiet_line = (
            f"🔕 Тихие часы: {quiet['start']} — {quiet['end']}"
            if quiet else "🔔 Тихие часы: не установлены"
        )

        lines = [
            "📊 Статистика напоминаний", "",
            f"Всего создано: {total_ever}",
            f"  ✅ Активных: {active}",
            f"  ⏸ На паузе: {paused}",
            f"  ✔️ Выполнено/выключено: {done}",
            "", "По типам:", *kind_lines,
            "", quiet_line,
        ]
        await update.message.reply_text("\n".join(lines))
    except Exception as e:
        log.exception("cmd_stats error: %r", e)
        await update.message.reply_text(f"Ошибка: {e}")


# ─── /search ──────────────────────────────────────────────────────────────────

async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/search <текст> — поиск напоминаний по тексту"""
    user_id = update.effective_user.id
    args = context.args or []
    if not args:
        await update.message.reply_text("Использование: /search <текст>")
        return
    query = " ".join(args)
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, text, kind, next_run_utc_ts, enabled FROM reminders "
                "WHERE user_id=? AND text LIKE ? "
                "ORDER BY next_run_utc_ts ASC LIMIT 10",
                (user_id, f"%{query}%"),
            ).fetchall()

        if not rows:
            await update.message.reply_text(f"Ничего не найдено по «{query}».")
            return

        status_icon = {0: "✔️", 1: "✅", 2: "⏸"}
        kind_short  = {
            "once": "разово",    "every": "интервал",
            "weekdays": "будни", "weekly": "нед",
            "monthly": "мес",    "yearly": "год",
            "multi_weekly": "мн.нед",
        }

        from utils import utc_ts_to_local_str
        lines = [f"🔍 По запросу «{query}» ({len(rows)}):"]
        for r in rows:
            icon = status_icon.get(r["enabled"], "?")
            ks   = kind_short.get(r["kind"], r["kind"])
            dt   = utc_ts_to_local_str(r["next_run_utc_ts"]) if r["next_run_utc_ts"] else "—"
            txt  = (r["text"] or "")
            preview = txt[:45] + ("…" if len(txt) > 45 else "")
            lines.append(f"{icon} [{ks}] {dt}\n    {preview}")

        await update.message.reply_text("\n".join(lines))
    except Exception as e:
        log.exception("cmd_search error: %r", e)
        await update.message.reply_text(f"Ошибка: {e}")


# ─── Регистрация хендлеров ────────────────────────────────────────────────────

def setup(app: Application) -> None:
    # /search перенесён в smart_search_addon.py
    app.add_handler(CommandHandler("quieton",  cmd_quieton))
    app.add_handler(CommandHandler("quietoff", cmd_quietoff))
    log.info("features_addon | registered: /stats /quieton /quietoff")
