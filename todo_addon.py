"""
todo_addon.py — список задач с приоритетами и несколькими списками.

Команды:
  /todo [список]         — показать задачи (по умолчанию "главный")
  /todo_add текст        — добавить задачу
  /todo_add !текст       — высокий приоритет
  /todo_add ?текст       — низкий приоритет
  /todo_lists            — все списки
  /todo_clear [список]   — очистить выполненные
  /todo_clearall [список]— очистить все задачи
"""
from __future__ import annotations

import json
import json_storage
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

from config import TZ, is_allowed, _OWNER_ID

log = logging.getLogger("todo_addon")

_ALLOWED_PATH = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
_TODO_PATH    = Path("/root/telegram_bot/Data/todos.json")

PRIORITY_ICONS = {"high": "🔴", "normal": "🟡", "low": "🟢"}
PRIORITY_LABELS = {"high": "Высокий", "normal": "Норм", "low": "Низкий"}
DEFAULT_LIST = "главный"


def _allowed(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed = context.bot_data.get("gpt_allowed_user_id")
    if allowed is None:
        try:
            allowed = int(_ALLOWED_PATH.read_text(encoding="utf-8").strip())
            context.bot_data["gpt_allowed_user_id"] = allowed
        except Exception:
            return True
    return int(user_id) == int(allowed)


# ── Хранилище ─────────────────────────────────────────────────────────────────

def _load() -> dict:
    return json_storage.read(_TODO_PATH, default={}, expected_type=dict)


def _save(data: dict) -> None:
    json_storage.write(_TODO_PATH, data)


def _get_list(data: dict, user_id: int, list_name: str) -> list:
    """Get task list for user. Auto-creates user entry if missing."""
    user_key = str(user_id)
    if user_key not in data:
        data[user_key] = {}
    return data[user_key].setdefault(list_name, [])


def _next_id(data: dict, user_id: int) -> int:
    """IDs are shared across this user's lists, including MiniApp trash."""
    import sqlite3
    from contextlib import closing
    user_lists = data.get(str(user_id), {})
    lists = list(user_lists.values()) if isinstance(user_lists, dict) else []
    if user_id == _OWNER_ID:
        lists += [rows for rows in data.values() if isinstance(rows, list)]
    maximum = max((row["id"] for rows in lists if isinstance(rows, list) for row in rows
                   if isinstance(row, dict) and type(row.get("id")) is int), default=0)
    db = Path(_TODO_PATH).parent / "reminders.db"
    if db.is_file():
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='np_personal_trash'").fetchone():
                stored = connection.execute(
                    "SELECT COALESCE(MAX(rid),0) FROM np_personal_trash WHERE uid=? AND kind='todo'",
                    (user_id,),
                ).fetchone()
                maximum = max(maximum, int(stored[0]))
    return maximum + 1


def _ambiguous_id(lists, task_id):
    return sum(1 for rows in lists.values() if isinstance(rows, list)
               for task in rows if isinstance(task, dict) and task.get("id") == task_id) > 1


# ── Парсинг приоритета ────────────────────────────────────────────────────────

def _parse_priority(text: str) -> tuple[str, str]:
    """Возвращает (priority, clean_text)."""
    if text.startswith("!"):
        return "high", text[1:].strip()
    if text.startswith("?"):
        return "low", text[1:].strip()
    return "normal", text.strip()


# ── Форматирование ────────────────────────────────────────────────────────────

def _fmt_task(t: dict) -> str:
    done     = "✅" if t.get("done") else "⬜"
    priority = PRIORITY_ICONS.get(t.get("priority", "normal"), "🟡")
    text     = t["text"]
    if t.get("done"):
        text = f"~{text}~"
    return f"{done} {priority} [{t['id']}] {text}"


def _make_task_kb(list_name: str, task_id: int, done: bool) -> InlineKeyboardMarkup:
    toggle_label = "↩️ Вернуть" if done else "✅ Готово"
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(toggle_label, callback_data=f"todo_toggle:{list_name}:{task_id}"),
        InlineKeyboardButton("🗑",         callback_data=f"todo_del:{list_name}:{task_id}"),
    ]])


# ── /todo ─────────────────────────────────────────────────────────────────────

async def cmd_todo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    list_name = " ".join(context.args or []).strip() or DEFAULT_LIST
    data      = _load()
    tasks     = _get_list(data, user_id, list_name)

    if not tasks:
        await update.message.reply_text(
            f"📋 Список «{list_name}» пуст.\n"
            f"Добавить: /todo_add текст задачи\n"
            f"Приоритеты: ! — высокий, ? — низкий\n"
            f"Пример: /todo_add !срочно позвонить"
        )
        return

    # Сортируем: сначала невыполненные по приоритету, потом выполненные
    priority_order = {"high": 0, "normal": 1, "low": 2}
    active   = sorted([t for t in tasks if not t.get("done")],
                      key=lambda t: priority_order.get(t.get("priority", "normal"), 1))
    done     = [t for t in tasks if t.get("done")]

    total    = len(tasks)
    n_done   = len(done)
    n_active = len(active)

    lines = [f"📋 Список «{list_name}» ({n_active} активных / {n_done} выполнено)", ""]

    if active:
        lines.append("Активные:")
        for t in active:
            lines.append(_fmt_task(t))
        lines.append("")

    if done:
        lines.append("Выполнено:")
        for t in done:
            lines.append(_fmt_task(t))
        lines.append("")

    lines.append("Отметить/удалить: нажми кнопки ниже или /todo_add текст")

    # Кнопки для активных задач (максимум 10)
    kb_rows = []
    for t in active[:10]:
        icon = PRIORITY_ICONS.get(t.get("priority", "normal"), "🟡")
        short = t["text"][:20] + "…" if len(t["text"]) > 20 else t["text"]
        kb_rows.append([
            InlineKeyboardButton(f"✅ {icon} {short}", callback_data=f"todo_toggle:{list_name}:{t['id']}"),
            InlineKeyboardButton("🗑", callback_data=f"todo_del:{list_name}:{t['id']}"),
        ])

    if done:
        kb_rows.append([InlineKeyboardButton(
            f"🧹 Очистить выполненные ({n_done})",
            callback_data=f"todo_clear:{list_name}"
        )])
    kb_rows.append([InlineKeyboardButton(
        "🗑 Удалить всё",
        callback_data=f"todo_clearall:{list_name}"
    )])

    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(kb_rows),
    )


# ── /todo_add ─────────────────────────────────────────────────────────────────

async def cmd_todo_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Использование:\n"
            "/todo_add текст задачи\n"
            "/todo_add !срочная задача — высокий приоритет\n"
            "/todo_add ?не срочно — низкий приоритет\n"
            "/todo_add текст #список — добавить в конкретный список"
        )
        return

    text_raw = " ".join(args).strip()

    # Определяем список
    list_name = DEFAULT_LIST
    if "#" in text_raw:
        parts     = text_raw.rsplit("#", 1)
        text_raw  = parts[0].strip()
        list_name = parts[1].strip() or DEFAULT_LIST

    priority, text = _parse_priority(text_raw)
    if not text:
        await update.message.reply_text("Текст задачи не может быть пустым.")
        return

    data  = _load()
    tasks = _get_list(data, user_id, list_name)
    task  = {
        "id":         _next_id(data, user_id),
        "text":       text,
        "priority":   priority,
        "done":       False,
        "created_at": datetime.now(tz=TZ).strftime("%Y-%m-%d %H:%M"),
        "deadline_at": None,
    }
    tasks.append(task)
    _save(data)

    icon = PRIORITY_ICONS[priority]
    await update.message.reply_text(
        f"✅ Задача добавлена в «{list_name}»:\n"
        f"{icon} {text}",
        reply_markup=_make_task_kb(list_name, task["id"], False),
    )


# ── /todo_lists ───────────────────────────────────────────────────────────────

async def cmd_todo_lists(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    mine = _load().get(str(user_id))
    mine = {k: v for k, v in mine.items() if isinstance(v, list)} if isinstance(mine, dict) else {}
    if not mine:
        await update.message.reply_text("Списков нет. Создай: /todo_add текст")
        return

    lines = ["📋 Все списки:", ""]
    for name, tasks in mine.items():
        active = sum(1 for t in tasks if not t.get("done"))
        done   = sum(1 for t in tasks if t.get("done"))
        lines.append(f"• {name}: {active} активных, {done} выполнено")

    lines.append("\nОткрыть: /todo имя_списка")
    await update.message.reply_text("\n".join(lines))


# ── Обработчик кнопок ─────────────────────────────────────────────────────────

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q is None:
        return
    await q.answer()

    user_id = q.from_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    data_str = q.data or ""

    # Отметить/снять выполнение
    if data_str.startswith("todo_toggle:"):
        list_name, task_id_str = data_str.split(":", 1)[1].rsplit(":", 1)   # в имени списка может быть «:»
        task_id = int(task_id_str)
        data    = _load()
        tasks   = _get_list(data, user_id, list_name)
        task    = next((t for t in tasks if t["id"] == task_id), None)
        if not task:
            await q.edit_message_reply_markup(reply_markup=None)
            return
        task["done"] = not task.get("done")
        if task["done"]:
            task["done_at"] = datetime.now(tz=TZ).strftime("%Y-%m-%d %H:%M")
        _save(data)
        status = "выполнено ✅" if task["done"] else "возвращено ↩️"
        await q.answer(f"Задача #{task_id} {status}")
        # Обновляем кнопку
        await q.edit_message_reply_markup(
            reply_markup=_make_task_kb(list_name, task_id, task["done"])
        )
        return

    # Удалить задачу
    if data_str.startswith("todo_del:"):
        list_name, task_id_str = data_str.split(":", 1)[1].rsplit(":", 1)   # в имени списка может быть «:»
        task_id = int(task_id_str)
        data    = _load()
        tasks   = _get_list(data, user_id, list_name)
        before  = len(tasks)
        deleted = [t for t in tasks if t["id"] == task_id]
        tasks[:] = [t for t in tasks if t["id"] != task_id]   # в разделе пользователя, не в корне файла
        _save(data)
        if len(tasks) < before:
            import undo_addon
            if deleted:
                undo_addon.record(user_id, "todo_delete", {"id": task_id, "list": list_name, "todo": deleted[0]}, f"Задача #{task_id}")
            await q.answer(f"Задача #{task_id} удалена 🗑")
            await q.edit_message_reply_markup(reply_markup=None)
        return

    # Очистить выполненные
    if data_str.startswith("todo_clear:"):
        list_name = data_str[11:]
        data      = _load()
        tasks     = _get_list(data, user_id, list_name)
        before    = len(tasks)
        tasks[:]  = [t for t in tasks if not t.get("done")]
        cleared   = before - len(tasks)
        _save(data)
        await q.answer(f"Очищено {cleared} задач 🧹")
        await q.edit_message_reply_markup(reply_markup=None)
        return

    # Удалить всё
    if data_str.startswith("todo_clearall:"):
        list_name = data_str[14:]
        data      = _load()
        tasks     = _get_list(data, user_id, list_name)   # только свои (раньше — корень файла / чужой uid)
        count     = len(tasks)
        tasks.clear()
        _save(data)
        await q.answer(f"Список «{list_name}» очищен ({count} задач) 🗑")
        await q.edit_message_reply_markup(reply_markup=None)
        return


# ── Регистрация ───────────────────────────────────────────────────────────────

async def cmd_todos_renumber(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отключено: к номеру задачи привязаны вложения (папка todo_<номер>),
    перенумерация перепутала бы файлы. Старая версия к тому же работала
    только со старым общим форматом файла."""
    await update.message.reply_text(
        "ℹ️ Перенумерация задач отключена: к номерам привязаны вложения. "
        "Пропуски в номерах ничему не мешают."
    )


async def cmd_todo_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Установить дедлайн: /todo_deadline <id> [время]"""
    user_id = update.effective_user.id
    args = context.args or []
    
    if not args:
        await update.message.reply_text("📅 /todo_deadline <id> [время]\nПримеры: /todo_deadline 5 завтра 18:00")
        return
    
    try:
        task_id = int(args[0])
    except (ValueError, IndexError):
        await update.message.reply_text("❌ Формат: /todo_deadline <id> [время]")
        return
    
    data = _load()
    found = False
    mine = data.get(str(user_id)) if isinstance(data.get(str(user_id)), dict) else {}
    if _ambiguous_id(mine, task_id):
        await update.message.reply_text("Номер задачи неоднозначен. Выбери её в конкретном списке.")
        return
    for list_name, tasks in mine.items():
        if not isinstance(tasks, list):
            continue
        for task in tasks:
            if task.get("id") == task_id:
                if len(args) == 1:
                    deadline = task.get("deadline_at")
                    msg = f"📅 Дедлайн: {deadline}" if deadline else f"📅 #{task_id}: нет дедлайна"
                    await update.message.reply_text(msg)
                else:
                    # раньше звалась несуществующая utils._parse_reminder_time — команда падала
                    from bot_parsers import parse_natural_when_and_text
                    from config import _user_tz as _cfg_tz
                    try:
                        dt_local, _ = parse_natural_when_and_text(
                            list(args[1:]), default_text="дедлайн", require_text=False,
                            user_tz=_cfg_tz(context.bot_data, user_id))
                    except Exception:
                        dt_local = None
                    if dt_local and dt_local > datetime.now(tz=TZ):
                        task["deadline_at"] = dt_local.isoformat()
                        _save(data)
                        await update.message.reply_text(f"✅ Дедлайн: {dt_local.strftime('%Y-%m-%d %H:%M')}")
                    else:
                        await update.message.reply_text("❌ Не могу парсить время")
                found = True
                break
        if found:
            break
    
    if not found:
        await update.message.reply_text(f"❌ Задача #{task_id} не найдена")


async def cmd_todo_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отметить задачу выполненной по номеру: /todo_done <id> (ищет во всех списках)."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    raw = args[0].lstrip("#") if args else ""
    if not raw.isdigit():
        await update.message.reply_text("Формат: /todo_done <номер задачи>")
        return
    task_id = int(raw)
    data = _load()
    user_lists = data.get(str(user_id), {})
    if not isinstance(user_lists, dict) or _ambiguous_id(user_lists, task_id):
        await update.message.reply_text("Номер задачи неоднозначен. Выбери её в конкретном списке.")
        return
    for list_name, tasks in user_lists.items():
        for tk in tasks:
            if tk.get("id") == task_id:
                if tk.get("done"):
                    await update.message.reply_text(f"Задача [{task_id}] уже выполнена.")
                    return
                tk["done"] = True
                tk["done_at"] = datetime.now(tz=TZ).strftime("%Y-%m-%d %H:%M")
                _save(data)
                await update.message.reply_text(
                    f"\u2705 Задача [{task_id}] «{tk['text']}» выполнена (список «{list_name}»).")
                return
    await update.message.reply_text(f"Задача [{task_id}] не найдена. /todo — список.")


async def cmd_todo_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Удалить задачу по номеру: /todo_del <id> (ищет во всех списках)."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    raw = args[0].lstrip("#") if args else ""
    if not raw.isdigit():
        await update.message.reply_text("Формат: /todo_del <номер задачи>")
        return
    task_id = int(raw)
    data = _load()
    user_lists = data.get(str(user_id), {})
    if not isinstance(user_lists, dict) or _ambiguous_id(user_lists, task_id):
        await update.message.reply_text("Номер задачи неоднозначен. Выбери её в конкретном списке.")
        return
    for list_name, tasks in user_lists.items():
        for i, tk in enumerate(tasks):
            if tk.get("id") == task_id:
                removed = tasks.pop(i)
                _save(data)
                await update.message.reply_text(
                    f"\U0001f5d1 Задача [{task_id}] «{removed['text']}» удалена (список «{list_name}»).")
                return
    await update.message.reply_text(f"Задача [{task_id}] не найдена. /todo — список.")


def setup(app: Application) -> None:
    app.add_handler(CommandHandler("todo",       cmd_todo))
    app.add_handler(CommandHandler("todo_add",   cmd_todo_add))
    app.add_handler(CommandHandler("todo_lists", cmd_todo_lists))
    app.add_handler(CommandHandler("todo_deadline", cmd_todo_deadline))
    app.add_handler(CommandHandler("todos_renumber", cmd_todos_renumber))
    app.add_handler(CommandHandler("todo_done",  cmd_todo_done))
    app.add_handler(CommandHandler("todo_del",   cmd_todo_del))
    app.add_handler(CallbackQueryHandler(on_callback, pattern="^todo_"), group=-1)
    log.info("todo_addon | registered: /todo /todo_add /todo_lists")
