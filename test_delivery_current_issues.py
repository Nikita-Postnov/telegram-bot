import sqlite3
import time

import pytest
import _testkit as K


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def run(env, coro):
    return env.loop.run_until_complete(coro)


def insert_issue(env, uid, state="uncertain"):
    now = int(time.time())
    due = now - 120
    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        rid = conn.execute(
            "INSERT INTO reminders "
            "(chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts,source) "
            "VALUES (?,?,?,?,?,?,?)",
            (uid, uid, "Проверка", "once",
             due, now - 1000, "tg"),
        ).lastrowid

        conn.execute(
            "INSERT INTO reminder_delivery_attempts "
            "(reminder_id,scheduled_ts,state,created_ts) "
            "VALUES (?,?,?,?)",
            (rid, due, state, now - 100),
        )
    return rid, due, now


def test_real_counter_is_user_scoped(env):
    db = env.app.bot_data["db"]

    insert_issue(env, K.O)
    insert_issue(env, K.O, "sending")
    insert_issue(env, K.X)

    assert run(env, db.count_delivery_issues(K.O)) == 2
    assert run(env, db.count_delivery_issues(K.X)) == 1


def test_confirmed_recovery_preserves_original_issue(env):
    #НП: Подтверждение создаёт очередь, не изменяя исходный срок.
    db = env.app.bot_data["db"]
    rid, due, now = insert_issue(env, K.O)

    assert run(env, db.count_delivery_issues(K.O)) == 1

    assert run(
        env,
        db.request_delivery_recovery(K.O, rid, due, now),
    )

    assert not run(
        env,
        db.request_delivery_recovery(K.O, rid, due, now),
    )

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        reminder = conn.execute(
            "SELECT next_run_utc_ts FROM reminders WHERE id=?",
            (rid,),
        ).fetchone()
        issue = conn.execute(
            "SELECT state FROM reminder_delivery_attempts "
            "WHERE reminder_id=? AND scheduled_ts=?",
            (rid, due),
        ).fetchone()
        recovery = conn.execute(
            "SELECT state FROM reminder_delivery_recovery "
            "WHERE reminder_id=? AND scheduled_ts=?",
            (rid, due),
        ).fetchone()

    assert reminder == (due,)
    assert issue == ("uncertain",)
    assert recovery == ("pending",)

    assert run(
        env, db.count_pending_delivery_recoveries(K.O)
    ) == 1


def test_changed_schedule_is_not_current_issue(env):
    db = env.app.bot_data["db"]
    rid, due, now = insert_issue(env, K.O)

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        conn.execute(
            "UPDATE reminders SET next_run_utc_ts=? WHERE id=?",
            (now + 3600, rid),
        )

    assert run(env, db.count_delivery_issues(K.O)) == 0
    assert run(env, db.get_delivery_issues(K.O)) == []
