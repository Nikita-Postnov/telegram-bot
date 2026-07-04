"""test_fixes.py — /doctor fix: восстановление user_id заметок + чистка todos.
Импортит РЕАЛЬНЫЕ _fix_*_sync из doctor_addon (не копию), monkeypatch _DATA на temp."""
import json
import pathlib
import pytest
import doctor_addon as DA


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(DA, "_DATA", tmp_path)
    return tmp_path


def test_notes_none_to_owner(data_dir):
    (data_dir / "notes.json").write_text(json.dumps([
        {"id": 1, "user_id": 507121583},
        {"id": 2, "user_id": None},
        {"id": 3},  # нет ключа вовсе
    ]), encoding="utf-8")
    assert DA._fix_notes_user_sync() == 2
    after = json.loads((data_dir / "notes.json").read_text("utf-8"))
    assert all(n["user_id"] == DA._OWNER_ID for n in after)


def test_notes_idempotent(data_dir):
    (data_dir / "notes.json").write_text(
        json.dumps([{"id": 1, "user_id": 507121583}]), encoding="utf-8")
    assert DA._fix_notes_user_sync() == 0


def test_todos_removes_empty_junk(data_dir):
    (data_dir / "todos.json").write_text(
        json.dumps({"507121583": {"default": []}, "главный": []}), encoding="utf-8")
    assert DA._fix_todos_shape_sync() == 1
    after = json.loads((data_dir / "todos.json").read_text("utf-8"))
    assert "главный" not in after and "507121583" in after


def test_todos_keeps_nonempty(data_dir):
    (data_dir / "todos.json").write_text(
        json.dumps({"главный": [{"task": "x"}]}), encoding="utf-8")
    assert DA._fix_todos_shape_sync() == 0  # непустой — не трогаем


def test_todos_keeps_user_digit(data_dir):
    (data_dir / "todos.json").write_text(
        json.dumps({"507121583": {"default": []}}), encoding="utf-8")
    assert DA._fix_todos_shape_sync() == 0  # digit-ключ (user_id)


def test_fix_tags_noncanon(data_dir):
    # _fix_tags_sync тоже: неканоничный тег → канон
    (data_dir / "notes.json").write_text(json.dumps([
        {"id": 1, "user_id": 1, "tags": ["работа", "работа"]}  # → ["Работа"]
    ]), encoding="utf-8")
    n = DA._fix_tags_sync()
    assert n == 1
    after = json.loads((data_dir / "notes.json").read_text("utf-8"))
    assert after[0]["tags"] == ["Работа"]
