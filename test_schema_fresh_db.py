"""Новая база (переезд, восстановление без архива): все таблицы и колонки, которыми пользуется код, создаются сами.
Раньше часть существовала только на живой базе — /places, место, поиск и «Готово» у напоминаний ломались."""
import asyncio
import glob
import os
import re
import sqlite3

import db as dbmod

HERE = os.path.dirname(os.path.abspath(__file__))
# создаются своими модулями при первом обращении или живут в другой базе/скрипте
LAZY_OR_ELSEWHERE = {"sqlite_master", "_migrations", "reminders_archive", "todos", "meta", "items", "rag_vec",
                     "sem_index", "subscriptions", "shared_lists", "shared_members", "shared_items", "shared_events",
                     "watchers", "watch_history", "watch_events", "geocode_cache", "rem_vk_msgs"}


def _code():
    for f in glob.glob(os.path.join(HERE, "*.py")):
        b = os.path.basename(f)
        if not b.startswith(("test_", "_testkit", "backfill_")):
            yield b, open(f, encoding="utf-8").read()


def test_every_table_used_in_code_exists_on_fresh_db(tmp_path):
    asyncio.run(dbmod.Db(tmp_path / "r.db").init())
    c = sqlite3.connect(tmp_path / "r.db")
    have = {r[0] for r in c.execute("SELECT name FROM sqlite_master")}
    used = set()
    for _, s in _code():
        for m in re.finditer(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+([a-z_]+)\b", s):
            used.add(m.group(1))
    created_lazily = set()
    for _, s in _code():
        created_lazily |= set(re.findall(r"CREATE (?:VIRTUAL )?TABLE IF NOT EXISTS ([a-z_]+)", s))
    # Аудит расписаний создаётся отдельным модулем Dashboard.
    # db.py проверяет наличие таблицы перед обращением и работает без аудита.
    # The MiniApp trash table is optional for Telegram task allocation;
    # todo_addon checks sqlite_master before a read-only query.
    external_optional = {"reminder_schedule_audit_context", "np_personal_trash"}
    missing = sorted(t for t in used if t not in have and t not in LAZY_OR_ELSEWHERE
                     and t not in external_optional and t not in created_lazily
                     and len(t) > 2)
    assert not missing, f"таблицы есть только на живой базе: {missing}"
    for t in LAZY_OR_ELSEWHERE - {"sqlite_master", "reminders_archive", "todos", "_migrations"}:
        assert t in created_lazily, f"{t}: в коде нет CREATE TABLE IF NOT EXISTS"


def test_reminders_columns_used_in_code_exist(tmp_path):
    asyncio.run(dbmod.Db(tmp_path / "r.db").init())
    c = sqlite3.connect(tmp_path / "r.db")
    cols = {r[1] for r in c.execute("PRAGMA table_info(reminders)")}
    us = {r[1] for r in c.execute("PRAGMA table_info(user_settings)")}
    for need in ("cmd_msg_id", "card_msg_id", "escalate_count", "checklist", "cron_expr", "geo_lat", "geo_lon",
                 "geo_radius_m", "geo_place_name", "trigger_type", "was_in_zone", "not_before_local_hhmm",
                 "not_after_local_hhmm", "attachments", "attachment_file_id", "attachment_type", "vk_peer_id"):
        assert need in cols, need
    assert {"timezone", "escalate_every"} <= us
    # UPDATE/SELECT reminders SET x — каждая колонка из кода существует
    for _, s in _code():
        for m in re.finditer(r"UPDATE reminders SET ([^\"']+?)(?: WHERE|\"|')", s):
            for col in re.findall(r"([a-z_]+)\s*=", m.group(1)):
                assert col in cols, f"UPDATE reminders SET {col}: колонки нет"


def test_init_is_idempotent_on_existing_db(tmp_path):
    p = tmp_path / "r.db"
    asyncio.run(dbmod.Db(p).init())
    c = sqlite3.connect(p)
    c.execute("INSERT INTO reminders(chat_id,user_id,text,kind,next_run_utc_ts,created_at_utc_ts) VALUES(1,1,'x','once',1,1)")
    c.commit()
    c.close()
    asyncio.run(dbmod.Db(p).init())                     # второй старт: ничего не теряется, ошибок нет
    assert sqlite3.connect(p).execute("SELECT COUNT(*) FROM reminders").fetchone()[0] == 1
