"""Независимый сторож основного цикла напоминаний.

Следит за прогрессом фоновой asyncio-задачи из отдельного потока. Если
event loop завис или задача неожиданно завершилась, процесс выходит с кодом 1,
а systemd (Restart=always) запускает бота снова.

Сторож НЕ изменяет БД доставки, НЕ сбрасывает sending/uncertain и НЕ повторяет
сообщения. Существующий журнал попыток продолжает защищать от дубликатов.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable


class PollerSupervisor:
    #НП: Обычное ожидание poller длится максимум 300 секунд; запас 600 секунд.
    def __init__(
        self,
        task,
        *,
        timeout: float = 600.0,
        interval: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        terminate: Callable[[int], None] = os._exit,
    ):
        if timeout <= 0 or interval <= 0:
            raise ValueError("Invalid poller supervisor timing")
        self._task = task
        self._timeout = float(timeout)
        self._interval = float(interval)
        self._clock = clock
        self._terminate = terminate
        self._last_progress = clock()
        self._stage = "starting"
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._watch,
            name="npcore-poller-supervisor",
            daemon=True,
        )

    def mark(self, stage: str) -> None:
        with self._lock:
            self._last_progress = self._clock()
            self._stage = stage[:64]

    def inspect(self, *, now: float | None = None, task_done: bool | None = None):
        """Возвращает причину сбоя, стадию и возраст либо None."""
        if now is None:
            now = self._clock()
        if task_done is None:
            task_done = bool(self._task.done())
        with self._lock:
            age = max(0.0, now - self._last_progress)
            stage = self._stage
        if task_done:
            return ("task_finished", stage, age)
        if age >= self._timeout:
            return ("stalled", stage, age)
        return None

    def snapshot(self) -> dict:
        """Состояние для локального healthz без отправки и изменения очереди."""
        now = self._clock()
        completed = bool(self._task.done())
        with self._lock:
            age = max(0.0, now - self._last_progress)
            stage = self._stage
        status = ("task_finished" if completed else
                  "stalled" if age >= self._timeout else "ok")
        return {"status": status, "stage": stage,
                "age_seconds": int(age),
                "timeout_seconds": int(self._timeout)}

    def check_once(self) -> bool:
        """Проверка с отдельным предохранителем от повторного срабатывания."""
        if self._stop.is_set():
            return False
        failure = self.inspect()
        if failure is None:
            return False
        if self._stop.is_set():
            return False
        self._stop.set()
        reason, stage, age = failure
        logging.critical(
            "poller supervisor | reason=%s stage=%s stale_s=%.0f; "
            "exiting for systemd restart",
            reason, stage, age,
        )
        self._terminate(1)
        return True

    def _watch(self) -> None:
        while not self._stop.wait(self._interval):
            if self.check_once():
                break

    def start(self) -> None:
        self._thread.start()
        logging.info(
            "poller supervisor | started timeout_s=%.0f interval_s=%.0f",
            self._timeout, self._interval,
        )

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)
