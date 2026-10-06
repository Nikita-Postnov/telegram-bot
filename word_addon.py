"""
word_addon.py — личный словарь с AI-объяснением.

Команды:
  /word слово        — объяснить слово и добавить в словарь
  /words             — весь словарь
  /words_del слово   — удалить слово
  /word_quiz         — бот спрашивает значение случайного слова
"""
from __future__ import annotations
from net_utils import groq_call

import json
from groq import AsyncGroq
import logging
import random
from datetime import datetime
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from utils import safe_edit, safe_send, h
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

from config import TZ, is_allowed

log = logging.getLogger("word_addon")

_GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")
_WORDS_PATH    = Path("/root/telegram_bot/Data/words.json")


# ── Хранилище ─────────────────────────────────────────────────────────────────

def _load() -> list[dict]:
    try:
        return json.loads(_WORDS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save(data: list[dict]) -> None:
    _WORDS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ── Значение слова: RUDICT v1 — из Викисловаря; ИИ только если в словаре нет ────

# поля, которые приходят из словаря/ИИ целиком — при обновлении старые значения убираем
_ENTRY_FIELDS = ("definition", "example", "example_src", "synonyms", "senses", "source", "url", "ai")


async def _explain_word_ai(word: str) -> dict:
    """Запасной путь: слова нет в словаре. Строгий промпт; несуществующее слово — ValueError с подсказкой."""
    client = AsyncGroq(api_key=_GROQ_KEY_PATH.read_text(encoding="utf-8").strip(), timeout=45.0)
    prompt = (
        f"Слово или выражение: «{word}».\n"
        "Ты — составитель толкового словаря русского языка (как Ожегов, Ефремова). "
        "Если такого слова в русском языке нет или оно написано с ошибкой — ответь "
        '{"exists": false, "suggest": "правильное написание или пустая строка"}. '
        "Иначе дай точное словарное толкование: все основные значения, нумеруя «1) … 2) …», с пометами "
        "(разг., книжн., устар., перен., спец.), без выдумок; не расширяй и не сужай значение. "
        "Пример — короткое естественное предложение. Синонимы — только точные. Формат строго JSON без markdown:\n"
        '{"exists": true, "definition": "…", "example": "…", "synonyms": ["…"]}'
    )
    response = await groq_call(client.chat.completions.create,
        model="openai/gpt-oss-120b",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=700,
        temperature=0,
    )
    text = (response.choices[0].message.content or "").replace("```json", "").replace("```", "").strip()
    import re as _re
    data = None
    for cand in reversed(_re.findall(r"\{.*\}", text, _re.S)):
        try:
            data = json.loads(cand)
            break
        except Exception:
            continue
    if not isinstance(data, dict):
        raise ValueError("не понял ответ ИИ")
    if data.get("exists") is False:
        sug = str(data.get("suggest") or "").strip()
        raise ValueError("такого слова нет" + (f" — может, «{sug}»?" if sug else ""))
    syn = data.get("synonyms") or []
    return {"definition": str(data.get("definition") or "").strip(), "example": str(data.get("example") or "").strip(),
            "synonyms": [str(x).strip() for x in syn if str(x).strip()][:8] if isinstance(syn, list) else []}


async def _explain_word(word: str) -> dict:
    """Значение слова: сначала Викисловарь (дословно, с пометами и источником), иначе ИИ с пометкой ai=True.
    → поля записи + word (как в словаре, с исправленной опечаткой) и corrected_from."""
    import asyncio
    import ru_dict
    try:
        res = await asyncio.to_thread(ru_dict.lookup, word)
    except Exception as e:                                   # словарь недоступен — не молчим, идём к ИИ
        log.warning("ru_dict lookup failed: %r", e)
        res = {"found": False, "suggestions": [], "error": type(e).__name__}
    if res.get("found"):
        f = ru_dict.entry_fields(res)
        f.update({"ai": False, "word": res["word"], "corrected_from": res["query"] if res.get("corrected") else ""})
        return f
    sugg = res.get("suggestions") or []
    data = await _explain_word_ai(sugg[0] if sugg else word)
    data.update({"ai": True, "source": "", "url": "", "senses": [], "example_src": "",
                 "word": sugg[0] if sugg else word, "corrected_from": word if sugg else ""})
    return data


def _apply(entry: dict, data: dict) -> dict:
    for k in _ENTRY_FIELDS:
        entry.pop(k, None)
    entry.update({k: data[k] for k in _ENTRY_FIELDS if k in data})
    entry.pop("own", None)
    return entry


def _key(word: str) -> str:
    """WORDKEY v1: в кнопке — короткий ключ, а не само слово: длинное слово/фраза не влезала
    в 64 байта callback_data, и Telegram отвергал всю карточку."""
    import hashlib
    return hashlib.md5(str(word).lower().encode("utf-8")).hexdigest()[:12]


def _by_payload(words: list, payload: str):
    """Запись по ключу из кнопки; старые кнопки несут само слово — тоже находим."""
    p = (payload or "").lower()
    return next((w for w in words if _key(w["word"]) == payload or w["word"].lower() == p), None)


def _fmt_word(entry: dict) -> str:
    """Форматирует запись из словаря: значения, пример, синонимы и откуда значение."""
    word       = entry["word"]
    definition = entry.get("definition", "")
    example    = entry.get("example", "")
    synonyms   = ", ".join(entry.get("synonyms", []))
    added      = entry.get("added", "")[:10]

    if len(definition) > 2500:
        definition = definition[:2500].rsplit("\n", 1)[0] + "\n…"
    lines = [f"📖 <b>{h(word)}</b>"]
    if definition:
        lines.append(f"<i>{h(definition)}</i>")
    if example:
        src = entry.get("example_src") or ""
        lines.append(f"\n💬 {h(example[:600])}" + (f" <i>— {h(src)}</i>" if src else ""))
    if synonyms:
        lines.append(f"\n🔗 Синонимы: {h(synonyms)}")
    if entry.get("url"):
        lines.append(f'\n📚 <a href="{h(entry["url"])}">{h(entry.get("source") or "Викисловарь")}</a>')
    elif entry.get("ai"):
        lines.append("\n🤖 Значение от ИИ — в словаре не нашёл, проверь")
    elif entry.get("own"):
        lines.append("\n✍️ Своё определение")
    if added:
        lines.append(f"\n📅 Добавлено: {h(added)}")
    return "\n".join(lines)


# ── /word ─────────────────────────────────────────────────────────────────────

async def cmd_word(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/word слово — объяснить и добавить в словарь."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    word = " ".join(context.args or []).strip()
    if not word:
        await update.message.reply_text(
            "Использование: /word слово\n\n"
            "Примеры:\n"
            "/word конгломерат\n"
            "/word эфемерный\n"
            "/word дедукция"
        )
        return

    msg = await update.message.reply_text("🔍 Проверяю слово...")
    await safe_edit(msg, f"📖 Ищу значение «{word}»...")

    # уже есть — не ходим в словарь
    words = _load()
    existing = next((w for w in words if w["word"].lower() == word.lower()), None)
    data = None
    if not existing:
        try:
            data = await _explain_word(word)
        except ValueError as e:
            await safe_edit(msg, f"❌ «{h(word)}»: {h(str(e))}", parse_mode="HTML")
            return
        except Exception as e:
            log.exception("word explain error: %r", e)
            await safe_edit(msg, f"❌ Не удалось получить объяснение: {h(str(e))}", parse_mode="HTML")
            return
        fixed = data.get("corrected_from") or ""
        word = data.get("word") or word
        words = _load()
        existing = next((w for w in words if w["word"].lower() == word.lower()), None)
    if existing:
        await safe_edit(msg, 
            _fmt_word(existing) + "\n\n⚠️ Слово уже есть в словаре.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 Удалить", callback_data=f"word_del:{_key(word)}"),
                InlineKeyboardButton("🔄 Обновить", callback_data=f"word_update:{_key(word)}"),
            ]])
        )
        return
    else:
        entry = _apply({"word": word}, data)
        entry["added"] = datetime.now(tz=TZ).strftime("%Y-%m-%d")
        words.append(entry)
        action = "добавлено"
    _save(words)

    entry = next(w for w in _load() if w["word"].lower() == word.lower())
    text  = _fmt_word(entry) + f"\n\n✅ Слово {action} в словарь"
    if fixed:
        text = f"✏️ Исправил написание: {h(fixed)} → <b>{h(word)}</b>\n\n" + text

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🗑 Удалить", callback_data=f"word_del:{_key(word)}"),
        InlineKeyboardButton("🎯 Тест", callback_data=f"word_quiz_one:{_key(word)}"),
    ]])

    await safe_edit(msg, text, parse_mode="HTML", reply_markup=kb)
    log.info("word | user=%s word=%s action=%s", user_id, word, action)


# ── /words ────────────────────────────────────────────────────────────────────

async def cmd_words(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/words — весь словарь."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    words = _load()
    if not words:
        await update.message.reply_text(
            "Словарь пуст.\n"
            "Добавить слово: /word конгломерат"
        )
        return

    def _short(text: str, limit: int = 55) -> str:
        if len(text) <= limit:
            return text
        cut = text[:limit]
        space = cut.rfind(" ")
        return (cut[:space] if space > 30 else cut) + "…"

    sorted_words = sorted(words, key=lambda x: x["word"].lower())
    n = len(sorted_words)
    suffix = "о" if n == 1 else "а" if 2 <= n <= 4 else ""
    lines = [f"📚 Словарь — {n} слов{suffix}", ""]
    for i, w in enumerate(sorted_words, 1):
        defn = _short(w.get("definition", ""))
        lines.append(f"{i}. {w['word']} — {defn}")
    lines.append("")
    lines.append("Детали: /word слово")
    lines.append("Удалить: /words_del слово")
    await safe_send(update.message, "\n".join(lines))          # большой словарь — несколько сообщений


# ── /words_del ────────────────────────────────────────────────────────────────

async def cmd_words_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/words_del слово — удалить из словаря."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    word  = " ".join(context.args or []).strip()
    if not word:
        await update.message.reply_text("Использование: /words_del слово")
        return

    words  = _load()
    before = len(words)
    words  = [w for w in words if w["word"].lower() != word.lower()]

    if len(words) == before:
        await update.message.reply_text(f"Слово «{word}» не найдено в словаре.")
        return

    _save(words)
    await update.message.reply_text(f"🗑 Слово «{word}» удалено из словаря.")


# ── /word_quiz ────────────────────────────────────────────────────────────────

async def cmd_word_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/word_quiz — случайное слово для проверки."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    words = _load()
    if len(words) < 1:
        await update.message.reply_text("Нужно хотя бы 1 слово. Добавь: /word слово")
        return

    word_entry = random.choice(words)
    word       = word_entry["word"]

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("👁 Показать значение", callback_data=f"word_show:{_key(word)}"),
    ]])

    await update.message.reply_text(
        f"🎯 Что означает слово:\n\n<b>{h(word)}</b>\n\nВспомни значение и нажми кнопку.",
        parse_mode="HTML",
        reply_markup=kb,
    )


# ── Callbacks ─────────────────────────────────────────────────────────────────

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q is None:
        return
    await q.answer()

    user_id = q.from_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    data = q.data or ""

    if data.startswith("word_del:"):
        all_words = _load()
        entry = _by_payload(all_words, data[9:])
        if not entry:
            await q.edit_message_text("Слово уже удалено.")
            return
        word = entry["word"]
        _save([w for w in all_words if w is not entry])
        await q.edit_message_text(f"🗑 Слово «{word}» удалено из словаря.")
        return

    if data.startswith("word_update:"):
        words = _load()
        existing = _by_payload(words, data[12:])
        if not existing:
            return
        word = existing["word"]
        await q.edit_message_text(f"🔄 Обновляю «{word}»...")
        try:
            new_data = await _explain_word(word)
            words = _load()
            existing = _by_payload(words, data[12:]) or existing
            _apply(existing, new_data)                 # своё определение (из MiniApp) заменено словарём
            fixed = new_data.get("corrected_from") or ""
            if fixed and not any(w is not existing and w["word"].lower() == new_data["word"].lower() for w in words):
                existing["word"] = word = new_data["word"]
            existing["added"] = __import__("datetime").datetime.now(tz=TZ).strftime("%Y-%m-%d")
            _save(words)
            await q.edit_message_text(
                (f"✏️ Исправил написание: {h(fixed)} → <b>{h(word)}</b>\n\n" if fixed else "")
                + _fmt_word(existing) + "\n\n✅ Слово обновлено.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🗑 Удалить", callback_data=f"word_del:{_key(word)}"),
                    InlineKeyboardButton("🎯 Тест", callback_data=f"word_quiz_one:{_key(word)}"),
                ]])
            )
        except Exception as e:
            await q.edit_message_text(f"❌ Ошибка обновления: {e}")   # RUDICT v1
        return

    if data.startswith("word_show:"):
        entry = _by_payload(_load(), data[10:])
        if not entry:
            await q.edit_message_text("Слово не найдено — возможно, удалено.")
            return
        await q.edit_message_text(
            _fmt_word(entry),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🎯 Ещё слово", callback_data="word_quiz_next"),
            ]])
        )
        return

    if data == "word_quiz_next":
        words = _load()
        if not words:
            await q.edit_message_text("Словарь пуст.")
            return
        entry = random.choice(words)
        word  = entry["word"]
        await q.edit_message_text(
            f"🎯 Что означает слово:\n\n<b>{h(word)}</b>\n\nВспомни значение и нажми кнопку.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("👁 Показать значение", callback_data=f"word_show:{_key(word)}"),
            ]])
        )
        return

    if data.startswith("word_quiz_one:"):
        entry = _by_payload(_load(), data[14:])
        if not entry:
            return
        word = entry["word"]
        await q.edit_message_text(
            f"🎯 Что означает слово:\n\n<b>{h(word)}</b>\n\nВспомни значение и нажми кнопку.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("👁 Показать значение", callback_data=f"word_show:{_key(word)}"),
            ]])
        )
        return



# ── /spell ────────────────────────────────────────────────────────────────────
async def cmd_spell(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/spell слово — проверка правописания через AI."""
    user_id = update.effective_user.id
    if not is_allowed(user_id, context.bot_data):
        return
    word = " ".join(context.args or []).strip()
    if not word:
        await update.message.reply_text(
            "Использование: /spell слово\n"
            "Пример: /spell конгломерат"
        )
        return
    msg = await update.message.reply_text("🔍 Проверяю правописание...")
    try:
        client = AsyncGroq(api_key=_GROQ_KEY_PATH.read_text(encoding="utf-8").strip(), timeout=45.0)
        response = await groq_call(client.chat.completions.create, 
            model="openai/gpt-oss-120b",
            messages=[{
                "role": "user",
                "content": (
                    f"Проверь правописание русского слова: {word}.\n\n"
                    "ВАЖНО:\n"
                    "1. Если слово само по себе является корректным русским словом, "
                    "верни correct=true, даже если есть похожие слова с другими значениями.\n"
                    "2. Если существует несколько корректных русских слов с похожим написанием, "
                    "но разными значениями (паронимы: компания и кампания, тушь и туш, "
                    "премирование и премьера, надеть и одеть и т.п.), верни correct=true "
                    "и в поле comment перечисли все варианты с краткими определениями.\n"
                    "3. Только если слово действительно содержит ошибку (не существует в русском языке "
                    "или нарушает орфографические правила), верни correct=false и в variants укажи "
                    "правильные варианты, в comment объясни что не так.\n\n"
                    "4. При поиске вариантов исправления (когда correct=false) учитывай типичные "
                    "ошибки в приставках (пре- и при-, не- и ни-, по- и па-) и однобуквенные замены. "
                    "Предлагай ВСЕ варианты с разными корнями, если они тоже похожи по написанию. "
                    "Например, для премирение варианты: примирение (от мирить), премирование "
                    "(от премии), премьера. В comment кратко объясни значение каждого.\n\n"
                    "Ответь СТРОГО одним JSON без markdown и пояснений вокруг:\n"
                    '{"correct": true|false, "original": "слово", "variants": [], "comment": "пояснение"}'
                )
            }],
            temperature=0.1,
        )
        text = response.choices[0].message.content.strip()
        text = text.replace("```json", "").replace("```", "").strip()
        data = json.loads(text)
        original = data.get("original", "")
        comment  = data.get("comment", "")
        variants = data.get("variants", [])
        if data.get("correct"):
            reply = "✅ <b>" + h(original) + "</b> — написано верно"
            if comment:
                reply += "\n<i>" + h(comment) + "</i>"
        else:
            reply = "❌ <b>" + h(original) + "</b> — возможно, ошибка"
            if variants:
                reply += "\n\nВарианты:\n" + "\n".join("• " + h(v) for v in variants)
            if comment:
                reply += "\n\n<i>" + h(comment) + "</i>"
        await safe_edit(msg, reply, parse_mode="HTML")
    except Exception as e:
        log.exception("spell error: %r", e)
        await safe_edit(msg, "❌ Ошибка: " + str(e))
        await safe_edit(msg, "❌ Ошибка: " + str(e))

# ── Регистрация ───────────────────────────────────────────────────────────────

def setup(app: Application) -> None:
    app.add_handler(CommandHandler("word",      cmd_word))
    app.add_handler(CommandHandler("words",     cmd_words))
    app.add_handler(CommandHandler("words_del", cmd_words_del))
    app.add_handler(CommandHandler("spell",     cmd_spell))
    app.add_handler(CommandHandler("word_quiz", cmd_word_quiz))
    app.add_handler(CallbackQueryHandler(on_callback, pattern="^word_"), group=-1)
    log.info("word_addon | registered: /word /words /words_del /word_quiz")
