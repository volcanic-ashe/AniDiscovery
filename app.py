# app.py - AniDiscovery local web server.
# Run with: python app.py
# Opens http://localhost:8000 automatically.

import asyncio
import logging
import os
import sys
import threading
import webbrowser
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))

from database.schema  import initialize_db
from database.queries import get_all, search_by_title, filter_anime, upsert_anime

DB_PATH  = os.getenv("DB_PATH", "anidiscovery.db")
TMDB_KEY = os.getenv("TMDB_API_KEY", "")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.FileHandler(ROOT / "logs" / "anidiscovery.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("anidiscovery.app")
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

app = FastAPI(title="AniDiscovery")

# ── Scrape state ───────────────────────────────────────────────────────────────
# Shared between the FastAPI event loop (reads) and the scrape thread (writes).

_state: dict = {
    "running": False,
    "phase":   None,    # "scraping" | "saving"
    "service": None,
    "current": 0,
    "total":   0,
    "done":    False,
    "error":   None,
}
_lock = threading.Lock()

def _set(**kw) -> None:
    with _lock:
        _state.update(kw)


# ── Background scrape (runs in its own thread with its own event loop) ─────────

def _scrape_thread(service: str) -> None:
    """
    Runs the full scrape pipeline in a daemon thread so the FastAPI server
    stays responsive while the browser is doing its work.

    A fresh asyncio event loop is created here — Playwright and httpx each
    require an event loop and we must not share the server's loop.
    """
    async def _inner() -> None:
        from scrapers.tmdb   import get_poster_url

        services = ["crunchyroll", "hidive"] if service == "all" else [service]

        for svc in services:
            if svc == "crunchyroll":
                from scrapers.crunchyroll import scrape
            else:
                from scrapers.hidive import scrape

            _set(phase="scraping", service=svc, current=0, total=0)

            def progress(c: int, t: int) -> None:
                _set(current=c, total=t)

            try:
                results = await scrape(
                    email=None, password=None, progress_callback=progress
                )
            except Exception as exc:
                logger.exception("Scrape failed for %s", svc)
                _set(running=False, error=str(exc))
                return

            logger.info("%s scrape returned %d results.", svc, len(results))
            _set(phase="saving", current=0, total=len(results))

            for i, entry in enumerate(results, 1):
                _set(current=i)
                try:
                    poster_url = await get_poster_url(entry["title"], TMDB_KEY)
                    upsert_anime(
                        db_path        = DB_PATH,
                        title          = entry["title"],
                        service        = svc,
                        service_url    = entry["service_url"],
                        poster_url     = poster_url,
                        genres         = entry.get("genres", []),
                        audio_languages= entry.get("audio_languages", []),
                    )
                except Exception as exc:
                    logger.warning("Failed to save %r: %s", entry.get("title"), exc)

        _set(running=False, done=True, phase=None)
        logger.info("Scrape complete.")

    asyncio.run(_inner())


# ── API routes ─────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse((ROOT / "ui" / "index.html").read_text(encoding="utf-8"))


@app.get("/api/anime")
async def api_anime(
    search:          str = "",
    genres_include:  str = "",
    genres_exclude:  str = "",
    languages:       str = "",
) -> JSONResponse:
    gi = [g.strip() for g in genres_include.split(",")  if g.strip()]
    ge = [g.strip() for g in genres_exclude.split(",")  if g.strip()]
    la = [l.strip() for l in languages.split(",")        if l.strip()]

    # Pull base set
    if search and not gi and not la:
        rows = search_by_title(DB_PATH, search)
    elif gi or la:
        rows = filter_anime(DB_PATH, genres=gi, languages=la)
        if search:
            q = search.lower()
            rows = [r for r in rows if q in r["title"].lower()]
    else:
        rows = search_by_title(DB_PATH, search) if search else get_all(DB_PATH)

    # Exclude genres post-filter
    if ge:
        rows = [
            r for r in rows
            if not any(
                g.lower() in (r.get("genres") or "").lower()
                for g in ge
            )
        ]

    return JSONResponse(rows)


@app.get("/api/meta")
async def api_meta() -> JSONResponse:
    """Returns all unique genres and languages present in the database."""
    rows = get_all(DB_PATH)
    genres:    set[str] = set()
    languages: set[str] = set()
    for row in rows:
        for g in (row.get("genres") or "").split(","):
            if g.strip():
                genres.add(g.strip())
        for l in (row.get("audio_languages") or "").split(","):
            if l.strip():
                languages.add(l.strip())
    return JSONResponse({
        "genres":    sorted(genres,    key=str.lower),
        "languages": sorted(languages, key=str.lower),
    })


@app.post("/api/refresh")
async def api_refresh(service: str = "all") -> JSONResponse:
    with _lock:
        if _state["running"]:
            return JSONResponse({"error": "A scrape is already running."}, status_code=409)
        _state.update(running=True, done=False, error=None,
                      service=service, current=0, total=0, phase="scraping")

    thread = threading.Thread(target=_scrape_thread, args=(service,), daemon=True)
    thread.start()
    return JSONResponse({"status": "started", "service": service})


@app.get("/api/status")
async def api_status() -> JSONResponse:
    with _lock:
        return JSONResponse(dict(_state))


# ── Launch ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    (ROOT / "logs").mkdir(exist_ok=True)
    initialize_db(DB_PATH)
    logger.info("Starting AniDiscovery at http://localhost:8000")
    webbrowser.open("http://localhost:8000")
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")
