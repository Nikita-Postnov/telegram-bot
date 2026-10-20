import sqlite3

import pytest
import _testkit as K
from test_delivery_recovery_queue import prepare


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def run(env, coroutine):
    return env.loop.run_until_complete(coroutine)


def create_request(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)
    assert run(
        env,
        db.request_delivery_recovery(K.O, rid, due, now),
    )
    return rid, due


def test_pending_request_is_visible(env):
    db = env.app.bot_data["db"]
    rid, due = create_request(env)

    rows = run(env, db.get_pending_delivery_recoveries())

    assert len(rows) == 1
    assert rows[0]["reminder_id"] == rid
    assert rows[0]["scheduled_ts"] == due
    assert rows[0]["user_id"] == K.O


def test_claimed_request_disappears(env):
    db = env.app.bot_data["db"]
    create_request(env)

    rows = run(env, db.get_pending_delivery_recoveries())
    assert run(
        env, db.claim_delivery_recovery(rows[0]["id"])
    )

    assert run(
        env, db.get_pending_delivery_recoveries()
    ) == []


@pytest.mark.parametrize("change", ["disable", "reschedule"])
def test_changed_reminder_is_excluded(env, change):
    db = env.app.bot_data["db"]
    rid, _ = create_request(env)

    with sqlite3.connect(
        env.sb.data / "reminders.db"
    ) as conn:
        if change == "disable":
            conn.execute(
                "UPDATE reminders SET enabled=0 WHERE id=?",
                (rid,),
            )
        else:
            conn.execute(
                "UPDATE reminders "
                "SET next_run_utc_ts=next_run_utc_ts+3600 "
                "WHERE id=?",
                (rid,),
            )

    assert run(
        env, db.get_pending_delivery_recoveries()
    ) == []


def test_queue_limit_validation(env):
    db = env.app.bot_data["db"]

    with pytest.raises(ValueError):
        run(env, db.get_pending_delivery_recoveries(0))

    with pytest.raises(ValueError):
        run(env, db.get_pending_delivery_recoveries(101))
