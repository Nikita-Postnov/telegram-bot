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


def run(env, awaitable):
    return env.loop.run_until_complete(awaitable)


def test_atomic_registration_and_completion(env):
    db = env.app.bot_data["db"]
    now = int(time.time())
    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        rid = conn.execute(
            "INSERT INTO reminders "
            "(chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts,source) "
            "VALUES (?,?,?,?,?,?,?)",
            (K.O, K.O, "Проверка", "once", now-10, now-100, "tg"),
        ).lastrowid

    due = now - 10
    assert run(env, db.begin_delivery_attempt(rid, due, now))
    assert not run(env, db.begin_delivery_attempt(rid, due, now))
    assert run(env, db.finish_delivery_attempt(
        rid, due, "sent", now, telegram_message_id=123
    ))
    assert not run(env, db.finish_delivery_attempt(
        rid, due, "sent", now, telegram_message_id=456
    ))

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        rows = conn.execute(
            "SELECT state,telegram_message_id "
            "FROM reminder_delivery_attempts WHERE reminder_id=?",
            (rid,),
        ).fetchall()

    assert rows == [("sent", 123)]


def test_parallel_registration_allows_only_one(env):
    db = env.app.bot_data["db"]
    now = int(time.time())
    due = now - 10

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        rid = conn.execute(
            "INSERT INTO reminders "
            "(chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts,source) "
            "VALUES (?,?,?,?,?,?,?)",
            (K.O, K.O, "Параллельная проверка",
             "once", due, now-100, "tg"),
        ).lastrowid

    async def concurrent():
        return await asyncio.gather(*[
            db.begin_delivery_attempt(rid, due, now)
            for _ in range(10)
        ])

    results = run(env, concurrent())
    assert results.count(True) == 1
    assert results.count(False) == 9


def test_old_schedule_cannot_be_claimed(env):
    db = env.app.bot_data["db"]
    now = int(time.time())

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        rid = conn.execute(
            "INSERT INTO reminders "
            "(chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts,source) "
            "VALUES (?,?,?,?,?,?,?)",
            (K.O, K.O, "Изменённое расписание",
             "once", now+3600, now-100, "tg"),
        ).lastrowid

    assert not run(
        env, db.begin_delivery_attempt(rid, now-10, now)
    )


def test_uncertain_survives_reconnection(env):
    db = env.app.bot_data["db"]
    now = int(time.time())
    due = now - 10

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        rid = conn.execute(
            "INSERT INTO reminders "
            "(chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts,source) "
            "VALUES (?,?,?,?,?,?,?)",
            (K.O, K.O, "Неопределённая доставка",
             "once", due, now-100, "tg"),
        ).lastrowid

    assert run(env, db.begin_delivery_attempt(rid, due, now))
    assert run(env, db.finish_delivery_attempt(
        rid, due, "uncertain", now, error_type="TimedOut"
    ))

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        row = conn.execute(
            "SELECT state,error_type FROM reminder_delivery_attempts "
            "WHERE reminder_id=? AND scheduled_ts=?",
            (rid, due),
        ).fetchone()

    assert row == ("uncertain", "TimedOut")
    assert not run(env, db.begin_delivery_attempt(rid, due, now))
