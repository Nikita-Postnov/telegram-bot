#НП: Однократная обработка разрешённого восстановления доставки.
#НП: Метод не изменяет расписание и не запускается автоматически.

import logging

from config import now_utc_ts
from bot_poller import send_reminder_payload, finalize_delivered_reminder
from bot_render import fired_reminder_kb

_RECURRING = {
    "every", "weekdays", "weekly", "monthly",
    "yearly", "multi_weekly", "cron",
}


def _prepare_content(reminder):
    #НП: Сохраняем обычные кнопки и существующее содержимое.
    recurring = reminder.kind in _RECURRING
    keyboard = fired_reminder_kb(reminder.id, recurring)

    count = getattr(reminder, "escalate_count", 0) or 0
    prefix = f"⚠️ Повторно ({count}): " if count > 0 else ""
    text = prefix + reminder.text

    checklist = getattr(reminder, "checklist", None)
    if checklist:
        try:
            import json
            payload = json.loads(checklist)
            if isinstance(payload, dict) and payload.get("cl_ref"):
                import check_addon
                name = payload["cl_ref"]
                items = check_addon._get_items(reminder.user_id, name)
                text = prefix + "⏰ " + check_addon._format_text(
                    name, items
                )
                keyboard = check_addon._build_fired_kb(
                    reminder.id, items
                )
            else:
                import checklist_addon
                keyboard = checklist_addon._build_kb(
                    reminder.id, payload
                )
        except Exception:
            logging.exception(
                "recovery checklist rendering failed | id=%s",
                reminder.id,
            )

    thread = (
        reminder.thread_id
        if reminder.chat_id and reminder.chat_id < 0
        else None
    )
    return text, thread, keyboard


async def execute_recovery(db, bot, request, *, app=None):
    #НП: Перед захватом проверяем существование исходного напоминания.
    recovery_id = int(request["id"])
    reminder_id = int(request["reminder_id"])
    scheduled_ts = int(request["scheduled_ts"])

    reminder = await db.get_by_id(reminder_id)

    if (
        reminder is None
        or reminder.user_id != int(request["user_id"])
        or reminder.chat_id != int(request["chat_id"])
        or reminder.next_run_utc_ts != scheduled_ts
        or reminder.enabled != 1
    ):
        return False

    #НП: База повторно проверяет актуальность при атомарном захвате.
    if not await db.claim_delivery_recovery(recovery_id):
        return False

    sent = None
    delivery_saved = False

    try:
        text, thread, keyboard = _prepare_content(reminder)

        sent = await send_reminder_payload(
            bot, reminder, text, thread, keyboard
        )

        saved = await db.record_sent_recovery(
            recovery_id,
            reminder.chat_id,
            sent.message_id,
            now_utc_ts(),
        )

        if not saved:
            raise RuntimeError(
                "Recovery delivery confirmation was not recorded"
            )

        delivery_saved = True

        #НП: После подтверждения Telegram применяем штатное расписание.
        #НП: Результат доставки уже зафиксирован, второй отправки не будет.
        if app is not None:
            await finalize_delivered_reminder(
                app, db, bot, reminder, now_utc_ts()
            )

        return True

    except Exception as exc:
        logging.exception(
            "recovery send failed | recovery=%s reminder=%s",
            recovery_id,
            reminder_id,
        )
        #НП: Если sent уже сохранён, проблема только в расписании.
        #НП: Повторно менять статус доставки не требуется.
        if delivery_saved:
            return False

        try:
            await db.mark_uncertain_recovery(
                recovery_id,
                now_utc_ts(),
                type(exc).__name__,
                telegram_message_id=getattr(
                    sent, "message_id", None
                ),
            )
        except Exception:
            #НП: Если SQLite недоступна, состояние sending
            #НП: остаётся заблокированным от автоматического повтора.
            logging.exception(
                "recovery journal update failed | recovery=%s",
                recovery_id,
            )

        return False


async def reconcile_sent_recovery(app, db, bot, request):
    #НП: После перезапуска завершаем расписание без отправки в Telegram.
    #НП: Выполняем только для уже подтверждённого состояния sent.
    reminder = await db.get_by_id(int(request["reminder_id"]))

    if (
        reminder is None
        or reminder.user_id != int(request["user_id"])
        or reminder.chat_id != int(request["chat_id"])
        or reminder.enabled != 1
        or reminder.next_run_utc_ts != int(request["scheduled_ts"])
    ):
        return False

    await finalize_delivered_reminder(
        app, db, bot, reminder, now_utc_ts()
    )
    return True


async def process_delivery_recoveries(app, db, bot):
    #НП: Сначала завершаем расписание уже отправленных уведомлений.
    #НП: Эти записи никогда повторно не отправляем в Telegram.
    completed = await db.get_unfinished_sent_recoveries(limit=20)
    supervisor = getattr(app, "bot_data", {}).get("poller_supervisor")
    for request in completed:
        if supervisor is not None:
            supervisor.mark("recovery_reconcile")
        try:
            await reconcile_sent_recovery(app, db, bot, request)
        except Exception:
            logging.exception(
                "recovery reconciliation failed | id=%s",
                request["id"],
            )

    #НП: Только явно подтверждённые запросы допускаем к отправке.
    #НП: Атомарный захват исключает конкурентный повтор.
    pending = await db.get_pending_delivery_recoveries(limit=20)
    for request in pending:
        if supervisor is not None:
            supervisor.mark("recovery_send")
        try:
            await execute_recovery(
                db, bot, request, app=app
            )
        except Exception:
            logging.exception(
                "recovery processing failed | id=%s",
                request["id"],
            )
