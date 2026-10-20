from types import SimpleNamespace

import pytest
import _testkit as K


@pytest.fixture
def env(tmp_path):
    e = K.BotEnv(tmp_path)
    yield e
    e.close()


def run_status(env, monkeypatch, *, chat_type, chat_id,
               user_id, issue_count):
    import manage_handlers

    messages = []
    markups = []
    calls = []

    db = env.app.bot_data["db"]

    async def count_issues(uid):
        calls.append(uid)
        return issue_count

    async def send(update, context, text, *, reply_markup=None):
        messages.append(text)
        markups.append(reply_markup)

    monkeypatch.setattr(
        db, "count_delivery_issues", count_issues
    )
    async def count_pending(uid):
        return 0

    monkeypatch.setattr(
        db, "count_pending_delivery_recoveries", count_pending
    )

    async def count_uncertain(uid):
        return 0

    monkeypatch.setattr(
        db, "count_uncertain_delivery_recoveries", count_uncertain
    )
    monkeypatch.setattr(
        manage_handlers, "send_to_context", send
    )

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(
            id=chat_id, type=chat_type
        ),
        effective_user=SimpleNamespace(id=user_id),
    )

    context = SimpleNamespace(application=env.app)

    env.loop.run_until_complete(
        manage_handlers.cmd_status(update, context)
    )

    assert len(messages) == 1
    if chat_type == "private" and chat_id == user_id and issue_count:
        assert markups[0] is not None
        assert (
            markups[0].inline_keyboard[0][0].callback_data
            == "dlv:open"
        )
    else:
        assert markups[0] is None

    return messages[0], calls


def test_private_status_displays_issue_count(env, monkeypatch):
    text, calls = run_status(
        env, monkeypatch,
        chat_type="private",
        chat_id=K.O,
        user_id=K.O,
        issue_count=3,
    )

    assert "Требуют проверки доставки: 3" in text
    assert calls == [K.O]


def test_group_status_does_not_reveal_private_issues(
    env, monkeypatch
):
    text, calls = run_status(
        env, monkeypatch,
        chat_type="supergroup",
        chat_id=-100123456789,
        user_id=K.O,
        issue_count=8,
    )

    assert "Требуют проверки доставки" not in text
    assert calls == []


def test_private_status_without_issues(env, monkeypatch):
    text, calls = run_status(
        env, monkeypatch,
        chat_type="private",
        chat_id=K.O,
        user_id=K.O,
        issue_count=0,
    )

    assert "Статус бота" in text
    assert "Требуют проверки доставки" not in text
    assert calls == [K.O]


def test_private_status_displays_more_than_fifty(
    env, monkeypatch
):
    text, calls = run_status(
        env, monkeypatch,
        chat_type="private",
        chat_id=K.O,
        user_id=K.O,
        issue_count=75,
    )

    assert "Требуют проверки доставки: 75" in text
    assert calls == [K.O]
