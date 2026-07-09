"""
undo_addon.py — отмена последнего действия.

/undo — отменить последнее действие (создание/удаление напоминания, заметки, тудушки).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from config import is_allowed

log = logging.getLogger("undo_addon")

# ── Хранилище последнего действия ─────────────────────────

@dataclass
class UndoAction:
    kind: str           # "rem_create", "rem_delete", "note_create", "note_delete", "todo_create", "todo_delete"
    user_id: int
    data: dict          # данные для отката
    timestamp: float = field(default_factory=time.time)
    description: str = ""

_last_action: dict[int, UndoAction] = {}
_UNDO_TTL = 300  # 5 минут на отмену


def record(user_id: int, kind: str, data: dict, description: str = "") -> None:
    """Запомнить действие для возможного undo."""
    _last_action[user_id] = UndoAction(
        kind=kind, user_id=user_id, data=data, description=description,
    )
    log.info("undo | recorded %s for user=%s: %s", kind, user_id, description)


def pop(user_id: int) -> Optional[UndoAction]:
    """Достать и удалить последнее действие."""
    action = _last_action.pop(user_id, None)
    if action and (time.time() - action.timestamp) > _UNDO_TTL:
        return None
    return action


# ── Команда /undo ─────────────────────────────────────────

async def cmd_undo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    action = pop(user_id)
    if not action:
        await update.message.reply_text("Нечего отменять (или прошло больше 5 минут).")
        return

    db = context.application.bot_data.get("db")

    try:
        if action.kind == "rem_create":
            rid = action.data["id"]
            if db:
                ok = await db.disable_by_id_for_user(
                    action.data.get("chat_id", update.effective_chat.id),
                    user_id, rid,
                )
                if ok:
                    from config import wake_poller
                    await wake_poller(context.application)
                    await update.message.reply_text(f"↩️ Напоминание #{rid} удалено.\n({action.description})")
                else:
                    await update.message.reply_text(f"Не удалось отменить #{rid}.")
            return

        elif action.kind == "rem_delete":
            rid = action.data["id"]
            if db:
                await db._update(
                    "UPDATE reminders SET enabled=1 WHERE id=? AND user_id=?;",
                    (rid, user_id),
                )
                from config import wake_poller
                await wake_poller(context.application)
                await update.message.reply_text(f"↩️ Напоминание #{rid} восстановлено.\n({action.description})")
            return

        elif action.kind == "note_create":
            note_id = action.data["id"]
            import json
            from pathlib import Path
            path = Path("/root/telegram_bot/Data/notes.json")
            notes = json.loads(path.read_text(encoding="utf-8"))
            notes = [n for n in notes if n.get("id") != note_id]
            from notes_storage import save_notes as _atomic_save
            _atomic_save(notes)
            await update.message.reply_text(f"↩️ Заметка удалена.\n({action.description})")
            return

        elif action.kind == "note_delete":
            note_data = action.data.get("note")
            if note_data:
                import json
                from pathlib import Path
                path = Path("/root/telegram_bot/Data/notes.json")
                notes = json.loads(path.read_text(encoding="utf-8"))
                notes.append(note_data)
                from notes_storage import save_notes as _atomic_save
                _atomic_save(notes)
                await update.message.reply_text(f"↩️ Заметка восстановлена.\n({action.description})")
            return

        elif action.kind == "todo_create":
            todo_id = action.data["id"]
            from todo_addon import _load as _tl, _save as _ts
            data = _tl()
            for _uid, _lists in data.items():
                if isinstance(_lists, dict):
                    for _ln in list(_lists.keys()):
                        _lists[_ln] = [t for t in _lists[_ln] if t.get("id") != todo_id]
            _ts(data)
            await update.message.reply_text(f"↩️ Задача удалена.\n({action.description})")
            return

        elif action.kind == "todo_delete":
            todo_data = action.data.get("todo")
            if todo_data:
                from todo_addon import _load as _tl, _save as _ts, _get_list as _tgl
                _list_name = action.data.get("list") or "default"
                _tasks = _tgl((data := _tl()), action.user_id, _list_name)
                if not any(t.get("id") == todo_data.get("id") for t in _tasks):
                    _tasks.append(todo_data)
                _ts(data)
                await update.message.reply_text(f"↩️ Задача восстановлена.\n({action.description})")
            return

        else:
            await update.message.reply_text(f"Неизвестный тип действия: {action.kind}")

    except Exception as e:
        log.exception("undo error: %r", e)
        await update.message.reply_text(f"❌ Ошибка отмены: {e}")


def setup(app: Application) -> None:
    app.add_handler(CommandHandler("undo", cmd_undo))
    log.info("undo_addon | registered: /undo")
