# scrapers/tmdb.py - TMDB API poster art lookup.
# Key function:
#   async get_poster_url(title: str, api_key: str) -> str | None
# Queries api.themoviedb.org/3/search/tv and returns a w500 poster URL.
# Returns None if no match found or request fails.

import asyncio
import logging

import httpx

logger = logging.getLogger(__name__)

_SEARCH_URL  = "https://api.themoviedb.org/3/search/tv"
_POSTER_BASE = "https://image.tmdb.org/t/p/w500"
_TIMEOUT     = 10.0  # seconds before a request is considered stalled


async def get_poster_url(title: str, api_key: str) -> str | None:
    """
    Searches TMDB for a TV series matching `title` and returns a poster URL.

    Uses the first result returned by TMDB. If the show has no poster, or if
    the search returns no results, or if the request fails for any reason,
    returns None so the caller can continue without crashing.

    Args:
        title:   The anime series title to search for.
        api_key: A TMDB v3 API key (read from .env via config.py at runtime).

    Returns:
        A full HTTPS poster URL at w500 resolution, or None.
    """
    params = {
        "api_key":  api_key,
        "query":    title,
        "language": "en-US",
        "page":     1,
    }

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            response = await client.get(_SEARCH_URL, params=params)
            response.raise_for_status()
            data = response.json()

    except httpx.TimeoutException:
        logger.warning("TMDB timed out searching for '%s'.", title)
        return None
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "TMDB returned HTTP %d for '%s': %s",
            exc.response.status_code, title, exc,
        )
        return None
    except httpx.RequestError as exc:
        logger.warning("TMDB request error for '%s': %s", title, exc)
        return None

    results = data.get("results", [])

    if not results:
        logger.debug("No TMDB results for '%s'.", title)
        return None

    # Log what TMDB matched so mismatches are easy to spot in the log file.
    best = results[0]
    logger.debug(
        "TMDB matched '%s' → '%s' (id=%s).",
        title, best.get("name"), best.get("id"),
    )

    poster_path = best.get("poster_path")
    if not poster_path:
        logger.debug("No poster_path in TMDB result for '%s'.", title)
        return None

    return f"{_POSTER_BASE}{poster_path}"


# ── Sanity check when run directly ────────────────────────────────────────────

if __name__ == "__main__":
    import os
    import sys

    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.DEBUG, format="%(levelname)s: %(message)s")

    api_key = os.getenv("TMDB_API_KEY")
    if not api_key:
        print("Error: TMDB_API_KEY is not set. Add it to your .env file.")
        sys.exit(1)

    test_titles = [
        "Cowboy Bebop",               # should find a poster
        "Made in Abyss",              # should find a poster
        "My Hero Academia",           # should find a poster
        "XYZZY Title That Does Not Exist 99999",  # should return None gracefully
    ]

    async def run_tests() -> None:
        print(f"\nTesting {len(test_titles)} titles against TMDB...\n")
        passed = 0
        for title in test_titles:
            url = await get_poster_url(title, api_key)
            status = "OK  " if url else "NONE"
            print(f"  [{status}] {title}")
            if url:
                print(f"         {url}")
            passed += 1

        print(f"\n{passed}/{len(test_titles)} titles processed without errors.")
        print("(NONE is expected for the last title — that is the correct behaviour.)")

    asyncio.run(run_tests())
