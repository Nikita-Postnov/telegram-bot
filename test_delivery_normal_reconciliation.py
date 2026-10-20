import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import _testkit as K
from bot_poller import reconcile_normal_sent_deliveries
from test_delivery_recovery_queue import prepare


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def run(env, coroutine):
    return env.loop.run_until_complete(coroutine)


def setup_sent(env, kind):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(
        env, K.O, kind=kind, state="sent"
    )
    path = env.sb.data / "reminders.db"

    if kind == "every":
        with sqlite3.connect(path) as conn:
            conn.execute(
                "UPDATE reminders SET interval_seconds=3600 "
                "WHERE id=?",
                (rid,),
            )

    return rid, due, path


def read_schedule(path, rid):
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT enabled,next_run_utc_ts "
            "FROM reminders WHERE id=?",
            (rid,),
        ).fetchone()


@pytest.mark.parametrize("kind", ["once", "every"])
def test_sent_is_finalized_without_new_message(
    env, monkeypatch, kind
):
    db = env.app.bot_data["db"]
    rid, due, path = setup_sent(env, kind)

    async def no_escalation(user_id):
        return 0

    monkeypatch.setattr(
        db, "get_escalate_every", no_escalation
    )

    assert len(
        run(env, db.get_unfinished_sent_deliveries())
    ) == 1

    bot = SimpleNamespace(
        send_message=AsyncMock(),
        send_photo=AsyncMock(),
        send_document=AsyncMock(),
        send_video=AsyncMock(),
        delete_message=AsyncMock(),
    )
    app = SimpleNamespace(bot_data={"user_tz": {}})

    run(
        env,
        reconcile_normal_sent_deliveries(app, db, bot),
    )

    after = read_schedule(path, rid)

    if kind == "once":
        assert after[0] == 0
    else:
        assert after[0] == 1
        assert after[1] > due

    assert run(
        env, db.get_unfinished_sent_deliveries()
    ) == []

    run(
        env,
        reconcile_normal_sent_deliveries(app, db, bot),
    )
    assert read_schedule(path, rid) == after

    bot.send_message.assert_not_awaited()
    bot.send_photo.assert_not_awaited()
    bot.send_document.assert_not_awaited()
    bot.send_video.assert_not_awaited()


def test_changed_schedule_is_not_reconciled(env):
    db = env.app.bot_data["db"]
    rid, due, path = setup_sent(env, "once")

    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE reminders SET next_run_utc_ts=? "
            "WHERE id=?",
            (due + 3600, rid),
        )

    assert run(
        env, db.get_unfinished_sent_deliveries()
    ) == []

    before = read_schedule(path, rid)

    bot = SimpleNamespace(
        send_message=AsyncMock(),
        delete_message=AsyncMock(),
    )
    run(
        env,
        reconcile_normal_sent_deliveries(
            SimpleNamespace(bot_data={"user_tz": {}}),
            db, bot,
        ),
    )

    assert read_schedule(path, rid) == before
    bot.send_message.assert_not_awaited()


def test_disabled_reminder_is_not_reconciled(env):
    db = env.app.bot_data["db"]
    rid, due, path = setup_sent(env, "once")

    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE reminders SET enabled=0 WHERE id=?",
            (rid,),
        )

    assert run(
        env, db.get_unfinished_sent_deliveries()
    ) == []
