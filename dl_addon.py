# dl_addon.py — /dl <url>: скачать медиа (видео/аудио/фото) по ссылке и отдать в чат
import asyncio
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

logger = logging.getLogger("dl_addon")

_YTDLP = "/root/telegram_bot/venv/bin/yt-dlp"
_TG_LIMIT = 50 * 1024 * 1024
_PHOTO_LIMIT = 10 * 1024 * 1024
_MAX_FILESIZE = "49M"
_DL_TIMEOUT = 240
_URL_RE = re.compile(r"https?://\S+")
_AUDIO_WORDS = {"audio", "mp3", "звук", "аудио"}
_IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff")
_VIDEO_HEIGHTS = (720, 480, 360)   # тиерный подбор под лимит 50 МБ

_YT_PLAYER_CLIENT = "tv,web_safari,mweb"
_BOTCHECK_MARKERS = ("sign in to confirm", "not a bot", "confirm you", "login required", "cookies")

try:
    from proxy_config import PROXY_URL
except Exception:
    PROXY_URL = ""


def _extract_url(text: str) -> str:
    m = _URL_RE.search(text or "")
    return m.group(0).rstrip(").,>]") if m else ""


def _is_youtube(url: str) -> bool:
    return bool(re.search(r"(youtube\.com|youtu\.be)", url or "", re.I))


def _looks_like_image(url: str) -> bool:
    return url.split("?", 1)[0].lower().endswith(_IMG_EXT)


def _ext_from_ctype(ctype: str) -> str:
    return {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
            "image/gif": "gif", "image/bmp": "bmp"}.get(ctype.split(";")[0].strip(), "")


def _ydl_args(url: str, audio: bool, outtmpl: str, yt_client: str = "", height: int = 720) -> list:
    base = [_YTDLP, "--no-playlist", "--no-progress", "--quiet", "--no-warnings",
            "--socket-timeout", "30", "--max-filesize", _MAX_FILESIZE, "-o", outtmpl]
    if PROXY_URL:
        base += ["--proxy", PROXY_URL]
    if yt_client:
        base += ["--extractor-args", f"youtube:player_client={yt_client}"]
    if audio:
        base += ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "5"]
    else:
        base += ["-f", f"bv*[height<={height}]+ba/b[height<={height}]/b",
                 "--merge-output-format", "mp4"]
    base.append(url)
    return base


async def _run(args: list):
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=_DL_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        return None, b"timeout"
    return proc.returncode, (stderr or b"")


async def _attempt(url: str, audio: bool, tmp: str, outtmpl: str, height: int):
    """Одна попытка yt-dlp. Возвращает (path|None, err|None, too_big)."""
    rc, stderr = await _run(_ydl_args(url, audio, outtmpl, height=height))
    if rc not in (0, None) and _is_youtube(url):
        low = stderr.decode("utf-8", "replace").lower()
        if any(m in low for m in _BOTCHECK_MARKERS):
            logger.info("dl: youtube anti-bot, retry player_client=%s", _YT_PLAYER_CLIENT)
            for p in Path(tmp).glob("*"):
                try:
                    p.unlink()
                except Exception:
                    pass
            rc, stderr = await _run(
                _ydl_args(url, audio, outtmpl, yt_client=_YT_PLAYER_CLIENT, height=height))
    if rc is None:
        return None, "⏳ Таймаут скачивания.", False
    if rc != 0:
        err = stderr.decode("utf-8", "replace")
        low = err.lower()
        if "max-filesize" in low or "larger than" in low:
            return None, None, True
        if "unsupported url" in low or "no video" in low:
            return None, "🤷 Не распознал ссылку (источник не поддерживается).", False
        if any(m in low for m in _BOTCHECK_MARKERS):
            return None, "🔒 YouTube требует вход/каптчу для этого IP. Обнови yt-dlp или добавь куки.", False
        short = err.strip().splitlines()[-1] if err.strip() else "ошибка yt-dlp"
        return None, f"❌ {short[:250]}", False
    files = [p for p in Path(tmp).iterdir() if p.is_file()]
    if not files:
        return None, "❌ Файл не скачался.", False
    path = max(files, key=lambda p: p.stat().st_size)
    if path.stat().st_size > _TG_LIMIT:
        return None, None, True
    return str(path), None, False


async def _download(url: str, audio: bool, status=None):
    tmp = tempfile.mkdtemp(prefix="dl_")
    outtmpl = os.path.join(tmp, "%(title).80s.%(ext)s")
    try:
        if audio:
            path, err, _too = await _attempt(url, True, tmp, outtmpl, 0)
            if path:
                return path, None
            shutil.rmtree(tmp, ignore_errors=True)
            return None, err or "📦 Аудио больше 50 МБ."
        last_err = None
        for idx, h in enumerate(_VIDEO_HEIGHTS):
            if idx > 0:
                if status:
                    try:
                        await status.edit_text(f"⬇️ Великовато, пробую {h}p…")
                    except Exception:
                        pass
                for p in Path(tmp).glob("*"):
                    try:
                        p.unlink()
                    except Exception:
                        pass
            path, err, too_big = await _attempt(url, False, tmp, outtmpl, h)
            if path:
                return path, None
            last_err = err
            if not too_big:
                break
        shutil.rmtree(tmp, ignore_errors=True)
        return None, last_err or "📦 Даже в 360p не влезает в 50 МБ — попробуй 🎧 звук."
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        logger.exception("dl error: %r", e)
        return None, f"❌ Ошибка: {e}"


async def _fetch_image(url: str):
    import httpx
    tmp = tempfile.mkdtemp(prefix="dl_img_")
    last = "сеть"
    ua = {"User-Agent": "Mozilla/5.0"}
    for use_proxy in (False, True):
        kwargs = {"timeout": 30.0, "follow_redirects": True, "headers": ua}
        if use_proxy:
            if not PROXY_URL:
                continue
            kwargs["proxy"] = PROXY_URL
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                async with client.stream("GET", url) as r:
                    r.raise_for_status()
                    ctype = r.headers.get("content-type", "").lower()
                    if not ctype.startswith("image/"):
                        shutil.rmtree(tmp, ignore_errors=True)
                        return None, "not_image"
                    ext = _ext_from_ctype(ctype) or "jpg"
                    path = os.path.join(tmp, f"image.{ext}")
                    size = 0
                    with open(path, "wb") as f:
                        async for chunk in r.aiter_bytes():
                            size += len(chunk)
                            if size > _TG_LIMIT:
                                shutil.rmtree(tmp, ignore_errors=True)
                                return None, "📦 Картинка > 50 МБ — Telegram не пропустит."
                            f.write(chunk)
            return path, None
        except Exception as e:
            last = e
            continue
    shutil.rmtree(tmp, ignore_errors=True)
    logger.warning("image fetch failed: %r", last)
    return None, "❌ Не смог скачать картинку по ссылке."


def _audio_kb(token: str):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🎧 Только звук", callback_data=f"dla:{token}")]])


async def _send_media(message, path: str, audio: bool, kb=None):
    p = Path(path)
    try:
        with open(p, "rb") as f:
            if audio:
                await message.reply_audio(audio=f, title=p.stem[:64], reply_markup=kb)
            else:
                await message.reply_video(video=f, caption=p.stem[:1000],
                                          supports_streaming=True, reply_markup=kb)
    except Exception as e:
        logger.warning("send media failed (%r), fallback to document", e)
        with open(p, "rb") as f:
            await message.reply_document(document=f, reply_markup=kb)


async def _send_image(message, path: str):
    p = Path(path)
    size = p.stat().st_size
    try:
        if p.suffix.lower() == ".gif":
            with open(p, "rb") as f:
                await message.reply_animation(animation=f)
        elif size <= _PHOTO_LIMIT:
            with open(p, "rb") as f:
                await message.reply_photo(photo=f)
        else:
            with open(p, "rb") as f:
                await message.reply_document(document=f)
    except Exception as e:
        logger.warning("send image failed (%r), fallback document", e)
        with open(p, "rb") as f:
            await message.reply_document(document=f)


async def cmd_dl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    args = list(context.args or [])
    audio = False
    if args and args[0].lower() in _AUDIO_WORDS:
        audio, args = True, args[1:]
    url = _extract_url(" ".join(args))
    if not url and msg.reply_to_message:
        url = _extract_url(msg.reply_to_message.text or msg.reply_to_message.caption or "")
    if not url:
        await msg.reply_text(
            "📥 /dl <ссылка> — скачаю видео/фото и пришлю в чат.\n"
            "🎧 /dl audio <ссылка> — только звук (mp3).\n"
            "🖼 Картинки тоже умею (прямая ссылка на изображение).\n"
            "Работает и реплаем на сообщение со ссылкой. Лимит — 50 МБ.")
        return
    status = await msg.reply_text("⬇️ Качаю звук…" if audio else "⬇️ Качаю…")
    is_img = False
    if audio:
        path, err = await _download(url, True, status)
    elif _looks_like_image(url):
        path, err = await _fetch_image(url)
        is_img = path is not None
        if err == "not_image":
            path, err = await _download(url, False, status)
            is_img = False
    else:
        path, err = await _download(url, False, status)
        if err and "не распознал" in err.lower():
            ipath, _ierr = await _fetch_image(url)
            if ipath:
                path, err, is_img = ipath, None, True
    if err:
        shown = "🤷 Не распознал ссылку." if err == "not_image" else err
        try:
            await status.edit_text(shown)
        except Exception:
            pass
        return
    if is_img:
        await _send_image(msg, path)
    else:
        kb = None
        if not audio:
            seq = int(context.bot_data.get("_dl_seq", 0)) + 1
            context.bot_data["_dl_seq"] = seq
            token = str(seq)
            store = context.user_data.setdefault("dl_urls", {})
            store[token] = url
            if len(store) > 30:
                for k in list(store)[:-30]:
                    store.pop(k, None)
            kb = _audio_kb(token)
        await _send_media(msg, path, audio, kb)
    try:
        await status.delete()
    except Exception:
        pass
    shutil.rmtree(Path(path).parent, ignore_errors=True)


async def cb_dl_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram.ext import ApplicationHandlerStop
    query = update.callback_query
    if not query:
        return
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        await query.answer("Недоступно", show_alert=True)
        raise ApplicationHandlerStop
    token = (query.data or "").split(":", 1)[-1]
    url = (context.user_data.get("dl_urls") or {}).get(token)
    if not url:
        await query.answer("Ссылка устарела — пришли /dl audio <url>", show_alert=True)
        raise ApplicationHandlerStop
    await query.answer("Качаю звук…")
    status = await query.message.reply_text("⬇️ Качаю звук…")
    path, err = await _download(url, True, status)
    if err:
        try:
            await status.edit_text(err)
        except Exception:
            pass
        raise ApplicationHandlerStop
    await _send_media(query.message, path, True, None)
    try:
        await status.delete()
    except Exception:
        pass
    shutil.rmtree(Path(path).parent, ignore_errors=True)
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    raise ApplicationHandlerStop
