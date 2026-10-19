#НП: Общий механизм предварительного подтверждения напоминания.
from __future__ import annotations

import html
import secrets
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationHandlerStop

from config import UTC, is_allowed, now_utc_ts, wake_poller

DRAFT_KEY = "voice_reminder_draft"
EDIT_KEY = "voice_reminder_edit"
TTL = 600


def _keyboard(token):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "✅ Создать",
            callback_data=f"vrconfirm:create:{token}",
        )],
        [InlineKeyboardButton(
            "✏️ Изменить",
            callback_data=f"vrconfirm:edit:{token}",
        )],
        [InlineKeyboardButton(
            "❌ Отмена",
            callback_data=f"vrconfirm:cancel:{token}",
        )],
    ])


def _render(draft):
    tz = ZoneInfo(draft["tz"])
    dt = datetime.fromtimestamp(
        draft["fire_ts"], tz=UTC
    ).astimezone(tz)

    text = html.escape(draft["text"])
    date = dt.strftime("%d.%m.%Y")
    clock = dt.strftime("%H:%M")

    return (
        "📝 <b>Подтверди напоминание</b>\n\n"
        f"📌 {text}\n"
        f"📅 {date}\n"
        f"🕒 {clock}\n\n"
        "Напоминание будет создано после подтверждения."
    )


async def show_draft(
    update, context, *, text, fire_ts,
    chat_id, thread_id=None, tz="Europe/Moscow"
):
    #НП: Черновик не записывается в таблицу напоминаний.
    if not text or int(fire_ts) <= now_utc_ts():
        raise ValueError("Некорректный текст или время напоминания")

    token = secrets.token_hex(8)
    draft = {
        "token": token,
        "text": text.strip(),
        "fire_ts": int(fire_ts),
        "chat_id": int(chat_id),
        "thread_id": thread_id,
        "tz": str(tz),
        "created_at": now_utc_ts(),
    }

    context.user_data[DRAFT_KEY] = draft
    context.user_data.pop(EDIT_KEY, None)

    return await update.effective_message.reply_text(
        _render(draft),
        parse_mode="HTML",
        reply_markup=_keyboard(token),
    )


async def on_callback(update, context):
    q = update.callback_query
    if q is None:
        return

    parts = (q.data or "").split(":")
    if len(parts) != 3 or parts[0] != "vrconfirm":
        return

    await q.answer()

    user_id = q.from_user.id
    if not is_allowed(user_id, context.bot_data):
        return

    action, token = parts[1], parts[2]
    draft = context.user_data.get(DRAFT_KEY)

    if (
        not draft
        or draft.get("token") != token
        or now_utc_ts() - draft["created_at"] > TTL
        or q.message.chat.id != draft["chat_id"]
    ):
        #НП: Уже обработанную карточку оставляем без изменений.
        return

    if action == "cancel":
        context.user_data.pop(DRAFT_KEY, None)
        context.user_data.pop(EDIT_KEY, None)
        await q.edit_message_text("❌ Создание отменено.")
        return

    if action == "edit":
        context.user_data[EDIT_KEY] = token
        await q.edit_message_text(
            "✏️ Отправь исправленное напоминание целиком.\n"
            "Например: в субботу в 14:00 сделать тест"
        )
        return

    if action != "create":
        return

    if draft["fire_ts"] <= now_utc_ts():
        await q.edit_message_text(
            "⌛ Время напоминания уже прошло. Измени дату."
        )
        return

    #НП: Удаляем черновик до первого ожидания SQLite.
    context.user_data.pop(DRAFT_KEY, None)
    context.user_data.pop(EDIT_KEY, None)

    db = context.application.bot_data["db"]

    try:
        rid = await db.add_once(
            chat_id=draft["chat_id"],
            user_id=user_id,
            thread_id=draft["thread_id"],
            text=draft["text"],
            next_run_utc_ts=draft["fire_ts"],
            created_at_utc_ts=now_utc_ts(),
        )
    except Exception:
        #НП: При ошибке базы сохраняем возможность повторить.
        context.user_data[DRAFT_KEY] = draft
        raise

    try:
        await wake_poller(context.application)
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "Ошибка пробуждения планировщика"
        )

    tz = ZoneInfo(draft["tz"])
    dt = datetime.fromtimestamp(
        draft["fire_ts"], tz=UTC
    ).astimezone(tz)

    await q.edit_message_text(
        f"✅ Напоминание #{rid} создано!\n"
        f"📅 {dt:%d.%m.%Y %H:%M}\n"
        f"📌 {draft['text']}"
    )


async def on_edit_text(update, context):
    token = context.user_data.get(EDIT_KEY)
    if not token or update.message is None:
        return

    draft = context.user_data.get(DRAFT_KEY)
    if not draft or draft["token"] != token:
        context.user_data.pop(EDIT_KEY, None)
        return

    if update.effective_chat.id != draft["chat_id"]:
        return
    if now_utc_ts() - draft["created_at"] > TTL:
        context.user_data.pop(EDIT_KEY, None)
        context.user_data.pop(DRAFT_KEY, None)
        await update.message.reply_text(
            "⌛ Срок действия черновика истёк."
        )
        raise ApplicationHandlerStop
    text = (update.message.text or "").strip()
    if not text or text.startswith("/"):
        return

    from rem_handlers import _ai_parse_reminder

    try:
        tz = ZoneInfo(draft["tz"])
        dt, reminder_text = await _ai_parse_reminder(
            text, tz, ""
        )
        fire_ts = int(dt.astimezone(UTC).timestamp())

        if fire_ts <= now_utc_ts() or not reminder_text:
            await update.message.reply_text(
                "❌ Проверь дату и текст. Попробуй ещё раз."
            )
            raise ApplicationHandlerStop

        await show_draft(
            update, context,
            text=reminder_text,
            fire_ts=fire_ts,
            chat_id=draft["chat_id"],
            thread_id=draft["thread_id"],
            tz=draft["tz"],
        )

    except ApplicationHandlerStop:
        raise
    except Exception:
        await update.message.reply_text(
            "❌ Не удалось разобрать исправление. Попробуй ещё раз."
        )

    raise ApplicationHandlerStop


def setup(app):
    from telegram.ext import CallbackQueryHandler, MessageHandler, filters

    app.add_handler(
        CallbackQueryHandler(
            on_callback,
            pattern=r"^vrconfirm:",
        ),
        group=-5,
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            on_edit_text,
        ),
        group=-5,
    )
