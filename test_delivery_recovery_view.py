from types import SimpleNamespace

import pytest

import delivery_recovery_addon as recovery


def test_status_button_opens_diagnostics():
    kb = recovery.status_keyboard()
    assert kb.inline_keyboard[0][0].callback_data == "dlv:open"


def test_rejects_other_chat():
    query = SimpleNamespace(
        message=SimpleNamespace(
            chat=SimpleNamespace(
                id=-1001234, type="supergroup"
            ),
        ),
        from_user=SimpleNamespace(id=123),
    )
    update = SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=123),
    )
    assert recovery._private_owner(update) is False


def test_rejects_other_user():
    query = SimpleNamespace(
        message=SimpleNamespace(
            chat=SimpleNamespace(id=123, type="private"),
        ),
        from_user=SimpleNamespace(id=456),
    )
    update = SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=123),
    )
    assert recovery._private_owner(update) is False


def test_accepts_private_owner():
    query = SimpleNamespace(
        message=SimpleNamespace(
            chat=SimpleNamespace(id=123, type="private"),
        ),
        from_user=SimpleNamespace(id=123),
    )
    update = SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=123),
    )
    assert recovery._private_owner(update) is True


def test_view_has_no_recovery_callback():
    kb = recovery.status_keyboard()
    values = [
        button.callback_data
        for row in kb.inline_keyboard
        for button in row
    ]
    assert all(
        not value.startswith("dlv:confirm:")
        for value in values
    )
