"""
gpt_addon.py — ChatGPT / Groq интеграция для TG-бота.

Команды:
  /gpt текст       — одиночный вопрос
  /chat текст      — начать/продолжить диалог с историей
  /chat_clear      — очистить историю диалога
  /chat_system     — посмотреть текущий системный промпт
  /chat_system текст — задать свой системный промпт
  /chat_off        — выйти из режима чата
  /gpt_model       — посмотреть текущую модель
  /gpt_model назв  — переключить модель
"""
from __future__ import annotations
from net_utils import groq_call

import logging
from config import is_allowed
from utils import safe_edit, ai_html, h
from pathlib import Path
from typing import Optional

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

log = logging.getLogger("gpt_addon")

# ── Конфиг ────────────────────────────────────────────────────────────────────

_OPENAI_KEY_PATH = Path("/root/telegram_bot/Data/openai_key.txt")
_GROQ_KEY_PATH   = Path("/root/telegram_bot/Data/groq_key.txt")

# Модели по умолчанию
OPENAI_MODEL  = "gpt-4o-mini"
GROQ_MODEL    = "openai/gpt-oss-120b"  # бесплатная, очень сильная

MAX_HISTORY   = 20
MAX_TOKENS    = 1000

DEFAULT_SYSTEM_PROMPT = (
    "Ты умный и лаконичный помощник. "
    "Отвечаешь по делу, без лишней воды. "
    "Если не знаешь ответа — честно говоришь об этом."
)

# ── Загрузка ключей ───────────────────────────────────────────────────────────

def _read_key(path: Path) -> Optional[str]:
    try:
        v = path.read_text(encoding="utf-8").strip()
        return v if v else None
    except FileNotFoundError:
        return None


def _active_provider() -> str:
    """Определяет какой провайдер использовать: groq или openai."""
    if _read_key(_GROQ_KEY_PATH):
        return "groq"
    if _read_key(_OPENAI_KEY_PATH):
        return "openai"
    return "none"


# ── Хранилище состояния (персистентное) ──────────────────────────────────────
import json as _json
from pathlib import Path as _Path

_CHAT_DB_PATH = _Path("/root/telegram_bot/Data/chat_history.json")
_MAX_HISTORY = 20

def _load_chat_db() -> dict:
    try:
        return _json.loads(_CHAT_DB_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"history": {}, "system": {}}

def _save_chat_db(db: dict) -> None:
    try:
        _CHAT_DB_PATH.write_text(_json.dumps(db, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

def _get_history(context, user_id: int) -> list:
    cache = context.bot_data.setdefault("gpt_history", {})
    if user_id not in cache:
        db = _load_chat_db()
        cache[user_id] = db["history"].get(str(user_id), [])
    return cache.setdefault(user_id, [])

def _set_history(context, user_id: int, history: list) -> None:
    if len(history) > _MAX_HISTORY * 2:
        history = history[-_MAX_HISTORY * 2:]
    context.bot_data.setdefault("gpt_history", {})[user_id] = history
    db = _load_chat_db()
    db["history"][str(user_id)] = history
    _save_chat_db(db)

def _clear_history(context, user_id: int) -> None:
    context.bot_data.setdefault("gpt_history", {})[user_id] = []
    db = _load_chat_db()
    db["history"].pop(str(user_id), None)
    _save_chat_db(db)

def _is_chat_active(context, user_id: int, thread_id: int = 0) -> bool:
    return context.bot_data.setdefault("gpt_chat_active", {}).get(f"{user_id}:{thread_id}", False)

def _set_chat_active(context, user_id: int, val: bool, thread_id: int = 0) -> None:
    context.bot_data.setdefault("gpt_chat_active", {})[f"{user_id}:{thread_id}"] = val

def _get_system(context, user_id: int) -> str:
    cache = context.bot_data.setdefault("gpt_system", {})
    if user_id not in cache:
        db = _load_chat_db()
        cache[user_id] = db["system"].get(str(user_id), DEFAULT_SYSTEM_PROMPT)
    return cache.get(user_id, DEFAULT_SYSTEM_PROMPT)

def _set_system(context, user_id: int, text: str) -> None:
    context.bot_data.setdefault("gpt_system", {})[user_id] = text
    db = _load_chat_db()
    db["system"][str(user_id)] = text
    _save_chat_db(db)

def _get_model(context: ContextTypes.DEFAULT_TYPE) -> tuple[str, str]:
    """Возвращает (provider, model_name)."""
    override = context.bot_data.get("gpt_model_override")
    if override:
        provider, model = override
        return provider, model
    provider = _active_provider()
    if provider == "groq":
        return "groq", GROQ_MODEL
    if provider == "openai":
        return "openai", OPENAI_MODEL
    return "none", ""

# ── Доступ ────────────────────────────────────────────────────────────────────

def _allowed(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed = context.bot_data.get("gpt_allowed_user_id")
    if allowed is None:
        try:
            p = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
            allowed = int(p.read_text(encoding="utf-8").strip())
            context.bot_data["gpt_allowed_user_id"] = allowed
        except Exception:
            return True
    return int(user_id) == int(allowed)

# ── Запрос к API ──────────────────────────────────────────────────────────────

async def _ask(
    user_id: int,
    user_text: str,
    context: ContextTypes.DEFAULT_TYPE,
    keep_history: bool = False,
) -> str:
    provider, model = _get_model(context)

    if provider == "none":
        return "❌ Нет API ключа. Положи groq_key.txt или openai_key.txt в папку Data/"

    history = _get_history(context, user_id) if keep_history else []
    system  = _get_system(context, user_id)
    messages = [{"role": "system", "content": system}] + history + [{"role": "user", "content": user_text}]

    try:
        from net_utils import retry_with_backoff
        if provider == "groq":
            from groq import AsyncGroq
            client = AsyncGroq(api_key=_read_key(_GROQ_KEY_PATH), timeout=45.0)
            # Постнов Никита
            # При блокировке Groq используем резервный OpenRouter и общий CircuitBreaker.
            response = await groq_call(
                client.chat.completions.create,
                model=model, messages=messages, max_tokens=MAX_TOKENS, temperature=0.7,
            )
        else:
            from openai import AsyncOpenAI
            client = AsyncOpenAI(api_key=_read_key(_OPENAI_KEY_PATH))
            response = await retry_with_backoff(
                client.chat.completions.create,
                model=model, messages=messages, max_tokens=MAX_TOKENS, temperature=0.7,
                max_attempts=3, base_delay=1.0,
            )
        answer = response.choices[0].message.content.strip()

        if keep_history:
            history.append({"role": "user",      "content": user_text})
            history.append({"role": "assistant",  "content": answer})
            if len(history) > MAX_HISTORY:
                history = history[-MAX_HISTORY:]
            _set_history(context, user_id, history)

        return answer

    except Exception as e:
        log.exception("API error (%s): %r", provider, e)
        return f"❌ Ошибка {provider}: {e}"


# ── Хендлеры ──────────────────────────────────────────────────────────────────

async def cmd_gpt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    question = " ".join(context.args or []).strip()
    reply = update.message.reply_to_message

    # Без текста и без реплая — подсказка
    if not reply and not question:
        await update.message.reply_text(
            "Использование:\n"
            "• /gpt вопрос — прямой вопрос\n"
            "• Реплай на сообщение + /gpt — анализ\n"
            "• Реплай на фото + /gpt — описание фото\n"
            "• Реплай на голосовое + /gpt — транскрипция"
        )
        return

    msg = await update.message.reply_text("⏳ Думаю...")

    # Без реплая или реплай на пустое (топик) — простой вопрос
    reply_has_content = reply and (reply.text or reply.caption or reply.photo or reply.voice)
    if not reply_has_content and question:
        answer = await _ask(user_id, question, context, keep_history=False)
        await safe_edit(msg, answer)
        return

    # Реплай на фото
    if reply.photo:
        try:
            from ask_addon import _describe_photo
            await safe_edit(msg, "🖼 Анализирую фото...")
            answer = await _describe_photo(reply.photo[-1].file_id, question, context)
            await safe_edit(msg, answer)
        except Exception as e:
            await safe_edit(msg, f"❌ Ошибка анализа фото: {e}")
        return

    # Реплай на голосовое
    if reply.voice:
        try:
            from ask_addon import _transcribe_voice
            voice_text = await _transcribe_voice(reply.voice.file_id, context)
            if not voice_text:
                await safe_edit(msg, "❌ Не удалось распознать голосовое.")
                return
            if question:
                prompt = f"Текст голосового:\n{voice_text}\n\nВопрос: {question}"
            else:
                prompt = f"Транскрипция голосового:\n{voice_text}\n\nКратко объясни о чём речь."
            answer = await _ask(user_id, prompt, context, keep_history=False)
            await safe_edit(msg, f"🎤 Распознано: {voice_text}\n\n💬 {answer}")
        except Exception as e:
            await safe_edit(msg, f"❌ Ошибка: {e}")
        return

    # Реплай на текст
    reply_text = reply.text or reply.caption or ""
    if reply_text:
        if question:
            prompt = f"Сообщение:\n{reply_text}\n\nВопрос: {question}"
        else:
            prompt = f"Кратко объясни или резюмируй:\n{reply_text}"
        answer = await _ask(user_id, prompt, context, keep_history=False)
        await safe_edit(msg, answer)
        return

    await safe_edit(msg, "❌ Не могу обработать этот тип сообщения.")


async def cmd_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    thread_id = getattr(update.message, "message_thread_id", None) or 0
    text = " ".join(context.args or []).strip()
    if not text:
        _set_chat_active(context, user_id, True, thread_id)
        history = _get_history(context, user_id)
        provider, model = _get_model(context)
        await update.message.reply_text(
            f"💬 Режим чата включён [{provider} / {model}]\n"
            f"История: {len(history) // 2} сообщений.\n"
            f"Выйти: /chat_off | Очистить: /chat_clear"
        )
        return
    _set_chat_active(context, user_id, True, thread_id)
    msg = await update.message.reply_text("⏳ Думаю...")
    answer = await _ask(user_id, text, context, keep_history=True)
    history_len = len(_get_history(context, user_id)) // 2
    await safe_edit(msg, f"{ai_html(answer)}\n\n<i>[история: {history_len} сообщ.]</i>", parse_mode="HTML")


async def cmd_chat_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    _clear_history(context, user_id)
    await update.message.reply_text("🗑 История диалога очищена.")


async def cmd_chat_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    thread_id = getattr(update.message, "message_thread_id", None) or 0
    _set_chat_active(context, user_id, False, thread_id)
    await update.message.reply_text("🔇 Режим чата выключен.")


async def cmd_chat_system(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    text = " ".join(context.args or []).strip()
    if not text:
        current = _get_system(context, user_id)
        await update.message.reply_text(f"Текущий промпт:\n\n{current}\n\nИзменить: /chat_system новый промпт")
        return
    _set_system(context, user_id, text)
    _clear_history(context, user_id)
    await update.message.reply_text(f"✅ Промпт обновлён. История очищена.\n\n{text}")


async def cmd_gpt_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/gpt_model — посмотреть или переключить модель."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    text = " ".join(context.args or []).strip()
    provider, current_model = _get_model(context)

    if not text:
        groq_key   = "✅" if _read_key(_GROQ_KEY_PATH)   else "❌"
        openai_key = "✅" if _read_key(_OPENAI_KEY_PATH) else "❌"
        await update.message.reply_text(
            f"Текущий провайдер: {provider}\n"
            f"Текущая модель: {current_model}\n\n"
            f"Доступные ключи:\n"
            f"  {groq_key} Groq\n"
            f"  {openai_key} OpenAI\n\n"
            f"Groq модели: openai/gpt-oss-120b, openai/gpt-oss-20b\n"
            f"OpenAI модели: gpt-4o-mini, gpt-4o\n\n"
            f"Переключить: /gpt_model groq/openai/gpt-oss-120b"
        )
        return

    # Парсим provider/model или просто model
    if "/" in text:
        new_provider, new_model = text.split("/", 1)
    elif text.startswith("gpt"):
        new_provider, new_model = "openai", text
    else:
        new_provider, new_model = "groq", text

    context.bot_data["gpt_model_override"] = (new_provider.strip(), new_model.strip())
    _clear_history(context, user_id)
    await update.message.reply_text(
        f"✅ Переключено на {new_provider.strip()} / {new_model.strip()}\n"
        f"История очищена."
    )


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    thread_id = getattr(update.effective_message, "message_thread_id", None) or 0
    if not _is_chat_active(context, user_id, thread_id):
        log.info("on_message | user=%s | chat NOT active, skip", user_id)
        return
    text = (update.effective_message.text or "").strip()
    log.info("on_message | user=%s | chat ACTIVE, processing: %r", user_id, text[:30])
    if not text or text.startswith("/"):
        return
    msg = await update.message.reply_text("⏳ Думаю...")
    answer = await _ask(user_id, text, context, keep_history=True)
    history_len = len(_get_history(context, user_id)) // 2
    await safe_edit(msg, f"{ai_html(answer)}\n\n<i>[история: {history_len} сообщ.]</i>", parse_mode="HTML")


# ── Регистрация ───────────────────────────────────────────────────────────────


async def cmd_translate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/translate текст — перевод на русский, или /translate en текст — на английский."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Использование:\n"
            "/translate текст — перевести на русский\n"
            "/translate en текст — перевести на английский\n"
            "/translate de текст — перевести на немецкий"
        )
        return

    # Определяем язык назначения
    lang_map = {
        "ru": "русский", "en": "английский", "de": "немецкий",
        "fr": "французский", "es": "испанский", "zh": "китайский",
        "uk": "украинский", "pl": "польский", "tr": "турецкий",
    }
    if args[0].lower() in lang_map:
        target_lang = lang_map[args[0].lower()]
        text = " ".join(args[1:]).strip()
    else:
        text = " ".join(args).strip()
        # Автоопределение: если большинство символов кириллица — переводим на английский
        ru_chars = sum(1 for c in text if "а" <= c.lower() <= "я" or c.lower() == "ё")
        total_letters = sum(1 for c in text if c.isalpha())
        if total_letters > 0 and ru_chars / total_letters > 0.5:
            target_lang = "английский"
        else:
            target_lang = "русский"

    if not text:
        await update.message.reply_text("Напиши текст для перевода.")
        return

    # Если есть reply — берём текст из него
    reply = update.message.reply_to_message
    if reply and reply.text and not text:
        text = reply.text

    msg = await update.message.reply_text("🌐 Перевожу...")

    prompt = (
        f"Переведи следующий текст на {target_lang}. "
        f"Верни ТОЛЬКО перевод, без пояснений и без кавычек:\n\n{text}"
    )

    provider, model = _get_model(context)
    try:
        if provider == "groq":
            from groq import AsyncGroq
            client   = AsyncGroq(api_key=_read_key(_GROQ_KEY_PATH), timeout=45.0)
            response = await groq_call(client.chat.completions.create, 
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=1000,
                temperature=0.3,
            )
        elif provider == "openai":
            from openai import AsyncOpenAI
            client   = AsyncOpenAI(api_key=_read_key(_OPENAI_KEY_PATH))
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=1000,
                temperature=0.3,
            )
        else:
            await safe_edit(msg, "❌ Нет API ключа.")
            return

        translation = response.choices[0].message.content.strip()
        await safe_edit(msg, f"🌐 <b>{h(target_lang.capitalize())}:</b>\n\n{ai_html(translation)}", parse_mode="HTML")

    except Exception as e:
        log.exception("translate error: %r", e)
        await safe_edit(msg, f"❌ Ошибка: {e}")


async def cmd_summarize(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/summarize — краткое резюме сообщения (reply) или текста."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    # Берём текст из reply или из аргументов
    text = ""
    reply = update.message.reply_to_message

    if reply:
        if reply.text:
            text = reply.text
        elif reply.caption:
            text = reply.caption
    
    if not text:
        text = " ".join(context.args or []).strip()

    if not text:
        await update.message.reply_text(
            "Использование:\n"
            "1. Перешли сообщение и ответь /summarize\n"
            "2. /summarize длинный текст который надо сократить"
        )
        return

    # Если текст похож на URL — скачиваем страницу
    if text.startswith("http://") or text.startswith("https://"):
        url = text.split()[0]
        msg = await update.message.reply_text("⏳ Загружаю страницу...")
        try:
            import aiohttp, re as _re
            headers = {"User-Agent": "Mozilla/5.0"}
            async with aiohttp.ClientSession(headers=headers) as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    html = await resp.text(errors="ignore")
            html = _re.sub(r"<(script|style)[^>]*>.*?</(script|style)>", "", html, flags=_re.S|_re.I)
            text = _re.sub(r"<[^>]+>", " ", html)
            text = _re.sub(r"[ \t]{2,}", " ", text)
            text = _re.sub(r"\n{3,}", "\n\n", text).strip()
            text = text[:6000]
            if len(text) < 100:
                await safe_edit(msg, "❌ Не удалось извлечь текст со страницы.")
                return
        except Exception as e:
            await safe_edit(msg, f"❌ Ошибка загрузки: {e}")
            return
    else:
        msg = None

    if len(text) < 100:
        await update.message.reply_text(
            "Текст слишком короткий для резюме."
        )
        return

    if msg is None:
        msg = await update.message.reply_text("⏳ Делаю резюме...")

    prompt = (
        f"Сделай краткое резюме следующего текста на русском языке. "
        f"Выдели главную мысль и ключевые факты. "
        f"Будь лаконичен — максимум 3-5 предложений:\n\n{text[:4000]}"
    )

    provider, model = _get_model(context)
    try:
        if provider == "groq":
            from groq import AsyncGroq
            client   = AsyncGroq(api_key=_read_key(_GROQ_KEY_PATH), timeout=45.0)
            response = await groq_call(client.chat.completions.create, 
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=500,
                temperature=0.3,
            )
        elif provider == "openai":
            from openai import AsyncOpenAI
            client   = AsyncOpenAI(api_key=_read_key(_OPENAI_KEY_PATH))
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=500,
                temperature=0.3,
            )
        else:
            await safe_edit(msg, "❌ Нет API ключа.")
            return

        summary = response.choices[0].message.content.strip()
        orig_len = len(text)
        await safe_edit(msg, 
            f"📝 Резюме ({orig_len} → {len(summary)} симв.):\n\n{summary}"
        )

    except Exception as e:
        log.exception("summarize error: %r", e)
        await safe_edit(msg, f"❌ Ошибка: {e}")


async def cmd_gpt_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/gpt_voice — как /gpt, но ответ озвучивается."""
    msg = update.message
    question = " ".join(context.args) if context.args else ""
    if not question:
        await msg.reply_text("Использование: /gpt_voice вопрос")
        return
    status = await msg.reply_text("⏳ Думаю...")
    try:
        answer = await _ask(update.effective_user.id, question, context)
        await safe_edit(status, answer)
        from tts_addon import _tts
        import os
        path = await _tts(answer[:2000])
        if path:
            with open(path, "rb") as f:
                await msg.reply_voice(voice=f)
            os.unlink(path)
    except Exception as e:
        await safe_edit(status, f"❌ Ошибка: {e}")


async def cmd_vision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/vision — анализ фото/документа. Реплай на фото."""
    msg = update.message
    reply = msg.reply_to_message
    question = " ".join(context.args) if context.args else "Подробно опиши что на фото. Если есть текст — распознай его. Если таблица — выведи данные."
    if not reply or not reply.photo:
        await msg.reply_text("Реплай на фото + /vision [вопрос]\nПо умолчанию распознаёт текст и таблицы.")
        return
    status = await msg.reply_text("🔍 Анализирую...")
    try:
        from ask_addon import _describe_photo
        answer = await _describe_photo(reply.photo[-1].file_id, question, context)
        await safe_edit(status, answer)
    except Exception as e:
        await safe_edit(status, f"❌ Ошибка: {e}")


def setup(app: Application) -> None:
    app.add_handler(CommandHandler("gpt",          cmd_gpt))
    app.add_handler(CommandHandler("chat",         cmd_chat))
    app.add_handler(CommandHandler("chat_clear",   cmd_chat_clear))
    app.add_handler(CommandHandler("chat_off",     cmd_chat_off))
    app.add_handler(CommandHandler("chat_system",  cmd_chat_system))
    app.add_handler(CommandHandler("gpt_model",    cmd_gpt_model))
    app.add_handler(CommandHandler("translate",   cmd_translate))
    app.add_handler(CommandHandler("summarize",   cmd_summarize))
    app.add_handler(CommandHandler("tldr",        cmd_summarize))
    app.add_handler(CommandHandler("gpt_voice",  cmd_gpt_voice))
    app.add_handler(CommandHandler("vision",     cmd_vision))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message), group=-1)
    log.info("gpt_addon | registered: /gpt /chat /chat_clear /chat_off /chat_system /gpt_model")
