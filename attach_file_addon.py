# -*- coding: utf-8 -*-
"""attach_file_addon.py — приём файла из Telegram во вложения заметки/задачи.

Поток:
1. file_summary on_document/on_photo при получении файла вызывает
   ask_attach_or_summarize() — показывает кнопки «Прикрепить / Суммировать».
2. Callback af:pick — показывает последние 5 заметок + 5 задач.
3. Callback af:note:{id} / af:todo:{id} — скачивает файл, кладёт во вложения.
"""
from __future__ import annotations

import json
import os
import re
import uuid as _uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, ContextTypes

import logging
log = logging.getLogger(__name__)

_MSK = timezone(timedelta(hours=3))
_NOTES_PATH = "/root/telegram_bot/Data/notes.json"
_TODOS_PATH = "/root/telegram_bot/Data/todos.json"
_ATTACH_DIR = "/root/telegram_bot/Data/attachments"
_ATTACH_MAX_BYTES = 20 * 1024 * 1024
_ADMIN_TODO_UID = "507121583"


def _safe_filename(name: str) -> str:
    name = os.path.basename(name or "file")
    name = re.sub(r"[^\w.\- ]", "_", name, flags=re.UNICODE).strip()
    return name or "file"


def _read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ── Записи: последние N ──────────────────────────────────────────────
def _owner_of(rec) -> int:
    try:
        return int(rec.get("user_id")) if rec.get("user_id") is not None else int(_ADMIN_TODO_UID)
    except Exception:
        return -1


def _recent_notes(n=5, uid=None):
    notes = _read_json(_NOTES_PATH, [])
    if not isinstance(notes, list):
        return []
    # сортируем по id убыв. (новые сверху)
    items = [x for x in notes if isinstance(x, dict) and "id" in x and _owner_of(x) == int(uid)]
    items.sort(key=lambda x: x.get("id", 0), reverse=True)
    return items[:n]


def _recent_todos(n=5, uid=None):
    todos = _read_json(_TODOS_PATH, {})
    user = todos.get(str(int(uid))) if isinstance(todos, dict) else None
    if not isinstance(user, dict):
        return []
    flat = []
    for lst in user.values():
        if isinstance(lst, list):
            for t in lst:
                if isinstance(t, dict) and "id" in t:
                    flat.append(t)
    flat.sort(key=lambda x: x.get("id", 0), reverse=True)
    return flat[:n]


# ── Запись вложения ──────────────────────────────────────────────────
def _attach_dir(kind: str, rec_id: int) -> str:
    return os.path.join(_ATTACH_DIR, f"{kind}_{int(rec_id)}")


def _save_attachment(kind: str, rec_id: int, raw: bytes, filename: str, mime: str, uid=None):
    """Пишет файл на диск + метаданные в запись. Возвращает meta или None."""
    orig = _safe_filename(filename)
    att_id = _uuid.uuid4().hex[:12]
    d = _attach_dir(kind, rec_id)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, att_id + "_" + orig)
    with open(path, "wb") as f:
        f.write(raw)
    meta = {
        "id": att_id, "name": orig, "size": len(raw),
        "mime": mime or "application/octet-stream",
        "uploaded_at": datetime.now(_MSK).strftime("%Y-%m-%d %H:%M"),
    }
    if kind == "note":
        notes = _read_json(_NOTES_PATH, [])
        rec = next((x for x in notes if isinstance(x, dict) and x.get("id") == rec_id
                    and _owner_of(x) == int(uid)), None)
        if rec is None:
            return None
        rec.setdefault("attachments", [])
        if not isinstance(rec["attachments"], list):
            rec["attachments"] = []
        rec["attachments"].append(meta)
        _write_json(_NOTES_PATH, notes)
    else:  # todo
        todos = _read_json(_TODOS_PATH, {})
        user = todos.get(str(int(uid)))
        rec = None
        if isinstance(user, dict):
            for lst in user.values():
                if isinstance(lst, list):
                    rec = next((t for t in lst if isinstance(t, dict) and t.get("id") == rec_id), None)
                    if rec:
                        break
        if rec is None:
            return None
        rec.setdefault("attachments", [])
        if not isinstance(rec["attachments"], list):
            rec["attachments"] = []
        rec["attachments"].append(meta)
        _write_json(_TODOS_PATH, todos)
    return meta


# ── UI ───────────────────────────────────────────────────────────────
def _short(text: str, n=28) -> str:
    text = (text or "").replace("\n", " ").strip()
    return (text[:n] + "…") if len(text) > n else (text or "(без текста)")


async def ask_attach_or_summarize(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                  can_summarize: bool) -> None:
    """Показывает выбор: прикрепить к записи или суммировать.
    Сохраняет ссылку на файл в user_data['af_file'].
    """
    msg = update.message
    doc = msg.document
    if doc is not None:
        context.user_data["af_file"] = {
            "file_id": doc.file_id,
            "name": doc.file_name or "file",
            "mime": doc.mime_type or "application/octet-stream",
        }
    elif msg.photo:
        ph = msg.photo[-1]
        context.user_data["af_file"] = {
            "file_id": ph.file_id,
            "name": f"photo_{ph.file_unique_id}.jpg",
            "mime": "image/jpeg",
        }
    else:
        return
    rows = [[InlineKeyboardButton("📎 Прикрепить к записи", callback_data="af:pick")]]
    if can_summarize:
        rows.append([InlineKeyboardButton("📄 Суммировать", callback_data="af:sum")])
    rows.append([InlineKeyboardButton("✖ Отмена", callback_data="af:cancel")])
    await msg.reply_text("Что сделать с файлом?",
                         reply_markup=InlineKeyboardMarkup(rows),
                         message_thread_id=msg.message_thread_id)


async def start_attach_for_photo(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                 file_id: str) -> None:
    """\u0412\u044b\u0437\u044b\u0432\u0430\u0435\u0442\u0441\u044f \u0438\u0437 photo_addon: \u0441\u043e\u0445\u0440\u0430\u043d\u044f\u0435\u0442 file_id \u0444\u043e\u0442\u043e
    \u0438 \u043f\u043e\u043a\u0430\u0437\u044b\u0432\u0430\u0435\u0442 \u0441\u043f\u0438\u0441\u043e\u043a \u0437\u0430\u043f\u0438\u0441\u0435\u0439 \u0434\u043b\u044f \u043f\u0440\u0438\u043a\u0440\u0435\u043f\u043b\u0435\u043d\u0438\u044f."""
    import time as _t
    context.user_data["af_file"] = {
        "file_id": file_id,
        "name": "photo_" + str(int(_t.time())) + ".jpg",
        "mime": "image/jpeg",
    }
    q = update.callback_query
    rows = []
    for nt in _recent_notes(5, update.effective_user.id):
        rows.append([InlineKeyboardButton(
            "\U0001F4DD " + _short(nt.get("text", "")),
            callback_data="af:note:" + str(nt["id"]))])
    for td in _recent_todos(5, update.effective_user.id):
        rows.append([InlineKeyboardButton(
            "\u2705 " + _short(td.get("text", "")),
            callback_data="af:todo:" + str(td["id"]))])
    if not rows:
        await q.edit_message_text("\u041d\u0435\u0442 \u0437\u0430\u043c\u0435\u0442\u043e\u043a \u0438 \u0437\u0430\u0434\u0430\u0447.")
        return
    rows.append([InlineKeyboardButton("\u2716 \u041e\u0442\u043c\u0435\u043d\u0430", callback_data="af:cancel")])
    await q.edit_message_text("\u041a\u0443\u0434\u0430 \u043f\u0440\u0438\u043a\u0440\u0435\u043f\u0438\u0442\u044c \u0444\u043e\u0442\u043e?",
                              reply_markup=InlineKeyboardMarkup(rows))


async def _cb_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if "af_file" not in context.user_data:
        await q.edit_message_text("⚠️ Файл не найден, пришлите заново.")
        return
    rows = []
    for nt in _recent_notes(5, update.effective_user.id):
        rows.append([InlineKeyboardButton(
            "📝 " + _short(nt.get("text", "")),
            callback_data=f"af:note:{nt['id']}")])
    for td in _recent_todos(5, update.effective_user.id):
        rows.append([InlineKeyboardButton(
            "✅ " + _short(td.get("text", "")),
            callback_data=f"af:todo:{td['id']}")])
    if not rows:
        await q.edit_message_text("Нет заметок и задач для прикрепления.")
        return
    rows.append([InlineKeyboardButton("✖ Отмена", callback_data="af:cancel")])
    await q.edit_message_text("Куда прикрепить файл?",
                              reply_markup=InlineKeyboardMarkup(rows))


async def _cb_attach(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    m = re.match(r"af:(note|todo):(\d+)", q.data)
    if not m:
        return
    kind, rec_id = m.group(1), int(m.group(2))
    finfo = context.user_data.get("af_file")
    if not finfo:
        await q.edit_message_text("⚠️ Файл не найден, пришлите заново.")
        return
    await q.edit_message_text("⤵️ Скачиваю файл...")
    try:
        tg_file = await context.bot.get_file(finfo["file_id"])
        ba = await tg_file.download_as_bytearray()
        raw = bytes(ba)
    except Exception as e:
        log.warning("af download failed: %r", e)
        await q.edit_message_text("❌ Не удалось скачать файл.")
        return
    if len(raw) > _ATTACH_MAX_BYTES:
        await q.edit_message_text("❌ Файл больше 20 МБ.")
        return
    meta = _save_attachment(kind, rec_id, raw, finfo["name"], finfo["mime"], update.effective_user.id)
    context.user_data.pop("af_file", None)
    if meta is None:
        await q.edit_message_text("❌ Запись не найдена.")
        return
    label = "заметке" if kind == "note" else "задаче"
    await q.edit_message_text(
        f"✅ Файл «{meta['name']}» прикреплён к {label} #{rec_id}.")


async def _cb_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    context.user_data.pop("af_file", None)
    await q.edit_message_text("Отменено.")


# callback для суммаризации проставляется из file_summary (af:sum) —
# здесь не регистрируем, чтобы не дублировать логику.

def setup(app: Application) -> None:
    app.add_handler(CallbackQueryHandler(_cb_pick, pattern=r"^af:pick$"), group=-1)
    app.add_handler(CallbackQueryHandler(_cb_attach, pattern=r"^af:(note|todo):\d+$"), group=-1)
    app.add_handler(CallbackQueryHandler(_cb_cancel, pattern=r"^af:cancel$"), group=-1)
    log.info("attach_file_addon | registered attach callbacks")
