"""/id through the real access gate: own ID, one owner notification, no extra access."""
import asyncio
import sys
from unittest.mock import AsyncMock

import pytest
from telegram import Bot, Update, User
from telegram.ext import ApplicationBuilder, MessageHandler, filters

sys.path.insert(0, "/root/telegram_bot")
from telegram.ext import CommandHandler
import access_gate as G
import id_addon


class _FakeApp:
    def __init__(self):
        self.handlers = []
    def add_handler(self, handler, group=0):
        self.handlers.append((handler, group))


def test_id_command_registered():
    app = _FakeApp()
    id_addon.register(app)
    cmds = [h for h, _g in app.handlers if isinstance(h, CommandHandler)]
    assert any("id" in h.commands for h in cmds), "команда /id должна быть зарегистрирована"


@pytest.fixture
def id_app(monkeypatch):
    owner = G._OWNER_ID
    monkeypatch.setattr(G, "is_allowed", lambda uid, data: uid in (owner, 222))
    monkeypatch.setattr(G, "_bday_guest", lambda uid: uid == 333)
    app = ApplicationBuilder().token("1:OFFLINE").build()
    G.register(app)
    id_addon.register(app)
    protected = AsyncMock()
    app.add_handler(CommandHandler("backup", protected))
    app.add_handler(CommandHandler("notes", protected))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, protected))
    sends, errors = [], []

    async def send(*args, **kwargs):
        sends.append(kwargs)

    async def error(update, context):
        errors.append(context.error)

    monkeypatch.setattr(Bot, "send_message", send)
    monkeypatch.setattr(type(app.bot), "initialize", lambda self: asyncio.sleep(0))
    app.add_error_handler(error)

    def dispatch(uid, text, chat_id=None, thread_id=None):
        chat_id = uid if chat_id is None else chat_id
        message = {"message_id": 1, "date": 0, "text": text,
                   "chat": {"id": chat_id, "type": "private" if chat_id == uid else "supergroup"},
                   "from": {"id": uid, "is_bot": False, "first_name": "<Nikita>",
                            "last_name": "& Test", "username": "tester"}}
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0,
                                    "length": len(text.split()[0])}]
        if thread_id is not None:
            message["message_thread_id"] = thread_id

        async def run():
            await app.initialize()
            app.bot._bot_user = User(1, "Bot", True, username="my_bot")
            await app.process_update(Update.de_json({"update_id": 1, "message": message}, app.bot))
            await app.shutdown()
        asyncio.run(run())

    return dispatch, sends, protected, errors


@pytest.mark.parametrize("uid", [222, 333, 444])
@pytest.mark.parametrize("command", ["/id", "/id@my_bot"])
def test_id_reaches_handler_and_notifies_owner_once(id_app, uid, command):
    dispatch, sends, protected, errors = id_app
    dispatch(uid, command)
    assert not errors
    assert len(sends) == 2
    assert sends[0]["chat_id"] == uid and str(uid) in sends[0]["text"]
    notice = sends[1]
    assert notice["chat_id"] == G._OWNER_ID
    assert f"<code>{uid}</code>" in notice["text"] and "@tester" in notice["text"]
    assert "&lt;Nikita&gt;" in notice["text"] and "&amp; Test" in notice["text"]
    assert notice["parse_mode"] == "HTML"
    protected.assert_not_awaited()


def test_own_id_does_not_notify_owner(id_app):
    dispatch, sends, protected, errors = id_app
    dispatch(G._OWNER_ID, "/id")
    assert not errors and len(sends) == 1
    assert sends[0]["chat_id"] == G._OWNER_ID
    protected.assert_not_awaited()


@pytest.mark.parametrize("uid", [333, 444])
@pytest.mark.parametrize("text", ["/backup", "/notes", "/ids", "/id_backup", "hello", "id"])
def test_id_exception_does_not_grant_other_access(id_app, uid, text):
    dispatch, sends, protected, errors = id_app
    dispatch(uid, text)
    assert not errors and not sends
    protected.assert_not_awaited()


def test_id_in_group_preserves_chat_and_topic_information(id_app):
    dispatch, sends, protected, errors = id_app
    dispatch(444, "/id@my_bot", chat_id=-1001234567890, thread_id=12)
    assert not errors and len(sends) == 2
    assert sends[0]["chat_id"] == -1001234567890
    assert "-1001234567890" in sends[0]["text"] and "12" in sends[0]["text"]
    assert sends[1]["chat_id"] == G._OWNER_ID
    protected.assert_not_awaited()
