#НП: Устаревшее срабатывание нельзя отправлять после переноса.

import asyncio

from db import Db


def test_due_check_rejects_changed_schedule(tmp_path):
    async def scenario():
        db = Db(tmp_path / "presend.sqlite")
        await db.init()

        await db._update(
            "INSERT INTO reminders "
            "(id,chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts) "
            "VALUES(1,11,11,'Тест','once',100,1)",
            (),
        )

        #НП: Планировщик запомнил первоначальное время.
        original_ts = 100

        assert await db.is_due_unchanged(
            1, original_ts
        ) is True

        #НП: Пользователь переносит напоминание.
        await db._update(
            "UPDATE reminders SET next_run_utc_ts=200 "
            "WHERE id=1",
            (),
        )

        assert await db.is_due_unchanged(
            1, original_ts
        ) is False

        assert await db.is_due_unchanged(
            1, 200
        ) is True

        #НП: После завершения отправка также запрещена.
        await db._update(
            "UPDATE reminders SET enabled=0 WHERE id=1",
            (),
        )

        assert await db.is_due_unchanged(
            1, 200
        ) is False

        await db.aclose()

    asyncio.run(scenario())
