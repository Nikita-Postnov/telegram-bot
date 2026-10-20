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


@pytest.mark.parametrize(
    "kind,spec,cron",
    [
        ("weekdays", "09:00", None),
        ("weekly", "1|09:00", None),
        ("monthly", "15|09:00", None),
        ("yearly", "10-20|09:00", None),
        ("multi_weekly", "1,3,5|09:00", None),
        ("cron", None, "0 9 * * *"),
    ],
)
def test_calendar_recovery_preserves_schedule(
    env, monkeypatch, kind, spec, cron
):
    db = env.app.bot_data["db"]
    rid, due, now = prepare(env, K.O, kind=kind)
    path = env.sb.data / "reminders.db"

    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE reminders "
            "SET weekday_time_hhmm=?, cron_expr=? "
            "WHERE id=?",
            (spec, cron, rid),
        )

    async def no_escalation(user_id):
        return 0

    monkeypatch.setattr(db, "get_escalate_every", no_escalation)

    assert run(
        env,
        db.request_delivery_recovery(K.O, rid, due, now),
    )

    app = SimpleNamespace(bot_data={"user_tz": {}})
    bot = SimpleNamespace(delete_message=AsyncMock())

    with patch(
        "delivery_recovery_executor.send_reminder_payload",
        new_callable=AsyncMock,
    ) as sender:
        sender.return_value = SimpleNamespace(message_id=987654)

        run(env, process_delivery_recoveries(app, db, bot))

        with sqlite3.connect(path) as conn:
            row = conn.execute(
                "SELECT enabled,next_run_utc_ts "
                "FROM reminders WHERE id=?",
                (rid,),
            ).fetchone()
            recovery = conn.execute(
                "SELECT state FROM reminder_delivery_recovery "
                "WHERE reminder_id=?",
                (rid,),
            ).fetchone()

        assert recovery == ("sent",)
        assert row[0] == 1
        assert row[1] > due, (
            f"Расписание {kind} не обновилось"
        )

        run(env, process_delivery_recoveries(app, db, bot))
        sender.assert_awaited_once()
