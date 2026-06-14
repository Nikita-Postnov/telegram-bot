# dump_addon.py — brain-dump: поток мыслей → авто-разбор в напоминания/задачи/заметки
import asyncio
import json
import logging
import re
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes, CommandHandler

logger = logging.getLogger(__name__)

_GROQ_KEY = Path("/root/telegram_bot/Data/groq_key.txt")
_MODEL = "llama-3.3-70b-versatile"

_SPLIT_PROMPT = (
    "Ты разбираешь поток мыслей пользователя на отдельные пункты и классифицируешь каждый.\n\n"
    "Типы:\n"
    "- \"reminder\" — есть время/дата/дедлайн (\"завтра\", \"в 18:00\", \"через час\", \"напомни\").\n"
    "- \"todo\" — задача/действие без времени (\"купить\", \"позвонить\", \"починить\").\n"
    "- \"note\" — всё остальное: мысли, идеи, факты.\n\n"
    "Разбей текст на атомарные пункты (один пункт = одно дело/мысль), формулировку "
    "сохрани близко к оригиналу и самодостаточной (для reminder оставь время внутри текста).\n\n"
    "Ответь ТОЛЬКО JSON-массивом, без пояснений и markdown:\n"
    "[{\"type\":\"reminder|todo|note\",\"text\":\"...\"}]\n\n"
    "Текст:\n%s"
)


async def _split_and_classify(text: str) -> list[dict]:
    try:
        key = _GROQ_KEY.read_text(encoding="utf-8").strip()
    except Exception:
        key = ""
    if key:
        try:
            from groq import AsyncGroq
            from net_utils import groq_call
            client = AsyncGroq(api_key=key, timeout=20.0)
            resp = await asyncio.wait_for(
                groq_call(
                    client.chat.completions.create,
                    model=_MODEL,
                    messages=[{"role": "user", "content": _SPLIT_PROMPT % text}],
                    max_tokens=900,
                    temperature=0.0,
                ),
                timeout=25.0,
            )
            raw = resp.choices[0].message.content.strip().strip("`").strip()
            if raw.lower().startswith("json"):
                raw = raw[4:].strip()
            data = json.loads(raw)
            items = []
            for it in data:
                t = (it.get("type") or "note").lower()
                txt = (it.get("text") or "").strip()
                if txt and t in ("reminder", "todo", "note"):
                    items.append({"type": t, "text": txt})
            if items:
                return items
        except Exception as e:
            logger.warning("dump split/classify error: %r", e)
    # Фолбэк: построчно через классификатор catchall
    items = []
    try:
        from catchall_addon import _classify
        for line in (l.strip() for l in text.splitlines()):
            if not line:
                continue
            r = await _classify(line)
            items.append({"type": r.get("type", "note"), "text": r.get("text", line)})
    except Exception as e:
        logger.warning("dump fallback error: %r", e)
        items = [{"type": "note", "text": l.strip()} for l in text.splitlines() if l.strip()]
    return items


async def cmd_dump(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return
    raw = msg.text or ""
    if raw.lstrip().startswith("/dump"):
        body = re.sub(r"^/dump(@\w+)?\s*", "", raw, flags=re.S).strip()
    elif context.args:
        body = " ".join(context.args).strip()
    else:
        body = raw.strip()
    if not body and msg.reply_to_message and msg.reply_to_message.text:
        body = msg.reply_to_message.text.strip()
    if not body:
        await msg.reply_text(
            "🧹 Brain-dump. Скинь поток мыслей после команды, например:\n"
            "/dump купить молоко; позвонить в банк завтра в 11; идея для NP Runner — буст за серию монет"
        )
        return

    await msg.reply_text("🧹 Разбираю дамп…")
    items = await _split_and_classify(body)
    if not items:
        await msg.reply_text("Ничего не распознал — попробуй переформулировать.")
        return

    from catchall_addon import _save_as_note, _save_as_todo, _save_as_reminder
    counts = {"reminder": 0, "todo": 0, "note": 0}
    for it in items:
        t, txt = it["type"], it["text"]
        try:
            if t == "reminder":
                await _save_as_reminder(update, context, txt)
            elif t == "todo":
                await _save_as_todo(update, context, txt)
            else:
                await _save_as_note(update, context, txt)
            counts[t] += 1
        except Exception as e:
            logger.error("dump save error (%s): %r", t, e)
            try:
                await _save_as_note(update, context, txt)
                counts["note"] += 1
            except Exception:
                pass

    await msg.reply_text(
        f"✅ Готово: ⏰ {counts['reminder']} напом., 🗒 {counts['todo']} задач, 📝 {counts['note']} заметок."
    )
