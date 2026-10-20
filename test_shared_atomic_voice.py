"""Проверка адресного добавления в изолированную базу."""

import json

import pytest

import shared_core as core


@pytest.fixture
def shared(tmp_path, monkeypatch):
    database = tmp_path / "shared.sqlite3"
    registry = tmp_path / "users.json"

    registry.write_text(
        json.dumps({
            "1": {"name": "Автор"},
            "2": {"name": "Соня"},
            "3": {"name": "Мама"},
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    monkeypatch.setattr(core, "DB_PATH", database)
    monkeypatch.setattr(core, "USERS_PATH", registry)

    core.init_db()
    list_id = core.create_list(1, "Покупки", "shop")
    core.invite(list_id, 1, 2)
    core.respond_invite(list_id, 2, True)

    return list_id, registry


def save(list_id, *, title="Покупки", person=2, name="Соня"):
    return core.add_items(
        list_id,
        1,
        ["молоко"],
        expected_title=title,
        expected_participant_uid=person,
        expected_participant_name=name,
        request_id="a" * 32,
    )


def contents(list_id):
    return [row["text"] for row in core.list_detail(list_id, 1)["items"]]


def test_valid_command_adds_item(shared):
    list_id, _ = shared
    ids = save(list_id)
    assert len(ids) == 1
    assert contents(list_id) == ["молоко"]


def test_renamed_list_rejects_write(shared):
    list_id, _ = shared
    core.rename_list(list_id, 1, "Продукты")

    with pytest.raises(ValueError, match="Название"):
        save(list_id)

    assert contents(list_id) == []


def test_removed_participant_rejects_write(shared):
    list_id, _ = shared
    core.remove_member(list_id, 1, 2)

    with pytest.raises(ValueError, match="Участник"):
        save(list_id)

    assert contents(list_id) == []


def test_renamed_participant_rejects_write(shared):
    list_id, registry = shared
    registry.write_text(
        json.dumps({
            "1": {"name": "Автор"},
            "2": {"name": "София"},
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Имя"):
        save(list_id)

    assert contents(list_id) == []


def test_different_participant_rejects_write(shared):
    list_id, _ = shared

    with pytest.raises(ValueError, match="Участник"):
        save(list_id, person=3, name="Мама")

    assert contents(list_id) == []


def test_cannot_use_author_as_other_participant(shared):
    list_id, _ = shared

    with pytest.raises(ValueError, match="подтверждение"):
        save(list_id, person=1, name="Автор")

    assert contents(list_id) == []


def test_ordinary_add_without_address_still_works(shared):
    list_id, _ = shared

    ids = core.add_items(list_id, 1, ["хлеб"])

    assert len(ids) == 1
    assert contents(list_id) == ["хлеб"]


def test_incomplete_guard_rejected(shared):
    list_id, _ = shared

    with pytest.raises(ValueError, match="подтверждение"):
        core.add_items(
            list_id,
            1,
            ["молоко"],
            expected_title="Покупки",
            request_id="a" * 32,
        )

    assert contents(list_id) == []
