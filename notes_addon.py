"""
notes_addon.py — заметки с тегами, пином, поиском и редактированием.

Команды:
  /note текст #тег      — создать заметку
  /notes                — список всех заметок
  /notes #тег           — заметки по тегу
  /note_find текст      — поиск по тексту
  /note_edit ID текст   — редактировать заметку
  /note_del ID          — удалить заметку
  /note_pin ID          — закрепить/открепить заметку
  /note_tags            — список всех тегов
"""
from __future__ import annotations

import json
import logging
from cache_manager import cache_tags_distribution, get_cached_tags
import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from utils import safe_edit
from telegram.error import BadRequest
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

from config import TZ, is_allowed
from smart_search_addon import reindex_search_one, remove_from_search_index


log = logging.getLogger("notes_addon")

_ALLOWED_PATH = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
_NOTES_PATH   = Path("/root/telegram_bot/Data/notes.json")


# ── Доступ ────────────────────────────────────────────────────────────────────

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

def _load() -> list[dict]:
    from notes_storage import load_notes
    return load_notes(_NOTES_PATH)

# ── Изоляция заметок по владельцу (Этап 2a мультипользователя) ──────────────
_OWNER_ID_NOTES = 507121583

def _migrate_ownerless_notes() -> None:
    """Разовая миграция: заметки без user_id получают owner. После неё
    каждая заметка имеет владельца, «ничьих» нет — фильтр однозначен."""
    notes = _load()
    changed = False
    for n in notes:
        if n.get("user_id") is None:
            n["user_id"] = _OWNER_ID_NOTES
            changed = True
    if changed:
        _save(notes)

def _owns(note: dict, uid) -> bool:
    """Принадлежит ли заметка пользователю uid."""
    try:
        return int(note.get("user_id")) == int(uid)
    except Exception:
        return False

def _load_visible(uid, show_all: bool = False) -> list[dict]:
    """Заметки, видимые пользователю uid. show_all=True (только owner) —
    все заметки. Fail-closed: при сбое uid возвращаем пусто."""
    notes = _load()
    if show_all:
        return notes
    try:
        u = int(uid)
    except Exception:
        return []
    return [n for n in notes if _owns(n, u)]


def _save(notes: list[dict]) -> None:
    from notes_storage import _normalize_user_id, save_notes as _atomic_save
    _normalize_user_id(notes)
    _atomic_save(notes, _NOTES_PATH)
    # Один фоновый обработчик объединяет изменения заметок и сверяет индекс
    # повторно, если новые изменения пришли во время текущей синхронизации.
    try:
        import semantic_addon
        semantic_addon.request_resync()
    except Exception as _se:
        log.warning("semantic resync trigger failed: %r", _se)


def _next_id(notes: list[dict]) -> int:
    from notes_storage import next_note_id
    return next_note_id(notes, _NOTES_PATH)


def _extract_tags(text: str) -> list[str]:
    from notes_storage import extract_tags as _st_extract
    return _st_extract(text)



async def _ai_suggest_tags(text: str) -> list[str]:
    """Предлагает теги через Groq если пользователь не указал их сам."""
    try:
        from groq import AsyncGroq
        import asyncio as _asyncio
        with open("/root/telegram_bot/Data/groq_key.txt") as fh:
            key = fh.read().strip()
        client = AsyncGroq(api_key=key, timeout=10.0)
        resp = await _asyncio.wait_for(
            client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Придумай 1-3 коротких тега на русском языке для заметки. "
                            "Теги — одно слово, строчными буквами, без #. "
                            "Верни ТОЛЬКО теги через запятую, без пояснений. "
                            "Пример: работа, задача, срочно"
                        )
                    },
                    {"role": "user", "content": text[:500]}
                ],
                max_tokens=30,
                temperature=0.3,
            ),
            timeout=12.0,
        )
        raw = resp.choices[0].message.content.strip()
        from notes_storage import normalize_tag as _nt_ai
        tags = [_nt_ai(t.strip().replace("#", "").replace(" ", "_"))
                for t in raw.split(",") if t.strip()]
        return [t for t in tags if t and len(t) <= 30][:3]
    except Exception:
        return []

def _clean_text(text: str) -> str:
    """Текст без тегов для отображения."""
    return re.sub(r"\s*#\w+", "", text).strip()


# ── In-memory кэш лемм для /note_find ─────────────────────────────────────────

_lemma_cache: dict[int, tuple[str, str]] = {}


def _get_note_lemmas(note: dict) -> str:
    """Лемматизированный текст заметки. Кэш в RAM по note_id.

    Инвалидация по сравнению с lower-текстом — изменился → пересчёт.
    Удалённые заметки оставляют stale-запись (мизерный memory leak)."""
    note_id = note.get("id")
    text_lower = (note.get("text") or "").lower()
    cached = _lemma_cache.get(note_id)
    if cached is not None and cached[0] == text_lower:
        return cached[1]
    try:
        from lemma_utils import lemmatize_text
        lemmas = lemmatize_text(text_lower)
    except Exception:
        lemmas = text_lower
    if note_id is not None:
        _lemma_cache[note_id] = (text_lower, lemmas)
    return lemmas


# ── Форматирование ────────────────────────────────────────────────────────────

def _fmt_note(n: dict, short: bool = False, query: str = "") -> str:
    pin   = "📌 " if n.get("pinned") else ""
    tags  = " ".join(f"#{t}" for t in n.get("tags", []))
    text  = n["text"]
    date  = n.get("created_at", "")[:10]
    if short:
        # Контекст вокруг совпадения
        if query:
            idx = text.lower().find(query.lower())
            if idx >= 0:
                start = max(0, idx - 40)
                end   = min(len(text), idx + len(query) + 80)
                snippet = ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")
            else:
                snippet = text[:120] + ("…" if len(text) > 120 else "")
        else:
            snippet = text[:120] + ("…" if len(text) > 120 else "")
        parts = [f"{pin}[{n['id']}] {snippet}"]
        if tags:
            parts.append(tags)
        parts.append(f"📅 {date}")
    else:
        parts = [f"{pin}[{n['id']}] {text}"]
        if tags:
            parts.append(tags)
        parts.append(f"📅 {date}")
    return "\n".join(parts)


def _notes_keyboard(note_id: int, pinned: bool) -> InlineKeyboardMarkup:
    pin_label = "📌 Открепить" if pinned else "📌 Закрепить"
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(pin_label,    callback_data=f"note_pin:{note_id}"),
        InlineKeyboardButton("🗑 Удалить", callback_data=f"note_del:{note_id}"),
    ]])


# ── Команды ───────────────────────────────────────────────────────────────────

async def cmd_note(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/note текст #тег — создать заметку."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    raw = (update.message.text or "")
    _parts = raw.split(None, 1)  # отделяем /note, сохраняя переносы в теле
    text = _parts[1].strip() if len(_parts) > 1 else ""
    # Голосовой путь: у voice-сообщения message.text пуст, текст в context.args
    if not text and getattr(context, "args", None):
        text = " ".join(context.args).strip()

    # Если нет аргументов но есть reply — берём текст из него
    if not text and update.message.reply_to_message:
        text = (update.message.reply_to_message.text or "").strip()

    if not text:
        await update.message.reply_text(
            "Использование: /note текст #тег\n"
            "Пример: /note купить молоко #личное\n"
            "Или reply на сообщение + /note #тег"
        )
        return

    notes = _load()
    tags  = _extract_tags(text)
    note  = {
        "id":         _next_id(notes),
        "text":       text,
        "tags":       tags,
        "pinned":     False,
        "user_id":    update.effective_user.id if update.effective_user else 507121583,
        "created_at": datetime.now(tz=TZ).strftime("%Y-%m-%d %H:%M"),
    }
    notes.append(note)
    _save(notes)
    try:
        reindex_search_one("note", note["id"], user_id, text)
    except Exception as e:
        log.warning("note reindex on create failed: %r", e)
    import undo_addon
    undo_addon.record(user_id, "note_create", {"id": note["id"]}, f"Заметка #{note['id']}: {text[:40]}")

    if tags:
        tags_str = " ".join(f"#{t}" for t in tags)
        await update.message.reply_text(
            f"📝 Заметка #{note['id']} сохранена\n«{text[:200]}»\n"
            f"Теги: {tags_str}",
            reply_markup=_notes_keyboard(note["id"], False),
        )
    else:
        sent = await update.message.reply_text(
            f"📝 Заметка #{note['id']} сохранена\n«{text[:200]}»\n"
            f"Теги: определяю...",
            reply_markup=_notes_keyboard(note["id"], False),
        )
        ai_tags = await _ai_suggest_tags(text)
        if ai_tags:
            notes2 = _load()
            for n in notes2:
                if n["id"] == note["id"]:
                    n["tags"] = ai_tags
                    break
            _save(notes2)
            tags_str = " ".join(f"#{t}" for t in ai_tags)
            try:
                await safe_edit(sent, 
                    f"📝 Заметка #{note['id']} сохранена\n«{text[:200]}»\n"
                    f"Теги: {tags_str} ✨",
                    reply_markup=_notes_keyboard(note["id"], False),
                )
            except Exception:
                pass
        else:
            try:
                await safe_edit(sent, 
                    f"📝 Заметка #{note['id']} сохранена\n«{text[:200]}»\n"
                    f"Теги: без тегов",
                    reply_markup=_notes_keyboard(note["id"], False),
                )
            except Exception:
                pass

    log.info("note created | id=%s user=%s tags=%s", note["id"], user_id, tags)


async def cmd_notes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/notes [#тег] — список заметок с пагинацией."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    tag_filter = None
    if args and args[0].startswith("#"):
        from notes_storage import normalize_tag as _nt
        tag_filter = _nt(args[0][1:]).casefold()
    await _send_notes_page(update, context, page=0, tag_filter=tag_filter)


async def cmd_all_notes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/all_notes [#тег] — ВСЕ заметки всех (только owner/супер-админ)."""
    user_id = update.effective_user.id
    try:
        import users_registry as _ur
        _is_owner = _ur.is_owner(user_id)
    except Exception:
        _is_owner = (int(user_id) == 507121583)
    if not _is_owner:
        return  # молча (не owner — команды как будто нет)
    args = context.args or []
    tag_filter = None
    if args and args[0].startswith("#"):
        from notes_storage import normalize_tag as _nt
        tag_filter = _nt(args[0][1:]).casefold()
    await _send_notes_page(update, context, page=0, tag_filter=tag_filter, show_all=True)


async def cmd_note_show(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/note_show ID или текст — показать заметку."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    args = context.args or []
    if not args:
        await update.message.reply_text("Формат: /note_show 5  или  /note_show <текст>")
        return

    notes = _load_visible(update.effective_user.id)
    if args[0].isdigit():
        note_id = int(args[0])
        note = next((n for n in notes if n["id"] == note_id), None)
        if not note:
            await update.message.reply_text(f"Заметка #{note_id} не найдена.")
            return
        await update.message.reply_text(
            _fmt_note(note, short=False),
            reply_markup=_notes_keyboard(note_id, note.get("pinned", False)),
        )
        if note.get("photo_file_id"):
            try:
                await update.message.reply_photo(note["photo_file_id"])
            except Exception:
                pass
        return

    import re as _re
    query = " ".join(args).strip().lower()
    query = _re.sub(r"^(про|по|об|обо|о|на|для|к)[\s,.;:]+", "", query).strip()
    if not query:
        await update.message.reply_text("Формат: /note_show 5  или  /note_show <текст>")
        return

    found = [n for n in notes if query in n["text"].lower()]
    if not found:
        await update.message.reply_text(f"По запросу «{query}» ничего не найдено.")
        return

    if len(found) == 1:
        n = found[0]
        await update.message.reply_text(
            _fmt_note(n, short=False),
            reply_markup=_notes_keyboard(n["id"], n.get("pinned", False)),
        )
        if n.get("photo_file_id"):
            try:
                await update.message.reply_photo(n["photo_file_id"])
            except Exception:
                pass
        return

    parts = [f"🔍 Найдено {len(found)} по «{query}». Открой нужную: /note_show <ID>\n"]
    for n in found[:20]:
        parts.append(_fmt_note(n, short=True))
        parts.append("")
    await update.message.reply_text("\n".join(parts))


async def cmd_note_find(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/note_find текст — поиск по тексту заметок (substring + леммы)."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    query = " ".join(context.args or []).strip().lower()
    # Срезаем ведущие предлоги ("найди заметку про X" → "X")
    import re as _re
    query = _re.sub(r"^(про|по|об|обо|о|на|для|к)[\s,.;:]+", "", query).strip()
    if not query:
        await update.message.reply_text("Использование: /note_find текст")
        return

    notes = _load_visible(update.effective_user.id)
    found = []
    found_ids = set()
    # Substring match
    for n in notes:
        if query in n["text"].lower():
            found.append(n)
            found_ids.add(n["id"])

    # Лемма-расширение: дополняем результаты по морфологии
    try:
        from lemma_utils import lemmatize_text
        query_lemmas = lemmatize_text(query)
        if query_lemmas and query_lemmas != query:
            extra = 0
            for n in notes:
                if n["id"] in found_ids:
                    continue
                text_lemmas = _get_note_lemmas(n)
                if query_lemmas in text_lemmas:
                    found.append(n)
                    found_ids.add(n["id"])
                    extra += 1
            if extra:
                log.info("note_find lemma extra: %r -> %r +%d",
                         query, query_lemmas, extra)
    except Exception as e:
        log.warning("note_find lemma extension failed: %r", e)

    # 3-й уровень: широкий стем-фолбэк (только если L1+L2 пустые)
    if not found:
        try:
            from lemma_utils import stem_text
            query_stems = [s for s in stem_text(query).split() if len(s) >= 3]
            if query_stems:
                for n in notes:
                    text_stems = [s for s in stem_text(n["text"].lower()).split() if len(s) >= 3]
                    # Двунаправленная подстрока: «куп» ⊂ «покупк» ИЛИ «покупк» ⊂ «куп»
                    if any(qs in ts or ts in qs for qs in query_stems for ts in text_stems):
                        found.append(n)
                if found:
                    log.info("note_find stem fallback: %d hits for %r",
                             len(found), query)
        except Exception as e:
            log.warning("note_find stem fallback failed: %r", e)

    if not found:
        await update.message.reply_text(f"По запросу «{query}» ничего не найдено.")
        return

    msg = update.message or update.effective_message
    await msg.reply_text(f"🔍 По запросу «{query}» — {len(found)} зам.")
    for n in found[:5]:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("📖 Открыть", callback_data=f'note_open:{n["id"]}'),
            InlineKeyboardButton("🗑 Удалить", callback_data=f'note_del:{n["id"]}'),
        ]])
        await msg.reply_text(_fmt_note(n, short=True, query=query), reply_markup=kb)
    if len(found) > 5:
        tail = ["📋 Ещё:"]
        for n in found[5:20]:
            tail.append(_fmt_note(n, short=True, query=query))
        await msg.reply_text("\n\n".join(tail))


async def cmd_note_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/note_edit ID новый текст — редактировать заметку."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    args = context.args or []
    if len(args) < 2 or not args[0].isdigit():
        await update.message.reply_text("Формат: /note_edit 5 новый текст #тег")
        return

    note_id  = int(args[0])
    new_text = " ".join(args[1:]).strip()
    notes    = _load()
    note     = next((n for n in notes if n["id"] == note_id and _owns(n, user_id)), None)

    if not note:
        await update.message.reply_text(f"Заметка #{note_id} не найдена.")
        return

    note["text"]       = new_text
    note["tags"]       = _extract_tags(new_text)
    note["updated_at"] = datetime.now(tz=TZ).strftime("%Y-%m-%d %H:%M")
    _save(notes)

    await update.message.reply_text(
        f"✅ Заметка #{note_id} обновлена:\n{new_text}",
        reply_markup=_notes_keyboard(note_id, note.get("pinned", False)),
    )


async def cmd_note_upgrade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/note_upgrade ID текст — добавить (append) текст к существующей заметке."""
    from datetime import datetime as _dt
    args = context.args
    if not args or len(args) < 2:
        await update.message.reply_text("Формат: /note_upgrade 5 новый текст для добавления")
        return
    try:
        note_id = int(args[0])
    except (ValueError, TypeError):
        await update.message.reply_text("ID должен быть числом. Пример: /note_upgrade 5 текст")
        return
    add_text = " ".join(args[1:]).strip()
    if not add_text:
        await update.message.reply_text("Пустой текст для добавления")
        return
    notes = _load()
    note = next((n for n in notes if n.get("id") == note_id and _owns(n, update.effective_user.id)), None)
    if not note:
        await update.message.reply_text(f"❌ Заметка #{note_id} не найдена")
        return
    old_text = note.get("text", "") or ""
    note["text"] = (old_text + "\n" + add_text) if old_text else add_text
    note["edited_at"] = _dt.now().strftime("%Y-%m-%dT%H:%M:%S")
    _save(notes)
    preview = note["text"]
    if len(preview) > 300:
        preview = preview[:300] + "…"
    try:
        from html import escape as _esc_html
        preview_safe = _esc_html(preview)
    except Exception:
        preview_safe = preview
    await update.message.reply_text(
        f"✅ Заметка #{note_id} дополнена:\n<i>{preview_safe}</i>",
        parse_mode="HTML",
    )


async def cmd_note_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/note_del ID — удалить заметку."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    args = context.args or []
    if not args or not args[0].isdigit():
        await update.message.reply_text("Формат: /note_del 5")
        return

    note_id = int(args[0])
    notes   = _load()
    matches = [n for n in notes if n.get("id") == note_id]
    deleted = [n for n in matches if _owns(n, user_id)]
    if not deleted:
        await update.message.reply_text(f"Заметка #{note_id} не найдена.")
        return
    if len(matches) != 1:
        await update.message.reply_text(f"Номер заметки #{note_id} неоднозначен. Удаление отменено.")
        return

    notes.remove(deleted[0])
    _save(notes)
    try:
        import semantic_addon
        semantic_addon.remove_item(f"note:{note_id}")
    except Exception as _se:
        log.warning("semantic remove_item failed: %r", _se)
    import undo_addon
    if deleted:
        undo_addon.record(user_id, "note_delete", {"id": note_id, "note": deleted[0]}, f"Заметка #{note_id}")
    await update.message.reply_text(f"🗑 Заметка #{note_id} удалена.")


async def cmd_note_pin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/note_pin ID — закрепить/открепить заметку."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    args = context.args or []
    if not args or not args[0].isdigit():
        await update.message.reply_text("Формат: /note_pin 5")
        return

    note_id = int(args[0])
    notes   = _load()
    note    = next((n for n in notes if n["id"] == note_id and _owns(n, user_id)), None)

    if not note:
        await update.message.reply_text(f"Заметка #{note_id} не найдена.")
        return

    note["pinned"] = not note.get("pinned", False)
    _save(notes)
    status = "закреплена 📌" if note["pinned"] else "откреплена"
    await update.message.reply_text(f"Заметка #{note_id} {status}.")


async def cmd_note_tags(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/note_tags — список всех тегов."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    notes    = _load_visible(user_id)
    from notes_storage import normalize_tag as _nt
    tag_count: dict[str, int] = {}
    for n in notes:
        for t in n.get("tags", []):
            canon = _nt(t)
            tag_count[canon] = tag_count.get(canon, 0) + 1

    if not tag_count:
        await update.message.reply_text("Тегов нет. Добавь тег в заметку: /note текст #тег")
        return

    lines = ["🏷 Все теги:", ""]
    for tag, count in sorted(tag_count.items(), key=lambda x: -x[1]):
        lines.append(f"#{tag} — {count} заметок")
    lines += ["", "Показать по тегу: /notes #тег"]
    await update.message.reply_text("\n".join(lines))



async def cmd_note_remind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/note_remind ID время [дата] — создать напоминание из заметки."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "Использование:\n"
            "/note_remind 5 09:00 — завтра в 09:00\n"
            "/note_remind 5 09:00 завтра\n"
            "/note_remind 5 09:00 2026-04-01"
        )
        return

    try:
        note_id = int(args[0])
    except ValueError:
        await update.message.reply_text("ID должен быть числом.")
        return

    notes = _load_visible(update.effective_user.id)
    note  = next((n for n in notes if n["id"] == note_id), None)
    if not note:
        await update.message.reply_text(f"Заметка #{note_id} не найдена.")
        return

    # Передаём в /rem через context
    rem_args = args[1:] + [note["text"]]
    context.args = rem_args

    from bot import cmd_rem
    await cmd_rem(update, context)
    log.info("note_remind | note_id=%s user=%s", note_id, user_id)

# ── Обработчик кнопок ─────────────────────────────────────────────────────────

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q is None:
        return
    await q.answer()

    user_id = q.from_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    data = q.data or ""

    if data.startswith("note_pin:"):
        note_id = int(data.split(":")[1])
        notes   = _load()
        note    = next((n for n in notes if n["id"] == note_id and _owns(n, update.effective_user.id)), None)
        if not note:
            await q.edit_message_reply_markup(reply_markup=None)
            return
        note["pinned"] = not note.get("pinned", False)
        _save(notes)
        status = "закреплена 📌" if note["pinned"] else "откреплена"
        await q.edit_message_reply_markup(
            reply_markup=_notes_keyboard(note_id, note["pinned"])
        )
        await q.answer(f"Заметка #{note_id} {status}")
        return

    if data.startswith("note_del:"):
        note_id = int(data.split(":")[1])
        _uid_cb = update.effective_user.id
        notes = _load()
        matches = [n for n in notes if n.get("id") == note_id]
        if len(matches) != 1 or not _owns(matches[0], _uid_cb):
            await q.answer("Заметка не найдена или её номер неоднозначен.", show_alert=True)
            return
        notes.remove(matches[0])
        _save(notes)
        await q.answer(f"Заметка #{note_id} удалена.", show_alert=False)
        try:
            await q.delete_message()
        except Exception:
            pass
        return


# ── Регистрация ───────────────────────────────────────────────────────────────


PAGE_SIZE = 10

async def _send_notes_page(update, context, page=0, tag_filter=None, edit=False, show_all=False):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    notes = _load_visible(update.effective_user.id, show_all=show_all)
    if tag_filter:
        from notes_storage import normalize_tag as _nt
        notes = [n for n in notes if any(_nt(t).casefold() == tag_filter for t in n.get("tags", []))]
    if not notes:
        msg = f"Заметок с тегом #{tag_filter} нет." if tag_filter else "Заметок нет. Создай: /note текст"
        if edit and update.callback_query:
            await update.callback_query.edit_message_text(msg)
        else:
            await update.message.reply_text(msg)
        return
    pinned = [n for n in notes if n.get("pinned")]
    unpinned = [n for n in notes if not n.get("pinned")]
    # Новые сверху (по id убыв.); пиннутые остаются над остальными
    pinned.sort(key=lambda n: n.get("id", 0), reverse=True)
    unpinned.sort(key=lambda n: n.get("id", 0), reverse=True)
    sorted_notes = pinned + unpinned
    total = len(sorted_notes)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    end = start + PAGE_SIZE
    page_notes = sorted_notes[start:end]
    parts = []
    header = f"\U0001f3f7 Заметки #{tag_filter}" if tag_filter else "\U0001f4d2 Все заметки"
    parts.append(f"{header} ({total}, стр. {page+1}/{total_pages}):\n")
    for n in page_notes:
        parts.append(_fmt_note(n, short=True))
        parts.append("")
    parts.append(
        "\n📚 Команды заметок:\n"
        "• /note <текст>  — создать\n"
        "• /note_show ID  — открыть\n"
        "• /note_find <текст>  — поиск\n"
        "• /note_edit ID текст  — заменить\n"
        "• /note_upgrade ID текст  — дописать к существующей\n"
        "• /note_pin ID  — закрепить / открепить\n"
        "• /note_del ID  — удалить\n"
        "• /note_tags  — все теги\n\n"
        "🎤 Голосом: \"запиши X\", \"найди заметку X\", \"добавь в заметку ID X\"\n\n"
        "✏️ На любом сообщении-заметке: кнопки Изменить / Удалить"
    )
    text = "\n".join(parts)
    nav_row = []
    tag_token = tag_filter or "all"
    if page > 0:
        nav_row.append(InlineKeyboardButton("◀ Назад", callback_data=f"notes_page:{page-1}:{tag_token}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("Вперёд ▶", callback_data=f"notes_page:{page+1}:{tag_token}"))
    view_rows = []
    _vr = []
    for _n in page_notes:
        _vr.append(InlineKeyboardButton(f"👁 {_n['id']}", callback_data=f"note_open:{_n['id']}"))
        if len(_vr) == 4:
            view_rows.append(_vr); _vr = []
    if _vr:
        view_rows.append(_vr)
    _kb_rows = view_rows + ([nav_row] if nav_row else [])
    kb = InlineKeyboardMarkup(_kb_rows) if _kb_rows else None
    if edit and update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, reply_markup=kb)
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                raise
    else:
        await update.message.reply_text(text, reply_markup=kb)


async def on_notes_page_callback(update, context):
    q = update.callback_query
    if q is None or not q.data or not q.data.startswith("notes_page:"):
        return
    await q.answer()
    parts = q.data.split(":", 2)
    if len(parts) < 3:
        return
    try:
        page = int(parts[1])
    except ValueError:
        return
    tag_token = parts[2]
    tag_filter = None if tag_token == "all" else tag_token
    await _send_notes_page(update, context, page=page, tag_filter=tag_filter, edit=True)



async def cb_note_open(update, context):
    """Открыть заметку полностью по кнопке."""
    query = update.callback_query
    await query.answer()
    note_id = int(query.data.split(":")[1])
    notes = _load_visible(update.effective_user.id)
    note = next((n for n in notes if n["id"] == note_id), None)
    if not note:
        await query.message.reply_text(f"Заметка #{note_id} не найдена.")
        return
    kb = _notes_keyboard(note_id, note.get("pinned", False))
    await query.message.reply_text(_fmt_note(note, short=False), reply_markup=kb)
    if note.get("photo_file_id"):
        try:
            await query.message.reply_photo(note["photo_file_id"])
        except Exception:
            pass

def _rename_or_merge_tag(old_raw: str, new_raw: str, user_id) -> tuple[int, str]:
    """Заменить тег old→new во всех заметках владельца. casefold-поиск,
    new→канон, дедуп внутри заметки. Возвращает (число_изменённых, канон_new)."""
    from notes_storage import normalize_tag
    old = normalize_tag(old_raw).casefold()
    new = normalize_tag(new_raw)
    notes = _load()
    changed = 0
    for n in notes:
        if user_id is not None and n.get("user_id") not in (user_id, None):
            continue
        tags = n.get("tags") or []
        if not any(normalize_tag(t).casefold() == old for t in tags):
            continue
        seen, out = set(), []
        for t in tags:
            repl = new if normalize_tag(t).casefold() == old else normalize_tag(t)
            k = repl.casefold()
            if k and k not in seen:
                seen.add(k)
                out.append(repl)
        n["tags"] = out
        changed += 1
    if changed:
        _save(notes)
    return changed, new


async def cmd_tag_rename(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/tag_rename #старый #новый — переименовать тег во всех заметках."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    if len(args) != 2:
        await update.message.reply_text("Использование: /tag_rename #старый #новый")
        return
    changed, new = _rename_or_merge_tag(args[0], args[1], user_id)
    old_disp = args[0].lstrip("#")
    if changed:
        await update.message.reply_text(
            f"✏️ Тег переименован в {changed} заметк(ах): #{old_disp} → #{new}"
        )
    else:
        await update.message.reply_text(f"Тег #{old_disp} не найден.")


async def cmd_tag_merge(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/tag_merge #из #в — слить тег #из в #в (объединить)."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    args = context.args or []
    if len(args) != 2:
        await update.message.reply_text("Использование: /tag_merge #из #в")
        return
    changed, into = _rename_or_merge_tag(args[0], args[1], user_id)
    src_disp = args[0].lstrip("#")
    if changed:
        await update.message.reply_text(
            f"🔀 Тег #{src_disp} слит в #{into} ({changed} заметк(ах))"
        )
    else:
        await update.message.reply_text(f"Тег #{src_disp} не найден.")


async def cmd_notes_renumber(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отключено. Номера заметок общие для всех пользователей, к ним привязаны
    вложения (папки по номеру) и ссылки из напоминаний. Старая версия ещё и
    сохраняла только заметки вызвавшего — остальные пропадали."""
    await update.message.reply_text(
        "ℹ️ Перенумерация отключена: номера заметок общие для всех пользователей "
        "и к ним привязаны вложения. Пропуски в номерах ничему не мешают."
    )


async def cmd_note_archive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Архивировать заметку вместо удаления: /note_archive <id>"""
    user_id = update.effective_user.id
    args = context.args or []
    
    if not args:
        await update.message.reply_text("📦 Архивировать заметку: /note_archive <id>")
        return
    
    try:
        note_id = int(args[0])
    except (ValueError, IndexError):
        await update.message.reply_text("❌ /note_archive <номер_заметки>")
        return
    
    notes = _load()
    note = next((n for n in notes if n["id"] == note_id and _owns(n, user_id)), None)
    
    if not note:
        await update.message.reply_text(f"❌ Заметка #{note_id} не найдена")
        return
    
    if note.get("archived_at"):
        await update.message.reply_text(f"ℹ️ Заметка #{note_id} уже в архиве")
        return
    
    from datetime import datetime
    from config import TZ
    note["archived_at"] = datetime.now(tz=TZ).isoformat()
    _save(notes)
    await update.message.reply_text(f"📦 Заметка #{note_id} архивирована")

async def cmd_note_restore(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Восстановить архивированную заметку: /note_restore <id>"""
    user_id = update.effective_user.id
    args = context.args or []
    
    if not args:
        await update.message.reply_text("📂 Восстановить заметку: /note_restore <id>")
        return
    
    try:
        note_id = int(args[0])
    except (ValueError, IndexError):
        await update.message.reply_text("❌ /note_restore <номер_заметки>")
        return
    
    notes = _load()
    note = next((n for n in notes if n["id"] == note_id and _owns(n, user_id)), None)
    
    if not note:
        await update.message.reply_text(f"❌ Заметка #{note_id} не найдена")
        return
    
    if not note.get("archived_at"):
        await update.message.reply_text(f"ℹ️ Заметка #{note_id} не в архиве")
        return
    
    note["archived_at"] = None
    _save(notes)
    await update.message.reply_text(f"📂 Заметка #{note_id} восстановлена")

def setup(app: Application) -> None:
    try:
        _migrate_ownerless_notes()   # «ничьи» заметки (старые/с компьютера) — владельцу
    except Exception as _me:
        logging.getLogger(__name__).warning("notes owner migration: %r", _me)
    app.add_handler(CallbackQueryHandler(cb_note_open, pattern=r"^note_open:"), group=-1)
    app.add_handler(CommandHandler("note",       cmd_note))
    app.add_handler(CommandHandler("notes",      cmd_notes))
    app.add_handler(CommandHandler("all_notes",  cmd_all_notes))
    app.add_handler(CommandHandler("note_show",  cmd_note_show))
    app.add_handler(CommandHandler("note_find",  cmd_note_find))
    app.add_handler(CommandHandler("note_edit",  cmd_note_edit))
    app.add_handler(CommandHandler("note_del",   cmd_note_del))
    app.add_handler(CommandHandler("note_upgrade", cmd_note_upgrade))
    app.add_handler(CommandHandler("note_pin",   cmd_note_pin))
    app.add_handler(CommandHandler("note_tags",  cmd_note_tags))
    app.add_handler(CommandHandler("note_remind", cmd_note_remind))
    app.add_handler(CommandHandler("notes_renumber", cmd_notes_renumber))
    app.add_handler(CommandHandler("note_archive", cmd_note_archive))
    app.add_handler(CommandHandler("note_restore", cmd_note_restore))
    app.add_handler(CommandHandler("tag_rename", cmd_tag_rename))
    app.add_handler(CommandHandler("tag_merge",  cmd_tag_merge))
    app.add_handler(CallbackQueryHandler(on_callback, pattern="^note_"), group=-1)
    app.add_handler(CallbackQueryHandler(on_notes_page_callback, pattern="^notes_page:"), group=-1)
    log.info("notes_addon | registered: /note /notes /note_find /note_edit /note_del /note_pin /note_tags /note_archive /note_restore")
