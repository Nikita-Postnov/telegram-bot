"""Проверка приоритета inline-кнопок подписок относительно общего обработчика."""
from __future__ import annotations

from telegram import CallbackQuery, Update, User
from telegram.ext import CallbackQueryHandler

import subs_addon


class FakeApp:
    job_queue = None

    def __init__(self):
        self.handlers = {}

    def add_handler(self, handler, group=0):
        self.handlers.setdefault(group, []).append(handler)


def update_for(data: str) -> Update:
    return Update(
        update_id=1,
        callback_query=CallbackQuery(
            id="cb-1",
            from_user=User(id=123, first_name="Tester", is_bot=False),
            chat_instance="ci-1",
            data=data,
        ),
    )


def test_subscription_callbacks_win_over_generic_catchall(monkeypatch):
    monkeypatch.setattr(subs_addon.subs_core, "init_db", lambda: None)
    app = FakeApp()
    catchall = CallbackQueryHandler(lambda *_: None)
    app.add_handler(catchall, group=0)
    subs_addon.register(app)

    for action in (
        "paid", "cancel", "pause", "resume",
        "item", "del", "delok", "save", "drop", "list",
    ):
        data = f"subs:{action}:17" if action != "list" else "subs:list"
        update = update_for(data)
        matched = [
            (group, handler)
            for group, handlers in app.handlers.items()
            for handler in handlers
            if handler.check_update(update)
        ]
        assert min(group for group, _ in matched) == -4, data
        assert any(
            group == -4 and handler.callback is subs_addon.cb_subs
            for group, handler in matched
        ), data

    unrelated = update_for("dismiss:42")
    assert not any(
        h.check_update(unrelated) for h in app.handlers[-4]
    )
    assert catchall.check_update(unrelated)

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram import Chat, Message
from bot_callbacks import on_callback


def test_generic_handler_skips_subscription_callback():
    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=123, type="private"),
        text="Напоминание о подписке",
    )
    update = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb-2",
            from_user=User(id=123, first_name="Tester", is_bot=False),
            chat_instance="ci-2",
            message=message,
            data="subs:paid:17",
        ),
    )
    #НП: У общего обработчика здесь нет доступа к БД и Telegram API.
    #НП: Он обязан пропустить кнопку без обращения к контексту.
    asyncio.run(on_callback(update, None))


def test_paid_callback_calls_existing_subscription_logic(monkeypatch):
    calls = []
    charge_date = date(2026, 12, 17)

    monkeypatch.setattr(subs_addon, "is_allowed", lambda uid, _data: uid == 123)
    monkeypatch.setattr(subs_addon, "today_for", lambda uid: date(2026, 11, 17))
    monkeypatch.setattr(
        subs_addon,
        "db_get",
        lambda uid, sid: {"id": sid, "name": "Тест", "status": "active"},
    )
    monkeypatch.setattr(
        subs_addon,
        "mark_paid",
        lambda uid, sid, today: (calls.append((uid, sid, today)), charge_date)[1],
    )
    monkeypatch.setattr(subs_addon, "render_item", lambda s, today: "Подписка оплачена")
    monkeypatch.setattr(subs_addon, "_item_kb", lambda s: None)

    q = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        data="subs:paid:17",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(callback_query=q)
    context = SimpleNamespace(application=SimpleNamespace(bot_data={}), user_data={})

    asyncio.run(subs_addon.cb_subs(update, context))
    assert calls == [(123, 17, date(2026, 11, 17))]
    q.answer.assert_awaited_once()
    q.edit_message_text.assert_awaited_once()
