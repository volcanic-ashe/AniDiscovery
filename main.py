# run with: python main.py --help

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

# ── Bootstrap: resolve project root and load .env ─────────────────────────────

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")

# ── Logging setup ─────────────────────────────────────────────────────────────
# Logs go to both the terminal (INFO+) and logs/anidiscovery.log (DEBUG+).

LOG_DIR = ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "anidiscovery.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
# Keep third-party loggers quieter in the terminal
logging.getLogger("playwright").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger("anidiscovery.main")

# ── Internal imports (after logging is configured) ────────────────────────────

from database.schema  import initialize_db
from database.queries import upsert_anime, search_by_title, get_all
from scrapers.tmdb    import get_poster_url


# ── Config helpers ────────────────────────────────────────────────────────────

def _require_env(key: str) -> str:
    val = os.getenv(key)
    if not val:
        logger.error("Required environment variable %s is not set in .env", key)
        sys.exit(1)
    return val


def _get_db_path() -> str:
    return os.getenv("DB_PATH", "anidiscovery.db")


# ── Output formatting ─────────────────────────────────────────────────────────

def _format_entry(row: dict) -> str:
    genres = row.get("genres") or "—"
    langs  = row.get("audio_languages") or "—"
    poster = row.get("poster_url") or "no poster"
    return (
        f"  Title:     {row['title']}\n"
        f"  Service:   {row['service']}\n"
        f"  URL:       {row['service_url']}\n"
        f"  Genres:    {genres}\n"
        f"  Languages: {langs}\n"
        f"  Poster:    {poster}\n"
    )


def _print_results(rows: list[dict], label: str) -> None:
    if not rows:
        print(f"No results for {label!r}.")
        return
    print(f"\n{len(rows)} result(s):\n")
    for row in rows:
        print(_format_entry(row))
        print("-" * 60)


# ── Scrape orchestration ──────────────────────────────────────────────────────

async def _run_scrape(service: str) -> None:
    """
    Runs the scraper(s) for the given service, fetches poster URLs from TMDB,
    and upserts every result into the database.

    Args:
        service: "crunchyroll", "hidive", or "all"
    """
    db_path    = _get_db_path()
    tmdb_key   = _require_env("TMDB_API_KEY")

    services = ["crunchyroll", "hidive"] if service == "all" else [service]
    total_saved = 0

    for svc in services:
        logger.info("Starting %s scrape (guest mode)...", svc)

        # Progress callback — printed to stdout so the user sees live updates
        def progress_callback(current: int, total: int, _svc: str = svc) -> None:
            print(f"\r[{_svc}] Progress: {current}/{total}", end="", flush=True)

        # Import and run the appropriate scraper
        if svc == "crunchyroll":
            from scrapers.crunchyroll import scrape
        else:
            from scrapers.hidive import scrape

        results = await scrape(
            email=None,
            password=None,
            progress_callback=progress_callback,
        )
        print()  # newline after the progress line

        logger.info("%s scrape returned %d results.", svc, len(results))

        # Fetch poster URLs and upsert into the database
        saved = 0
        for i, entry in enumerate(results, 1):
            print(f"\r[{svc}] Saving: {i}/{len(results)}", end="", flush=True)

            poster_url = await get_poster_url(entry["title"], tmdb_key)

            upsert_anime(
                db_path        = db_path,
                title          = entry["title"],
                service        = svc,
                service_url    = entry["service_url"],
                poster_url     = poster_url,
                genres         = entry.get("genres", []),
                audio_languages= entry.get("audio_languages", []),
            )
            saved += 1

        print()  # newline after saving line
        print(f"Done. {saved} entries saved from {svc}.")
        total_saved += saved

    if len(services) > 1:
        print(f"\nTotal across all services: {total_saved} entries saved.")


# ── CLI ───────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anidiscovery",
        description="Discover and catalogue anime from Crunchyroll and HiDive.",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--scrape",
        choices=["crunchyroll", "hidive", "all"],
        metavar="SERVICE",
        help='Scrape a service and save results. One of: crunchyroll, hidive, all',
    )
    group.add_argument(
        "--search",
        metavar="TITLE",
        help='Search the database for titles containing TITLE.',
    )
    group.add_argument(
        "--list-all",
        action="store_true",
        help='List every entry in the database.',
    )
    return parser


def main() -> None:
    parser = _build_parser()
    args   = parser.parse_args()
    db_path = _get_db_path()

    # Ensure the database exists before any operation
    initialize_db(db_path)

    if args.scrape:
        asyncio.run(_run_scrape(args.scrape))

    elif args.search:
        rows = search_by_title(db_path, args.search)
        _print_results(rows, args.search)

    elif args.list_all:
        rows = get_all(db_path)
        _print_results(rows, "all")


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(0)
    except Exception:
        logger.exception("Fatal error — see logs/anidiscovery.log for details.")
        sys.exit(1)
