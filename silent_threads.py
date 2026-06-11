"""Общий блэклист thread_id где бот не запускает автотриггеры.

Централизованный модуль: чтение (is_silent), запись (add/remove/list_all)
и команды управления (/silent_add /silent_del /silent_list).
"""
import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)

_PATH = Path("/root/telegram_bot/Data/silent_threads.json")
_COMMENT = "thread_ids где бот игнорирует автотриггеры (text/voice -> note/todo/rem)"
_cache = None  # set[int] | None


def _load():
    global _cache
    if _cache is not None:
        return _cache
    try:
        data = json.loads(_PATH.read_text(encoding="utf-8"))
        _cache = {int(x) for x in data.get("ignored", [])}
        log.info("silent threads loaded: %d", len(_cache))
    except FileNotFoundError:
        _cache = set()
    except Exception as e:
        log.warning("silent_threads load failed: %r", e)
        _cache = set()
    return _cache


def _save(ids) -> None:
    data = {"_comment": _COMMENT, "ignored": sorted(int(x) for x in ids)}
    _PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def is_silent(thread_id) -> bool:
    if thread_id is None:
        return False
    try:
        return int(thread_id) in _load()
    except (TypeError, ValueError):
        return False


def reload() -> None:
    global _cache
    _cache = None


def add(thread_id) -> bool:
    """Добавить топик в тихие. True — добавлен, False — уже был."""
    tid = int(thread_id)
    ids = set(_load())
    if tid in ids:
        return False
    ids.add(tid)
    _save(ids)
    reload()
    return True


def remove(thread_id) -> bool:
    """Убрать топик из тихих. True — убран, False — не было."""
    tid = int(thread_id)
    ids = set(_load())
    if tid not in ids:
        return False
    ids.discard(tid)
    _save(ids)
    reload()
    return True


def list_all() -> list:
    return sorted(_load())


# ─── Команды управления ─────────────────────────────────────────────────────

def _resolve_tid(update, context):
    """thread_id из аргумента команды, иначе из текущего топика."""
    args = context.args or []
    if args and args[0].lstrip("-").isdigit():
        return int(args[0])
    return getattr(update.effective_message, "message_thread_id", None)


async def cmd_silent_add(update, context) -> None:
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    tid = _resolve_tid(update, context)
    if not tid:
        await update.effective_message.reply_text(
            "Укажи thread_id или вызови команду внутри топика."
        )
        return
    if add(tid):
        await update.effective_message.reply_text(
            f"🔇 Топик {tid} добавлен в тихие — автотриггеры выключены."
        )
    else:
        await update.effective_message.reply_text(
            f"Топик {tid} уже в списке тихих."
        )


async def cmd_silent_del(update, context) -> None:
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    tid = _resolve_tid(update, context)
    if not tid:
        await update.effective_message.reply_text(
            "Укажи thread_id или вызови команду внутри топика."
        )
        return
    if remove(tid):
        await update.effective_message.reply_text(
            f"🔔 Топик {tid} убран из тихих."
        )
    else:
        await update.effective_message.reply_text(
            f"Топика {tid} нет в списке тихих."
        )


async def cmd_silent_list(update, context) -> None:
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    ids = list_all()
    if not ids:
        await update.effective_message.reply_text(
            "Список тихих топиков пуст.\n"
            "Добавить текущий: /silent_add"
        )
        return
    cur = getattr(update.effective_message, "message_thread_id", None)
    lines = []
    for t in ids:
        mark = "  ← текущий" if cur and t == cur else ""
        lines.append(f"• {t}{mark}")
    await update.effective_message.reply_text(
        "🔇 Тихие топики (автотриггеры выключены):\n" + "\n".join(lines)
    )


def register(app) -> None:
    from telegram.ext import CommandHandler
    app.add_handler(CommandHandler("silent_add", cmd_silent_add))
    app.add_handler(CommandHandler("silent_del", cmd_silent_del))
    app.add_handler(CommandHandler("silent_list", cmd_silent_list))
    log.info("silent_threads registered")
