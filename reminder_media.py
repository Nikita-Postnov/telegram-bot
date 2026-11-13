"""Локальные вложения MiniApp при доставке сработавших напоминаний."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

ATTACH_ROOT = Path("/root/telegram_bot/Data/attachments")
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_PHOTO_BYTES = 10 * 1024 * 1024


def caption_fits(text: str) -> bool:
    """Лимит Telegram для подписи — 1024 символа UTF-16."""
    return len(text.encode("utf-16-le")) // 2 <= 1024


def stored_files(reminder):
    """Получить только существующие файлы, принадлежащие этому напоминанию."""
    raw = getattr(reminder, "attachments", None)
    if not raw:
        return []
    try:
        attachments = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        logging.warning("reminder attachments: invalid JSON | id=%s", reminder.id)
        return []
    if not isinstance(attachments, list):
        logging.warning("reminder attachments: invalid list | id=%s", reminder.id)
        return []

    result = []
    directory = ATTACH_ROOT / ("rem_" + str(int(reminder.id)))
    for meta in attachments[:10]:
        if not isinstance(meta, dict):
            continue
        file_id, name = meta.get("id"), meta.get("name")
        if not isinstance(file_id, str) or not re.fullmatch(r"[0-9a-f]{12}", file_id):
            logging.warning("reminder attachments: invalid ID | id=%s", reminder.id)
            continue
        if (not isinstance(name, str) or not name or len(name) > 255
                or name in (".", "..") or Path(name).name != name
                or "\\" in name or any(ord(ch) < 32 for ch in name)):
            logging.warning("reminder attachments: invalid filename | id=%s", reminder.id)
            continue
        path = directory / (file_id + "_" + name)
        try:
            size = path.stat().st_size
            if path.is_symlink() or not path.is_file() or not 0 < size <= MAX_FILE_BYTES:
                raise ValueError("bad file")
        except (OSError, ValueError):
            logging.warning("reminder attachments: missing or invalid file | id=%s", reminder.id)
            continue
        mime = meta.get("mime")
        result.append((path, name, mime if isinstance(mime, str) else "application/octet-stream", size))
    return result


async def send_file(bot, reminder, file, thread, silent, *, caption=None, keyboard=None):
    """Отправить файл напрямую через Telegram API из защищённого хранилища."""
    path, name, mime, size = file
    options = {
        "chat_id": reminder.chat_id,
        "message_thread_id": thread,
        "disable_notification": silent,
    }
    if caption is not None:
        options["caption"] = caption
    if keyboard is not None:
        options["reply_markup"] = keyboard

    with path.open("rb") as handle:
        if mime in ("image/jpeg", "image/png") and size <= MAX_PHOTO_BYTES:
            return await bot.send_photo(photo=handle, **options)
        if mime == "video/mp4":
            return await bot.send_video(video=handle, supports_streaming=True, **options)
        return await bot.send_document(document=handle, filename=name, **options)
