"""Юнит-тест контракта _normalize_user_id: инвариант user_id в точке записи."""
import sys
sys.path.insert(0, ".")
from notes_storage import _normalize_user_id, _OWNER_ID


def test_missing_key_gets_owner():
    notes = [{"id": 1, "text": "a"}]
    _normalize_user_id(notes)
    assert notes[0]["user_id"] == _OWNER_ID


def test_none_gets_owner():
    notes = [{"id": 1, "text": "a", "user_id": None}]
    _normalize_user_id(notes)
    assert notes[0]["user_id"] == _OWNER_ID


def test_existing_preserved():
    # существующий user_id (даже чужой) НЕ перезатирается — иначе гостевые заметки сломаются
    notes = [{"id": 1, "user_id": 999}]
    _normalize_user_id(notes)
    assert notes[0]["user_id"] == 999


def test_mixed_batch():
    notes = [{"id": 1}, {"id": 2, "user_id": 999}, {"id": 3, "user_id": None}]
    _normalize_user_id(notes)
    assert [n["user_id"] for n in notes] == [_OWNER_ID, 999, _OWNER_ID]


def test_empty_list():
    assert _normalize_user_id([]) == []


def test_non_dict_skipped():
    # мусор в списке не должен ронять нормализатор
    notes = [{"id": 1}, "garbage", None, {"id": 2, "user_id": None}]
    _normalize_user_id(notes)
    assert notes[0]["user_id"] == _OWNER_ID and notes[3]["user_id"] == _OWNER_ID


def test_returns_same_list():
    notes = [{"id": 1}]
    assert _normalize_user_id(notes) is notes
