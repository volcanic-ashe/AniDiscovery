# database/schema.py - Creates and migrates the SQLite database.
# Key functions:
#   initialize_db(db_path: str)  - creates tables if they don't exist
#   reset_db(db_path: str)       - drops and recreates all tables

import logging
import sqlite3

logger = logging.getLogger(__name__)

# ── SQL ───────────────────────────────────────────────────────────────────────

_CREATE_ANIME_TABLE = """
CREATE TABLE IF NOT EXISTS anime (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    title            TEXT      NOT NULL,
    service          TEXT      NOT NULL,
    service_url      TEXT      NOT NULL,
    poster_url       TEXT,
    genres           TEXT,
    audio_languages  TEXT,
    last_updated     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

_DROP_ANIME_TABLE = "DROP TABLE IF EXISTS anime;"

# Enforce that service is only ever one of the two known values.
_CREATE_SERVICE_CHECK = """
CREATE TRIGGER IF NOT EXISTS check_service_value
BEFORE INSERT ON anime
BEGIN
    SELECT RAISE(ABORT, 'service must be crunchyroll or hidive')
    WHERE NEW.service NOT IN ('crunchyroll', 'hidive');
END;
"""

# ── Public API ────────────────────────────────────────────────────────────────

def initialize_db(db_path: str) -> None:
    """
    Connects to the SQLite database at db_path and creates the anime table
    and supporting triggers if they do not already exist.
    Safe to call multiple times — will not overwrite existing data.

    Args:
        db_path: Path to the .db file. Will be created if it doesn't exist.
    """
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")   # faster concurrent reads
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute(_CREATE_ANIME_TABLE)
        conn.execute(_CREATE_SERVICE_CHECK)
        conn.commit()

    logger.info("Database initialized at: %s", db_path)


def reset_db(db_path: str) -> None:
    """
    Drops the anime table and all associated triggers, then recreates them.
    WARNING: all existing data will be permanently deleted.

    Args:
        db_path: Path to the .db file.
    """
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TRIGGER IF EXISTS check_service_value;")
        conn.execute(_DROP_ANIME_TABLE)
        conn.commit()

    logger.warning("Database reset — all anime records deleted: %s", db_path)
    initialize_db(db_path)


# ── Quick sanity check when run directly ──────────────────────────────────────

if __name__ == "__main__":
    import os
    import tempfile

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        tmp = f.name

    try:
        print("Testing initialize_db...")
        initialize_db(tmp)

        print("Testing idempotency (calling initialize_db a second time)...")
        initialize_db(tmp)

        print("Testing reset_db...")
        reset_db(tmp)

        print("All checks passed.")
    finally:
        os.unlink(tmp)
