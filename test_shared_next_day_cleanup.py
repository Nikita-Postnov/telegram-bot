"""Регрессия ежедневной очистки выполненных пунктов общих списков."""
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import shared_core as S


def msk(day, hour=0, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=S.SHARED_DAY_TZ).timestamp()


class CompletedNextDayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.old_db = S.DB_PATH
        self.old_users = S.USERS_PATH
        self.old_now = S._now
        S.DB_PATH = self.root / "shared.db"
        S.USERS_PATH = self.root / "users.json"
        S.USERS_PATH.write_text('{"111":{"name":"Владелец"}}', encoding="utf-8")
        self.clock = msk(14, 20)
        S._now = lambda: self.clock
        S.init_db()

    def tearDown(self):
        S.DB_PATH = self.old_db
        S.USERS_PATH = self.old_users
        S._now = self.old_now
        S._last_completed_cleanup_day = None
        self.temp.cleanup()

    def move(self, day, hour=0, minute=0):
        self.clock = msk(day, hour, minute)

    def ids(self, list_id):
        return {row["id"] for row in S.list_detail(list_id, 111)["items"]}

    def rows(self, sql, values=()):
        with sqlite3.connect(S.DB_PATH) as c:
            c.row_factory = sqlite3.Row
            return c.execute(sql, values).fetchall()

    def test_completed_disappear_after_midnight_only_and_keep_undone(self):
        first = S.create_list(111, "Покупки")
        second = S.create_list(111, "Домашние дела", "todo")
        a, open_item = S.add_items(first, 111, ["Выполнено вчера", "Осталось"])
        b = S.add_items(second, 111, ["Готово"])[0]
        S.set_done(a, 111, True)
        S.set_done(b, 111, True)

        self.move(14, 23, 59)
        self.assertEqual(S.cleanup_completed(now=self.clock), 0)
        self.assertEqual(self.ids(first), {a, open_item})
        self.assertEqual(self.ids(second), {b})
        old_revs = [S.list_rev(first, 111), S.list_rev(second, 111)]
        old_events = len(self.rows("SELECT id FROM shared_events"))

        self.move(15, 0, 1)
        self.assertEqual(S.cleanup_completed(now=self.clock), 2)
        self.assertEqual(self.ids(first), {open_item})
        self.assertEqual(self.ids(second), set())
        self.assertEqual([S.list_rev(first, 111), S.list_rev(second, 111)],
                         [x + 1 for x in old_revs])
        self.assertEqual(len(self.rows("SELECT id FROM shared_events")), old_events)
        rows = self.rows(
            "SELECT list_id,actor,action,text FROM shared_history "
            "WHERE uid=0 ORDER BY list_id")
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["list_id"] for r in rows}, {first, second})
        self.assertTrue(all(r["actor"] == "NPCore" and r["action"] == "clear"
                            and r["text"] == "1" for r in rows))
        self.assertEqual(S.cleanup_completed(now=self.clock), 0)
        self.assertEqual(len(self.rows("SELECT id FROM shared_history WHERE uid=0")), 2)

    def test_marking_on_new_day_and_rechecking_does_not_delete_early(self):
        list_id = S.create_list(111, "Список")
        item = S.add_items(list_id, 111, ["Проверить"])[0]
        S.set_done(item, 111, True)
        original = self.rows("SELECT done_at FROM shared_items WHERE id=?", (item,))[0][0]
        self.move(14, 23, 59)
        S.edit_item(item, 111, "Проверено")
        self.assertEqual(self.rows("SELECT done_at FROM shared_items WHERE id=?", (item,))[0][0],
                         original)

        self.move(15, 0, 1)
        S.set_done(item, 111, False)
        self.assertIsNone(self.rows("SELECT done_at FROM shared_items WHERE id=?", (item,))[0][0])
        S.set_done(item, 111, True)
        self.assertEqual(S.cleanup_completed(now=self.clock), 0)
        self.assertEqual(self.ids(list_id), {item})
        self.move(16, 0, 1)
        self.assertEqual(S.cleanup_completed(now=self.clock), 1)
        self.assertEqual(self.ids(list_id), set())

    def test_first_access_on_new_day_also_cleans_when_bot_tick_was_offline(self):
        list_id = S.create_list(111, "Список")
        gone, retained = S.add_items(list_id, 111, ["Сделано", "Не готово"])
        S.set_done(gone, 111, True)
        self.move(15, 0, 2)
        self.assertEqual([r["id"] for r in S.list_detail(list_id, 111)["items"]],
                         [retained])
        self.assertEqual(S.lists_for(111)["lists"][0]["total"], 1)
        self.assertEqual(S.list_rev(list_id, 111),
                         self.rows("SELECT rev FROM shared_lists WHERE id=?", (list_id,))[0][0])

    def test_legacy_completed_get_grace_until_tomorrow(self):
        original = self.root / "legacy.db"
        with sqlite3.connect(original) as c:
            c.execute("CREATE TABLE shared_items ("
                      "id INTEGER PRIMARY KEY AUTOINCREMENT,list_id INTEGER NOT NULL,"
                      "text TEXT NOT NULL,done INTEGER NOT NULL DEFAULT 0,"
                      "added_by INTEGER NOT NULL,done_by INTEGER,"
                      "created_at REAL NOT NULL,updated_at REAL NOT NULL,"
                      "version INTEGER NOT NULL DEFAULT 1)")
            c.execute("INSERT INTO shared_items("
                      "list_id,text,done,added_by,done_by,created_at,updated_at) "
                      "VALUES (1,'Старый выполненный',1,111,111,100,100)")
        S.DB_PATH = original
        S.init_db()
        list_id = S.create_list(111, "Старый список")
        self.assertEqual(list_id, 1)
        stamped = self.rows("SELECT done_at FROM shared_items WHERE id=1")[0][0]
        self.assertEqual(stamped, self.clock)
        self.assertEqual(S.cleanup_completed(now=self.clock), 0)
        self.assertEqual(len(self.rows("SELECT id FROM shared_items")), 1)
        self.move(15, 0, 1)
        self.assertEqual(S.cleanup_completed(now=self.clock), 1)
        self.assertEqual(len(self.rows("SELECT id FROM shared_items")), 0)

    def test_repeated_same_day_cleanup_no_duplicate_history_or_premature_delete(self):
        lid = S.create_list(111, "Календарь")
        old = S.add_items(lid, 111, ["Сделано"])[0]
        S.set_done(old, 111, True)
        self.move(15, 0, 1)
        self.assertEqual(S.cleanup_completed(), 1)
        fresh = S.add_items(lid, 111, ["Сегодня"])[0]
        S.set_done(fresh, 111, True)
        self.assertEqual(S.cleanup_completed(), 0)
        self.assertEqual(self.ids(lid), {fresh})
        self.assertEqual(len(self.rows("SELECT id FROM shared_history WHERE uid=0")), 1)


if __name__ == "__main__":
    unittest.main()
