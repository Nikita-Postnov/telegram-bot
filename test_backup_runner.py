"""Проверки целостности, подтверждения доставки и журнала резервных копий."""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import backup_runner as runner


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        db = sqlite3.connect(self.root / "reminders.db")
        db.execute("CREATE TABLE test (name TEXT)")
        db.execute("INSERT INTO test VALUES ('example')")
        db.commit()
        db.close()
        (self.root / "notes.json").write_text("[]")
        (self.root / "todos.json").write_text("{}")
        self.date = datetime(2026, 11, 9, 9, 0, tzinfo=ZoneInfo("Europe/Moscow"))

    def status(self):
        return json.loads((self.root / "backups/archive_backup_status.json").read_text())

    def history(self):
        return (self.root / "backups/archive_backup_history.jsonl").read_text().splitlines()

    def test_saves_verified_snapshot_and_successful_delivery(self):
        def accepted(archive, data, day, files, size):
            self.assertTrue(archive.is_file())
            self.assertGreater(size, 0)
            return 12345
        result = runner.run(data=self.root, now=self.date, deliver=accepted)
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.status()["telegram_message_id"], 12345)
        self.assertEqual(len(self.history()), 1)
        self.assertTrue((self.root / "backups/2026-11-09/reminders.db").is_file())
        self.assertEqual(len(result["sha256"]), 64)

    def test_delivery_failure_must_not_mark_backup_successful(self):
        def rejected(*args):
            raise runner.BackupFailure("Telegram API ok=false")
        with self.assertRaises(runner.BackupFailure):
            runner.run(data=self.root, now=self.date, deliver=rejected)
        self.assertEqual(self.status()["status"], "failed")
        self.assertIn("ok=false", self.status()["error"])
        self.assertTrue((self.root / "backups/2026-11-09/reminders.db").exists())

    def test_cleanup_failure_does_not_mark_delivery_failed(self):
        with patch.object(runner, "_prune", side_effect=OSError("readonly")):
            event = runner.run(data=self.root, now=self.date, deliver=lambda *args: 9876)
        self.assertEqual(event["status"], "success")
        self.assertEqual(event["telegram_message_id"], 9876)
        self.assertEqual(self.status()["status"], "success")

    def test_corrupted_database_does_not_send(self):
        (self.root / "reminders.db").write_text("not a sqlite database")
        with self.assertRaises(Exception):
            runner.run(data=self.root, now=self.date,
                       deliver=lambda *args: self.fail("Must not send invalid archive"))
        self.assertEqual(self.status()["status"], "failed")

    def test_missing_mandatory_files_does_not_send(self):
        (self.root / "notes.json").unlink()
        (self.root / "todos.json").unlink()
        with self.assertRaises(runner.BackupFailure):
            runner.run(data=self.root, now=self.date,
                       deliver=lambda *args: self.fail("Must not send incomplete backup"))
        self.assertEqual(self.status()["status"], "failed")

    def test_telegram_reject_response_fails_even_when_curl_exits_zero(self):
        fake = type("Result", (), {"returncode": 0, "stdout": '{"ok":false,"error_code":429}'})()
        (self.root / "bot_token.txt").write_text("testtoken")
        (self.root / "gpt_allowed_user_id.txt").write_text("123")
        with patch.object(runner.subprocess, "run", return_value=fake) as proc, patch.object(runner.time, "sleep"):
            with self.assertRaises(runner.BackupFailure):
                runner.telegram_deliver(self.root / "fake.tar.gz", self.root, "2026-11-09", 3, 200)
            self.assertEqual(proc.call_count, 3)

    def test_telegram_success_requires_message_id(self):
        fake = type("Result", (), {"returncode": 0, "stdout": '{"ok":true,"result":{"message_id":77}}'})()
        (self.root / "bot_token.txt").write_text("testtoken")
        (self.root / "gpt_allowed_user_id.txt").write_text("123")
        with patch.object(runner.subprocess, "run", return_value=fake):
            self.assertEqual(runner.telegram_deliver(self.root / "fake.tar.gz", self.root, "2026-11-09", 3, 200), 77)

    def test_history_keeps_failed_and_successful_attempts(self):
        with self.assertRaises(runner.BackupFailure):
            runner.run(data=self.root, now=self.date,
                       deliver=lambda *args: (_ for _ in ()).throw(runner.BackupFailure("fail")))
        runner.run(data=self.root, now=self.date, deliver=lambda *args: 99)
        self.assertEqual(len(self.history()), 2)
        self.assertEqual(self.status()["status"], "success")


if __name__ == "__main__":
    unittest.main()
