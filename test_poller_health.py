"""Проверка состояния фоновой задачи поллера без Telegram API и SQLite."""
import unittest
from unittest.mock import Mock

from poller_health import inspect_poller


class PollerHealthTests(unittest.TestCase):
    def test_missing_task_is_unhealthy(self):
        self.assertEqual(inspect_poller({})["status"], "poller_missing")

    def test_completed_task_is_unhealthy_even_with_recent_progress(self):
        done = Mock()
        done.done.return_value = True
        state = {"poller_task": done, "poller_progress_mono": 100.0}
        self.assertEqual(
            inspect_poller(state, now_monotonic=101)["status"],
            "poller_stopped",
        )

    def test_no_heartbeat_metadata_is_unhealthy(self):
        task = Mock()
        task.done.return_value = False
        self.assertEqual(
            inspect_poller({"poller_task": task}, now_monotonic=100)["status"],
            "poller_no_heartbeat",
        )

    def test_startup_grace_then_missing_progress(self):
        task = Mock()
        task.done.return_value = False
        state = {"poller_task": task, "poller_started_mono": 100.0}
        self.assertEqual(
            inspect_poller(state, now_monotonic=510)["status"], "starting"
        )
        self.assertEqual(
            inspect_poller(state, now_monotonic=521)["status"],
            "poller_no_progress",
        )

    def test_healthy_idle_and_stale_poller(self):
        task = Mock()
        task.done.return_value = False
        state = {
            "poller_task": task,
            "poller_started_mono": 100.0,
            "poller_progress_mono": 200.0,
        }
        good = inspect_poller(state, now_monotonic=500)
        self.assertEqual(good["status"], "ok")
        self.assertEqual(good["age_seconds"], 300)
        self.assertEqual(
            inspect_poller(state, now_monotonic=621)["status"],
            "poller_stale",
        )

    def test_clock_backwards_is_never_negative(self):
        task = Mock()
        task.done.return_value = False
        state = {"poller_task": task, "poller_progress_mono": 1000.0}
        result = inspect_poller(state, now_monotonic=999)
        self.assertEqual(result, {"status": "ok", "age_seconds": 0})

    def test_custom_max_sleep_is_respected(self):
        task = Mock()
        task.done.return_value = False
        state = {"poller_task": task, "poller_progress_mono": 10}
        self.assertEqual(
            inspect_poller(state, now_monotonic=190,
                           max_sleep_seconds=30)["status"], "ok"
        )
        self.assertEqual(
            inspect_poller(state, now_monotonic=191,
                           max_sleep_seconds=30)["status"], "poller_stale"
        )


if __name__ == "__main__":
    unittest.main()
