import sqlite3
import time
from types import SimpleNamespace

import pytest
from telegram.error import TimedOut

import bot_poller
from test_poller_delivery import (
    _add, _db, _one_cycle, _row, env,
)


def test_vk_continues_after_telegram_failure(env, monkeypatch):
    rid = _add(
        env,
        text="Независимая доставка",
        vk_peer_id=778899,
    )
    original = _row(env, rid)
    vk_calls = []

    async def fail_send(*args, **kwargs):
        raise TimedOut()

    def fake_vk(text, peer_id, reminder_id):
        vk_calls.append((text, peer_id, reminder_id))
        return True

    monkeypatch.setattr(bot_poller, "_send_with_retry", fail_send)
    monkeypatch.setattr(
        bot_poller, "send_vk_message_sync", fake_vk
    )

    _one_cycle(env, monkeypatch)

    assert len(vk_calls) == 1
    assert vk_calls[0][1:] == (778899, rid)
    assert _row(env, rid)["next_run_utc_ts"] == original["next_run_utc_ts"]
    assert _row(env, rid)["enabled"] == original["enabled"]


def test_sqlite_confirmation_failure_preserves_message_id(env, monkeypatch):
    rid = _add(env, text="Подтверждённая отправка")
    db = env.app.bot_data["db"]
    original = _row(env, rid)

    async def fail_record(*args, **kwargs):
        raise sqlite3.OperationalError("simulated write failure")

    monkeypatch.setattr(db, "record_sent_delivery", fail_record)

    sent = _one_cycle(env, monkeypatch)
    messages = [
        item for name, item in sent
        if name == "send_message"
        and item.get("text") == "Подтверждённая отправка"
    ]
    assert len(messages) == 1

    with _db(env) as conn:
        attempts = conn.execute(
            "SELECT state, telegram_message_id, error_type "
            "FROM reminder_delivery_attempts "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchall()

        rem_count = conn.execute(
            "SELECT COUNT(*) FROM rem_msgs WHERE rem_id=?",
            (rid,),
        ).fetchone()[0]

    assert len(attempts) == 1
    assert attempts[0][0] == "uncertain"
    assert attempts[0][1] is not None
    assert attempts[0][2] == "OperationalError"
    assert rem_count == 0
    assert _row(env, rid)["next_run_utc_ts"] == original["next_run_utc_ts"]


def test_interrupted_sending_is_not_reclaimed(env, monkeypatch):
    db = env.app.bot_data["db"]
    now = int(time.time())
    rid = _add(env, text="Аварийное завершение", due=-30)
    scheduled = _row(env, rid)["next_run_utc_ts"]

    assert env.loop.run_until_complete(
        db.begin_delivery_attempt(rid, scheduled, now)
    )

    with _db(env) as conn:
        state = conn.execute(
            "SELECT state FROM reminder_delivery_attempts "
            "WHERE reminder_id=? AND scheduled_ts=?",
            (rid, scheduled),
        ).fetchone()

    assert state == ("sending",)

    sent = _one_cycle(env, monkeypatch)
    assert not any(
        item.get("text") == "Аварийное завершение"
        for name, item in sent
        if name == "send_message"
    )

    assert not env.loop.run_until_complete(
        db.begin_delivery_attempt(rid, scheduled, now)
    )
