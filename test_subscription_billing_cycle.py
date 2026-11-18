"""Подписки: отдельные уведомления на каждый период и безопасная отметка оплаты."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import subs_addon as A
import subs_core as S

USER = 507121583
TODAY = date(2026, 11, 17)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "subscriptions.db")
    S.init_db()
    yield


def add_subscription():
    return S.db_add(
        USER,
        {
            "name": "Яндекс Плюс",
            "amount": 4400,
            "currency": "RUB",
            "period": "year",
            "anchor_day": 17,
            "anchor_month": 11,
            "remind_before": 1,
        },
        TODAY,
    )


def test_management_card_has_no_early_payment_button(isolated):
    s = S.db_get(USER, add_subscription())
    callbacks = [
        button.callback_data
        for row in A._item_kb(s).inline_keyboard
        for button in row
    ]
    assert not any(code.startswith("subs:paid:") for code in callbacks)
    assert any(code.startswith("subs:pause:") for code in callbacks)


def test_payment_rejects_future_period_and_old_date(isolated):
    sid = add_subscription()
    assert S.mark_paid_for_due(USER, sid, TODAY, TODAY - timedelta(days=1)) is None
    assert S.mark_paid_for_due(USER, sid, TODAY + timedelta(days=1), TODAY) is None
    assert S.db_get(USER, sid)["next_charge"] == TODAY.isoformat()


def test_payment_is_atomic_and_cannot_be_repeated(isolated):
    sid = add_subscription()
    expected_next = date(2027, 11, 17)
    assert S.mark_paid_for_due(USER, sid, TODAY, TODAY) == expected_next
    assert S.db_get(USER, sid)["next_charge"] == expected_next.isoformat()
    assert S.mark_paid_for_due(USER, sid, TODAY, TODAY) is None
    assert S.db_get(USER, sid)["next_charge"] == expected_next.isoformat()


def test_payment_cannot_change_another_users_subscription(isolated):
    sid = add_subscription()
    assert S.mark_paid_for_due(USER + 1, sid, TODAY, TODAY) is None
    assert S.db_get(USER, sid)["next_charge"] == TODAY.isoformat()


@pytest.mark.asyncio
async def test_pre_reminder_is_information_only(monkeypatch):
    coming = TODAY + timedelta(days=1)
    s = dict(id=7, uid=USER, name="Тест", amount=4400, currency="RUB",
             next_charge=coming.isoformat())
    monkeypatch.setattr(A, "collect_due", lambda: [(s, "pre", TODAY)])
    monkeypatch.setattr(A, "_is_quiet", lambda uid: False)
    monkeypatch.setattr(A, "db_update", lambda *args, **kwargs: True)
    bot = SimpleNamespace(send_message=AsyncMock())

    await A._tick(SimpleNamespace(bot=bot))

    bot.send_message.assert_awaited_once()
    args, kwargs = bot.send_message.await_args
    assert kwargs["reply_markup"] is None
    assert "отдельное сообщение" in args[1]


@pytest.mark.asyncio
async def test_due_day_reminder_has_period_bound_payment(monkeypatch):
    s = dict(id=7, uid=USER, name="Тест", amount=4400, currency="RUB",
             next_charge=TODAY.isoformat())
    monkeypatch.setattr(A, "collect_due", lambda: [(s, "day", TODAY)])
    monkeypatch.setattr(A, "_is_quiet", lambda uid: False)
    monkeypatch.setattr(A, "db_update", lambda *args, **kwargs: True)
    bot = SimpleNamespace(send_message=AsyncMock())

    await A._tick(SimpleNamespace(bot=bot))

    bot.send_message.assert_awaited_once()
    args, kwargs = bot.send_message.await_args
    callbacks = [
        button.callback_data
        for row in kwargs["reply_markup"].inline_keyboard
        for button in row
    ]
    assert callbacks == ["subs:paid:7:20261117"]


def make_callback(data: str):
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=USER),
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={}),
        user_data={},
    )
    return SimpleNamespace(callback_query=query), context, query


@pytest.mark.asyncio
async def test_paid_button_requires_second_confirmation(isolated, monkeypatch):
    sid = add_subscription()
    monkeypatch.setattr(A, "is_allowed", lambda uid, bot_data: True)
    monkeypatch.setattr(A, "today_for", lambda uid: TODAY)
    upd, ctx, query = make_callback(f"subs:paid:{sid}:20261117")

    await A.cb_subs(upd, ctx)

    assert S.db_get(USER, sid)["next_charge"] == TODAY.isoformat()
    query.edit_message_reply_markup.assert_awaited_once()
    buttons = query.edit_message_reply_markup.await_args.kwargs["reply_markup"]
    assert any(
        b.callback_data == f"subs:payconfirm:{sid}:20261117"
        for row in buttons.inline_keyboard for b in row
    )


@pytest.mark.asyncio
async def test_confirm_advances_exactly_once(isolated, monkeypatch):
    sid = add_subscription()
    monkeypatch.setattr(A, "is_allowed", lambda uid, bot_data: True)
    monkeypatch.setattr(A, "today_for", lambda uid: TODAY)
    upd, ctx, query = make_callback(f"subs:payconfirm:{sid}:20261117")

    await A.cb_subs(upd, ctx)
    assert S.db_get(USER, sid)["next_charge"] == "2027-11-17"
    query.edit_message_text.assert_awaited_once()

    upd2, ctx2, query2 = make_callback(f"subs:payconfirm:{sid}:20261117")
    await A.cb_subs(upd2, ctx2)
    assert S.db_get(USER, sid)["next_charge"] == "2027-11-17"
    query2.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_button_does_not_skip_year(isolated, monkeypatch):
    sid = add_subscription()
    monkeypatch.setattr(A, "is_allowed", lambda uid, bot_data: True)
    monkeypatch.setattr(A, "today_for", lambda uid: TODAY)
    upd, ctx, query = make_callback(f"subs:paid:{sid}")

    await A.cb_subs(upd, ctx)

    assert S.db_get(USER, sid)["next_charge"] == TODAY.isoformat()
    query.edit_message_text.assert_not_awaited()
    assert query.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
async def test_dated_future_button_refused(isolated, monkeypatch):
    sid = add_subscription()
    monkeypatch.setattr(A, "is_allowed", lambda uid, bot_data: True)
    monkeypatch.setattr(A, "today_for", lambda uid: TODAY)
    upd, ctx, query = make_callback(f"subs:paid:{sid}:20271117")

    await A.cb_subs(upd, ctx)

    assert S.db_get(USER, sid)["next_charge"] == TODAY.isoformat()
    query.edit_message_reply_markup.assert_not_awaited()
