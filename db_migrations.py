"""Database schema versioning and migration system."""
import sqlite3
import logging
from pathlib import Path

log = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent / "Data" / "reminders.db"

def _ensure_migrations_table():
    """Create _migrations table if not exists."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _migrations (
            id INTEGER PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()

def _get_applied_migrations() -> set[str]:
    """Get list of already-applied migrations."""
    _ensure_migrations_table()
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.execute("SELECT name FROM _migrations")
        applied = {row[0] for row in cursor.fetchall()}
        conn.close()
        return applied
    except Exception as e:
        log.warning(f"Could not read applied migrations: {e}")
        return set()

def _record_migration(name: str):
    """Record that a migration was applied."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("INSERT INTO _migrations (name) VALUES (?)", (name,))
        conn.commit()
    finally:
        conn.close()

# ============ MIGRATIONS ============

def migration_001_create_migrations_table():
    """Initial: Create _migrations table."""
    _ensure_migrations_table()
    log.info("Migration 001: _migrations table ensured")

def migration_002_schema_baseline():
    """Baseline: Ensure all essential tables exist (idempotent)."""
    conn = sqlite3.connect(DB_PATH)
    try:
        # Just verify reminders table exists (it should from old setup)
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='reminders'"
        )
        if not cursor.fetchone():
            log.warning("reminders table missing — creating")
            conn.execute("""
                CREATE TABLE reminders (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER,
                    text TEXT,
                    remind_at INTEGER,
                    geo_lat REAL,
                    geo_lon REAL,
                    geo_radius INTEGER,
                    geo_triggered INTEGER DEFAULT 0,
                    created_at INTEGER
                )
            """)
        conn.commit()
        log.info("Migration 002: Schema baseline verified")
    finally:
        conn.close()

def migration_003_add_checklist():
    """Add checklist column to reminders (JSON array of {t, d} items)."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(reminders)").fetchall()]
        if "checklist" not in cols:
            conn.execute("ALTER TABLE reminders ADD COLUMN checklist TEXT")
            conn.commit()
            log.info("Migration 003: checklist column added")
        else:
            log.info("Migration 003: checklist column already exists")
    finally:
        conn.close()


# ============ RUNNER ============

MIGRATIONS = [
    ("001_create_migrations_table", migration_001_create_migrations_table),
    ("002_schema_baseline", migration_002_schema_baseline),
    ("003_add_checklist", migration_003_add_checklist),
]

def apply_migrations():
    """Apply any pending migrations."""
    applied = _get_applied_migrations()
    
    for name, func in MIGRATIONS:
        if name in applied:
            continue
        
        try:
            log.info(f"Applying migration: {name}")
            func()
            _record_migration(name)
            log.info(f"✓ Migration {name} applied")
        except Exception as e:
            log.error(f"✗ Migration {name} failed: {e}")
            raise
    
    if not applied:
        log.info(f"✓ All {len(MIGRATIONS)} migrations applied (fresh start)")
    else:
        pending = len([m for m, _ in MIGRATIONS if m not in applied])
        if pending == 0:
            log.info("✓ No pending migrations")
        else:
            log.info(f"✓ {pending} migration(s) applied")

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    apply_migrations()
