"""/stats — сводка текущего состояния данных и аптайма ботов."""
import json
import sqlite3
import subprocess
from datetime import date, datetime
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes, CommandHandler

_DIR = Path("/root/telegram_bot/Data")
_DB = _DIR / "reminders.db"


def _load_json(name, default):
    try:
        return json.loads((_DIR / name).read_text(encoding="utf-8"))
    except Exception:
        return default


def _count_leaf(data, keys):
    """Рекурсивно считает (total, done) для словарей-листьев с указанными полями."""
    total = done = 0
    kt, kd = keys

    def walk(x):
        nonlocal total, done
        if isinstance(x, dict):
            if kt in x and kd in x:
                total += 1
                if x.get(kd):
                    done += 1
            else:
                for v in x.values():
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(data)
    return total, done


def _count_checklists(data):
    lists = items = done = 0
    if isinstance(data, dict):
        for _uid, named in data.items():
            if isinstance(named, dict):
                for _name, its in named.items():
                    lists += 1
                    if isinstance(its, list):
                        items += len(its)
                        done += sum(
                            1 for it in its
                            if isinstance(it, dict) and it.get("d")
                        )
    return lists, items, done


def _count_orders(data):
    n = 0
    if isinstance(data, dict):
        for _uid, persons in data.items():
            if isinstance(persons, dict):
                for _p, its in persons.items():
                    if isinstance(its, list) and its:
                        n += 1
    return n


def _bdays_upcoming(data):
    today = date.today()
    w7 = w30 = 0
    for b in (data if isinstance(data, list) else []):
        try:
            d, m = int(b["day"]), int(b["month"])
        except (KeyError, TypeError, ValueError):
            continue
        y = today.year
        try:
            nxt = date(y, m, d)
        except ValueError:
            continue
        if nxt < today:
            try:
                nxt = date(y + 1, m, d)
            except ValueError:
                continue
        du = (nxt - today).days
        if du <= 7:
            w7 += 1
        if du <= 30:
            w30 += 1
    return w7, w30


def _uptime(svc):
    try:
        raw = subprocess.run(
            ["systemctl", "show", svc, "--property=ActiveEnterTimestamp"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        since = raw.split("=", 1)[-1].strip()
        if not since or since == "n/a":
            return "?"
        started = datetime.strptime(since.rsplit(" ", 1)[0], "%a %Y-%m-%d %H:%M:%S")
        delta = datetime.now() - started
        sec = int(delta.total_seconds())
        d, sec = divmod(sec, 86400)
        h, sec = divmod(sec, 3600)
        m = sec // 60
        if d:
            return f"{d}д {h}ч {m}м"
        return f"{h}ч {m}м"
    except Exception:
        return "?"


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        return

    # Напоминания
    r_active = r_paused = r_geo = r_recur = 0
    try:
        conn = sqlite3.connect(_DB)
        r_active = conn.execute(
            "SELECT COUNT(*) FROM reminders WHERE enabled = 1"
        ).fetchone()[0]
        r_paused = conn.execute(
            "SELECT COUNT(*) FROM reminders WHERE enabled = 2"
        ).fetchone()[0]
        r_geo = conn.execute(
            "SELECT COUNT(*) FROM reminders WHERE enabled = 1 AND kind = 'geo'"
        ).fetchone()[0]
        r_recur = conn.execute(
            "SELECT COUNT(*) FROM reminders WHERE enabled = 1 "
            "AND kind NOT IN ('once', 'geo')"
        ).fetchone()[0]
        conn.close()
    except Exception:
        pass

    notes = _load_json("notes.json", [])
    n_total = len(notes) if isinstance(notes, list) else 0
    n_pinned = sum(
        1 for x in notes if isinstance(x, dict) and x.get("pinned")
    ) if isinstance(notes, list) else 0

    t_total, t_done = _count_leaf(_load_json("todos.json", {}), ("text", "done"))
    cl_lists, cl_items, cl_done = _count_checklists(_load_json("checklists.json", {}))
    o_active = _count_orders(_load_json("orders.json", {}))
    b7, b30 = _bdays_upcoming(_load_json("birthdays.json", []))

    up_tg = _uptime("united_bot")
    up_vk = _uptime("vk_bot")

    lines = [
        "📊 <b>Статистика</b>",
        "",
        "🔔 <b>Напоминания</b>",
        f"  • активных: {r_active} (из них повторяющихся: {r_recur}, гео: {r_geo})",
        f"  • на паузе: {r_paused}",
        "",
        f"📝 <b>Заметки:</b> {n_total} (закреплено: {n_pinned})",
        f"✅ <b>Задачи:</b> {t_total} (выполнено: {t_done})",
        f"📋 <b>Чек-листы:</b> {cl_lists} (пунктов: {cl_items}, отмечено: {cl_done})",
        f"☕ <b>Заказы:</b> {o_active} активных",
        f"🎂 <b>Дни рождения:</b> {b7} на неделе, {b30} за месяц",
        "",
        "🤖 <b>Аптайм</b>",
        f"  • TG-бот: {up_tg}",
        f"  • VK-бот: {up_vk}",
    ]
    await update.effective_message.reply_text(
        "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True
    )


def register(app) -> None:
    app.add_handler(CommandHandler("stats", cmd_stats))
