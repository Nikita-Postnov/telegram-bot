"""Тесты: resolve_rid (позиция→id) и renumber-команды (заметки/задачи).

Запуск:
    cd /root/telegram_bot && ./venv/bin/python -m pytest test_pos_renumber.py -v
"""
import sys
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, "/root/telegram_bot")

import pytest


def _ctx(pos_map=None):
    ud = {} if pos_map is None else {"rem_pos": pos_map}
    return SimpleNamespace(user_data=ud)


class TestResolveRid:
    def test_position_resolves_to_id(self):
        import bot_helpers as bh
        ctx = _ctx({1: 473, 2: 474, 3: 480})
        assert bh.resolve_rid(ctx, "1") == 473
        assert bh.resolve_rid(ctx, "2") == 474
        assert bh.resolve_rid(ctx, "3") == 480

    def test_unknown_position_falls_back_to_literal_id(self):
        import bot_helpers as bh
        ctx = _ctx({1: 473})
        assert bh.resolve_rid(ctx, "473") == 473
        assert bh.resolve_rid(ctx, "99") == 99

    def test_hash_prefix_forces_literal_id(self):
        import bot_helpers as bh
        ctx = _ctx({1: 473})
        assert bh.resolve_rid(ctx, "#1") == 1
        assert bh.resolve_rid(ctx, "#473") == 473
        assert bh.resolve_rid(ctx, "1") == 473

    def test_no_rem_pos_uses_literal(self):
        import bot_helpers as bh
        assert bh.resolve_rid(_ctx(None), "5") == 5

    @pytest.mark.parametrize("bad", ["", "abc", "0", "-1", "1.5", None])
    def test_invalid_returns_none(self, bad):
        import bot_helpers as bh
        assert bh.resolve_rid(_ctx({1: 473}), bad) is None

    def test_user_data_none(self):
        import bot_helpers as bh
        ctx = SimpleNamespace(user_data=None)
        assert bh.resolve_rid(ctx, "7") == 7


class TestNotesRenumber:
    """Перенумерация отключена: номера общие для всех пользователей и к ним
    привязаны вложения. Старая версия сохраняла только заметки вызвавшего."""
    def test_renumber_disabled_keeps_data(self, monkeypatch):
        import notes_addon as na
        called = {"saved": False}
        monkeypatch.setattr(na, "_load", lambda: [{"id": 5, "text": "a", "user_id": 1}, {"id": 2, "text": "b", "user_id": 2}])
        monkeypatch.setattr(na, "_save", lambda notes: called.update(saved=True))
        update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
        asyncio.run(na.cmd_notes_renumber(update, SimpleNamespace()))
        assert called["saved"] is False
        assert "отключена" in update.message.reply_text.call_args[0][0]

    def test_empty_does_not_save(self, monkeypatch):
        import notes_addon as na
        called = {"saved": False}
        monkeypatch.setattr(na, "_load", lambda: [])
        monkeypatch.setattr(na, "_save", lambda notes: called.update(saved=True))
        update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
        asyncio.run(na.cmd_notes_renumber(update, SimpleNamespace()))
        assert called["saved"] is False


class TestTodosRenumber:
    def test_renumber_disabled_keeps_data(self, monkeypatch):
        import todo_addon as ta
        called = {"saved": False}
        monkeypatch.setattr(ta, "_load", lambda: {"1": {"main": [{"id": 3, "text": "x"}]}})
        monkeypatch.setattr(ta, "_save", lambda data: called.update(saved=True))
        update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
        asyncio.run(ta.cmd_todos_renumber(update, SimpleNamespace()))
        assert called["saved"] is False
        assert "отключена" in update.message.reply_text.call_args[0][0]
