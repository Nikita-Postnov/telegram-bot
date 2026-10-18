"""Регрессии зеркалирования карточек NPCore в закрытую группу."""
import asyncio
from types import SimpleNamespace as NS

import pytest

import shared_addon as shared
import topic_bridge as bridge
import topic_bridge_cards as cards


def keyboard():
    def button(text, data):
        return NS(text=text, callback_data=data)
    return NS(inline_keyboard=[
        [button("⬜️ Зубная паста", "sh:d:12:1:3")],
        [button("☑️ Завершено", "sh:d:13:0:3")],
        [button("🔄", "sh:open:3"), button("🔕", "sh:mute:3:1")],
        [button("➕ Позвать", "sh:who:3")],
    ])


def test_card_includes_inline_item_labels_but_no_admin_controls():
    result = cards.card_text("🛒 <b>Покупки</b>\nОсталось: 1 из 2", keyboard())
    assert "<b>Покупки</b>" in result
    assert "⬜️ Зубная паста" in result
    assert "☑️ Завершено" in result
    assert "🔄" not in result
    assert "Позвать" not in result
    assert cards.card_text("Обычное сообщение", None) == "Обычное сообщение"


class Bot:
    def __init__(self):
        self.sent = []
        self.edited = []
        self.count = 100

    async def send_message(self, chat_id, text, **kwargs):
        self.count += 1
        self.sent.append((chat_id, text, kwargs))
        return NS(message_id=self.count)

    async def edit_message_text(self, **kwargs):
        self.edited.append(kwargs)
        return True


def test_mirror_persists_and_updates_one_guest_card(tmp_path):
    async def scenario():
        bot = Bot()
        path = tmp_path / "bridge.sqlite3"
        await cards.mirror_card(bot, 9, "🛒 Покупки", keyboard(), db_path=path)
        assert len(bot.sent) == 1
        assert bot.sent[0][0] == bridge.GUEST_CHAT
        await cards.mirror_card(bot, 9, "🛒 Покупки", keyboard(), db_path=path)
        assert len(bot.sent) == 1
        await cards.mirror_card(bot, 9, "🛒 Покупки\nИзменено", keyboard(), db_path=path)
        assert len(bot.sent) == 1
        assert len(bot.edited) == 1
        assert bot.edited[0]["message_id"] == 101
        assert bot.edited[0]["chat_id"] == bridge.GUEST_CHAT
        assert path.exists()
        assert len(await asyncio.to_thread(cards._get, 9, path)) == 2
    asyncio.run(scenario())


def test_owner_reply_is_mirrored_and_regular_user_reply_is_not(tmp_path, monkeypatch):
    monkeypatch.setattr(cards, "_location", lambda: tmp_path / "map.sqlite3")

    async def scenario():
        bot = Bot()
        context = NS(bot=bot)
        owner = NS(effective_user=NS(id=shared.OWNER_ID))
        result = await shared._reply(owner, context, "<b>Покупки</b>", reply_markup=keyboard())
        assert result.message_id == 101
        assert len(bot.sent) == 2
        assert bot.sent[0][0] == shared.OWNER_CHAT
        assert bot.sent[0][2]["message_thread_id"] == shared.OWNER_THREAD
        assert bot.sent[1][0] == bridge.GUEST_CHAT

        responses = []
        async def answer(text, **kwargs):
            responses.append((text, kwargs))
            return NS(message_id=500)
        guest = NS(effective_user=NS(id=54321),
                   effective_message=NS(reply_text=answer))
        await shared._reply(guest, context, "Личное")
        assert len(bot.sent) == 2
        assert len(responses) == 1
    asyncio.run(scenario())


def test_edit_updates_existing_mirror_without_posting_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(cards, "_location", lambda: tmp_path / "map.sqlite3")

    async def scenario():
        bot = Bot()
        context = NS(bot=bot)
        owner = NS(effective_user=NS(id=shared.OWNER_ID))
        await shared._reply(owner, context, "🛒 <b>Покупки</b>", reply_markup=keyboard())
        edited = []
        async def edit(text, **kwargs):
            edited.append((text, kwargs))
        message = NS(chat=NS(id=shared.OWNER_CHAT),
                     message_thread_id=shared.OWNER_THREAD,
                     message_id=101)
        query = NS(from_user=NS(id=shared.OWNER_ID),
                   message=message,
                   edit_message_text=edit)
        await shared._edit(query, "🛒 <b>Покупки</b>\nОсталось: 0", keyboard(), context)
        assert len(edited) == 1
        assert len(bot.sent) == 2
        assert len(bot.edited) == 1
        assert bot.edited[0]["message_id"] == 102
    asyncio.run(scenario())
