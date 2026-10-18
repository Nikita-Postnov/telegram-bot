"""НП: Проверки одноразовых действий в SQLite на временной базе."""
import asyncio

from db import Db


def test_fired_snooze_is_atomic_and_old_buttons_stay_stale(tmp_path):
    async def scenario():
        db = Db(tmp_path / 'reminders.sqlite')
        await db.init()
        await db._update(
            "INSERT INTO reminders(id,chat_id,user_id,text,kind,next_run_utc_ts,created_at_utc_ts) "
            "VALUES(1,11,11,'Тест','once',100,1)", ())
        for mid in (101, 102):
            await db._update('INSERT INTO rem_msgs(rem_id,chat_id,msg_id,ts) VALUES(1,11,?,100)', (mid,))
        a, b = await asyncio.gather(
            db.apply_fired_action(11, 11, 1, 101, 'snooze', 2000),
            db.apply_fired_action(11, 11, 1, 102, 'snooze', 3000))
        assert sorted((a, b)) == [False, True]
        row = await db.get_by_id(1)
        assert row.next_run_utc_ts in (2000, 3000)
        await db._update('DELETE FROM rem_msgs WHERE rem_id=1', ())
        assert await db.apply_fired_action(11, 11, 1, 101, 'snooze', 4000) is False
        assert await db.apply_fired_action(11, 11, 1, 102, 'dismiss') is False
        #НП: Новое срабатывание принимается без сброса отметок предыдущего цикла.
        await db._update('INSERT INTO rem_msgs(rem_id,chat_id,msg_id,ts) VALUES(1,11,103,200)', ())
        assert await db.apply_fired_action(11,11,1,103,'dismiss') is True
        assert (await db.get_by_id(1)).enabled == 0
        assert await db.apply_fired_action(11, 11, 1, 101, 'snooze', 6000) is False
        assert await db.apply_fired_action(11, 11, 1, 999, 'snooze', 6000) is False
        assert await db.apply_fired_action(12,12,1,103,'snooze',5000) is False
        #НП: Незарегистрированное сообщение не может менять расписание.
        assert await db.apply_fired_action(11, 11, 1, 9999, 'snooze', 7000) is False
        assert (await db.get_by_id(1)).enabled == 0
        await db.aclose()
    asyncio.run(scenario())
