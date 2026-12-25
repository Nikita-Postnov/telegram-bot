"""Песочница _testkit не оставляет после себя состояние модулей: gitpush гоняет все тесты одним процессом,
и кеш, заполненный данными песочницы (например, пустые алиасы маршрутов), ломал следующие тесты."""
import route_addon as ra

import _testkit as K


def test_module_caches_restored_after_sandbox(tmp_path):
    before = ra._aliases_cache
    env = K.BotEnv(tmp_path)
    try:
        ra._aliases_cache = None
        assert ra._load_aliases() == {}          # в песочнице файла алиасов нет — кеш пустой
        assert ra._aliases_cache == {}
    finally:
        env.close()
    assert ra._aliases_cache is before           # после песочницы — исходное значение


def test_sandbox_disables_periodic_semantic_sqlite_resync_without_disabling_manual_resync(tmp_path):
    import asyncio
    import semantic_addon as semantic

    original_loop = semantic._resync_loop
    original_resync = semantic.resync
    original_request = semantic.request_resync
    env = K.BotEnv(tmp_path)
    try:
        assert semantic._resync_loop is not original_loop
        assert asyncio.run(semantic._resync_loop(600)) is None
        assert semantic.resync is original_resync
        assert semantic.request_resync is not original_request
        assert semantic.request_resync() is None
    finally:
        env.close()
    assert semantic._resync_loop is original_loop
    assert semantic.request_resync is original_request


def test_sqlite_readonly_uri_redirected_to_synthetic_database(tmp_path):
    import sqlite3
    from pathlib import Path
    import pytest
    env = K.BotEnv(tmp_path)
    try:
        connection = sqlite3.connect("file:/root/telegram_bot/Data/reminders.db?mode=ro", uri=True)
        try:
            actual = Path(connection.execute("PRAGMA database_list").fetchone()[2])
            assert actual == env.sb.data / "reminders.db"
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                connection.execute("CREATE TABLE must_not_write (id INTEGER)")
        finally:
            connection.close()
    finally:
        env.close()
