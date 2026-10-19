#НП: Проверяем завершение голосового маршрута при ошибках.
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import voice_addon
import voice_suggest


def run(coro):
    return asyncio.run(coro)


def voice_fixture():
    message = SimpleNamespace(
        voice=SimpleNamespace(file_id="test", duration=3),
        message_thread_id=None,
        reply_text=AsyncMock(),
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=111),
        message=message,
    )
    tg_file = SimpleNamespace(download_to_drive=AsyncMock())
    context = SimpleNamespace(
        bot=SimpleNamespace(get_file=AsyncMock(return_value=tg_file)),
        bot_data={},
        user_data={},
        application=SimpleNamespace(bot_data={}),
    )
    status = SimpleNamespace(
        edit_text=AsyncMock(),
        delete=AsyncMock(),
    )
    return update, context, status


def test_suggest_failure_does_not_auto_execute():
    #НП: Ошибка черновиков останавливает голосовой маршрут.
    update, context, status = voice_fixture()

    with (
        patch.object(voice_addon, "_allowed", return_value=True),
        patch("silent_threads.is_silent", return_value=False),
        patch.object(
            voice_addon, "_safe_reply_text",
            new=AsyncMock(return_value=status),
        ),
        patch.object(
            voice_addon, "_safe_send_or_edit",
            new=AsyncMock(return_value=status),
        ) as send,
        patch.object(
            voice_addon, "_transcribe",
            new=AsyncMock(return_value="напомни завтра позвонить"),
        ),
        patch.object(
            voice_suggest, "voice_mode",
            return_value="suggest",
        ),
        patch.object(
            voice_suggest, "handle_suggest",
            new=AsyncMock(side_effect=RuntimeError("AI unavailable")),
        ),
        patch(
            "macros_addon.try_execute_macro",
            new=AsyncMock(),
        ) as macro,
    ):
        run(voice_addon.on_voice(update, context))

    macro.assert_not_awaited()
    assert any(
        "Не удалось обработать" in str(call)
        for call in send.await_args_list
    )


def test_suggest_success_does_not_auto_execute():
    #НП: Успешный suggest тоже не запускает макросы.
    update, context, status = voice_fixture()

    with (
        patch.object(voice_addon, "_allowed", return_value=True),
        patch("silent_threads.is_silent", return_value=False),
        patch.object(
            voice_addon, "_safe_reply_text",
            new=AsyncMock(return_value=status),
        ),
        patch.object(
            voice_addon, "_safe_send_or_edit",
            new=AsyncMock(return_value=status),
        ),
        patch.object(
            voice_addon, "_transcribe",
            new=AsyncMock(return_value="напомни завтра позвонить"),
        ),
        patch.object(voice_suggest, "voice_mode", return_value="suggest"),
        patch.object(
            voice_suggest, "handle_suggest", new=AsyncMock()
        ) as suggest,
        patch(
            "macros_addon.try_execute_macro",
            new=AsyncMock(),
        ) as macro,
    ):
        run(voice_addon.on_voice(update, context))

    suggest.assert_awaited_once()
    macro.assert_not_awaited()


def test_pending_voice_error_does_not_execute_macro():
    #НП: Ошибка /q не превращает напоминание в другую команду.
    update, context, status = voice_fixture()
    context.user_data["quick_voice_pending"] = {
        "chat_id": 100,
        "thread_id": None,
        "at": 100,
    }

    with (
        patch.object(voice_addon, "_allowed", return_value=True),
        patch("silent_threads.is_silent", return_value=False),
        patch.object(
            voice_addon, "_safe_reply_text",
            new=AsyncMock(return_value=status),
        ),
        patch.object(
            voice_addon, "_safe_send_or_edit",
            new=AsyncMock(return_value=status),
        ) as send,
        patch.object(
            voice_addon, "_transcribe",
            new=AsyncMock(return_value="завтра позвонить"),
        ),
        patch.object(
            voice_suggest, "voice_mode",
            return_value="auto",
        ),
        patch(
            "macros_addon.try_execute_macro",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "voice_rem_reply.try_rem_reply_voice",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "semantic_addon.maybe_handle_search",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "rem_handlers._ai_parse_reminder",
            new=AsyncMock(side_effect=RuntimeError("AI unavailable")),
        ),
    ):
        run(voice_addon.on_voice(update, context))

    assert "quick_voice_pending" not in context.user_data
    assert any(
        "Не удалось подготовить" in str(call)
        for call in send.await_args_list
    )
