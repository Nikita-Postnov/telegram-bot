import sqlite3

import pytest
from telegram.error import TimedOut

import bot_poller
from test_poller_delivery import (
    _add,
    _db,
    _one_cycle,
    _row,
    env,
)


def test_successful_delivery_is_recorded_atomically(env, monkeypatch):
    rid = _add(env, text="Проверка подтверждённой доставки")

    sent = _one_cycle(env, monkeypatch)
    assert sent

    with _db(env) as conn:
        attempts = conn.execute(
            "SELECT state, telegram_message_id "
            "FROM reminder_delivery_attempts "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchall()

        messages = conn.execute(
            "SELECT msg_id FROM rem_msgs WHERE rem_id=?",
            (rid,),
        ).fetchall()

    assert len(attempts) == 1
    assert attempts[0][0] == "sent"
    assert attempts[0][1] is not None
    assert messages == [(attempts[0][1],)]


def test_uncertain_delivery_preserves_schedule(env, monkeypatch):
    rid = _add(env, text="Неопределённая доставка")
    original = _row(env, rid)

    calls = []

    async def fail_send(*args, **kwargs):
        calls.append(1)
        raise TimedOut()

    monkeypatch.setattr(
        bot_poller, "_send_with_retry", fail_send
    )

    _one_cycle(env, monkeypatch)

    current = _row(env, rid)

    assert len(calls) == 1
    assert current["next_run_utc_ts"] == original["next_run_utc_ts"]
    assert current["enabled"] == original["enabled"]

    with _db(env) as conn:
        attempts = conn.execute(
            "SELECT state, error_type "
            "FROM reminder_delivery_attempts "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchall()

    assert attempts == [("uncertain", "TimedOut")]

    _one_cycle(env, monkeypatch)
    assert len(calls) == 1


def test_repeated_cycle_does_not_send_same_occurrence(env, monkeypatch):
    rid = _add(env, text="Проверка повторного запуска")

    _one_cycle(env, monkeypatch)

    with _db(env) as conn:
        before = conn.execute(
            "SELECT COUNT(*) FROM reminder_delivery_attempts "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchone()[0]

    _one_cycle(env, monkeypatch)

    with _db(env) as conn:
        after = conn.execute(
            "SELECT COUNT(*) FROM reminder_delivery_attempts "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchone()[0]

    assert before == after == 1
