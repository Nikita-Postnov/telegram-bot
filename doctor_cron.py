#!/usr/bin/env python3
"""Ежедневный прогон проверок целостности данных (те же чекеры, что /doctor).
Читает данные напрямую (sync sqlite + JSON) — не зависит от живого бота.
Шлёт отчёт владельцу через urllib (cron под LD_PRELOAD → proxychains → активный прокси).

Запуск: cron 0 8 * * *. Переиспользует doctor_core (единый источник чекеров)."""
from __future__ import annotations
import json
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

_BASE = Path("/root/telegram_bot")
_DATA = _BASE / "Data"
sys.path.insert(0, str(_BASE))

import doctor_core as core  # noqa: E402
import notes_storage as NS  # noqa: E402


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip()


def _load_json(name: str, default):
    try:
        return json.loads((_DATA / name).read_text(encoding="utf-8"))
    except Exception:
        return default


def _load_db() -> tuple[list[dict], set]:
    conn = sqlite3.connect(str(_DATA / "reminders.db"))
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM reminders").fetchall()]
        fts = {
            r["ref_id"]
            for r in conn.execute(
                "SELECT DISTINCT ref_id FROM search_index WHERE kind='reminder'"
            ).fetchall()
            if r["ref_id"] is not None
        }
    finally:
        conn.close()
    return rows, fts


def build_sections() -> dict:
    rows, fts = _load_db()
    db_ids = {r["id"] for r in rows if r.get("id") is not None}
    now = int(time.time())
    out = {}

    def _safe(title, fn):
        try:
            out[title] = fn()
        except Exception as e:
            out[title] = [core.Issue("crit", "checker_error", f"{title}: {e!r}")]

    _safe("Напоминания", lambda: core.check_reminders(rows, now))
    _safe("FTS-индекс", lambda: core.check_fts_orphans(db_ids, fts))
    _safe("Заметки", lambda: core.check_notes(
        _load_json("notes.json", []), NS.normalize_tag, NS.dedupe_note_tags))
    _safe("Дни рождения", lambda: core.check_birthdays(_load_json("birthdays.json", [])))
    _safe("Задачи", lambda: core.check_todos(_load_json("todos.json", {})))
    return out


def send_tg(text: str, _opener=None) -> bool:
    if _opener is None:
        _opener = urllib.request.urlopen
    try:
        token = _read(_DATA / "bot_token.txt")
        chat_id = _read(_DATA / "gpt_allowed_user_id.txt")
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        _opener(req, timeout=15)
        return True
    except Exception as e:
        print(f"doctor_cron: send failed: {e}", file=sys.stderr)
        return False


def main() -> int:
    sections = build_sections()
    text = "🩺 Ежедневная проверка целостности\n\n" + core.format_report(sections)
    ok = send_tg(text)
    # exit-code для cron-логов: 0 всегда (проверка отработала), даже если данные грязные
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
