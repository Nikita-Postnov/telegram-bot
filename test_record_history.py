"""The bot's real storage functions retain task steps and record revisions."""
import json

import pytest

import json_storage as S
import notes_storage as N
import record_history as H


def test_bot_note_save_tracks_text_tags_and_keeps_uid(tmp_path):
    path = tmp_path / 'notes.json'
    path.write_text(json.dumps([{'id':1,'text':'Сначала','tags':[], 'created_at':'2026-10-01 10:00'}, {'id':2,'user_id':333,'text':'Чужая'}]))
    notes = N.load_notes(path);notes[0]['text']='После';assert N.save_notes(notes,path)
    saved = N.load_notes(path)[0]
    assert saved['_history'][0]['state'] == {'text':'Сначала','tags':[]}
    assert saved['user_id'] == H.OWNER
    uid = saved['record_uid']
    notes = N.load_notes(path);notes[0]['tags']=['дом'];N.save_notes(notes,path)
    assert N.load_notes(path)[0]['record_uid'] == uid
    assert len(N.load_notes(path)[0]['_history']) == 2
    assert '_history' not in N.load_notes(path)[1]


def test_real_bot_todo_save_keeps_steps_and_tracks_completion_list_move(tmp_path, monkeypatch):
    import todo_addon as T
    path = tmp_path / 'todos.json'
    monkeypatch.setattr(T,'_TODO_PATH',path)
    step = {'id':'a'*32,'text':'Проверить','done':True}
    path.write_text(json.dumps({str(H.OWNER):{'главный':[{'id':1,'text':'Сделать','done':False,'subtasks':[step],'position':7}]}, '333':{'главный':[{'id':1,'text':'Чужая'}]}}))
    data = T._load();item=data[str(H.OWNER)]['главный'][0];item['done']=True;T._save(data)
    saved=T._load();item=saved[str(H.OWNER)]['главный'][0]
    assert item['subtasks'] == [step] and item['position'] == 7
    assert item['_history'][0]['state']['done'] is False
    assert '_history' not in saved['333']['главный'][0]
    item['text']='Уточнить';saved[str(H.OWNER)]['главный'].remove(item);saved[str(H.OWNER)]['работа']=[item];T._save(saved)
    item=T._load()[str(H.OWNER)]['работа'][0]
    assert item['_history'][-1]['state']['list']=='главный'
    assert item['_history'][-1]['state']['done'] is True
    assert item['subtasks'] == [step]


def test_stale_bot_writer_never_overwrites_history(tmp_path):
    path=tmp_path/'notes.json';path.write_text('[{"id":1,"text":"old"}]')
    first=S.read(path,list);oldscope=S.begin_request()
    second=S.read(path,list);second[0]['text']='fresh';S.write(path,second)
    S.end_request(oldscope);first[0]['text']='stale'
    before=path.read_bytes()
    with pytest.raises(S.StorageConflict):S.write(path,first)
    assert path.read_bytes()==before
    assert H.revision(json.loads(before)[0],'note') != H.revision(first[0],'note')


def test_legacy_flat_task_migration_keeps_history(tmp_path):
    path=tmp_path/'todos.json';path.write_text('{"главный":[{"id":1,"text":"old","done":false}]}')
    data=S.read(path,dict);data['главный'][0]['text']='second';S.write(path,data)
    data=S.read(path,dict);S.write(path,{str(H.OWNER):data})
    saved=json.loads(path.read_text())[str(H.OWNER)]['главный'][0]
    assert len(saved['_history'])==1 and saved['_history'][0]['state']['text']=='old'


def test_failed_save_keeps_history_and_file_permissions(tmp_path, monkeypatch):
    path=tmp_path/'notes.json';path.write_text('[{"id":1,"text":"old"}]');path.chmod(0o640)
    data=S.read(path,list);data[0]['text']='new'
    before=path.read_bytes()
    monkeypatch.setattr(S.os,'replace',lambda *a:(_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(S.StorageError):S.write(path,data)
    assert path.read_bytes()==before and path.stat().st_mode & 0o777==0o640
    assert not list(tmp_path.glob('.json-save-*'))
