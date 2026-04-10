"""
voice_addon.py — голосовые сообщения через Groq Whisper.

Что делает:
1. Получает голосовое сообщение
2. Транскрибирует через Groq Whisper
3. Если похоже на команду (/rem, /note, /gpt и т.д.) — выполняет её
4. Иначе — отвечает через AI
"""
from __future__ import annotations

from html import escape
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Optional

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, ContextTypes, MessageHandler, filters

log = logging.getLogger("voice_addon")

_ALLOWED_PATH = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
_GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")


VOICE_COMMAND_TRIGGERS = {
    # Напоминания
    r"^(напомни|напоминание|remind|reminder)\b": "/rem",
    r"^(список напоминаний|покажи напоминания|list)\b": "/list",
    r"^(все напоминания)\b": "/list_all",

    # Заметки
    r"^(заметка|добавь заметку|запиши|note)\b": "/note",

    # GPT
    r"^(спроси|спросить|gpt|чат)\b": "/gpt",

    # Статус
    r"^(статус|сервер|server|status)\b": "/server",

    # Погода
    r"^(погода)\b": "/weather",
    r"^(какая\s+(?:сейчас\s+)?погода)\b": "/weather",
    r"^(расскажи\s+про\s+погоду)\b": "/weather",
    r"^(что\s+с\s+погодой)\b": "/weather",
    r"^(дайджест|digest)": "/digest",
    r"^(ближайшие напоминания)": "/next",
    r"^(план на сегодня)": "/today_plan",
    r"^(план на неделю|напоминания на неделю)": "/week",
    r"^(удали напоминание|удалить напоминание)": "/del",
    r"^(удали заметку|удалить заметку)": "/note_del",
    r"^(удали задачу|удалить задачу)": "/todo_del",
    r"^(пауза|поставь на паузу)": "/pause",
    r"^(возобнови|продолжи)": "/resume",
    r"^(информация|подробности)": "/info",
    r"^(покажи заметку|заметка номер)": "/note_show",
    r"^(покажи заметки|все заметки|мои заметки|notes)": "/notes",
    r"^(найди заметку|поиск заметки)": "/note_find",
    r"^(добавь задачу|новая задача)": "/todo_add",
    r"^(покажи задачи|мои задачи|список задач|todo)": "/todo",
    r"^(выполни задачу|задача готова)": "/todo_done",
    r"^(переведи|перевод|translate)": "/translate",
    r"^(перепиши|переписать)": "/rewrite",
    r"^(курс|курсы|rates)": "/rate",
}


def _allowed(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed = context.bot_data.get("gpt_allowed_user_id")
    if allowed is None:
        try:
            allowed = int(_ALLOWED_PATH.read_text(encoding="utf-8").strip())
            context.bot_data["gpt_allowed_user_id"] = allowed
        except Exception:
            return True
    return int(user_id) == int(allowed)


def _read_key(path: Path) -> Optional[str]:
    try:
        value = path.read_text(encoding="utf-8").strip()
        return value if value else None
    except FileNotFoundError:
        return None


def _safe_html(value) -> str:
    return escape("" if value is None else str(value))


async def _transcribe(audio_path: str) -> Optional[str]:
    key = _read_key(_GROQ_KEY_PATH)
    if not key:
        return None

    try:
        from groq import AsyncGroq

        client = AsyncGroq(api_key=key)
        with open(audio_path, "rb") as f:
            response = await client.audio.transcriptions.create(
                file=(os.path.basename(audio_path), f),
                model="whisper-large-v3",
                language="ru",
                response_format="text",
                prompt="напомни, заметка, дайджест, погода, список, удали, задачи, статус, переведи, перепиши",
            )
        return str(response).strip() if response else None
    except Exception as e:
        log.exception("transcribe error: %r", e)
        return None


def _detect_command(text: str) -> Optional[str]:
    """Если текст похож на команду — возвращает команду с аргументами."""
    t = text.strip().lower().strip(".-– ")

    # Погода — ловим и по ключевому слову в любом месте фразы
    if "погод" in t:
        import re as _re

        forms = {
            "москве": "Москва",
            "питере": "Санкт-Петербург",
            "петербурге": "Санкт-Петербург",
            "казани": "Казань",
            "новосибирске": "Новосибирск",
            "екатеринбурге": "Екатеринбург",
            "сочи": "Сочи",
            "краснодаре": "Краснодар",
            "самаре": "Самара",
            "воронеже": "Воронеж",
            "омске": "Омск",
            "челябинске": "Челябинск",
            "ростове": "Ростов-на-Дону",
            "уфе": "Уфа",
            "перми": "Пермь",
            "волгограде": "Волгоград",
            "минске": "Минск",
            "киеве": "Киев",
            "париже": "Париж",
            "лондоне": "Лондон",
            "берлине": "Берлин",
            "риме": "Рим",
            "токио": "Токио",
            "нью-йорке": "Нью-Йорк",
        }

        m = _re.search(r"в\s+([\w\-]+)", text.strip(), _re.IGNORECASE)
        city = m.group(1).strip().lower() if m else ""
        city = forms.get(city, city.title() if city else "Москва")
        return f"/weather {city}"

    for pattern, cmd in VOICE_COMMAND_TRIGGERS.items():
        if re.match(pattern, t, re.IGNORECASE):
            remainder = re.sub(pattern, "", text.strip(), count=1, flags=re.IGNORECASE).strip()
            remainder = re.sub(r"^[,.\s]+", "", remainder).strip()
            remainder = re.sub(r"[.!?]+$", "", remainder).strip()

            if cmd == "/weather":
                import re as _re
                remainder = _re.sub(r"^в\s+", "", remainder, flags=_re.IGNORECASE).strip()
                remainder = _re.sub(r"[.!?,]+$", "", remainder).strip()
                if not remainder:
                    remainder = "Moscow"
                return f"{cmd} {remainder}"

            if remainder:
                return f"{cmd} {remainder}"
            return cmd

    return None


async def _ai_response(text: str, context: ContextTypes.DEFAULT_TYPE) -> str:
    key = _read_key(_GROQ_KEY_PATH)
    if not key:
        key2 = _read_key(Path("/root/telegram_bot/Data/openai_key.txt"))
        if not key2:
            return "❌ Нет API ключа."

    try:
        if key:
            from groq import AsyncGroq

            client = AsyncGroq(api_key=key)
            response = await client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": "Ты умный и лаконичный помощник. Отвечай кратко и по делу."},
                    {"role": "user", "content": text},
                ],
                max_tokens=500,
                temperature=0.7,
            )
        else:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(api_key=key2)
            response = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": "Ты умный и лаконичный помощник. Отвечай кратко."},
                    {"role": "user", "content": text},
                ],
                max_tokens=500,
            )
        return response.choices[0].message.content.strip()
    except Exception as e:
        log.exception("ai_response error: %r", e)
        return f"❌ Ошибка AI: {e}"



def _is_transient_tg_error(exc: Exception) -> bool:
    name = type(exc).__name__
    try:
        text = f"{name}: {repr(exc)}"
    except Exception:
        text = name
    return (
        name in {"NetworkError", "TimedOut", "RetryAfter"}
        or "httpx.ConnectError" in text
        or "ConnectError" in text
    )


async def _safe_reply_text(message, text_value: str, **kwargs):
    try:
        return await message.reply_text(text_value, **kwargs)
    except Exception as e:
        if _is_transient_tg_error(e):
            try:
                log.warning("voice safe reply skipped: %r", e)
            except Exception:
                pass
            return None
        raise


async def _safe_send_or_edit(message, msg, text_value: str, **kwargs):
    if msg is not None:
        try:
            await msg.edit_text(text_value, **kwargs)
            return msg
        except Exception as e:
            if not _is_transient_tg_error(e):
                raise
            try:
                log.warning("voice safe edit failed, fallback to reply: %r", e)
            except Exception:
                pass

    try:
        return await message.reply_text(text_value, **kwargs)
    except Exception as e:
        if _is_transient_tg_error(e):
            try:
                log.warning("voice fallback reply skipped: %r", e)
            except Exception:
                pass
            return msg
        raise


async def on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.message

    if user is None or message is None or not _allowed(user.id, context):
        return

    user_id = user.id
    voice = message.voice
    if voice is None:
        return

    duration = getattr(voice, "duration", 0)
    if duration > 300:
        await message.reply_text("❌ Голосовое слишком длинное (макс 5 минут).")
        return

    msg = await _safe_reply_text(message, "🎤 Слушаю...")
    tmp_path = None

    try:
        tg_file = await context.bot.get_file(voice.file_id)
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            tmp_path = tmp.name
        await tg_file.download_to_drive(tmp_path)

        msg = await _safe_send_or_edit(message, msg, "🎤 Распознаю речь...")
        text = await _transcribe(tmp_path)

        if not text:
            msg = await _safe_send_or_edit(message, msg, "❌ Не удалось распознать речь.")
            return

        log.info("voice transcribed | user=%s | text=%r", user.id, text[:100])

        cmd = _detect_command(text)

        if cmd:
            msg = await _safe_send_or_edit(message, msg, 
                f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n⚡ Выполняю: <code>{_safe_html(cmd)}</code>",
                parse_mode=ParseMode.HTML,
            )

            import shlex

            parts = cmd.split(None, 1)
            cmd_name = parts[0].lstrip("/")
            cmd_args = shlex.split(parts[1]) if len(parts) > 1 else []
            context.args = cmd_args

            handled = False

            if cmd_name == "rem" and cmd_args:
                from bot import cmd_rem
                await cmd_rem(update, context)
                handled = True

            elif cmd_name == "note" and cmd_args:
                # Если у вас обработчик называется иначе, замените cmd_note на фактическое имя функции.
                from notes_addon import cmd_note
                await cmd_note(update, context)
                handled = True

            elif cmd_name == "digest":
                from digest_addon import cmd_digest
                await cmd_digest(update, context)
                handled = True
            elif cmd_name == "weather":
                city = " ".join(cmd_args) if cmd_args else "Moscow"
                try:
                    import httpx

                    async with httpx.AsyncClient(timeout=10) as client:
                        resp = await client.get(f"https://wttr.in/{city}?format=4&lang=ru")
                        if resp.status_code == 200:
                            weather = resp.text.strip()
                            if weather and weather[0].islower():
                                weather = weather[0].upper() + weather[1:]

                            msg = await _safe_send_or_edit(message, msg, 
                                f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n🌤 {_safe_html(weather)}",
                                parse_mode=ParseMode.HTML,
                            )
                        else:
                            msg = await _safe_send_or_edit(message, msg, 
                                f"⚠️ Не удалось получить погоду для {_safe_html(city)}",
                                parse_mode=ParseMode.HTML,
                            )
                except Exception as e:
                    msg = await _safe_send_or_edit(message, msg, 
                        f"⚠️ Ошибка погоды: <code>{_safe_html(e)}</code>",
                        parse_mode=ParseMode.HTML,
                    )
                handled = True

            if not handled:
                from gpt_addon import _ask

                answer = await _ask(
                    user_id,
                    f"Пользователь сказал голосом: {text}\nОтветь по делу.",
                    context,
                    keep_history=False,
                )
                msg = await _safe_send_or_edit(message, msg, 
                    f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n💬 {_safe_html(answer)}",
                    parse_mode=ParseMode.HTML,
                )
        else:
            msg = await _safe_send_or_edit(message, msg, 
                f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n⏳ Думаю...",
                parse_mode=ParseMode.HTML,
            )
            answer = await _ai_response(text, context)
            msg = await _safe_send_or_edit(message, msg, 
                f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n💬 {_safe_html(answer)}",
                parse_mode=ParseMode.HTML,
            )

    except Exception as e:
        log.exception("on_voice error: %r", e)
        msg = await _safe_send_or_edit(message, msg, f"❌ Ошибка: {_safe_html(e)}")

    finally:
        try:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except Exception:
            pass


def setup(app: Application) -> None:
    app.add_handler(MessageHandler(filters.VOICE, on_voice))
    log.info("voice_addon | registered: voice message handler")
