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
    r"^(напомни|напомню|напомнить|напоминание|помни|помню|remind|reminder)\b": "/rem",
    r"^(список напоминан\w*|покажи напоминан\w*|мои напоминан\w*|что у меня запланировано|что мне напомнить|list)\b": "/list",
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
    r"^(план на сегодня|что сегодня|что на сегодня|сегодняшние напоминан\w*)": "/today_plan",
    r"^(ближайшие напоминан\w*|что дальше|что ближайшее|ближайшее)": "/next",
    r"^(план на сегодня)": "/today_plan",
    r"^(план на неделю|напоминания на неделю)": "/week",
    r"^(удали напоминание|удалить напоминание)": "/del",
    r"^(удали заметку|удалить заметку)": "/note_del",
    r"^(удали задачу|удалить задачу)": "/todo_del",
    # TRIGGER /smart_del — удали что-то по описанию через AI
    r"^(удали|отмени|убери|удалить|отменить|убрать)\s+": "/smart_del",
    r"^(пауза|поставь на паузу)": "/pause",
    r"^(возобнови|продолжи)": "/resume",
    r"^(информация|подробности)": "/info",
    r"^(покажи заметку|заметка номер)": "/note_show",
    r"^(покажи заметк\w*|все заметк\w*|мои заметк\w*|notes)": "/notes",
    r"^(найди|поищи|поиск|надей|найди заметку|найди заметки|поиск заметки|поищи заметку|найди в заметках|поиск в заметках|найди про|поищи про|надей про)": "/search",
    r"^(добавь задачу|новая задача)": "/todo_add",
    r"^(покажи задач\w*|мои задач\w*|список задач|что в дел\w*|todo)": "/todo",
    r"^(выполни задачу|задача готова)": "/todo_done",
    r"^(переведи|перевод|translate)": "/translate",
    r"^(перепиши|переписать)": "/rewrite",
    r"^(курс|курсы|rates)": "/rate",
    # Расширения
    r"^(не забудь|скажи мне|скажи потом|напомнишь)": "/rem",
    r"^(добавь в список|запомни|сохрани)": "/note",
    r"^(таймер|поставь таймер|засеки)": "/timer",
    r"^(рассчитай|посчитай|вычисли|калькулятор)": "/calc",
    r"^(конвертируй|переведи валюту|обменяй)": "/exchange",
    r"^(озвучь|скажи|произнеси)": "/tts",
    r"^(сгенерируй код|напиши код|код для)": "/code",
    r"^(сгенерируй картинку|сгенерируй изображение|нарисуй)": "/photo_edit",
    r"^(день рождения|др\s+)": "/birthday_add",
    r"^(все дни рождения|дни рождения|birthdays)": "/birthdays",
    r"^(бэкап|сделай бэкап|backup)": "/backup",
    r"^(статистика|stats)": "/stats",
    r"^(спроси голосом|gpt голосом|ответь голосом)": "/gpt_voice",
    r"^(случайный выбор|выбери случайно|random)": "/random",
    r"^(словарь|слова|мой словарь)": "/words",
    r"^(новое слово|добавь слово)": "/word",
    r"^(выполнено|готово|закрой задачу)": "/todo_done",
    r"^(резюме|суммаризируй|summarize)": "/summarize",
    r"^(анализ фото|проанализируй фото|vision)": "/vision",
    r"^(включи тихие часы|тихие часы|quieton)": "/quieton",
    r"^(отключи тихие часы|quietoff)": "/quietoff",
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
                prompt="напомни, не забудь, заметка, запомни, таймер, рассчитай, конвертируй, озвучь, код, нарисуй, день рождения, бэкап, статистика, резюме, дайджест, погода, курс, список, удали, задачи, статус, переведи, перепиши, тихие часы, барбершоп, парикмахерская, маникюр, зубной, тренировка, к 14:00, в 15:30, найди про, поищи про, покажи напоминания, мои задачи, что у меня запланировано, удали барбершоп, отмени тренировку, нарисую",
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

        # Voice pending для /q — свободная форма через AI
        voice_pending = context.user_data.get("quick_voice_pending")
        if voice_pending:
            try:
                from rem_handlers import _ai_parse_reminder
                from datetime import datetime as _dt
                from zoneinfo import ZoneInfo as _ZI
                db = context.application.bot_data.get("db")
                tz_key = "Europe/Moscow"
                if db:
                    try: tz_key = await db.get_user_tz(user_id)
                    except Exception: pass
                tz = _ZI(tz_key)
                dt_local, rem_text = await _ai_parse_reminder(text, tz, "")
                if dt_local <= _dt.now(tz=tz):
                    msg = await _safe_send_or_edit(message, msg, f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n❌ Время в прошлом.", parse_mode=ParseMode.HTML)
                    context.user_data.pop("quick_voice_pending", None)
                    return
                from datetime import timezone
                fire_ts = int(dt_local.astimezone(timezone.utc).timestamp())
                from time import time as _now
                rid = await db.add_once(
                    chat_id=voice_pending["chat_id"],
                    user_id=user_id,
                    thread_id=voice_pending.get("thread_id"),
                    text=rem_text,
                    next_run_utc_ts=fire_ts,
                    created_at_utc_ts=int(_now()),
                )
                from config import wake_poller
                await wake_poller(context.application)
                context.user_data.pop("quick_voice_pending", None)
                label = dt_local.strftime("%d.%m.%Y %H:%M")
                msg = await _safe_send_or_edit(
                    message, msg,
                    f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n✅ Напоминание #{rid}\n📅 {label} — {_safe_html(rem_text)}",
                    parse_mode=ParseMode.HTML,
                )
                return
            except Exception as e:
                log.exception("voice quick_pending error: %r", e)
                context.user_data.pop("quick_voice_pending", None)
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
            # Универсальный диспетчер: словарь команд → (модуль, функция)
            COMMAND_MAP = {
                "rem": ("bot", "cmd_rem"),
                "note": ("notes_addon", "cmd_note"),
                "digest": ("digest_addon", "cmd_digest"),
                "list": ("list_handlers", "cmd_list"),
                "list_all": ("list_handlers", "cmd_list_all"),
                "next": ("list_handlers", "cmd_next"),
                "today_plan": ("quick_addon", "cmd_today_plan"),
                "week": ("quick_addon", "cmd_week"),
                "del": ("manage_handlers", "cmd_del"),
                "note_del": ("notes_addon", "cmd_note_del"),
                "note_show": ("notes_addon", "cmd_note_show"),
                "note_find": ("notes_addon", "cmd_note_find"),
                "search": ("smart_search_addon", "cmd_search"),
                "notes": ("notes_addon", "cmd_notes"),
                "todo": ("todo_addon", "cmd_todo"),
                "todo_add": ("todo_addon", "cmd_todo_add"),
                "todo_done": ("todo_addon", "cmd_todo_done"),
                "todo_del": ("todo_addon", "cmd_todo_del"),
                "smart_del": ("voice_delete_addon", "cmd_smart_del"),
                "pause": ("manage_handlers", "cmd_pause"),
                "resume": ("manage_handlers", "cmd_resume"),
                "info": ("bot_commands", "cmd_info"),
                "gpt": ("gpt_addon", "cmd_gpt"),
                "gpt_voice": ("gpt_addon", "cmd_gpt_voice"),
                "server": ("system_addon", "cmd_server"),
                "stats": ("features_addon", "cmd_stats"),
                "backup": ("bot", "cmd_backup"),
                "rate": ("info_addon", "cmd_rate"),
                "translate": ("features_addon", "cmd_translate"),
                "rewrite": ("rewrite_addon", "cmd_rewrite"),
                "timer": ("features_addon", "cmd_timer"),
                "calc": ("features_addon", "cmd_calc"),
                "exchange": ("info_addon", "cmd_exchange"),
                "tts": ("tts_addon", "cmd_tts"),
                "code": ("code_addon", "cmd_code"),
                "photo_edit": ("photo_edit_addon", "cmd_photo_edit"),
                "birthday_add": ("birthday_addon", "cmd_birthday_add"),
                "birthdays": ("birthday_addon", "cmd_birthdays"),
                "random": ("features_addon", "cmd_random"),
                "words": ("word_addon", "cmd_words"),
                "word": ("word_addon", "cmd_word"),
                "summarize": ("file_summary_addon", "cmd_summarize"),
                "quieton": ("features_addon", "cmd_quieton"),
                "quietoff": ("features_addon", "cmd_quietoff"),
            }
            if cmd_name in COMMAND_MAP:
                mod_name, fn_name = COMMAND_MAP[cmd_name]
                try:
                    import importlib
                    mod = importlib.import_module(mod_name)
                    fn = getattr(mod, fn_name, None)
                    if fn:
                        await fn(update, context)
                        handled = True
                    else:
                        log.warning("voice dispatcher: %s.%s not found", mod_name, fn_name)
                except Exception as e:
                    log.exception("voice dispatcher error (%s): %r", cmd_name, e)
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
