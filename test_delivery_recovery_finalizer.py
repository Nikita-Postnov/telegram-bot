from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from delivery_recovery_executor import execute_recovery
from test_delivery_recovery_executor import sample, mock_db


@pytest.mark.asyncio
async def test_success_calls_existing_finalizer():
    reminder, request = sample()
    db = mock_db(reminder)
    bot = SimpleNamespace()
    app = SimpleNamespace(bot_data={})

    with (
        patch(
            "delivery_recovery_executor.send_reminder_payload",
            new_callable=AsyncMock,
        ) as sender,
        patch(
            "delivery_recovery_executor.finalize_delivered_reminder",
            new_callable=AsyncMock,
        ) as finalizer,
    ):
        sender.return_value = SimpleNamespace(
            message_id=999
        )

        assert await execute_recovery(
            db, bot, request, app=app
        )

        sender.assert_awaited_once()
        db.record_sent_recovery.assert_awaited_once()
        finalizer.assert_awaited_once()

        args = finalizer.await_args.args
        assert args[0] is app
        assert args[1] is db
        assert args[2] is bot
        assert args[3] is reminder


@pytest.mark.asyncio
async def test_timeout_does_not_finalize():
    reminder, request = sample()
    db = mock_db(reminder)

    with (
        patch(
            "delivery_recovery_executor.send_reminder_payload",
            new_callable=AsyncMock,
        ) as sender,
        patch(
            "delivery_recovery_executor.finalize_delivered_reminder",
            new_callable=AsyncMock,
        ) as finalizer,
    ):
        sender.side_effect = TimeoutError("network")

        assert not await execute_recovery(
            db, object(), request,
            app=SimpleNamespace(bot_data={}),
        )

        sender.assert_awaited_once()
        finalizer.assert_not_awaited()
        db.mark_uncertain_recovery.assert_awaited_once()


@pytest.mark.asyncio
async def test_finalizer_failure_never_sends_again():
    reminder, request = sample()
    db = mock_db(reminder)

    with (
        patch(
            "delivery_recovery_executor.send_reminder_payload",
            new_callable=AsyncMock,
        ) as sender,
        patch(
            "delivery_recovery_executor.finalize_delivered_reminder",
            new_callable=AsyncMock,
        ) as finalizer,
    ):
        sender.return_value = SimpleNamespace(
            message_id=999
        )
        finalizer.side_effect = RuntimeError(
            "schedule failure"
        )

        assert not await execute_recovery(
            db, object(), request,
            app=SimpleNamespace(bot_data={}),
        )

        sender.assert_awaited_once()
        db.record_sent_recovery.assert_awaited_once()
        finalizer.assert_awaited_once()
