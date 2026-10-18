#НП: Проверяем действия по идентификатору реально отправленного уведомления.

import sqlite3
import time

import _testkit as K
from test_poller_delivery import _add, _one_cycle, _row


def test_delivered_notification_accepts_only_its_message_id(tmp_path, monkeypatch):
    env = K.BotEnv(tmp_path)
    try:
        rid = _add(env, text="Проверка идентификатора")
        _one_cycle(env, monkeypatch)

        with sqlite3.connect(env.sb.data / "reminders.db") as conn:
            rows = conn.execute(
                "SELECT msg_id FROM rem_msgs WHERE rem_id=? AND chat_id=?",
                (rid, K.O),
            ).fetchall()

        assert len(rows) == 1
        mid = rows[0][0]

        #НП: Нажатие на настоящее сообщение переносит напоминание.
        update = K.callback_update(env.fb, K.O, f"snooze:{rid}:900")
        update.callback_query.message._unfreeze()
        update.callback_query.message.message_id = mid
        update.callback_query.message._freeze()

        errors, _ = env.run_update(update)
        assert not errors

        after = _row(env, rid)
        assert after["enabled"] == 1
        assert 800 < after["next_run_utc_ts"] - time.time() < 1000

        #НП: Повторное нажатие не изменяет расписание.
        update2 = K.callback_update(env.fb, K.O, f"snooze:{rid}:3600")
        update2.callback_query.message._unfreeze()
        update2.callback_query.message.message_id = mid
        update2.callback_query.message._freeze()

        errors, _ = env.run_update(update2)
        assert not errors
        assert _row(env, rid)["next_run_utc_ts"] == after["next_run_utc_ts"]
    finally:
        env.close()
