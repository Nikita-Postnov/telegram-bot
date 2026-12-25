"""Loopback-only media endpoint for NPCore DM monitor."""
import asyncio
from contextlib import closing
import hmac
import io
import logging
import os
import re
import sqlite3
import time
import unicodedata
from pathlib import Path

from aiohttp import web
from telegram.error import BadRequest

MAX_BYTES = 20 * 1024 * 1024
KEY_PATH = Path('/root/tg_userbot/Data/notify.key')
RECEIPTS = KEY_PATH.parent / 'dm_media_tg_receipts.sqlite3'
KINDS = {'photo','video','voice','audio','animation','document','sticker','video_note','text'}


def reply(ok, status=200, error=None):
    return web.json_response({'ok':ok, **({'error':error} if error else {})}, status=status)


async def read_part(part, limit):
    data = bytearray()
    while True:
        chunk = await part.read_chunk(size=65536)
        if not chunk:
            return bytes(data)
        if len(data) + len(chunk) > limit:
            raise ValueError('too large')
        data.extend(chunk)


def name_safe(value):
    name = str(value or 'attachment').replace('\\','/').rsplit('/',1)[-1]
    name = ''.join(c for c in name if unicodedata.category(c)[0] != 'C')[:150]
    return name if name not in ('','.','..') else 'attachment'


async def parse(request):
    if request.content_length is not None and request.content_length > MAX_BYTES + 32768:
        raise ValueError('too large')
    fields, data, name = {}, None, None
    reader = await request.multipart()
    seen = set()
    while True:
        part = await reader.next()
        if part is None:
            break
        k = part.name
        if k in seen or k not in ('event_key','name','preview','kind','file'):
            raise ValueError('field')
        seen.add(k)
        if k == 'file':
            data, name = await read_part(part, MAX_BYTES), name_safe(part.filename)
        else:
            fields[k] = (await read_part(part, 4096)).decode('utf-8')
    if set(fields) != {'event_key','name','preview','kind'} or fields['kind'] not in KINDS or data is None:
        raise ValueError('missing')
    if not re.fullmatch(r'[1-9]\d{0,19}:[1-9]\d{0,19}', fields['event_key']) or bool(data) == (fields['kind'] == 'text'):
        raise ValueError('invalid payload')
    return fields, name, data


def caption(fields):
    s = '📨 Новое личное сообщение в Telegram\nОт: ' + fields['name'][:128] + '\n' + fields['preview']
    return s.encode('utf-16-le')[:2048].decode('utf-16-le',errors='ignore')


async def destination(bot, chat_id, topic_id, owner_id):
    if type(owner_id) is not int or owner_id <= 0:
        raise ValueError('invalid owner')
    private = {'chat_id': owner_id}
    if type(chat_id) is not int or chat_id >= 0 or type(topic_id) is not int or topic_id <= 0:
        return private

    async def verify():
        chat = await bot.get_chat(chat_id)
        if (getattr(chat, 'type', None) != 'supergroup' or not getattr(chat, 'is_forum', False)
                or getattr(chat, 'username', None) or getattr(chat, 'active_usernames', None)):
            return False
        me = await bot.get_me()
        if type(me.id) is not int or me.id == owner_id:
            return False
        if await bot.get_chat_member_count(chat_id) != 2:
            return False
        owner = await bot.get_chat_member(chat_id, owner_id)
        member = await bot.get_chat_member(chat_id, me.id)
        return (getattr(owner, 'status', None) == 'creator'
                and getattr(member, 'status', None) in ('administrator', 'member'))
    try:
        if await asyncio.wait_for(verify(), timeout=12):
            return {'chat_id': chat_id, 'message_thread_id': topic_id}
    except Exception:
        pass
    return private


READ_GATE_PATH = KEY_PATH.parent / 'dm_read_gate.sock'


class AlreadyRead(Exception):
    pass


class ReadStateUnavailable(Exception):
    pass


async def ensure_unread(event_key):
    # Synthetic administrative canaries have never belonged to an actual DM.
    if event_key.startswith('9999999999999999999:'):
        return
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(READ_GATE_PATH), limit=128), timeout=2)
        writer.write(event_key.encode('ascii') + b'\n')
        await asyncio.wait_for(writer.drain(), timeout=2)
        state = await asyncio.wait_for(reader.readline(), timeout=12)
    except Exception as exc:
        raise ReadStateUnavailable() from exc
    finally:
        if writer is not None:
            writer.close()
    if state == b'read\n':
        raise AlreadyRead()
    if state != b'unread\n':
        raise ReadStateUnavailable()


def _npcore_webm_preview(data):
    import subprocess
    if (not isinstance(data, bytes) or not 4 <= len(data) <= 1024 * 1024
            or data[:4] != bytes.fromhex('1a45dfa3')):
        return None
    args = ['/usr/bin/ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
            '-max_alloc', '67108864', '-protocol_whitelist', 'pipe',
            '-threads', '1', '-max_pixels', '1048576', '-c:v', 'libvpx-vp9',
            '-f', 'matroska', '-t', '3.2', '-i', 'pipe:0',
            '-filter_complex_threads', '1', '-filter_complex',
            "[0:v]trim=duration=3.2,fps=15,scale=w='min(512,iw)':h='min(512,ih)':force_original_aspect_ratio=decrease:flags=lanczos,split[a][b];[a]palettegen=reserve_transparent=1[p];[b][p]paletteuse=alpha_threshold=128",
            '-t', '3.2', '-frames:v', '48', '-an', '-loop', '0',
            '-fs', '8388608', '-f', 'gif', 'pipe:1']
    try:
        result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=12, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = result.stdout
    if (result.returncode or not 14 <= len(out) <= 8388608
            or out[:6] not in (b'GIF87a', b'GIF89a') or out[-1:] != b';'):
        return None
    return out


async def send(bot, route, fields, name, data):
    kind = fields['kind']
    options = dict(route, protect_content=True, parse_mode=None, write_timeout=40, read_timeout=35, connect_timeout=10)
    text = caption(fields)
    if kind == 'text':
        await ensure_unread(fields['event_key'])
        await bot.send_message(text=text, disable_web_page_preview=True, **options)
        return False
    # NPCORE_DM_WEBM_PREVIEW_3_4_1
    if kind == 'sticker' and name.lower().endswith('.webm'):
        preview = await asyncio.to_thread(_npcore_webm_preview, data)
        if preview is not None:
            animation = io.BytesIO(preview)
            animation.name = 'sticker.gif'
            try:
                await ensure_unread(fields['event_key'])
                await bot.send_animation(animation=animation, caption=text, **options)
                return True
            except BadRequest:
                # Only a definite API rejection permits fallback to the original.
                pass
    def handle():
        f = io.BytesIO(data)
        f.name = name
        return f
    methods = {'photo':('send_photo','photo'), 'video':('send_video','video'),
               'voice':('send_voice','voice'), 'audio':('send_audio','audio'),
               'animation':('send_animation','animation')}
    if kind == 'photo' and len(data) > 10 * 1024 * 1024:
        kind = 'document'
    if kind in methods:
        method, arg = methods[kind]
        try:
            await ensure_unread(fields['event_key'])
            await getattr(bot, method)(**{arg:handle()}, caption=text, **options)
            return True
        except BadRequest:
            # Definite rejection only. Never retry as another type after a timeout.
            pass
    try:
        await ensure_unread(fields['event_key'])
        await bot.send_document(document=handle(), filename=name, caption=text, **options)
        return True
    except BadRequest:
        await ensure_unread(fields['event_key'])
        await bot.send_message(text=text + '\n[Вложение не принято Telegram]',
                               disable_web_page_preview=True, **options)
        return False


def receipt(event_key, mark=None):
    with closing(sqlite3.connect(str(RECEIPTS), timeout=5)) as conn, conn:
        os.chmod(RECEIPTS, 0o600)
        conn.execute('CREATE TABLE IF NOT EXISTS delivered (event_key TEXT PRIMARY KEY, ts REAL NOT NULL, attachment INTEGER NOT NULL DEFAULT 0)')
        if 'attachment' not in {r[1] for r in conn.execute('PRAGMA table_info(delivered)')}:
            conn.execute('ALTER TABLE delivered ADD COLUMN attachment INTEGER NOT NULL DEFAULT 0')
        conn.execute('DELETE FROM delivered WHERE ts < ?', (time.time() - 30 * 86400,))
        if mark is not None:
            conn.execute('INSERT OR IGNORE INTO delivered(event_key,ts,attachment) VALUES (?,?,?)', (event_key,time.time(),int(mark)))
        r = conn.execute('SELECT attachment FROM delivered WHERE event_key=?',(event_key,)).fetchone()
        return bool(r[0]) if r is not None else None


def make_handler(bot, *, chat_id, topic_id, owner_id):
    lock = asyncio.Lock()
    async def handler(request):
        if request.remote not in ('127.0.0.1','::1','::ffff:127.0.0.1'):
            return reply(False,403,'local_only')
        try:
            key = KEY_PATH.read_text(encoding='utf-8').strip()
        except OSError:
            return reply(False,503,'not_configured')
        supplied = request.headers.get('X-NPCore-Notify-Key','')
        if not key or not supplied or not hmac.compare_digest(supplied.encode(),key.encode()):
            return reply(False,401,'unauthorized')
        if request.content_type != 'multipart/form-data':
            return reply(False,415,'invalid_content_type')
        async with lock:
            try:
                fields, name, data = await parse(request)
            except (ValueError, UnicodeError, web.HTTPException):
                return reply(False,400,'invalid_media')
            try:
                delivered = await asyncio.to_thread(receipt, fields['event_key'])
                if delivered is not None:
                    return web.json_response({'ok':True,'attachment_delivered':delivered})
                route = await destination(bot, chat_id, topic_id, owner_id)
                delivered = await send(bot, route, fields, name, data)
                await asyncio.to_thread(receipt, fields['event_key'], delivered)
            except AlreadyRead:
                return web.json_response({'ok':True,'suppressed':'read','attachment_delivered':False})
            except ReadStateUnavailable:
                return reply(False,503,'read_state_unavailable')
            except Exception as exc:
                logging.getLogger(__name__).warning('notify_dm_media failed (%s)',type(exc).__name__)
                return reply(False,502,'delivery_failed')
            return web.json_response({'ok':True,'attachment_delivered':delivered,
                                      'delivery_route':'topic' if 'message_thread_id' in route else 'private'})
    return handler
