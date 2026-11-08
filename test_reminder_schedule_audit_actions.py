"""НП: Источник и пользователь Telegram сохраняются рядом с изменением срока."""
import asyncio
import sqlite3

from db import Db


def test_telegram_done_and_snooze_are_audited_atomically(tmp_path):
    async def scenario():
        path = tmp_path / "reminders.sqlite"
        db = Db(path)
        await db.init()
        await db._update(
            "INSERT INTO reminders "
            "(id,chat_id,user_id,text,kind,weekday_time_hhmm,"
            "next_run_utc_ts,created_at_utc_ts) "
            "VALUES(24,11,11,'Тест','weekly','6|16:00',1000,1)", ()
        )
        with sqlite3.connect(path) as conn:
            conn.executescript(
                "CREATE TABLE reminder_schedule_audit_context ("
                "reminder_id INTEGER PRIMARY KEY, action TEXT, source TEXT, "
                "actor_user_id INTEGER);"
                "CREATE TABLE audit_test (rid INTEGER, action TEXT, source TEXT, "
                "actor_user_id INTEGER, prev INTEGER, next INTEGER);"
                "CREATE TRIGGER audit_test_trigger AFTER UPDATE OF next_run_utc_ts "
                "ON reminders BEGIN "
                "INSERT INTO audit_test SELECT NEW.id, action, source, actor_user_id, "
                "OLD.next_run_utc_ts, NEW.next_run_utc_ts "
                "FROM reminder_schedule_audit_context WHERE reminder_id=NEW.id; END;"
            )
        await db._update(
            "INSERT INTO rem_msgs(rem_id,chat_id,msg_id,ts) VALUES(24,11,100,1000)", ()
        )
        assert await db.apply_fired_action(11, 11, 24, 100, "dismiss", 2000)
        with sqlite3.connect(path) as conn:
            assert conn.execute(
                "SELECT action,source,actor_user_id,prev,next FROM audit_test"
            ).fetchall() == [("done", "telegram_bot", 11, 1000, 2000)]
            assert conn.execute(
                "SELECT count(*) FROM reminder_schedule_audit_context"
            ).fetchone()[0] == 0
        assert not await db.apply_fired_action(11, 11, 24, 100, "dismiss", 3000)
        await db._update(
            "INSERT INTO rem_msgs(rem_id,chat_id,msg_id,ts) VALUES(24,11,101,2000)", ()
        )
        assert await db.apply_fired_action(11, 11, 24, 101, "snooze", 2500)
        with sqlite3.connect(path) as conn:
            assert conn.execute(
                "SELECT action,source,actor_user_id,prev,next "
                "FROM audit_test ORDER BY rowid"
            ).fetchall() == [
                ("done", "telegram_bot", 11, 1000, 2000),
                ("snooze", "telegram_bot", 11, 2000, 2500),
            ]
            assert conn.execute(
                "SELECT count(*) FROM reminder_schedule_audit_context"
            ).fetchone()[0] == 0
        await db.aclose()
    asyncio.run(scenario())
