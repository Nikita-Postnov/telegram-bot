import asyncio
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

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        recovery_id = conn.execute(
            "SELECT id FROM reminder_delivery_recovery "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchone()[0]

    return rid, recovery_id


def recovery_state(env, recovery_id):
    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        return conn.execute(
            "SELECT state FROM reminder_delivery_recovery "
            "WHERE id=?",
            (recovery_id,),
        ).fetchone()[0]


def test_claim_is_single_use(env):
    db = env.app.bot_data["db"]
    _, recovery_id = create_request(env)

    assert run(env, db.claim_delivery_recovery(recovery_id))
    assert not run(env, db.claim_delivery_recovery(recovery_id))
    assert recovery_state(env, recovery_id) == "sending"


def test_parallel_claim_has_one_winner(env):
    db = env.app.bot_data["db"]
    _, recovery_id = create_request(env)

    async def parallel():
        return await asyncio.gather(*[
            db.claim_delivery_recovery(recovery_id)
            for _ in range(10)
        ])

    results = run(env, parallel())
    assert results.count(True) == 1
    assert results.count(False) == 9


def test_schedule_change_blocks_claim(env):
    db = env.app.bot_data["db"]
    rid, recovery_id = create_request(env)

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        conn.execute(
            "UPDATE reminders "
            "SET next_run_utc_ts=next_run_utc_ts+3600 "
            "WHERE id=?",
            (rid,),
        )

    assert not run(env, db.claim_delivery_recovery(recovery_id))
    assert recovery_state(env, recovery_id) == "pending"


def test_disabled_reminder_blocks_claim(env):
    db = env.app.bot_data["db"]
    rid, recovery_id = create_request(env)

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        conn.execute(
            "UPDATE reminders SET enabled=0 WHERE id=?",
            (rid,),
        )

    assert not run(env, db.claim_delivery_recovery(recovery_id))
    assert recovery_state(env, recovery_id) == "pending"
