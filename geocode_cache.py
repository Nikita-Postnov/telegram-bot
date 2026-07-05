"""geocode_cache.py — SQLite-кэш для Photon и ORS API.

TTL:
  photon: 30 дней (OSM редко меняется)
  ors:    1 день  (routing зависит от трафика — освежаем чаще)

Все исключения проглатываются — кэш-фейл не должен ломать /route."""
import json
import logging
import sqlite3
import time
from pathlib import Path

log = logging.getLogger(__name__)

DB_PATH = Path("/root/telegram_bot/Data/reminders.db")

_DEFAULT_TTL = 86400
TTL = {
    "photon": 30 * 86400,
    "ors":    1 * 86400,
    "pelias": 30 * 86400,
    "dadata_fwd": 30 * 86400,
}

_initialized = False


def _connect():
    """Возвращает SQLite connection с явным WAL + busy_timeout=5s.

    Это избегает race-condition с db.py / places_addon когда несколько
    модулей одновременно пишут в reminders.db."""
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _init():
    global _initialized
    if _initialized:
        return
    try:
        with _connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS geocode_cache (
                    kind TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY (kind, cache_key)
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gc_created ON geocode_cache(created_at)"
            )
            conn.commit()
        _initialized = True
        log.info("geocode_cache initialized")
    except Exception as e:
        log.warning("geocode_cache init failed: %r", e)


def get(kind: str, key: str):
    """Возвращает кешированное значение или None если нет/протухло."""
    _init()
    ttl = TTL.get(kind, 86400)
    cutoff = int(time.time()) - ttl
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT result_json FROM geocode_cache "
                "WHERE kind = ? AND cache_key = ? AND created_at >= ?",
                (kind, key, cutoff),
            ).fetchone()
        if not row:
            return None
        return json.loads(row[0])
    except Exception as e:
        log.warning("geocode_cache get(%s, %s) failed: %r", kind, key[:40], e)
        return None


def put(kind: str, key: str, value) -> None:
    """Сохраняет значение. Тихо игнорирует ошибки."""
    _init()
    try:
        payload = json.dumps(value, ensure_ascii=False)
    except Exception as e:
        log.warning("geocode_cache put serialize failed: %r", e)
        return
    now = int(time.time())
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO geocode_cache "
                "(kind, cache_key, result_json, created_at) VALUES (?, ?, ?, ?)",
                (kind, key, payload, now),
            )
            conn.commit()
    except Exception as e:
        log.warning("geocode_cache put(%s) failed: %r", kind, e)


def purge_expired() -> int:
    """Удаляет просроченные записи. Возвращает число удалённых."""
    _init()
    now = int(time.time())
    deleted = 0
    try:
        with _connect() as conn:
            kinds = [r[0] for r in conn.execute(
                "SELECT DISTINCT kind FROM geocode_cache").fetchall()]
            for kind in kinds:
                ttl = TTL.get(kind, _DEFAULT_TTL)
                cutoff = now - ttl
                cur = conn.execute(
                    "DELETE FROM geocode_cache WHERE kind = ? AND created_at < ?",
                    (kind, cutoff),
                )
                deleted += cur.rowcount
            conn.commit()
    except Exception as e:
        log.warning("geocode_cache purge failed: %r", e)
    return deleted


def stats() -> dict:
    """Статистика по кэшу: count, oldest_ts, newest_ts per kind."""
    _init()
    result = {}
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT kind, COUNT(*), MIN(created_at), MAX(created_at) "
                "FROM geocode_cache GROUP BY kind"
            ).fetchall()
        for kind, count, oldest, newest in rows:
            result[kind] = {"count": count, "oldest": oldest, "newest": newest}
    except Exception as e:
        log.warning("geocode_cache stats failed: %r", e)
    return result
