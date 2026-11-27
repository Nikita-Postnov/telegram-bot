from __future__ import annotations

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from config import (
    ENABLED_ACTIVE, ENABLED_PAUSED, ENABLED_DISABLED,
    KIND_ONCE, KIND_EVERY, KIND_WEEKDAYS, KIND_WEEKLY, KIND_GEO,
    KIND_MONTHLY, KIND_YEARLY, KIND_MULTI_WEEKLY, KIND_CRON,
    DEFAULT_TZ_KEY, now_utc_ts,
)

# ─────────────────────────────────────────────
#  Data model
# ─────────────────────────────────────────────


@dataclass(frozen=True)
class ReminderRow:
    id: int
    chat_id: int
    user_id: int
    thread_id: Optional[int]
    text: str
    kind: str
    interval_seconds: Optional[int]
    weekday_time_hhmm: Optional[str]
    next_run_utc_ts: int
    enabled: int
    created_at_utc_ts: int
    source: str = "tg"
    vk_peer_id: Optional[int] = None
    attachment_file_id: Optional[str] = None
    attachment_type: Optional[str] = None
    cron_expr: Optional[str] = None
    geo_lat: Optional[float] = None
    geo_lon: Optional[float] = None
    geo_radius_m: Optional[int] = None
    geo_place_name: Optional[str] = None
    trigger_type: Optional[str] = None
    not_before_local_hhmm: Optional[str] = None
    not_after_local_hhmm: Optional[str] = None
    checklist: Optional[str] = None
    cmd_msg_id: Optional[int] = None
    card_msg_id: Optional[int] = None
    escalate_count: int = 0
    pause_until_utc_ts: Optional[int] = None
    attachments: Optional[str] = None


POLLER_DUE_SLACK = 1  # сек look-ahead: дело на границе секунды не промахивается
                      # мимо выборки из-за округления now_utc_ts() вниз.


# Колонки reminders сверх базовых (как на живой базе). Добавляются при старте, если их нет.
_REMINDER_EXTRA_COLUMNS = [
    ("attachment_file_id", "TEXT NULL"), ("attachment_type", "TEXT NULL"),
    ("cron_expr", "TEXT"), ("geo_lat", "REAL"), ("geo_lon", "REAL"), ("geo_radius_m", "INTEGER DEFAULT 200"),
    ("geo_place_name", "TEXT"), ("trigger_type", "TEXT NOT NULL DEFAULT 'enter'"),
    ("was_in_zone", "INTEGER NOT NULL DEFAULT 0"), ("not_before_local_hhmm", "TEXT"), ("not_after_local_hhmm", "TEXT"),
    ("checklist", "TEXT"), ("cmd_msg_id", "INTEGER"), ("card_msg_id", "INTEGER"),
    ("escalate_count", "INTEGER NOT NULL DEFAULT 0"), ("attachments", "TEXT"),
    ("pause_until_utc_ts", "INTEGER"),
]


_EXTRA_TABLES = [
    "CREATE TABLE IF NOT EXISTS user_locations (user_id INTEGER PRIMARY KEY, lat REAL NOT NULL, lon REAL NOT NULL, "
    "updated_at INTEGER NOT NULL, live_location_until INTEGER)",
    "CREATE TABLE IF NOT EXISTS rem_msgs (rem_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, "
    "ts INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_rem_msgs ON rem_msgs(rem_id, chat_id)",
    "CREATE TABLE IF NOT EXISTS places (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL, "
    "lat REAL NOT NULL, lon REAL NOT NULL, address TEXT, created_at INTEGER NOT NULL, "
    "radius_m INTEGER NOT NULL DEFAULT 200, UNIQUE(user_id, name))",
    "CREATE TABLE IF NOT EXISTS place_aliases (id INTEGER PRIMARY KEY AUTOINCREMENT, place_id INTEGER NOT NULL, "
    "alias TEXT NOT NULL, alias_lemma TEXT NOT NULL, created_at INTEGER NOT NULL, UNIQUE(place_id, alias_lemma))",
    "CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(kind UNINDEXED, ref_id UNINDEXED, user_id UNINDEXED, "
    "text, roots)",
]


class Db:

    def __init__(self, path: Path) -> None:
        self._path = path
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = asyncio.Lock()

    def _reconnect(self) -> None:
        """Re-create SQLite connection on 'file is not a database' DatabaseError."""
        import logging
        try:
            self._conn.close()
        except Exception:
            pass
        try:
            self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            logging.warning("db: connection re-created after DatabaseError")
        except Exception as e:
            logging.exception("db: reconnect failed: %r", e)

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, params)

    def _exec_commit(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        for attempt in range(2):
            try:
                cur = self._conn.execute(sql, params)
                self._conn.commit()
                return cur
            except sqlite3.DatabaseError as e:
                if attempt == 0 and "file is not a database" in str(e):
                    self._reconnect()
                    continue
                raise

    @staticmethod
    def _row_to_model(r: sqlite3.Row) -> ReminderRow:
        keys = r.keys() if hasattr(r, "keys") else []
        return ReminderRow(
            id=int(r["id"]),
            chat_id=int(r["chat_id"]),
            user_id=int(r["user_id"]),
            thread_id=int(r["thread_id"]) if r["thread_id"] is not None else None,
            text=str(r["text"]),
            kind=str(r["kind"]),
            interval_seconds=int(r["interval_seconds"]) if r["interval_seconds"] is not None else None,
            weekday_time_hhmm=str(r["weekday_time_hhmm"]) if r["weekday_time_hhmm"] is not None else None,
            next_run_utc_ts=int(r["next_run_utc_ts"]),
            enabled=int(r["enabled"]),
            created_at_utc_ts=int(r["created_at_utc_ts"]),
            source=str(r["source"]) if "source" in keys else "tg",
            vk_peer_id=int(r["vk_peer_id"]) if "vk_peer_id" in keys and r["vk_peer_id"] is not None else None,
            attachment_file_id=str(r["attachment_file_id"]) if "attachment_file_id" in keys and r["attachment_file_id"] is not None else None,
            attachment_type=str(r["attachment_type"]) if "attachment_type" in keys and r["attachment_type"] is not None else None,
            attachments=str(r["attachments"]) if "attachments" in keys and r["attachments"] is not None else None,
            cron_expr=str(r["cron_expr"]) if "cron_expr" in keys and r["cron_expr"] is not None else None,
            geo_lat=float(r["geo_lat"]) if "geo_lat" in keys and r["geo_lat"] is not None else None,
            geo_lon=float(r["geo_lon"]) if "geo_lon" in keys and r["geo_lon"] is not None else None,
            geo_radius_m=int(r["geo_radius_m"]) if "geo_radius_m" in keys and r["geo_radius_m"] is not None else None,
            geo_place_name=str(r["geo_place_name"]) if "geo_place_name" in keys and r["geo_place_name"] is not None else None,
            trigger_type=str(r["trigger_type"]) if "trigger_type" in keys and r["trigger_type"] is not None else None,
            not_before_local_hhmm=str(r["not_before_local_hhmm"]) if "not_before_local_hhmm" in keys and r["not_before_local_hhmm"] is not None else None,
            not_after_local_hhmm=str(r["not_after_local_hhmm"]) if "not_after_local_hhmm" in keys and r["not_after_local_hhmm"] is not None else None,
            checklist=str(r["checklist"]) if "checklist" in keys and r["checklist"] is not None else None,
            cmd_msg_id=int(r["cmd_msg_id"]) if "cmd_msg_id" in keys and r["cmd_msg_id"] is not None else None,
            card_msg_id=int(r["card_msg_id"]) if "card_msg_id" in keys and r["card_msg_id"] is not None else None,
            escalate_count=int(r["escalate_count"]) if "escalate_count" in keys and r["escalate_count"] is not None else 0,
            pause_until_utc_ts=int(r["pause_until_utc_ts"]) if "pause_until_utc_ts" in keys and r["pause_until_utc_ts"] is not None else None,
        )

    def _exec_fetchall(self, sql: str, params: tuple) -> list:
        for attempt in range(2):
            try:
                return self._conn.execute(sql, params).fetchall()
            except sqlite3.DatabaseError as e:
                if attempt == 0 and "file is not a database" in str(e):
                    self._reconnect()
                    continue
                raise

    def _exec_fetchone(self, sql: str, params: tuple):
        for attempt in range(2):
            try:
                return self._conn.execute(sql, params).fetchone()
            except sqlite3.DatabaseError as e:
                if attempt == 0 and "file is not a database" in str(e):
                    self._reconnect()
                    continue
                raise

    async def _fetch_rows(self, sql: str, params: tuple = ()) -> list[ReminderRow]:
        async with self._lock:
            data = await asyncio.to_thread(self._exec_fetchall, sql, params)
        return [self._row_to_model(r) for r in data]

    async def fetch_all_reminders_raw(self) -> list[dict]:
        """ВСЕ напоминания (вкл. disabled/geo) как dict — для /doctor."""
        async with self._lock:
            data = await asyncio.to_thread(self._exec_fetchall, "SELECT * FROM reminders", ())
        return [dict(r) for r in data]

    async def fetch_fts_reminder_ids(self) -> set:
        """ref_id из FTS для kind='reminder' — для проверки осиротевших."""
        async with self._lock:
            data = await asyncio.to_thread(
                self._exec_fetchall,
                "SELECT DISTINCT ref_id FROM search_index WHERE kind='reminder'", ())
        return {r["ref_id"] for r in data if r["ref_id"] is not None}


    async def fetch_geocode_kinds(self) -> set:
        """DISTINCT kind из geocode_cache — для /doctor (проверка покрытия TTL)."""
        async with self._lock:
            data = await asyncio.to_thread(
                self._exec_fetchall, "SELECT DISTINCT kind FROM geocode_cache", ())
        return {r[0] for r in data if r[0] is not None}
    async def _fetch_scalar(self, sql: str, params: tuple = ()) -> Optional[int]:
        async with self._lock:
            row = await asyncio.to_thread(self._exec_fetchone, sql, params)
        if row is None or row[0] is None:
            return None
        return int(row[0])

    async def _insert(self, sql: str, params: tuple) -> int:
        async with self._lock:
            cur = await asyncio.to_thread(self._exec_commit, sql, params)
            return int(cur.lastrowid)

    async def _update(self, sql: str, params: tuple) -> int:
        async with self._lock:
            cur = await asyncio.to_thread(self._exec_commit, sql, params)
            return int(cur.rowcount)


    async def get_unfinished_sent_deliveries(
        self, limit: int = 20
    ) -> list[dict]:
        #НП: Находим подтверждённые обычные доставки без нового расписания.
        #НП: Повторное сообщение Telegram для этих записей запрещено.
        if not 1 <= limit <= 100:
            raise ValueError("Invalid delivery reconciliation limit")
        async with self._lock:
            def read():
                rows = self._conn.execute(
                    "SELECT a.id, a.reminder_id, a.scheduled_ts "
                    "FROM reminder_delivery_attempts AS a "
                    "JOIN reminders AS r ON r.id=a.reminder_id "
                    "WHERE a.state='sent' "
                    "AND r.enabled=? "
                    "AND r.next_run_utc_ts=a.scheduled_ts "
                    "ORDER BY a.id LIMIT ?",
                    (ENABLED_ACTIVE, limit),
                ).fetchall()
                return [dict(row) for row in rows]
            return await asyncio.to_thread(read)

    async def get_unfinished_sent_recoveries(
        self, limit: int = 20
    ) -> list[dict]:
        #НП: Находим отправленные повторы с незавершённым расписанием.
        #НП: Чтение не создаёт повторных сообщений Telegram.
        if not 1 <= limit <= 100:
            raise ValueError("Invalid recovery reconciliation limit")
        async with self._lock:
            def read():
                rows = self._conn.execute(
                    "SELECT q.id, q.reminder_id, q.scheduled_ts, "
                    "q.user_id, r.chat_id "
                    "FROM reminder_delivery_recovery AS q "
                    "JOIN reminders AS r ON r.id=q.reminder_id "
                    "WHERE q.state='sent' "
                    "AND r.user_id=q.user_id "
                    "AND r.enabled=? "
                    "AND r.next_run_utc_ts=q.scheduled_ts "
                    "ORDER BY q.id LIMIT ?",
                    (ENABLED_ACTIVE, limit),
                ).fetchall()
                return [dict(row) for row in rows]
            return await asyncio.to_thread(read)

    async def get_pending_delivery_recoveries(
        self, limit: int = 20
    ) -> list[dict]:
        #НП: Выбираем только актуальные запросы на повторную доставку.
        #НП: Получение очереди не меняет состояние базы.
        if not 1 <= limit <= 100:
            raise ValueError("Invalid recovery queue limit")
        async with self._lock:
            def read():
                rows = self._conn.execute(
                    "SELECT q.id, q.reminder_id, q.scheduled_ts, "
                    "q.user_id, r.chat_id "
                    "FROM reminder_delivery_recovery AS q "
                    "JOIN reminders AS r ON r.id=q.reminder_id "
                    "WHERE q.state='pending' "
                    "AND r.user_id=q.user_id "
                    "AND r.enabled=? "
                    "AND r.next_run_utc_ts=q.scheduled_ts "
                    "ORDER BY q.created_ts, q.id LIMIT ?",
                    (ENABLED_ACTIVE, limit),
                ).fetchall()
                return [dict(row) for row in rows]
            return await asyncio.to_thread(read)

    async def record_sent_recovery(
        self, recovery_id: int, chat_id: int,
        message_id: int, completed_ts: int
    ) -> bool:
        #НП: Фиксируем успешный повтор и сообщение одной транзакцией.
        #НП: Исходное расписание и журнал попыток не изменяем.
        async with self._lock:
            def run():
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    row = self._conn.execute(
                        "SELECT reminder_id FROM reminder_delivery_recovery "
                        "WHERE id=? AND state='sending'",
                        (recovery_id,),
                    ).fetchone()
                    if row is None:
                        self._conn.rollback()
                        return False
                    reminder_id = int(row[0])
                    cur = self._conn.execute(
                        "UPDATE reminder_delivery_recovery "
                        "SET state='sent', completed_ts=?, "
                        "telegram_message_id=?, error_type=NULL "
                        "WHERE id=? AND state='sending'",
                        (completed_ts, message_id, recovery_id),
                    )
                    if cur.rowcount != 1:
                        self._conn.rollback()
                        return False
                    self._conn.execute(
                        "INSERT INTO rem_msgs(rem_id,chat_id,msg_id,ts) "
                        "VALUES(?,?,?,?)",
                        (reminder_id, chat_id, message_id, completed_ts),
                    )
                    self._conn.commit()
                    return True
                except BaseException:
                    self._conn.rollback()
                    raise
            return await asyncio.to_thread(run)

    async def mark_uncertain_recovery(
        self, recovery_id: int, completed_ts: int,
        error_type: str, telegram_message_id=None
    ) -> bool:
        #НП: После ошибки запрещаем автоматическую повторную отправку.
        return bool(await self._update(
            "UPDATE reminder_delivery_recovery "
            "SET state='uncertain', completed_ts=?, "
            "error_type=?, telegram_message_id=? "
            "WHERE id=? AND state='sending'",
            (
                completed_ts, error_type,
                telegram_message_id, recovery_id,
            ),
        ))

    async def claim_delivery_recovery(
        self, recovery_id: int
    ) -> bool:
        #НП: Только один исполнитель получает право на повторную отправку.
        #НП: После перехода в sending автоматический повтор запрещён.
        async with self._lock:
            def run():
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    cur = self._conn.execute(
                        "UPDATE reminder_delivery_recovery "
                        "SET state='sending' "
                        "WHERE id=? AND state='pending' "
                        "AND EXISTS ("
                        "SELECT 1 FROM reminders AS r "
                        "WHERE r.id=reminder_delivery_recovery.reminder_id "
                        "AND r.user_id=reminder_delivery_recovery.user_id "
                        "AND r.enabled=? "
                        "AND r.next_run_utc_ts="
                        "reminder_delivery_recovery.scheduled_ts"
                        ")",
                        (recovery_id, ENABLED_ACTIVE),
                    )
                    claimed = cur.rowcount == 1
                    self._conn.commit()
                    return claimed
                except BaseException:
                    self._conn.rollback()
                    raise
            return await asyncio.to_thread(run)

    async def request_delivery_recovery(
        self, user_id: int, reminder_id: int,
        scheduled_ts: int, created_ts: int
    ) -> bool:
        #НП: Запрос на повтор создаём атомарно и только для своего напоминания.
        #НП: Повтор не меняет исходный срок и допускается один раз.
        async with self._lock:
            def run():
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO reminder_delivery_recovery "
                        "(reminder_id, scheduled_ts, user_id, state, created_ts) "
                        "SELECT r.id, a.scheduled_ts, r.user_id, 'pending', ? "
                        "FROM reminders AS r "
                        "JOIN reminder_delivery_attempts AS a "
                        "ON a.reminder_id=r.id "
                        "WHERE r.id=? AND r.user_id=? "
                        "AND r.enabled=? "
                        "AND r.next_run_utc_ts=? "
                        "AND a.scheduled_ts=? "
                        "AND a.state IN ('sending','uncertain','failed')",
                        (
                            created_ts, reminder_id, user_id,
                            ENABLED_ACTIVE, scheduled_ts, scheduled_ts,
                        ),
                    )
                    inserted = cur.rowcount == 1
                    self._conn.commit()
                    return inserted
                except BaseException:
                    self._conn.rollback()
                    raise
            return await asyncio.to_thread(run)

    async def continue_uncertain_calendar_schedule(
        self, user_id: int, reminder_id: int, scheduled_ts: int,
        tz, expected_next: Optional[int] = None,
    ) -> Optional[int]:
        """Preview/confirm skipping one uncertain delivery, without sending."""
        from datetime import datetime
        from utils import (
            parse_hhmm, decode_weekly_spec, decode_multi_weekly_spec,
            decode_monthly_spec, decode_yearly_spec, next_weekday_occurrence,
            next_weekday_at, next_multi_weekday_at, next_monthly_at,
            next_yearly_at,
        )

        def run():
            c = self._conn
            try:
                c.execute("BEGIN IMMEDIATE")
                now = now_utc_ts()
                row = c.execute(
                    "SELECT r.* FROM reminders AS r "
                    "JOIN reminder_delivery_attempts AS a ON a.reminder_id=r.id "
                    "WHERE r.id=? AND r.user_id=? AND r.enabled=? "
                    "AND r.next_run_utc_ts=? AND a.scheduled_ts=? "
                    "AND a.state='uncertain' AND a.completed_ts IS NOT NULL "
                    "AND a.completed_ts<=? AND a.scheduled_ts<? "
                    "AND NOT EXISTS (SELECT 1 FROM reminder_delivery_recovery AS q "
                    "WHERE q.reminder_id=r.id AND q.scheduled_ts=a.scheduled_ts)",
                    (reminder_id, user_id, ENABLED_ACTIVE, scheduled_ts,
                     scheduled_ts, now, now),
                ).fetchone()
                if (row is None or not row["weekday_time_hhmm"]
                    or ("precompleted_due_ts" in row.keys()
                        and row["precompleted_due_ts"] is not None
                        and int(row["precompleted_due_ts"]) > now)):
                    c.rollback()
                    return None
                local_now = datetime.fromtimestamp(now, tz)
                spec = row["weekday_time_hhmm"]
                try:
                    if row["kind"] == KIND_WEEKDAYS:
                        nxt = next_weekday_occurrence(local_now, parse_hhmm(spec))
                    elif row["kind"] == KIND_WEEKLY:
                        nxt = next_weekday_at(local_now, *decode_weekly_spec(spec))
                    elif row["kind"] == KIND_MULTI_WEEKLY:
                        days, clock = decode_multi_weekly_spec(spec)
                        if not days or any(d < 0 or d > 6 for d in days):
                            raise ValueError('invalid weekdays')
                        nxt = next_multi_weekday_at(local_now, days, clock)
                    elif row["kind"] == KIND_MONTHLY:
                        day, clock = decode_monthly_spec(spec)
                        if not 1 <= day <= 31:
                            raise ValueError('invalid monthly day')
                        nxt = next_monthly_at(local_now, day, clock)
                    elif row["kind"] == KIND_YEARLY:
                        month, day, clock = decode_yearly_spec(spec)
                        if not (1 <= month <= 12 and 1 <= day <= 31):
                            raise ValueError('invalid yearly date')
                        nxt = next_yearly_at(local_now, month, day, clock)
                    else:
                        c.rollback()
                        return None
                    next_ts = int(nxt.timestamp())
                except (ValueError, TypeError, OverflowError):
                    c.rollback()
                    return None
                if next_ts <= max(now, scheduled_ts):
                    c.rollback()
                    return None
                if expected_next is None:
                    c.rollback()
                    return next_ts
                if next_ts != expected_next:
                    c.rollback()
                    return None
                audit = bool(c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='reminder_schedule_audit_context'"
                ).fetchone())
                if audit:
                    c.execute(
                        "INSERT INTO reminder_schedule_audit_context "
                        "(reminder_id,action,source,actor_user_id) VALUES (?,?,?,?) "
                        "ON CONFLICT(reminder_id) DO UPDATE SET "
                        "action=excluded.action,source=excluded.source,"
                        "actor_user_id=excluded.actor_user_id",
                        (reminder_id, "delivery_skip", "telegram_bot", user_id),
                    )
                changed = c.execute(
                    "UPDATE reminders SET next_run_utc_ts=?, escalate_count=0 "
                    "WHERE id=? AND user_id=? AND enabled=? AND next_run_utc_ts=?",
                    (next_ts, reminder_id, user_id, ENABLED_ACTIVE, scheduled_ts),
                ).rowcount
                if changed != 1:
                    c.rollback()
                    return None
                if audit:
                    c.execute("DELETE FROM reminder_schedule_audit_context WHERE reminder_id=?",
                              (reminder_id,))
                c.commit()
                return next_ts
            except BaseException:
                c.rollback()
                raise

        async with self._lock:
            return await asyncio.to_thread(run)

    async def count_pending_delivery_recoveries(
        self, user_id: int
    ) -> int:
        #НП: Считаем ожидающие отправки повторы только пользователя.
        async with self._lock:
            def read():
                row = self._conn.execute(
                    "SELECT COUNT(*) "
                    "FROM reminder_delivery_recovery AS q "
                    "JOIN reminders AS r ON r.id=q.reminder_id "
                    "WHERE q.user_id=? AND r.user_id=q.user_id "
                    "AND r.enabled=? "
                    "AND r.next_run_utc_ts=q.scheduled_ts "
                    "AND q.state='pending'",
                    (user_id, ENABLED_ACTIVE),
                ).fetchone()
                return int(row[0])
            return await asyncio.to_thread(read)

    async def count_uncertain_delivery_recoveries(
        self, user_id: int
    ) -> int:
        #НП: Показываем неопределённые повторы без права на автоповтор.
        async with self._lock:
            def read():
                row = self._conn.execute(
                    "SELECT COUNT(*) "
                    "FROM reminder_delivery_recovery AS q "
                    "JOIN reminders AS r ON r.id=q.reminder_id "
                    "WHERE q.user_id=? AND r.user_id=q.user_id "
                    "AND r.enabled=? "
                    "AND r.next_run_utc_ts=q.scheduled_ts "
                    "AND q.state='uncertain'",
                    (user_id, ENABLED_ACTIVE),
                ).fetchone()
                return int(row[0])
            return await asyncio.to_thread(read)

    async def count_delivery_issues(self, user_id: int) -> int:
        #НП: Считаем только актуальные проблемы доставки пользователя.
        #НП: Архивные попытки сохраняются в журнале, но не в счётчике.
        async with self._lock:
            def read():
                row = self._conn.execute(
                    "SELECT COUNT(*) "
                    "FROM reminder_delivery_attempts AS a "
                    "JOIN reminders AS r ON r.id=a.reminder_id "
                    "WHERE r.user_id=? "
                    "AND r.enabled=1 "
                    "AND r.next_run_utc_ts=a.scheduled_ts "
                                        "AND NOT EXISTS ("
                    "SELECT 1 FROM reminder_delivery_recovery AS q "
                    "WHERE q.reminder_id=a.reminder_id "
                    "AND q.scheduled_ts=a.scheduled_ts "
                    ") "
                    "AND a.state IN ('sending','uncertain','failed')",
                    (user_id,),
                ).fetchone()
                return int(row[0])
            return await asyncio.to_thread(read)

    async def get_delivery_issues(
        self, user_id: int, limit: int = 50
    ) -> list[dict]:
        #НП: Показываем пользователю только его проблемные доставки.
        #НП: Запрос не меняет состояние напоминаний и журнала.
        if limit < 1 or limit > 100:
            raise ValueError("Invalid delivery issue limit")
        async with self._lock:
            def read():
                rows = self._conn.execute(
                    "SELECT a.id, a.reminder_id, a.scheduled_ts, "
                    "a.state, a.created_ts, a.completed_ts, "
                    "a.telegram_message_id, a.error_type "
                    "FROM reminder_delivery_attempts AS a "
                    "JOIN reminders AS r ON r.id=a.reminder_id "
                    "WHERE r.user_id=? "
                    "AND r.enabled=1 "
                    "AND r.next_run_utc_ts=a.scheduled_ts "
                                        "AND NOT EXISTS ("
                    "SELECT 1 FROM reminder_delivery_recovery AS q "
                    "WHERE q.reminder_id=a.reminder_id "
                    "AND q.scheduled_ts=a.scheduled_ts "
                    ") "
                    "AND a.state IN ('sending','uncertain','failed') "
                    "ORDER BY a.created_ts DESC, a.id DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
                return [dict(row) for row in rows]
            return await asyncio.to_thread(read)

    async def begin_delivery_attempt(
        self, reminder_id: int, scheduled_ts: int, created_ts: int
    ) -> bool:
        #НП: Регистрируем срабатывание только при актуальном расписании.
        #НП: Повторная регистрация не разрешает вторую отправку.
        async with self._lock:
            def run():
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO reminder_delivery_attempts "
                    "(reminder_id, scheduled_ts, state, created_ts) "
                    "SELECT id, next_run_utc_ts, 'sending', ? "
                    "FROM reminders "
                    "WHERE id=? AND next_run_utc_ts=? AND enabled=?",
                    (created_ts, reminder_id, scheduled_ts, ENABLED_ACTIVE),
                )
                self._conn.commit()
                return cur.rowcount == 1
            return await asyncio.to_thread(run)

    async def record_sent_delivery(
        self, reminder_id: int, scheduled_ts: int,
        chat_id: int, message_id: int, completed_ts: int
    ) -> bool:
        #НП: Подтверждение доставки и идентификатор сообщения сохраняем вместе.
        #НП: Если запись не удалась, откатываем обе операции.
        async with self._lock:
            def run():
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    cur = self._conn.execute(
                        "UPDATE reminder_delivery_attempts "
                        "SET state='sent', completed_ts=?, "
                        "telegram_message_id=?, error_type=NULL "
                        "WHERE reminder_id=? AND scheduled_ts=? "
                        "AND state='sending'",
                        (
                            completed_ts, message_id,
                            reminder_id, scheduled_ts,
                        ),
                    )
                    if cur.rowcount != 1:
                        self._conn.rollback()
                        return False

                    self._conn.execute(
                        "INSERT INTO rem_msgs(rem_id,chat_id,msg_id,ts) "
                        "VALUES(?,?,?,?)",
                        (
                            reminder_id, chat_id,
                            message_id, completed_ts,
                        ),
                    )
                    self._conn.commit()
                    return True
                except BaseException:
                    self._conn.rollback()
                    raise

            return await asyncio.to_thread(run)

    async def finish_delivery_attempt(
        self, reminder_id: int, scheduled_ts: int,
        state: str, completed_ts: int,
        telegram_message_id=None, error_type=None
    ) -> bool:
        #НП: Завершаем только ранее зарегистрированную попытку.
        if state not in ("sent", "failed", "uncertain"):
            raise ValueError("Invalid delivery state")
        changed = await self._update(
            "UPDATE reminder_delivery_attempts "
            "SET state=?, completed_ts=?, telegram_message_id=?, "
            "error_type=? "
            "WHERE reminder_id=? AND scheduled_ts=? AND state='sending'",
            (
                state, completed_ts, telegram_message_id,
                error_type, reminder_id, scheduled_ts,
            ),
        )
        return changed == 1

    async def update_due_if_unchanged(
        self, rid: int, original_ts: int, next_ts: Optional[int],
        enabled: int, reset_escalation: bool = False
    ) -> bool:
        #НП: Перепланирование и сброс эскалации выполняются атомарно.
        changed = await self._update(
            "UPDATE reminders SET "
            "next_run_utc_ts=COALESCE(?,next_run_utc_ts), "
            "enabled=?, "
            "escalate_count=CASE WHEN ? THEN 0 ELSE escalate_count END "
            "WHERE id=? AND next_run_utc_ts=? AND enabled=?",
            (next_ts, enabled, int(reset_escalation),
             rid, original_ts, ENABLED_ACTIVE))
        return changed == 1

    async def reset_escalation_if_due_unchanged(
        self, rid: int, original_ts: int
    ) -> bool:
        #НП: Сбрасываем эскалацию только для исходного срабатывания.
        changed = await self._update(
            "UPDATE reminders SET escalate_count=0 "
            "WHERE id=? AND next_run_utc_ts=? AND enabled=?",
            (rid, original_ts, ENABLED_ACTIVE),
        )
        return changed == 1

    async def update_cron_due_and_checklist(
        self, rid: int, original_ts: int,
        next_ts: int, old_checklist: str,
        new_checklist: str
    ) -> bool:
        #НП: Расписание и отметки чек-листа обновляются вместе.
        changed = await self._update(
            "UPDATE reminders SET next_run_utc_ts=?, checklist=? "
            "WHERE id=? AND next_run_utc_ts=? "
            "AND enabled=? AND checklist=?",
            (next_ts, new_checklist, rid, original_ts,
             ENABLED_ACTIVE, old_checklist),
        )
        return changed == 1

    async def is_due_unchanged(
        self, rid: int, original_ts: int
    ) -> bool:
        #НП: Проверяем актуальность срабатывания перед отправкой.
        count = await self._fetch_scalar(
            "SELECT COUNT(*) FROM reminders "
            "WHERE id=? AND next_run_utc_ts=? AND enabled=?",
            (rid, original_ts, ENABLED_ACTIVE),
        )
        return count == 1

    async def bump_due_if_unchanged(self, rid: int, original_ts: int, next_ts: int) -> bool:
        changed = await self._update(
            "UPDATE reminders SET next_run_utc_ts=?, enabled=1, escalate_count=escalate_count+1 "
            "WHERE id=? AND next_run_utc_ts=? AND enabled=?",
            (next_ts, rid, original_ts, ENABLED_ACTIVE))
        return changed == 1

    async def apply_fired_action(self, chat_id: int, user_id: int, rid: int,
                                 message_id: int, action: str, next_ts: int = 0):
        #НП: Одним коммитом проверяем уведомление, отмечаем нажатие и меняем расписание.
        def run():
            c = self._conn
            try:
                c.execute("BEGIN IMMEDIATE")
                if c.execute("SELECT 1 FROM fired_action_claims WHERE chat_id=? AND msg_id=?",
                             (chat_id, message_id)).fetchone():
                    c.rollback()
                    return False
                msg = c.execute(
                    "SELECT 1 FROM rem_msgs WHERE rem_id=? AND chat_id=? AND msg_id=?",
                    (rid, chat_id, message_id)).fetchone()
                if msg is None:
                    #НП: После первого подтверждённого действия старые незарегистрированные кнопки
                    #НП: не должны снова активировать уже обработанное напоминание.
                    c.rollback()
                    return False
                row = c.execute("SELECT kind, user_id, chat_id, enabled FROM reminders WHERE id=?", (rid,)).fetchone()
                if not row or int(row['chat_id']) != chat_id or (
                    int(row['user_id']) != user_id and chat_id > 0
                ):
                    c.rollback()
                    return False
                #НП: Предыдущие срабатывания защищены постоянными отметками msg_id.
                #НП: Новый цикл получает новый msg_id; его действия разрешены независимо от старых.
                if action == 'dismiss':
                    enabled = ENABLED_DISABLED if row['kind'] == KIND_ONCE else ENABLED_ACTIVE
                    when = int(next_ts) if enabled == ENABLED_ACTIVE else 0
                elif action == 'snooze':
                    enabled, when = ENABLED_ACTIVE, int(next_ts)
                else:
                    raise ValueError('Unknown fired action')
                #НП: Проставляем источник события для общего журнала Dashboard.
                #НП: Контекст и UPDATE атомарны; без схемы аудита старый бот работает как прежде.
                _audit_enabled = bool(c.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='reminder_schedule_audit_context'"
                ).fetchone())
                if _audit_enabled:
                    c.execute(
                        "INSERT INTO reminder_schedule_audit_context "
                        "(reminder_id,action,source,actor_user_id) VALUES (?,?,?,?) "
                        "ON CONFLICT(reminder_id) DO UPDATE SET "
                        "action=excluded.action,source=excluded.source,"
                        "actor_user_id=excluded.actor_user_id",
                        (rid, 'done' if action == 'dismiss' else 'snooze',
                         'telegram_bot', user_id),
                    )
                c.execute("UPDATE reminders SET enabled=?, next_run_utc_ts=?, escalate_count=0 WHERE id=?",
                          (enabled, when, rid))
                if _audit_enabled:
                    c.execute("DELETE FROM reminder_schedule_audit_context WHERE reminder_id=?", (rid,))
                c.execute("INSERT OR IGNORE INTO fired_action_claims(rem_id,chat_id,msg_id,active) "
                          "SELECT rem_id,chat_id,msg_id,1 FROM rem_msgs WHERE rem_id=? AND chat_id=?",
                          (rid,chat_id))
                c.commit()
                return True
            except BaseException:
                c.rollback()
                raise
        async with self._lock:
            return await asyncio.to_thread(run)

    async def init(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._exec, "PRAGMA journal_mode=WAL;")
            await asyncio.to_thread(self._exec, "PRAGMA synchronous=NORMAL;")
            await asyncio.to_thread(
                self._exec,
                """
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    thread_id INTEGER NULL,
                    text TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    interval_seconds INTEGER NULL,
                    weekday_time_hhmm TEXT NULL,
                    next_run_utc_ts INTEGER NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at_utc_ts INTEGER NOT NULL,
                    source TEXT NOT NULL DEFAULT 'tg',
                    vk_peer_id INTEGER NULL
                );
                """,
            )
            await asyncio.to_thread(
                self._exec,
                "CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(enabled, next_run_utc_ts);",
            )
            await asyncio.to_thread(
                self._exec,
                "CREATE INDEX IF NOT EXISTS idx_reminders_chat ON reminders(chat_id, enabled);",
            )
            # SCHEMA v2: все колонки, которыми пользуется код. Раньше часть добавлялась только руками
            # на живой базе — на НОВОЙ базе (переезд, восстановление) бот падал на «no such column».
            for _col, _def in _REMINDER_EXTRA_COLUMNS:
                try:
                    await asyncio.to_thread(self._exec, f"ALTER TABLE reminders ADD COLUMN {_col} {_def};")
                except Exception:
                    pass                                    # уже есть
            # таблицу — до ALTER: раньше ALTER шёл первым и на новой базе escalate_every не появлялся
            await asyncio.to_thread(
                self._exec,
                """
                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id INTEGER PRIMARY KEY,
                    timezone TEXT NOT NULL DEFAULT 'Europe/Moscow'
                );
                """,
            )
            for _col, _def in [("escalate_every", "INTEGER NOT NULL DEFAULT 600")]:
                try:
                    await asyncio.to_thread(self._exec, f"ALTER TABLE user_settings ADD COLUMN {_col} {_def};")
                except Exception:
                    pass
            # Таблицы, которыми пользуется код, но которых не создавал ни один модуль (были только на живой базе)
            for _sql in _EXTRA_TABLES:
                try:
                    await asyncio.to_thread(self._exec, _sql)
                except Exception as _te:
                    logging.warning("schema: %s — %r", _sql.split("(")[0][:60], _te)
            await asyncio.to_thread(self._exec, "CREATE TABLE IF NOT EXISTS fired_action_claims (rem_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(chat_id,msg_id))")
            await asyncio.to_thread(self._exec, "CREATE INDEX IF NOT EXISTS idx_fired_claims_rem ON fired_action_claims(rem_id,active)")
            #НП: Ключ подтверждения хранится постоянно и защищает от повторной записи.
            await asyncio.to_thread(
                self._exec,
                "CREATE TABLE IF NOT EXISTS voice_reminder_confirmations "
                "(user_id INTEGER NOT NULL, token TEXT NOT NULL, "
                "reminder_id INTEGER NOT NULL, "
                "PRIMARY KEY(user_id, token))",
            )
            #НП: Черновики голосовых напоминаний переживают перезапуск бота.
            await asyncio.to_thread(
                self._exec,
                "CREATE TABLE IF NOT EXISTS voice_reminder_drafts "
                "(user_id INTEGER NOT NULL, token TEXT NOT NULL, "
                "chat_id INTEGER NOT NULL, thread_id INTEGER, "
                "text TEXT NOT NULL, fire_ts INTEGER NOT NULL, "
                "tz TEXT NOT NULL, created_at INTEGER NOT NULL, "
                "editing INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY(user_id, token))",
            )
            #НП: Журнал доставки хранится отдельно от существующих напоминаний.
            #НП: Создание таблицы не изменяет пользовательские данные.
            await asyncio.to_thread(
                self._exec,
                """
                CREATE TABLE IF NOT EXISTS reminder_delivery_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reminder_id INTEGER NOT NULL,
                    scheduled_ts INTEGER NOT NULL,
                    state TEXT NOT NULL
                        CHECK(state IN (
                            'sending',
                            'sent',
                            'failed',
                            'uncertain'
                        )),
                    created_ts INTEGER NOT NULL,
                    completed_ts INTEGER,
                    telegram_message_id INTEGER,
                    error_type TEXT,
                    UNIQUE(reminder_id, scheduled_ts)
                )
                """,
            )
            await asyncio.to_thread(
                self._exec,
                "CREATE INDEX IF NOT EXISTS idx_delivery_attempts_reminder "
                "ON reminder_delivery_attempts(reminder_id, scheduled_ts)",
            )
            #НП: Разрешённые повторы храним отдельно от исходных срабатываний.
            #НП: Исходное расписание и историю доставки не изменяем.
            await asyncio.to_thread(
                self._exec,
                """
                CREATE TABLE IF NOT EXISTS reminder_delivery_recovery (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reminder_id INTEGER NOT NULL,
                    scheduled_ts INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    state TEXT NOT NULL
                        CHECK(state IN (
                            'pending', 'sending', 'sent', 'uncertain'
                        )),
                    created_ts INTEGER NOT NULL,
                    completed_ts INTEGER,
                    telegram_message_id INTEGER,
                    error_type TEXT,
                    UNIQUE(reminder_id, scheduled_ts)
                )
                """,
            )
            await asyncio.to_thread(self._conn.commit)

    async def aclose(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._conn.close)


    async def get_user_tz(self, user_id: int) -> str:
        async with self._lock:
            cur = await asyncio.to_thread(
                self._exec,
                "SELECT timezone FROM user_settings WHERE user_id = ?;",
                (user_id,),
            )
            row = await asyncio.to_thread(cur.fetchone)
        if row is None:
            return DEFAULT_TZ_KEY
        return str(row[0])

    async def set_user_tz(self, user_id: int, tz_key: str) -> None:
        async with self._lock:
            await asyncio.to_thread(
                self._exec_commit,
                "INSERT OR REPLACE INTO user_settings (user_id, timezone) VALUES (?, ?);",
                (user_id, tz_key),
            )

    async def get_escalate_every(self, user_id: int) -> int:
        """Интервал эскалации (сек) для юзера. 0 = выкл. Дефолт 600, если строки нет."""
        def _read():
            cur = self._conn.execute(
                "SELECT escalate_every FROM user_settings WHERE user_id = ?;",
                (user_id,),
            )
            return cur.fetchone()
        async with self._lock:
            try:
                row = await asyncio.to_thread(_read)
            except Exception:
                return 600
        if row is None or row[0] is None:
            return 600
        return int(row[0])

    async def set_escalate_every(self, user_id: int, seconds: int) -> None:
        """UPSERT escalate_every, не затирая timezone."""
        async with self._lock:
            await asyncio.to_thread(
                self._exec_commit,
                "INSERT INTO user_settings (user_id, escalate_every) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET escalate_every = excluded.escalate_every;",
                (user_id, int(seconds)),
            )

    async def load_all_user_tz(self) -> dict[int, str]:
        async with self._lock:
            cur = await asyncio.to_thread(self._exec, "SELECT user_id, timezone FROM user_settings;")
            rows = await asyncio.to_thread(cur.fetchall)
        return {int(r[0]): str(r[1]) for r in rows}


    async def get_due(self, now_utc_ts_value: int, limit: int) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT r.* FROM reminders AS r WHERE r.enabled = ? AND r.kind != 'geo' AND r.next_run_utc_ts <= ? AND NOT EXISTS (SELECT 1 FROM reminder_delivery_attempts AS a WHERE a.reminder_id = r.id AND a.scheduled_ts = r.next_run_utc_ts) "
            "ORDER BY r.next_run_utc_ts ASC, r.id ASC LIMIT ?;",
            (ENABLED_ACTIVE, int(now_utc_ts_value) + POLLER_DUE_SLACK, int(limit)),
        )

    async def list_user_places(self, user_id: int) -> list[tuple]:
        """Возвращает все сохранённые места пользователя [(name, lat, lon, radius_m), ...]."""
        def _read():
            with sqlite3.connect(str(self._path)) as c:
                return c.execute(
                    "SELECT name, lat, lon, radius_m FROM places WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
        return await asyncio.to_thread(_read)

    async def get_user_last_location(self, user_id: int) -> Optional[tuple]:
        """Последняя известная координата пользователя (lat, lon) или None."""
        def _read():
            with sqlite3.connect(str(self._path)) as c:
                row = c.execute(
                    "SELECT lat, lon FROM user_locations WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                return tuple(row) if row else None
        return await asyncio.to_thread(_read)

    async def get_by_id(self, reminder_id: int) -> Optional[ReminderRow]:
        rows = await self._fetch_rows(
            "SELECT * FROM reminders WHERE id = ? LIMIT 1;",
            (reminder_id,),
        )
        return rows[0] if rows else None

    async def get_next_run_utc_ts_by_id(self, reminder_id: int) -> Optional[int]:
        return await self._fetch_scalar(
            "SELECT next_run_utc_ts FROM reminders WHERE id = ? LIMIT 1;",
            (int(reminder_id),),
        )

    async def get_next_enabled_run_utc_ts(self) -> Optional[int]:
        return await self._fetch_scalar(
            "SELECT MIN(r.next_run_utc_ts) FROM reminders AS r WHERE r.enabled = ? AND NOT EXISTS (SELECT 1 FROM reminder_delivery_attempts AS a WHERE a.reminder_id = r.id AND a.scheduled_ts = r.next_run_utc_ts);",
            (ENABLED_ACTIVE,),
        )

    async def get_next_enabled_run_utc_ts_by_chat(self, chat_id: int) -> Optional[int]:
        return await self._fetch_scalar(
            "SELECT MIN(next_run_utc_ts) FROM reminders WHERE chat_id = ? AND enabled = ?;",
            (chat_id, ENABLED_ACTIVE),
        )

    async def count_active_by_chat(self, chat_id: int) -> int:
        val = await self._fetch_scalar(
            "SELECT COUNT(*) FROM reminders WHERE chat_id = ? AND enabled = ?;",
            (chat_id, ENABLED_ACTIVE),
        )
        return val or 0

    async def count_active_global(self) -> int:
        val = await self._fetch_scalar(
            "SELECT COUNT(*) FROM reminders WHERE enabled = ?;",
            (ENABLED_ACTIVE,),
        )
        return val or 0


    def _scope_where(self, chat_id: int, thread_id: Optional[int], enabled: int) -> tuple[str, tuple]:
        if thread_id is None:
            return (
                "chat_id = ? AND enabled = ? AND thread_id IS NULL",
                (chat_id, enabled),
            )
        return (
            "chat_id = ? AND enabled = ? AND thread_id = ?",
            (chat_id, enabled, thread_id),
        )

    async def find_same_text(self, user_id: int, text: str, exclude_id: int = None) -> list:
        """Найти активные напоминания с таким же текстом (без учёта регистра и префикса)."""
        needle = text.strip().lower().removeprefix("напоминаю: ")
        rows = await self._fetch_rows(
            "SELECT * FROM reminders WHERE user_id=? AND enabled=1", (user_id,)
        )
        return [r for r in rows
                if r.text.strip().lower().removeprefix("напоминаю: ") == needle
                and (exclude_id is None or r.id != exclude_id)]

    async def list_enabled_by_chat(self, chat_id: int) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE chat_id = ? AND enabled = ? "
            "ORDER BY next_run_utc_ts ASC, id ASC LIMIT 200;",
            (chat_id, ENABLED_ACTIVE),
        )
    
    async def list_paused_by_chat(self, chat_id: int) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE chat_id = ? AND enabled = ? "
            "ORDER BY next_run_utc_ts ASC, id ASC LIMIT 200;",
            (chat_id, ENABLED_PAUSED),
        )
    

    async def list_next_by_chat(self, chat_id: int, limit: int) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE chat_id = ? AND enabled = ? "
            "ORDER BY next_run_utc_ts ASC, id ASC LIMIT ?;",
            (chat_id, ENABLED_ACTIVE, limit),
        )

    async def list_enabled_by_scope(self, chat_id: int, thread_id: Optional[int]) -> list[ReminderRow]:
        where, params = self._scope_where(chat_id, thread_id, ENABLED_ACTIVE)
        return await self._fetch_rows(
            f"SELECT * FROM reminders WHERE {where} ORDER BY next_run_utc_ts ASC, id ASC LIMIT 200;",
            params,
        )

    async def list_next_by_scope(self, chat_id: int, thread_id: Optional[int], limit: int) -> list[ReminderRow]:
        where, params = self._scope_where(chat_id, thread_id, ENABLED_ACTIVE)
        return await self._fetch_rows(
            f"SELECT * FROM reminders WHERE {where} ORDER BY next_run_utc_ts ASC, id ASC LIMIT ?;",
            params + (limit,),
        )

    async def list_paused_by_scope(self, chat_id: int, thread_id: Optional[int]) -> list[ReminderRow]:
        where, params = self._scope_where(chat_id, thread_id, ENABLED_PAUSED)
        return await self._fetch_rows(
            f"SELECT * FROM reminders WHERE {where} ORDER BY id ASC LIMIT 200;",
            params,
        )

    async def list_all_by_user(self, user_id: int) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE user_id = ? AND enabled IN (?, ?) "
            "ORDER BY next_run_utc_ts ASC, id ASC LIMIT 500;",
            (user_id, ENABLED_ACTIVE, ENABLED_PAUSED),
        )

    _INSERT_SQL = (
        "INSERT INTO reminders "
        "(chat_id, user_id, thread_id, text, kind, interval_seconds, weekday_time_hhmm, "
        "next_run_utc_ts, enabled, created_at_utc_ts, source, vk_peer_id, "
        "attachment_file_id, attachment_type) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?);"
    )
    _INSERT_GEO_SQL = (
        "INSERT INTO reminders "
        "(chat_id, user_id, thread_id, text, kind, interval_seconds, weekday_time_hhmm, "
        "next_run_utc_ts, enabled, created_at_utc_ts, source, vk_peer_id, "
        "attachment_file_id, attachment_type, "
        "geo_lat, geo_lon, geo_radius_m, geo_place_name, trigger_type, "
        "not_before_local_hhmm, not_after_local_hhmm) "
        "VALUES (?, ?, ?, ?, ?, NULL, NULL, 0, 1, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?);"
    )

    @staticmethod
    @staticmethod
    def _vk_peer_id_default(user_id: int | None = None) -> int | None:
        """Дефолтный VK peer_id из конфига — ТОЛЬКО для владельца бота.
        Для гостей возвращает None, чтобы их напоминания не дублировались
        в VK владельца."""
        _OWNER_ID = 507121583
        if user_id is not None and int(user_id) != _OWNER_ID:
            return None
        try:
            from pathlib import Path
            p = Path("/root/telegram_bot/Data/vk_notify_peer_id.txt")
            v = p.read_text(encoding="utf-8").strip()
            return int(v) if v else None
        except Exception:
            return None

    async def add_once(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, next_run_utc_ts: int, created_at_utc_ts: int,
        source: str = "tg", vk_peer_id: Optional[int] = None,
        attachment_file_id: Optional[str] = None, attachment_type: Optional[str] = None,
    ) -> int:
        vk_pid = vk_peer_id if vk_peer_id is not None else self._vk_peer_id_default(user_id)
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_ONCE, None, None,
            next_run_utc_ts, created_at_utc_ts, source, vk_pid,
            attachment_file_id, attachment_type,
        ))

    async def save_voice_draft(self, user_id: int, draft: dict) -> None:
        #НП: Замена состояния редактирования и запись новой карточки атомарны.
        def save():
            connection = self._conn
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "INSERT INTO voice_reminder_drafts "
                    "(user_id, token, chat_id, thread_id, text, "
                    "fire_ts, tz, created_at, editing) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    (
                        user_id, draft["token"], draft["chat_id"],
                        draft["thread_id"], draft["text"],
                        draft["fire_ts"], draft["tz"], draft["created_at"],
                    ),
                )
                connection.execute(
                    "UPDATE voice_reminder_drafts SET editing=0 "
                    "WHERE user_id=? AND chat_id=? AND token<>?",
                    (user_id, draft["chat_id"], draft["token"]),
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

        async with self._lock:
            await asyncio.to_thread(save)

    async def get_voice_draft(self, user_id: int, token: str):
        #НП: Получаем карточку из постоянного хранилища.
        async with self._lock:
            row = await asyncio.to_thread(
                self._exec_fetchone,
                "SELECT * FROM voice_reminder_drafts "
                "WHERE user_id=? AND token=?",
                (user_id, token),
            )
        return dict(row) if row else None

    async def get_editing_voice_draft(
        self, user_id: int, chat_id: int,
    ):
        #НП: Восстанавливаем редактируемый черновик после перезапуска.
        async with self._lock:
            row = await asyncio.to_thread(
                self._exec_fetchone,
                "SELECT * FROM voice_reminder_drafts "
                "WHERE user_id=? AND chat_id=? AND editing=1 "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (user_id, chat_id),
            )
        return dict(row) if row else None

    async def delete_voice_draft(self, user_id: int, token: str) -> None:
        #НП: Удаляем только указанную карточку пользователя.
        async with self._lock:
            await asyncio.to_thread(
                self._exec_commit,
                "DELETE FROM voice_reminder_drafts "
                "WHERE user_id=? AND token=?",
                (user_id, token),
            )

    async def set_voice_draft_editing(
        self, user_id: int, token: str, editing: bool,
    ) -> None:
        #НП: Состояние редактирования тоже сохраняется после перезапуска.
        async with self._lock:
            await asyncio.to_thread(
                self._exec_commit,
                "UPDATE voice_reminder_drafts SET editing=? "
                "WHERE user_id=? AND token=?",
                (int(editing), user_id, token),
            )

    async def add_once_confirmed(
        self, *, token: str, chat_id: int, user_id: int,
        thread_id: Optional[int], text: str,
        next_run_utc_ts: int, created_at_utc_ts: int,
    ) -> int:
        #НП: Напоминание и ключ подтверждения записываются одной транзакцией.
        if not token or len(token) > 128:
            raise ValueError("Некорректный токен подтверждения")

        def save():
            connection = self._conn
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT reminder_id FROM voice_reminder_confirmations "
                    "WHERE user_id=? AND token=?",
                    (user_id, token),
                ).fetchone()

                if row is not None:
                    result = int(row[0])
                else:
                    vk_pid = self._vk_peer_id_default(user_id)
                    cursor = connection.execute(
                        self._INSERT_SQL,
                        (
                            chat_id, user_id, thread_id, text,
                            KIND_ONCE, None, None,
                            next_run_utc_ts, created_at_utc_ts,
                            "tg", vk_pid, None, None,
                        ),
                    )
                    result = int(cursor.lastrowid)
                    connection.execute(
                        "INSERT INTO voice_reminder_confirmations "
                        "(user_id, token, reminder_id) VALUES (?, ?, ?)",
                        (user_id, token, result),
                    )

                connection.commit()
                return result
            except BaseException:
                connection.rollback()
                raise

        async with self._lock:
            return await asyncio.to_thread(save)

    async def add_geo(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, geo_lat: float, geo_lon: float, geo_place_name: str,
        created_at_utc_ts: int, geo_radius_m: int = 200,
        trigger_type: str = "enter",
        not_before_local_hhmm: Optional[str] = None,
        not_after_local_hhmm: Optional[str] = None,
        source: str = "tg", vk_peer_id: Optional[int] = None,
    ) -> int:
        vk_pid = vk_peer_id if vk_peer_id is not None else self._vk_peer_id_default(user_id)
        return await self._insert(self._INSERT_GEO_SQL, (
            chat_id, user_id, thread_id, text, KIND_GEO,
            created_at_utc_ts, source, vk_pid,
            geo_lat, geo_lon, geo_radius_m, geo_place_name, trigger_type,
            not_before_local_hhmm, not_after_local_hhmm,
        ))
    async def add_every(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, interval_seconds: int, next_run_utc_ts: int, created_at_utc_ts: int,
        source: str = "tg", vk_peer_id: Optional[int] = None,
        attachment_file_id: Optional[str] = None, attachment_type: Optional[str] = None,
    ) -> int:
        vk_pid = vk_peer_id if vk_peer_id is not None else self._vk_peer_id_default(user_id)
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_EVERY, interval_seconds, None,
            next_run_utc_ts, created_at_utc_ts, source, vk_pid,
            attachment_file_id, attachment_type,
        ))

    async def add_weekdays(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, weekday_time_hhmm: str, next_run_utc_ts: int, created_at_utc_ts: int,
        source: str = "tg", vk_peer_id: Optional[int] = None,
        attachment_file_id: Optional[str] = None, attachment_type: Optional[str] = None,
    ) -> int:
        vk_pid = vk_peer_id if vk_peer_id is not None else self._vk_peer_id_default(user_id)
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_WEEKDAYS, None, weekday_time_hhmm,
            next_run_utc_ts, created_at_utc_ts, source, vk_pid,
            attachment_file_id, attachment_type,
        ))

    async def add_weekly(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, weekly_spec: str, next_run_utc_ts: int, created_at_utc_ts: int,
        source: str = "tg", vk_peer_id: Optional[int] = None,
        attachment_file_id: Optional[str] = None, attachment_type: Optional[str] = None,
    ) -> int:
        vk_pid = vk_peer_id if vk_peer_id is not None else self._vk_peer_id_default(user_id)
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_WEEKLY, None, weekly_spec,
            next_run_utc_ts, created_at_utc_ts, source, vk_pid,
            attachment_file_id, attachment_type,
        ))

    async def add_monthly(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, monthly_spec: str, next_run_utc_ts: int, created_at_utc_ts: int,
        source: str = "tg", vk_peer_id: Optional[int] = None,
        attachment_file_id: Optional[str] = None, attachment_type: Optional[str] = None,
    ) -> int:
        vk_pid = vk_peer_id if vk_peer_id is not None else self._vk_peer_id_default(user_id)
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_MONTHLY, None, monthly_spec,
            next_run_utc_ts, created_at_utc_ts, source, vk_pid,
            attachment_file_id, attachment_type,
        ))

    async def add_yearly(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, yearly_spec: str, next_run_utc_ts: int, created_at_utc_ts: int,
        source: str = "tg", vk_peer_id: Optional[int] = None,
        attachment_file_id: Optional[str] = None, attachment_type: Optional[str] = None,
    ) -> int:
        vk_pid = vk_peer_id if vk_peer_id is not None else self._vk_peer_id_default(user_id)
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_YEARLY, None, yearly_spec,
            next_run_utc_ts, created_at_utc_ts, source, vk_pid,
            attachment_file_id, attachment_type,
        ))

    async def add_multi_weekly(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, multi_weekly_spec: str, next_run_utc_ts: int, created_at_utc_ts: int,
        source: str = "tg", vk_peer_id: Optional[int] = None,
        attachment_file_id: Optional[str] = None, attachment_type: Optional[str] = None,
    ) -> int:
        vk_pid = vk_peer_id if vk_peer_id is not None else self._vk_peer_id_default(user_id)
        return await self._insert(self._INSERT_SQL, (
            chat_id, user_id, thread_id, text,
            KIND_MULTI_WEEKLY, None, multi_weekly_spec,
            next_run_utc_ts, created_at_utc_ts, source, vk_pid,
            attachment_file_id, attachment_type,
        ))

    # -- updates -------------------------------------------------------

    async def add_cron(
        self, chat_id: int, user_id: int, thread_id: Optional[int],
        text: str, cron_expr: str, next_run_utc_ts: int, created_at_utc_ts: int,
        source: str = "tg", vk_peer_id: Optional[int] = None,
        attachment_file_id: Optional[str] = None, attachment_type: Optional[str] = None,
    ) -> int:
        vk_pid = vk_peer_id if vk_peer_id is not None else self._vk_peer_id_default(user_id)
        sql = (
            "INSERT INTO reminders "
            "(chat_id, user_id, thread_id, text, kind, interval_seconds, weekday_time_hhmm, "
            "next_run_utc_ts, enabled, created_at_utc_ts, source, vk_peer_id, "
            "attachment_file_id, attachment_type, cron_expr) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        return await self._insert(sql, (
            chat_id, user_id, thread_id, text,
            KIND_CRON, None, None,
            next_run_utc_ts, ENABLED_ACTIVE, created_at_utc_ts, source, vk_pid,
            attachment_file_id, attachment_type, cron_expr,
        ))

    async def list_all_global(self, user_id: int) -> list[ReminderRow]:
        """Все напоминания пользователя из всех источников (tg + vk)."""
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE user_id = ? AND enabled IN (?, ?) "
            "ORDER BY next_run_utc_ts ASC, id ASC LIMIT 500;",
            (user_id, ENABLED_ACTIVE, ENABLED_PAUSED),
        )

    async def disable_by_id_for_user(self, chat_id: int, user_id: int, reminder_id: int) -> bool:
        cnt = await self._update(
            "UPDATE reminders SET enabled = ? "
            "WHERE id = ? AND chat_id = ? AND user_id = ? AND enabled IN (?, ?);",
            (
                ENABLED_DISABLED,
                reminder_id,
                chat_id,
                user_id,
                ENABLED_ACTIVE,
                ENABLED_PAUSED,
            ),
        )
        return cnt > 0

    async def disable_all_for_user(self, chat_id: int, user_id: int) -> int:
        return await self._update(
            "UPDATE reminders SET enabled = ? "
            "WHERE chat_id = ? AND user_id = ? AND enabled IN (?, ?);",
            (
                ENABLED_DISABLED,
                chat_id,
                user_id,
                ENABLED_ACTIVE,
                ENABLED_PAUSED,
            ),
        )

    async def disable_topic_for_user(self, chat_id: int, user_id: int, thread_id: int) -> int:
        return await self._update(
            "UPDATE reminders SET enabled = ? "
            "WHERE chat_id = ? AND user_id = ? AND thread_id = ? AND enabled IN (?, ?);",
            (
                ENABLED_DISABLED,
                chat_id,
                user_id,
                thread_id,
                ENABLED_ACTIVE,
                ENABLED_PAUSED,
            ),
        )

    async def pause_by_id_for_user(self, chat_id: int, user_id: int, reminder_id: int, pause_until_utc_ts: Optional[int] = None) -> bool:
        if pause_until_utc_ts is not None and int(pause_until_utc_ts) <= now_utc_ts():
            return False
        cnt = await self._update(
            "UPDATE reminders SET enabled = ?, pause_until_utc_ts = ? WHERE id = ? AND chat_id = ? AND user_id = ? AND enabled IN (?, ?);",
            (ENABLED_PAUSED, pause_until_utc_ts, reminder_id, chat_id, user_id, ENABLED_ACTIVE, ENABLED_PAUSED),
        )
        return cnt > 0

    async def resume_by_id_for_user(
        self,
        chat_id: int,
        user_id: int,
        reminder_id: int,
        next_run_utc_ts: int,
    ) -> bool:
        cnt = await self._update(
            "UPDATE reminders SET enabled = ?, next_run_utc_ts = ?, pause_until_utc_ts = NULL "
            "WHERE id = ? AND chat_id = ? AND user_id = ? AND enabled = ?;",
            (
                ENABLED_ACTIVE,
                int(next_run_utc_ts),
                reminder_id,
                chat_id,
                user_id,
                ENABLED_PAUSED,
            ),
        )
        return cnt > 0

    async def get_due_pause_expirations(self, now_ts: int, limit: int = 100) -> list[ReminderRow]:
        return await self._fetch_rows(
            "SELECT * FROM reminders WHERE enabled = ? AND pause_until_utc_ts IS NOT NULL "
            "AND pause_until_utc_ts <= ? ORDER BY pause_until_utc_ts, id LIMIT ?;",
            (ENABLED_PAUSED, int(now_ts), int(limit)),
        )

    async def next_pause_expiration(self) -> Optional[int]:
        return await self._fetch_scalar(
            "SELECT MIN(pause_until_utc_ts) FROM reminders "
            "WHERE enabled = ? AND pause_until_utc_ts IS NOT NULL;",
            (ENABLED_PAUSED,),
        )

    async def resume_expired_pause(self, reminder_id: int, expiration: int, next_run: int) -> bool:
        return bool(await self._update(
            "UPDATE reminders SET enabled = ?, pause_until_utc_ts = NULL, next_run_utc_ts = ? "
            "WHERE id = ? AND enabled = ? AND pause_until_utc_ts = ?;",
            (ENABLED_ACTIVE, int(next_run), int(reminder_id), ENABLED_PAUSED, int(expiration)),
        ))

    async def snooze_by_id_for_user(self, chat_id: int, user_id: int, reminder_id: int, delta_seconds: int) -> bool:
        next_ts = now_utc_ts() + max(1, int(delta_seconds))
        # Включаем ENABLED_DISABLED чтобы snooze работал и для разовых напоминаний
        # которые уже отработали (kind=once → disabled после срабатывания)
        cnt = await self._update(
            "UPDATE reminders SET next_run_utc_ts = ?, enabled = ?, pause_until_utc_ts = NULL WHERE id = ? AND chat_id = ? AND user_id = ? AND enabled IN (?, ?, ?);",
            (next_ts, ENABLED_ACTIVE, reminder_id, chat_id, user_id, ENABLED_ACTIVE, ENABLED_PAUSED, ENABLED_DISABLED),
        )
        return cnt > 0

    async def shift_by_id_for_user(self, chat_id: int, user_id: int, reminder_id: int, delta_seconds: int) -> bool:
        ts = now_utc_ts()
        cnt = await self._update(
            "UPDATE reminders SET next_run_utc_ts = CASE "
            "WHEN (next_run_utc_ts + ?) <= ? THEN ? ELSE (next_run_utc_ts + ?) END, "
            "enabled = ? WHERE id = ? AND chat_id = ? AND user_id = ?;",
            (
                int(delta_seconds), int(ts), int(ts + 1), int(delta_seconds),
                ENABLED_ACTIVE, int(reminder_id), int(chat_id), int(user_id),
            ),
        )
        return cnt > 0

    async def update_next_or_disable(self, reminder_id: int, next_run_utc_ts: Optional[int], enabled: int) -> None:
        await self._update(
            "UPDATE reminders SET next_run_utc_ts = COALESCE(?, next_run_utc_ts), enabled = ? WHERE id = ?;",
            (next_run_utc_ts, enabled, reminder_id),
        )

    async def bump_escalation(self, reminder_id: int, next_run_utc_ts: int) -> None:
        """Перенести сработавшее разовое на next_run_utc_ts, оставить активным, count+1."""
        await self._update(
            "UPDATE reminders SET next_run_utc_ts = ?, enabled = 1, escalate_count = escalate_count + 1 WHERE id = ?;",
            (next_run_utc_ts, reminder_id),
        )

    async def reset_escalation(self, reminder_id: int) -> None:
        """Сбросить счётчик эскалаций (при resume/edit/ack)."""
        await self._update(
            "UPDATE reminders SET escalate_count = 0 WHERE id = ?;",
            (reminder_id,),
        )

    async def update_checklist(self, reminder_id: int, checklist_json: Optional[str]) -> None:
        await self._update(
            "UPDATE reminders SET checklist = ? WHERE id = ?;",
            (checklist_json, reminder_id),
        )

    async def set_reminder_msg_ids(
        self, reminder_id: int,
        cmd_msg_id: Optional[int], card_msg_id: Optional[int],
    ) -> None:
        await self._update(
            "UPDATE reminders SET cmd_msg_id = ?, card_msg_id = ? WHERE id = ?;",
            (cmd_msg_id, card_msg_id, reminder_id),
        )

    async def update_text_by_id_for_user(
        self, chat_id: int, user_id: int, reminder_id: int, new_text: str,
    ) -> bool:
        cnt = await self._update(
            "UPDATE reminders SET text = ? WHERE id = ? AND chat_id = ? AND user_id = ?;",
            (new_text, reminder_id, chat_id, user_id),
        )
        return cnt > 0

