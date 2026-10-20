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


def add_issue(env, user_id, state):
    now = int(time.time())
    due = now - 60

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        rid = conn.execute(
            "INSERT INTO reminders "
            "(chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts,source) "
            "VALUES (?,?,?,?,?,?,?)",
            (user_id, user_id, "Частное напоминание",
             "once", due, now - 100, "tg"),
        ).lastrowid

        conn.execute(
            "INSERT INTO reminder_delivery_attempts "
            "(reminder_id,scheduled_ts,state,created_ts) "
            "VALUES (?,?,?,?)",
            (rid, due, state, now),
        )

    return rid


def test_users_see_only_their_issues(env):
    db = env.app.bot_data["db"]

    own = add_issue(env, K.O, "uncertain")
    other = add_issue(env, K.X, "sending")

    owner_rows = run(env, db.get_delivery_issues(K.O))
    guest_rows = run(env, db.get_delivery_issues(K.X))

    assert [row["reminder_id"] for row in owner_rows] == [own]
    assert [row["reminder_id"] for row in guest_rows] == [other]


def test_successful_deliveries_are_not_problems(env):
    db = env.app.bot_data["db"]

    add_issue(env, K.O, "sent")
    issue = add_issue(env, K.O, "uncertain")

    rows = run(env, db.get_delivery_issues(K.O))

    assert len(rows) == 1
    assert rows[0]["reminder_id"] == issue


def test_diagnostic_read_does_not_change_database(env):
    db = env.app.bot_data["db"]
    rid = add_issue(env, K.O, "sending")
    path = env.sb.data / "reminders.db"

    with sqlite3.connect(path) as conn:
        before = conn.execute(
            "SELECT * FROM reminder_delivery_attempts "
            "WHERE reminder_id=?", (rid,)
        ).fetchall()

    assert run(env, db.get_delivery_issues(K.O))
    assert run(env, db.get_delivery_issues(K.O))

    with sqlite3.connect(path) as conn:
        after = conn.execute(
            "SELECT * FROM reminder_delivery_attempts "
            "WHERE reminder_id=?", (rid,)
        ).fetchall()

    assert before == after
