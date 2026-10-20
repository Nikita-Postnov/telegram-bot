import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import _testkit as K

from delivery_recovery_executor import process_delivery_recoveries
from test_delivery_recovery_queue import prepare


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def run(env, coro):
    return env.loop.run_until_complete(coro)


def create_request(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    assert run(
        env, db.request_delivery_recovery(K.O, rid, due, now)
    )

    rows = run(env, db.get_pending_delivery_recoveries())
    assert len(rows) == 1

    return rid, rows[0]["id"]


def state(env, recovery_id):
    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        return conn.execute(
            "SELECT state FROM reminder_delivery_recovery WHERE id=?",
            (recovery_id,),
        ).fetchone()[0]


def process(env, sender):
    db = env.app.bot_data["db"]
    app = SimpleNamespace(bot_data={"user_tz": {}})
    bot = SimpleNamespace(delete_message=AsyncMock())

    with patch(
        "delivery_recovery_executor.send_reminder_payload",
        new=sender,
    ):
        run(env, process_delivery_recoveries(app, db, bot))


def test_timeout_does_not_resend_after_restart(env):
    _, recovery_id = create_request(env)
    sender = AsyncMock(side_effect=TimeoutError("network"))

    process(env, sender)

    assert state(env, recovery_id) == "uncertain"
    assert sender.await_count == 1

    process(env, sender)

    assert sender.await_count == 1
    assert state(env, recovery_id) == "uncertain"


def test_orphan_sending_does_not_resend(env):
    db = env.app.bot_data["db"]
    _, recovery_id = create_request(env)

    assert run(env, db.claim_delivery_recovery(recovery_id))
    assert state(env, recovery_id) == "sending"

    sender = AsyncMock()

    process(env, sender)
    process(env, sender)

    sender.assert_not_awaited()
    assert state(env, recovery_id) == "sending"


def test_duplicate_request_after_timeout_is_blocked(env):
    db = env.app.bot_data["db"]
    rid, recovery_id = create_request(env)

    sender = AsyncMock(side_effect=TimeoutError("network"))
    process(env, sender)

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        due = conn.execute(
            "SELECT scheduled_ts FROM reminder_delivery_recovery WHERE id=?",
            (recovery_id,),
        ).fetchone()[0]

    assert not run(
        env, db.request_delivery_recovery(K.O, rid, due, due + 300)
    )

    assert state(env, recovery_id) == "uncertain"
    assert sender.await_count == 1
