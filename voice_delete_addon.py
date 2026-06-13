"""
voice_delete_addon.py — умное удаление по описанию через AI.

Команда: /smart_del <описание>

Принцип:
1. Собирает активные напоминания (БД), заметки (notes.json), задачи (todos.json)
2. Шлёт их вместе с запросом в Groq
3. Groq возвращает JSON: {"type": "reminder|note|todo", "id": N} или {"none": "..."}
4. Аддон удаляет соответствующий объект, использует те же функции что
   /del, /note_del, /todo_del.

Голосовой триггер «удали барбершоп», «отмени звонок» и т.п. → /smart_del,
настроен в voice_addon.py отдельным патчем.
"""
from __future__ import annotations

import asyncio
import json
import logging
from notes_storage import load_notes, save_notes
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Optional

from telegram import Update
from utils import safe_edit
from telegram.ext import CommandHandler, ContextTypes

log = logging.getLogger(__name__)

ADMIN_ID = 507121583
NOTES_PATH = Path("/root/telegram_bot/Data/notes.json")
TODOS_PATH = Path("/root/telegram_bot/Data/todos.json")
GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")


def load_notes() -> list[dict]:
    try:
        return json.loads(NOTES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def save_notes(notes: list[dict]) -> None:
    NOTES_PATH.write_text(
        json.dumps(notes, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _load_todos() -> dict:
    try:
        return json.loads(TODOS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_todos(todos: dict) -> None:
    TODOS_PATH.write_text(
        json.dumps(todos, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


async def _groq_decide(query: str, items: dict) -> Optional[dict]:
    """Asks Groq to pick a single item matching the user's delete request.
    Returns dict like {"type": "reminder", "id": 330} or None."""
    try:
        api_key = GROQ_KEY_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not api_key:
        return None

    # Build catalogue text the model will see
    catalogue_lines = []
    for r in items.get("reminders", []):
        catalogue_lines.append(
            f'reminder #{r["id"]} ({r["when"]}): {r["text"][:200]}'
        )
    for n in items.get("notes", []):
        catalogue_lines.append(f'note #{n["id"]}: {n["text"][:200]}')
    for t in items.get("todos", []):
        catalogue_lines.append(
            f'todo {t["list"]}/{t["idx"]}: {t["text"][:200]}'
        )

    if not catalogue_lines:
        return None

    catalogue = "\n".join(catalogue_lines)

    system_prompt = (
        "Ты помощник по управлению напоминаниями/заметками/задачами. "
        "Пользователь просит что-то удалить. "
        "Тебе дан каталог его объектов и запрос. "
        "Найди ОДИН объект, который точнее всего соответствует запросу "
        "по смыслу (синонимы, контекст). "
        "Верни СТРОГО JSON: "
        '{"type": "reminder|note|todo", "id": N} '
        "(для todo вместо id — \"list\" и \"idx\"). "
        'Если ничего подходящего нет — верни {"none": "причина"}. '
        "Без markdown, без пояснений."
    )

    user_prompt = f"Каталог:\n{catalogue}\n\nЗапрос на удаление: «{query}»"

    body = {
        "model": "llama-3.3-70b-versatile",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.0,
        "max_tokens": 200,
        "response_format": {"type": "json_object"},
    }

    try:
        cmd = [
            "proxychains4", "-q", "curl", "-s",
            "-X", "POST",
            "https://api.groq.com/openai/v1/chat/completions",
            "-H", f"Authorization: Bearer {api_key}",
            "-H", "Content-Type: application/json",
            "-d", json.dumps(body, ensure_ascii=False),
            "--max-time", "20",
        ]
        proc = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, timeout=25
        )
        if proc.returncode != 0:
            log.warning("smart_del: groq http error rc=%s", proc.returncode)
            return None
        resp = json.loads(proc.stdout.decode("utf-8"))
        content = resp["choices"][0]["message"]["content"]
        return json.loads(content)
    except Exception as e:
        log.warning("smart_del: groq error %r", e)
        return None


async def _collect_items(context, user_id: int) -> dict:
    """Gathers reminders/notes/todos for the user."""
    out = {"reminders": [], "notes": [], "todos": []}

    db = context.application.bot_data.get("db")
    if db is not None:
        try:
            rows = await db.list_all_by_user(user_id)
            for r in rows:
                if not getattr(r, "enabled", 1):
                    continue
                ts = getattr(r, "next_run_utc_ts", None)
                when = (
                    datetime.utcfromtimestamp(ts).strftime("%d.%m %H:%M")
                    if ts else "?"
                )
                out["reminders"].append({
                    "id": r.id,
                    "text": r.text,
                    "when": when,
                    "chat_id": r.chat_id,
                })
        except Exception as e:
            log.warning("smart_del: cannot list reminders: %r", e)

    for n in load_notes():
        out["notes"].append({"id": n["id"], "text": n.get("text", "")})

    todos_raw = _load_todos()
    user_todos = todos_raw.get(str(user_id), {})
    if isinstance(user_todos, dict):
        for list_name, items in user_todos.items():
            if not isinstance(items, list):
                continue
            for idx, item in enumerate(items):
                text = item.get("text") if isinstance(item, dict) else str(item)
                if not text:
                    continue
                out["todos"].append({"list": list_name, "idx": idx, "text": text})

    return out


async def cmd_smart_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/smart_del <описание> — найти и удалить через AI."""
    user = update.effective_user
    if user is None or user.id != ADMIN_ID:
        return
    msg = update.effective_message
    if msg is None:
        return

    query = " ".join(context.args or []).strip()
    if not query:
        await msg.reply_text(
            "Использование: /smart_del описание\n\n"
            "Примеры:\n"
            "  /smart_del барбершоп\n"
            "  /smart_del звонок маме\n"
            "  /smart_del тренировка"
        )
        return

    status = await msg.reply_text(f"🔍 Ищу что удалить по запросу «{query}»…")

    items = await _collect_items(context, user.id)
    total = (
        len(items["reminders"]) + len(items["notes"]) + len(items["todos"])
    )
    if total == 0:
        await safe_edit(status, "Нечего удалять — каталог пуст.")
        return

    decision = await _groq_decide(query, items)
    if decision is None or "none" in decision:
        reason = (
            decision.get("none") if isinstance(decision, dict) else
            "не удалось определить"
        )
        await safe_edit(status, f"❌ Подходящего не нашёл: {reason}")
        return

    obj_type = decision.get("type")

    # ───── reminder ─────
    if obj_type == "reminder":
        rid = decision.get("id")
        target = next(
            (r for r in items["reminders"] if r["id"] == rid), None
        )
        if target is None:
            await safe_edit(status, f"❌ Напоминание #{rid} не найдено.")
            return
        db = context.application.bot_data.get("db")
        ok = await db.disable_by_id_for_user(
            target["chat_id"], user.id, rid
        )
        if ok:
            from config import wake_poller
            try:
                await wake_poller(context.application)
            except Exception:
                pass
            await safe_edit(status, 
                f"✅ Удалено напоминание #{rid}\n"
                f"«{target['text'][:120]}» (на {target['when']})"
            )
        else:
            await safe_edit(status, f"❌ Не удалось отключить #{rid}")
        return

    # ───── note ─────
    if obj_type == "note":
        nid = decision.get("id")
        notes = load_notes()
        target = next((n for n in notes if n["id"] == nid), None)
        if target is None:
            await safe_edit(status, f"❌ Заметка #{nid} не найдена.")
            return
        notes_new = [n for n in notes if n["id"] != nid]
        save_notes(notes_new)
        await safe_edit(status, 
            f"✅ Удалена заметка #{nid}\n«{target.get('text', '')[:120]}»"
        )
        return

    # ───── todo ─────
    if obj_type == "todo":
        list_name = decision.get("list", "главный")
        idx = decision.get("idx")
        todos = _load_todos()
        user_key = str(user.id)
        user_todos = todos.get(user_key, {})
        items_list = user_todos.get(list_name, []) if isinstance(user_todos, dict) else []
        if idx is None or not (0 <= idx < len(items_list)):
            await safe_edit(status, 
                f"❌ Задача в «{list_name}»#{idx} не найдена."
            )
            return
        removed = items_list.pop(idx)
        todos.setdefault(user_key, {})[list_name] = items_list
        _save_todos(todos)
        text = (
            removed.get("text") if isinstance(removed, dict) else str(removed)
        )
        await safe_edit(status, 
            f"✅ Удалена задача из «{list_name}»\n«{text[:120]}»"
        )
        return

    await safe_edit(status, f"❌ Неизвестный тип объекта: {obj_type}")


def register(app):
    app.add_handler(CommandHandler("smart_del", cmd_smart_del))
    log.info("voice_delete_addon | registered: /smart_del")
