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
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

DB_PATH: Path = Path("/root/telegram_bot/Data/reminders.db")   # бот/дашборд могут переопределить
USERS_PATH: Path = Path("/root/telegram_bot/Data/users.json")

MAX_LISTS_PER_USER = 30
MAX_ITEMS_PER_LIST = 300
MAX_MEMBERS = 10
DIGEST_QUIET_SEC = 5          # короткая серия правок объединяется в одну сводку
DIGEST_MAX_WAIT_SEC = 30      # непрерывные правки не откладывают сводку бесконечно
KINDS = ("shop", "todo")

_lock = threading.Lock()


class AccessDenied(Exception):
    pass


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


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
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_shared_items_list ON shared_items(list_id);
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
"""


def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(str(DB_PATH), timeout=10)
    c.execute("PRAGMA busy_timeout=10000;")
    c.row_factory = sqlite3.Row
    return c


def init_db() -> None:
    with _lock, _connect() as c:
        c.executescript(_SCHEMA)


def _now() -> float:
    return time.time()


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


def _event(c, list_id, uid, action, text="", target=None):
    c.execute("INSERT INTO shared_events(list_id,uid,action,text,target_uid,ts) VALUES(?,?,?,?,?,?)",
              (list_id, uid, action, text[:120], target, _now()))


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
        return lid


def lists_for(uid: int) -> dict:
    """Активные списки пользователя и входящие приглашения."""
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
                 "members": [{"uid": m["uid"], "name": user_name(m["uid"], reg), "role": m["role"],
                              "status": m["status"], "me": m["uid"] == uid} for m in mem]}
            if r["status"] == "invited":
                d["invited_by"] = user_name(r["invited_by"] or r["owner_uid"], reg)
                inv.append(d)
            else:
                out.append(d)
    return {"lists": out, "invites": inv}


def list_detail(list_id: int, uid: int) -> dict:
    reg = users()
    with _lock, _connect() as c:
        m = _require(c, list_id, uid)
        lst = c.execute("SELECT id,title,kind,rev,owner_uid FROM shared_lists WHERE id=?", (list_id,)).fetchone()
        items = c.execute("SELECT id,text,done,added_by,done_by,version,updated_at FROM shared_items "
                          "WHERE list_id=? ORDER BY done, created_at, id", (list_id,)).fetchall()
        mem = c.execute("SELECT uid, role, status FROM shared_members WHERE list_id=? "
                        "ORDER BY role!='owner', joined_at", (list_id,)).fetchall()
    return {"id": lst["id"], "title": lst["title"], "kind": lst["kind"], "rev": lst["rev"],
            "role": m["role"], "muted": bool(m["muted"]),
            "members": [{"uid": x["uid"], "name": user_name(x["uid"], reg), "role": x["role"],
                         "status": x["status"], "me": x["uid"] == uid} for x in mem],
            "items": [{"id": i["id"], "text": i["text"], "done": bool(i["done"]),
                       "version": i["version"],
                       "added_by": user_name(i["added_by"], reg),
                       "done_by": user_name(i["done_by"], reg) if i["done_by"] else None}
                      for i in items]}


def list_rev(list_id: int, uid: int) -> int:
    with _lock, _connect() as c:
        _require(c, list_id, uid)
        return c.execute("SELECT rev FROM shared_lists WHERE id=?", (list_id,)).fetchone()[0]


def rename_list(list_id: int, uid: int, title: str) -> None:
    title = _clean_text(title, 60)
    with _lock, _connect() as c:
        _require(c, list_id, uid, owner=True)
        c.execute("UPDATE shared_lists SET title=? WHERE id=?", (title, list_id))
        _bump(c, list_id)


def archive_list(list_id: int, uid: int) -> None:
    with _lock, _connect() as c:
        _require(c, list_id, uid, owner=True)
        c.execute("UPDATE shared_lists SET archived=1 WHERE id=?", (list_id,))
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
        _bump(c, list_id)


# ─────────────────────────────────────────────
#  Пункты
# ─────────────────────────────────────────────

def add_items(list_id: int, uid: int, texts: list[str]) -> list[int]:
    """Добавить пункты (через запятую/перенос — несколько за раз)."""
    clean = []
    for t in texts:
        for part in str(t or "").replace("\n", ",").split(","):
            part = " ".join(part.split())
            if part:
                clean.append(_clean_text(part, 200))
    if not clean:
        raise ValueError("пустой текст")
    with _lock, _connect() as c:
        _require(c, list_id, uid)
        n = c.execute("SELECT COUNT(*) FROM shared_items WHERE list_id=?", (list_id,)).fetchone()[0]
        if n + len(clean) > MAX_ITEMS_PER_LIST:
            raise ValueError(f"не больше {MAX_ITEMS_PER_LIST} пунктов")
        ids = []
        for t in clean:
            now = _now()
            ids.append(c.execute("INSERT INTO shared_items(list_id,text,added_by,created_at,updated_at) "
                                 "VALUES(?,?,?,?,?)", (list_id, t, uid, now, now)).lastrowid)
            _event(c, list_id, uid, "add", t)
        _bump(c, list_id)
        return ids


def _item(c, item_id):
    it = c.execute("SELECT * FROM shared_items WHERE id=?", (item_id,)).fetchone()
    if not it:
        raise NotFound("пункт не найден")
    return it


def set_done(item_id: int, uid: int, done: bool) -> dict:
    """Идемпотентно: повторная отметка ничего не меняет и не шлёт уведомлений."""
    with _lock, _connect() as c:
        it = _item(c, item_id)
        _require(c, it["list_id"], uid)
        if bool(it["done"]) == bool(done):
            return {"changed": False, "version": it["version"]}
        c.execute("UPDATE shared_items SET done=?, done_by=?, updated_at=?, version=version+1 WHERE id=?",
                  (1 if done else 0, uid if done else None, _now(), item_id))
        _event(c, it["list_id"], uid, "done" if done else "undone", it["text"])
        _bump(c, it["list_id"])
        return {"changed": True, "version": it["version"] + 1}


def edit_item(item_id: int, uid: int, text: str, version: Optional[int] = None) -> int:
    text = _clean_text(text, 200)
    with _lock, _connect() as c:
        it = _item(c, item_id)
        _require(c, it["list_id"], uid)
        if version is not None and int(version) != it["version"]:
            raise Conflict("пункт уже изменили")
        c.execute("UPDATE shared_items SET text=?, updated_at=?, version=version+1 WHERE id=?",
                  (text, _now(), item_id))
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
    if len(parts) > 15:
        parts = parts[:15] + [f"…и ещё {len(parts) - 15}"]
    return f"👥 «{title}» — {actor}: " + ", ".join(parts)


def collect_notifications(now: Optional[float] = None, quiet_sec: int = DIGEST_QUIET_SEC,
                          max_wait_sec: int = DIGEST_MAX_WAIT_SEC) -> list[dict]:
    """Готовые к отправке сообщения. Помечает события отправленными.

    Возвращает [{"kind": "invite", "to", "list_id", "title", "from_name"} |
                {"kind": "digest", "to", "list_id", "text"}].
    Приглашения — сразу. Изменения списка — одной сводкой на (список, автор),
    после 5 секунд тишины либо 30 секунд с первого ожидающего события.
    Автору свои действия не шлются; muted — пропуск.
    """
    if now is None:
        now = _now()
    reg = users()
    out = []
    with _lock, _connect() as c:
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
                text = render_digest(user_name(actor, reg), lst[0]["title"], aevs)
                for m in members:
                    if m["uid"] != actor and not m["muted"]:
                        out.append({"kind": "digest", "to": m["uid"], "list_id": lid, "text": text})
            done_ids += [x["id"] for x in lst]
        if done_ids:
            c.executemany("UPDATE shared_events SET sent=1 WHERE id=?", [(i,) for i in done_ids])
        c.execute("DELETE FROM shared_events WHERE sent=1 AND ts < ?", (now - 7 * 86400,))
    return out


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
