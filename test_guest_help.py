"""
test_guest_help.py — проверка развилки /help: владельцу полная справка
(страницы), гостю/постороннему — короткий гостевой текст _GUEST_HELP.
"""
from __future__ import annotations

import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, "/root/telegram_bot")

import bot_commands
from config import _OWNER_ID


def _make_update(user_id):
    """Лёгкий мок update с заданным effective_user.id и асинхронным reply_text."""
    upd = MagicMock()
    upd.effective_user.id = user_id
    msg = MagicMock()
    msg.reply_text = AsyncMock()
    upd.message = msg
    upd.effective_message = msg
    return upd, msg


@pytest.mark.asyncio
async def test_owner_gets_full_help_pages():
    upd, msg = _make_update(_OWNER_ID)
    ctx = MagicMock()
    ctx.bot_data = {}
    # подменяем _send_help_page, чтобы поймать, что владелец идёт по этому пути
    with patch.object(bot_commands, "_send_help_page", new=AsyncMock()) as send_pages:
        await bot_commands.cmd_help(upd, ctx)
    send_pages.assert_awaited_once()           # владелец -> страницы
    msg.reply_text.assert_not_called()         # гостевой текст НЕ отправлялся


@pytest.mark.asyncio
async def test_guest_gets_guest_help():
    upd, msg = _make_update(999999999)  # не владелец
    ctx = MagicMock()
    ctx.bot_data = {}
    with patch.object(bot_commands, "_send_help_page", new=AsyncMock()) as send_pages:
        await bot_commands.cmd_help(upd, ctx)
    send_pages.assert_not_awaited()            # НЕ страницы
    msg.reply_text.assert_awaited_once()       # отправлен гостевой текст
    sent = msg.reply_text.await_args.args[0]
    assert sent == bot_commands._GUEST_HELP
    assert "гостевой доступ" in sent.lower()
    # в гостевой справке НЕТ команд заметок/напоминаний
    assert "/note" not in sent
    assert "/rem" not in sent


def test_guest_help_mentions_only_birthday_and_id():
    txt = bot_commands._GUEST_HELP
    assert "/birthdays" in txt
    assert "/birthday_add" in txt
    assert "/id" in txt
    # не должно быть чувствительных разделов
    for forbidden in ("/search", "/list", "/gpt", "/todo", "/dump"):
        assert forbidden not in txt
