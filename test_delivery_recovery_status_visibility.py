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


def test_registered_recovery_is_not_actionable(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    assert run(env, db.count_delivery_issues(K.O)) == 1

    assert run(
        env, db.request_delivery_recovery(K.O, rid, due, now)
    )

    assert run(env, db.count_delivery_issues(K.O)) == 0
    assert run(env, db.get_delivery_issues(K.O)) == []
    assert run(
        env, db.count_pending_delivery_recoveries(K.O)
    ) == 1

    assert not run(
        env, db.request_delivery_recovery(K.O, rid, due, now)
    )


def test_uncertain_recovery_remains_visible(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    assert run(
        env, db.request_delivery_recovery(K.O, rid, due, now)
    )

    path = env.sb.data / "reminders.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE reminder_delivery_recovery "
            "SET state='uncertain' "
            "WHERE reminder_id=? AND scheduled_ts=?",
            (rid, due),
        )

    assert run(env, db.count_delivery_issues(K.O)) == 0
    assert run(
        env, db.count_pending_delivery_recoveries(K.O)
    ) == 0
    assert run(
        env, db.count_uncertain_delivery_recoveries(K.O)
    ) == 1
    assert run(
        env, db.count_uncertain_delivery_recoveries(K.X)
    ) == 0
    assert not run(
        env, db.request_delivery_recovery(K.O, rid, due, now)
    )
