import sqlite3

import pytest

import _testkit as K


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def connect(env):
    return sqlite3.connect(env.sb.data / "reminders.db")


def test_delivery_journal_created_without_replacing_existing_tables(env):
    with connect(env) as conn:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

    assert "reminder_delivery_attempts" in names
    assert "reminders" in names
    assert "user_settings" in names
    assert "rem_msgs" in names
    assert "fired_action_claims" in names


def test_delivery_journal_preserves_existing_records(env):
    with connect(env) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_settings "
            "(user_id, timezone) VALUES (?, ?)",
            (987654, "Europe/Moscow"),
        )
        conn.execute(
            "INSERT INTO reminders "
            "(chat_id, user_id, text, kind, next_run_utc_ts, "
            "created_at_utc_ts, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (987654, 987654, "Существующее напоминание",
             "once", 1900000000, 1800000000, "tg"),
        )

        before = conn.execute(
            "SELECT text, next_run_utc_ts FROM reminders "
            "WHERE user_id=?",
            (987654,),
        ).fetchall()

        schema = conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name='reminder_delivery_attempts'"
        ).fetchone()[0]

        assert schema.startswith("CREATE TABLE ")

        #НП: Повторное создание таблицы не должно удалять записи.
        repeat_sql = schema.replace(
            "CREATE TABLE ",
            "CREATE TABLE IF NOT EXISTS ",
            1,
        )
        conn.execute(repeat_sql)

        after = conn.execute(
            "SELECT text, next_run_utc_ts FROM reminders "
            "WHERE user_id=?",
            (987654,),
        ).fetchall()

        timezone = conn.execute(
            "SELECT timezone FROM user_settings WHERE user_id=?",
            (987654,),
        ).fetchone()[0]

    assert before == after
    assert timezone == "Europe/Moscow"


def test_delivery_journal_records_uncertain_state(env):
    with connect(env) as conn:
        conn.execute(
            "INSERT INTO reminder_delivery_attempts "
            "(reminder_id, scheduled_ts, state, created_ts, error_type) "
            "VALUES (?, ?, ?, ?, ?)",
            (123, 1900000000, "uncertain", 1800000000, "TimedOut"),
        )

        row = conn.execute(
            "SELECT reminder_id, scheduled_ts, state, error_type "
            "FROM reminder_delivery_attempts"
        ).fetchone()

    assert row == (123, 1900000000, "uncertain", "TimedOut")


def test_same_reminder_occurrence_has_one_attempt(env):
    with connect(env) as conn:
        values = (123, 1900000000, "sending", 1800000000)

        for _ in range(3):
            conn.execute(
                "INSERT OR IGNORE INTO reminder_delivery_attempts "
                "(reminder_id, scheduled_ts, state, created_ts) "
                "VALUES (?, ?, ?, ?)",
                values,
            )

        count = conn.execute(
            "SELECT COUNT(*) FROM reminder_delivery_attempts "
            "WHERE reminder_id=? AND scheduled_ts=?",
            (123, 1900000000),
        ).fetchone()[0]

        assert count == 1


def test_delivery_attempt_survives_reconnection(env):
    with connect(env) as conn:
        conn.execute(
            "INSERT INTO reminder_delivery_attempts "
            "(reminder_id, scheduled_ts, state, created_ts) "
            "VALUES (?, ?, ?, ?)",
            (456, 1900000100, "uncertain", 1800000100),
        )

    with connect(env) as conn:
        row = conn.execute(
            "SELECT state FROM reminder_delivery_attempts "
            "WHERE reminder_id=? AND scheduled_ts=?",
            (456, 1900000100),
        ).fetchone()

    assert row == ("uncertain",)
