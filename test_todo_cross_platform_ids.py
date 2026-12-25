"""Owner-wide task IDs and existing ambiguous references, on synthetic files."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import todo_addon as T
import json_storage


@pytest.fixture
def store(monkeypatch, tmp_path):
    p=tmp_path/"todos.json"
    db=tmp_path/"reminders.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE np_personal_trash(uid INTEGER, kind TEXT, rid INTEGER)")
        connection.execute("INSERT INTO np_personal_trash VALUES(11,'todo',19)")
    monkeypatch.setattr(T,"_TODO_PATH",p)
    monkeypatch.setattr(T,"is_allowed",lambda *_:True)
    scope=json_storage.begin_request()
    yield p
    json_storage.end_request(scope)


def update():
    return SimpleNamespace(effective_user=SimpleNamespace(id=11), message=SimpleNamespace(reply_text=AsyncMock()))


def test_add_uses_all_lists_and_trash(store):
    store.write_text(json.dumps({"11":{"a":[{"id":2,"text":"mine"}],"b":[{"id":8,"text":"other"}]},"22":{"a":[{"id":99}]}}))
    u=update()
    asyncio.run(T.cmd_todo_add(u,SimpleNamespace(args=["new","#a"],bot_data={})))
    data=json.loads(store.read_text())
    assert data["11"]["a"][-1]["id"]==20
    assert data["22"]["a"]==[{"id":99}]


@pytest.mark.parametrize("command", [T.cmd_todo_done,T.cmd_todo_del,T.cmd_todo_deadline])
def test_ambiguous_global_reference_never_mutates(store, command):
    data={"11":{"a":[{"id":2,"text":"one"}],"b":[{"id":2,"text":"two"}]}}
    store.write_text(json.dumps(data))
    u=update()
    asyncio.run(command(u,SimpleNamespace(args=["2"],bot_data={})))
    assert json.loads(store.read_text()) == data
    assert "неоднозначен" in u.message.reply_text.await_args.args[0]


def test_fresh_database_without_dashboard_trash_is_supported(store):
    with sqlite3.connect(store.parent/"reminders.db") as connection:
        connection.execute("DROP TABLE np_personal_trash")
    assert T._next_id({"11":{"a":[{"id":2}],"b":[{"id":7}]}},11)==8
