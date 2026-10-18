"""Проверка моста внутри общего барьера NPCore."""
import asyncio
from types import SimpleNamespace as S
from telegram.ext import ApplicationHandlerStop
import access_gate
import topic_bridge


def test_bridge_does_not_expose_bot_commands(monkeypatch):
    monkeypatch.setattr(access_gate, "is_allowed", lambda *args: False)
    monkeypatch.setattr(access_gate, "_bday_guest", lambda *args: False)
    calls = []

    async def copy_message(**kwargs):
        calls.append(kwargs)

    async def check(chat_id, topic_id, text):
        message = S(chat_id=chat_id, message_thread_id=topic_id,
                    message_id=2, text=text, from_user=S(is_bot=False),
                    sender_chat=None, is_automatic_forward=False,
                    has_protected_content=False)
        update = S(message=message, effective_message=message,
                   effective_chat=S(id=chat_id, type="supergroup"),
                   effective_user=S(id=987654321),
                   callback_query=None, inline_query=None)
        context = S(bot=S(copy_message=copy_message),
                    application=S(bot_data={}))
        try:
            await access_gate.gate(update, context)
        except ApplicationHandlerStop:
            return
        assert False, "Access gate must stop unregistered users"

    async def run():
        await check(topic_bridge.GUEST_CHAT, None, "Привет")
        await check(topic_bridge.GUEST_CHAT, None, "/backup")
        await check(topic_bridge.MAIN_CHAT, topic_bridge.MAIN_TOPIC, "Ответ")
        await check(topic_bridge.MAIN_CHAT, topic_bridge.MAIN_TOPIC + 1, "Секрет")

    asyncio.run(run())
    assert len(calls) == 2
    assert calls[0]["chat_id"] == topic_bridge.MAIN_CHAT
    assert calls[1]["chat_id"] == topic_bridge.GUEST_CHAT
