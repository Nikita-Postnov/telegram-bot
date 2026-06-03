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
    def test_renumber_sorts_and_compacts(self, monkeypatch):
        import notes_addon as na
        saved = {}
        fixture = [
            {"id": 5, "text": "a", "tags": []},
            {"id": 2, "text": "b", "tags": []},
            {"id": 9, "text": "c", "tags": []},
        ]
        monkeypatch.setattr(na, "_load", lambda: [dict(n) for n in fixture])
        monkeypatch.setattr(na, "_save", lambda notes: saved.update(notes=notes))
        update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
        asyncio.run(na.cmd_notes_renumber(update, SimpleNamespace()))
        assert [n["id"] for n in saved["notes"]] == [1, 2, 3]
        assert [n["text"] for n in saved["notes"]] == ["b", "a", "c"]

    def test_empty_does_not_save(self, monkeypatch):
        import notes_addon as na
        called = {"saved": False}
        monkeypatch.setattr(na, "_load", lambda: [])
        monkeypatch.setattr(na, "_save", lambda notes: called.update(saved=True))
        update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
        asyncio.run(na.cmd_notes_renumber(update, SimpleNamespace()))
        assert called["saved"] is False


class TestTodosRenumber:
    def test_per_list_compact(self, monkeypatch):
        import todo_addon as ta
        saved = {}
        fixture = {
            "main": [{"id": 3, "text": "x"}, {"id": 1, "text": "y"}],
            "work": [{"id": 7, "text": "z"}],
        }
        monkeypatch.setattr(ta, "_load", lambda: {k: [dict(t) for t in v] for k, v in fixture.items()})
        monkeypatch.setattr(ta, "_save", lambda data: saved.update(data=data))
        update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()))
        asyncio.run(ta.cmd_todos_renumber(update, SimpleNamespace()))
        assert [t["id"] for t in saved["data"]["main"]] == [1, 2]
        assert [t["text"] for t in saved["data"]["main"]] == ["y", "x"]
        assert [t["id"] for t in saved["data"]["work"]] == [1]
