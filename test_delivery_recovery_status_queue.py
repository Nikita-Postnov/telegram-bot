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


def test_pending_counter_is_user_scoped(env):
    db = env.app.bot_data["db"]

    rid1, due1, now1 = prepare(env, K.O)
    rid2, due2, now2 = prepare(env, K.X)

    assert run(
        env, db.request_delivery_recovery(
            K.O, rid1, due1, now1
        )
    )
    assert run(
        env, db.request_delivery_recovery(
            K.X, rid2, due2, now2
        )
    )

    assert run(
        env, db.count_pending_delivery_recoveries(K.O)
    ) == 1
    assert run(
        env, db.count_pending_delivery_recoveries(K.X)
    ) == 1


def test_claim_removes_request_from_pending_counter(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    assert run(
        env, db.request_delivery_recovery(
            K.O, rid, due, now
        )
    )

    pending = run(env, db.get_pending_delivery_recoveries())
    assert len(pending) == 1

    assert run(
        env, db.claim_delivery_recovery(pending[0]["id"])
    )

    assert run(
        env, db.count_pending_delivery_recoveries(K.O)
    ) == 0


def test_disabled_reminder_not_counted(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    assert run(
        env, db.request_delivery_recovery(
            K.O, rid, due, now
        )
    )

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        conn.execute(
            "UPDATE reminders SET enabled=0 WHERE id=?",
            (rid,),
        )

    assert run(
        env, db.count_pending_delivery_recoveries(K.O)
    ) == 0
