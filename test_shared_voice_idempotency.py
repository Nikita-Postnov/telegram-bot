"""Повторные запросы адресного добавления."""

import pytest

from test_shared_atomic_voice import shared


def guarded(list_id, key, text="молоко"):
    import shared_core as core

    return core.add_items(
        list_id, 1, [text], None, None,
        "Покупки", 2, "Соня", key,
    )


def items(list_id):
    import shared_core as core

    return core.list_detail(list_id, 1)["items"]


def test_same_key_does_not_duplicate(shared):
    list_id, _ = shared

    first = guarded(list_id, "a" * 32)
    second = guarded(list_id, "a" * 32)

    assert first == second
    assert len(items(list_id)) == 1


def test_different_keys_create_separate_items(shared):
    list_id, _ = shared

    guarded(list_id, "a" * 32)
    guarded(list_id, "b" * 32)

    assert len(items(list_id)) == 2


def test_changed_text_with_same_key_rejected(shared):
    list_id, _ = shared

    guarded(list_id, "a" * 32)

    with pytest.raises(ValueError, match="ключ"):
        guarded(list_id, "a" * 32, "хлеб")

    assert len(items(list_id)) == 1


def test_missing_key_rejected_without_insert(shared):
    list_id, _ = shared
    import shared_core as core

    with pytest.raises(ValueError, match="подтверждение"):
        core.add_items(
            list_id, 1, ["молоко"], None, None,
            "Покупки", 2, "Соня",
        )

    assert items(list_id) == []


def test_malformed_key_rejected(shared):
    list_id, _ = shared

    with pytest.raises(ValueError, match="подтверждение"):
        guarded(list_id, "incorrect")

    assert items(list_id) == []


def test_existing_manual_add_still_works(shared):
    list_id, _ = shared
    import shared_core as core

    core.add_items(list_id, 1, ["хлеб"])
    assert len(items(list_id)) == 1
