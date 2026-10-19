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
from utils import safe_edit
from telegram.constants import ParseMode
from telegram.ext import Application, ContextTypes, MessageHandler, filters

log = logging.getLogger("voice_addon")

_ALLOWED_PATH = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
_GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")

_VOICE_PROMPT_PATH = os.path.join(os.path.dirname(__file__), "Data", "voice_prompt.txt")
_WHISPER_PROMPT_LIMIT = 896
_VOICE_PROMPT_CACHE: Optional[str] = None


def _get_voice_prompt() -> str:
    global _VOICE_PROMPT_CACHE
    if _VOICE_PROMPT_CACHE is not None:
        return _VOICE_PROMPT_CACHE
    try:
        with open(_VOICE_PROMPT_PATH, "r", encoding="utf-8") as f:
            text = f.read().strip().replace("\n", " ")
        # Groq меряет лимит промпта в БАЙТАХ utf-8, а не в символах
        # (сообщение API "N characters" вводит в заблуждение). Кириллица
        # = 2 байта/символ, поэтому обрезаем именно по байтам.
        raw = text.encode("utf-8")
        if len(raw) > _WHISPER_PROMPT_LIMIT:
            log.warning("voice prompt %d bytes, trimming to %d", len(raw), _WHISPER_PROMPT_LIMIT)
            # обрезаем по байтам, затем чистим возможный «битый» хвостовой символ
            text = raw[:_WHISPER_PROMPT_LIMIT].decode("utf-8", errors="ignore")
        log.info("voice prompt loaded: %d chars / %d bytes", len(text), len(text.encode("utf-8")))
        _VOICE_PROMPT_CACHE = text
    except Exception as e:
        log.warning("voice prompt load failed: %r, using empty", e)
        _VOICE_PROMPT_CACHE = ""
    return _VOICE_PROMPT_CACHE



VOICE_COMMAND_TRIGGERS = {
    r"^(разбери|раскидай|разложи|дамп|брейндамп)\b": "/dump",
    # Напоминания
    r"^(напомни|напомню|напомнить|напоминание|помни|помню|remind|reminder)\b": "/rem",
    r"^(список напоминан\w*|покажи напоминан\w*|мои напоминан\w*|что у меня запланировано|что мне напомнить|list)\b": "/list",
    r"^(все напоминания)\b": "/list_all",

    # Заметки
    r"^(заметка|добавь заметку|запиши(?:сь|те)?|note)\b": "/note",

    # GPT
    r"^(спроси|спросить|gpt|чат)\b": "/gpt",

    # Статус
    r"^(статус|сервер|server|status)\b": "/server",

    # Погода
    r"^(погода)\b": "/weather",
    r"^(какая\s+(?:сейчас\s+)?погода)\b": "/weather",
    r"^(расскажи\s+про\s+погоду)\b": "/weather",
    r"^(что\s+с\s+погодой)\b": "/weather",
    # Маршруты
    r"^(проложи маршрут|проложи мне маршрут|проложи путь|построй маршрут|построй мне маршрут|построй путь|составь маршрут|составь мне маршрут|найди маршрут|найди дорогу|как лучше доехать|как лучше добраться|как доехать|как добраться|как пройти|как ехать|маршрут)\s*": "/route",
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
    r"^(покажи заметк\w+|все заметк\w+|мои заметк\w+)(?=\s+\S)": "/note_find",
    r"^(покажи заметк\w*|все заметк\w*|мои заметк\w*|notes)": "/notes",
    r"^(найди заметку|найти заметку|найдите заметку|найди заметки|найти заметки|поиск заметки|поищи заметку|поищите заметку|найди в заметках|найти в заметках|поиск в заметках)": "/note_find",
    r"^(найди|найти|найдите|поищи|поищите|поиск|надей|найди про|найти про|поищи про|надей про)": "/search",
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

        client = AsyncGroq(api_key=key, timeout=45.0)
        with open(audio_path, "rb") as f:
            response = await client.audio.transcriptions.create(
                file=(os.path.basename(audio_path), f),
                model="whisper-large-v3",
                language="ru",
                response_format="text",
                prompt=_get_voice_prompt(),
            )
        return str(response).strip() if response else None
    except Exception as e:
        log.exception("transcribe error: %r", e)
        return None


def _detect_command(text: str) -> Optional[str]:
    """Если текст похож на команду — возвращает команду с аргументами."""
    t = text.strip().lower().strip(".-– ")
    # Гео-маркеры: фразу с любым из этих оборотов отдаём в AI-роутер,
    # чтобы он смог направить в /remind (а не в /rem) даже если фраза начинается с "напомни".
    _GEO_MARKERS = (
        "когда буду", "когда приду", "когда вернусь", "когда вернётся",
        "когда уйду", "когда выйду", "когда покину", "когда зайду",
        "когда поеду", "когда окажусь",
    )
    if any(m in t for m in _GEO_MARKERS):
        return None
    # 'напомни' не первым словом: 'слушай, напомни завтра позвонить маме' ->
    # обрезаем фразу до триггера, чтобы сработал обычный ^(напомни...) -> /rem.
    # Гео-фразы отсеяны выше; multi-action эвристика ниже увидит обрезанный t.
    import re as _remre
    _REM_MIDPHRASE = _remre.compile(
        r"\b(напомни|напомню|напомнить|напоминание|не забудь)\b",
        _remre.IGNORECASE,
    )
    _mm = _REM_MIDPHRASE.search(text)
    if _mm and _mm.start() > 0:
        text = text[_mm.start():].strip()
        t = text.strip().lower().strip(". ")

    # Multi-action эвристика: если фраза содержит союз "и" + длиннее 5 слов,
    # это вероятно multi-step запрос ("что сегодня и погода") — отдаём AI.
    _words = t.split()
    if len(_words) >= 5 and (" и " in f" {t} " or "," in t):
        # Проверим, не явный ли это одиночный паттерн ("напомни X, Y и Z" — один /rem)
        # Если фраза начинается с явного триггера — пусть regex обработает
        _first_word = _words[0]
        _explicit_starts = (
            "напомни", "напомню", "напомнить", "не", "remind", "reminder",
            "заметка", "запиши", "сохрани", "запомни",
            "озвучь", "скажи", "произнеси",
            "переведи", "перепиши", "найди", "поищи",
            "удали", "отмени", "убери",
            "рассчитай", "посчитай", "вычисли",
            "покажи", "покажу", "показать",
            "разбери", "раскидай", "разложи", "дамп",
        )
        if not _first_word.startswith(_explicit_starts):
            return None  # → пойдёт в AI-роутер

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

    # Agenda-запрос (вопрос о расписании с временным окном): "покажи что на выходных".
    # До макро-цикла, после reminder-обрезки — чтобы "напомни в выходные" ушло в /rem,
    # а "покажи напоминания" (без окна) — в макрос /list ниже.
    try:
        import ask_core as _ac
        from config import TZ as _TZ
        from datetime import datetime as _dtn
        if _ac.is_agenda_query(text, _dtn.now(_TZ)):
            return f"/agenda {text}"
    except Exception:
        pass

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

            client = AsyncGroq(api_key=key, timeout=45.0)
            response = await client.chat.completions.create(
                model="openai/gpt-oss-120b",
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
    # BadRequest "Message to edit not found" — старое status-message протухло,
    # тоже считаем transient: вызывающий код обработает fallback на reply_text.
    if name == "BadRequest" and "Message to edit not found" in text:
        return True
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
            await safe_edit(msg, text_value, **kwargs)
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



# ── AI-роутер v2: few-shot + datetime context + multi-action ─────────
FEW_SHOT_EXAMPLES = """
Примеры (фраза → JSON):

User: "Что у меня по плану на сегодня?"
→ [{"command": "today_plan", "args": ""}]

User: "Сколько у меня сейчас задач?"
→ [{"command": "todo", "args": ""}]

User: "Поставь таймер на 10 минут"
→ [{"command": "timer", "args": "10 минут"}]

User: "Курс доллара покажи"
→ [{"command": "rate", "args": ""}]

User: "Какая погода в Питере?"
→ [{"command": "weather", "args": "Санкт-Петербург"}]

User: "Запиши идею про мобильное приложение"
→ [{"command": "note", "args": "идея про мобильное приложение"}]

User: "Поищи мне про резюме"
→ [{"command": "search", "args": "резюме"}]

User: "Удали барбершоп"
→ [{"command": "smart_del", "args": "барбершоп"}]

User: "Перенеси барбершоп на 15 часов"
→ [{"command": "smart_edit", "args": "перенеси барбершоп на 15:00"}]

User: "Создай напоминание купить молоко завтра в 18"
→ [{"command": "rem", "args": "завтра в 18 купить молоко"}]

User: "Что у меня сегодня и какая будет погода"
→ [{"command": "today_plan", "args": ""}, {"command": "weather", "args": ""}]

User: "Посчитай сколько будет 144 умножить на 17"
→ [{"command": "calc", "args": "144 * 17"}]

User: "Сделай бэкап и покажи статистику"
→ [{"command": "backup", "args": ""}, {"command": "stats", "args": ""}]

User: "Озвучь привет, как дела"
→ [{"command": "tts", "args": "привет, как дела"}]

User: "Спроси у ИИ что такое REST API"
→ [{"command": "gpt", "args": "что такое REST API"}]

User: "Напомни купить хлеб когда буду дома"
→ [{"command": "remind", "args": "напомни купить хлеб когда буду дома"}]
User: "Когда уйду с работы напомни написать жене"
→ [{"command": "remind", "args": "когда уйду с работы написать жене"}]
User: "Когда вернусь домой полить цветы"
→ [{"command": "remind", "args": "когда вернусь домой полить цветы"}]
User: "Когда буду дома вечером сделать зарядку"
→ [{"command": "remind", "args": "когда буду дома вечером сделать зарядку"}]
User: "Когда буду дома но не раньше 22 выпить воду"
→ [{"command": "remind", "args": "когда буду дома но не раньше 22:00 выпить воду"}]

КРИТИЧЕСКИ ВАЖНО — выбор /rem vs /remind:
Если в фразе ЕСТЬ слова-маркеры МЕСТА: "когда буду", "когда приду", "когда вернусь", "когда уйду", "когда выйду", "когда покину" — это ВСЕГДА /remind, даже если фраза начинается с "напомни".
- "напомни купить хлеб когда буду дома" → /remind (а не /rem!)
- "когда вернусь домой полить цветы" → /remind
Если в фразе только КОНКРЕТНОЕ ВРЕМЯ/ДАТА ("в 18:00", "завтра", "через час", "в понедельник") и НЕТ слов-маркеров места — это /rem.

ВАЖНО для команды birthday_add: Если в фразе есть «сегодня», «завтра», «послезавтра» — ВСЕГДА вычисли реальную дату ДД.ММ из текущего времени Москвы (см. now_local выше) и подставь её в args. Никогда не оставляй слова «сегодня»/«завтра» в args!

User: "Добавь сегодня день рождения Люда" (если сегодня 03.05)
→ [{"command": "birthday_add", "args": "Люда 03.05"}]

User: "ДР Маша завтра" (если завтра 04.05)
→ [{"command": "birthday_add", "args": "Маша 04.05"}]

User: "Добавь день рождения папы послезавтра" (если послезавтра 05.05)
→ [{"command": "birthday_add", "args": "папы 05.05"}]

User: "Добавь день рождения Иван 15 марта"
→ [{"command": "birthday_add", "args": "Иван 15.03"}]

User: "Добавь день рождения папы 1 января 1960"
→ [{"command": "birthday_add", "args": "папы 01.01.1960"}]

User: "Хороший день сегодня"
→ {"none": "болтовня, не команда"}

User: "Как ты?"
→ {"none": "болтовня"}
"""


async def _ai_route_command(text: str):
    """Ask Groq to route an unrecognised voice phrase to bot command(s).
    Returns a LIST of dicts [{"cmd": "/cmd args"}, ...] or None.
    For backward compat: callers can also receive a single str if list has 1 item.
    """
    import json
    import asyncio as _asyncio
    import subprocess
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo as _ZI

    try:
        with open("/root/telegram_bot/Data/groq_key.txt", encoding="utf-8") as f:
            api_key = f.read().strip()
    except OSError:
        return None
    if not api_key:
        return None

    now_local = _dt.now(tz=_ZI("Europe/Moscow")).strftime("%Y-%m-%d %H:%M %A")

    commands_doc = """
/rem <когда> <текст>     — создать напоминание по ВРЕМЕНИ
/remind <фраза>          — гео-напоминание ("когда буду дома", "когда уйду с работы") — для фраз про МЕСТО, не время
/list                    — показать активные напоминания
/list_all                — показать все (включая paused)
/next                    — ближайшие 5 напоминаний
/today_plan              — план на сегодня
/week                    — план на неделю
/notes                   — список заметок
/note <текст>            — создать заметку
/note_show <id>          — показать заметку
/search <запрос>         — ИИ-поиск по всем данным
/smart_del <описание>    — удалить через ИИ
/smart_edit <описание>   — изменить напоминание ("перенеси барбершоп на 15:00")
/todo                    — список задач
/todo_add <текст>        — добавить задачу
/todo_done <id>          — отметить готовой
/digest                  — утренний дайджест
/weather [город]         — погода
/rate                    — курсы валют
/exchange <сумма> <вал.> — конвертация
/timer <время>           — таймер
/calc <выражение>        — калькулятор
/translate <текст>       — перевод
/rewrite <текст>         — переформулировать
/tts <текст>             — озвучить
/code <запрос>           — сгенерировать код
/photo_edit <prompt>     — сгенерировать картинку
/birthdays               — все ДР
/birthday_add <текст>    — добавить ДР
/server                  — статус сервера
/stats                   — статистика бота
/backup                  — бэкап
/gpt <вопрос>            — спросить ИИ текстом
/gpt_voice <вопрос>      — спросить ИИ голосом
/summarize <текст/url>   — резюме
/words                   — мой словарь
"""

    system_prompt = (
        "Ты роутер команд для Telegram-бота. Получаешь распознанную "
        "голосом фразу пользователя и определяешь какие команды вызвать.\n\n"
        f"Текущее время: {now_local}. Часовой пояс: Europe/Moscow.\n\n"
        "Верни СТРОГО JSON одного из двух видов:\n"
        '1) Массив команд: {"commands": [{"command": "имя", "args": "..."}, ...]}\n'
        '   Используй массив для multi-step запросов («что у меня сегодня и погода» → 2 команды).\n'
        '2) Если фраза не команда (общий вопрос, болтовня, неясно): {"none": "причина"}\n'
        "Без markdown, без пояснений.\n\n"
        "Команды:\n" + commands_doc + "\n\n" + FEW_SHOT_EXAMPLES
    )

    body = {
        "model": "openai/gpt-oss-120b",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": text},
        ],
        "temperature": 0.0,
        "max_tokens": 300,
        "response_format": {"type": "json_object"},
    }

    try:
        cmd = [
            "proxychains4", "-q", "curl", "-s",
            "-X", "POST",
            "https://api.groq.com/openai/v1/chat/completions",
            "-H", "Authorization: Bearer " + api_key,
            "-H", "Content-Type: application/json",
            "-d", json.dumps(body, ensure_ascii=False),
            "--max-time", "20",
        ]
        proc = await _asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, timeout=25
        )
        if proc.returncode != 0:
            return None
        resp = json.loads(proc.stdout.decode("utf-8"))
        content = resp["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        if "none" in parsed:
            return None

        # Extract commands array
        cmds = parsed.get("commands") or []
        if not cmds and "command" in parsed:
            # Fallback: single-command shape
            cmds = [parsed]
        if not cmds:
            return None

        result = []
        for item in cmds:
            cmd_name = (item.get("command") or "").strip().lstrip("/")
            cmd_args = (item.get("args") or "").strip()
            if not cmd_name:
                continue
            if cmd_args:
                result.append(f"/{cmd_name} {cmd_args}")
            else:
                result.append(f"/{cmd_name}")

        return result if result else None
    except Exception as e:
        log.warning("ai_route_command error: %r", e)
        return None


async def on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.message

    if user is None or message is None or not _allowed(user.id, context):
        return

    user_id = user.id
    voice = message.voice
    if voice is None:
        return

    # Централизованный блэклист (см. Data/silent_threads.json)
    from silent_threads import is_silent
    thread_id = getattr(message, "message_thread_id", None) or 0
    silent = is_silent(thread_id)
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
        # === Suggest-режим: AI-черновики команд для копирования (до автоисполнения) ===
        try:
            from voice_suggest import voice_mode, handle_suggest
            if (
                voice_mode(context) == "suggest"
                and not context.user_data.get("quick_voice_pending")
            ):
                await handle_suggest(update, context, text)
                log.info("voice: suggest mode, drafts shown, exit")
                return
        except Exception as _e:
            #НП: Ошибка режима черновиков не запускает автоматическое исполнение.
            log.exception("voice suggest failed: %s", _e)
            await _safe_send_or_edit(
                message, msg,
                "❌ Не удалось обработать голосовую команду. Попробуй ещё раз.",
            )
            return

        # === Голосовой реплай на напоминание (до макросов) ===
        try:
            from voice_rem_reply import try_rem_reply_voice
            if await try_rem_reply_voice(update, context, text):
                log.info("voice: rem reply handled, exit")
                return
        except Exception as _e:
            log.exception("voice_rem_reply failed: %s", _e)

        # === Проверка макросов (до AI router) ===
        try:
            from macros_addon import try_execute_macro
            if await try_execute_macro(update, context, text):
                log.info("voice: macro handled, exit")
                return
        except Exception as _e:
            log.exception("macro check failed: %s", _e)
        # === Семантический поиск голосом ("найди про ...") ===
        try:
            import semantic_addon
            if await semantic_addon.maybe_handle_search(update, text):
                log.info("voice: semantic search handled, exit")
                return
        except Exception as _e:
            log.exception("voice semantic search failed: %s", _e)
        if silent:
            try:
                if msg:
                    await msg.delete()
            except Exception:
                pass
            log.info("voice: silent topic %s, auto-triggers suppressed", thread_id)
            return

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
                #НП: Сначала показываем подтверждение, затем сохраняем.
                from voice_reminder_confirm import show_draft
                context.user_data.pop("quick_voice_pending", None)
                await show_draft(
                    update, context,
                    text=rem_text,
                    fire_ts=fire_ts,
                    chat_id=voice_pending["chat_id"],
                    thread_id=voice_pending.get("thread_id"),
                    tz=tz_key,
                )
                return
            except Exception as e:
                #НП: Ошибка голосового напоминания завершает маршрут без запуска других команд.
                log.exception("voice quick_pending error: %r", e)
                context.user_data.pop("quick_voice_pending", None)
                await _safe_send_or_edit(
                    message, msg,
                    "❌ Не удалось подготовить напоминание. Попробуй ещё раз.",
                )
                return
        # Voice pending для /order — добавить позицию
        if context.user_data.get("pending_order"):
            try:
                from order_addon import _get_items, _set_items, _person_of, _format_text, _build_kb
                person = _person_of(context)
                items = _get_items(user_id, person)
                edit_idx = context.user_data.pop("order_edit_idx", None)
                if edit_idx is not None and 0 <= edit_idx < len(items):
                    items[edit_idx]["t"] = text
                else:
                    items.append({"t": text, "d": False})
                _set_items(user_id, person, items)
                msg = await _safe_send_or_edit(
                    message, msg,
                    f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n" + _safe_html(_format_text(person, items)),
                    parse_mode=ParseMode.HTML,
                    reply_markup=_build_kb(items),
                )
                return
            except Exception as e:
                log.exception("voice order pending error: %r", e)
                context.user_data.pop("pending_order", None)
        # Voice pending для /check — добавить пункт
        if context.user_data.get("pending_check"):
            try:
                from check_addon import _get_items, _set_items, _name_of, _format_text, _build_kb
                name = _name_of(context)
                items = _get_items(user_id, name)
                edit_idx = context.user_data.pop("check_edit_idx", None)
                if edit_idx is not None and 0 <= edit_idx < len(items):
                    items[edit_idx]["t"] = text
                else:
                    items.append({"t": text, "d": False})
                _set_items(user_id, name, items)
                msg = await _safe_send_or_edit(
                    message, msg,
                    f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n" + _safe_html(_format_text(name, items)),
                    parse_mode=ParseMode.HTML,
                    reply_markup=_build_kb(items),
                )
                return
            except Exception as e:
                log.exception("voice check pending error: %r", e)
                context.user_data.pop("pending_check", None)
        # Special: "добавь в заметку <ID> <text>" → cmd_note_upgrade
        import re as _re_nu
        _m_nu = _re_nu.match(
            r"^(?:добавь\s+в\s+заметку|допиши\s+в\s+заметку|дополни\s+заметку)\s*[,:.]?\s*(\d+)\s*[,:.]?\s*(.+)$",
            text,
            _re_nu.IGNORECASE | _re_nu.DOTALL,
        )
        if _m_nu:
            _note_id, _add_text = _m_nu.group(1), _m_nu.group(2).strip()
            try:
                from notes_addon import cmd_note_upgrade
                context.args = [_note_id] + _add_text.split()
                msg = await _safe_send_or_edit(message, msg, f"🎤 <b>Распознано:</b> {_safe_html(text)}", parse_mode=ParseMode.HTML)
                await cmd_note_upgrade(update, context)
                return
            except Exception as e:
                log.exception("voice note_upgrade error: %r", e)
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
                "dump": ("dump_addon", "cmd_dump"),
                "remind": ("remind_addon", "cmd_remind"),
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
                "smart_edit": ("voice_smart_edit_addon", "cmd_smart_edit"),
                "pause": ("manage_handlers", "cmd_pause"),
                "resume": ("manage_handlers", "cmd_resume"),
                "info": ("bot_commands", "cmd_info"),
                "gpt": ("gpt_addon", "cmd_gpt"),
                "gpt_voice": ("gpt_addon", "cmd_gpt_voice"),
                "server": ("system_addon", "cmd_server"),
                "stats": ("stats_addon", "cmd_stats"),
                "backup": ("bot", "cmd_backup"),
                "rate": ("info_addon", "cmd_rate"),
                "translate": ("gpt_addon", "cmd_translate"),
                "rewrite": ("rewrite_addon", "cmd_rewrite"),
                "timer": ("system_addon", "cmd_timer"),
                "calc": ("quick_addon", "cmd_calc"),
                "exchange": ("info_addon", "cmd_exchange"),
                "tts": ("tts_addon", "cmd_tts"),
                "code": ("code_addon", "cmd_code"),
                "photo_edit": ("photo_edit_addon", "cmd_photo_edit"),
                "birthday_add": ("birthday_addon", "cmd_birthday_add"),
                "birthdays": ("birthday_addon", "cmd_birthdays"),
                "random": ("quick_addon", "cmd_random"),
                "words": ("word_addon", "cmd_words"),
                "word": ("word_addon", "cmd_word"),
                "summarize": ("gpt_addon", "cmd_summarize"),
                "quieton": ("features_addon", "cmd_quieton"),
                "quietoff": ("features_addon", "cmd_quietoff"),
                "route": ("route_addon", "cmd_route"),
                "vision": ("gpt_addon", "cmd_vision"),
                "weather": ("info_addon", "cmd_weather"),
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
                f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n🧠 Анализирую...",
                parse_mode=ParseMode.HTML,
            )
            ai_cmds = await _ai_route_command(text)
            if ai_cmds:
                # Backward-compat: если строка — оборачиваем в список
                if isinstance(ai_cmds, str):
                    ai_cmds = [ai_cmds]
                cmd_list_str = " | ".join(ai_cmds) if len(ai_cmds) > 1 else ai_cmds[0]
                msg = await _safe_send_or_edit(message, msg,
                    f"🎤 <b>Распознано:</b> {_safe_html(text)}\n\n⚡ AI определил: <code>{_safe_html(cmd_list_str)}</code>",
                    parse_mode=ParseMode.HTML,
                )
                import shlex
                # Берём первую команду (остальные выполнятся ниже после COMMAND_MAP_AI)
                cmd = ai_cmds[0]
                parts = cmd.split(None, 1)
                cmd_name = parts[0].lstrip("/")
                cmd_args = shlex.split(parts[1]) if len(parts) > 1 else []
                context.args = cmd_args
                COMMAND_MAP_AI = {
                    "rem": ("bot", "cmd_rem"),
                "dump": ("dump_addon", "cmd_dump"),
                    "remind": ("remind_addon", "cmd_remind"),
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
                    "smart_edit": ("voice_smart_edit_addon", "cmd_smart_edit"),
                    "pause": ("manage_handlers", "cmd_pause"),
                    "resume": ("manage_handlers", "cmd_resume"),
                    "info": ("bot_commands", "cmd_info"),
                    "gpt": ("gpt_addon", "cmd_gpt"),
                    "gpt_voice": ("gpt_addon", "cmd_gpt_voice"),
                    "server": ("system_addon", "cmd_server"),
                    "stats": ("stats_addon", "cmd_stats"),
                    "backup": ("bot", "cmd_backup"),
                    "rate": ("info_addon", "cmd_rate"),
                    "translate": ("gpt_addon", "cmd_translate"),
                    "rewrite": ("rewrite_addon", "cmd_rewrite"),
                    "timer": ("system_addon", "cmd_timer"),
                    "calc": ("quick_addon", "cmd_calc"),
                    "exchange": ("info_addon", "cmd_exchange"),
                    "tts": ("tts_addon", "cmd_tts"),
                    "code": ("code_addon", "cmd_code"),
                    "photo_edit": ("photo_edit_addon", "cmd_photo_edit"),
                    "birthday_add": ("birthday_addon", "cmd_birthday_add"),
                    "birthdays": ("birthday_addon", "cmd_birthdays"),
                    "random": ("quick_addon", "cmd_random"),
                    "words": ("word_addon", "cmd_words"),
                    "word": ("word_addon", "cmd_word"),
                    "summarize": ("gpt_addon", "cmd_summarize"),
                    "quieton": ("features_addon", "cmd_quieton"),
                    "quietoff": ("features_addon", "cmd_quietoff"),
                    "route": ("route_addon", "cmd_route"),
                    "vision": ("gpt_addon", "cmd_vision"),
                    "weather": ("info_addon", "cmd_weather"),
                }
                log.info("ai-route | cmd_name=%r | in_map=%s | ai_cmds=%r", cmd_name, cmd_name in COMMAND_MAP_AI, ai_cmds)
                if cmd_name in COMMAND_MAP_AI:
                    mod_name, fn_name = COMMAND_MAP_AI[cmd_name]
                    log.info("ai-route | dispatching to %s.%s with args=%r", mod_name, fn_name, context.args)
                    try:
                        import importlib
                        mod = importlib.import_module(mod_name)
                        fn = getattr(mod, fn_name)
                        await fn(update, context)
                        log.info("ai-route | %s.%s completed", mod_name, fn_name)
                        # Multi-action: выполняем остальные команды по очереди
                        for extra_cmd in ai_cmds[1:]:
                            try:
                                e_parts = extra_cmd.split(None, 1)
                                e_name = e_parts[0].lstrip("/")
                                e_args = shlex.split(e_parts[1]) if len(e_parts) > 1 else []
                                if e_name in COMMAND_MAP_AI:
                                    e_mod_name, e_fn_name = COMMAND_MAP_AI[e_name]
                                    e_mod = importlib.import_module(e_mod_name)
                                    e_fn = getattr(e_mod, e_fn_name)
                                    context.args = e_args
                                    await e_fn(update, context)
                            except Exception as ex:
                                log.exception("ai-route extra cmd error (%s): %r", extra_cmd, ex)
                        return
                    except Exception as e:
                        log.exception("ai-route dispatcher error (%s): %r", cmd_name, e)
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
