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
