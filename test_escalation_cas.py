#НП: Проверяем, что устаревший цикл не сбрасывает эскалацию.

import asyncio

from db import Db


def test_stale_escalation_reset_is_rejected(tmp_path):
    async def scenario():
        db = Db(tmp_path / "cas.sqlite")
        await db.init()

        await db._update(
            "INSERT INTO reminders "
            "(id,chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts,escalate_count) "
            "VALUES(1,11,11,'Тест','once',100,1,3)",
            (),
        )

        assert await db.reset_escalation_if_due_unchanged(
            1, 100
        ) is True

        await db._update(
            "UPDATE reminders SET "
            "next_run_utc_ts=200,escalate_count=4 WHERE id=1",
            (),
        )

        assert await db.reset_escalation_if_due_unchanged(
            1, 100
        ) is False

        row = await db.get_by_id(1)
        assert row.next_run_utc_ts == 200
        assert row.escalate_count == 4

        assert await db.bump_due_if_unchanged(
            1, 100, 300
        ) is False

        row = await db.get_by_id(1)
        assert row.next_run_utc_ts == 200
        assert row.escalate_count == 4

        await db.aclose()

    asyncio.run(scenario())
