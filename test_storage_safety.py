"""All user-facing bot stores must preserve data on read/write failures."""
import importlib
import json
from pathlib import Path

import pytest

import json_storage as S

STORES = [
    ("notes_storage", "NOTES_PATH", "load_notes", "save_notes", []),
    ("notes_addon", "_NOTES_PATH", "_load", "_save", []),
    ("photo_addon", "NOTES_PATH", "load_notes", "save_notes", []),
    ("catchall_addon", "NOTES_PATH", "load_notes", "save_notes", []),
    ("voice_delete_addon", "NOTES_PATH", "load_notes", "save_notes", []),
    ("voice_delete_addon", "TODOS_PATH", "_load_todos", "_save_todos", {}),
    ("todo_addon", "_TODO_PATH", "_load", "_save", {}),
    ("shopping_addon", "_SHOP_PATH", "_load", "_save", []),
    ("birthday_addon", "_BIRTHDAY_PATH", "_load", "_save", []),
    ("word_addon", "_WORDS_PATH", "_load", "_save", []),
    ("check_addon", "_CHECKS_PATH", "_load", "_save", {}),
    ("order_addon", "_ORDERS_PATH", "_load", "_save", {}),
]


@pytest.mark.parametrize("module,setting,load,save,empty", STORES)
def test_damaged_store_stops_mutation(tmp_path, monkeypatch, module, setting, load, save, empty):
    mod = importlib.import_module(module)
    path = tmp_path / "data.json"
    path.write_bytes(b"{damaged")
    monkeypatch.setattr(mod, setting, path)
    with pytest.raises(S.StorageError):
        getattr(mod, load)()
    assert path.read_bytes() == b"{damaged"


@pytest.mark.parametrize("module,setting,load,save,empty", STORES)
def test_failed_save_is_not_success_and_keeps_original(tmp_path, monkeypatch, module, setting, load, save, empty):
    mod = importlib.import_module(module)
    path = tmp_path / "data.json"
    path.write_text(json.dumps(empty))
    original = path.read_bytes()
    monkeypatch.setattr(mod, setting, path)
    getattr(mod, load)()
    def fail(*args):
        raise OSError("injected disk failure")
    monkeypatch.setattr(S.os, "replace", fail)
    with pytest.raises(S.StorageError):
        getattr(mod, save)(empty)
    assert path.read_bytes() == original
    assert list(tmp_path.glob(".json-save-*")) == []


def test_note_write_normalizes_owner_without_changing_guest(tmp_path, monkeypatch):
    import notes_storage as N
    path = tmp_path / "notes.json"
    monkeypatch.setattr(N, "NOTES_PATH", path)
    notes = N.load_notes()
    notes.extend([{"id": 1}, {"id": 2, "user_id": 111}])
    assert N.save_notes(notes)
    assert [item["user_id"] for item in json.loads(path.read_bytes())] == [N._OWNER_ID, 111]


def test_attach_store_does_not_turn_damage_into_empty_data(tmp_path):
    import attach_file_addon as A
    path = tmp_path / "notes.json"
    path.write_bytes(b"broken")
    with pytest.raises(S.StorageError):
        A._read_json(str(path), [])
    assert path.read_bytes() == b"broken"


def test_deleted_note_id_is_not_reused_across_creation_paths(tmp_path, monkeypatch):
    import notes_storage as N
    import notes_addon as A
    import photo_addon as P
    path = tmp_path / "notes.json"
    path.write_text("[]")
    monkeypatch.setattr(N, "NOTES_PATH", path)
    monkeypatch.setattr(A, "_NOTES_PATH", path)
    monkeypatch.setattr(P, "NOTES_PATH", path)
    assert N.next_note_id([{"id": 7}]) == 8
    assert A._next_id([]) == 9
    assert P.next_note_id([]) == 10


def test_testkit_initialization_failure_restores_network_and_files(tmp_path, monkeypatch):
    import socket
    import _testkit as K
    original_socket, original_read = socket.socket, Path.read_bytes
    async def fail(*args):
        raise RuntimeError("injected application initialization failure")
    monkeypatch.setattr(K, "build_app", fail)
    with pytest.raises(RuntimeError, match="initialization failure"):
        K.BotEnv(tmp_path)
    assert socket.socket is original_socket and Path.read_bytes is original_read


def test_doctor_reports_unreadable_store_instead_of_healthy_empty_list(tmp_path, monkeypatch):
    import doctor_addon as D
    monkeypatch.setattr(D, "_DATA", tmp_path)
    (tmp_path / "notes.json").write_bytes(b"broken")
    sections = D._run_checks_sync([], set(), set(), set(), 1800000000)
    assert any(issue.severity == "crit" and issue.code == "checker_error" for issue in sections["Заметки"])
    assert (tmp_path / "notes.json").read_bytes() == b"broken"
