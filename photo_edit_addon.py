"""/photo_edit — редактирование фото через Stability AI."""
from __future__ import annotations
import asyncio
import base64
import logging
import os
import tempfile
from net_utils import with_breaker, STABILITY_BREAKER

from telegram import Update
from utils import safe_edit
from telegram.ext import CommandHandler, ContextTypes

log = logging.getLogger(__name__)

_KEY_PATH = "/root/telegram_bot/Data/stability_key.txt"


def _get_key() -> str:
    try:
        return open(_KEY_PATH).read().strip()
    except FileNotFoundError:
        return ""


@with_breaker(STABILITY_BREAKER)
async def _stability_edit(image_bytes: bytes, prompt: str, mode: str = "search-and-replace") -> bytes | None:
    """Вызов Stability AI API для редактирования."""
    key = _get_key()
    if not key:
        return None

    import subprocess, tempfile
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as img_tmp:
        img_tmp.write(image_bytes)
        img_path = img_tmp.name
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as out_tmp:
        out_path = out_tmp.name
    try:
        # Parse "замени X на Y" or use prompt as both
        import re as _re
        _sr = _re.search(r"замени\s+(.+?)\s+на\s+(.+)", prompt, _re.IGNORECASE)
        if _sr:
            _search_part = _sr.group(1).strip()
            _replace_part = _sr.group(2).strip()
        elif "убери" in prompt.lower() or "удали" in prompt.lower():
            _search_part = _re.sub(r"^(убери|удали)\s+", "", prompt, flags=_re.IGNORECASE).strip()
            _replace_part = "clean empty background, nothing"
        else:
            _search_part = prompt
            _replace_part = prompt
        cmd = [
            "proxychains4", "-q", "curl", "-s",
            "-X", "POST",
            "https://api.stability.ai/v2beta/stable-image/edit/search-and-replace",
            "-H", f"Authorization: Bearer {key}",
            "-H", "Accept: image/*",
            "-F", f"image=@{img_path}",
            "-F", f"prompt={_replace_part}",
            "-F", f"search_prompt={_search_part}",
            "-F", "output_format=png",
            "-o", out_path,
            "--max-time", "60",
        ]
        subprocess.run(cmd, capture_output=True, timeout=65)
        if os.path.getsize(out_path) > 500:
            with open(out_path, "rb") as f:
                return f.read()
        else:
            with open(out_path, "r") as f:
                log.error("Stability edit error: %s", f.read()[:200])
            return None
    except Exception as e:
        log.exception("Stability edit error: %r", e)
        return None
    finally:
        for p in (img_path, out_path):
            try: os.unlink(p)
            except Exception: pass


@with_breaker(STABILITY_BREAKER)
async def _stability_generate(prompt: str) -> bytes | None:
    """Генерация изображения по текстовому описанию."""
    key = _get_key()
    if not key:
        return None

    import subprocess, json, tempfile
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        out_path = tmp.name
    try:
        cmd = [
            "proxychains4", "-q", "curl", "-s",
            "-X", "POST",
            "https://api.stability.ai/v2beta/stable-image/generate/core",
            "-H", f"Authorization: Bearer {key}",
            "-H", "Accept: image/*",
            "-F", f"prompt={prompt}",
            "-F", "output_format=png",
            "-o", out_path,
            "--max-time", "60",
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=65)
        if os.path.getsize(out_path) > 500:
            with open(out_path, "rb") as f:
                return f.read()
        else:
            with open(out_path, "r") as f:
                log.error("Stability generate error: %s", f.read()[:200])
            return None
    except Exception as e:
        log.exception("Stability generate error: %r", e)
        return None
    finally:
        try: os.unlink(out_path)
        except Exception: pass


async def _pollinations_generate(prompt: str) -> bytes | None:
    """Free fallback image generator via pollinations.ai (no API key, via curl+proxychains).

    Adds a random seed query param to bypass Cloudflare's 1-year cache,
    which can serve stale empty bodies for prompts that briefly failed
    on the upstream side.
    """
    import random  # cache-buster seed
    import subprocess
    import urllib.parse
    encoded = urllib.parse.quote(prompt, safe="")
    seed = random.randint(1, 10_000_000)
    url = (
        f"https://image.pollinations.ai/prompt/{encoded}"
        f"?width=1024&height=1024&nologo=true&seed={seed}"
    )
    out_fd, out_path = tempfile.mkstemp(suffix=".png")
    os.close(out_fd)
    try:
        cmd = [
            "proxychains4", "-q", "curl", "-s", "-L",
            url,
            "-o", out_path,
            "--max-time", "180",
        ]
        # Run blocking curl in a thread so we don't block the event loop.
        # Чистим ALL_PROXY/LD_PRELOAD: иначе curl проксируется дважды
        # (переменная окружения + proxychains) и отдаёт пустое тело.
        _env = {k: v for k, v in os.environ.items()
                if k not in ('ALL_PROXY', 'all_proxy', 'LD_PRELOAD', 'HTTP_PROXY',
                             'HTTPS_PROXY', 'http_proxy', 'https_proxy')}
        await asyncio.to_thread(
            lambda: subprocess.run(cmd, capture_output=True, timeout=200, env=_env))
        size = os.path.getsize(out_path)
        if size < 1024:
            log.warning("pollinations: response too small (%d bytes), seed=%s", size, seed)
            return None
        with open(out_path, "rb") as f:
            data = f.read()
        # Sanity check: must be PNG or JPEG
        if not (data[:4] == b"\x89PNG" or data[:3] == b"\xff\xd8\xff"):
            log.warning("pollinations: not an image (first bytes: %r)", data[:16])
            return None
        log.info("pollinations: generated %d bytes (seed=%s)", len(data), seed)
        return data
    except Exception as e:
        log.warning("pollinations error: %r", e)
        return None
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass


async def cmd_photo_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/photo_edit — редактирование фото через AI."""
    msg = update.message
    prompt = " ".join(context.args) if context.args else ""
    reply = msg.reply_to_message

    if not _get_key():
        await msg.reply_text("❌ Нет ключа Stability AI. Положи в Data/stability_key.txt")
        return

    # Реплай на фото — редактирование
    if reply and reply.photo and prompt:
        status = await msg.reply_text("🎨 Редактирую фото...")
        try:
            tg_file = await context.bot.get_file(reply.photo[-1].file_id)
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
                tmp_path = tmp.name
            await tg_file.download_to_drive(tmp_path)
            with open(tmp_path, "rb") as f:
                image_bytes = f.read()
            os.unlink(tmp_path)

            result = await _stability_edit(image_bytes, prompt)
            if result:
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                    tmp.write(result)
                    out_path = tmp.name
                with open(out_path, "rb") as f:
                    await msg.reply_photo(photo=f, caption=f"🎨 {prompt[:100]}")
                os.unlink(out_path)
                await status.delete()
            else:
                await safe_edit(status, "❌ Не удалось отредактировать.")
        except Exception as e:
            await safe_edit(status, f"❌ Ошибка: {e}")
        return

    # Без реплая на фото — генерация
    if prompt and not (reply and reply.photo):
        status = await msg.reply_text("🎨 Генерирую изображение...")
        result = None
        provider = None
        # 1. Try Stability AI (paid, high quality)
        try:
            result = await _stability_generate(prompt)
            if result:
                provider = "stability"
        except Exception as e:
            log.info("stability unavailable, falling back: %r", e)
        # 2. Fallback to pollinations.ai (free, no key required)
        if not result:
            await safe_edit(status, "🎨 Генерирую изображение (запасной канал)…")
            result = await _pollinations_generate(prompt)
            if result:
                provider = "pollinations"
        if result:
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp.write(result)
                out_path = tmp.name
            badge = "🎨" if provider == "stability" else "🌻"
            with open(out_path, "rb") as f:
                await msg.reply_photo(photo=f, caption=f"{badge} {prompt[:100]}")
            os.unlink(out_path)
            await status.delete()
            log.info("photo gen ok via %s for user=%s", provider, update.effective_user.id)
        else:
            await safe_edit(status, "❌ Не удалось сгенерировать (оба провайдера недоступны).")
        return

    await msg.reply_text(
        "🎨 Редактирование фото через AI\n\n"
        "Генерация:\n"
        "  /photo_edit кот в космосе\n\n"
        "Редактирование (реплай на фото):\n"
        "  /photo_edit замени фон на горы\n"
        "  /photo_edit сделай волосы рыжими\n"
        "  /photo_edit добавь солнечные очки"
    )


def setup(app):
    app.add_handler(CommandHandler("photo_edit", cmd_photo_edit))
    app.add_handler(CommandHandler("pe", cmd_photo_edit))  # short alias
