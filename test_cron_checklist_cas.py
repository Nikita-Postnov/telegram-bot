#НП: Защищаем чек-лист от записи по устаревшему состоянию.

import asyncio
import json

from db import Db


def test_cron_checklist_concurrent_update(tmp_path):
    async def scenario():
        db = Db(tmp_path / "cron.sqlite")
        await db.init()

        old = json.dumps([{"t": "Задача", "d": True}])
        changed = json.dumps([{"t": "Новая задача", "d": True}])
        reset = json.dumps([{"t": "Задача", "d": False}])

        await db._update(
            "INSERT INTO reminders "
            "(id,chat_id,user_id,text,kind,next_run_utc_ts,"
            "created_at_utc_ts,cron_expr,checklist) "
            "VALUES(1,11,11,'CRON','cron',100,1,'0 9 * * *',?)",
            (old,),
        )

        #НП: Имитируем редактирование пользователем.
        await db._update(
            "UPDATE reminders SET checklist=? WHERE id=1",
            (changed,),
        )

        assert await db.update_cron_due_and_checklist(
            1, 100, 200, old, reset
        ) is False

        row = await db.get_by_id(1)
        assert row.next_run_utc_ts == 100
        assert row.checklist == changed

        #НП: С актуальными данными обновление должно пройти.
        new_reset = json.dumps(
            [{"t": "Новая задача", "d": False}]
        )

        assert await db.update_cron_due_and_checklist(
            1, 100, 200, changed, new_reset
        ) is True

        row = await db.get_by_id(1)
        assert row.next_run_utc_ts == 200
        assert row.checklist == new_reset

        #НП: Старый цикл не может сбросить чек-лист повторно.
        assert await db.update_cron_due_and_checklist(
            1, 100, 300, changed, reset
        ) is False

        await db.aclose()

    asyncio.run(scenario())
