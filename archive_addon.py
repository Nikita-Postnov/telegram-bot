"""Команды для управления архивом напоминаний."""
import sqlite3
import subprocess
import logging
from datetime import datetime
from pathlib import Path
from telegram import Update
from telegram.ext import ContextTypes, CommandHandler

log = logging.getLogger(__name__)
DB_PATH = Path("/root/telegram_bot/Data/reminders.db")


async def cmd_archive_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        conn = sqlite3.connect(str(DB_PATH))
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM reminders WHERE enabled=1")
        active = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM reminders WHERE enabled=0")
        disabled = cur.fetchone()[0]
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='reminders_archive'")
        if cur.fetchone():
            cur.execute("SELECT COUNT(*), MIN(archived_at_utc_ts), MAX(archived_at_utc_ts) FROM reminders_archive")
            archived, oldest, newest = cur.fetchone()
        else:
            archived, oldest, newest = 0, None, None
        conn.close()
        size_bytes = DB_PATH.stat().st_size
        size_kb = size_bytes / 1024
        size_str = f"{size_kb:.1f} KB" if size_kb < 1024 else f"{size_kb/1024:.1f} MB"
        lines = [
            "\U0001f4ca Статистика напоминаний:",
            "",
            f"\U0001f7e2 Активных: {active}",
            f"\u23f8 Disabled (свежие, до 30 дней): {disabled}",
            f"\U0001f4e6 В архиве: {archived}",
            "",
            f"\U0001f4be Размер БД: {size_str}",
        ]
        if archived > 0 and oldest:
            lines.append(
                f"\U0001f4c5 Архивировано: {datetime.fromtimestamp(oldest):%d.%m.%Y} \u2026 {datetime.fromtimestamp(newest):%d.%m.%Y}"
            )
        lines.append("")
        lines.append("/archive_now \u2014 запустить архивацию сейчас")
        lines.append("/archive_restore ID \u2014 вернуть из архива")
        await update.message.reply_text("\n".join(lines))
    except Exception as e:
        log.exception("archive_stats failed")
        await update.message.reply_text(f"\u274c Ошибка: {e}")


async def cmd_archive_now(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        result = subprocess.run(
            ["/root/archive_reminders.sh"],
            capture_output=True, text=True, timeout=60,
        )
        output = (result.stdout or "").strip() or (result.stderr or "").strip() or "(no output)"
        await update.message.reply_text(f"\u2699\ufe0f Архивация:\n{output}")
    except Exception as e:
        log.exception("archive_now failed")
        await update.message.reply_text(f"\u274c Ошибка: {e}")


async def cmd_archive_restore(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Укажи ID: /archive_restore 123")
        return
    try:
        rem_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("ID должен быть числом")
        return
    try:
        conn = sqlite3.connect(str(DB_PATH))
        cur = conn.cursor()
        cur.execute("PRAGMA table_info(reminders_archive)")
        cols = [c[1] for c in cur.fetchall()]
        if not cols:
            await update.message.reply_text("\u274c Архивная таблица не существует")
            conn.close()
            return
        cur.execute("SELECT * FROM reminders_archive WHERE id=?", (rem_id,))
        row = cur.fetchone()
        if not row:
            await update.message.reply_text(f"\u274c #{rem_id} не найден в архиве")
            conn.close()
            return
        # Колонки кроме первой (id) и последней (archived_at_utc_ts)
        cols_to_insert = cols[1:-1]
        values = row[1:-1]
        # enabled принудительно = 1 для восстановления
        if "enabled" in cols_to_insert:
            i = cols_to_insert.index("enabled")
            values = list(values)
            values[i] = 1
        placeholders = ",".join("?" * len(values))
        cols_str = ",".join(cols_to_insert)
        cur.execute(
            f"INSERT INTO reminders ({cols_str}) VALUES ({placeholders})",
            values
        )
        new_id = cur.lastrowid
        cur.execute("DELETE FROM reminders_archive WHERE id=?", (rem_id,))
        conn.commit()
        text_preview = row[cols.index("text")][:60]
        conn.close()
        await update.message.reply_text(
            f"\u2705 Восстановлено: #{rem_id} \u2192 новый #{new_id}\n"
            f"\u00ab{text_preview}\u00bb\n\n"
            f"Если время в прошлом \u2014 отрегулируй /edit {new_id} или /info {new_id}"
        )
    except Exception as e:
        log.exception("archive_restore failed")
        await update.message.reply_text(f"\u274c Ошибка: {e}")


def register(app):
    app.add_handler(CommandHandler("archive_stats", cmd_archive_stats))
    app.add_handler(CommandHandler("archive_now", cmd_archive_now))
    app.add_handler(CommandHandler("archive_restore", cmd_archive_restore))
