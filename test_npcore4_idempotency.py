#НП: Проверяем атомарность подтверждений в изолированной базе.
import asyncio

from db import Db


def test_same_token(tmp_path):
    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            args = dict(
                token="same",
                chat_id=100,
                user_id=111,
                thread_id=None,
                text="позвонить",
                next_run_utc_ts=2000000000,
                created_at_utc_ts=1900000000,
            )
            first = await db.add_once_confirmed(**args)
            second = await db.add_once_confirmed(**args)
            assert first == second
            assert len(await db.fetch_all_reminders_raw()) == 1
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_concurrent_confirmation(tmp_path):
    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            args = dict(
                token="concurrent",
                chat_id=100,
                user_id=111,
                thread_id=None,
                text="проверка",
                next_run_utc_ts=2000000000,
                created_at_utc_ts=1900000000,
            )
            ids = await asyncio.gather(
                *(db.add_once_confirmed(**args) for _ in range(10))
            )
            assert len(set(ids)) == 1
            assert len(await db.fetch_all_reminders_raw()) == 1
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_restart(tmp_path):
    async def scenario():
        path = tmp_path / "test.db"
        args = dict(
            token="restart",
            chat_id=100,
            user_id=111,
            thread_id=None,
            text="после перезапуска",
            next_run_utc_ts=2000000000,
            created_at_utc_ts=1900000000,
        )
        db = Db(path)
        await db.init()
        first = await db.add_once_confirmed(**args)
        await db.aclose()

        db = Db(path)
        await db.init()
        try:
            second = await db.add_once_confirmed(**args)
            assert first == second
            assert len(await db.fetch_all_reminders_raw()) == 1
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_different_tokens(tmp_path):
    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            args = dict(
                chat_id=100,
                user_id=111,
                thread_id=None,
                text="одинаковое напоминание",
                next_run_utc_ts=2000000000,
                created_at_utc_ts=1900000000,
            )
            first = await db.add_once_confirmed(token="first", **args)
            second = await db.add_once_confirmed(token="second", **args)
            assert first != second
            assert len(await db.fetch_all_reminders_raw()) == 2
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_lost_response_after_commit(tmp_path):
    #НП: Повторяем подтверждение после потери ответа на успешную запись.
    async def scenario():
        db = Db(tmp_path / "test.db")
        await db.init()
        try:
            args = dict(
                token="lost-response",
                chat_id=100,
                user_id=111,
                thread_id=None,
                text="проверить сохранение",
                next_run_utc_ts=2000000000,
                created_at_utc_ts=1900000000,
            )

            async def lost_response():
                await db.add_once_confirmed(**args)
                raise ConnectionError("Ответ потерян после commit")

            try:
                await lost_response()
            except ConnectionError:
                pass
            else:
                raise AssertionError("Ожидалась потеря ответа")

            result = await db.add_once_confirmed(**args)
            rows = await db.fetch_all_reminders_raw()

            assert len(rows) == 1
            assert rows[0]["id"] == result
        finally:
            await db.aclose()

    asyncio.run(scenario())


def test_retry_after_restart_and_lost_response(tmp_path):
    #НП: Сохранённый токен исключает дублирование после перезапуска.
    async def scenario():
        path = tmp_path / "test.db"
        args = dict(
            token="restart-after-commit",
            chat_id=100,
            user_id=111,
            thread_id=None,
            text="проверка перезапуска",
            next_run_utc_ts=2000000000,
            created_at_utc_ts=1900000000,
        )

        db = Db(path)
        await db.init()
        first = await db.add_once_confirmed(**args)
        await db.aclose()

        db = Db(path)
        await db.init()
        try:
            second = await db.add_once_confirmed(**args)
            assert second == first
            assert len(await db.fetch_all_reminders_raw()) == 1
        finally:
            await db.aclose()

    asyncio.run(scenario())
