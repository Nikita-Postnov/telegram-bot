#НП: Просмотр проблем доставки в личном чате пользователя.
#НП: Повторная отправка будет подключена после проверки расписаний.

from datetime import datetime, timezone
from config import _user_tz

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler


def status_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "🔎 Проверить доставку",
            callback_data="dlv:open",
        )]
    ])


def _private_owner(update):
    query = update.callback_query
    user = update.effective_user
    if query is None or user is None or query.message is None:
        return False
    chat = query.message.chat
    return (
        chat.type == "private"
        and int(chat.id) == int(user.id)
        and int(query.from_user.id) == int(user.id)
    )


def _date(ts):
    return datetime.fromtimestamp(
        int(ts), tz=timezone.utc
    ).strftime("%d.%m.%Y %H:%M UTC")


async def on_callback(update, context):
    query = update.callback_query
    if query is None:
        return

    if not _private_owner(update):
        await query.answer(
            "Доступно только в личном чате владельца.",
            show_alert=True,
        )
        return

    data = query.data or ""
    db = context.application.bot_data["db"]
    user_id = int(update.effective_user.id)

    if data in ("dlv:open", "dlv:back"):
        issues = await db.get_delivery_issues(user_id, limit=10)
        total = await db.count_delivery_issues(user_id)

        if not issues:
            await query.edit_message_text(
                "✅ Актуальных проблем доставки нет."
            )
            await query.answer()
            return

        buttons = [
            [InlineKeyboardButton(
                f"Напоминание #{item['reminder_id']}",
                callback_data=(
                    f"dlv:item:{item['reminder_id']}:"
                    f"{item['scheduled_ts']}"
                ),
            )]
            for item in issues
        ]

        await query.edit_message_text(
            "⚠️ Проблемы доставки\n\n"
            f"Всего: {total}\n"
            "Выбери напоминание для просмотра.\n\n"
            "Повтор возможен только после подтверждения риска дубликата.",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        await query.answer()
        return

    parts = data.split(":")
    if (
        len(parts) == 5 and parts[0] == "dlv"
        and parts[1] == "skipconfirm"
        and all(p.isascii() and p.isdigit() and len(p) <= 12 for p in parts[2:])
    ):
        rid, due, expected = map(int, parts[2:])
        tz = _user_tz(context.application.bot_data, user_id)
        changed = await db.continue_uncertain_calendar_schedule(
            user_id, rid, due, tz, expected_next=expected,
        )
        if changed is None:
            await query.answer("Расписание изменилось или действие недоступно. Открой список заново.", show_alert=True)
            return
        from config import wake_poller
        try:
            await wake_poller(context.application)
        except Exception:
            import logging
            logging.exception("delivery skip wake failed")
        await query.edit_message_text(
            f"✅ Расписание #{rid} продолжено.\n"
            f"Следующее срабатывание: {_date(changed)}\n"
            "Старое уведомление не отправлялось повторно. "
            "Результат исходной доставки остаётся неизвестным и сохранён в журнале."
        )
        await query.answer()
        return

    if (
        len(parts) != 4
        or parts[0] != "dlv"
        or parts[1] not in ("item", "warn", "confirm", "skipwarn")
        or not parts[2].isdigit()
        or not parts[3].isdigit()
    ):
        await query.answer("Некорректное действие.")
        return

    reminder_id = int(parts[2])
    scheduled_ts = int(parts[3])

    if parts[1] == "confirm":
        #НП: Повторное подтверждение обрабатывает сама база.
        #НП: Исходная проблема уже может быть скрыта из списка.
        from config import now_utc_ts
        accepted = await db.request_delivery_recovery(
            user_id, reminder_id, scheduled_ts, now_utc_ts()
        )
        if accepted:
            from config import wake_poller
            try:
                await wake_poller(context.application)
            except Exception:
                import logging
                logging.exception("delivery recovery wake failed")
            text = (
                "✅ Запрос на повтор зарегистрирован.\\n\\n"
                "Исходное расписание сохранено. "
                "Повторная отправка будет выполняться "
                "обработчиком очереди восстановления."
            )
        else:
            text = (
                "ℹ️ Запрос уже зарегистрирован "
                "или напоминание изменилось. "
                "Дополнительная попытка не создана."
            )
        await query.edit_message_text(text)
        await query.answer()
        return

    issues = await db.get_delivery_issues(
        user_id, limit=100
    )
    item = next(
        (
            row for row in issues
            if row["reminder_id"] == reminder_id
            and row["scheduled_ts"] == scheduled_ts
        ),
        None,
    )

    if item is None:
        await query.answer(
            "Эта доставка больше не требует проверки.",
            show_alert=True,
        )
        return

    if parts[1] == "skipwarn":
        tz = _user_tz(context.application.bot_data, user_id)
        next_ts = await db.continue_uncertain_calendar_schedule(
            user_id, reminder_id, scheduled_ts, tz
        )
        if next_ts is None:
            await query.answer("Для этой доставки продолжение расписания недоступно.", show_alert=True)
            return
        local = datetime.fromtimestamp(next_ts, tz).strftime("%d.%m.%Y %H:%M %Z")
        await query.edit_message_text(
            f"Продолжить расписание #{reminder_id} без повторной отправки?\n\n"
            f"Следующее срабатывание: {local}\n"
            "Все прошедшие срабатывания пропускаются. "
            "Исходная неопределённая доставка останется в журнале.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Продолжить расписание", callback_data=(
                    f"dlv:skipconfirm:{reminder_id}:{scheduled_ts}:{next_ts}"
                ))],
                [InlineKeyboardButton("Отмена", callback_data="dlv:back")],
            ]),
        )
        await query.answer()
        return

    if parts[1] == "warn":
        await query.edit_message_text(
            f"⚠️ Повтор напоминания #{reminder_id}\\n\\n"
            "Telegram мог уже доставить первое сообщение. "
            "Подтверждение может привести к дубликату.\\n\\n"
            "Повтор будет зарегистрирован один раз. "
            "Изменять расписание напоминания не будем.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "✅ Подтвердить риск дубликата",
                    callback_data=(
                        f"dlv:confirm:{reminder_id}:{scheduled_ts}"
                    ),
                )],
                [InlineKeyboardButton(
                    "❌ Отмена",
                    callback_data="dlv:back",
                )],
            ]),
        )
        await query.answer()
        return

    state_names = {
        "sending": "Отправка не завершена",
        "uncertain": "Результат отправки неизвестен",
        "failed": "Ошибка отправки",
    }

    text = (
        f"⏰ Напоминание #{reminder_id}\n\n"
        f"Срабатывание: {_date(scheduled_ts)}\n"
        f"Состояние: {state_names[item['state']]}\n\n"
        "Telegram мог получить исходное сообщение, "
        "даже если подтверждение не было сохранено.\n\n"
        "Повторная отправка станет доступна после "
        "проверки безопасности расписания."
    )

    skip_buttons = []
    # Show a continuation choice only when a valid next occurrence exists.
    if item["state"] == "uncertain":
        tz = _user_tz(context.application.bot_data, user_id)
        next_ts = await db.continue_uncertain_calendar_schedule(
            user_id, reminder_id, scheduled_ts, tz,
        )
        if next_ts is not None:
            skip_buttons.append([InlineKeyboardButton(
                "Продолжить расписание без повтора",
                callback_data=f"dlv:skipwarn:{reminder_id}:{scheduled_ts}",
            )])

    await query.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "⚠️ Запросить повтор",
                callback_data=(
                    f"dlv:warn:{reminder_id}:{scheduled_ts}"
                ),
            )],
            *skip_buttons,
            [InlineKeyboardButton(
                "◀️ К списку",
                callback_data="dlv:back",
            )],
        ]),
    )
    await query.answer()


def setup(app):
    app.add_handler(
        CallbackQueryHandler(
            on_callback,
            pattern=r"^dlv:",
        ),
        group=-5,
    )
