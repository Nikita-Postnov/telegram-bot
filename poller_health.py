"""Независимый контроль жизнеспособности задачи доставки напоминаний."""
from __future__ import annotations

import time


def inspect_poller(bot_data: dict, *, max_sleep_seconds: float = 300,
                   now_monotonic: float | None = None) -> dict:
    """Состояние поллера без операций с БД и без побочных эффектов."""
    task = bot_data.get("poller_task")
    if task is None:
        return {"status": "poller_missing"}
    if task.done():
        return {"status": "poller_stopped"}

    now = time.monotonic() if now_monotonic is None else float(now_monotonic)
    started = bot_data.get("poller_started_mono")
    last_progress = bot_data.get("poller_progress_mono")
    if last_progress is None and started is None:
        return {"status": "poller_no_heartbeat"}

    age = max(0.0, now - float(
        last_progress if last_progress is not None else started))
    age_s = int(age)
    grace = max(180.0, float(max_sleep_seconds) + 120.0)

    if last_progress is None:
        return {"status": "starting" if age <= grace else "poller_no_progress",
                "age_seconds": age_s}

    if age > grace:
        return {"status": "poller_stale", "age_seconds": age_s}
    return {"status": "ok", "age_seconds": age_s}
