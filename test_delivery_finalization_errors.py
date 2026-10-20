from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_poller import finalize_delivered_reminder


@pytest.mark.asyncio
async def test_finalizer_propagates_database_error():
    reminder = SimpleNamespace(
        id=123,
        user_id=456,
        chat_id=456,
        kind="once",
        next_run_utc_ts=1000,
        escalate_count=0,
        cmd_msg_id=None,
        card_msg_id=None,
    )

    db = SimpleNamespace(
        get_escalate_every=AsyncMock(return_value=0),
        update_due_if_unchanged=AsyncMock(
            side_effect=RuntimeError("database unavailable")
        ),
    )

    app = SimpleNamespace(bot_data={"user_tz": {}})

    with pytest.raises(
        RuntimeError, match="database unavailable"
    ):
        await finalize_delivered_reminder(
            app, db, object(), reminder, 1001
        )

    db.update_due_if_unchanged.assert_awaited_once()
