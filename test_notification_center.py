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
