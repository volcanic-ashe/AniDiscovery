# database/queries.py - All read/write query functions for the anime table.
# Key functions:
#   upsert_anime(db_path, title, service, service_url, poster_url, genres, audio_languages)
#   search_by_title(db_path, query) -> list[dict]
#   filter_anime(db_path, genres, languages) -> list[dict]
#   get_all(db_path) -> list[dict]

import logging
import sqlite3

logger = logging.getLogger(__name__)


# ── Connection helper ─────────────────────────────────────────────────────────

def _connect(db_path: str) -> sqlite3.Connection:
    """
    Opens a connection with row_factory set so rows come back as dict-like
    objects, and WAL mode enabled for better read/write concurrency.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def _rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict]:
    """Converts a list of sqlite3.Row objects to plain Python dicts."""
    return [dict(row) for row in rows]


# ── Write ─────────────────────────────────────────────────────────────────────

def upsert_anime(
    db_path: str,
    title: str,
    service: str,
    service_url: str,
    poster_url: str | None,
    genres: list[str],
    audio_languages: list[str],
) -> None:
    """
    Inserts a new anime record, or updates the existing one if a row with
    the same title + service already exists.

    genres and audio_languages are stored as comma-separated strings.

    Args:
        db_path:         Path to the SQLite database file.
        title:           Series title.
        service:         "crunchyroll" or "hidive".
        service_url:     URL to the show's page on the service.
        poster_url:      URL to the poster image (from TMDB), or None.
        genres:          List of genre strings e.g. ["Action", "Comedy"].
        audio_languages: List of language strings e.g. ["Japanese", "English"].
    """
    genres_str    = ", ".join(g.strip() for g in genres          if g.strip())
    languages_str = ", ".join(l.strip() for l in audio_languages if l.strip())

    with _connect(db_path) as conn:
        existing = conn.execute(
            "SELECT id FROM anime WHERE title = ? AND service = ?",
            (title, service),
        ).fetchone()

        if existing:
            conn.execute(
                """
                UPDATE anime
                SET service_url     = ?,
                    poster_url      = ?,
                    genres          = ?,
                    audio_languages = ?,
                    last_updated    = CURRENT_TIMESTAMP
                WHERE title = ? AND service = ?
                """,
                (service_url, poster_url, genres_str, languages_str, title, service),
            )
            logger.debug("Updated:  %s (%s)", title, service)
        else:
            conn.execute(
                """
                INSERT INTO anime
                    (title, service, service_url, poster_url, genres, audio_languages)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (title, service, service_url, poster_url, genres_str, languages_str),
            )
            logger.debug("Inserted: %s (%s)", title, service)

        conn.commit()


# ── Read ──────────────────────────────────────────────────────────────────────

def get_all(db_path: str) -> list[dict]:
    """
    Returns every row in the anime table, ordered alphabetically by title.

    Args:
        db_path: Path to the SQLite database file.

    Returns:
        List of dicts, one per row. Empty list if the table has no rows.
    """
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM anime ORDER BY title COLLATE NOCASE ASC"
        ).fetchall()

    logger.debug("get_all returned %d rows.", len(rows))
    return _rows_to_dicts(rows)


def search_by_title(db_path: str, query: str) -> list[dict]:
    """
    Returns all rows where the title contains `query` (case-insensitive),
    ordered alphabetically.

    Args:
        db_path: Path to the SQLite database file.
        query:   Substring to search for in the title field.

    Returns:
        List of matching dicts. Empty list if nothing matches.
    """
    pattern = f"%{query.strip()}%"

    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM anime
            WHERE title LIKE ? COLLATE NOCASE
            ORDER BY title COLLATE NOCASE ASC
            """,
            (pattern,),
        ).fetchall()

    logger.debug("search_by_title('%s') returned %d rows.", query, len(rows))
    return _rows_to_dicts(rows)


def filter_anime(
    db_path: str,
    genres: list[str] | None = None,
    languages: list[str] | None = None,
) -> list[dict]:
    """
    Returns rows matching ALL of the given genres AND ANY of the given
    languages. Multiple genres use AND (show must have every selected genre);
    multiple languages use OR (show needs at least one selected language).

    Because genres and audio_languages are stored as comma-separated strings,
    each filter term is matched with a LIKE '%term%' check.

    Args:
        db_path:   Path to the SQLite database file.
        genres:    Optional list of genre strings to filter by (AND logic).
        languages: Optional list of language strings to filter by (OR logic).

    Returns:
        List of matching dicts, ordered by title. Returns get_all() result
        if both filter lists are empty or None.
    """
    # Normalise: treat empty lists the same as None
    genres    = [g.strip() for g in genres    if g.strip()] if genres    else []
    languages = [l.strip() for l in languages if l.strip()] if languages else []

    if not genres and not languages:
        return get_all(db_path)

    clauses: list[str] = []
    params:  list[str] = []

    if genres:
        # AND: every selected genre must appear in the genres field
        genre_clauses = " AND ".join("genres LIKE ? COLLATE NOCASE" for _ in genres)
        clauses.append(f"({genre_clauses})")
        params.extend(f"%{g}%" for g in genres)

    if languages:
        # OR: at least one selected language must appear in the languages field
        lang_clauses = " OR ".join("audio_languages LIKE ? COLLATE NOCASE" for _ in languages)
        clauses.append(f"({lang_clauses})")
        params.extend(f"%{l}%" for l in languages)

    sql = (
        "SELECT * FROM anime WHERE "
        + " AND ".join(clauses)
        + " ORDER BY title COLLATE NOCASE ASC"
    )

    with _connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()

    logger.debug(
        "filter_anime(genres=%s, languages=%s) returned %d rows.",
        genres, languages, len(rows),
    )
    return _rows_to_dicts(rows)


# ── Sanity check when run directly ────────────────────────────────────────────

if __name__ == "__main__":
    import os
    import tempfile
    from database.schema import initialize_db

    logging.basicConfig(level=logging.DEBUG, format="%(levelname)s: %(message)s")

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        tmp = f.name

    try:
        initialize_db(tmp)

        print("\n-- Inserting test records --")
        upsert_anime(tmp, "Cowboy Bebop",    "crunchyroll", "https://cr.com/cowboy-bebop",
                     "https://tmdb.org/poster1.jpg", ["Action", "Sci-Fi"], ["Japanese", "English"])
        upsert_anime(tmp, "My Hero Academia", "crunchyroll", "https://cr.com/mha",
                     "https://tmdb.org/poster2.jpg", ["Action", "Comedy"], ["Japanese"])
        upsert_anime(tmp, "Made in Abyss",    "hidive",       "https://hidive.com/mia",
                     None,                             ["Adventure", "Sci-Fi"], ["Japanese"])

        print("\n-- get_all --")
        for row in get_all(tmp):
            print(row["title"], "|", row["service"], "|", row["genres"])

        print("\n-- search_by_title('abyss') --")
        for row in search_by_title(tmp, "abyss"):
            print(row["title"])

        print("\n-- filter_anime(genres=['Sci-Fi']) --")
        for row in filter_anime(tmp, genres=["Sci-Fi"]):
            print(row["title"], "|", row["genres"])

        print("\n-- filter_anime(languages=['English']) --")
        for row in filter_anime(tmp, languages=["English"]):
            print(row["title"], "|", row["audio_languages"])

        print("\n-- filter_anime(genres=['Action'], languages=['English']) --")
        for row in filter_anime(tmp, genres=["Action"], languages=["English"]):
            print(row["title"])

        print("\n-- upsert update (Cowboy Bebop poster_url change) --")
        upsert_anime(tmp, "Cowboy Bebop", "crunchyroll", "https://cr.com/cowboy-bebop",
                     "https://tmdb.org/UPDATED.jpg", ["Action", "Sci-Fi"], ["Japanese", "English"])
        updated = search_by_title(tmp, "Cowboy Bebop")[0]
        assert updated["poster_url"] == "https://tmdb.org/UPDATED.jpg", "Upsert update failed"
        print("Upsert update confirmed.")

        print("\nAll checks passed.")
    finally:
        # WAL mode creates -wal and -shm sidecar files that Windows keeps
        # locked until the connection is explicitly checkpointed and the
        # journal mode is switched back to DELETE (which removes the sidecars).
        try:
            with sqlite3.connect(tmp) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.execute("PRAGMA journal_mode=DELETE;")
        except Exception:
            pass

        for suffix in ("", "-wal", "-shm"):
            path = tmp + suffix
            if os.path.exists(path):
                try:
                    os.unlink(path)
                except PermissionError:
                    pass  # best-effort; OS will clean up the temp dir eventually
