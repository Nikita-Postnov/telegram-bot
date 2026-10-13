import json
import sqlite3
import pytest
import shared_core as C

@pytest.fixture
def shopping(tmp_path,monkeypatch):
    monkeypatch.setattr(C,'DB_PATH',tmp_path/'shared.db')
    users=tmp_path/'users.json';users.write_text(json.dumps({'1':{'name':'Owner'},'2':{'name':'Member'},'3':{'name':'Other'}}))
    monkeypatch.setattr(C,'USERS_PATH',users);C.init_db()
    lid=C.create_list(1,'Покупки');C.invite(lid,1,2);C.respond_invite(lid,2,True)
    return lid

def test_quantities_units_membership_versions_and_safe_replay(shopping):
    iid=C.add_items(shopping,1,['Картофель'],'1,500','кг')[0]
    item=C.list_detail(shopping,2)['items'][0]
    assert (item['quantity'],item['unit'])==('1.5','кг')
    changed=C.set_quantity(iid,2,'2.5','кг',item['version']);assert changed['version']==2
    assert not C.set_quantity(iid,2,'2,500','кг',1)['changed']
    with pytest.raises(C.Conflict):C.set_quantity(iid,1,'9','кг',1)
    with pytest.raises(C.AccessDenied):C.set_quantity(iid,3,'2.5','кг',2)
    C.init_db();item=C.list_detail(shopping,1)['items'][0]
    assert item['quantity']=='2.5' and C.item_caption(item)=='Картофель — 2,5 кг'
    todo=C.create_list(1,'Дела','todo');task=C.add_items(todo,1,['Позвонить'])[0]
    with pytest.raises(ValueError):C.set_quantity(task,1,'2','шт',1)

@pytest.mark.parametrize('quantity',[0,-1,True,'NaN','1e3','0.0001','1000000000','1,2,3'])
def test_invalid_quantity_is_atomic(shopping,quantity):
    with pytest.raises(ValueError):C.add_items(shopping,1,['Не добавить'],quantity,'шт')
    assert C.list_detail(shopping,1)['items']==[]

def test_legacy_migration_and_default_caption(tmp_path,monkeypatch):
    monkeypatch.setattr(C,'DB_PATH',tmp_path/'legacy.db')
    with sqlite3.connect(C.DB_PATH) as db:
        db.executescript(C._SCHEMA)
        db.execute("INSERT INTO shared_lists(id,owner_uid,title,created_at) VALUES(1,1,'Покупки',1)")
        db.execute("INSERT INTO shared_members(list_id,uid,role,status) VALUES(1,1,'owner','active')")
        db.execute("INSERT INTO shared_items(list_id,text,added_by,created_at,updated_at) VALUES(1,'Хлеб',1,1,1)")
    C.init_db();C.init_db()
    item=C.list_detail(1,1)['items'][0]
    assert item['quantity']=='1' and item['unit']=='шт' and C.item_caption(item)=='Хлеб'
