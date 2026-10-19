#НП: Проверяем постоянное хранение черновиков во временной базе.
import asyncio

from db import Db


def draft(token="draft1"):
    return {
        "token": token,
        "chat_id": 100,
        "thread_id": None,
        "text": "позвонить",
        "fire_ts": 2000000000,
        "tz": "Europe/Moscow",
        "created_at": 1900000000,
    }


def test_draft_survives_restart(tmp_path):
    async def scenario():
        path = tmp_path / "test.db"

        db = Db(path)
        await db.init()
        await db.save_voice_draft(111, draft())
        await db.aclose()

        db = Db(path)
        await db.init()
        try:
            saved = await db.get_voice_draft(111, "draft1")
            assert saved["text"] == "позвонить"
            assert saved["chat_id"] == 100
            assert saved["editing"] == 0
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_draft_user_isolation(tmp_path):
    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            await db.save_voice_draft(111, draft())
            assert await db.get_voice_draft(222, "draft1") is None
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_edit_state_and_delete(tmp_path):
    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            await db.save_voice_draft(111, draft())
            await db.set_voice_draft_editing(111, "draft1", True)
            saved = await db.get_voice_draft(111, "draft1")
            assert saved["editing"] == 1

            await db.delete_voice_draft(111, "draft1")
            assert await db.get_voice_draft(111, "draft1") is None
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_telegram_callback_after_restart(tmp_path):
    #НП: Подтверждаем карточку при пустой памяти после перезапуска.
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import voice_reminder_confirm as C

    async def scenario():
        path = tmp_path / "test.db"
        db = Db(path)
        await db.init()

        now = int(datetime.now().timestamp())
        message = SimpleNamespace(
            chat=SimpleNamespace(id=100),
            reply_text=AsyncMock(),
            message_thread_id=None,
        )
        context = SimpleNamespace(
            user_data={},
            bot_data={},
            application=SimpleNamespace(bot_data={"db": db}),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=111),
        )

        try:
            await C.show_draft(
                update, context,
                text="проверка перезапуска",
                fire_ts=now + 3600,
                chat_id=100,
            )
            token = context.user_data[C.DRAFT_KEY]["token"]

            await db.aclose()
            db = Db(path)
            await db.init()

            #НП: Имитируем потерю user_data при новом запуске.
            context.user_data.clear()
            context.application.bot_data["db"] = db

            q = SimpleNamespace(
                data=f"vrconfirm:create:{token}",
                from_user=SimpleNamespace(id=111),
                message=message,
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            update.callback_query = q

            with (
                patch.object(C, "is_allowed", return_value=True),
                patch.object(C, "wake_poller", new_callable=AsyncMock),
            ):
                await C.on_callback(update, context)
                await C.on_callback(update, context)

            rows = await db.fetch_all_reminders_raw()
            assert len(rows) == 1
            assert rows[0]["text"] == "проверка перезапуска"
            assert await db.get_voice_draft(111, token) is None
            assert q.edit_message_text.await_count == 1
            assert "создано" in q.edit_message_text.call_args.args[0]
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_editing_survives_restart(tmp_path):
    #НП: После перезапуска находим черновик, ожидающий редактирования.
    async def scenario():
        path = tmp_path / "test.db"
        db = Db(path)
        await db.init()
        await db.save_voice_draft(111, draft("editing"))
        await db.set_voice_draft_editing(111, "editing", True)
        await db.aclose()

        db = Db(path)
        await db.init()
        try:
            saved = await db.get_editing_voice_draft(111, 100)
            assert saved["token"] == "editing"
            assert saved["editing"] == 1
            assert await db.get_editing_voice_draft(222, 100) is None
            assert await db.get_editing_voice_draft(111, 200) is None
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_edit_text_after_restart(tmp_path):
    #НП: После перезапуска исправление создаёт новую карточку.
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import pytest
    import voice_reminder_confirm as C

    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            now = int(datetime.now().timestamp())
            old = draft("edit-restart")
            old["created_at"] = now
            old["fire_ts"] = now + 3600
            await db.save_voice_draft(111, old)
            await db.set_voice_draft_editing(
                111, old["token"], True
            )

            #НП: Очищенная память имитирует новый процесс бота.
            message = SimpleNamespace(
                text="завтра в 15:00 позвонить",
                reply_text=AsyncMock(),
            )
            update = SimpleNamespace(
                message=message,
                effective_message=message,
                effective_user=SimpleNamespace(id=111),
                effective_chat=SimpleNamespace(id=100),
            )
            context = SimpleNamespace(
                user_data={},
                application=SimpleNamespace(bot_data={"db": db}),
            )

            tz = __import__("zoneinfo").ZoneInfo("Europe/Moscow")
            parsed = (
                datetime.now(tz) + timedelta(days=1),
                "позвонить",
            )

            with patch(
                "rem_handlers._ai_parse_reminder",
                new=AsyncMock(return_value=parsed),
            ):
                with pytest.raises(C.ApplicationHandlerStop):
                    await C.on_edit_text(update, context)

            message.reply_text.assert_awaited_once()
            new_token = context.user_data[C.DRAFT_KEY]["token"]
            assert new_token != old["token"]
            assert await db.get_voice_draft(111, old["token"]) is None
            assert await db.get_voice_draft(111, new_token) is not None
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_expired_edit_after_restart(tmp_path):
    #НП: Истёкшее редактирование удаляется без создания записи.
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import pytest
    import voice_reminder_confirm as C

    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            old = draft("expired-edit")
            old["created_at"] = int(datetime.now().timestamp()) - C.TTL - 5
            await db.save_voice_draft(111, old)
            await db.set_voice_draft_editing(111, old["token"], True)

            message = SimpleNamespace(
                text="завтра позвонить",
                reply_text=AsyncMock(),
            )
            update = SimpleNamespace(
                message=message,
                effective_user=SimpleNamespace(id=111),
                effective_chat=SimpleNamespace(id=100),
            )
            context = SimpleNamespace(
                user_data={},
                application=SimpleNamespace(bot_data={"db": db}),
            )

            with pytest.raises(C.ApplicationHandlerStop):
                await C.on_edit_text(update, context)

            assert await db.get_voice_draft(111, old["token"]) is None
            assert len(await db.fetch_all_reminders_raw()) == 0
            assert "истёк" in message.reply_text.call_args.args[0]
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_failed_draft_replacement_is_atomic(tmp_path):
    #НП: Неудачная вставка не сбрасывает состояние старого черновика.
    import sqlite3
    import pytest

    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            await db.save_voice_draft(111, draft("old"))
            await db.set_voice_draft_editing(111, "old", True)

            #НП: Повторный токен вызывает ошибку уникальности SQLite.
            with pytest.raises(sqlite3.IntegrityError):
                await db.save_voice_draft(111, draft("old"))

            saved = await db.get_voice_draft(111, "old")
            assert saved["editing"] == 1

            #НП: После отката соединение принимает следующую запись.
            await db.save_voice_draft(111, draft("new"))
            assert (
                await db.get_voice_draft(111, "old")
            )["editing"] == 0
            assert await db.get_voice_draft(111, "new") is not None
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_telegram_send_failure_keeps_draft(tmp_path):
    #НП: Сбой Telegram не уничтожает сохранённый черновик.
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import pytest
    import voice_reminder_confirm as C

    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            message = SimpleNamespace(
                reply_text=AsyncMock(
                    side_effect=RuntimeError("Telegram unavailable")
                ),
            )
            update = SimpleNamespace(
                effective_message=message,
                effective_user=SimpleNamespace(id=111),
            )
            context = SimpleNamespace(
                user_data={},
                application=SimpleNamespace(bot_data={"db": db}),
            )

            with pytest.raises(RuntimeError, match="Telegram unavailable"):
                await C.show_draft(
                    update, context,
                    text="проверка Telegram",
                    fire_ts=int(datetime.now().timestamp()) + 3600,
                    chat_id=100,
                )

            token = context.user_data[C.DRAFT_KEY]["token"]
            saved = await db.get_voice_draft(111, token)

            assert saved is not None
            assert saved["text"] == "проверка Telegram"
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_sqlite_failure_restores_retry_button(tmp_path):
    #НП: Ошибка базы возвращает кнопку с исходным токеном.
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import voice_reminder_confirm as C

    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()

        message = SimpleNamespace(
            chat=SimpleNamespace(id=100),
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_user=SimpleNamespace(id=111),
        )
        context = SimpleNamespace(
            user_data={},
            bot_data={},
            application=SimpleNamespace(bot_data={"db": db}),
        )

        try:
            await C.show_draft(
                update, context,
                text="проверка повтора",
                fire_ts=int(datetime.now().timestamp()) + 3600,
                chat_id=100,
            )
            token = context.user_data[C.DRAFT_KEY]["token"]

            q = SimpleNamespace(
                data=f"vrconfirm:create:{token}",
                from_user=SimpleNamespace(id=111),
                message=message,
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            update.callback_query = q

            with (
                patch.object(C, "is_allowed", return_value=True),
                patch.object(
                    db, "add_once_confirmed",
                    new=AsyncMock(side_effect=RuntimeError("SQLite failure")),
                ),
            ):
                await C.on_callback(update, context)

            keyboard = q.edit_message_text.call_args.kwargs["reply_markup"]
            assert keyboard.inline_keyboard[0][0].callback_data == (
                f"vrconfirm:create:{token}"
            )
            assert await db.get_voice_draft(111, token) is not None

            with (
                patch.object(C, "is_allowed", return_value=True),
                patch.object(C, "wake_poller", new_callable=AsyncMock),
            ):
                await C.on_callback(update, context)

            assert len(await db.fetch_all_reminders_raw()) == 1
            assert await db.get_voice_draft(111, token) is None
        finally:
            await db.aclose()

    asyncio.run(scenario())



def test_deleted_card_rejected_with_stale_memory(tmp_path):
    #НП: Удалённый черновик нельзя подтвердить из устаревшей памяти.
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import voice_reminder_confirm as C

    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            now = int(datetime.now().timestamp())
            old = draft("stale-card")
            old["created_at"] = now
            old["fire_ts"] = now + 3600
            await db.save_voice_draft(111, old)
            await db.delete_voice_draft(111, old["token"])

            message = SimpleNamespace(
                chat=SimpleNamespace(id=100),
            )
            query = SimpleNamespace(
                data="vrconfirm:create:stale-card",
                from_user=SimpleNamespace(id=111),
                message=message,
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            update = SimpleNamespace(callback_query=query)
            context = SimpleNamespace(
                user_data={C.DRAFT_KEY: old},
                bot_data={},
                application=SimpleNamespace(bot_data={"db": db}),
            )

            with patch.object(C, "is_allowed", return_value=True):
                await C.on_callback(update, context)

            assert len(await db.fetch_all_reminders_raw()) == 0
            query.edit_message_text.assert_not_awaited()
            assert C.DRAFT_KEY not in context.user_data
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_replaced_edit_card_rejected(tmp_path):
    #НП: Заменённая карточка не может остаться в режиме редактирования.
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import voice_reminder_confirm as C

    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            now = int(datetime.now().timestamp())
            old = draft("old-card")
            old["created_at"] = now
            old["fire_ts"] = now + 3600
            await db.save_voice_draft(111, old)
            await db.set_voice_draft_editing(111, "old-card", True)

            replacement = draft("new-card")
            replacement["created_at"] = now
            replacement["fire_ts"] = now + 7200
            await db.save_voice_draft(111, replacement)
            await db.delete_voice_draft(111, "old-card")

            query = SimpleNamespace(
                data="vrconfirm:create:old-card",
                from_user=SimpleNamespace(id=111),
                message=SimpleNamespace(chat=SimpleNamespace(id=100)),
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            context = SimpleNamespace(
                user_data={C.DRAFT_KEY: old, C.EDIT_KEY: "old-card"},
                bot_data={},
                application=SimpleNamespace(bot_data={"db": db}),
            )

            with patch.object(C, "is_allowed", return_value=True):
                await C.on_callback(
                    SimpleNamespace(callback_query=query),
                    context,
                )

            assert len(await db.fetch_all_reminders_raw()) == 0
            assert await db.get_editing_voice_draft(111, 100) is None
            assert await db.get_voice_draft(111, "new-card") is not None
        finally:
            await db.aclose()

    asyncio.run(scenario())
