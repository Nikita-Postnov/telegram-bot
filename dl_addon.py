# dl_addon.py — /dl: скачивание медиа с очередью (/dlq), один воркер, отмена/удаление
import asyncio
import html
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

logger = logging.getLogger("dl_addon")

_YTDLP = "/root/telegram_bot/venv/bin/yt-dlp"
_COOKIES = "/root/telegram_bot/Data/cookies.txt"
_IG_PROXY = "/root/telegram_bot/Data/ig_proxy.txt"
_IG_COOKIES = "/root/telegram_bot/Data/ig_cookies.txt"
_TG_LIMIT = 50 * 1024 * 1024
_VIDEO_LIMIT = 20 * 1024 * 1024  # порог отдачи видео через прокси (тюнить)
_PHOTO_LIMIT = 10 * 1024 * 1024
_MAX_FILESIZE = "49M"
_DL_TIMEOUT = 360
_STALL_TIMEOUT = 45  # нет строк прогресса столько секунд -> зависло, убить
_STALL_RETRIES = 2  # автоповторов при зависании (stall)
_STALL_RETRY_PAUSE = 3  # пауза между повторами, сек
_PROG_EDIT_INTERVAL = 2.0  # как часто редактировать статус-сообщение
_PROG_TMPL = "download:PROG|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|%(info.vcodec)s"
_PROBE_TIMEOUT = 25
_PICK_MAX = 10
_HISTORY = 5
_URL_RE = re.compile(r"https?://\S+")
_AUDIO_WORDS = {"audio", "mp3", "звук", "аудио"}
_IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff")
_VIDEO_HEIGHTS = (480, 360)
_YT_PLAYER_CLIENT = "tv,web_safari,mweb"
_BOTCHECK_MARKERS = ("sign in to confirm", "not a bot", "confirm you", "login required", "cookies")

_JOBS = []
_JOB_SEQ = 0
_AUDIO_SEQ = 0
_AUDIO_URLS = {}
_BOT = None
_WORKER = None
_CUR_TASK = None
_CUR_JOB = None
_WAKE = asyncio.Event()
_PROGRESS = None  # активный колбэк прогресса (воркер однопоточный)

try:
    from proxy_config import PROXY_URL
except Exception:
    PROXY_URL = ""


def _extract_url(text: str) -> str:
    m = _URL_RE.search(text or "")
    return m.group(0).rstrip(").,>]") if m else ""


def _is_youtube(url: str) -> bool:
    return bool(re.search(r"(youtube\.com|youtu\.be)", url or "", re.I))


def _is_instagram(url: str) -> bool:
    return bool(re.search(r"instagram\.com", url or "", re.I))


def _cookies_for(url: str) -> str:
    """Для Instagram — отдельные IG-куки (если есть), иначе общий cookies.txt."""
    if _is_instagram(url) and os.path.exists(_IG_COOKIES):
        return _IG_COOKIES
    return _COOKIES


def _probe_worthy(url: str) -> bool:
    u = (url or "").lower()
    return not ("youtube.com/watch" in u or "youtu.be/" in u)


def _looks_like_image(url: str) -> bool:
    return url.split("?", 1)[0].lower().endswith(_IMG_EXT)


def _ext_from_ctype(ctype: str) -> str:
    return {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
            "image/gif": "gif", "image/bmp": "bmp"}.get(ctype.split(";")[0].strip(), "")


def _ydl_args(url, audio, outtmpl, yt_client="", height=720, playlist_items=""):
    base = [_YTDLP, "--newline", "--progress-template", _PROG_TMPL, "--no-warnings",
            "--socket-timeout", "20", "--retries", "2", "--extractor-retries", "1",
            "--max-filesize", _MAX_FILESIZE, "-o", outtmpl]
    if playlist_items:
        base += ["--playlist-items", playlist_items]
    else:
        base += ["--no-playlist"]
    if PROXY_URL:
        base += ["--proxy", PROXY_URL]
    _ck = _cookies_for(url)
    if os.path.exists(_ck):
        base += ["--cookies", _ck]
    if not yt_client and _is_youtube(url):
        yt_client = _YT_PLAYER_CLIENT
    if yt_client:
        base += ["--extractor-args", f"youtube:player_client={yt_client}"]
    if audio:
        base += ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "5"]
    else:
        base += ["-f", f"bv*[height<={height}]+ba/b[height<={height}]/b", "--merge-output-format", "mp4"]
    base.append(url)
    return base


def _fmt_size(n):
    if n is None or n < 0:
        return "?"
    n = float(n)
    for unit in ("\u0411", "\u041a\u0411", "\u041c\u0411", "\u0413\u0411"):
        if n < 1024:
            return f"{n:.0f}\u00a0{unit}" if unit == "\u0411" else f"{n:.1f}\u00a0{unit}"
        n /= 1024
    return f"{n:.1f}\u00a0\u0422\u0411"

def _fmt_eta(sec):
    if sec is None or sec < 0:
        return ""
    sec = int(sec)
    return f"{sec // 60:02d}:{sec % 60:02d}"

def _fmt_progress(downloaded, total, speed, eta, kind=""):
    label = "\u2b07\ufe0f"
    if kind == "video":
        label = "\u2b07\ufe0f \u0432\u0438\u0434\u0435\u043e"
    elif kind == "audio":
        label = "\u2b07\ufe0f \u0430\u0443\u0434\u0438\u043e"
    if total and total > 0:
        head = f"{label} {downloaded / total * 100:.0f}%"
    else:
        head = f"{label} {_fmt_size(downloaded)}"
    parts = [head]
    if speed:
        parts.append(f"{_fmt_size(speed)}/\u0441")
    eta_s = _fmt_eta(eta)
    if eta_s:
        parts.append(f"~{eta_s}")
    return " \u00b7 ".join(parts)

def _parse_prog(line):
    try:
        p = line.split("|")
        if p[0] != "PROG" or len(p) < 6:
            return None
        def num(x):
            x = x.strip()
            return None if x in ("", "NA", "None") else float(x)
        downloaded = num(p[1]) or 0.0
        total = num(p[2]) or num(p[3])
        vcodec = (p[6].strip() if len(p) > 6 else "")
        if vcodec == "none":
            kind = "audio"
        elif vcodec and vcodec not in ("NA", "None"):
            kind = "video"
        else:
            kind = ""
        return downloaded, total, num(p[4]), num(p[5]), kind
    except Exception:
        return None

async def _emit(text):
    cb = _PROGRESS
    if cb is None:
        return
    try:
        await cb(text)
    except Exception:
        pass

class _Status:
    def __init__(self, bot, chat_id, mid):
        self._bot = bot
        self._chat = chat_id
        self._mid = mid
        self._last_t = 0.0
        self._last = ""

    async def edit(self, text, force=False):
        now = time.monotonic()
        if not force and (text == self._last or now - self._last_t < _PROG_EDIT_INTERVAL):
            return
        self._last_t = now
        self._last = text
        try:
            await self._bot.edit_message_text(text, chat_id=self._chat, message_id=self._mid)
        except Exception:
            pass

    async def delete(self):
        try:
            await self._bot.delete_message(self._chat, self._mid)
        except Exception:
            pass

async def _run(args):
    proc = await asyncio.create_subprocess_exec(
        "nice", "-n", "15", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    deadline = time.monotonic() + _DL_TIMEOUT
    errbuf = []
    last_txt = ""
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                return None, b"timeout"
            try:
                line = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=min(_STALL_TIMEOUT, remaining))
            except asyncio.TimeoutError:
                proc.kill()
                return None, b"stall"
            if not line:
                break
            txt = line.decode("utf-8", "replace").rstrip("\r\n")
            if txt.startswith("PROG|"):
                pr = _parse_prog(txt)
                if pr is not None:
                    out = _fmt_progress(*pr)
                    if out != last_txt:
                        last_txt = out
                        await _emit(out)
            else:
                if txt.strip():
                    errbuf.append(txt)
                    if len(errbuf) > 40:
                        errbuf.pop(0)
                low = txt.lower()
                if "[merger]" in low or "merging formats" in low:
                    await _emit("\U0001f501 \u0441\u043a\u043b\u0435\u0439\u043a\u0430\u2026")
        await proc.wait()
        return proc.returncode, ("\n".join(errbuf)).encode("utf-8")
    except asyncio.CancelledError:
        proc.kill()
        raise


async def _run_out(args, timeout=_DL_TIMEOUT):
    proc = await asyncio.create_subprocess_exec(
        "nice", "-n", "15", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode, (stdout or b""), (stderr or b"")
    except asyncio.TimeoutError:
        proc.kill()
        return None, b"", b"timeout"
    except asyncio.CancelledError:
        proc.kill()
        raise


async def _probe(url: str) -> int:
    args = [_YTDLP, "--flat-playlist", "--playlist-end", str(_PICK_MAX + 1),
            "-J", "--no-warnings", "--socket-timeout", "20", "--retries", "2", "--extractor-retries", "1"]
    if PROXY_URL:
        args += ["--proxy", PROXY_URL]
    _ck = _cookies_for(url)
    if os.path.exists(_ck):
        args += ["--cookies", _ck]
    args.append(url)
    rc, out, _err = await _run_out(args, timeout=_PROBE_TIMEOUT)
    if rc is None or not out:
        return 0
    try:
        data = json.loads(out.decode("utf-8", "replace"))
    except Exception:
        return 0
    entries = data.get("entries")
    if isinstance(entries, list):
        return len([e for e in entries if e])
    return 1


async def _attempt(url, audio, tmp, outtmpl, height, playlist_items=""):
    _args0 = _ydl_args(url, audio, outtmpl, height=height, playlist_items=playlist_items)
    rc, stderr = await _run(_args0)
    _stall_tries = 0
    while rc is None and stderr == b"stall" and _stall_tries < _STALL_RETRIES:
        _stall_tries += 1
        for _p in Path(tmp).glob("*"):
            try:
                _p.unlink()
            except Exception:
                pass
        await _emit(f"⚠️ Завис, повтор {_stall_tries}/{_STALL_RETRIES}…")
        await asyncio.sleep(_STALL_RETRY_PAUSE)
        rc, stderr = await _run(_args0)
    if rc not in (0, None) and _is_youtube(url):
        low = stderr.decode("utf-8", "replace").lower()
        if any(m in low for m in _BOTCHECK_MARKERS):
            for p in Path(tmp).glob("*"):
                try:
                    p.unlink()
                except Exception:
                    pass
            rc, stderr = await _run(_ydl_args(url, audio, outtmpl, yt_client=_YT_PLAYER_CLIENT,
                                              height=height, playlist_items=playlist_items))
    if rc is None:
        if stderr == b"stall":
            return None, "⏳ Соединение зависало, скачать не удалось.", False
        return None, "⏳ Таймаут скачивания.", False
    if rc != 0:
        err = stderr.decode("utf-8", "replace")
        low = err.lower()
        if "max-filesize" in low or "larger than" in low:
            return None, None, True
        if "unsupported url" in low or "no video" in low:
            return None, "🤷 Не распознал ссылку (источник не поддерживается).", False
        if any(m in low for m in _BOTCHECK_MARKERS):
            return None, "🔒 Требует вход/каптчу для этого IP. Обнови yt-dlp или добавь куки.", False
        short = err.strip().splitlines()[-1] if err.strip() else "ошибка yt-dlp"
        return None, f"❌ {short[:250]}", False
    files = [p for p in Path(tmp).iterdir() if p.is_file()]
    if not files:
        return None, "❌ Файл не скачался.", False
    path = max(files, key=lambda p: p.stat().st_size)
    limit = _TG_LIMIT if audio else _VIDEO_LIMIT
    if path.stat().st_size > limit:
        return None, None, True
    return str(path), None, False


async def _download(url, audio, tmp, playlist_items=""):
    outtmpl = os.path.join(tmp, "%(title).80s.%(ext)s")
    if audio:
        path, err, _too = await _attempt(url, True, tmp, outtmpl, 0, playlist_items)
        return (path, None) if path else (None, err or "📦 Аудио больше 50 МБ.")
    last_err = None
    for idx, h in enumerate(_VIDEO_HEIGHTS):
        if idx > 0:
            for p in Path(tmp).glob("*"):
                try:
                    p.unlink()
                except Exception:
                    pass
        path, err, too_big = await _attempt(url, False, tmp, outtmpl, h, playlist_items)
        if path:
            return path, None
        last_err = err
        if not too_big:
            break
    return None, last_err or "📦 Видео не влезает в лимит отдачи (~20 МБ) даже в 360p — попробуй 🎧 звук."


async def _fetch_image(url, tmp):
    import httpx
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
                        return None, "not_image"
                    ext = _ext_from_ctype(ctype) or "jpg"
                    path = os.path.join(tmp, f"image.{ext}")
                    size = 0
                    with open(path, "wb") as f:
                        async for chunk in r.aiter_bytes():
                            size += len(chunk)
                            if size > _TG_LIMIT:
                                return None, "📦 Картинка > 50 МБ — Telegram не пропустит."
                            f.write(chunk)
            return path, None
        except Exception as e:
            last = e
            continue
    logger.warning("image fetch failed: %r", last)
    return None, "❌ Не смог скачать картинку по ссылке."


def _audio_kb(token):
    return InlineKeyboardMarkup([[InlineKeyboardButton("🎧 Только звук", callback_data=f"dla:{token}")]])


def _pick_kb(token, n):
    shown = min(n, _PICK_MAX)
    rows, row = [], []
    for i in range(1, shown + 1):
        row.append(InlineKeyboardButton(str(i), callback_data=f"dlp:{token}:{i}"))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(f"📥 Все (до {shown})", callback_data=f"dlp:{token}:all")])
    return InlineKeyboardMarkup(rows)


def _job_label(url, audio, is_image, pi):
    dom = re.sub(r"^https?://(www\.)?", "", url or "").split("/")[0][:22]
    tag = "🖼" if is_image else ("🎧" if audio else "🎬")
    return f"{tag} {dom}{f' #{pi}' if pi else ''}"


def _find_job(jid):
    return next((j for j in _JOBS if j["id"] == jid), None)


def _prune():
    finals = [j for j in _JOBS if j["status"] in ("done", "error", "cancelled")]
    if len(finals) > _HISTORY:
        drop = set(id(j) for j in finals[:-_HISTORY])
        _JOBS[:] = [j for j in _JOBS if id(j) not in drop]


def _ensure_worker(context):
    global _BOT, _WORKER
    _BOT = context.bot
    if _WORKER is None or _WORKER.done():
        _WORKER = asyncio.create_task(_worker())


def _enqueue(context, url, *, audio=False, is_image=False, pi="", chat_id, user_id, thread_id=None):
    global _JOB_SEQ
    _JOB_SEQ += 1
    job = {"id": _JOB_SEQ, "url": url, "audio": audio, "is_image": is_image, "pi": pi,
           "chat_id": chat_id, "user_id": user_id, "thread_id": thread_id, "status": "queued",
           "label": _job_label(url, audio, is_image, pi), "error": "", "ts": time.time()}
    _JOBS.append(job)
    _prune()
    _ensure_worker(context)
    _WAKE.set()
    return job


def _enqueue_reply(job):
    active = [j for j in _JOBS if j["status"] in ("queued", "running")]
    if len(active) <= 1:
        return f"🧾 #{job['id']} {job['label']} — качаю. /dlq — очередь."
    return f"🧾 #{job['id']} {job['label']} — в очереди, позиция {len(active)}. /dlq — управление."


async def _worker():
    global _CUR_TASK, _CUR_JOB
    for _d in Path(tempfile.gettempdir()).glob("dlq_*"):
        shutil.rmtree(_d, ignore_errors=True)
    while True:
        job = next((j for j in _JOBS if j["status"] == "queued"), None)
        if job is None:
            _WAKE.clear()
            await _WAKE.wait()
            continue
        job["status"] = "running"
        _CUR_JOB = job
        _CUR_TASK = asyncio.create_task(_process(job))
        try:
            await _CUR_TASK
        except asyncio.CancelledError:
            job["status"] = "cancelled"
        except Exception as e:
            logger.exception("worker job error: %r", e)
            if job["status"] == "running":
                job["status"] = "error"
                job["error"] = str(e)
        finally:
            _CUR_TASK = None
            _CUR_JOB = None
            _prune()


async def _process(job):
    tmp = tempfile.mkdtemp(prefix="dlq_")
    global _PROGRESS
    status = None
    try:
        url = job["url"]
        try:
            _m = await _BOT.send_message(job["chat_id"], f"⬇️ #{job['id']} {job['label']} — качаю…", message_thread_id=job["thread_id"])
            status = _Status(_BOT, job["chat_id"], _m.message_id)
            _PROGRESS = lambda t, _st=status: _st.edit(t)
        except Exception:
            status = None
        if job["is_image"]:
            path, err = await _fetch_image(url, tmp)
            if err == "not_image":
                path, err = await _download(url, False, tmp, playlist_items=job["pi"])
                job["is_image"] = False
        elif job["audio"]:
            path, err = await _download(url, True, tmp, playlist_items=job["pi"])
        else:
            path, err = await _download(url, False, tmp, playlist_items=job["pi"])
            if err and "не распознал" in err.lower():
                ipath, _ie = await _fetch_image(url, tmp)
                if ipath:
                    path, err, job["is_image"] = ipath, None, True
        if err:
            _PROGRESS = None
            if status:
                try:
                    await status.delete()
                except Exception:
                    pass
                status = None
            job["status"] = "error"
            job["error"] = err
            try:
                await _BOT.send_message(job["chat_id"], f"❌ #{job['id']} {job['label']}: {err}", message_thread_id=job["thread_id"])
            except Exception:
                pass
            return
        _PROGRESS = None
        if status:
            await status.edit("📤 отправляю…", force=True)
        send_url = None if (job["audio"] or job["is_image"]) else url
        await _send_result(job["chat_id"], path, job["audio"], job["is_image"], url=send_url, pi=job["pi"], thread_id=job["thread_id"])
        if status:
            await status.delete()
        status = None
        job["status"] = "done"
    except asyncio.CancelledError:
        job["status"] = "cancelled"
        try:
            await _BOT.send_message(job["chat_id"], f"⏹ Отменено: #{job['id']} {job['label']}", message_thread_id=job["thread_id"])
        except Exception:
            pass
        raise
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)
        logger.exception("process error: %r", e)
    finally:
        _PROGRESS = None
        if status:
            try:
                await status.delete()
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)


async def _send_result(chat_id, path, audio, is_image, url=None, pi="", thread_id=None):
    global _AUDIO_SEQ
    p = Path(path)
    size = p.stat().st_size
    try:
        if is_image:
            if p.suffix.lower() == ".gif":
                await _BOT.send_animation(chat_id, message_thread_id=thread_id, animation=p)
            elif size <= _PHOTO_LIMIT:
                await _BOT.send_photo(chat_id, message_thread_id=thread_id, photo=p)
            else:
                await _BOT.send_document(chat_id, message_thread_id=thread_id, document=p, write_timeout=600, read_timeout=120)
        elif audio:
            await _BOT.send_audio(chat_id, message_thread_id=thread_id, audio=p, title=p.stem[:64], write_timeout=600, read_timeout=120)
        else:
            kb = None
            if url:
                _AUDIO_SEQ += 1
                token = str(_AUDIO_SEQ)
                _AUDIO_URLS[token] = (url, pi)
                if len(_AUDIO_URLS) > 50:
                    for k in list(_AUDIO_URLS)[:-50]:
                        _AUDIO_URLS.pop(k, None)
                kb = _audio_kb(token)
            await _BOT.send_video(chat_id, message_thread_id=thread_id, video=p, caption=p.stem[:1000],
                                  supports_streaming=True, reply_markup=kb, write_timeout=600, read_timeout=120)
    except Exception as e:
        logger.warning("send result failed (%r), document", e)
        await _BOT.send_document(chat_id, message_thread_id=thread_id, document=p, write_timeout=600, read_timeout=120)


def _dlq_text():
    active = [j for j in _JOBS if j["status"] in ("running", "queued")]
    recent = [j for j in _JOBS if j["status"] in ("done", "error", "cancelled")][-_HISTORY:]
    if not active and not recent:
        return "🧾 Очередь пуста."
    lines = ["🧾 <b>Очередь загрузок</b>", ""]
    if active:
        for j in active:
            icon = "▶️" if j["status"] == "running" else "⏳"
            lines.append(f"{icon} #{j['id']} {html.escape(j['label'])}")
    else:
        lines.append("<i>активных нет</i>")
    if recent:
        lines.append("")
        lines.append("<i>недавние:</i>")
        for j in recent:
            ic = {"done": "✅", "error": "❌", "cancelled": "⏹"}[j["status"]]
            extra = f" — {html.escape(j['error'][:40])}" if (j["status"] == "error" and j["error"]) else ""
            lines.append(f"{ic} #{j['id']} {html.escape(j['label'])}{extra}")
    return "\n".join(lines)


def _dlq_kb():
    rows = []
    running = [j for j in _JOBS if j["status"] == "running"]
    queued = [j for j in _JOBS if j["status"] == "queued"]
    for j in running:
        rows.append([InlineKeyboardButton(f"⏹ Стоп #{j['id']}", callback_data=f"dlq:cancel:{j['id']}")])
    for j in queued[:8]:
        rows.append([InlineKeyboardButton(f"❌ #{j['id']} {j['label'][:18]}", callback_data=f"dlq:cancel:{j['id']}")])
    ctl = []
    if queued:
        ctl.append(InlineKeyboardButton("🗑 Очистить", callback_data="dlq:clear"))
    ctl.append(InlineKeyboardButton("🔄 Обновить", callback_data="dlq:refresh"))
    rows.append(ctl)
    return InlineKeyboardMarkup(rows)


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
            "📥 /dl <ссылка> — видео/фото в очередь загрузки.\n"
            "🎧 /dl audio <ссылка> — только звук (mp3).\n"
            "🔢 Карусель/плейлист — предложу выбрать.\n"
            "🧾 /dlq — очередь. Видео до ~20 МБ (отдача через прокси), звук/фото крупнее.")
        return
    if _is_instagram(url) and not os.path.exists(_IG_PROXY):
        # Instagram блокирует серверный IP прокси на уровне сети (Read timeout,
        # "API is not granting access") — куки тут не помогают. Нужен отдельный
        # резидентный/мобильный прокси в ig_proxy.txt. Пока его нет — отказ.
        await msg.reply_text(
            "📵 Instagram сейчас недоступен: его страницы блокируются с серверного IP. "
            "Поддерживаются YouTube и другие источники."
        )
        return
    chat_id = msg.chat_id
    uid = update.effective_user.id
    tid = getattr(msg, "message_thread_id", None)
    if not audio and not _looks_like_image(url) and _probe_worthy(url):
        status = await msg.reply_text("🔎 Проверяю ссылку…")
        n = await _probe(url)
        if n > 1:
            seq = int(context.bot_data.get("_dlp_seq", 0)) + 1
            context.bot_data["_dlp_seq"] = seq
            token = str(seq)
            store = context.user_data.setdefault("dl_pick", {})
            store[token] = {"url": url, "n": n}
            if len(store) > 30:
                for k in list(store)[:-30]:
                    store.pop(k, None)
            label = str(n) if n <= _PICK_MAX else f"{_PICK_MAX}+"
            try:
                await status.edit_text(f"🔢 В ссылке несколько медиа ({label}). Что скачать?",
                                       reply_markup=_pick_kb(token, n))
            except Exception:
                pass
            return
        job = _enqueue(context, url, audio=False, chat_id=chat_id, user_id=uid, thread_id=tid)
        try:
            await status.edit_text(_enqueue_reply(job))
        except Exception:
            pass
        return
    job = _enqueue(context, url, audio=audio, is_image=_looks_like_image(url), chat_id=chat_id, user_id=uid, thread_id=tid)
    await msg.reply_text(_enqueue_reply(job))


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
    rec = _AUDIO_URLS.get(token)
    if not rec:
        await query.answer("Ссылка устарела — пришли /dl audio <url>", show_alert=True)
        raise ApplicationHandlerStop
    url, pi = rec
    _enqueue(context, url, audio=True, pi=pi, chat_id=query.message.chat_id, user_id=query.from_user.id, thread_id=getattr(query.message, "message_thread_id", None))
    await query.answer("🧾 Аудио в очереди")
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    raise ApplicationHandlerStop


async def cb_dl_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram.ext import ApplicationHandlerStop
    query = update.callback_query
    if not query:
        return
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        await query.answer("Недоступно", show_alert=True)
        raise ApplicationHandlerStop
    parts = (query.data or "").split(":")
    token = parts[1] if len(parts) > 1 else ""
    sel = parts[2] if len(parts) > 2 else ""
    rec = (context.user_data.get("dl_pick") or {}).get(token)
    if not rec:
        await query.answer("Список устарел — пришли /dl ещё раз", show_alert=True)
        raise ApplicationHandlerStop
    chat_id = query.message.chat_id
    uid = query.from_user.id
    tid = getattr(query.message, "message_thread_id", None)
    if sel == "all":
        n = min(int(rec["n"]), _PICK_MAX)
        ids = []
        for i in range(1, n + 1):
            ids.append(_enqueue(context, rec["url"], audio=False, pi=str(i), chat_id=chat_id, user_id=uid, thread_id=tid)["id"])
        await query.answer(f"🧾 +{n} в очередь")
        await query.message.reply_text(f"🧾 Добавил {n} в очередь (#{ids[0]}–#{ids[-1]}). /dlq — управление.")
        raise ApplicationHandlerStop
    try:
        idx = int(sel)
    except Exception:
        raise ApplicationHandlerStop
    job = _enqueue(context, rec["url"], audio=False, pi=str(idx), chat_id=chat_id, user_id=uid, thread_id=tid)
    await query.answer("🧾 В очереди")
    await query.message.reply_text(_enqueue_reply(job))
    raise ApplicationHandlerStop


async def cmd_dlq(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    await msg.reply_text(_dlq_text(), parse_mode="HTML", reply_markup=_dlq_kb())


async def cb_dlq(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram.ext import ApplicationHandlerStop
    query = update.callback_query
    if not query:
        return
    from config import is_allowed
    if not is_allowed(update.effective_user.id, context.bot_data):
        await query.answer("Недоступно", show_alert=True)
        raise ApplicationHandlerStop
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else "refresh"
    if action == "cancel":
        try:
            jid = int(parts[2])
        except Exception:
            jid = -1
        j = _find_job(jid)
        if not j:
            await query.answer("Нет такого задания")
        elif j["status"] == "running":
            if _CUR_TASK and not _CUR_TASK.done():
                _CUR_TASK.cancel()
            await query.answer("⏹ Останавливаю")
        elif j["status"] == "queued":
            j["status"] = "cancelled"
            await query.answer("❌ Удалено из очереди")
        else:
            await query.answer("Уже завершено")
    elif action == "clear":
        cnt = 0
        for j in _JOBS:
            if j["status"] == "queued":
                j["status"] = "cancelled"
                cnt += 1
        await query.answer(f"🗑 Убрано {cnt}")
    else:
        await query.answer()
    try:
        await query.edit_message_text(_dlq_text(), parse_mode="HTML", reply_markup=_dlq_kb())
    except Exception:
        pass
    raise ApplicationHandlerStop
