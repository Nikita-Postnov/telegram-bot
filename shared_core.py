"""
shared_core.py — общие списки между пользователями (ТОЛЬКО stdlib).

Используется и ботом (shared_addon.py), и dashboard (MiniApp, /api/shared),
поэтому здесь нельзя импортировать PTB, config и прочий код бота.

Модель:
  shared_lists    — список (владелец, название, вид: shop/todo)
  shared_members  — участники: role owner/editor, status invited/active, muted
  shared_items    — пункты; done ставится явно (true/false), не переключается
  shared_events   — очередь событий для уведомлений (рассылает бот)

Любая операция с пунктами проходит через require_member(): нет членства — нет доступа.
"""
from __future__ import annotations

import json
import calendar
import math
import re
from decimal import Decimal
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from contextlib import closing
from pathlib import Path
from typing import Optional

DB_PATH: Path = Path("/root/telegram_bot/Data/reminders.db")   # бот/дашборд могут переопределить
USERS_PATH: Path = Path("/root/telegram_bot/Data/users.json")

MAX_LISTS_PER_USER = 30
MAX_ITEMS_PER_LIST = 300
MAX_MEMBERS = 10
DIGEST_QUIET_SEC = 5          # короткая серия правок объединяется в одну сводку
DIGEST_MAX_WAIT_SEC = 30      # непрерывные правки не откладывают сводку бесконечно
DELIVERY_LEASE_SEC = 120
DELIVERY_TTL_SEC = 7 * 86400
MAX_PERSONAL_REMINDERS = 50
MAX_REMINDER_AHEAD_SEC = 366 * 86400
BROADCAST_COOLDOWN_SEC = 60
STORE_VISIT_SEC = 3 * 3600
SHARED_DAY_TZ = timezone(timedelta(hours=3))  # Московское время, единое для списка
KINDS = ("shop", "todo")

_lock = threading.Lock()
_last_completed_cleanup_day = None


class AccessDenied(Exception):
    pass


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class DuplicateConflict(Conflict):
    def __init__(self, names):
        self.duplicate_names = names
        super().__init__("Уже есть в списке: " + ", ".join(names)[:400] +
                         ". Обнови список и подтверди добавление.")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS shared_lists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_uid INTEGER NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'shop',
    created_at REAL NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    rev INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS shared_members (
    list_id INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    role TEXT NOT NULL DEFAULT 'editor',
    status TEXT NOT NULL DEFAULT 'invited',
    muted INTEGER NOT NULL DEFAULT 0,
    invited_by INTEGER,
    joined_at REAL,
    PRIMARY KEY (list_id, uid)
);
CREATE INDEX IF NOT EXISTS idx_shared_members_uid ON shared_members(uid);
CREATE TABLE IF NOT EXISTS shared_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    added_by INTEGER NOT NULL,
    done_by INTEGER,
    done_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_shared_items_list ON shared_items(list_id);
CREATE TABLE IF NOT EXISTS shared_item_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL,
    title TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shared_item_groups_list ON shared_item_groups(list_id);
CREATE TABLE IF NOT EXISTS shared_group_receipts (
    uid INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY(uid,request_id)
);
CREATE TABLE IF NOT EXISTS shared_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    action TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    target_uid INTEGER,
    ts REAL NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_shared_events_unsent ON shared_events(sent, list_id);
CREATE TABLE IF NOT EXISTS shared_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL,
    source_event_id INTEGER UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_shared_history_list ON shared_history(list_id,id);
CREATE TABLE IF NOT EXISTS shared_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL,
    to_uid INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL,
    next_attempt REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    lease TEXT NOT NULL DEFAULT '',
    lease_until REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_shared_deliveries_due
    ON shared_deliveries(status, next_attempt, lease_until);
CREATE TABLE IF NOT EXISTS shared_delivery_state (
    key TEXT PRIMARY KEY, until_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS shared_reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    item_id INTEGER,
    due_at REAL NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    request_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'scheduled',
    UNIQUE(uid, request_id)
);
CREATE INDEX IF NOT EXISTS idx_shared_reminders_due ON shared_reminders(status,due_at);
CREATE INDEX IF NOT EXISTS idx_shared_reminders_owner ON shared_reminders(uid,list_id,status);
CREATE TABLE IF NOT EXISTS shared_broadcasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    recipients INTEGER NOT NULL,
    UNIQUE(uid,request_id)
);
CREATE INDEX IF NOT EXISTS idx_shared_broadcast_list ON shared_broadcasts(list_id,created_at);
CREATE TABLE IF NOT EXISTS shared_store_visits (
    session_id TEXT PRIMARY KEY,
    list_id INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    started_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    start_item_id INTEGER NOT NULL,
    ended_at REAL,
    recipients INTEGER NOT NULL DEFAULT 0,
    alias_of TEXT
);
CREATE INDEX IF NOT EXISTS idx_shared_store_visits
    ON shared_store_visits(list_id,uid,ended_at,expires_at);
CREATE TABLE IF NOT EXISTS shared_list_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL,
    creator_uid INTEGER NOT NULL,
    to_uid INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    first_due INTEGER NOT NULL,
    due_at INTEGER NOT NULL,
    repeat_kind TEXT NOT NULL,
    only_open INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'scheduled',
    UNIQUE(creator_uid,request_id,to_uid)
);
CREATE INDEX IF NOT EXISTS idx_shared_list_schedules_due ON shared_list_schedules(status,due_at);

"""


def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(str(DB_PATH), timeout=10)
    c.execute("PRAGMA busy_timeout=10000;")
    c.row_factory = sqlite3.Row
    return c


def _install_completed_date_guard(c, now: float) -> int:
    """Protect the completion timestamp even when an older writer omits it.

    Existing missing timestamps are recovered from the last recorded item
    update if it is plausible; otherwise start the normal retention period now.
    Do not infer completion from a similarly named item's history.
    """
    repaired = c.execute(
        "UPDATE shared_items SET done_at=CASE "
        "WHEN typeof(updated_at) IN ('integer','real') "
        "AND updated_at>0 AND updated_at>=created_at AND updated_at<=? "
        "THEN updated_at ELSE ? END "
        "WHERE done=1 AND done_at IS NULL",
        (now, now),
    ).rowcount
    c.execute("UPDATE shared_items SET done_at=NULL WHERE done=0 AND done_at IS NOT NULL")
    # Use the database clock only for a legacy writer that supplies no date.
    # Explicit, valid timestamps from current clients are never overwritten.
    c.execute("""
        CREATE TRIGGER IF NOT EXISTS shared_items_done_date_insert_v1
        AFTER INSERT ON shared_items
        WHEN (NEW.done=1 AND NEW.done_at IS NULL)
          OR (NEW.done=0 AND NEW.done_at IS NOT NULL)
        BEGIN
            UPDATE shared_items SET done_at=CASE WHEN NEW.done=1
                THEN CAST(strftime('%s','now') AS REAL) ELSE NULL END
            WHERE id=NEW.id;
        END
    """)
    c.execute("""
        CREATE TRIGGER IF NOT EXISTS shared_items_done_date_update_v1
        AFTER UPDATE OF done,done_at ON shared_items
        WHEN (NEW.done=1 AND NEW.done_at IS NULL)
          OR (NEW.done=0 AND NEW.done_at IS NOT NULL)
        BEGIN
            UPDATE shared_items SET done_at=CASE WHEN NEW.done=1
                THEN CAST(strftime('%s','now') AS REAL) ELSE NULL END
            WHERE id=NEW.id;
        END
    """)
    return repaired


def init_db() -> None:
    global _last_completed_cleanup_day
    with _lock, _connect() as c:
        c.executescript(_SCHEMA)
        #НП: Ключ адресной записи защищает от повторного сохранения.
        c.execute(
            "CREATE TABLE IF NOT EXISTS shared_voice_requests ("
            "uid INTEGER NOT NULL, request_id TEXT NOT NULL, "
            "payload TEXT NOT NULL, item_ids TEXT NOT NULL, "
            "PRIMARY KEY(uid, request_id))"
        )
        c.execute('BEGIN IMMEDIATE')
        if 'group_id' not in {row['name'] for row in c.execute('PRAGMA table_info(shared_items)')}:
            c.execute('ALTER TABLE shared_items ADD COLUMN group_id INTEGER')
        if 'sort_order' not in {row['name'] for row in c.execute('PRAGMA table_info(shared_items)')}:
            c.execute('ALTER TABLE shared_items ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0')
            legacy = c.execute('SELECT id FROM shared_items ORDER BY list_id,created_at,id').fetchall()
            c.executemany('UPDATE shared_items SET sort_order=? WHERE id=?',
                          [(rank, row['id']) for rank, row in enumerate(legacy)])
        columns = {row['name'] for row in c.execute('PRAGMA table_info(shared_items)')}
        if 'quantity' not in columns:
            c.execute("ALTER TABLE shared_items ADD COLUMN quantity TEXT NOT NULL DEFAULT '1'")
        if 'unit' not in columns:
            c.execute("ALTER TABLE shared_items ADD COLUMN unit TEXT NOT NULL DEFAULT 'шт'")
        if 'done_at' not in columns:
            c.execute('ALTER TABLE shared_items ADD COLUMN done_at REAL')
            # Старые отметки безопасно сохраняются до следующего дня после обновления.
            c.execute('UPDATE shared_items SET done_at=? WHERE done=1', (_now(),))
        history_columns = {row['name'] for row in c.execute('PRAGMA table_info(shared_history)')}
        for name, kind in (('purchase_item_id', 'INTEGER'), ('purchase_quantity', 'TEXT'), ('purchase_unit', 'TEXT')):
            if name not in history_columns:
                c.execute(f'ALTER TABLE shared_history ADD COLUMN {name} {kind}')
        _install_completed_date_guard(c, _now())
        c.execute('CREATE INDEX IF NOT EXISTS idx_shared_items_completed '
                  'ON shared_items(done,done_at,list_id)')
        # Retained notification events can seed the journal; already purged events cannot.
        registry = users()
        for event in c.execute("SELECT * FROM shared_events WHERE id NOT IN (SELECT source_event_id FROM shared_history WHERE source_event_id IS NOT NULL)").fetchall():
            _history(c, event["list_id"], event["uid"], event["action"], event["text"],
                     event["target_uid"], ts=event["ts"], source=event["id"], registry=registry)
    _last_completed_cleanup_day = None


def _now() -> float:
    return time.time()


def cleanup_completed(now: Optional[float] = None) -> int:
    """Удаляет выполненные пункты с прошлых календарных дней по времени Москвы.

    Работает один раз в день в каждом процессе; повторный вызов и параллельные
    процессы безопасны благодаря атомарной транзакции SQLite.
    """
    global _last_completed_cleanup_day
    timestamp = _now() if now is None else float(now)
    today = datetime.fromtimestamp(timestamp, SHARED_DAY_TZ).date()
    if _last_completed_cleanup_day == today:
        return 0
    cutoff = datetime(today.year, today.month, today.day,
                      tzinfo=SHARED_DAY_TZ).timestamp()
    total = 0
    with _lock:
        if _last_completed_cleanup_day == today:
            return 0
        with closing(_connect()) as c, c:
            c.execute('BEGIN IMMEDIATE')
            rows = c.execute(
                'SELECT i.list_id, COUNT(*) AS n FROM shared_items i '
                'JOIN shared_lists l ON l.id=i.list_id '
                'WHERE i.done=1 AND i.done_at IS NOT NULL '
                'AND i.done_at<? AND l.archived=0 GROUP BY i.list_id',
                (cutoff,),
            ).fetchall()
            for row in rows:
                lid = row['list_id']
                n = c.execute(
                    'DELETE FROM shared_items WHERE list_id=? AND done=1 '
                    'AND done_at IS NOT NULL AND done_at<?',
                    (lid, cutoff),
                ).rowcount
                if n:
                    _history(c, lid, 0, 'clear', str(n), ts=timestamp,
                             registry={0: {'name': 'NPCore'}})
                    _bump(c, lid)
                    total += n
        _last_completed_cleanup_day = today
    return total


# ─────────────────────────────────────────────
#  Пользователи (реестр бота)
# ─────────────────────────────────────────────

def users() -> dict[int, dict]:
    try:
        d = json.loads(USERS_PATH.read_text(encoding="utf-8"))
        return {int(k): v for k, v in d.items()} if isinstance(d, dict) else {}
    except Exception:
        return {}


def user_name(uid: int, reg: Optional[dict] = None) -> str:
    reg = reg if reg is not None else users()
    n = (reg.get(int(uid)) or {}).get("name") or ""
    return n.strip() or f"id{uid}"


# ─────────────────────────────────────────────
#  Доступ
# ─────────────────────────────────────────────

def _member(c, list_id: int, uid: int):
    return c.execute(
        "SELECT m.role, m.status, m.muted, l.archived, l.owner_uid, l.title, l.kind "
        "FROM shared_members m JOIN shared_lists l ON l.id = m.list_id "
        "WHERE m.list_id=? AND m.uid=?", (list_id, uid)).fetchone()


def _require(c, list_id: int, uid: int, owner: bool = False):
    m = _member(c, list_id, uid)
    if not m or m["status"] != "active" or m["archived"]:
        raise AccessDenied("нет доступа к списку")
    if owner and m["role"] != "owner":
        raise AccessDenied("только владелец списка")
    return m


def require_member(list_id: int, uid: int, owner: bool = False) -> None:
    with _lock, _connect() as c:
        _require(c, list_id, uid, owner)


def _history(c, list_id, uid, action, text="", target=None, *, ts=None, source=None, registry=None, purchase=None):
    registry = users() if registry is None else registry
    c.execute("INSERT INTO shared_history(list_id,uid,actor,action,text,target,ts,source_event_id,"
              "purchase_item_id,purchase_quantity,purchase_unit) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
              (list_id, uid, user_name(uid, registry), action, text[:1000],
               user_name(target, registry) if target is not None else "", _now() if ts is None else ts, source,
               *(purchase or (None, None, None))))


def list_history(list_id: int, uid: int, before: int = 0, limit: int = 50) -> dict:
    if before < 0 or not 1 <= limit <= 100:
        raise ValueError("Неверная страница истории")
    with _lock, _connect() as c:
        member = _require(c, list_id, uid)
        rows = c.execute("SELECT id,actor,action,text,target,ts FROM shared_history WHERE list_id=? AND (?=0 OR id<?) ORDER BY id DESC LIMIT ?",
                         (list_id, before, before, limit + 1)).fetchall()
        items = [dict(row) for row in rows[:limit]]
        return {"items": items, "next_before": items[-1]["id"] if len(rows) > limit else None,
                "can_delete": member["role"] == "owner"}



def repeat_purchases(list_id: int, uid: int) -> list[dict]:
    """Recent purchases of this active list only; old journal entries lack quantities."""
    def key(text):
        return " ".join(text.split()).casefold()

    with _lock, closing(_connect()) as c, c:
        c.execute('BEGIN')
        if _require(c, list_id, uid)['kind'] != 'shop':
            raise ValueError('Повтор покупок доступен только в списках покупок')
        current = c.execute(
            "SELECT id,text,done,done_at,quantity,unit FROM shared_items WHERE list_id=?", (list_id,)).fetchall()
        # ponytail: bounded recent journal; extend pagination if 500 marks no longer cover household shopping.
        history = c.execute(
            "SELECT id,action,text,ts,purchase_item_id,purchase_quantity,purchase_unit "
            "FROM shared_history WHERE list_id=? AND action IN ('done','undone') ORDER BY id DESC LIMIT 500",
            (list_id,)).fetchall()
        active = {key(row['text']) for row in current if not row['done']}
        live_ids = {row['id'] for row in current}
        candidates = [
            (row['done_at'] or 0, row['id'], row['text'], row['quantity'], row['unit'], True)
            for row in current if row['done']
        ]
        seen_marks = set()
        for row in history:
            item_id = row['purchase_item_id']
            identity = ('item', item_id) if item_id is not None else ('legacy', key(row['text']))
            if identity in seen_marks:
                continue
            seen_marks.add(identity)
            if row['action'] != 'done' or item_id in live_ids:
                continue
            candidates.append((row['ts'], row['id'], row['text'], row['purchase_quantity'], row['purchase_unit'], item_id is not None))
        counts = {}
        for _, _, text, _, _, known in candidates:
            if known:
                normalized = key(text)
                counts[normalized] = counts.get(normalized, 0) + 1
        result = []
        for ts, _, text, quantity, unit, _ in sorted(candidates, key=lambda row: row[:2], reverse=True):
            normalized = key(text)
            if not normalized or normalized in active or len(text) > 200 or ',' in text or '\n' in text or '\r' in text:
                continue
            active.add(normalized)
            result.append({'text': text, 'quantity': quantity, 'unit': unit, 'purchased_at': ts,
                           'purchase_count': counts.get(normalized, 0)})
            if len(result) == 30:
                break
        return result


def delete_history_event(list_id: int, uid: int, event_id: int) -> dict:
    #НП: Удаляем только выбранное событие истории после проверки владельца.
    if type(event_id) is not int or event_id < 1:
        raise ValueError("Неверный номер события истории")
    with _lock, _connect() as c:
        c.execute("BEGIN IMMEDIATE")
        _require(c, list_id, uid, owner=True)
        row = c.execute(
            "SELECT id, source_event_id FROM shared_history "
            "WHERE id=? AND list_id=?",
            (event_id, list_id),
        ).fetchone()
        if row is None:
            raise ValueError("Событие истории не найдено")

        source_event_id = row["source_event_id"]

        #НП: Удаляем связанный источник, чтобы init_db не восстановил событие.
        if source_event_id is not None:
            c.execute(
                "DELETE FROM shared_events WHERE id=? AND list_id=?",
                (source_event_id, list_id),
            )

        c.execute(
            "DELETE FROM shared_history WHERE id=? AND list_id=?",
            (event_id, list_id),
        )

    return {"deleted": event_id}


def _event(c, list_id, uid, action, text="", target=None, *, purchase=None):
    event = c.execute("INSERT INTO shared_events(list_id,uid,action,text,target_uid,ts) VALUES(?,?,?,?,?,?)",
              (list_id, uid, action, text[:420], target, _now()))
    _history(c, list_id, uid, action, text, target, source=event.lastrowid, purchase=purchase)


def _bump(c, list_id):
    c.execute("UPDATE shared_lists SET rev=rev+1 WHERE id=?", (list_id,))


def _clean_text(text: str, limit: int) -> str:
    t = " ".join(str(text or "").split())
    if not t:
        raise ValueError("пустой текст")
    if len(t) > limit:
        raise ValueError(f"длиннее {limit} символов")
    return t


# ─────────────────────────────────────────────
#  Списки
# ─────────────────────────────────────────────

def create_list(uid: int, title: str, kind: str = "shop") -> int:
    title = _clean_text(title, 60)
    kind = kind if kind in KINDS else "shop"
    with _lock, _connect() as c:
        n = c.execute("SELECT COUNT(*) FROM shared_members m JOIN shared_lists l ON l.id=m.list_id "
                      "WHERE m.uid=? AND m.role='owner' AND l.archived=0", (uid,)).fetchone()[0]
        if n >= MAX_LISTS_PER_USER:
            raise ValueError(f"не больше {MAX_LISTS_PER_USER} списков")
        cur = c.execute("INSERT INTO shared_lists(owner_uid,title,kind,created_at) VALUES(?,?,?,?)",
                        (uid, title, kind, _now()))
        lid = cur.lastrowid
        c.execute("INSERT INTO shared_members(list_id,uid,role,status,joined_at) "
                  "VALUES(?,?,'owner','active',?)", (lid, uid, _now()))
        _history(c, lid, uid, "create", title)
        return lid


def lists_for(uid: int) -> dict:
    """Активные списки пользователя и входящие приглашения."""
    cleanup_completed()
    reg = users()
    with _lock, _connect() as c:
        rows = c.execute(
            "SELECT l.id, l.title, l.kind, l.owner_uid, l.rev, m.role, m.status, m.muted, m.invited_by, "
            "(SELECT COUNT(*) FROM shared_items i WHERE i.list_id=l.id AND i.done=0) AS open_cnt, "
            "(SELECT COUNT(*) FROM shared_items i WHERE i.list_id=l.id) AS all_cnt "
            "FROM shared_members m JOIN shared_lists l ON l.id=m.list_id "
            "WHERE m.uid=? AND l.archived=0 AND m.status IN ('active','invited') "
            "ORDER BY l.created_at", (uid,)).fetchall()
        out, inv = [], []
        for r in rows:
            mem = c.execute("SELECT uid, role, status FROM shared_members WHERE list_id=? "
                            "ORDER BY role!='owner', joined_at", (r["id"],)).fetchall()
            d = {"id": r["id"], "title": r["title"], "kind": r["kind"], "rev": r["rev"],
                 "role": r["role"], "muted": bool(r["muted"]),
                 "owner_name": user_name(r["owner_uid"], reg),
                 "open": r["open_cnt"], "total": r["all_cnt"],
                 "personal_reminder_summary": _reminder_summary(c, r["id"], uid) if r["status"] == "active" else [],
                 "members": [{"uid": m["uid"], "name": user_name(m["uid"], reg), "role": m["role"],
                              "status": m["status"], "me": m["uid"] == uid} for m in mem]}
            if r["status"] == "invited":
                d["invited_by"] = user_name(r["invited_by"] or r["owner_uid"], reg)
                inv.append(d)
            else:
                out.append(d)
    return {"lists": out, "invites": inv}


def _expire_store_visits(c, list_id, now):
    if c.execute("SELECT 1 FROM shared_store_visits WHERE list_id=? AND ended_at IS NULL AND expires_at<=? LIMIT 1",
                 (list_id, now)).fetchone():
        if c.execute("UPDATE shared_store_visits SET ended_at=expires_at WHERE list_id=? AND ended_at IS NULL AND expires_at<=?",
                     (list_id, now)).rowcount:
            _bump(c, list_id)


def _store_visits(c, list_id, uid, reg, now):
    rows = c.execute("SELECT v.* FROM shared_store_visits v JOIN shared_members m ON m.list_id=v.list_id AND m.uid=v.uid "
                     "WHERE v.list_id=? AND m.status='active' AND v.ended_at IS NULL AND v.expires_at>? ORDER BY v.started_at",
                     (list_id, now)).fetchall()
    result = []
    for row in rows:
        mine = row['uid'] == uid
        visit = {'uid': row['uid'], 'name': user_name(row['uid'], reg), 'me': mine,
                 'started_at': row['started_at'], 'expires_at': row['expires_at']}
        if mine:
            visit.update(session_id=row['session_id'], start_item_id=row['start_item_id'])
        result.append(visit)
    return result


def store_visit_start(list_id, uid, request_id):
    """Manual shopping status; no location collection; one delivery per unmuted other member."""
    if not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9]{32}', request_id):
        raise ValueError('Неверный код начала покупок')
    reg = users()
    with _lock, closing(_connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        member = _require(c, list_id, uid)
        if member['kind'] != 'shop':
            raise ValueError('Режим магазина доступен только для покупок')
        now = _now()
        _expire_store_visits(c, list_id, now)
        old = c.execute("SELECT * FROM shared_store_visits WHERE session_id=?", (request_id,)).fetchone()
        if old:
            if old['uid'] != uid or old['list_id'] != list_id:
                raise Conflict('Код уже использован для другого посещения')
            visit = c.execute("SELECT * FROM shared_store_visits WHERE session_id=?", (old['alias_of'],)).fetchone() if old['alias_of'] else old
            return {'active': bool(visit and visit['ended_at'] is None and visit['expires_at'] > now),
                    'changed': False, 'recipients': old['recipients']}
        active = c.execute("SELECT * FROM shared_store_visits WHERE list_id=? AND uid=? AND ended_at IS NULL AND expires_at>?",
                           (list_id, uid, now)).fetchone()
        if active:
            # Remember retry tokens even if a different device already started
            # this visit. A delayed retry after finish must not start another.
            c.execute("INSERT INTO shared_store_visits(session_id,list_id,uid,started_at,expires_at,start_item_id,ended_at,recipients,alias_of) "
                      "VALUES(?,?,?,?,?,?,?,?,?)", (request_id,list_id,uid,active['started_at'],active['expires_at'],
                          active['start_item_id'],now,active['recipients'],active['session_id']))
            return {'active': True, 'changed': False, 'recipients': active['recipients']}
        # Retain short-lived receipts to reject stale retries, but avoid keeping
        # a permanent log of the user's manually chosen status.
        c.execute("DELETE FROM shared_store_visits WHERE ended_at IS NOT NULL AND ended_at<? AND expires_at<?",
                  (now-DELIVERY_TTL_SEC, now-DELIVERY_TTL_SEC))
        last = c.execute("SELECT max(started_at) FROM shared_store_visits WHERE list_id=? AND uid=? AND alias_of IS NULL",
                         (list_id, uid)).fetchone()[0]
        recipients = [] if last is not None and now-last < BROADCAST_COOLDOWN_SEC else c.execute(
            "SELECT uid FROM shared_members WHERE list_id=? AND status='active' AND muted=0 AND uid!=?",
            (list_id, uid)).fetchall()
        start_id = c.execute("SELECT COALESCE(max(id),0) FROM shared_items WHERE list_id=?", (list_id,)).fetchone()[0]
        c.execute("INSERT INTO shared_store_visits(session_id,list_id,uid,started_at,expires_at,start_item_id,recipients) "
                  "VALUES(?,?,?,?,?,?,?)", (request_id,list_id,uid,now,now+STORE_VISIT_SEC,start_id,len(recipients)))
        text = f"🛒 «{member['title']}»\n{user_name(uid,reg)} в магазине. Можно добавить нужные товары."
        for recipient in recipients:
            note = {'kind':'store_visit','to':recipient['uid'],'list_id':list_id,
                    'text':text,'actor_uid':uid,'session_id':request_id}
            c.execute("INSERT INTO shared_deliveries(list_id,to_uid,kind,payload,created_at,next_attempt) VALUES(?,?,?,?,?,?)",
                      (list_id,recipient['uid'],'store_visit',json.dumps(note,ensure_ascii=False),now,now))
        _bump(c,list_id)
        return {'active':True,'changed':True,'recipients':len(recipients)}


def store_visit_finish(list_id, uid, session_id):
    if not isinstance(session_id,str) or not re.fullmatch(r'[a-f0-9]{32}',session_id):
        raise ValueError('Неверный код покупок')
    with _lock, closing(_connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        member=_require(c,list_id,uid)
        if member['kind']!='shop':raise ValueError('Режим магазина доступен только для покупок')
        now=_now()
        _expire_store_visits(c,list_id,now)
        own=c.execute("SELECT ended_at FROM shared_store_visits WHERE session_id=? AND list_id=? AND uid=? AND alias_of IS NULL",
                      (session_id,list_id,uid)).fetchone()
        if not own:
            raise Conflict('Посещение больше недоступно')
        # Never finish a newer visit from an old screen.
        if own['ended_at'] is not None:
            active=bool(c.execute("SELECT 1 FROM shared_store_visits WHERE list_id=? AND uid=? AND ended_at IS NULL AND expires_at>?",
                                  (list_id,uid,now)).fetchone())
            if active:raise Conflict('Начато новое посещение. Обнови список')
            return {'active':False,'changed':False}
        c.execute("UPDATE shared_store_visits SET ended_at=? WHERE session_id=?",(now,session_id))
        _bump(c,list_id)
        return {'active':False,'changed':True}


def list_detail(list_id: int, uid: int) -> dict:
    cleanup_completed()
    reg = users()
    with _lock, _connect() as c:
        m = _require(c, list_id, uid)
        now = _now()
        if m["kind"] == "shop":
            _expire_store_visits(c,list_id,now)
        visits = _store_visits(c,list_id,uid,reg,now) if m["kind"] == "shop" else []
        lst = c.execute("SELECT id,title,kind,rev,owner_uid FROM shared_lists WHERE id=?", (list_id,)).fetchone()
        items = c.execute("SELECT id,text,done,added_by,done_by,version,updated_at,group_id,quantity,unit FROM shared_items "
                          "WHERE list_id=? ORDER BY done, sort_order, created_at, id", (list_id,)).fetchall()
        mem = c.execute("SELECT uid, role, status FROM shared_members WHERE list_id=? "
                        "ORDER BY role!='owner', joined_at", (list_id,)).fetchall()
        summary = _reminder_summary(c, list_id, uid)
        groups = c.execute('SELECT id,title FROM shared_item_groups WHERE list_id=? ORDER BY id', (list_id,)).fetchall()
    return {"personal_reminder_summary": summary, "store_visits": visits, "id": lst["id"], "title": lst["title"], "kind": lst["kind"], "rev": lst["rev"],
            "groups": [dict(group) for group in groups],
            "role": m["role"], "muted": bool(m["muted"]),
            "members": [{"uid": x["uid"], "name": user_name(x["uid"], reg), "role": x["role"],
                         "status": x["status"], "me": x["uid"] == uid} for x in mem],
            "items": [{"id": i["id"], "text": i["text"], "done": bool(i["done"]),
                       "version": i["version"],
                       "group_id": i["group_id"], "quantity": i["quantity"], "unit": i["unit"],
                       "added_by": user_name(i["added_by"], reg),
                       "done_by": user_name(i["done_by"], reg) if i["done_by"] else None}
                      for i in items]}


def list_rev(list_id: int, uid: int) -> int:
    cleanup_completed()
    with _lock, _connect() as c:
        member = _require(c, list_id, uid)
        if member["kind"]=="shop":_expire_store_visits(c,list_id,_now())
        return c.execute("SELECT rev FROM shared_lists WHERE id=?", (list_id,)).fetchone()[0]


def rename_list(list_id: int, uid: int, title: str) -> None:
    title = _clean_text(title, 60)
    with _lock, _connect() as c:
        member = _require(c, list_id, uid, owner=True)
        if member["title"] == title:
            return
        c.execute("UPDATE shared_lists SET title=? WHERE id=?", (title, list_id))
        _event(c, list_id, uid, "rename", f"{member['title']} → {title}")
        _bump(c, list_id)


def archive_list(list_id: int, uid: int) -> None:
    with _lock, _connect() as c:
        _require(c, list_id, uid, owner=True)
        c.execute("UPDATE shared_lists SET archived=1 WHERE id=?", (list_id,))
        c.execute("UPDATE shared_store_visits SET ended_at=? WHERE list_id=? AND ended_at IS NULL",(_now(),list_id))
        _cancel_personal_reminders(c, list_id)
        c.execute("UPDATE shared_events SET sent=1 WHERE list_id=? AND sent=0", (list_id,))


def set_muted(list_id: int, uid: int, muted: bool) -> None:
    with _lock, _connect() as c:
        _require(c, list_id, uid)
        c.execute("UPDATE shared_members SET muted=? WHERE list_id=? AND uid=?",
                  (1 if muted else 0, list_id, uid))


# ─────────────────────────────────────────────
#  Участники
# ─────────────────────────────────────────────

def invitable(list_id: int, uid: int) -> list[dict]:
    """Кого можно пригласить: зарегистрированные в боте, ещё не участники."""
    reg = users()
    with _lock, _connect() as c:
        _require(c, list_id, uid, owner=True)
        have = {r[0] for r in c.execute(
            "SELECT uid FROM shared_members WHERE list_id=? AND status IN ('active','invited')",
            (list_id,)).fetchall()}
    return [{"uid": u, "name": user_name(u, reg)} for u in sorted(reg) if u not in have]


def invite(list_id: int, uid: int, target: int) -> None:
    target = int(target)
    if target not in users():
        raise ValueError("такого пользователя нет в боте")
    with _lock, _connect() as c:
        _require(c, list_id, uid, owner=True)
        n = c.execute("SELECT COUNT(*) FROM shared_members WHERE list_id=? AND status IN ('active','invited')",
                      (list_id,)).fetchone()[0]
        row = c.execute("SELECT status FROM shared_members WHERE list_id=? AND uid=?",
                        (list_id, target)).fetchone()
        if row and row["status"] in ("active", "invited"):
            raise ValueError("уже в списке или приглашён")
        if n >= MAX_MEMBERS:
            raise ValueError(f"не больше {MAX_MEMBERS} участников")
        c.execute("INSERT OR REPLACE INTO shared_members(list_id,uid,role,status,muted,invited_by) "
                  "VALUES(?,?,'editor','invited',0,?)", (list_id, target, uid))
        _event(c, list_id, uid, "invite", target=target)
        _bump(c, list_id)


def respond_invite(list_id: int, uid: int, accept: bool) -> None:
    with _lock, _connect() as c:
        row = c.execute("SELECT m.status, l.archived FROM shared_members m JOIN shared_lists l "
                        "ON l.id=m.list_id WHERE m.list_id=? AND m.uid=?", (list_id, uid)).fetchone()
        if not row or row["status"] != "invited" or row["archived"]:
            raise NotFound("приглашение не найдено")
        if accept:
            c.execute("UPDATE shared_members SET status='active', joined_at=? WHERE list_id=? AND uid=?",
                      (_now(), list_id, uid))
            _event(c, list_id, uid, "join")
        else:
            c.execute("DELETE FROM shared_members WHERE list_id=? AND uid=?", (list_id, uid))
        _bump(c, list_id)


def leave(list_id: int, uid: int) -> None:
    with _lock, _connect() as c:
        m = _require(c, list_id, uid)
        if m["role"] == "owner":
            raise ValueError("владелец не может выйти — удали список")
        c.execute("DELETE FROM shared_members WHERE list_id=? AND uid=?", (list_id, uid))
        _cancel_personal_reminders(c, list_id, uid)
        c.execute("UPDATE shared_store_visits SET ended_at=? WHERE list_id=? AND uid=? AND ended_at IS NULL",(_now(),list_id,uid))
        _event(c, list_id, uid, "leave")
        _bump(c, list_id)


def remove_member(list_id: int, uid: int, target: int) -> None:
    with _lock, _connect() as c:
        _require(c, list_id, uid, owner=True)
        if int(target) == uid:
            raise ValueError("себя не удалить")
        cur = c.execute("DELETE FROM shared_members WHERE list_id=? AND uid=? AND role!='owner'",
                        (list_id, int(target)))
        if cur.rowcount != 1:
            raise NotFound("участник не найден")
        _cancel_personal_reminders(c, list_id, int(target))
        c.execute("UPDATE shared_store_visits SET ended_at=? WHERE list_id=? AND uid=? AND ended_at IS NULL",(_now(),list_id,int(target)))
        _history(c, list_id, uid, "kick", target=int(target))
        _bump(c, list_id)


# ─────────────────────────────────────────────
#  Пункты
# ─────────────────────────────────────────────

def quantity_value(value):
    if type(value) not in (str, int, float):
        raise ValueError('Указать положительное количество')
    raw = str(value).strip().replace(',', '.')
    if not re.fullmatch(r'[0-9]{1,9}(?:\.[0-9]{1,3})?', raw) or Decimal(raw) <= 0:
        raise ValueError('Количество: положительное число, до трёх знаков после запятой')
    return format(Decimal(raw).normalize(), 'f')


def item_caption(item, kind='shop'):
    text = item['text']
    quantity, unit = item.get('quantity', '1'), item.get('unit', 'шт')
    return text if kind != 'shop' or quantity == '1' and unit == 'шт' else text + ' — ' + quantity.replace('.', ',') + ' ' + unit


def set_quantity(item_id, uid, quantity, unit, version):
    quantity = quantity_value(quantity)
    if not isinstance(unit, str) or '\x00' in unit:
        raise ValueError('Указать единицу измерения')
    unit = _clean_text(unit, 20)
    if type(version) is not int or version < 1:
        raise ValueError('Обновить пункт перед изменением количества')
    with _lock, _connect() as c:
        c.execute('BEGIN IMMEDIATE')
        item = _item(c, item_id)
        _require(c, item['list_id'], uid)
        if c.execute('SELECT kind FROM shared_lists WHERE id=?', (item['list_id'],)).fetchone()[0] != 'shop':
            raise ValueError('Количество доступно в списках покупок')
        if item['quantity'] == quantity and item['unit'] == unit:
            return {'changed': False, 'version': item['version'], 'quantity': quantity, 'unit': unit}
        if item['version'] != version:
            raise Conflict('Количество уже изменили. Обновить пункт')
        c.execute('UPDATE shared_items SET quantity=?,unit=?,updated_at=?,version=version+1 WHERE id=?', (quantity, unit, _now(), item_id))
        _event(c, item['list_id'], uid, 'edit', f"{item['text']}: {item['quantity']} {item['unit']} → {quantity} {unit}")
        _bump(c, item['list_id'])
        return {'changed': True, 'version': version + 1, 'quantity': quantity, 'unit': unit}


def add_items(list_id: int, uid: int, texts: list[str], quantity=None, unit=None,
              expected_title=None, expected_participant_uid=None,
              expected_participant_name=None, request_id=None, confirmed_duplicates=None) -> list[int]:
    """Добавить пункты (через запятую/перенос — несколько за раз)."""
    clean = []
    for t in texts:
        for part in str(t or "").replace("\n", ",").split(","):
            part = " ".join(part.split())
            if part:
                clean.append(_clean_text(part, 200))
    if not clean:
        raise ValueError("пустой текст")
    if confirmed_duplicates is not None:
        if (not isinstance(confirmed_duplicates, list) or len(confirmed_duplicates) > MAX_ITEMS_PER_LIST
                or any(not isinstance(x, str) or not x.strip() or len(x) > 200 for x in confirmed_duplicates)):
            raise ValueError("Неверное подтверждение повторов")
    #НП: Для адресной команды проверка участника и вставка атомарны.
    guarded = any(value is not None for value in (
        expected_title, expected_participant_uid, expected_participant_name
    ))
    if guarded:
        if (
            not isinstance(expected_title, str)
            or not expected_title.strip()
            or type(expected_participant_uid) is not int
            or expected_participant_uid <= 0
            or expected_participant_uid == uid
            or not isinstance(expected_participant_name, str)
            or not expected_participant_name.strip()
            or not isinstance(request_id, str)
            or len(request_id) != 32
            or any(ch not in "0123456789abcdef" for ch in request_id)
        ):
            raise ValueError("Неверное подтверждение общего списка")

    payload = json.dumps(
        [list_id, expected_title, expected_participant_uid,
         expected_participant_name, clean],
        ensure_ascii=False,
        separators=(",", ":"),
    ) if guarded else None

    with _lock, _connect() as c:
        if guarded or confirmed_duplicates is not None:
            #НП: SQLite блокирует конкурирующие записи до конца операции.
            c.execute("BEGIN IMMEDIATE")
        membership = _require(c, list_id, uid)
        if guarded:
            previous = c.execute(
                "SELECT payload, item_ids FROM shared_voice_requests "
                "WHERE uid=? AND request_id=?",
                (uid, request_id),
            ).fetchone()
            if previous:
                if previous["payload"] != payload:
                    raise ValueError(
                        "Этот ключ уже использован для другой записи"
                    )
                return json.loads(previous["item_ids"])
        if guarded:
            if membership["title"] != expected_title:
                raise ValueError("Название общего списка изменилось")
            participant = c.execute(
                "SELECT status FROM shared_members "
                "WHERE list_id=? AND uid=?",
                (list_id, expected_participant_uid),
            ).fetchone()
            if not participant or participant["status"] != "active":
                raise ValueError("Участник больше не состоит в общем списке")
            if user_name(expected_participant_uid) != expected_participant_name:
                raise ValueError("Имя участника изменилось")

        kind = c.execute('SELECT kind FROM shared_lists WHERE id=?', (list_id,)).fetchone()[0]
        if confirmed_duplicates is not None and kind == 'shop':
            # Recheck under the write lock, including concurrent additions by the bot.
            def duplicate_key(text):
                return " ".join(text.split()).lower()
            seen = {duplicate_key(row['text']) for row in c.execute(
                "SELECT text FROM shared_items WHERE list_id=? AND done=0", (list_id,))}
            approved = {duplicate_key(text) for text in confirmed_duplicates}
            duplicates = []
            for text in clean:
                name = duplicate_key(text)
                if name in seen and name not in approved and text not in duplicates:
                    duplicates.append(text)
                seen.add(name)
            if duplicates:
                raise DuplicateConflict(duplicates)
        if kind != 'shop' and (quantity is not None or unit is not None):
            raise ValueError('Количество доступно в списках покупок')
        amount = quantity_value('1' if quantity is None else quantity)
        if not isinstance(unit, (str, type(None))) or isinstance(unit,str) and '\x00' in unit:
            raise ValueError('Указать единицу измерения')
        measure = _clean_text('шт' if unit is None else unit, 20)
        n = c.execute("SELECT COUNT(*) FROM shared_items WHERE list_id=?", (list_id,)).fetchone()[0]
        if n + len(clean) > MAX_ITEMS_PER_LIST:
            raise ValueError(f"не больше {MAX_ITEMS_PER_LIST} пунктов")
        ids = []
        rank = c.execute('SELECT COALESCE(MAX(sort_order),0) FROM shared_items WHERE list_id=?', (list_id,)).fetchone()[0]
        for t in clean:
            now = _now()
            rank += 1
            ids.append(c.execute("INSERT INTO shared_items(list_id,text,added_by,created_at,updated_at,sort_order,quantity,unit) "
                                 "VALUES(?,?,?,?,?,?,?,?)", (list_id, t, uid, now, now, rank, amount, measure)).lastrowid)
            _event(c, list_id, uid, "add", t)
        _bump(c, list_id)
        if guarded:
            #НП: Результат и покупка фиксируются одной транзакцией.
            c.execute(
                "INSERT INTO shared_voice_requests"
                "(uid,request_id,payload,item_ids) VALUES(?,?,?,?)",
                (uid, request_id, payload, json.dumps(ids)),
            )
        return ids


def reorder_items(list_id: int, uid: int, ids: list[int], expected_rev: int) -> dict:
    if (not isinstance(ids, list) or not ids or len(ids) > MAX_ITEMS_PER_LIST
            or any(type(value) is not int or value < 1 for value in ids)
            or len(set(ids)) != len(ids) or type(expected_rev) is not int):
        raise ValueError('Неверный порядок пунктов')
    with _lock, _connect() as c:
        c.execute('BEGIN IMMEDIATE')
        _require(c, list_id, uid)
        rev = c.execute('SELECT rev FROM shared_lists WHERE id=?', (list_id,)).fetchone()[0]
        current = c.execute('SELECT id,done FROM shared_items WHERE list_id=? ORDER BY done,sort_order,created_at,id', (list_id,)).fetchall()
        if rev != expected_rev or set(ids) != {item['id'] for item in current}:
            raise Conflict('Список изменился. Обновить и повторить перемещение')
        states = {item['id']: item['done'] for item in current}
        if [states[value] for value in ids] != sorted(states.values()):
            raise ValueError('Отмеченные пункты остаются внизу списка')
        if ids != [item['id'] for item in current]:
            c.executemany('UPDATE shared_items SET sort_order=? WHERE list_id=? AND id=?',
                          [(rank, list_id, value) for rank, value in enumerate(ids)])
            _bump(c, list_id)
        return {'ids': ids}


def save_item_group(list_id, uid, title, item_ids, expected_rev, group_id, request_id):
    if not isinstance(title, str):
        raise ValueError('Указать название группы')
    title = _clean_text(title, 60)
    if (not isinstance(item_ids, list) or len(item_ids) > MAX_ITEMS_PER_LIST
            or any(type(value) is not int or value < 1 for value in item_ids)
            or len(set(item_ids)) != len(item_ids) or type(expected_rev) is not int
            or group_id is not None and (type(group_id) is not int or group_id < 1)
            or not isinstance(request_id, str) or not 16 <= len(request_id) <= 96
            or any(char not in '0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-' for char in request_id)):
        raise ValueError('Неверные данные группы')
    payload = json.dumps([list_id, group_id, title, sorted(item_ids), expected_rev], ensure_ascii=False)
    with _lock, _connect() as c:
        c.execute('BEGIN IMMEDIATE')
        _require(c, list_id, uid)
        receipt = c.execute('SELECT payload,result FROM shared_group_receipts WHERE uid=? AND request_id=?', (uid, request_id)).fetchone()
        if receipt:
            if receipt['payload'] != payload:
                raise Conflict('Повтор сохранения содержит другие данные')
            return json.loads(receipt['result'])
        rev = c.execute('SELECT rev FROM shared_lists WHERE id=?', (list_id,)).fetchone()[0]
        if rev != expected_rev:
            raise Conflict('Список изменился. Открыть группу заново и проверить пункты')
        rows = c.execute('SELECT id,group_id FROM shared_items WHERE list_id=?', (list_id,)).fetchall()
        if not set(item_ids).issubset({row['id'] for row in rows}):
            raise ValueError('Пункт не принадлежит этому списку')
        if group_id is not None and not c.execute('SELECT 1 FROM shared_item_groups WHERE id=? AND list_id=?', (group_id, list_id)).fetchone():
            raise NotFound('Группа не найдена')
        if c.execute('SELECT 1 FROM shared_item_groups WHERE list_id=? AND title=? COLLATE NOCASE AND id!=?', (list_id, title, group_id or 0)).fetchone():
            raise ValueError('Группа с таким названием уже есть')
        if group_id is None:
            if c.execute('SELECT COUNT(*) FROM shared_item_groups WHERE list_id=?', (list_id,)).fetchone()[0] >= 40:
                raise ValueError('Не больше 40 групп в списке')
            group_id = c.execute('INSERT INTO shared_item_groups(list_id,title) VALUES(?,?)', (list_id, title)).lastrowid
        else:
            c.execute('UPDATE shared_item_groups SET title=? WHERE id=? AND list_id=?', (title, group_id, list_id))
        selected = set(item_ids)
        for row in rows:
            desired = group_id if row['id'] in selected else None if row['group_id'] == group_id else row['group_id']
            if desired != row['group_id']:
                c.execute('UPDATE shared_items SET group_id=?,version=version+1,updated_at=? WHERE id=?', (desired, _now(), row['id']))
        _history(c, list_id, uid, 'group', title)
        _bump(c, list_id)
        result = {'id': group_id}
        c.execute('INSERT INTO shared_group_receipts VALUES(?,?,?,?)', (uid, request_id, payload, json.dumps(result)))
        return result


def delete_item_group(list_id, uid, group_id, expected_rev):
    if type(expected_rev) is not int:
        raise ValueError('Обновить список перед удалением группы')
    with _lock, _connect() as c:
        c.execute('BEGIN IMMEDIATE')
        _require(c, list_id, uid)
        group = c.execute('SELECT title FROM shared_item_groups WHERE id=? AND list_id=?', (group_id, list_id)).fetchone()
        if not group:
            raise NotFound('Группа не найдена')
        if c.execute('SELECT rev FROM shared_lists WHERE id=?', (list_id,)).fetchone()[0] != expected_rev:
            raise Conflict('Список изменился. Обновить перед удалением группы')
        c.execute('UPDATE shared_items SET group_id=NULL,version=version+1,updated_at=? WHERE list_id=? AND group_id=?', (_now(), list_id, group_id))
        c.execute('DELETE FROM shared_item_groups WHERE id=? AND list_id=?', (group_id, list_id))
        _history(c, list_id, uid, 'ungroup', group['title'])
        _bump(c, list_id)


def _item(c, item_id):
    it = c.execute("SELECT * FROM shared_items WHERE id=?", (item_id,)).fetchone()
    if not it:
        raise NotFound("пункт не найден")
    return it


def set_done(item_id: int, uid: int, done: bool, version: Optional[int] = None) -> dict:
    """Идемпотентно: повторная отметка ничего не меняет и не шлёт уведомлений."""
    with _lock, _connect() as c:
        c.execute("BEGIN IMMEDIATE")
        it = _item(c, item_id)
        _require(c, it["list_id"], uid)
        if version is not None and int(version) != it["version"]:
            raise Conflict("Пункт изменён на другом устройстве. Проверить правку в очереди")
        if bool(it["done"]) == bool(done):
            return {"changed": False, "version": it["version"]}
        marked_at = _now()
        c.execute("UPDATE shared_items SET done=?, done_by=?, done_at=?, updated_at=?, version=version+1 WHERE id=?",
                  (1 if done else 0, uid if done else None,
                   marked_at if done else None, marked_at, item_id))
        purchase = (item_id, it['quantity'], it['unit']) if c.execute(
            "SELECT kind FROM shared_lists WHERE id=?", (it["list_id"],)).fetchone()[0] == "shop" else None
        _event(c, it["list_id"], uid, "done" if done else "undone", it["text"], purchase=purchase)
        _bump(c, it["list_id"])
        return {"changed": True, "version": it["version"] + 1}


def edit_item(item_id: int, uid: int, text: str, version: Optional[int] = None) -> int:
    text = _clean_text(text, 200)
    with _lock, _connect() as c:
        it = _item(c, item_id)
        _require(c, it["list_id"], uid)
        if version is not None and int(version) != it["version"]:
            raise Conflict("пункт уже изменили")
        if it["text"] == text:
            return it["version"]
        c.execute("UPDATE shared_items SET text=?, updated_at=?, version=version+1 WHERE id=?",
                  (text, _now(), item_id))
        _event(c, it["list_id"], uid, "edit", f"{it['text']} → {text}")
        _bump(c, it["list_id"])
        return it["version"] + 1


def delete_item(item_id: int, uid: int) -> None:
    with _lock, _connect() as c:
        it = _item(c, item_id)
        _require(c, it["list_id"], uid)
        c.execute("DELETE FROM shared_items WHERE id=?", (item_id,))
        _event(c, it["list_id"], uid, "del", it["text"])
        _bump(c, it["list_id"])


def clear_done(list_id: int, uid: int) -> int:
    with _lock, _connect() as c:
        _require(c, list_id, uid)
        n = c.execute("DELETE FROM shared_items WHERE list_id=? AND done=1", (list_id,)).rowcount
        if n:
            _event(c, list_id, uid, "clear", str(n))
            _bump(c, list_id)
        return n


# ─────────────────────────────────────────────
#  Уведомления: сводки и приглашения (рассылает бот)
# ─────────────────────────────────────────────

def remind_all(list_id, uid, request_id):
    """Queue one private nudge per active, unmuted member, including the author."""
    import re
    if not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9]{32}', request_id):
        raise ValueError('Нужен код отправки')
    reg = users()
    with _lock, closing(_connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        member = _require(c, list_id, uid)
        previous = c.execute('SELECT * FROM shared_broadcasts WHERE uid=? AND request_id=?',
                             (uid, request_id)).fetchone()
        if previous:
            if previous['list_id'] != list_id:
                raise Conflict('Эта отправка уже относится к другому списку')
            return {'recipients': previous['recipients'], 'changed': False}
        now = _now()
        last = c.execute('SELECT max(created_at) FROM shared_broadcasts WHERE list_id=?', (list_id,)).fetchone()[0]
        if last is not None and now < last + BROADCAST_COOLDOWN_SEC:
            raise ValueError('В этот список уже отправили напоминание. Повторить через минуту')
        members = c.execute("SELECT uid FROM shared_members WHERE list_id=? AND status='active' AND muted=0",
                            (list_id,)).fetchall()
        if not members:
            raise ValueError('У всех участников выключены уведомления')
        title = member['title']
        text = f"🔔 «{title}»\n{user_name(uid, reg)} напоминает: пора проверить общий список"
        for recipient in members:
            note = {'kind': 'broadcast', 'to': recipient['uid'], 'list_id': list_id, 'text': text}
            c.execute('INSERT INTO shared_deliveries(list_id,to_uid,kind,payload,created_at,next_attempt) VALUES(?,?,?,?,?,?)',
                      (list_id, recipient['uid'], 'broadcast', json.dumps(note, ensure_ascii=False), now, now))
        c.execute('INSERT INTO shared_broadcasts(list_id,uid,request_id,created_at,recipients) VALUES(?,?,?,?,?)',
                  (list_id, uid, request_id, now, len(members)))
        return {'recipients': len(members), 'changed': True}



# Scheduled full-list notifications, separate from private item reminders.
_LIST_REPEAT = {"once", "daily", "weekdays", "weekly", "monthly"}
_MAX_LIST_SCHEDULES = 20

def _list_schedule_allowed(c, row):
    creator = _member(c, row['list_id'], row['creator_uid'])
    recipient = _member(c, row['list_id'], row['to_uid'])
    return bool(creator and recipient and not creator['archived'] and
                creator['status'] == 'active' and recipient['status'] == 'active'
                and not recipient['muted'])

def create_list_schedule(list_id, uid, recipients, due_at, repeat_kind, only_open, request_id):
    if (type(recipients) is not list or not 1 <= len(recipients) <= MAX_MEMBERS
            or any(type(x) is not int or not 0 < x < 2**63 for x in recipients)
            or len(set(recipients)) != len(recipients)):
        raise ValueError('Выбери участников списка')
    if type(due_at) is not int or not 0 < due_at < 253402300799:
        raise ValueError('Выбери дату и время')
    if type(repeat_kind) is not str or repeat_kind not in _LIST_REPEAT or type(only_open) is not bool:
        raise ValueError('Некорректное расписание')
    if not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9]{32}', request_id):
        raise ValueError('Нужен код сохранения')
    with _lock, closing(_connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        _require(c, list_id, uid)
        old = c.execute('SELECT * FROM shared_list_schedules WHERE creator_uid=? AND request_id=? ORDER BY to_uid',
                        (uid, request_id)).fetchall()
        if old:
            if ([x['to_uid'] for x in old] != sorted(recipients) or
                any((x['list_id'],x['first_due'],x['repeat_kind'],x['only_open']) !=
                    (list_id,due_at,repeat_kind,int(only_open)) for x in old)):
                raise Conflict('Код сохранения уже использован для другого расписания')
            return {'ids':[x['id'] for x in old], 'changed':False}
        now = _now()
        if not now < due_at <= now + MAX_REMINDER_AHEAD_SEC:
            raise ValueError('Выбери будущее время, не дальше чем через год')
        if repeat_kind == 'weekdays' and datetime.fromtimestamp(due_at, SHARED_DAY_TZ).weekday() >= 5:
            raise ValueError('Первая дата должна быть будним днём')
        for recipient in recipients:
            if not _list_schedule_allowed(c, {'list_id':list_id,'creator_uid':uid,'to_uid':recipient}):
                raise AccessDenied('Получатель не является активным участником или отключил уведомления')
        count = c.execute("SELECT count(*) FROM shared_list_schedules WHERE creator_uid=? AND status IN ('scheduled','queued')",(uid,)).fetchone()[0]
        if count + len(recipients) > _MAX_LIST_SCHEDULES:
            raise ValueError('Не больше 20 активных отправок на пользователя')
        ids = []
        for recipient in sorted(recipients):
            # Do not allow identical active schedules, even with a new nonce.
            if c.execute("SELECT 1 FROM shared_list_schedules WHERE list_id=? AND creator_uid=? AND to_uid=? AND first_due=? AND repeat_kind=? AND status IN ('scheduled','queued')",
                         (list_id,uid,recipient,due_at,repeat_kind)).fetchone():
                raise Conflict('Такое расписание уже существует')
            ids.append(c.execute("INSERT INTO shared_list_schedules(list_id,creator_uid,to_uid,request_id,first_due,due_at,repeat_kind,only_open) VALUES(?,?,?,?,?,?,?,?)",
                                 (list_id,uid,recipient,request_id,due_at,due_at,repeat_kind,int(only_open))).lastrowid)
        return {'ids':ids,'changed':True}

def list_schedules(list_id, uid):
    reg = users()
    with _lock, closing(_connect()) as c:
        _require(c,list_id,uid)
        members = c.execute("SELECT uid,muted FROM shared_members WHERE list_id=? AND status='active' ORDER BY uid",(list_id,)).fetchall()
        rows = c.execute("SELECT id,creator_uid,to_uid,due_at,repeat_kind,only_open,status FROM shared_list_schedules WHERE list_id=? AND (creator_uid=? OR to_uid=?) AND status IN ('scheduled','queued') ORDER BY due_at,id",(list_id,uid,uid)).fetchall()
        return {'members':[{'uid':x['uid'],'name':user_name(x['uid'],reg),'muted':bool(x['muted'])} for x in members],
                'schedules':[dict(x,recipient_name=user_name(x['to_uid'],reg),creator_name=user_name(x['creator_uid'],reg)) for x in rows]}

def cancel_list_schedule(list_id, uid, schedule_id):
    with _lock, closing(_connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        _require(c,list_id,uid)
        row = c.execute("SELECT * FROM shared_list_schedules WHERE id=? AND list_id=? AND (creator_uid=? OR to_uid=?)",(schedule_id,list_id,uid,uid)).fetchone()
        if not row:
            raise NotFound('Расписание не найдено')
        return bool(c.execute("UPDATE shared_list_schedules SET status='cancelled' WHERE id=? AND status IN ('scheduled','queued')",(schedule_id,)).rowcount)

def _next_list_schedule(row, now):
    mode = row['repeat_kind']
    if mode == 'once':
        return None
    due = row['due_at']
    after = max(now,due)
    if mode in ('daily','weekly'):
        step = 86400 if mode == 'daily' else 7*86400
        return due + (int((after-due)//step)+1)*step
    first = datetime.fromtimestamp(row['first_due'],SHARED_DAY_TZ)
    cursor = datetime.fromtimestamp(after,SHARED_DAY_TZ)
    if mode == 'weekdays':
        candidate = cursor.replace(hour=first.hour,minute=first.minute,second=first.second,microsecond=0)
        if candidate <= cursor:
            candidate += timedelta(days=1)
        while candidate.weekday() >= 5:
            candidate += timedelta(days=1)
        return int(candidate.timestamp())
    if mode == 'monthly':
        year,month = cursor.year,cursor.month
        for _ in range(2):
            candidate = first.replace(year=year,month=month,day=min(first.day,calendar.monthrange(year,month)[1]))
            if candidate > cursor:
                return int(candidate.timestamp())
            month += 1
            if month == 13:
                month,year = 1,year+1
    raise ValueError('Не удалось вычислить следующее расписание')

def _queue_list_schedules(c, now):
    c.execute("UPDATE shared_list_schedules SET status='cancelled' WHERE status='queued' AND due_at<?",(now-DELIVERY_TTL_SEC,))
    rows = c.execute("SELECT * FROM shared_list_schedules WHERE status='scheduled' AND due_at<=? ORDER BY due_at,id",(now,)).fetchall()
    for row in rows:
        if not _list_schedule_allowed(c,row):
            c.execute("UPDATE shared_list_schedules SET status='cancelled' WHERE id=?",(row['id'],))
            continue
        if row['due_at'] < now-DELIVERY_TTL_SEC:
            nxt = _next_list_schedule(row,now)
            c.execute("UPDATE shared_list_schedules SET status=?,due_at=? WHERE id=?",
                      ('scheduled' if nxt else 'cancelled',nxt or row['due_at'],row['id']))
            continue
        note = {'kind':'scheduled_list','to':row['to_uid'],'list_id':row['list_id'],'schedule_id':row['id'],'due_at':row['due_at']}
        c.execute("INSERT INTO shared_deliveries(list_id,to_uid,kind,payload,created_at,next_attempt) VALUES(?,?,?,?,?,?)",
                  (row['list_id'],row['to_uid'],'scheduled_list',json.dumps(note),now,now))
        c.execute("UPDATE shared_list_schedules SET status='queued' WHERE id=?",(row['id'],))

def _scheduled_row(c, delivery):
    payload = json.loads(delivery['payload'])
    return c.execute("SELECT * FROM shared_list_schedules WHERE id=? AND list_id=? AND to_uid=? AND due_at=? AND status='queued'",
                     (payload['schedule_id'],delivery['list_id'],delivery['to_uid'],payload['due_at'])).fetchone()

def _list_schedule_text(c,row):
    lst = c.execute('SELECT title,kind FROM shared_lists WHERE id=?',(row['list_id'],)).fetchone()
    items = c.execute('SELECT text,done,quantity,unit FROM shared_items WHERE list_id=? AND (?=0 OR done=0) ORDER BY done,sort_order,created_at,id',
                      (row['list_id'],row['only_open'])).fetchall()
    text = '🔔 Напоминание об общем списке\n«'+lst['title']+'»\nНастроил: '+user_name(row['creator_uid'])+'\n'
    if not items:
        return text+'\n'+('Все пункты выполнены или список пуст.' if row['only_open'] else 'Список пуст.')
    # Leave space for the explicit truncation notice; Telegram limit is 4096.
    for index,item in enumerate(items):
        line = '\n'+('☑ ' if item['done'] else '☐ ')+item_caption(dict(item),lst['kind'])
        if len((text+line).encode('utf-16-le'))//2 > 3500:
            return text+'\n\nЕщё пунктов: '+str(len(items)-index)+'. Полный список — по кнопке ниже.'
        text += line
    return text

def _cancel_personal_reminders(c, list_id, uid=None):
    sql2 = "UPDATE shared_list_schedules SET status='cancelled' WHERE list_id=? AND status IN ('scheduled','queued')"
    args2 = [list_id]
    if uid is not None:
        sql2 += ' AND (creator_uid=? OR to_uid=?)'
        args2.extend([uid,uid])
    c.execute(sql2,args2)
    sql = "UPDATE shared_reminders SET status='cancelled' WHERE list_id=? AND status IN ('scheduled','queued')"
    args = [list_id]
    if uid is not None:
        sql += ' AND uid=?'
        args.append(uid)
    c.execute(sql, args)


def _personal_reminder_allowed(c, row):
    member = _member(c, row['list_id'], row['uid'])
    if not member or member['status'] != 'active' or member['archived']:
        return False
    if row['item_id'] is not None:
        item = c.execute("SELECT done FROM shared_items WHERE id=? AND list_id=?",
                         (row['item_id'], row['list_id'])).fetchone()
        if not item or item['done']:
            return False
    return True


def create_personal_reminder(list_id, uid, due_at, text='', item_id=None, request_id=None):
    """Private one-time reminder; repeat requests do not create extra messages."""
    import re
    if type(due_at) not in (int, float) or (type(due_at) is float and not math.isfinite(due_at)):
        raise ValueError('Выбрать дату и время')
    if item_id is not None and (type(item_id) is not int or not 1 <= item_id < 2**63):
        raise ValueError('Выбрать пункт списка')
    if not isinstance(text, str) or len(text) > 300:
        raise ValueError('Текст — до 300 символов')
    text = ' '.join(text.split())
    if not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9]{32}', request_id):
        raise ValueError('Нужен код сохранения')
    with _lock, closing(_connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        _require(c, list_id, uid)
        previous = c.execute("SELECT * FROM shared_reminders WHERE uid=? AND request_id=?",
                             (uid, request_id)).fetchone()
        if previous:
            if (previous['list_id'], previous['due_at'], previous['text'], previous['item_id']) != (list_id, due_at, text, item_id):
                raise Conflict('Эта отправка уже содержит другое напоминание')
            return {'id': previous['id'], 'status': previous['status'], 'changed': False}
        now = _now()
        if not now < due_at <= now + MAX_REMINDER_AHEAD_SEC:
            raise ValueError('Выбрать будущее время, не дальше чем через год')
        row = {'list_id': list_id, 'uid': uid, 'item_id': item_id}
        if not _personal_reminder_allowed(c, row):
            raise ValueError('Пункт удалён или уже выполнен')
        count = c.execute("SELECT count(*) FROM shared_reminders WHERE uid=? AND status IN ('scheduled','queued')",
                          (uid,)).fetchone()[0]
        if count >= MAX_PERSONAL_REMINDERS:
            raise ValueError(f'Не больше {MAX_PERSONAL_REMINDERS} ожидающих напоминаний')
        identifier = c.execute("INSERT INTO shared_reminders(list_id,uid,item_id,due_at,text,request_id,created_at) "
                               "VALUES(?,?,?,?,?,?,?)", (list_id, uid, item_id, due_at, text, request_id, now)).lastrowid
        return {'id': identifier, 'status': 'scheduled', 'changed': True}


def _reminder_summary(c, list_id, uid):
    rows = c.execute("SELECT * FROM shared_reminders WHERE list_id=? AND uid=? "
                     "AND status IN ('scheduled','queued') ORDER BY due_at,id", (list_id, uid)).fetchall()
    return [{key: row[key] for key in ('id', 'due_at', 'text', 'item_id')}
            for row in rows if _personal_reminder_allowed(c, row)]


def update_personal_reminder(list_id, uid, reminder_id, due_at, text='', item_id=None, expected=None):
    if type(due_at) not in (int, float) or not math.isfinite(due_at):
        raise ValueError('Выбрать дату и время')
    if item_id is not None and (type(item_id) is not int or not 1 <= item_id < 2**63):
        raise ValueError('Выбрать пункт списка')
    if not isinstance(text, str) or len(text) > 300:
        raise ValueError('Текст — до 300 символов')
    if not isinstance(expected, dict) or set(expected) != {'due_at', 'text', 'item_id'}:
        raise ValueError('Обновить напоминания перед редактированием')
    text = ' '.join(text.split())
    with _lock, closing(_connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        _require(c, list_id, uid)
        row = c.execute('SELECT * FROM shared_reminders WHERE id=? AND list_id=? AND uid=?',
                        (reminder_id, list_id, uid)).fetchone()
        if not row:
            raise NotFound('Напоминание не найдено')
        if row['status'] not in ('scheduled', 'queued'):
            raise Conflict('Напоминание уже отправлено или удалено')
        current = {key: row[key] for key in ('due_at', 'text', 'item_id')}
        desired = {'due_at': due_at, 'text': text, 'item_id': item_id}
        if current == desired:
            return {'id': reminder_id, 'status': row['status'], 'changed': False}
        if current != expected:
            raise Conflict('Напоминание изменено на другом устройстве. Обновить список')
        if not _now() < due_at <= _now() + MAX_REMINDER_AHEAD_SEC:
            raise ValueError('Выбрать будущее время, не дальше чем через год')
        if not _personal_reminder_allowed(c, {'list_id': list_id, 'uid': uid, 'item_id': item_id}):
            raise ValueError('Пункт удалён или уже выполнен')
        # Revoke the previous queued message and its lease before rescheduling.
        for delivery in c.execute("SELECT id,payload FROM shared_deliveries WHERE list_id=? AND to_uid=? "
                                  "AND kind='reminder' AND status='pending'", (list_id, uid)).fetchall():
            if json.loads(delivery['payload']).get('reminder_id') == reminder_id:
                c.execute("UPDATE shared_deliveries SET status='cancelled',lease='',lease_until=0 WHERE id=?", (delivery['id'],))
        c.execute("UPDATE shared_reminders SET due_at=?,text=?,item_id=?,status='scheduled' WHERE id=?",
                  (due_at, text, item_id, reminder_id))
        return {'id': reminder_id, 'status': 'scheduled', 'changed': True}


def personal_reminders(list_id, uid):
    with _lock, closing(_connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        _require(c, list_id, uid)
        rows = c.execute("SELECT r.*,i.text AS item_text FROM shared_reminders r "
                         "LEFT JOIN shared_items i ON i.id=r.item_id AND i.list_id=r.list_id "
                         "WHERE r.list_id=? AND r.uid=? AND r.status IN ('scheduled','queued') ORDER BY r.due_at,r.id",
                         (list_id, uid)).fetchall()
        result = []
        for row in rows:
            if not _personal_reminder_allowed(c, row):
                c.execute("UPDATE shared_reminders SET status='cancelled' WHERE id=?", (row['id'],))
                continue
            result.append({key: row[key] for key in ('id', 'item_id', 'item_text', 'due_at', 'text', 'status')})
        return result


def cancel_personal_reminder(list_id, uid, reminder_id):
    with _lock, closing(_connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        _require(c, list_id, uid)
        row = c.execute("SELECT * FROM shared_reminders WHERE id=? AND list_id=? AND uid=?",
                        (reminder_id, list_id, uid)).fetchone()
        if not row:
            raise NotFound('Напоминание не найдено')
        if row['status'] not in ('scheduled', 'queued'):
            return False
        c.execute("UPDATE shared_reminders SET status='cancelled' WHERE id=?", (reminder_id,))
        return True


def _queue_personal_reminders(c, now):
    c.execute("UPDATE shared_reminders SET status='cancelled' WHERE status IN ('scheduled','queued') AND due_at<?",
              (now - DELIVERY_TTL_SEC,))
    rows = c.execute("SELECT r.*,l.title,i.text AS item_text FROM shared_reminders r "
                     "JOIN shared_lists l ON l.id=r.list_id "
                     "LEFT JOIN shared_items i ON i.id=r.item_id AND i.list_id=r.list_id "
                     "WHERE r.status='scheduled' ORDER BY r.due_at,r.id").fetchall()
    for row in rows:
        if not _personal_reminder_allowed(c, row):
            c.execute("UPDATE shared_reminders SET status='cancelled' WHERE id=?", (row['id'],))
            continue
        if row['due_at'] > now:
            continue
        text = row['text'] or (f"Пора: {row['item_text']}" if row['item_id'] is not None else 'Пора проверить общий список')
        note = {'kind': 'reminder', 'to': row['uid'], 'list_id': row['list_id'], 'reminder_id': row['id'],
                'text': f"🔔 «{row['title']}»\n{text}"}
        c.execute("INSERT INTO shared_deliveries(list_id,to_uid,kind,payload,created_at,next_attempt) VALUES(?,?,?,?,?,?)",
                  (row['list_id'], row['uid'], 'reminder', json.dumps(note, ensure_ascii=False), now, now))
        c.execute("UPDATE shared_reminders SET status='queued' WHERE id=?", (row['id'],))

_ACT_MARK = {"add": "+", "done": "✓", "undone": "↺", "del": "✕"}


def render_digest(actor: str, title: str, events: list) -> str:
    parts = []
    for e in events:
        if e["action"] in _ACT_MARK:
            parts.append(f"{_ACT_MARK[e['action']]}{e['text']}")
        elif e["action"] == "clear":
            parts.append(f"убрал(а) купленное ({e['text']})")
        elif e["action"] == "join":
            parts.append("присоединился(ась) к списку")
        elif e["action"] == "leave":
            parts.append("вышел(ла) из списка")
        elif e["action"] == "edit":
            parts.append(f"✎{e['text']}")
        elif e["action"] == "rename":
            parts.append(f"название: {e['text']}")
    if len(parts) > 15:
        parts = parts[:15] + [f"…и ещё {len(parts) - 15}"]
    return f"👥 «{title}» — {actor}: " + ", ".join(parts)


def _digest_messages(actor, title, events):
    """Do not drop changes; split long bursts to fit Telegram's UTF-16 limit."""
    batch = []
    for event in events:
        candidate = batch + [event]
        text = render_digest(actor[:80], title, candidate)
        if batch and (len(candidate) > 15 or len(text.encode('utf-16-le')) // 2 > 3500):
            yield render_digest(actor[:80], title, batch)
            batch = [event]
        else:
            batch = candidate
    if batch:
        yield render_digest(actor[:80], title, batch)


def collect_notifications(now: Optional[float] = None, quiet_sec: int = DIGEST_QUIET_SEC,
                          max_wait_sec: int = DIGEST_MAX_WAIT_SEC, *,
                          durable: bool = False, limit: int = 1) -> list[dict]:
    """Готовые к отправке сообщения. Помечает события отправленными.

    Возвращает [{"kind": "invite", "to", "list_id", "title", "from_name"} |
                {"kind": "digest", "to", "list_id", "text"}].
    Приглашения — сразу. Изменения списка — одной сводкой на (список, автор),
    после 5 секунд тишины либо 30 секунд с первого ожидающего события.
    Автору свои действия не шлются; muted — пропуск.
    durable=True: сохраняет сообщения для каждого получателя и выдаёт аренду
    доставки. Бот подтверждает её только после успешного send_message.
    """
    if now is None:
        now = _now()
    reg = users()
    out = []
    with _lock, closing(_connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        evs = c.execute("SELECT e.*, l.title, l.archived FROM shared_events e "
                        "JOIN shared_lists l ON l.id=e.list_id WHERE e.sent=0 ORDER BY e.id").fetchall()
        done_ids = []
        by_list: dict[int, list] = {}
        for e in evs:
            if e["archived"]:
                done_ids.append(e["id"])
            elif e["action"] == "invite":
                m = c.execute("SELECT status FROM shared_members WHERE list_id=? AND uid=?",
                              (e["list_id"], e["target_uid"])).fetchone()
                if m and m["status"] == "invited":
                    out.append({"kind": "invite", "to": e["target_uid"], "list_id": e["list_id"],
                                "title": e["title"], "from_name": user_name(e["uid"], reg)})
                done_ids.append(e["id"])
            else:
                by_list.setdefault(e["list_id"], []).append(e)
        for lid, lst in by_list.items():
            if (now - max(x["ts"] for x in lst) < quiet_sec
                    and now - min(x["ts"] for x in lst) < max_wait_sec):
                continue                                  # объединяем короткую серию правок
            members = c.execute("SELECT uid, muted FROM shared_members WHERE list_id=? AND status='active'",
                                (lid,)).fetchall()
            by_actor: dict[int, list] = {}
            for e in lst:
                by_actor.setdefault(e["uid"], []).append(e)
            for actor, aevs in by_actor.items():
                texts = (_digest_messages(user_name(actor, reg), lst[0]["title"], aevs) if durable
                         else [render_digest(user_name(actor, reg), lst[0]["title"], aevs)])
                for text in texts:
                    for m in members:
                        if m["uid"] != actor and not m["muted"]:
                            out.append({"kind": "digest", "to": m["uid"], "list_id": lid, "text": text})
            done_ids += [x["id"] for x in lst]
        if done_ids:
            c.executemany("UPDATE shared_events SET sent=1 WHERE id=?", [(i,) for i in done_ids])
        c.execute("DELETE FROM shared_events WHERE sent=1 AND ts < ?", (now - 7 * 86400,))
        if durable:
            for note in out:
                c.execute("INSERT INTO shared_deliveries(list_id,to_uid,kind,payload,created_at,next_attempt) "
                          "VALUES(?,?,?,?,?,?)", (note['list_id'], note['to'], note['kind'],
                          json.dumps(note, ensure_ascii=False), now, now))
            _queue_personal_reminders(c, now)
            _queue_list_schedules(c, now)
            c.execute("DELETE FROM shared_deliveries WHERE created_at < ?", (now - DELIVERY_TTL_SEC,))
            out = []
            cooldown = c.execute("SELECT until_ts FROM shared_delivery_state WHERE key='rate_limit'").fetchone()
            if cooldown and now < cooldown['until_ts']:
                return out
            rows = c.execute("SELECT * FROM shared_deliveries WHERE status='pending' "
                             "AND next_attempt<=? AND lease_until<=? ORDER BY id", (now, now)).fetchall()
            for row in rows:
                if not _delivery_allowed(c, row, now):
                    _discard_delivery(c, row)
                    continue
                lease = secrets.token_urlsafe(18)
                c.execute("UPDATE shared_deliveries SET lease=?,lease_until=?,attempts=attempts+1 WHERE id=?",
                          (lease, now + DELIVERY_LEASE_SEC, row['id']))
                out.append({**json.loads(row['payload']), 'delivery_id': row['id'], 'lease': lease})
                if len(out) >= max(1, min(int(limit), 50)):
                    break
    return out


def _delivery_allowed(c, row, now=None):
    member = _member(c, row['list_id'], row['to_uid'])
    if not member or member['archived']:
        return False
    if row['kind'] == 'store_visit':
        if member['status'] != 'active' or member['muted']:
            return False
        note=json.loads(row['payload'])
        return bool(c.execute("SELECT 1 FROM shared_store_visits v JOIN shared_members a ON a.list_id=v.list_id AND a.uid=v.uid "
                              "WHERE v.session_id=? AND v.list_id=? AND v.uid=? AND v.ended_at IS NULL "
                              "AND v.expires_at>? AND a.status='active'",
                              (note['session_id'],row['list_id'],note['actor_uid'],_now() if now is None else now)).fetchone())
    if row['kind'] == 'scheduled_list':
        schedule = _scheduled_row(c,row)
        return bool(schedule and _list_schedule_allowed(c,schedule))
    if row['kind'] == 'invite':
        return member['status'] == 'invited'
    if row['kind'] == 'reminder':
        reminder = c.execute("SELECT * FROM shared_reminders WHERE id=? AND uid=? AND list_id=? AND status='queued'",
                             (json.loads(row['payload'])['reminder_id'], row['to_uid'], row['list_id'])).fetchone()
        return bool(reminder and _personal_reminder_allowed(c, reminder))
    return member['status'] == 'active' and not member['muted']


def _discard_delivery(c, row):
    if row['kind'] == 'scheduled_list':
        schedule = _scheduled_row(c,row)
        if schedule:
            c.execute("UPDATE shared_list_schedules SET status='cancelled' WHERE id=?",(schedule['id'],))
    c.execute("UPDATE shared_deliveries SET status='cancelled',lease='' WHERE id=?", (row['id'],))
    if row['kind'] == 'reminder':
        c.execute("UPDATE shared_reminders SET status='cancelled' WHERE id=? AND uid=? AND status='queued'",
                  (json.loads(row['payload'])['reminder_id'], row['to_uid']))


def claim_notifications(now=None, limit=1):
    return collect_notifications(now=now, durable=True, limit=limit)


def delivery_current(note, now=None):
    """Recheck access immediately before sending; stale workers cannot send."""
    now = _now() if now is None else now
    with _lock, closing(_connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM shared_deliveries WHERE id=? AND lease=? AND status='pending'",
                        (note['delivery_id'], note['lease'])).fetchone()
        if not row or row['lease_until'] <= now:
            return False
        if not _delivery_allowed(c, row, now):
            _discard_delivery(c, row)
            return False
        if row['kind'] == 'scheduled_list':
            note['text'] = _list_schedule_text(c,_scheduled_row(c,row))
        return True


def finish_notification(note, *, failed=False, permanent=False, retry_after=None, now=None):
    """An acknowledgement/retry applies only to the currently leased recipient."""
    now = _now() if now is None else now
    with _lock, closing(_connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM shared_deliveries WHERE id=? AND lease=? AND status='pending'",
                        (note['delivery_id'], note['lease'])).fetchone()
        if not row:
            return False
        state = 'cancelled' if permanent else ('pending' if failed else 'sent')
        delay = max(5, min(3600, 5 * 2 ** min(row['attempts'], 9)))
        if retry_after is not None:
            delay = max(delay, float(retry_after))
            c.execute("INSERT INTO shared_delivery_state(key,until_ts) VALUES('rate_limit',?) "
                      "ON CONFLICT(key) DO UPDATE SET until_ts=MAX(until_ts,excluded.until_ts)",
                      (now + delay,))
        c.execute("UPDATE shared_deliveries SET status=?,next_attempt=?,lease='',lease_until=0 WHERE id=?",
                  (state, now + delay if failed else now, row['id']))
        if row['kind'] == 'scheduled_list' and state in ('sent','cancelled'):
            schedule = _scheduled_row(c,row)
            if schedule:
                nxt = _next_list_schedule(schedule,now) if state == 'sent' else None
                c.execute("UPDATE shared_list_schedules SET status=?,due_at=? WHERE id=?",
                          ('scheduled' if nxt else state,nxt or schedule['due_at'],schedule['id']))
        if row['kind'] == 'reminder' and state in ('sent', 'cancelled'):
            c.execute("UPDATE shared_reminders SET status=? WHERE id=? AND uid=? AND status='queued'",
                      (state, json.loads(row['payload'])['reminder_id'], row['to_uid']))
        return True


def find_list(uid: int, query: str) -> Optional[int]:
    """Список по номеру (из /lists) или по началу названия, без учёта регистра."""
    q = (query or "").strip().lower()
    lists = lists_for(uid)["lists"]
    if q.isdigit() and 1 <= int(q) <= len(lists):
        return lists[int(q) - 1]["id"]
    for l in lists:
        if l["title"].lower() == q:
            return l["id"]
    for l in lists:
        if l["title"].lower().startswith(q):
            return l["id"]
    return None

