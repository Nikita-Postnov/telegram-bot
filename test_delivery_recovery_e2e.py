import sqlite3
import time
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


def run(env, coroutine):
    return env.loop.run_until_complete(coroutine)


def state(env, rid):
    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        reminder = conn.execute(
            "SELECT enabled,next_run_utc_ts "
            "FROM reminders WHERE id=?",
            (rid,),
        ).fetchone()

        recovery = conn.execute(
            "SELECT state,telegram_message_id "
            "FROM reminder_delivery_recovery "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchone()

        messages = conn.execute(
            "SELECT COUNT(*) FROM rem_msgs WHERE rem_id=?",
            (rid,),
        ).fetchone()[0]

    return reminder, recovery, messages


@pytest.mark.parametrize("kind", ["once", "every"])
def test_complete_recovery_preserves_delivery_once(
    env, kind, monkeypatch
):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O, kind=kind)

    if kind == "every":
        with sqlite3.connect(
            env.sb.data / "reminders.db"
        ) as conn:
            conn.execute(
                "UPDATE reminders SET interval_seconds=? "
                "WHERE id=?",
                (3600, rid),
            )

    async def no_escalation(user_id):
        return 0

    monkeypatch.setattr(
        db, "get_escalate_every", no_escalation
    )

    assert run(
        env,
        db.request_delivery_recovery(K.O, rid, due, now),
    )

    bot = SimpleNamespace(
        delete_message=AsyncMock(),
    )

    app = SimpleNamespace(
        bot_data={"user_tz": {}},
    )

    with patch(
        "delivery_recovery_executor.send_reminder_payload",
        new_callable=AsyncMock,
    ) as sender:
        sender.return_value = SimpleNamespace(
            message_id=987654
        )

        run(
            env,
            process_delivery_recoveries(app, db, bot),
        )

        first = state(env, rid)

        assert first[1] == ("sent", 987654)
        assert first[2] == 1

        if kind == "once":
            assert first[0][0] == 0
        else:
            assert first[0][0] == 1
            assert first[0][1] > now + 300 * 86400

        run(
            env,
            process_delivery_recoveries(app, db, bot),
        )

        assert state(env, rid) == first
        sender.assert_awaited_once()

    assert run(env, db.count_delivery_issues(K.O)) == 0


def test_reconciliation_does_not_resend(env, monkeypatch):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    async def no_escalation(user_id):
        return 0

    monkeypatch.setattr(
        db, "get_escalate_every", no_escalation
    )

    assert run(
        env,
        db.request_delivery_recovery(K.O, rid, due, now),
    )

    pending = run(
        env,
        db.get_pending_delivery_recoveries(),
    )
    recovery_id = pending[0]["id"]

    assert run(
        env, db.claim_delivery_recovery(recovery_id)
    )

    assert run(
        env,
        db.record_sent_recovery(
            recovery_id, K.O, 987654, now
        ),
    )

    bot = SimpleNamespace(
        delete_message=AsyncMock(),
    )
    app = SimpleNamespace(
        bot_data={"user_tz": {}},
    )

    with patch(
        "delivery_recovery_executor.send_reminder_payload",
        new_callable=AsyncMock,
    ) as sender:
        run(
            env,
            process_delivery_recoveries(app, db, bot),
        )

        result = state(env, rid)

        assert result[0][0] == 0
        assert result[1] == ("sent", 987654)
        assert result[2] == 1

        run(
            env,
            process_delivery_recoveries(app, db, bot),
        )

        sender.assert_not_awaited()
        assert state(env, rid) == result
