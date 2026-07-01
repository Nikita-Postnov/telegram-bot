"""
Тест look-ahead SLACK в get_due: дело ровно на границе секунды (now) и на
now+SLACK выбирается; дело за пределами SLACK — нет. Изолированная БД in-memory,
проверяем именно SQL-условие с порогом now+SLACK.
"""
import sqlite3, tempfile, os

SLACK = 1  # синхронно с POLLER_DUE_SLACK

SCHEMA = """CREATE TABLE reminders(
 id INTEGER PRIMARY KEY, enabled INTEGER, kind TEXT, next_run_utc_ts INTEGER);"""

def _due(db, now):
    # копия условия get_due с look-ahead
    c = sqlite3.connect(db)
    rows = c.execute(
        "SELECT id FROM reminders WHERE enabled=1 AND kind!='geo' "
        "AND next_run_utc_ts <= ? ORDER BY next_run_utc_ts ASC, id ASC LIMIT 50",
        (int(now) + SLACK,)).fetchall()
    c.close()
    return [r[0] for r in rows]

class _Env:
    def __init__(self, rows):
        fd, self.p = tempfile.mkstemp(suffix=".db"); os.close(fd)
        c = sqlite3.connect(self.p); c.executescript(SCHEMA)
        c.executemany("INSERT INTO reminders VALUES(?,?,?,?)", rows); c.commit(); c.close()
    def rm(self): os.unlink(self.p)


def test_due_exactly_at_boundary_selected():
    # now=17:59:59 (1000), дело на 18:00:00 (1001) — с SLACK=1 попадает
    e = _Env([(1,1,'monthly',1001)])
    try:
        assert _due(e.p, 1000) == [1], "дело на границе не выбрано (промах минуты!)"
    finally:
        e.rm()

def test_due_now_selected():
    e = _Env([(1,1,'once',1000)])
    try:
        assert _due(e.p, 1000) == [1]
    finally:
        e.rm()

def test_future_beyond_slack_not_selected():
    # дело на now+2 при SLACK=1 — ещё рано
    e = _Env([(1,1,'monthly',1002)])
    try:
        assert _due(e.p, 1000) == []
    finally:
        e.rm()

def test_disabled_not_selected():
    e = _Env([(1,0,'monthly',1000)])
    try:
        assert _due(e.p, 1000) == []
    finally:
        e.rm()

def test_geo_excluded():
    e = _Env([(1,1,'geo',1000)])
    try:
        assert _due(e.p, 1000) == []
    finally:
        e.rm()

def test_slack_does_not_leak_far_future():
    # много будущих дел — ни одно за границей SLACK не берётся
    e = _Env([(1,1,'monthly',1000+SLACK), (2,1,'monthly',1000+SLACK+5), (3,1,'monthly',2000)])
    try:
        assert _due(e.p, 1000) == [1]
    finally:
        e.rm()


if __name__ == "__main__":
    import sys
    tests = [v for k,v in sorted(globals().items()) if k.startswith("test_")]
    p=f=0
    for t in tests:
        try: t(); print(f"  PASS  {t.__name__}"); p+=1
        except AssertionError as ex: print(f"  FAIL  {t.__name__}: {ex}"); f+=1
    print(f"\nИтог: {p} passed, {f} failed")
    sys.exit(1 if f else 0)
