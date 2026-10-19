#НП: Проверяем подтверждение напоминаний без реальной базы и Telegram.
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import voice_reminder_confirm as C


def run(coro):
    return asyncio.run(coro)


def fixture():
    now = int(datetime.now().timestamp())
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        reply_text=AsyncMock(),
        message_thread_id=None,
    )
    update = SimpleNamespace(effective_message=message)
    context = SimpleNamespace(
        user_data={},
        bot_data={},
        application=SimpleNamespace(bot_data={}),
    )
    return now, update, context, message


def test_draft_does_not_create():
    now, update, context, message = fixture()

    run(C.show_draft(
        update, context,
        text="сделать тест",
        fire_ts=now + 3600,
        chat_id=100,
    ))

    assert C.DRAFT_KEY in context.user_data
    message.reply_text.assert_awaited_once()

    keyboard = message.reply_text.call_args.kwargs["reply_markup"]
    assert len(keyboard.inline_keyboard) == 3


def test_expired_draft_rejected():
    now, update, context, message = fixture()

    with pytest.raises(ValueError):
        run(C.show_draft(
            update, context,
            text="тест",
            fire_ts=now - 60,
            chat_id=100,
        ))


def test_html_escaping():
    draft = {
        "text": "<script>",
        "fire_ts": int(datetime.now().timestamp()) + 3600,
        "tz": "Europe/Moscow",
    }
    result = C._render(draft)
    assert "&lt;script&gt;" in result
    assert "<script>" not in result


def test_cancel_does_not_create():
    now, update, context, message = fixture()

    run(C.show_draft(
        update, context,
        text="тест",
        fire_ts=now + 3600,
        chat_id=100,
    ))

    token = context.user_data[C.DRAFT_KEY]["token"]
    q = SimpleNamespace(
        data=f"vrconfirm:cancel:{token}",
        from_user=SimpleNamespace(id=1),
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update.callback_query = q

    with patch.object(C, "is_allowed", return_value=True):
        run(C.on_callback(update, context))

    assert C.DRAFT_KEY not in context.user_data
    q.edit_message_text.assert_awaited_once()


def test_create_twice_only_one_database_write():
    now, update, context, message = fixture()

    run(C.show_draft(
        update, context,
        text="тест",
        fire_ts=now + 3600,
        chat_id=100,
    ))

    token = context.user_data[C.DRAFT_KEY]["token"]
    db = SimpleNamespace(add_once_confirmed=AsyncMock(return_value=123))
    context.application.bot_data["db"] = db

    q = SimpleNamespace(
        data=f"vrconfirm:create:{token}",
        from_user=SimpleNamespace(id=1),
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update.callback_query = q

    with (
        patch.object(C, "is_allowed", return_value=True),
        patch.object(C, "wake_poller", new_callable=AsyncMock),
    ):
        run(C.on_callback(update, context))
        run(C.on_callback(update, context))

    assert db.add_once_confirmed.await_count == 1


def test_edit_requests_corrected_text():
    now, update, context, message = fixture()

    run(C.show_draft(
        update, context,
        text="тест",
        fire_ts=now + 3600,
        chat_id=100,
    ))

    token = context.user_data[C.DRAFT_KEY]["token"]
    q = SimpleNamespace(
        data=f"vrconfirm:edit:{token}",
        from_user=SimpleNamespace(id=1),
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update.callback_query = q

    with patch.object(C, "is_allowed", return_value=True):
        run(C.on_callback(update, context))

    assert context.user_data[C.EDIT_KEY] == token
    q.edit_message_text.assert_awaited_once()


def test_old_button_does_not_replace_created_message():
    #НП: Повторное нажатие сохраняет итоговую карточку.
    now, update, context, message = fixture()
    run(C.show_draft(
        update, context, text="тест",
        fire_ts=now + 3600, chat_id=100,
    ))
    token = context.user_data[C.DRAFT_KEY]["token"]
    db = SimpleNamespace(add_once_confirmed=AsyncMock(return_value=123))
    context.application.bot_data["db"] = db

    q = SimpleNamespace(
        data=f"vrconfirm:create:{token}",
        from_user=SimpleNamespace(id=1),
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update.callback_query = q

    with (
        patch.object(C, "is_allowed", return_value=True),
        patch.object(C, "wake_poller", new_callable=AsyncMock),
    ):
        run(C.on_callback(update, context))
        run(C.on_callback(update, context))

    assert db.add_once_confirmed.await_count == 1
    assert q.edit_message_text.await_count == 1


def test_scheduler_failure_does_not_create_duplicate():
    #НП: Ошибка планировщика после записи не возвращает черновик.
    now, update, context, message = fixture()
    run(C.show_draft(
        update, context, text="тест",
        fire_ts=now + 3600, chat_id=100,
    ))
    token = context.user_data[C.DRAFT_KEY]["token"]
    db = SimpleNamespace(add_once_confirmed=AsyncMock(return_value=456))
    context.application.bot_data["db"] = db

    q = SimpleNamespace(
        data=f"vrconfirm:create:{token}",
        from_user=SimpleNamespace(id=1),
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update.callback_query = q

    with (
        patch.object(C, "is_allowed", return_value=True),
        patch.object(
            C, "wake_poller", new_callable=AsyncMock,
            side_effect=RuntimeError("scheduler unavailable"),
        ),
    ):
        run(C.on_callback(update, context))
        run(C.on_callback(update, context))

    assert db.add_once_confirmed.await_count == 1
    assert C.DRAFT_KEY not in context.user_data
    assert q.edit_message_text.await_count == 1


def test_edit_from_other_chat_is_ignored():
    #НП: Исправление принимается только из исходного чата.
    now, update, context, message = fixture()
    run(C.show_draft(
        update, context, text="исходный текст",
        fire_ts=now + 3600, chat_id=100,
    ))
    draft = context.user_data[C.DRAFT_KEY]
    context.user_data[C.EDIT_KEY] = draft["token"]

    other_message = SimpleNamespace(
        text="завтра другой текст",
        reply_text=AsyncMock(),
    )
    other_update = SimpleNamespace(
        message=other_message,
        effective_chat=SimpleNamespace(id=200),
    )

    run(C.on_edit_text(other_update, context))

    assert context.user_data[C.DRAFT_KEY]["text"] == "исходный текст"
    other_message.reply_text.assert_not_awaited()


def test_npcore4_database_failure():
    #НП: Ошибка базы не создаёт напоминание и сохраняет черновик.
    now, update, context, message = fixture()
    run(C.show_draft(
        update, context, text="тест",
        fire_ts=now + 3600, chat_id=100,
    ))
    token = context.user_data[C.DRAFT_KEY]["token"]
    db = SimpleNamespace(
        add_once_confirmed=AsyncMock(side_effect=RuntimeError("sqlite unavailable"))
    )
    context.application.bot_data["db"] = db
    q = SimpleNamespace(
        data=f"vrconfirm:create:{token}",
        from_user=SimpleNamespace(id=1),
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update.callback_query = q

    with patch.object(C, "is_allowed", return_value=True):
        run(C.on_callback(update, context))

    assert db.add_once_confirmed.await_count == 1
    assert context.user_data[C.DRAFT_KEY]["token"] == token
    assert "Не удалось сохранить" in q.edit_message_text.call_args.args[0]


def test_npcore4_expired_callback():
    #НП: Истёкшая карточка не создаёт запись и удаляет черновик.
    now, update, context, message = fixture()
    run(C.show_draft(
        update, context, text="тест",
        fire_ts=now + 3600, chat_id=100,
    ))
    draft = context.user_data[C.DRAFT_KEY]
    draft["created_at"] = now - C.TTL - 1
    token = draft["token"]

    db = SimpleNamespace(add_once_confirmed=AsyncMock(return_value=123))
    context.application.bot_data["db"] = db
    q = SimpleNamespace(
        data=f"vrconfirm:create:{token}",
        from_user=SimpleNamespace(id=1),
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update.callback_query = q

    with patch.object(C, "is_allowed", return_value=True):
        run(C.on_callback(update, context))

    db.add_once_confirmed.assert_not_awaited()
    assert C.DRAFT_KEY not in context.user_data
    assert "истёк" in q.edit_message_text.call_args.args[0]
