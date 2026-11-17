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
