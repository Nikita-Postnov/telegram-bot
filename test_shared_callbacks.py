import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update, User
from telegram.ext import Application, CallbackQueryHandler, ExtBot
from telegram.request import HTTPXRequest

import bot_callbacks
import config
import shared_addon
import shared_core


OWNER = 101
INVITEE = 202
OTHER = 303
BLOCKED = 404


@pytest.fixture
def storage(tmp_path, monkeypatch):
    database = tmp_path / "shared.db"
    registry = tmp_path / "users.json"
    registry.write_text(json.dumps({str(OWNER): {"name": "Owner"},
                                    str(INVITEE): {"name": "Invitee"},
                                    str(OTHER): {"name": "Other"}}), encoding="utf-8")
    monkeypatch.setattr(config, "DB_PATH", database)
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(shared_core, "DB_PATH", database)
    monkeypatch.setattr(shared_core, "USERS_PATH", registry)
    allowed = lambda uid, data: uid in (OWNER, INVITEE, OTHER)
    monkeypatch.setattr(config, "is_allowed", allowed)
    monkeypatch.setattr(shared_addon, "is_allowed", allowed)
    shared_core.init_db()
    return database


@pytest.fixture
def offline_bot(monkeypatch):
    async def initialize(bot):
        bot._bot_user = User(909, "Test bot", is_bot=True, username="test_bot")
        bot._initialized = True

    async def shutdown(bot):
        bot._initialized = False

    async def forbidden_request(*args, **kwargs):
        raise AssertionError("Tests must not contact Telegram")

    monkeypatch.setattr(ExtBot, "initialize", initialize)
    monkeypatch.setattr(ExtBot, "shutdown", shutdown)
    monkeypatch.setattr(HTTPXRequest, "do_request", forbidden_request)
    answers = AsyncMock(return_value=True)
    edits = AsyncMock(return_value=True)
    monkeypatch.setattr(ExtBot, "answer_callback_query", answers)
    monkeypatch.setattr(ExtBot, "edit_message_text", edits)
    return ExtBot("909:offline-test-token"), answers, edits


def _generic_group():
    source = Path(__file__).with_name("bot.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "add_handler" or not node.args:
            continue
        handler = node.args[0]
        if (isinstance(handler, ast.Call) and isinstance(handler.func, ast.Name)
                and handler.func.id == "CallbackQueryHandler" and handler.args
                and isinstance(handler.args[0], ast.Name) and handler.args[0].id == "on_callback"):
            return next((ast.literal_eval(value.value) for value in node.keywords
                         if value.arg == "group"), 0)
    raise AssertionError("Production generic callback registration not found")


def _update(bot, uid, data):
    return Update.de_json({"update_id": 1, "callback_query": {
        "id": "test-callback", "chat_instance": "test-chat", "data": data,
        "from": {"id": uid, "first_name": "Test user", "is_bot": False},
        "message": {"message_id": 1, "date": 1, "text": "Old invitation",
                    "chat": {"id": uid, "type": "private"}}}}, bot)


def _dispatch(offline_bot, uid, *buttons):
    bot, answers, edits = offline_bot
    errors = []

    async def run():
        app = Application.builder().bot(bot).updater(None).job_queue(None).build()
        app.bot_data["db"] = SimpleNamespace()
        app.add_handler(CallbackQueryHandler(bot_callbacks.on_callback), group=_generic_group())
        shared_addon.register(app)

        async def collect_error(update, context):
            errors.append(context.error)

        app.add_error_handler(collect_error)
        async with app:
            for button in buttons:
                await app.process_update(_update(bot, uid, button))

    asyncio.run(run())
    assert errors == []
    return [call.kwargs.get("text") or "" for call in answers.await_args_list], edits


def _invite():
    list_id = shared_core.create_list(OWNER, "Test list")
    shared_core.invite(list_id, OWNER, INVITEE)
    return list_id


def test_shared_registration_precedes_generic_callback(storage, offline_bot):
    bot, _, _ = offline_bot
    app = Application.builder().bot(bot).updater(None).job_queue(None).build()
    app.add_handler(CallbackQueryHandler(bot_callbacks.on_callback), group=_generic_group())
    shared_addon.register(app)
    groups = [group for group, handlers in app.handlers.items()
              if any(handler.callback == shared_addon.cb_shared for handler in handlers)]
    assert len(groups) == 1 and groups[0] < _generic_group()


def test_old_invitation_accepts_through_real_dispatcher(storage, offline_bot):
    list_id = _invite()
    answers, edits = _dispatch(offline_bot, INVITEE, f"sh:acc:{list_id}")
    assert answers == ["Ты в списке"]
    assert edits.await_count == 1
    assert shared_core.list_detail(list_id, INVITEE)["role"] == "editor"
    with shared_core._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM shared_events WHERE action='join'").fetchone()[0] == 1


def test_accepting_twice_is_idempotent(storage, offline_bot):
    list_id = _invite()
    answers, _ = _dispatch(offline_bot, INVITEE, f"sh:acc:{list_id}", f"sh:acc:{list_id}")
    assert answers == ["Ты в списке", "Ты уже в этом списке"]
    with shared_core._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM shared_events WHERE action='join'").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM shared_members WHERE uid=?", (INVITEE,)).fetchone()[0] == 1


def test_decline_and_repeat_do_not_join(storage, offline_bot):
    list_id = _invite()
    answers, edits = _dispatch(offline_bot, INVITEE, f"sh:dec:{list_id}", f"sh:dec:{list_id}")
    assert answers == ["Отказался", "Приглашение уже обработано или больше не действует"]
    assert edits.await_count == 1
    assert shared_core.lists_for(INVITEE) == {"lists": [], "invites": []}


def test_decline_after_accept_does_not_remove_member(storage, offline_bot):
    list_id = _invite()
    answers, _ = _dispatch(offline_bot, INVITEE, f"sh:acc:{list_id}", f"sh:dec:{list_id}")
    assert answers[-1] == "Ты уже в списке. Отказ от приглашения не удаляет участника"
    assert shared_core.list_detail(list_id, INVITEE)["role"] == "editor"


@pytest.mark.parametrize("uid", [OTHER, BLOCKED])
def test_someone_elses_invitation_cannot_grant_access(storage, offline_bot, uid):
    list_id = _invite()
    answers, edits = _dispatch(offline_bot, uid, f"sh:acc:{list_id}")
    assert answers and "Неизвестное действие" not in " ".join(answers)
    assert len(answers) == 1
    assert edits.await_count == 0
    with pytest.raises(shared_core.AccessDenied):
        shared_core.list_detail(list_id, uid)
    assert len(shared_core.lists_for(INVITEE)["invites"]) == 1


@pytest.mark.parametrize("invalidated", ["archived", "revoked", "deleted"])
def test_unavailable_invitation_is_not_accepted(storage, offline_bot, invalidated):
    list_id = _invite()
    if invalidated == "archived":
        shared_core.archive_list(list_id, OWNER)
    elif invalidated == "revoked":
        shared_core.remove_member(list_id, OWNER, INVITEE)
    else:
        with shared_core._connect() as connection:
            connection.execute("DELETE FROM shared_lists WHERE id=?", (list_id,))
    answers, edits = _dispatch(offline_bot, INVITEE, f"sh:acc:{list_id}")
    assert answers == ["Приглашение уже обработано или больше не действует"]
    assert edits.await_count == 0


@pytest.mark.parametrize("button", ["sh:acc", "sh:dec:", "sh:acc:bad", "sh:acc:-1",
                                     "sh:acc:0", "sh:acc:1:extra", "sh:acc:１２"])
def test_malformed_invitation_reports_error_without_mutation(storage, offline_bot, button):
    _invite()
    answers, edits = _dispatch(offline_bot, INVITEE, button)
    assert answers == ["Некорректное приглашение"]
    assert edits.await_count == 0
    assert len(shared_core.lists_for(INVITEE)["invites"]) == 1


def test_other_shared_buttons_are_not_answered_by_generic_handler(storage, offline_bot):
    list_id = _invite()
    shared_core.respond_invite(list_id, INVITEE, True)
    item_id = shared_core.add_items(list_id, OWNER, ["Test item"])[0]
    answers, edits = _dispatch(offline_bot, INVITEE, f"sh:open:{list_id}",
                              f"sh:d:{item_id}:1:{list_id}", "sh:all")
    assert answers == ["", "✓", ""]
    assert edits.await_count == 3
    assert shared_core.list_detail(list_id, INVITEE)["items"][0]["done"]


def test_invite_notification_keeps_existing_callback_format(storage):
    list_id = _invite()
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(shared_addon._tick(context))
    keyboard = context.bot.send_message.await_args.kwargs["reply_markup"]
    assert [button.callback_data for button in keyboard.inline_keyboard[0]] == [
        f"sh:acc:{list_id}", f"sh:dec:{list_id}"]
