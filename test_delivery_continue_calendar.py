"""Owner-confirmed continuation of a calendar reminder after uncertain delivery."""
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import _testkit as K
import db as db_module
from test_delivery_recovery_queue import prepare, run
from test_delivery_recovery_callback import invoke

TZ = ZoneInfo("Europe/Moscow")
NOW = int(datetime(2026, 11, 27, 17, 51, tzinfo=TZ).timestamp())
DUE = int(datetime(2026, 11, 26, 16, 42, tzinfo=TZ).timestamp())
NEXT = int(datetime(2026, 11, 30, 16, 42, tzinfo=TZ).timestamp())


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = K.BotEnv(tmp_path)
    monkeypatch.setattr(db_module, "now_utc_ts", lambda: NOW)
    yield e
    e.close()


def make(env, kind="multi_weekly", spec="0,1,2,3|16:42", state="uncertain"):
    rid, old_due, _ = prepare(env, K.O, kind=kind, state=state)
    with sqlite3.connect(env.sb.data / "reminders.db") as conn:
        conn.execute("UPDATE reminders SET next_run_utc_ts=?, weekday_time_hhmm=?, escalate_count=2 WHERE id=?", (DUE, spec, rid))
        conn.execute("UPDATE reminder_delivery_attempts SET scheduled_ts=?, created_ts=?, completed_ts=?, error_type='TimedOut' WHERE reminder_id=? AND scheduled_ts=?",
                     (DUE, DUE, DUE+33, rid, old_due))
    return rid


def preview(env, rid, uid=K.O):
    return run(env, env.app.bot_data["db"].continue_uncertain_calendar_schedule(uid, rid, DUE, TZ))


def apply(env, rid, expected=NEXT, uid=K.O):
    return run(env, env.app.bot_data["db"].continue_uncertain_calendar_schedule(uid, rid, DUE, TZ, expected_next=expected))


def snapshot(env, rid):
    with sqlite3.connect(env.sb.data / "reminders.db") as c:
        return (c.execute("SELECT * FROM reminders WHERE id=?", (rid,)).fetchone(),
                c.execute("SELECT * FROM reminder_delivery_attempts WHERE reminder_id=?", (rid,)).fetchall(),
                c.execute("SELECT * FROM reminder_delivery_recovery WHERE reminder_id=?", (rid,)).fetchall())


def test_preview_is_read_only_and_next_is_monday(env):
    rid = make(env)
    before = snapshot(env, rid)
    assert preview(env, rid) == NEXT
    assert snapshot(env, rid) == before


def test_confirm_preserves_uncertain_journal_and_clears_only_active_issue(env):
    rid = make(env)
    before = snapshot(env, rid)
    db = env.app.bot_data["db"]
    assert apply(env, rid) == NEXT
    with sqlite3.connect(env.sb.data / "reminders.db") as c:
        assert c.execute("SELECT enabled,next_run_utc_ts,weekday_time_hhmm,escalate_count FROM reminders WHERE id=?", (rid,)).fetchone() == (1,NEXT,"0,1,2,3|16:42",0)
    after = snapshot(env, rid)
    assert after[1:] == before[1:]
    assert run(env, db.count_delivery_issues(K.O)) == 0
    assert apply(env, rid) is None
    assert snapshot(env, rid) == after


@pytest.mark.parametrize("kind,spec", [
    ("once", "0|16:42"), ("every", "0|16:42"), ("cron", "0|16:42"),
    ("geo", "0|16:42"), ("multi_weekly", "8|16:42"),
    ("weekly", "bad"), ("monthly", "99|16:42"), ("yearly", "2-99|16:42"),
])
def test_unsupported_or_invalid_schedule_is_unchanged(env, kind, spec):
    rid = make(env, kind, spec)
    before = snapshot(env, rid)
    assert preview(env, rid) is None
    assert apply(env, rid) is None
    assert snapshot(env, rid) == before


@pytest.mark.parametrize("state", ["sending", "sent", "failed"])
def test_other_delivery_states_are_not_skipped(env, state):
    rid = make(env, state=state)
    assert preview(env, rid) is None


def test_foreign_owner_stale_preview_and_pending_resend_are_rejected(env):
    rid = make(env)
    before = snapshot(env, rid)
    assert preview(env, rid, K.X) is None
    assert apply(env, rid, uid=K.X) is None
    assert apply(env, rid, expected=NEXT+60) is None
    assert snapshot(env, rid) == before
    db = env.app.bot_data["db"]
    assert run(env, db.request_delivery_recovery(K.O, rid, DUE, NOW))
    assert preview(env, rid) is None
    assert apply(env, rid) is None


def test_callback_preview_and_confirmation(env):
    rid = make(env)
    before = snapshot(env, rid)
    item = invoke(env, K.O, f"dlv:item:{rid}:{DUE}")
    assert any(b.callback_data == f"dlv:skipwarn:{rid}:{DUE}" for row in item.markup.inline_keyboard for b in row)
    warn = invoke(env, K.O, f"dlv:skipwarn:{rid}:{DUE}")
    assert snapshot(env, rid) == before
    action = warn.markup.inline_keyboard[0][0].callback_data
    assert action == f"dlv:skipconfirm:{rid}:{DUE}:{NEXT}"
    assert len(action.encode()) <= 64
    invoke(env, K.X, action)
    invoke(env, K.O, action, chat_id=-100123)
    assert snapshot(env, rid) == before
    done = invoke(env, K.O, action)
    assert "продолжено" in done.text
    assert snapshot(env, rid)[1:] == before[1:]
    assert apply(env, rid) is None


def test_schedule_audit_preserves_actor(env):
    rid = make(env)
    with sqlite3.connect(env.sb.data / "reminders.db") as c:
        c.executescript(
            "CREATE TABLE reminder_schedule_audit_context (reminder_id INTEGER PRIMARY KEY, action TEXT, source TEXT, actor_user_id INTEGER);"
            "CREATE TABLE test_audit (action TEXT, source TEXT, actor INTEGER, old_ts INTEGER, new_ts INTEGER);"
            "CREATE TRIGGER test_audit_trigger AFTER UPDATE OF next_run_utc_ts ON reminders BEGIN "
            "INSERT INTO test_audit SELECT action,source,actor_user_id,OLD.next_run_utc_ts,NEW.next_run_utc_ts FROM reminder_schedule_audit_context WHERE reminder_id=NEW.id; END;"
        )
    assert apply(env, rid) == NEXT
    with sqlite3.connect(env.sb.data / "reminders.db") as c:
        assert c.execute("SELECT * FROM test_audit").fetchall() == [("delivery_skip","telegram_bot",K.O,DUE,NEXT)]
        assert c.execute("SELECT COUNT(*) FROM reminder_schedule_audit_context").fetchone()[0] == 0


@pytest.mark.parametrize("zone,old_label,next_label", [
    ("Europe/Moscow", "26.11.2026 16:42 MSK", "30.11.2026 16:42 MSK"),
    ("Europe/Berlin", "26.11.2026 14:42 CET", "30.11.2026 16:42 CET"),
    ("Invalid/Zone", "26.11.2026 16:42 MSK", "30.11.2026 16:42 MSK"),
])
def test_delivery_messages_use_same_user_timezone(env, zone, old_label, next_label):
    env.app.bot_data.setdefault("user_tz", {})[K.O] = zone
    rid = make(env)
    item = invoke(env, K.O, f"dlv:item:{rid}:{DUE}")
    assert old_label in item.text
    assert "Повторная отправка возможна после подтверждения риска дубликата." in item.text
    warn = invoke(env, K.O, f"dlv:skipwarn:{rid}:{DUE}")
    assert next_label in warn.text
    done = invoke(env, K.O, warn.markup.inline_keyboard[0][0].callback_data)
    assert next_label in done.text
    assert "продолжено" in done.text


def test_recovery_warning_has_real_line_breaks_and_clear_schedule_condition(env):
    rid = make(env)
    warn = invoke(env, K.O, f"dlv:warn:{rid}:{DUE}")
    assert "\n\n" in warn.text
    assert r"\n" not in warn.text
    assert "До подтверждения доставки расписание не изменится." in warn.text
    queued = invoke(env, K.O, f"dlv:confirm:{rid}:{DUE}")
    assert "\n\n" in queued.text
    assert r"\n" not in queued.text
