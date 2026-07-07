"""Инвариант: каждая заметка в notes.json имеет user_id (защита от note_no_user)."""
import json
import pathlib


def test_all_notes_have_user_id():
    p = pathlib.Path("/root/telegram_bot/Data/notes.json")
    if not p.exists():
        return
    notes = json.loads(p.read_text(encoding="utf-8"))
    missing = [n.get("id") for n in notes if n.get("user_id") is None]
    assert not missing, f"\u0437\u0430\u043c\u0435\u0442\u043a\u0438 \u0431\u0435\u0437 user_id: {missing}"
