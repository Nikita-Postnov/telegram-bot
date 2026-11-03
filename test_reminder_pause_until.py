"""Регрессия паузы напоминаний до даты и автоматического возобновления."""
import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from db import Db
from manage_handlers import parse_pause_deadline

TZ = ZoneInfo("Europe/Moscow")


def test_pause_deadline_absolute_and_relative():
    now = int(datetime(2026, 11, 3, 10, tzinfo=TZ).timestamp())
    assert parse_pause_deadline("05.11.2026 09:30", TZ, now) == int(
        datetime(2026, 11, 5, 9, 30, tzinfo=TZ).timestamp()
    )
    assert parse_pause_deadline("2026-11-05 09:30", TZ, now) == int(
        datetime(2026, 11, 5, 9, 30, tzinfo=TZ).timestamp()
    )
    assert parse_pause_deadline("через 2 часа", TZ, now) == now + 7200
    assert parse_pause_deadline("на 30 минут", TZ, now) == now + 1800
    assert parse_pause_deadline("на 3 дня", TZ, now) == now + 259200
    assert parse_pause_deadline("02.11.2026 10:00", TZ, now) is None
    assert parse_pause_deadline("31.02.2027 10:00", TZ, now) is None
    assert parse_pause_deadline("abc", TZ, now) is None


def test_persist_pause_expiry_and_owner_isolation(tmp_path):
    async def run():
        db = Db(tmp_path / "reminders.db")
        await db.init()
        now = int(datetime.now(tz=TZ).timestamp())
        due = now + 3600
        conn = db._conn
        conn.execute(
            "INSERT INTO reminders(chat_id,user_id,text,kind,next_run_utc_ts,enabled,created_at_utc_ts)"
            " VALUES(?,?,?,?,?,?,?)",
            (1001, 2001, "Проверить тест", "once", due, 1, now),
        )
        conn.commit()
        rid = conn.execute("SELECT id FROM reminders").fetchone()[0]
        assert not await db.pause_by_id_for_user(1001, 9999, rid, now + 100)
        assert not await db.pause_by_id_for_user(1001, 2001, rid, now - 10)
        assert await db.pause_by_id_for_user(1001, 2001, rid, now + 100)
        assert (await db.get_by_id(rid)).pause_until_utc_ts == now + 100
        assert await db.get_due_pause_expirations(now + 99) == []
        expired = await db.get_due_pause_expirations(now + 100)
        assert len(expired) == 1 and expired[0].id == rid
        assert await db.resume_expired_pause(rid, now + 100, due)
        assert not await db.resume_expired_pause(rid, now + 100, due)
        restored = await db.get_by_id(rid)
        assert restored.enabled == 1
        assert restored.pause_until_utc_ts is None
        assert restored.next_run_utc_ts == due
        db._conn.close()
    asyncio.run(run())


def test_manual_resume_clears_expiration(tmp_path):
    async def run():
        db = Db(tmp_path / "reminders.db")
        await db.init()
        now = int(datetime.now(tz=TZ).timestamp())
        db._conn.execute(
            "INSERT INTO reminders(chat_id,user_id,text,kind,next_run_utc_ts,enabled,created_at_utc_ts)"
            " VALUES(?,?,?,?,?,?,?)",
            (11, 22, "Дело", "once", now + 300, 1, now),
        )
        db._conn.commit()
        rid = db._conn.execute("SELECT id FROM reminders").fetchone()[0]
        assert await db.pause_by_id_for_user(11, 22, rid, now + 600)
        assert await db.resume_by_id_for_user(11, 22, rid, now + 300)
        assert (await db.get_by_id(rid)).pause_until_utc_ts is None
        assert await db.get_due_pause_expirations(now + 1000) == []
        db._conn.close()
    asyncio.run(run())
