import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import _testkit as K
from delivery_recovery_executor import reconcile_sent_recovery
from test_delivery_recovery_queue import prepare


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def run(env, coro):
    return env.loop.run_until_complete(coro)


def sent_request(env):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O)

    assert run(
        env, db.request_delivery_recovery(K.O, rid, due, now)
    )

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        recovery_id = conn.execute(
            "SELECT id FROM reminder_delivery_recovery "
            "WHERE reminder_id=?",
            (rid,),
        ).fetchone()[0]

    assert run(env, db.claim_delivery_recovery(recovery_id))
    assert run(
        env, db.record_sent_recovery(
            recovery_id, K.O, 123456, now
        )
    )
    return rid, due, recovery_id


def test_sent_request_requires_schedule_completion(env):
    db = env.app.bot_data["db"]
    rid, due, _ = sent_request(env)

    rows = run(env, db.get_unfinished_sent_recoveries())

    assert len(rows) == 1
    assert rows[0]["reminder_id"] == rid
    assert rows[0]["scheduled_ts"] == due


def test_completed_schedule_disappears(env):
    db = env.app.bot_data["db"]
    rid, due, _ = sent_request(env)

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        conn.execute(
            "UPDATE reminders SET next_run_utc_ts=? WHERE id=?",
            (due + 600, rid),
        )

    assert run(env, db.get_unfinished_sent_recoveries()) == []


def test_reconciliation_never_sends_telegram(env):
    db = env.app.bot_data["db"]
    _, _, _ = sent_request(env)
    request = run(env, db.get_unfinished_sent_recoveries())[0]

    with patch(
        "delivery_recovery_executor.finalize_delivered_reminder",
        new_callable=AsyncMock,
    ) as finalizer:
        bot = SimpleNamespace(
            send_message=AsyncMock(),
            send_photo=AsyncMock(),
            send_document=AsyncMock(),
            send_video=AsyncMock(),
        )

        assert run(
            env, reconcile_sent_recovery(
                env.app, db, bot, request
            )
        )

        finalizer.assert_awaited_once()
        bot.send_message.assert_not_awaited()
        bot.send_photo.assert_not_awaited()
        bot.send_document.assert_not_awaited()
        bot.send_video.assert_not_awaited()


def test_changed_schedule_blocks_reconciliation(env):
    db = env.app.bot_data["db"]
    rid, due, _ = sent_request(env)
    request = run(env, db.get_unfinished_sent_recoveries())[0]

    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        conn.execute(
            "UPDATE reminders SET next_run_utc_ts=? WHERE id=?",
            (due + 3600, rid),
        )

    with patch(
        "delivery_recovery_executor.finalize_delivered_reminder",
        new_callable=AsyncMock,
    ) as finalizer:
        assert not run(
            env, reconcile_sent_recovery(
                env.app, db, object(), request
            )
        )
        finalizer.assert_not_awaited()
