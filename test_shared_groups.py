"""Shared group migration, durable retries and Telegram button labels."""
import json
import sqlite3
import pytest
import shared_core as C


def test_legacy_items_remain_ungrouped_after_migration(tmp_path, monkeypatch):
    path = tmp_path / 'shared.db'
    registry = tmp_path / 'users.json'
    registry.write_text('{}')
    monkeypatch.setattr(C, 'DB_PATH', path)
    monkeypatch.setattr(C, 'USERS_PATH', registry)
    with sqlite3.connect(path) as db:
        db.executescript(C._SCHEMA)
        db.execute("INSERT INTO shared_lists(id,owner_uid,title,created_at) VALUES(9,1,'Список',1)")
        db.execute("INSERT INTO shared_members(list_id,uid,role,status) VALUES(9,1,'owner','active')")
        db.execute("INSERT INTO shared_items(id,list_id,text,added_by,created_at,updated_at) VALUES(1,9,'Первый',1,1,1)")
    C.init_db()
    detail = C.list_detail(9, 1)
    assert detail['groups'] == [] and detail['items'][0]['group_id'] is None
    C.save_item_group(9, 1, 'Дом', [1], detail['rev'], None, 'a'*32)
    C.init_db()
    changed = C.list_detail(9, 1)
    assert changed['groups'][0]['title'] == 'Дом'
    assert changed['items'][0]['text'] == 'Первый'
    assert changed['items'][0]['group_id'] == changed['groups'][0]['id']


def test_telegram_item_buttons_include_the_group_without_changing_callback_identity(tmp_path, monkeypatch):
    import shared_addon as A
    monkeypatch.setattr(C, 'DB_PATH', tmp_path / 'shared.db')
    registry = tmp_path / 'users.json'
    registry.write_text(json.dumps({'1': {'name': 'Никита'}}))
    monkeypatch.setattr(C, 'USERS_PATH', registry)
    C.init_db()
    lid = C.create_list(1, 'Список')
    iid = C.add_items(lid, 1, ['Молоко'])[0]
    detail = C.list_detail(lid, 1)
    C.save_item_group(lid, 1, 'Продукты', [iid], detail['rev'], None, 'b'*32)
    text, keyboard = A.render_list(C.list_detail(lid, 1))
    first = keyboard.inline_keyboard[0][0]
    assert 'Продукты · Молоко' in first.text
    assert first.callback_data == f'sh:d:{iid}:1:{lid}'
