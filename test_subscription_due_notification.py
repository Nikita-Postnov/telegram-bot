"""Датированные уведомления о подписках и защита от случайной оплаты будущего периода."""
from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import subs_addon as AD
import subs_core as S

TODAY = date(2026, 11, 17)
OWNER = 507121583


@pytest.fixture
def sub_db(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "subscriptions.sqlite")
    S.init_db()
    sid = S.db_add(OWNER, {
        "name": "Яндекс Плюс",
        "amount": 4400,
        "currency": "RUB",
        "period": "year",
        "anchor_day": 17,
        "anchor_month": 11,
        "next_charge": TODAY.isoformat(),
        "remind_before": 1,
    }, TODAY)
    return sid


def test_due_payment_advances_once(sub_db):
    nxt = S.mark_paid_for_due(OWNER, sub_db, TODAY, TODAY)
    assert nxt == date(2027, 11, 17)
    assert S.db_get(OWNER, sub_db)["next_charge"] == "2027-11-17"
    assert S.mark_paid_for_due(OWNER, sub_db, TODAY, TODAY) is None
    assert S.db_get(OWNER, sub_db)["next_charge"] == "2027-11-17"


def test_future_and_old_due_rejected(sub_db):
    assert S.mark_paid_for_due(OWNER, sub_db, TODAY, date(2026, 11, 16)) is None
    assert S.mark_paid_for_due(OWNER, sub_db, date(2025, 11, 17), TODAY) is None
    assert S.mark_paid_for_due(OWNER, sub_db, date(2027, 11, 17), TODAY) is None
    assert S.db_get(OWNER, sub_db)["next_charge"] == TODAY.isoformat()


def test_paused_and_other_user_rejected(sub_db):
    assert S.mark_paid_for_due(OWNER + 1, sub_db, TODAY, TODAY) is None
    assert S.db_update(OWNER, sub_db, status="paused") is True
    assert S.mark_paid_for_due(OWNER, sub_db, TODAY, TODAY) is None
    assert S.db_get(OWNER, sub_db)["next_charge"] == TODAY.isoformat()


def test_management_card_has_no_payment_button(sub_db):
    buttons = AD._item_kb(S.db_get(OWNER, sub_db)).inline_keyboard
    data = [b.callback_data for row in buttons for b in row]
    assert not any(d.startswith("subs:paid:") for d in data)
    assert any(d.startswith("subs:pause:") for d in data)


@pytest.mark.asyncio
async def test_tick_sends_one_dated_payment_message_and_pre_notice(monkeypatch, sub_db):
    current = S.db_get(OWNER, sub_db)
    earlier = dict(current, next_charge="2026-11-18")
    monkeypatch.setattr(AD, "collect_due", lambda: [
        (earlier, "pre", TODAY),
        (current, "day", TODAY),
    ])
    monkeypatch.setattr(AD, "_is_quiet", lambda uid: False)
    monkeypatch.setattr(AD, "_dest", lambda uid: (OWNER, None))
    updated = []
    monkeypatch.setattr(
        AD, "db_update", lambda uid, sid, **kwargs: updated.append(kwargs) or True,
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    await AD._tick(SimpleNamespace(bot=bot))
    assert bot.send_message.await_count == 2
    pre = bot.send_message.await_args_list[0].kwargs
    due = bot.send_message.await_args_list[1].kwargs
    assert pre["reply_markup"] is None
    buttons = due["reply_markup"].inline_keyboard
    assert buttons[0][0].callback_data == f"subs:paid:{sub_db}:20261117"
    assert updated == [
        {"remind_state": "pre:2026-11-18"},
        {"remind_state": "day:2026-11-17"},
    ]


def _callback(data):
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=OWNER),
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(application=SimpleNamespace(bot_data={}), user_data={})
    return query, update, context


@pytest.mark.asyncio
async def test_two_step_payment_confirmed_once(monkeypatch, sub_db):
    monkeypatch.setattr(AD, "is_allowed", lambda uid, _: uid == OWNER)
    monkeypatch.setattr(AD, "today_for", lambda uid: TODAY)
    query, update, context = _callback(f"subs:paid:{sub_db}:20261117")
    await AD.cb_subs(update, context)
    assert query.edit_message_reply_markup.await_count == 1
    assert S.db_get(OWNER, sub_db)["next_charge"] == "2026-11-17"

    query, update, context = _callback(f"subs:payconfirm:{sub_db}:20261117")
    await AD.cb_subs(update, context)
    assert query.edit_message_text.await_count == 1
    assert S.db_get(OWNER, sub_db)["next_charge"] == "2027-11-17"

    query, update, context = _callback(f"subs:payconfirm:{sub_db}:20261117")
    await AD.cb_subs(update, context)
    assert query.edit_message_text.await_count == 0
    assert S.db_get(OWNER, sub_db)["next_charge"] == "2027-11-17"


@pytest.mark.asyncio
async def test_legacy_and_future_buttons_do_nothing(monkeypatch, sub_db):
    monkeypatch.setattr(AD, "is_allowed", lambda uid, _: uid == OWNER)
    monkeypatch.setattr(AD, "today_for", lambda uid: TODAY)
    for suffix in (
        str(sub_db),
        f"{sub_db}:20271117",
        f"{sub_db}:20261116",
    ):
        q, update, ctx = _callback("subs:paid:" + suffix)
        await AD.cb_subs(update, ctx)
        q.answer.assert_awaited_once()
        q.edit_message_text.assert_not_awaited()
        q.edit_message_reply_markup.assert_not_awaited()
    assert S.db_get(OWNER, sub_db)["next_charge"] == "2026-11-17"


@pytest.mark.asyncio
async def test_payment_cancel_does_not_mark_paid(monkeypatch, sub_db):
    monkeypatch.setattr(AD, "is_allowed", lambda uid, _: uid == OWNER)
    monkeypatch.setattr(AD, "today_for", lambda uid: TODAY)
    q, update, ctx = _callback(f"subs:payback:{sub_db}:20261117")
    await AD.cb_subs(update, ctx)
    q.edit_message_reply_markup.assert_awaited_once()
    assert S.db_get(OWNER, sub_db)["next_charge"] == "2026-11-17"
