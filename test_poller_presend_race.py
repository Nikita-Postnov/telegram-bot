#НП: Проверяем перенос между подготовкой и отправкой уведомления.

import asyncio
import sqlite3

import pytest

from db import Db
from test_poller_delivery import _add, _one_cycle, _row
import _testkit as K


def test_poller_skips_reminder_changed_before_send(tmp_path, monkeypatch):
    env = K.BotEnv(tmp_path)
    try:
        rid = _add(env, text="Проверка гонки")
        db = env.app.bot_data["db"]
        original = db.is_due_unchanged
        calls = 0

        async def check_due(reminder_id, original_ts):
            nonlocal calls
            if reminder_id == rid:
                calls += 1
                if calls == 2:
                    await db._update(
                        "UPDATE reminders SET next_run_utc_ts=? "
                        "WHERE id=?",
                        (original_ts + 3600, rid),
                    )
            return await original(reminder_id, original_ts)

        monkeypatch.setattr(db, "is_due_unchanged", check_due)

        sent = _one_cycle(env, monkeypatch)

        assert calls == 2
        assert not any(
            name in (
                "send_message",
                "send_photo",
                "send_video",
                "send_document",
            )
            and str(kwargs.get("text") or kwargs.get("caption") or "")
            == "Проверка гонки"
            for name, kwargs in sent
        )
        assert _row(env, rid)["enabled"] == 1
        assert _row(env, rid)["next_run_utc_ts"] > 0
    finally:
        env.close()
