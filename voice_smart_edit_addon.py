"""
voice_smart_edit_addon.py — умное редактирование напоминаний через AI.

Команда: /smart_edit <описание изменения>

Принцип:
1. Получает фразу типа "перенеси барбершоп на 15:00" / "измени тренировку на завтра"
2. Собирает активные напоминания через db.list_all_by_user
3. Шлёт в Groq: "найди какое напоминание + что изменить"
4. AI возвращает {"id": N, "new_datetime": "...", "new_text": "..."}
5. Аддон патчит через db.update_next_or_disable + db.update_text_by_id_for_user
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import Update
from utils import safe_edit
from telegram.ext import CommandHandler, ContextTypes

log = logging.getLogger(__name__)

ADMIN_ID = 507121583
GROQ_KEY_PATH = Path("/root/telegram_bot/Data/groq_key.txt")
TZ = ZoneInfo("Europe/Moscow")

ENABLED_ACTIVE = 1


async def _groq_decide_edit(query: str, reminders: list[dict]) -> Optional[dict]:
    """Asks Groq to pick a reminder + describe the change."""
    try:
        api_key = GROQ_KEY_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not api_key:
        return None

    catalogue = "\n".join(
        f'#{r["id"]} ({r["when"]}): {r["text"][:200]}'
        for r in reminders
    )
    if not catalogue:
        return None

    now_local = datetime.now(tz=TZ).strftime("%Y-%m-%d %H:%M %A")

    system_prompt = (
        "Ты помощник по редактированию напоминаний. "
        "Получаешь каталог напоминаний и запрос на изменение. "
        "Найди ОДНО напоминание которое надо изменить (по смыслу, синонимы) "
        "и определи что именно изменить. "
        f"Текущее время: {now_local}. Часовой пояс: Europe/Moscow.\n\n"
        "Верни СТРОГО JSON: "
        '{"id": N, "new_datetime": "YYYY-MM-DD HH:MM" или null, "new_text": "..." или null}. '
        'Если не нашёл подходящего — верни {"none": "причина"}. '
        "Без markdown, без пояснений."
    )

    user_prompt = f"Каталог:\n{catalogue}\n\nЗапрос: «{query}»"

    body = {
        "model": "llama-3.3-70b-versatile",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.0,
        "max_tokens": 200,
        "response_format": {"type": "json_object"},
    }

    try:
        cmd = [
            "proxychains4", "-q", "curl", "-s",
            "-X", "POST",
            "https://api.groq.com/openai/v1/chat/completions",
            "-H", f"Authorization: Bearer {api_key}",
            "-H", "Content-Type: application/json",
            "-d", json.dumps(body, ensure_ascii=False),
            "--max-time", "20",
        ]
        proc = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, timeout=25
        )
        if proc.returncode != 0:
            return None
        resp = json.loads(proc.stdout.decode("utf-8"))
        content = resp["choices"][0]["message"]["content"]
        return json.loads(content)
    except Exception as e:
        log.warning("smart_edit groq error: %r", e)
        return None


async def cmd_smart_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/smart_edit <описание изменения>"""
    user = update.effective_user
    log.info("cmd_smart_edit | called | user=%r | args=%r", user.id if user else None, context.args)
    if user is None or user.id != ADMIN_ID:
        log.warning("cmd_smart_edit | blocked: user=%r != ADMIN_ID=%s", user.id if user else None, ADMIN_ID)
        return
    msg = update.effective_message
    if msg is None:
        return

    query = " ".join(context.args or []).strip()
    if not query:
        await msg.reply_text(
            "Использование: /smart_edit <описание>\n\n"
            "Примеры:\n"
            "  /smart_edit перенеси барбершоп на 15:00\n"
            "  /smart_edit измени тренировку на завтра\n"
            "  /smart_edit передвинь созвон с папой на час позже"
        )
        return

    status = await msg.reply_text(f"🔍 Думаю над «{query}»…")

    db = context.application.bot_data.get("db")
    if db is None:
        await safe_edit(status, "❌ База данных недоступна")
        return

    try:
        rows = await db.list_all_by_user(user.id)
    except Exception as e:
        await safe_edit(status, f"❌ Ошибка чтения БД: {e}")
        return

    items = []
    for r in rows:
        if not getattr(r, "enabled", 1):
            continue
        ts = getattr(r, "next_run_utc_ts", None)
        when = (
            datetime.fromtimestamp(ts, tz=TZ).strftime("%d.%m %H:%M")
            if ts else "?"
        )
        items.append({
            "id": r.id,
            "text": r.text,
            "when": when,
            "chat_id": r.chat_id,
        })

    if not items:
        await safe_edit(status, "Активных напоминаний нет.")
        return

    decision = await _groq_decide_edit(query, items)
    if decision is None or "none" in decision:
        reason = (
            decision.get("none") if isinstance(decision, dict) else
            "AI не определил что изменить"
        )
        await safe_edit(status, f"❌ {reason}")
        return

    rid = decision.get("id")
    target = next((x for x in items if x["id"] == rid), None)
    if target is None:
        await safe_edit(status, f"❌ Напоминание #{rid} не найдено")
        return

    new_dt_str = decision.get("new_datetime")
    new_text = decision.get("new_text")

    changes = []

    # Update text
    if new_text and new_text.strip() and new_text.strip() != target["text"]:
        try:
            ok = await db.update_text_by_id_for_user(
                target["chat_id"], user.id, rid, new_text.strip()
            )
            if ok:
                changes.append(f"📝 текст → «{new_text[:80]}»")
        except Exception as e:
            log.warning("smart_edit update_text error: %r", e)

    # Update datetime
    if new_dt_str:
        try:
            new_dt_local = datetime.strptime(
                new_dt_str.replace("T", " "), "%Y-%m-%d %H:%M"
            ).replace(tzinfo=TZ)
            new_ts = int(new_dt_local.astimezone(timezone.utc).timestamp())
            old_when = target.get("when", "?")
            await db.update_next_or_disable(rid, new_ts, ENABLED_ACTIVE)
            changes.append(f"🕐 {old_when} → {new_dt_local.strftime('%d.%m %H:%M')}")
        except Exception as e:
            log.warning("smart_edit update_dt error: %r", e)

    if not changes:
        await safe_edit(status, "⚠️ AI не указал что изменить")
        return

    try:
        from config import wake_poller
        await wake_poller(context.application)
    except Exception:
        pass

    summary = "\n".join(changes)
    await safe_edit(status, 
        f"✅ Изменено напоминание #{rid}\n«{target['text'][:80]}»\n\n{summary}"
    )


def register(app):
    app.add_handler(CommandHandler("smart_edit", cmd_smart_edit))
    log.info("voice_smart_edit_addon | registered: /smart_edit")
