import asyncio
import sqlite3
import time

import pytest

import _testkit as K


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def run(env, coroutine):
    return env.loop.run_until_complete(coroutine)


def prepare(env, user_id, kind="once", state="uncertain"):
    now = int(time.time())
    due = now - 120
    path = env.sb.data / "reminders.db"

    with sqlite3.connect(path) as conn:
        rid = conn.execute(
            "INSERT INTO reminders "
            "(chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts,source) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                user_id, user_id, "Важное напоминание",
                kind, due, now - 1000, "tg",
            ),
        ).lastrowid

        conn.execute(
            "INSERT INTO reminder_delivery_attempts "
            "(reminder_id,scheduled_ts,state,created_ts) "
            "VALUES (?,?,?,?)",
            (rid, due, state, now - 100),
        )

    return rid, due, now


def read_reminder(env, rid):
    with sqlite3.connect(
        env.sb.data / "reminders.db"
    ) as conn:
        return conn.execute(
            "SELECT user_id,text,kind,next_run_utc_ts "
            "FROM reminders WHERE id=?",
            (rid,),
        ).fetchone()


def read_recovery(env, rid):
    with sqlite3.connect(
        env.sb.data / "reminders.db"
    ) as conn:
        return conn.execute(
            "SELECT state,scheduled_ts,user_id "
            "FROM reminder_delivery_recovery "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchall()


@pytest.mark.parametrize("kind", ["once", "every"])
def test_request_preserves_original_schedule(env, kind):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O, kind=kind)

    before = read_reminder(env, rid)

    assert run(
        env,
        db.request_delivery_recovery(K.O, rid, due, now),
    )

    assert read_reminder(env, rid) == before
    assert read_recovery(env, rid) == [
        ("pending", due, K.O)
    ]


def test_foreign_user_cannot_request(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    assert not run(
        env,
        db.request_delivery_recovery(K.X, rid, due, now),
    )
    assert read_recovery(env, rid) == []


def test_repeated_confirmation_is_idempotent(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    async def parallel():
        return await asyncio.gather(*[
            db.request_delivery_recovery(K.O, rid, due, now)
            for _ in range(10)
        ])

    results = run(env, parallel())

    assert results.count(True) == 1
    assert results.count(False) == 9
    assert len(read_recovery(env, rid)) == 1


def test_sent_attempt_cannot_be_retried(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(
        env, K.O, state="sent"
    )

    assert not run(
        env,
        db.request_delivery_recovery(K.O, rid, due, now),
    )
    assert read_recovery(env, rid) == []


def test_changed_schedule_cannot_be_retried(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    with sqlite3.connect(
        env.sb.data / "reminders.db"
    ) as conn:
        conn.execute(
            "UPDATE reminders SET next_run_utc_ts=? WHERE id=?",
            (now + 3600, rid),
        )

    assert not run(
        env,
        db.request_delivery_recovery(K.O, rid, due, now),
    )
    assert read_recovery(env, rid) == []


def test_original_attempt_remains_unchanged(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    path = env.sb.data / "reminders.db"

    with sqlite3.connect(path) as conn:
        before = conn.execute(
            "SELECT * FROM reminder_delivery_attempts "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchall()

    assert run(
        env,
        db.request_delivery_recovery(K.O, rid, due, now),
    )

    with sqlite3.connect(path) as conn:
        after = conn.execute(
            "SELECT * FROM reminder_delivery_attempts "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchall()

    assert before == after
