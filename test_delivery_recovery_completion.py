import sqlite3

import pytest
import _testkit as K
from test_delivery_recovery_queue import prepare


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def run(env, coro):
    return env.loop.run_until_complete(coro)


def claimed(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)
    assert run(
        env, db.request_delivery_recovery(K.O, rid, due, now)
    )
    path = env.sb.data / "reminders.db"
    with sqlite3.connect(path) as conn:
        recovery_id = conn.execute(
            "SELECT id FROM reminder_delivery_recovery "
            "WHERE reminder_id=?", (rid,),
        ).fetchone()[0]
    assert run(env, db.claim_delivery_recovery(recovery_id))
    return db, path, rid, due, now, recovery_id


def state(path, recovery_id):
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT state,telegram_message_id,error_type "
            "FROM reminder_delivery_recovery WHERE id=?",
            (recovery_id,),
        ).fetchone()


def test_success_is_recorded_once(env):
    db, path, rid, due, now, recovery_id = claimed(env)

    assert run(env, db.record_sent_recovery(
        recovery_id, K.O, 987654, now
    ))
    assert not run(env, db.record_sent_recovery(
        recovery_id, K.O, 987654, now
    ))
    assert state(path, recovery_id) == ("sent", 987654, None)

    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM rem_msgs "
            "WHERE rem_id=? AND msg_id=?",
            (rid, 987654),
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT next_run_utc_ts FROM reminders WHERE id=?",
            (rid,),
        ).fetchone()[0] == due


def test_uncertain_cannot_be_claimed_again(env):
    db, path, rid, due, now, recovery_id = claimed(env)

    assert run(env, db.mark_uncertain_recovery(
        recovery_id, now, "TimedOut"
    ))
    assert not run(env, db.claim_delivery_recovery(recovery_id))
    assert not run(env, db.mark_uncertain_recovery(
        recovery_id, now, "TimedOut"
    ))
    assert state(path, recovery_id) == (
        "uncertain", None, "TimedOut"
    )


def test_unclaimed_request_cannot_be_completed(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)
    assert run(
        env, db.request_delivery_recovery(K.O, rid, due, now)
    )
    path = env.sb.data / "reminders.db"
    with sqlite3.connect(path) as conn:
        recovery_id = conn.execute(
            "SELECT id FROM reminder_delivery_recovery "
            "WHERE reminder_id=?", (rid,),
        ).fetchone()[0]

    assert not run(env, db.record_sent_recovery(
        recovery_id, K.O, 999, now
    ))
    assert not run(env, db.mark_uncertain_recovery(
        recovery_id, now, "TimedOut"
    ))
    assert state(path, recovery_id) == (
        "pending", None, None
    )


def test_sqlite_failure_rolls_back_success(env, monkeypatch):
    db, path, rid, due, now, recovery_id = claimed(env)

    original = db._conn
    class RejectInsert:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, *args):
            if "INSERT INTO rem_msgs" in sql:
                raise sqlite3.OperationalError("simulated failure")
            return self.connection.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.connection, name)

    monkeypatch.setattr(db, "_conn", RejectInsert(original))

    with pytest.raises(sqlite3.OperationalError):
        run(env, db.record_sent_recovery(
            recovery_id, K.O, 987654, now
        ))

    assert state(path, recovery_id) == (
        "sending", None, None
    )
    assert run(env, db.mark_uncertain_recovery(
        recovery_id, now, "DatabaseError",
        telegram_message_id=987654
    ))
    assert state(path, recovery_id) == (
        "uncertain", 987654, "DatabaseError"
    )
