"""Offline registration check using a temporary DB and an unstarted application."""
from telegram.ext import Application

import config
import shared_addon as addon
import shared_core as core


def test_shared_tick_registration(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(core, "DB_PATH", config.DB_PATH)
    monkeypatch.setattr(core, "USERS_PATH", tmp_path / "users.json")
    app = Application.builder().token("123:offline").build()
    addon.register(app)
    assert app.job_queue is not None
    jobs = app.job_queue.get_jobs_by_name("shared_tick")
    assert len(jobs) == 1
    assert jobs[0].callback is addon._tick
    assert jobs[0].trigger.interval.total_seconds() == addon.TICK_SEC
