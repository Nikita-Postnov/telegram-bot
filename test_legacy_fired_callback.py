#НП: Старые незарегистрированные кнопки не изменяют расписание.

import asyncio
from db import Db


def test_legacy_unregistered_callback_is_safe(tmp_path):
    async def scenario():
        db = Db(tmp_path / "legacy.sqlite")
        await db.init()

        await db._update(
            "INSERT INTO reminders "
            "(id,chat_id,user_id,text,kind,"
            "next_run_utc_ts,created_at_utc_ts) "
            "VALUES(1,11,11,'Старое','once',100,1)",
            (),
        )

        #НП: У старого уведомления отсутствует запись rem_msgs.
        assert await db.apply_fired_action(
            11, 11, 1, 500, "snooze", 9000
        ) is False

        assert await db.apply_fired_action(
            11, 11, 1, 500, "dismiss"
        ) is False

        row = await db.get_by_id(1)
        assert row.next_run_utc_ts == 100
        assert row.enabled == 1

        await db.aclose()

    asyncio.run(scenario())
