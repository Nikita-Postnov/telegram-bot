"""Browser watchers coexist with the original HTTP tracker and its scheduler."""
import concurrent.futures
import importlib.util
from pathlib import Path
import pytest
import watch_core as W


@pytest.fixture
def db(monkeypatch, tmp_path):
    path = tmp_path / 'reminders.db'
    monkeypatch.setattr(W, 'DB_PATH', path)
    W.init_db()
    return path


def test_existing_schema_migrates_once_across_independent_instances(db):
    with W._connect() as c:
        for name in ('provider', 'price_kind', 'browser_requested_at'):
            c.execute('ALTER TABLE watchers DROP COLUMN ' + name)
        c.execute("INSERT INTO watchers(uid,url,title,mode,created_at) VALUES(7,'https://shop.test/x','Keep me','page',1)")
    def upgrade(i):
        spec = importlib.util.spec_from_file_location('watch_core_copy_' + str(i), W.__file__)
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        module.DB_PATH = db; module.init_db()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(upgrade, range(4)))
    row = W.get(7, 1)
    assert row['title'] == 'Keep me' and row['provider'] == 'http'
    assert W.due(now=100000) == [{'id': 1, 'uid': 7}]


def browser_row():
    with W._connect() as c:
        return c.execute("INSERT INTO watchers(uid,url,title,mode,provider,created_at) "
                         "VALUES(7,'https://www.ozon.ru/product/1234/','Ozon','price','browser',1)").lastrowid


def test_browser_checks_queue_without_http_or_failures(db, monkeypatch):
    wid = browser_row()
    monkeypatch.setattr(W, 'snapshot', lambda *_: pytest.fail('Must not fetch Ozon from VPS'))
    assert W.due(now=1e10) == []
    result = W.check(wid, now=1000)
    assert result['queued'] and not result['changed']
    row = W.get(7, wid)
    assert row['browser_requested_at'] == 1000
    assert row['last_check'] == 0 and row['fail_count'] == 0 and not row['last_error']
    assert W.take_events() == []
    assert not W.get(8, wid)


def test_paused_browser_checks_do_not_queue_and_deletion_cleans_up(db):
    wid = browser_row(); W.update(7, wid, status='paused')
    assert W.check(wid, now=1000)['ok'] is False
    assert W.get(7, wid)['browser_requested_at'] == 0
    assert W.delete(7, wid)
    with pytest.raises(LookupError): W.check(wid)
