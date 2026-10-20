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


def add_reminder(env, due):
    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        return conn.execute(
            "INSERT INTO reminders "
            "(chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts,source) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                K.O, K.O, "Проверка очереди",
                "once", due, due - 3600, "tg",
            ),
        ).lastrowid


def test_claimed_occurrence_is_hidden(env):
    db = env.app.bot_data["db"]
    now = int(time.time())
    due = now - 30
    rid = add_reminder(env, due)

    assert any(r.id == rid for r in run(env, db.get_due(now, 50)))
    assert run(env, db.begin_delivery_attempt(rid, due, now))
    assert not any(r.id == rid for r in run(env, db.get_due(now, 50)))


def test_changed_schedule_remains_eligible(env):
    db = env.app.bot_data["db"]
    now = int(time.time())
    due = now - 60
    rid = add_reminder(env, due)

    assert run(env, db.begin_delivery_attempt(rid, due, now))

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        conn.execute(
            "UPDATE reminders SET next_run_utc_ts=? WHERE id=?",
            (now - 20, rid),
        )

    assert any(r.id == rid for r in run(env, db.get_due(now, 50)))


def test_next_wake_ignores_claimed_occurrence(env):
    db = env.app.bot_data["db"]
    now = int(time.time())
    first = now - 30
    second = now + 300

    rid = add_reminder(env, first)
    add_reminder(env, second)

    assert run(env, db.get_next_enabled_run_utc_ts()) == first
    assert run(env, db.begin_delivery_attempt(rid, first, now))
    assert run(env, db.get_next_enabled_run_utc_ts()) == second
