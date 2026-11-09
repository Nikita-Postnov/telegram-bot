from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

import notification_preferences as P
import birthday_addon as B
import bot_poller as POLLER
import shared_addon as SHARED


@pytest.fixture
def prefs(monkeypatch, tmp_path):
    file = tmp_path / "notification_preferences.json"
    monkeypatch.setattr(P, "PREFERENCES_PATH", file)
    return file


def test_settings_default_to_previous_behavior(prefs):
    owner = P.user_preferences(100)
    assert owner["reminder_sound"]
    assert owner["shared_sound"]
    assert owner["birthday_enabled"]
    assert owner["birthday_days"] == [0, 1, 2, 3, 4, 7]


def test_sound_control_does_not_suppress_delivery(monkeypatch, prefs):
    P.update_preferences(100, {"reminder_sound": False, "shared_sound": False})
    monkeypatch.setattr(POLLER, "is_quiet_now", lambda uid: False)
    assert POLLER._quiet_silent(100) is True
    assert SHARED._is_quiet(100) is True
    assert POLLER._quiet_silent(200) is False


def test_escalated_reminders_can_bypass_quiet_hours(monkeypatch, prefs):
    P.update_preferences(100, {"quiet_escalated_sound": True})
    monkeypatch.setattr(POLLER, "is_quiet_now", lambda uid: True)
    assert POLLER._quiet_silent(100, escalated=False) is True
    assert POLLER._quiet_silent(100, escalated=True) is False
    P.update_preferences(100, {"reminder_sound": False})
    assert POLLER._quiet_silent(100, escalated=True) is True


def test_birthday_per_user_enabled_and_days(monkeypatch, tmp_path, prefs):
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    from datetime import timedelta
    d0, d1 = now.date(), now.date() + timedelta(days=1)
    bdays = [
        {"user_id": 100, "chat_id": 100, "name": "Сегодня", "day": d0.day, "month": d0.month},
        {"user_id": 100, "chat_id": 100, "name": "Завтра", "day": d1.day, "month": d1.month},
        {"user_id": 200, "chat_id": 200, "name": "Гость", "day": d0.day, "month": d0.month},
    ]
    original_read = Path.read_text
    def read_text(path, *a, **k):
        if str(path) == "/root/telegram_bot/Data/birthdays.json":
            return json.dumps(bdays, ensure_ascii=False)
        return original_read(path, *a, **k)
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(B, "_birthday_auto_state_path", tmp_path / "state.json")
    P.update_preferences(100, {"birthday_days": [1]})
    P.update_preferences(200, {"birthday_enabled": False})
    bot = SimpleNamespace(send_message=AsyncMock())
    app = SimpleNamespace(bot=bot, bot_data={})
    asyncio.run(B.check_birthdays_daily(app))
    assert bot.send_message.call_count == 1
    msg = bot.send_message.call_args.kwargs
    assert msg["chat_id"] == 100
    assert "Завтра" in msg["text"]
    assert "Сегодня" not in msg["text"]
    asyncio.run(B.check_birthdays_daily(app))
    assert bot.send_message.call_count == 1


def test_photo_reminder_respects_silent_mode(monkeypatch, tmp_path, prefs):
    P.update_preferences(100, {"reminder_sound": False})
    bot = SimpleNamespace(send_photo=AsyncMock())
    r = SimpleNamespace(user_id=100, chat_id=100, text="Тест", attachment_file_id="photo1",
                        attachment_type="photo", escalate_count=0)
    asyncio.run(POLLER.send_reminder_payload(bot, r, "Тест", None, None))
    assert bot.send_photo.call_args.kwargs["disable_notification"] is True



def test_each_shared_notification_category_can_be_disabled(monkeypatch, prefs):
    for kind, key in [
        ("digest", "shared_changes_enabled"),
        ("broadcast", "shared_manual_nudges_enabled"),
        ("invite", "shared_invites_enabled"),
    ]:
        P.update_preferences(100, {key: False})
        events = [{"kind": kind, "to": 100, "list_id": 50, "text": "Тест",
                   "delivery_id": 1, "lease": "test"}]
        completed = []
        def claim():
            return [events.pop(0)] if events else []
        monkeypatch.setattr(SHARED.C, "claim_notifications", claim)
        monkeypatch.setattr(SHARED.C, "delivery_current", lambda n: True)
        monkeypatch.setattr(SHARED.C, "finish_notification",
                            lambda n, **kw: completed.append((n, kw)))
        bot = SimpleNamespace(send_message=AsyncMock())
        asyncio.run(SHARED._tick(SimpleNamespace(application=None, bot=bot)))
        assert len(completed) == 1
        assert completed[0][1]["permanent"] is True
        bot.send_message.assert_not_called()
        P.update_preferences(100, {key: True})


def test_category_defaults_do_not_suppress_legacy_notifications(prefs):
    for key in ("shared_changes_enabled", "shared_manual_nudges_enabled",
                "shared_invites_enabled", "system_delivery_errors_enabled"):
        assert P.user_preferences(100)[key] is True


def test_personal_birthday_times_are_independent(monkeypatch, tmp_path, prefs):
    config_path = tmp_path / "digest_config.json"
    config_path.write_text(json.dumps({
        "100": {"time": "09:15"}, "200": {"time": "11:40"}
    }))
    monkeypatch.setattr(B, "_DIGEST_CFG_PATH", config_path)
    assert B._notify_time_for_user(100) == "09:15"
    assert B._notify_time_for_user(200) == "11:40"


def test_notification_test_handler_requires_local_bot_route():
    import inspect
    import bot
    src = inspect.getsource(bot)
    assert '127.0.0.1", 9102' in src
    assert '_health_app.router.add_post("/test_notification"' in src
    assert 'status=429' in src



def test_notification_test_hmac_rejects_spoofing_and_replays(tmp_path):
    import notification_test_auth as auth
    token = tmp_path / "token.txt"
    token.write_text("00000000000000000000000000000000:securetest", encoding="utf-8")
    sig = auth.sign_notification_test(100, 1800000000, token)
    assert auth.verify_notification_test(100, 1800000000, sig,
                                         now=1800000000, token_path=token)
    assert not auth.verify_notification_test(101, 1800000000, sig,
                                             now=1800000000, token_path=token)
    assert not auth.verify_notification_test(100, 1800000000, sig,
                                             now=1800000031, token_path=token)
    assert not auth.verify_notification_test(100, 1800000000, sig,
                                             now=1799999969, token_path=token)
    assert not auth.verify_notification_test(100, 1800000000, "x" * 64,
                                             now=1800000000, token_path=token)
    assert not auth.verify_notification_test(100, 1800000000, sig,
                                             now=1800000000, token_path=tmp_path / "missing")


def test_failed_birthday_chat_is_retried_without_duplicate_delivery(monkeypatch, tmp_path, prefs):
    from datetime import timedelta
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    entries = [
        {"user_id": 100, "chat_id": 100, "name": "Именинник", "day": today.day, "month": today.month},
        {"user_id": 100, "chat_id": 200, "name": "Именинник", "day": today.day, "month": today.month},
    ]
    original_read = Path.read_text
    def read_text(path, *args, **kwargs):
        if str(path) == "/root/telegram_bot/Data/birthdays.json":
            return json.dumps(entries, ensure_ascii=False)
        return original_read(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read_text)
    state_path = tmp_path / "birthday_auto.json"
    monkeypatch.setattr(B, "_birthday_auto_state_path", state_path)
    send_first = AsyncMock(side_effect=[SimpleNamespace(message_id=1), RuntimeError("send failed")])
    first_app = SimpleNamespace(bot=SimpleNamespace(send_message=send_first), bot_data={})
    assert asyncio.run(B.check_birthdays_daily(first_app)) == 1
    first_state = json.loads(state_path.read_text(encoding="utf-8"))
    mark = "100:" + today.isoformat()
    assert first_state["sent_chats"][mark] == ["100"]
    assert first_state["users"].get("100") != today.isoformat()

    send_second = AsyncMock(return_value=SimpleNamespace(message_id=2))
    second_app = SimpleNamespace(bot=SimpleNamespace(send_message=send_second), bot_data={})
    assert asyncio.run(B.check_birthdays_daily(second_app)) == 1
    send_second.assert_awaited_once()
    assert send_second.call_args.kwargs["chat_id"] == 200
    assert json.loads(state_path.read_text(encoding="utf-8"))["users"]["100"] == today.isoformat()
    assert asyncio.run(B.check_birthdays_daily(second_app)) == 0
    send_second.assert_awaited_once()


def test_manual_birthday_test_is_user_scoped_and_does_not_erase_history():
    import inspect
    source = inspect.getsource(B.cmd_birthday_test)
    assert "_birthday_auto_state_path.unlink" not in source
    assert "only_user_id=user_id, force=True" in source


def test_forced_birthday_test_does_not_update_daily_tracking(monkeypatch, tmp_path, prefs):
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    entries = [
        {"user_id": 100, "chat_id": 100, "name": "A", "day": today.day, "month": today.month},
        {"user_id": 200, "chat_id": 200, "name": "B", "day": today.day, "month": today.month},
    ]
    original_read = Path.read_text
    monkeypatch.setattr(Path, "read_text",
        lambda path, *a, **k: json.dumps(entries)
        if str(path) == "/root/telegram_bot/Data/birthdays.json"
        else original_read(path, *a, **k))
    mark_path = tmp_path / "birthday_auto.json"
    mark_path.write_text(json.dumps({"users": {"200": "2026-01-01"}}))
    monkeypatch.setattr(B, "_birthday_auto_state_path", mark_path)
    bot = SimpleNamespace(send_message=AsyncMock())
    app = SimpleNamespace(bot=bot, bot_data={})
    assert asyncio.run(B.check_birthdays_daily(app, only_user_id=100, force=True)) == 1
    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.kwargs["chat_id"] == 100
    assert json.loads(mark_path.read_text()) == {"users": {"200": "2026-01-01"}}



def test_quiet_hours_use_personal_timezone(monkeypatch, tmp_path):
    import sqlite3
    import features_addon as F
    database = tmp_path / "reminders.db"
    with sqlite3.connect(database) as c:
        c.execute("CREATE TABLE user_settings (user_id INTEGER PRIMARY KEY, timezone TEXT)")
        c.execute("INSERT INTO user_settings VALUES (100, 'Europe/Amsterdam')")
    monkeypatch.setattr(F, "DB_PATH", database)
    assert F._quiet_user_timezone(100).key == "Europe/Amsterdam"
    assert F._quiet_user_timezone(200).key == F.TZ.key

    real_datetime = datetime
    class Clock:
        @staticmethod
        def now(*, tz):
            return real_datetime(2026, 11, 10, 1, 30, tzinfo=tz)
    monkeypatch.setattr(F, "datetime", Clock)
    monkeypatch.setattr(F, "_load_quiet", lambda: {
        "100": {"start": "23:00", "end": "08:00", "days": [0]}
    })
    assert F.is_quiet_now(100) is True
    monkeypatch.setattr(F, "_load_quiet", lambda: {
        "100": {"start": "23:00", "end": "08:00", "days": [1]}
    })
    assert F.is_quiet_now(100) is False


def test_quiet_timezone_falls_back_when_db_is_missing(monkeypatch, tmp_path):
    import features_addon as F
    monkeypatch.setattr(F, "DB_PATH", tmp_path / "no-such.db")
    assert F._quiet_user_timezone(100) == F.TZ
