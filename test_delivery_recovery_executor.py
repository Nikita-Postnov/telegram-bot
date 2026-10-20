from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from delivery_recovery_executor import execute_recovery


def sample():
    reminder = SimpleNamespace(
        id=123,
        user_id=456,
        chat_id=456,
        thread_id=None,
        text="Проверка",
        kind="once",
        enabled=1,
        next_run_utc_ts=1000,
        escalate_count=0,
        checklist=None,
        attachment_file_id=None,
        attachment_type=None,
    )
    request = {
        "id": 789,
        "reminder_id": 123,
        "scheduled_ts": 1000,
        "user_id": 456,
        "chat_id": 456,
    }
    return reminder, request


def mock_db(reminder):
    db = SimpleNamespace()
    db.get_by_id = AsyncMock(return_value=reminder)
    db.claim_delivery_recovery = AsyncMock(return_value=True)
    db.record_sent_recovery = AsyncMock(return_value=True)
    db.mark_uncertain_recovery = AsyncMock(return_value=True)
    return db


@pytest.mark.asyncio
async def test_success_records_one_message():
    reminder, request = sample()
    db = mock_db(reminder)
    bot = SimpleNamespace()

    with patch(
        "delivery_recovery_executor.send_reminder_payload",
        new_callable=AsyncMock,
    ) as sender:
        sender.return_value = SimpleNamespace(message_id=999)

        assert await execute_recovery(db, bot, request)

        sender.assert_awaited_once()
        db.claim_delivery_recovery.assert_awaited_once_with(789)
        db.record_sent_recovery.assert_awaited_once()
        db.mark_uncertain_recovery.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_is_never_retried():
    reminder, request = sample()
    db = mock_db(reminder)

    with patch(
        "delivery_recovery_executor.send_reminder_payload",
        new_callable=AsyncMock,
    ) as sender:
        sender.side_effect = TimeoutError("network")

        assert not await execute_recovery(db, object(), request)

        sender.assert_awaited_once()
        db.mark_uncertain_recovery.assert_awaited_once()
        db.record_sent_recovery.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_claim_never_sends():
    reminder, request = sample()
    db = mock_db(reminder)
    db.claim_delivery_recovery.return_value = False

    with patch(
        "delivery_recovery_executor.send_reminder_payload",
        new_callable=AsyncMock,
    ) as sender:
        assert not await execute_recovery(
            db, object(), request
        )
        sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_schedule_never_claims():
    reminder, request = sample()
    reminder.next_run_utc_ts += 60
    db = mock_db(reminder)

    assert not await execute_recovery(
        db, object(), request
    )
    db.claim_delivery_recovery.assert_not_awaited()


@pytest.mark.asyncio
async def test_sqlite_confirmation_failure_is_uncertain():
    reminder, request = sample()
    db = mock_db(reminder)
    db.record_sent_recovery.side_effect = RuntimeError(
        "SQLite error"
    )

    with patch(
        "delivery_recovery_executor.send_reminder_payload",
        new_callable=AsyncMock,
    ) as sender:
        sender.return_value = SimpleNamespace(
            message_id=999
        )

        assert not await execute_recovery(
            db, object(), request
        )

        sender.assert_awaited_once()
        db.mark_uncertain_recovery.assert_awaited_once()
        assert (
            db.mark_uncertain_recovery.await_args.kwargs[
                "telegram_message_id"
            ] == 999
        )
