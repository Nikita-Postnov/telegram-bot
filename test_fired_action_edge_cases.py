#НП: Проверяем атомарность и независимость срабатываний напоминаний.

import asyncio

from db import Db


def test_fired_action_edge_cases(tmp_path):
    async def scenario():
        db = Db(tmp_path / "edge.sqlite")
        await db.init()

        await db._update(
            "INSERT INTO reminders "
            "(id,chat_id,user_id,text,kind,next_run_utc_ts,created_at_utc_ts) "
            "VALUES(1,11,11,'Разовое','once',100,1)",
            (),
        )

        await db._update(
            "INSERT INTO rem_msgs(rem_id,chat_id,msg_id,ts) "
            "VALUES(1,11,101,100)",
            (),
        )

        assert await db.apply_fired_action(
            11, 11, 1, 101, "dismiss"
        ) is True

        assert await db.apply_fired_action(
            11, 11, 1, 101, "snooze", 9000
        ) is False

        row = await db.get_by_id(1)
        assert row.enabled == 0

        assert await db.apply_fired_action(
            11, 11, 1, 999, "snooze", 9000
        ) is False

        assert await db.apply_fired_action(
            11, 11, 999, 999, "dismiss"
        ) is False

        assert await db.apply_fired_action(
            12, 12, 1, 101, "snooze", 9000
        ) is False

        assert await db.bump_due_if_unchanged(
            1, 100, 200
        ) is False

        await db._update(
            "INSERT INTO rem_msgs(rem_id,chat_id,msg_id,ts) "
            "VALUES(1,11,102,200)",
            (),
        )

        assert await db.apply_fired_action(
            11, 11, 1, 102, "snooze", 10000
        ) is True

        assert (await db.get_by_id(1)).next_run_utc_ts == 10000

        assert await db.apply_fired_action(
            11, 11, 1, 101, "dismiss"
        ) is False

        await db.aclose()

    asyncio.run(scenario())
