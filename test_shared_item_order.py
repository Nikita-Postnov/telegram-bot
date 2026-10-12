"""Persist shared order and migrate existing item rows without changing their contents."""
import json
import sqlite3

import pytest
import shared_core as C


def test_legacy_database_migration_preserves_rows_and_saved_order(tmp_path, monkeypatch):
    path = tmp_path / 'shared.db'
    registry = tmp_path / 'users.json'
    registry.write_text(json.dumps({'1': {'name': 'Никита'}, '2': {'name': 'Анна'}}))
    monkeypatch.setattr(C, 'DB_PATH', path)
    monkeypatch.setattr(C, 'USERS_PATH', registry)
    # The legacy schema has no item sort_order; populate it before the migration.
    with sqlite3.connect(path) as db:
        db.executescript(C._SCHEMA)
        db.execute("INSERT INTO shared_lists(id,owner_uid,title,created_at) VALUES(9,1,'Список',1)")
        db.execute("INSERT INTO shared_members(list_id,uid,role,status) VALUES(9,1,'owner','active')")
        for iid, text in [(1, 'Первый'), (2, 'Второй')]:
            db.execute('INSERT INTO shared_items(id,list_id,text,added_by,created_at,updated_at) VALUES(?,9,?,1,?,?)', (iid, text, iid, iid))
    C.init_db()
    detail = C.list_detail(9, 1)
    assert [item['text'] for item in detail['items']] == ['Первый', 'Второй']
    C.reorder_items(9, 1, [2, 1], detail['rev'])
    C.init_db()
    changed = C.list_detail(9, 1)
    assert [item['id'] for item in changed['items']] == [2, 1]
    assert [item['version'] for item in changed['items']] == [1, 1]
    with pytest.raises(C.Conflict):
        C.reorder_items(9, 1, [1, 2], detail['rev'])
    with pytest.raises(C.AccessDenied):
        C.reorder_items(9, 2, [1, 2], changed['rev'])
