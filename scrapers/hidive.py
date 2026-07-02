# scrapers/hidive.py - Scraper for HiDive using Playwright + stealth.
# Key function:
#   async scrape(email, password, progress_callback) -> list[dict]
# Returns dicts with keys: title, service_url, genres, audio_languages
#
# ── How this works ────────────────────────────────────────────────────────────
# HiDive is built on the DICE/imggaming platform. The full-catalogue grid at
# /grid?gridviewconfigid=266043db-... renders ~241 series cards with NO href
# attributes — navigation is driven by React click handlers.
#
# URL strategy (confirmed working):
#   Each card exposes a series ID in data-testid="card-container-SERIES#1049".
#   https://www.hidive.com/series/{id} is a valid redirect URL — HiDive
#   resolves it to the canonical season page e.g.:
#     /series/1049  →  /season/19078?seriesId=1049
#   Playwright follows redirects automatically, so we navigate to /series/{id},
#   then read page.url to get the canonical URL which we store in the database.
#
# Season page metadata lives in [data-testid*="mapped-text-block"] elements:
#   "Audios: Japanese, English"  → audio_languages (split after colon)
#   "Comedy" / "Fantasy"         → genres
#   "TV-MA" / "TV-14" etc.       → also added to genres (filterable in UI)
#   "Subtitles: ..."             → skipped
#   "Original Premiere: ..."     → skipped
#
# ── If it stops working ───────────────────────────────────────────────────────
# 1. Set HEADLESS = False and run the smoke test.
# 2. Check the "Series" nav link on hidive.com for a new gridviewconfigid.
# 3. If /series/{id} redirects stop working, set HEADLESS=False and manually
#    check what https://www.hidive.com/series/1049 does in the browser.
# ─────────────────────────────────────────────────────────────────────────────

import asyncio
import logging
import re

from bs4 import BeautifulSoup
from typing import Callable

from playwright.async_api import (
    BrowserContext,
    Page,
    TimeoutError as PlaywrightTimeout,
    async_playwright,
)
from playwright_stealth import Stealth

logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────

_BASE_URL   = "https://www.hidive.com"
_BROWSE_URL = (
    "https://www.hidive.com/grid"
    "?gridviewconfigid=266043db-02a8-4646-82bc-9da24127ccdc"
)
_LOGIN_URL  = "https://www.hidive.com/account/login"
_CARD_SEL   = '[data-testid^="card-container-SERIES#"]'
_RATINGS    = {"TV-MA", "TV-14", "TV-PG", "TV-Y7", "TV-G", "R", "PG-13", "PG", "G"}
_TAG_NOISE  = {"", "episodes", "related content", "add to watchlist"}
_DATE_RE        = re.compile(r"original premiere", re.IGNORECASE)
# Matches season/collection labels that appear as tags but are not genres
_SEASON_LABEL_RE = re.compile(
    r"^(season\s+\d+|ova|special|specials|movie|movies|part\s+\d+)$",
    re.IGNORECASE,
)

_PAGE_DELAY  = 2.0
_NAV_TIMEOUT = 45_000
_SEL_TIMEOUT = 5_000
_SCROLL_WAIT = 1.0
_MAX_STALLS  = 4
HEADLESS     = True
_CONCURRENCY = 3


# ── Resource blocking ─────────────────────────────────────────────────────────

async def _block_resources(page: Page) -> None:
    """Abort images, media, fonts, and stylesheets — only metadata needed.
    Use for the catalogue grid page only, not for series pages."""
    async def _h(route):
        if route.request.resource_type in {"image", "media", "font", "stylesheet"}:
            await route.abort()
        else:
            await route.continue_()
    await page.route("**/*", _h)


async def _block_resources_light(page: Page) -> None:
    """Abort images and media only — keeps CSS and fonts so React renders
    correctly and the DICE platform's environment checks pass.
    Used for /series/{id} enrichment pages where the redirect requires
    a functioning React app."""
    async def _h(route):
        if route.request.resource_type in {"image", "media"}:
            await route.abort()
        else:
            await route.continue_()
    await page.route("**/*", _h)


# ── Infinite scroll ───────────────────────────────────────────────────────────

async def _scroll_to_load_all(page: Page) -> int:
    """
    Scrolls the grid page until no new SERIES cards appear across
    _MAX_STALLS consecutive scrolls. Returns the final card count.
    """
    prev = stall = 0
    while stall < _MAX_STALLS:
        count: int = await page.evaluate(
            f"() => document.querySelectorAll('{_CARD_SEL}').length"
        )
        if count > prev:
            logger.debug("Scroll: %d cards (+%d).", count, count - prev)
            prev = count
            stall = 0
        else:
            stall += 1
        await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(_SCROLL_WAIT)
    logger.info("Scroll complete — %d series cards.", prev)
    return prev


# ── Series list ───────────────────────────────────────────────────────────────

async def _get_series_list(page: Page) -> list[dict]:
    """
    Navigates to the HiDive Series grid, scrolls to load all cards, then
    extracts series IDs and titles from the DOM.

    Service URLs are constructed as https://www.hidive.com/series/{id}.
    HiDive redirects these to the canonical /season/{id}?seriesId={id} URL;
    page.goto() follows the redirect and we update service_url after navigation
    inside _enrich_from_season_page.

    Returns one dict per unique show title.
    """
    logger.info("Loading HiDive catalogue: %s", _BROWSE_URL)
    try:
        await page.goto(_BROWSE_URL, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)
        await page.wait_for_selector(_CARD_SEL, timeout=_SEL_TIMEOUT)
    except PlaywrightTimeout:
        logger.error(
            "No series cards found. The gridviewconfigid may have changed — "
            "check the 'Series' nav link on hidive.com. Try HEADLESS=False."
        )
        return []
    except Exception as exc:
        logger.error("Navigation error on catalogue page: %s", exc)
        return []

    await _scroll_to_load_all(page)

    raw: list[dict] = await page.evaluate(f"""
        () => [...document.querySelectorAll('{_CARD_SEL}')].map(card => {{
            const m  = (card.getAttribute('data-testid') || '').match(/SERIES#(\\d+)/);
            const el = card.querySelector('[dir="auto"]');
            return {{
                id:    m  ? m[1]                  : '',
                title: el ? el.textContent.trim() : '',
            }};
        }}).filter(x => x.id && x.title)
    """)

    # Deduplicate by title — same show may appear multiple times if it has
    # multiple seasons, each with its own card.
    seen:    set[str]   = set()
    results: list[dict] = []
    for item in raw:
        if item["title"] not in seen:
            seen.add(item["title"])
            results.append({
                "title":       item["title"],
                # /series/{id} is a confirmed redirect to the canonical season URL.
                # We navigate here and update service_url to page.url after redirect.
                "service_url": f"{_BASE_URL}/series/{item['id']}",
                "genres":          [],
                "audio_languages": [],
            })

    logger.info("Found %d unique series.", len(results))
    return results


# ── Season page enrichment ────────────────────────────────────────────────────

async def _enrich_from_season_page(page: Page, entry: dict) -> dict:
    """
    Navigates to the series redirect URL, follows HiDive's redirect to the
    canonical /season/ page, updates service_url to the resolved URL, then
    reads metadata from [data-testid*="mapped-text-block"] tag elements.

    Tag parsing rules (confirmed from DOM inspection of Peter Grill):
      "Audios: Japanese, English"  → audio_languages (split on comma after colon)
      "Subtitles: English"         → skipped
      "Comedy" / "Fantasy"         → genres
      "TV-MA"                      → genres (filterable in UI like any genre)
      "Original Premiere: ..."     → skipped
    """
    url = entry["service_url"]
    try:
        # Step 1: Navigate to /series/{id} solely to resolve the redirect.
        # The DICE platform does a client-side React redirect to the canonical
        # /season/{id}?seriesId={id} URL. We only need page.url after this.
        await page.goto(url, wait_until="load", timeout=_NAV_TIMEOUT)

        if "/season/" not in page.url:
            try:
                await page.wait_for_url(
                    lambda u: "/season/" in u,
                    timeout=15_000,
                )
            except PlaywrightTimeout:
                logger.warning(
                    "Redirect never fired from %s — current URL: %s",
                    url, page.url,
                )

        canonical_url = page.url
        entry["service_url"] = canonical_url

        # Step 2: Navigate DIRECTLY to the canonical URL.
        # The first load via redirect leaves the DICE platform in a partially
        # initialised state — content is "uncached" and metadata tags never
        # render. Navigating directly to the canonical URL (the equivalent of
        # what Ctrl+R does in the browser once the redirect has landed)
        # triggers a proper full page load with all content populated.
        if canonical_url != url:
            await page.goto(canonical_url, wait_until="load", timeout=_NAV_TIMEOUT)

        # HiDive has no h1/h2 — wait directly for the metadata tags.
        # These are the elements we actually need and are confirmed present.
        await page.wait_for_selector(
            '[data-testid*="mapped-text-block"]', timeout=_SEL_TIMEOUT
        )
    except PlaywrightTimeout:
        logger.warning("Timed out loading: %s (now at %s)", url, page.url)
        return entry
    except Exception as exc:
        logger.warning("Error loading %s: %s", url, exc)
        return entry

    tags: list[str] = []
    try:
        html = await page.content()
        soup = BeautifulSoup(html, "lxml")
        pattern = re.compile(
            r"^elements\[0\]-content\[0\]-tags\[\d+\]-mapped-text-block$"
        )
        tags = [
            el.get_text(strip=True)
            for el in soup.find_all(attrs={"data-testid": pattern})
            if el.get_text(strip=True)
        ]
        logger.debug("Tags from page.content(): %s", tags)
    except Exception as exc:
        logger.warning("Failed to parse content for %s: %s", page.url, exc)

    genres:          list[str] = []
    audio_languages: list[str] = []

    for tag in tags:
        tl = tag.lower()

        if tl in _TAG_NOISE or _DATE_RE.search(tag) or _SEASON_LABEL_RE.match(tl):
            continue

        if tl.startswith("audios:"):
            # "Audios: Japanese, English"  →  ["Japanese", "English"]
            audio_languages = [
                l.strip() for l in tag.split(":", 1)[1].split(",") if l.strip()
            ]
        elif tl.startswith("subtitles:"):
            pass  # subtitle language info — not needed
        elif tag.upper() in _RATINGS:
            genres.append(tag.upper())  # TV-MA, TV-14, etc.
        elif len(tag) < 60:
            genres.append(tag)

    if not entry["genres"]:
        entry["genres"] = genres
    if not entry["audio_languages"]:
        entry["audio_languages"] = audio_languages

    logger.debug(
        "Enriched: %s  genres=%s  langs=%s",
        entry["title"], entry["genres"], entry["audio_languages"],
    )
    return entry


# ── Login ─────────────────────────────────────────────────────────────────────

async def _login(page: Page, email: str, password: str) -> bool:
    logger.info("Logging in to HiDive as %s ...", email)
    try:
        await page.goto(_LOGIN_URL, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)
        for sel in ("input[name='Email']", "input[type='email']", "#Email"):
            try:
                await page.fill(sel, email, timeout=5_000)
                break
            except Exception:
                continue
        for sel in ("input[name='Password']", "input[type='password']", "#Password"):
            try:
                await page.fill(sel, password, timeout=5_000)
                break
            except Exception:
                continue
        for sel in ("button[type='submit']", "input[type='submit']"):
            try:
                await page.click(sel, timeout=5_000)
                break
            except Exception:
                continue
        await page.wait_for_url(lambda u: "login" not in u.lower(), timeout=15_000)
        logger.info("HiDive login successful.")
        return True
    except PlaywrightTimeout:
        logger.warning("Login timed out — continuing as guest.")
        return False
    except Exception as exc:
        logger.warning("Login failed (%s) — continuing as guest.", exc)
        return False


# ── Public API ────────────────────────────────────────────────────────────────

async def scrape(
    email:             str | None                        = None,
    password:          str | None                        = None,
    progress_callback: Callable[[int, int], None] | None = None,
) -> list[dict]:
    """
    Scrapes the full HiDive anime catalogue (~241 series as of June 2026).

    Navigates to the Series grid, scrolls to load all cards, then visits
    each series page concurrently (via /series/{id} redirect) to resolve
    the canonical URL and extract genres and audio languages.

    TV-MA and other content ratings are included in genres so they are
    filterable in the UI without any database schema changes.

    Args:
        email:             Optional HiDive account email.
        password:          Optional HiDive account password.
        progress_callback: Optional callable(current, total) for progress bars.

    Returns:
        List of dicts: title, service_url, genres, audio_languages.
    """
    async with Stealth().use_async(async_playwright()) as pw:
        browser = await pw.chromium.launch(headless=HEADLESS)
        context: BrowserContext = await browser.new_context(
            locale="en-US", viewport={"width": 1280, "height": 800},
        )
        page = await context.new_page()

        if email and password:
            await _login(page, email, password)
        else:
            logger.info("No credentials — scraping as guest.")

        series_list = await _get_series_list(page)
        await page.close()

        total = len(series_list)
        if total == 0:
            logger.error("No series found. See warnings above.")
            await browser.close()
            return []

        logger.info("Enriching %d series serially...", total)

        results: list[dict] = []
        for i, entry in enumerate(series_list, 1):
            worker = await context.new_page()
            try:
                await asyncio.sleep(_PAGE_DELAY)
                enriched = await _enrich_from_season_page(worker, entry)
                results.append(enriched)
            except Exception as exc:
                logger.error(
                    "Error processing %s: %s",
                    entry.get("service_url"), exc, exc_info=True,
                )
            finally:
                await worker.close()
                if progress_callback is not None:
                    progress_callback(i, total)

        await browser.close()

    logger.info("HiDive scrape done. %d/%d collected.", len(results), total)
    return results


# ── Smoke test ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import os, sys
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.DEBUG, format="%(levelname)s: %(message)s")

    _SMOKE_LIMIT = 237

    async def _smoke_test() -> None:
        email    = os.getenv("HIDIVE_EMAIL")
        password = os.getenv("HIDIVE_PASSWORD")
        print(f"Credentials: {'found (' + email + ')' if email and password else 'none — guest'}")
        print(f"\nRunning smoke test (first {_SMOKE_LIMIT} shows)...\n")

        async with Stealth().use_async(async_playwright()) as pw:
            browser = await pw.chromium.launch(headless=HEADLESS)
            context = await browser.new_context(
                locale="en-US", viewport={"width": 1280, "height": 800}
            )
            page = await context.new_page()

            if email and password:
                await _login(page, email, password)

            series_list = await _get_series_list(page)
            await page.close()

            print(f"Total unique series found: {len(series_list)}\n")

            if not series_list:
                print(
                    "0 series found. Try:\n"
                    "  • HEADLESS=False to inspect the browser\n"
                    "  • Check 'Series' nav link on hidive.com for new gridviewconfigid\n"
                    "  • Manually verify https://www.hidive.com/series/1049 redirects"
                )
                await browser.close()
                sys.exit(1)

            for i, entry in enumerate(series_list[:_SMOKE_LIMIT], 1):
                worker = await context.new_page()
                await asyncio.sleep(_PAGE_DELAY)
                entry  = await _enrich_from_season_page(worker, entry)
                await worker.close()
                print(f"[{i}/{_SMOKE_LIMIT}]")
                print(f"  title:     {entry['title']}")
                print(f"  url:       {entry['service_url']}")
                print(f"  genres:    {entry['genres']}")
                print(f"  languages: {entry['audio_languages']}")
                print()

            await browser.close()

        print("Smoke test complete.")

    asyncio.run(_smoke_test())
