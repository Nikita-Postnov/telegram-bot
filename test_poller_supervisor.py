"""Регрессия независимого сторожа очереди напоминаний."""
from __future__ import annotations

import threading

from poller_supervisor import PollerSupervisor


class FakeTask:
    def __init__(self):
        self.finished = False

    def done(self):
        return self.finished


def make_guard(clock, task=None, *, timeout=600, interval=30, terminated=None):
    task = task or FakeTask()
    terminated = terminated if terminated is not None else []
    guard = PollerSupervisor(
        task,
        timeout=timeout,
        interval=interval,
        clock=lambda: clock[0],
        terminate=terminated.append,
    )
    return task, terminated, guard


def test_idle_wait_under_limit_is_healthy():
    clock = [1000.0]
    _task, exits, guard = make_guard(clock)
    guard.mark("idle_wait")
    clock[0] += 599
    assert guard.inspect() is None
    assert guard.check_once() is False
    assert exits == []


def test_old_heartbeat_triggers_exactly_one_restart():
    clock = [1000.0]
    _task, exits, guard = make_guard(clock)
    guard.mark("telegram_send")
    clock[0] += 601
    assert guard.inspect() == ("stalled", "telegram_send", 601)
    assert guard.check_once() is True
    assert guard.check_once() is False
    assert exits == [1]


def test_mark_refreshes_deadline_without_touching_delivery():
    clock = [1000.0]
    _task, exits, guard = make_guard(clock)
    clock[0] += 590
    guard.mark("reminder_start")
    clock[0] += 300
    assert guard.inspect() is None
    assert exits == []
    clock[0] += 301
    assert guard.inspect() == ("stalled", "reminder_start", 601)


def test_completed_task_restarts_even_with_fresh_heartbeat():
    clock = [1000.0]
    task, exits, guard = make_guard(clock)
    task.finished = True
    assert guard.inspect() == ("task_finished", "starting", 0)
    assert guard.check_once() is True
    assert exits == [1]


def test_graceful_shutdown_prevents_restart():
    clock = [1000.0]
    task, exits, guard = make_guard(clock)
    guard.stop()
    task.finished = True
    assert guard.check_once() is False
    assert exits == []


def test_background_thread_detects_event_loop_stall():
    clock = [1000.0]
    task = FakeTask()
    triggered = threading.Event()
    exits = []

    def terminate(code):
        exits.append(code)
        triggered.set()

    guard = PollerSupervisor(
        task,
        timeout=60.0,
        interval=0.01,
        clock=lambda: clock[0],
        terminate=terminate,
    )
    guard.start()
    try:
        clock[0] = 1100.0
        assert triggered.wait(timeout=2)
        assert exits == [1]
    finally:
        guard.stop()


def test_health_snapshot_reports_idle_progress_without_modifying_state():
    clock = [1000.0]
    _task, exits, guard = make_guard(clock)
    guard.mark("idle_wait")
    clock[0] += 300
    assert guard.snapshot() == {
        "status": "ok",
        "stage": "idle_wait",
        "age_seconds": 300,
        "timeout_seconds": 600,
    }
    assert guard.inspect() is None
    assert exits == []


def test_health_snapshot_reports_stall_and_terminated_task():
    clock = [1000.0]
    task, exits, guard = make_guard(clock)
    guard.mark("telegram_send")
    clock[0] += 601
    state = guard.snapshot()
    assert state["status"] == "stalled"
    assert state["stage"] == "telegram_send"
    assert state["age_seconds"] == 601
    task.finished = True
    assert guard.snapshot()["status"] == "task_finished"
    assert exits == []


def test_invalid_intervals_rejected():
    import pytest

    with pytest.raises(ValueError):
        make_guard([0], timeout=0)
    with pytest.raises(ValueError):
        make_guard([0], interval=0)
