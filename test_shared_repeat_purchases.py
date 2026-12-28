import sqlite3

import pytest

from test_shared import C, O, M, X, db, _shared


def test_repeat_after_clear_and_latest_quantity(db):
    lid = _shared()
    old = C.add_items(lid, O, ["Молоко"], "2", "л")[0]
    C.set_done(old, M, True)
    C.clear_done(lid, O)
    assert C.repeat_purchases(lid, M)[0]["quantity"] == "2"
    new = C.add_items(lid, M, [" молоко "], "1.5", "л")[0]
    assert C.repeat_purchases(lid, O) == []
    C.set_done(new, O, True)
    assert C.repeat_purchases(lid, O)[0]["quantity"] == "1.5"
    C.clear_done(lid, M)
    C.init_db()
    rows = C.repeat_purchases(lid, O)
    assert len(rows) == 1 and rows[0]["unit"] == "л" and rows[0]["quantity"] == "1.5"
    assert C.repeat_purchases(C.create_list(O, "Другой"), O) == []


def test_legacy_and_undo_and_history_deletion(db):
    lid = _shared()
    with sqlite3.connect(C.DB_PATH) as c:
        c.execute("INSERT INTO shared_history(list_id,uid,actor,action,text,ts) VALUES(?,?,?,?,?,?)",
                  (lid, O, "test", "done", "Сыр", 100))
    item = C.add_items(lid, O, ["Хлеб"], "3", "шт")[0]
    C.set_done(item, O, True)
    C.set_done(item, O, False)
    C.delete_item(item, O)
    rows = C.repeat_purchases(lid, O)
    assert len(rows) == 1 and rows[0]["text"] == "Сыр"
    assert rows[0]["quantity"] is None and rows[0]["unit"] is None
    event = next(e for e in C.list_history(lid, O)["items"] if e["text"] == "Сыр")
    C.delete_history_event(lid, O, event["id"])
    assert C.repeat_purchases(lid, O) == []


def test_permissions_and_only_shopping(db):
    lid = _shared()
    with pytest.raises(C.AccessDenied):
        C.repeat_purchases(lid, X)
    todo = C.create_list(O, "Задачи", "todo")
    with pytest.raises(ValueError):
        C.repeat_purchases(todo, O)
    C.leave(lid, M)
    with pytest.raises(C.AccessDenied):
        C.repeat_purchases(lid, M)


def test_upgrading_old_journal_keeps_existing_rows(db):
    lid = _shared()
    with sqlite3.connect(C.DB_PATH) as c:
        for column in ("purchase_item_id", "purchase_quantity", "purchase_unit"):
            c.execute(f"ALTER TABLE shared_history DROP COLUMN {column}")
        c.execute("INSERT INTO shared_history(list_id,uid,actor,action,text,ts) VALUES(?,?,?,?,?,?)",
                  (lid, O, "test", "done", "Старый товар", 100))
    C.init_db()
    C.init_db()
    rows = C.repeat_purchases(lid, O)
    assert rows == [{"text": "Старый товар", "quantity": None, "unit": None, "purchased_at": 100, "purchase_count": 0}]
    iid = C.add_items(lid, O, ["Новый товар"], "1.25", "кг")[0]
    C.set_done(iid, M, True)
    C.clear_done(lid, O)
    assert C.repeat_purchases(lid, M)[0]["quantity"] == "1.25"


def test_recommendations_count_distinct_completed_items_not_repeated_marks(db):
    lid = _shared()
    for quantity in ("1", "2", "3"):
        iid = C.add_items(lid, O, ["Кофе"], quantity, "шт")[0]
        C.set_done(iid, M, True)
        C.set_done(iid, M, False)
        C.set_done(iid, M, True)
        C.clear_done(lid, O)
    row = C.repeat_purchases(lid, O)[0]
    assert row["purchase_count"] == 3 and row["quantity"] == "3"
    iid = C.add_items(lid, O, ["КОФЕ"])[0]
    assert C.repeat_purchases(lid, M) == []
    C.set_done(iid, M, True)
    assert C.repeat_purchases(lid, O)[0]["purchase_count"] == 4


def test_confirmed_duplicates_are_scoped_and_atomic(db):
    from concurrent.futures import ThreadPoolExecutor
    lid = _shared()
    C.add_items(lid, O, ["Молоко"], "2", "л")
    with pytest.raises(C.Conflict):
        C.add_items(lid, M, [" молоко , Хлеб"], confirmed_duplicates=[])
    assert [i["text"] for i in C.list_detail(lid, O)["items"]] == ["Молоко"]
    with pytest.raises(C.Conflict):
        C.add_items(lid, M, ["Сыр, сыр"], confirmed_duplicates=[])
    C.add_items(lid, M, ["молоко"], "1", "л", confirmed_duplicates=["МОЛОКО"])
    assert len(C.list_detail(lid, O)["items"]) == 2
    def add(uid):
        try:
            C.add_items(lid, uid, ["Чай"], confirmed_duplicates=[])
            return True
        except C.Conflict:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(add, [O, M])) == [False, True]
    with pytest.raises(C.AccessDenied):
        C.add_items(lid, X, ["Чай"], confirmed_duplicates=["Чай"])
    # A completed purchase is not a duplicate.
    iid = C.add_items(lid, O, ["Кефир"])[0]
    C.set_done(iid, O, True)
    C.add_items(lid, M, ["кефир"], confirmed_duplicates=[])
