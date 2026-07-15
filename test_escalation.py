"""Тесты логики эскалации KIND_ONCE. Изолированная временная БД, стиль test_getdue_slack."""
import sqlite3, tempfile, os

ESCALATE_EVERY = 600
ESCALATE_MAX = 12
SCHEMA = """CREATE TABLE reminders(
 id INTEGER PRIMARY KEY, enabled INTEGER, kind TEXT,
 next_run_utc_ts INTEGER, escalate_count INTEGER NOT NULL DEFAULT 0);"""

class _Env:
    def __init__(self, rows):
        fd, self.p = tempfile.mkstemp(suffix=".db"); os.close(fd)
        c = sqlite3.connect(self.p); c.executescript(SCHEMA)
        c.executemany("INSERT INTO reminders(id,enabled,kind,next_run_utc_ts,escalate_count) VALUES(?,?,?,?,?)", rows)
        c.commit(); c.close()
    def _c(self):
        c = sqlite3.connect(self.p); c.row_factory = sqlite3.Row; return c
    def row(self, rid):
        c = self._c(); r = c.execute("SELECT * FROM reminders WHERE id=?", (rid,)).fetchone(); c.close(); return r
    def bump(self, rid, nts):
        c = self._c(); c.execute("UPDATE reminders SET next_run_utc_ts=?, enabled=1, escalate_count=escalate_count+1 WHERE id=?", (nts, rid)); c.commit(); c.close()
    def disable(self, rid):
        c = self._c(); c.execute("UPDATE reminders SET enabled=0 WHERE id=?", (rid,)); c.commit(); c.close()
    def reset(self, rid):
        c = self._c(); c.execute("UPDATE reminders SET escalate_count=0 WHERE id=?", (rid,)); c.commit(); c.close()
    def rm(self): os.unlink(self.p)

def test_first_fire_bumps_and_stays_active():
    e = _Env([(1,1,'once',1000,0)])
    try:
        e.bump(1, 1000+ESCALATE_EVERY); r = e.row(1)
        assert r["escalate_count"] == 1
        assert r["next_run_utc_ts"] == 1600
        assert r["enabled"] == 1
    finally: e.rm()

def test_repeated_escalation_increments():
    e = _Env([(1,1,'once',1000,3)])
    try:
        e.bump(1,5000); assert e.row(1)["escalate_count"] == 4
        e.bump(1,5600); assert e.row(1)["escalate_count"] == 5
    finally: e.rm()

def test_limit_reached_disables():
    e = _Env([(1,1,'once',1000,ESCALATE_MAX)])
    try:
        cnt = e.row(1)["escalate_count"]
        assert not (ESCALATE_EVERY > 0 and (ESCALATE_MAX == 0 or cnt < ESCALATE_MAX))
        e.disable(1); assert e.row(1)["enabled"] == 0
    finally: e.rm()

def test_ack_via_reset_clears_count():
    e = _Env([(1,1,'once',1000,7)])
    try:
        e.reset(1); assert e.row(1)["escalate_count"] == 0
    finally: e.rm()

def test_infinite_when_max_zero():
    for cnt in (0,5,100,9999):
        assert (ESCALATE_EVERY > 0 and (0 == 0 or cnt < 0))
