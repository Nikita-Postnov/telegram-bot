from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from delivery_recovery_executor import process_delivery_recoveries


@pytest.mark.asyncio
async def test_sent_reconciled_before_pending():
    events = []

    db = SimpleNamespace(
        get_unfinished_sent_recoveries=AsyncMock(
            return_value=[{"id": 1}]
        ),
        get_pending_delivery_recoveries=AsyncMock(
            return_value=[{"id": 2}]
        ),
    )

    async def reconcile(*args):
        events.append("reconcile")
        return True

    async def execute(*args, **kwargs):
        events.append("send")
        return True

    with (
        patch(
            "delivery_recovery_executor.reconcile_sent_recovery",
            side_effect=reconcile,
        ),
        patch(
            "delivery_recovery_executor.execute_recovery",
            side_effect=execute,
        ),
    ):
        await process_delivery_recoveries(
            object(), db, object()
        )

    assert events == ["reconcile", "send"]


@pytest.mark.asyncio
async def test_no_pending_means_no_send():
    db = SimpleNamespace(
        get_unfinished_sent_recoveries=AsyncMock(
            return_value=[]
        ),
        get_pending_delivery_recoveries=AsyncMock(
            return_value=[]
        ),
    )

    with patch(
        "delivery_recovery_executor.execute_recovery",
        new_callable=AsyncMock,
    ) as execute:
        await process_delivery_recoveries(
            object(), db, object()
        )
        execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_reconciliation_does_not_block_queue():
    db = SimpleNamespace(
        get_unfinished_sent_recoveries=AsyncMock(
            return_value=[{"id": 1}]
        ),
        get_pending_delivery_recoveries=AsyncMock(
            return_value=[{"id": 2}]
        ),
    )

    with (
        patch(
            "delivery_recovery_executor.reconcile_sent_recovery",
            new_callable=AsyncMock,
            side_effect=RuntimeError("schedule failure"),
        ),
        patch(
            "delivery_recovery_executor.execute_recovery",
            new_callable=AsyncMock,
            return_value=True,
        ) as execute,
    ):
        await process_delivery_recoveries(
            object(), db, object()
        )
        execute.assert_awaited_once()
