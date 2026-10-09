"""Тесты списка покупок (shopping_addon)."""
import json
import tempfile
import os
from pathlib import Path

import pytest

import shopping_addon as S


@pytest.fixture
def shop(tmp_path, monkeypatch):
    p = tmp_path / "shopping.json"
    monkeypatch.setattr(S, "_SHOP_PATH", p)
    return p


def test_empty_list(shop):
    assert S._load() == []


def test_add_and_read(shop):
    items = S._load()
    items.append({"id": S._next_id(items), "text": "хлеб", "done": False,
                  "created_at": S._now()})
    S._save(items)

    back = S._load()
    assert len(back) == 1
    assert back[0]["text"] == "хлеб"
    assert back[0]["done"] is False


def test_ids_increment(shop):
    items = []
    for t in ("хлеб", "молоко", "яйца"):
        items.append({"id": S._next_id(items), "text": t, "done": False,
                      "created_at": S._now()})
    S._save(items)
    assert [i["id"] for i in S._load()] == [1, 2, 3]


def test_mark_bought(shop):
    items = [{"id": 1, "text": "хлеб", "done": False, "created_at": S._now()}]
    S._save(items)

    data = S._load()
    data[0]["done"] = True
    data[0]["done_at"] = S._now()
    S._save(data)

    back = S._load()
    assert back[0]["done"] is True
    assert "done_at" in back[0]


def test_clear_done_keeps_active(shop):
    items = [
        {"id": 1, "text": "хлеб", "done": True, "created_at": S._now()},
        {"id": 2, "text": "молоко", "done": False, "created_at": S._now()},
    ]
    S._save(items)

    left = [i for i in S._load() if not i.get("done")]
    S._save(left)

    back = S._load()
    assert len(back) == 1
    assert back[0]["text"] == "молоко"


def test_now_uses_config_tz(shop):
    """TZ из config — готовый ZoneInfo, повторно оборачивать нельзя."""
    ts = S._now()
    assert len(ts) == 16  # YYYY-MM-DD HH:MM
    assert ts[4] == "-" and ts[10] == " "


def test_corrupt_file_prevents_overwriting_existing_data(shop):
    shop.write_text("{ это не json", encoding="utf-8")
    import json_storage
    with pytest.raises(json_storage.StorageError):
        S._load()
    assert shop.read_text(encoding="utf-8") == "{ это не json"


def test_non_list_json_prevents_overwriting_existing_data(shop):
    shop.write_text('{"a": 1}', encoding="utf-8")
    import json_storage
    with pytest.raises(json_storage.StorageError):
        S._load()
