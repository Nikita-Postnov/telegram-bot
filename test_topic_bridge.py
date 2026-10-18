"""Проверки связи закрытой группы с единственным топиком NPCore."""
import asyncio
from types import SimpleNamespace as NS

import topic_bridge as b


def msg(chat, thread=None, text="Привет", **kw):
    data = dict(
        chat_id=chat, message_thread_id=thread, message_id=42,
        from_user=NS(is_bot=False), sender_chat=None,
        is_automatic_forward=False, has_protected_content=False,
        text=text, photo=None, video=None, document=None,
        voice=None, audio=None, animation=None, video_note=None, sticker=None,
    )
    data.update(kw)
    return NS(**data)


def test_only_exact_pair_is_connected():
    assert b.target(msg(b.GUEST_CHAT)) == (b.MAIN_CHAT, b.MAIN_TOPIC)
    assert b.target(msg(b.MAIN_CHAT, b.MAIN_TOPIC)) == (b.GUEST_CHAT, None)
    assert b.target(msg(b.MAIN_CHAT, 1)) is None
    assert b.target(msg(b.MAIN_CHAT, 14709)) is None
    assert b.target(msg(b.MAIN_CHAT)) is None
    assert b.target(msg(b.GUEST_CHAT, 999)) is None
    assert b.target(msg(-100123, b.MAIN_TOPIC)) is None


def test_content_and_sender_filter():
    assert b.eligible(msg(b.GUEST_CHAT))
    assert b.eligible(msg(b.GUEST_CHAT, text=None, photo=[object()]))
    assert not b.eligible(msg(b.GUEST_CHAT, text="/rem hello"))
    assert not b.eligible(msg(b.GUEST_CHAT, text=" /help"))
    assert not b.eligible(msg(b.GUEST_CHAT, text=None))
    assert not b.eligible(msg(b.GUEST_CHAT, from_user=NS(is_bot=True)))
    assert not b.eligible(msg(b.GUEST_CHAT, from_user=None))
    assert not b.eligible(msg(b.GUEST_CHAT, sender_chat=object()))
    assert not b.eligible(msg(b.GUEST_CHAT, is_automatic_forward=True))
    assert not b.eligible(msg(b.GUEST_CHAT, has_protected_content=True))


class Recorder:
    def __init__(self):
        self.calls = []

    async def copy_message(self, **kw):
        self.calls.append(kw)


def test_relay_one_copy_per_direction_and_no_other_topics():
    async def run():
        bot = Recorder()
        context = NS(bot=bot)
        await b.relay(NS(message=msg(b.GUEST_CHAT)), context)
        await b.relay(NS(message=msg(b.MAIN_CHAT, b.MAIN_TOPIC)), context)
        await b.relay(NS(message=msg(b.MAIN_CHAT, b.MAIN_TOPIC + 1)), context)
        await b.relay(NS(message=msg(b.GUEST_CHAT, text="/start")), context)
        await b.relay(NS(message=msg(b.GUEST_CHAT, from_user=NS(is_bot=True))), context)
        assert bot.calls == [
            dict(chat_id=b.MAIN_CHAT, from_chat_id=b.GUEST_CHAT,
                 message_id=42, message_thread_id=b.MAIN_TOPIC),
            dict(chat_id=b.GUEST_CHAT, from_chat_id=b.MAIN_CHAT, message_id=42),
        ]
    asyncio.run(run())


def test_edited_messages_are_not_rebroadcast():
    bot = Recorder()
    asyncio.run(b.relay(NS(message=None, edited_message=msg(b.GUEST_CHAT)),
                        NS(bot=bot)))
    assert bot.calls == []
