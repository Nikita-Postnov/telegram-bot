"""test_tag_commands.py — /tag_rename и /tag_merge (логика _rename_or_merge_tag).
Мокает notes_addon._load/_save на in-memory, чтобы не трогать notes.json."""
from __future__ import annotations
import pytest
import notes_addon as NA

OWNER = 507121583

@pytest.fixture
def mem_notes(monkeypatch):
    store = {"notes": [
        {"id":1,"user_id":OWNER,"tags":["Работа","Дом"]},
        {"id":2,"user_id":OWNER,"tags":["работа"]},
        {"id":3,"user_id":OWNER,"tags":["Дом"]},
        {"id":4,"user_id":999,"tags":["Работа"]},
        {"id":5,"user_id":OWNER,"tags":["Работа","Проект"]},
    ]}
    monkeypatch.setattr(NA, "_load", lambda: store["notes"])
    monkeypatch.setattr(NA, "_save", lambda n: store.update(notes=n) or True)
    return store

def test_rename_moves_tag(mem_notes):
    ch, new = NA._rename_or_merge_tag("работа", "Джоба", OWNER)
    assert ch == 3 and new == "Джоба"
    assert mem_notes["notes"][0]["tags"] == ["Джоба","Дом"]
    assert mem_notes["notes"][1]["tags"] == ["Джоба"]

def test_casefold_any_case(mem_notes):
    ch, _ = NA._rename_or_merge_tag("РАБОТА", "X", OWNER)
    assert ch == 3

def test_foreign_note_untouched(mem_notes):
    NA._rename_or_merge_tag("работа", "Джоба", OWNER)
    assert mem_notes["notes"][3]["tags"] == ["Работа"]

def test_merge_into_existing_dedupes(mem_notes):
    ch, _ = NA._rename_or_merge_tag("Проект", "Работа", OWNER)
    assert ch == 1
    assert mem_notes["notes"][4]["tags"] == ["Работа"]

def test_new_normalized_to_canon(mem_notes):
    _, new = NA._rename_or_merge_tag("Дом", "квартира", OWNER)
    assert new == "Квартира"
    assert mem_notes["notes"][2]["tags"] == ["Квартира"]

def test_nonexistent_zero(mem_notes):
    ch, _ = NA._rename_or_merge_tag("Нету", "Что", OWNER)
    assert ch == 0

def test_order_preserved(mem_notes):
    mem_notes["notes"].append({"id":6,"user_id":OWNER,"tags":["Альфа","Бета","Гамма"]})
    NA._rename_or_merge_tag("Бета","Зета",OWNER)
    assert mem_notes["notes"][-1]["tags"] == ["Альфа","Зета","Гамма"]
