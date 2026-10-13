"""Shared group migration, durable retries and Telegram button labels."""
import json
import sqlite3
import ast
import __future__
from pathlib import Path
from types import SimpleNamespace
import shared_core as C


def _list_renderer():
    # Execute the production renderer; the keyboard constructors only collect
    # its output, so this test does not need the running bot's virtualenv.
    path = Path(C.__file__).with_name('shared_addon.py')
    source = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    functions = {'_esc', '_short', 'render_list'}
    selected = [node for node in source.body
                if isinstance(node, ast.FunctionDef) and node.name in functions
                or isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
                                                       and target.id == 'MAX_ITEM_BUTTONS'
                                                       for target in node.targets)]
    assert {node.name for node in selected if isinstance(node, ast.FunctionDef)} == functions
    namespace = {'C': C, 'Btn': lambda text, **fields: SimpleNamespace(text=text, **fields),
                 'Kb': lambda rows: SimpleNamespace(inline_keyboard=rows)}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), 'exec',
                 flags=__future__.annotations.compiler_flag, dont_inherit=True), namespace)
    return namespace['render_list']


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
    render_list = _list_renderer()
    monkeypatch.setattr(C, 'DB_PATH', tmp_path / 'shared.db')
    registry = tmp_path / 'users.json'
    registry.write_text(json.dumps({'1': {'name': 'Никита'}}))
    monkeypatch.setattr(C, 'USERS_PATH', registry)
    C.init_db()
    lid = C.create_list(1, 'Список')
    iid = C.add_items(lid, 1, ['Молоко'])[0]
    detail = C.list_detail(lid, 1)
    C.save_item_group(lid, 1, 'Продукты', [iid], detail['rev'], None, 'b'*32)
    text, keyboard = render_list(C.list_detail(lid, 1))
    first = keyboard.inline_keyboard[0][0]
    assert 'Продукты · Молоко' in first.text
    assert first.callback_data == f'sh:d:{iid}:1:{lid}'

    C.set_quantity(iid, 1, '2.5', 'кг', C.list_detail(lid, 1)['items'][0]['version'])
    _, keyboard = render_list(C.list_detail(lid, 1))
    assert 'Продукты · Молоко — 2,5 кг' in keyboard.inline_keyboard[0][0].text
    assert keyboard.inline_keyboard[0][0].callback_data == first.callback_data
