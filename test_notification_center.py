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
