"""Authenticated, bounded incoming-DM attachment receiver.

This endpoint is deliberately separate from the legacy text notification.
Only the server-selected owner topic is permitted. No supplied file paths,
remote URLs, destination IDs, or arbitrary Bot API method names are accepted.
"""
from __future__ import annotations

import hmac
import io
import os
import unicodedata

from aiohttp import web

MAX_BYTES = 20 * 1024 * 1024
MAX_META_BYTES = 4096
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MEDIA_KINDS = frozenset({"photo", "video", "voice", "audio", "animation",
                         "document", "sticker", "video_note"})


class InvalidMedia(ValueError):
    pass


def safe_filename(value):
    name = str(value or "attachment").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C")
    return name[:160] if name not in ("", ".", "..") else "attachment"


def caption(name, preview):
    # Plain text: no HTML injection. Preserve sender before truncating.
    text = "📨 Новое личное сообщение в Telegram\nОт: " + name[:128] + "\n" + preview
    return text.encode("utf-16-le")[:2048].decode("utf-16-le", errors="ignore")


async def read_bounded(part, limit):
    data = bytearray()
    while True:
        chunk = await part.read_chunk(size=65536)
        if not chunk:
            break
        if len(data) + len(chunk) > limit:
            raise InvalidMedia("part_too_large")
        data.extend(chunk)
    return bytes(data)


async def read_media(request):
    if request.content_length is not None and request.content_length > MAX_BYTES + 32768:
        raise InvalidMedia("body_too_large")
    reader = await request.multipart()
    fields = {}
    payload = None
    filename = None
    seen = set()
    while True:
        part = await reader.next()
        if part is None:
            break
        key = part.name
        if key in seen or key not in {"name", "preview", "kind", "file"}:
            raise InvalidMedia("invalid_field")
        seen.add(key)
        if key == "file":
            filename = safe_filename(part.filename)
            payload = await read_bounded(part, MAX_BYTES)
        else:
            fields[key] = (await read_bounded(part, MAX_META_BYTES)).decode("utf-8")
    if not payload or fields.get("kind") not in MEDIA_KINDS or "name" not in fields:
        raise InvalidMedia("missing_media")
    return fields, filename, payload


async def private_topic(bot, chat_id, owner_id):
    """Fail closed: a group topic is not a private chat by itself.

    Require exactly the configured owner and this bot. Never fall back to
    another chat when the member list cannot be proven sufficiently small.
    """
    me = await bot.get_me()
    count = await bot.get_chat_member_count(chat_id)
    if count != 2 or me.id == owner_id:
        return False
    owner = await bot.get_chat_member(chat_id, owner_id)
    member = await bot.get_chat_member(chat_id, me.id)
    return owner.status in ("creator", "administrator", "member") and member.status in (
        "administrator", "member")


async def send_media(bot, chat_id, topic_id, fields, filename, payload):
    kind = fields["kind"]
    handle = io.BytesIO(payload)
    handle.name = filename
    options = dict(chat_id=chat_id, message_thread_id=topic_id,
                   protect_content=True, caption=caption(fields["name"], fields.get("preview", "")))
    if kind == "photo" and len(payload) <= MAX_PHOTO_BYTES:
        return await bot.send_photo(photo=handle, **options)
    if kind == "video":
        return await bot.send_video(video=handle, **options)
    if kind == "voice":
        return await bot.send_voice(voice=handle, **options)
    if kind == "audio":
        return await bot.send_audio(audio=handle, **options)
    if kind == "animation":
        return await bot.send_animation(animation=handle, **options)
    # Stickers and round videos lack captions in the Bot API. A single
    # document preserves the original and sender without a second send.
    return await bot.send_document(document=handle, filename=filename, **options)


def make_handler(bot, *, chat_id, topic_id, owner_id):
    async def handler(request):
        token = os.environ.get("NPCORE_DM_MEDIA_TOKEN", "")
        supplied = request.headers.get("Authorization", "")
        if len(token) < 32 or not hmac.compare_digest(
                supplied.encode("utf-8"), ("Bearer " + token).encode("utf-8")):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        if request.content_type != "multipart/form-data":
            return web.json_response({"ok": False, "error": "invalid_content_type"}, status=415)
        try:
            if not await private_topic(bot, chat_id, owner_id):
                return web.json_response({"ok": False, "error": "destination_not_private"}, status=403)
        except Exception:
            return web.json_response({"ok": False, "error": "destination_unverified"}, status=503)
        try:
            fields, filename, payload = await read_media(request)
        except (ValueError, UnicodeError, web.HTTPException):
            return web.json_response({"ok": False, "error": "invalid_media"}, status=400)
        try:
            await send_media(bot, chat_id, topic_id, fields, filename, payload)
        except Exception:
            # Do not log filenames, message text, attachment contents or tokens.
            return web.json_response({"ok": False, "error": "delivery_failed"}, status=502)
        return web.json_response({"ok": True})
    return handler
