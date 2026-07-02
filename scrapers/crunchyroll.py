# scrapers/crunchyroll.py - Scraper for Crunchyroll using Playwright + stealth.
# Key function:
#   async scrape(email, password, progress_callback) -> list[dict]
# Returns dicts with keys: title, service_url, genres, audio_languages
#
# ── How this works ────────────────────────────────────────────────────────────
# Crunchyroll is protected by Cloudflare, which detects headless browsers via
# signals like navigator.webdriver. playwright-stealth patches those signals so
# the browser appears genuine. Without it, Cloudflare serves an endless spinner
# instead of the real page — no timeout value will fix that.
#
# Series metadata (title, genres, languages) is extracted from Crunchyroll's
# own internal API calls, which the React app makes when it loads. We intercept
# those JSON responses instead of scraping the DOM, which is more reliable and
# doesn't break when CSS class names change.
#
# ── If it stops working ───────────────────────────────────────────────────────
# 1. Run the smoke test with HEADLESS = False to see what the browser shows.
# 2. Open DevTools → Network → XHR/Fetch while on the browse page in a real
#    browser and look for /content/v2/ calls. Update _is_browse_response() and
#    _parse_series_item() below to match the current response shape.
# ─────────────────────────────────────────────────────────────────────────────

import asyncio
import json
import logging
import os
from typing import Any, Callable

from playwright.async_api import (
    Page,
    Response,
    TimeoutError as PlaywrightTimeout,
    async_playwright,
)
from playwright_stealth import Stealth

logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────

# Try the newer browse URL first; fall back to the old alphabetical one.
_BROWSE_URLS = [
    "https://www.crunchyroll.com/browse?sort_by=alphabetical&type=series",
    "https://www.crunchyroll.com/videos/anime/alpha?group=all",
]
_LOGIN_URL   = "https://www.crunchyroll.com/login"
_PAGE_DELAY  = 2.0        # seconds between page visits
_NAV_TIMEOUT = 45_000     # ms — navigation timeout
_SEL_TIMEOUT = 35_000     # ms — wait-for-selector timeout
HEADLESS     = True       # set False to watch the browser while debugging
_CONCURRENCY = 3          # series pages visited concurrently (raise carefully)
_SCROLL_WAIT = 3.0        # seconds between scrolls (CR loads 3-4 s near bottom)
_MAX_STALLS  = 4          # stop scrolling after this many no-new-card scrolls


# ── Resource blocking ────────────────────────────────────────────────────────

async def _block_resources(page: Page) -> None:
    """
    Intercepts every network request on `page` and aborts anything that is
    not needed to read the page metadata: images, video/audio, fonts, and
    stylesheets are all skipped. This alone cuts per-page load time by
    60-70% because the browser never fetches poster art, webfonts, or
    analytics bundles.
    """
    async def _handler(route):
        if route.request.resource_type in {"image", "media", "font", "stylesheet"}:
            await route.abort()
        else:
            await route.continue_()
    await page.route("**/*", _handler)


# ── Infinite-scroll loader ────────────────────────────────────────────────────

async def _scroll_to_load_all(page: Page) -> int:
    """
    Scrolls the Crunchyroll browse page to the bottom repeatedly until no
    new series links appear across _MAX_STALLS consecutive scrolls.

    Uses the count of a[href*='/series/'] DOM elements as the metric — these
    are added to the DOM as the React app renders each new API batch, so the
    count grows with each successful scroll even in API-interception mode.

    Returns the final element count.
    """
    prev = stall = 0
    while stall < _MAX_STALLS:
        count: int = await page.evaluate(
            "() => document.querySelectorAll(\"a[href*='/series/']\").length"
        )
        if count > prev:
            logger.debug("Scroll: %d series links (+%d).", count, count - prev)
            prev = count
            stall = 0
        else:
            stall += 1
            logger.debug(
                "No new links on scroll %d/%d (total %d).", stall, _MAX_STALLS, count
            )
        await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(_SCROLL_WAIT)
    logger.info("Scroll complete — %d series links loaded.", prev)
    return prev


# ── Network interception ──────────────────────────────────────────────────────

def _is_browse_response(url: str) -> bool:
    """
    Returns True for Crunchyroll API responses that are likely to contain
    a list of series. Update this if the API path changes.
    """
    return (
        "crunchyroll.com" in url
        and any(seg in url for seg in (
            "/content/v2/",
            "/content/v1/",
            "/disc/public/",
        ))
        and any(kw in url for kw in ("browse", "simulcast", "series", "alpha"))
    )


def _parse_series_item(item: dict) -> dict | None:
    """
    Extracts title, service_url, genres, and audio_languages from one item
    in a Crunchyroll API response. Returns None if the item isn't a series.

    Crunchyroll's API nests data differently across endpoint versions.
    This function tries the most common paths; add fallbacks as needed.
    """
    # Crunchyroll URL format: /series/{alphanumeric_id}/{slug_title}
    # e.g. https://www.crunchyroll.com/series/GG5H5XQX4/frieren-beyond-journeys-end
    # The API returns these as separate fields — both are needed to build the
    # correct canonical URL. Using only the ID causes the series page to load
    # but genre and language panels may not render correctly.
    item_id    = item.get("id") or item.get("series_id") or ""
    slug_title = item.get("slug_title") or item.get("slug") or ""
    title      = item.get("title") or item.get("name") or ""
    type_      = item.get("type", "") or item.get("series_type", "")

    if not title or not (item_id or slug_title):
        return None

    # Skip non-series items (movies, music, etc.) if the API includes them
    if type_ and type_.lower() not in ("", "series", "episode"):
        return None

    # Prefer an explicit URL the API already provides; otherwise build one.
    if item.get("link"):
        service_url = item["link"]
    elif item.get("canonical_url"):
        service_url = item["canonical_url"]
    elif item_id and slug_title:
        service_url = f"https://www.crunchyroll.com/series/{item_id}/{slug_title}"
    elif item_id:
        service_url = f"https://www.crunchyroll.com/series/{item_id}"
    else:
        service_url = f"https://www.crunchyroll.com/series/{slug_title}" 

    # Genres can be nested in several ways
    genres: list[str] = []
    for key in ("genres", "keywords", "categories", "tags"):
        raw = item.get(key) or []
        if isinstance(raw, list):
            for g in raw:
                if isinstance(g, str):
                    genres.append(g)
                elif isinstance(g, dict):
                    genres.append(g.get("display_value") or g.get("name") or "")
        if genres:
            break
    genres = [g.strip() for g in genres if g.strip()]

    # Audio language info may live in a nested object
    audio_languages: list[str] = []
    for key in ("audio_locales", "audio_locale", "audio_languages", "subtitle_locales"):
        raw = item.get(key) or []
        if isinstance(raw, list):
            audio_languages = [str(x) for x in raw if x]
        elif isinstance(raw, str):
            audio_languages = [raw]
        if audio_languages:
            break

    return {
        "title":           title,
        "service_url":     service_url,
        "genres":          genres,
        "audio_languages": audio_languages,
    }


async def _collect_from_api(page: Page, collected: list[dict]) -> None:
    """
    Response handler registered on the page. Fires for every network response.
    Parses JSON from Crunchyroll API calls and appends valid series to collected.
    """
    # This function is registered via page.on("response", ...) which needs a
    # sync-compatible callback; we wrap with asyncio to await the body safely.
    pass  # handler is defined inline in _get_series_via_api below


async def _get_series_via_api(page: Page) -> list[dict]:
    """
    Navigates to the browse page and collects series data from intercepted
    Crunchyroll API responses. Much more reliable than DOM scraping because
    it reads structured JSON rather than rendered HTML.

    Returns a list of series dicts, possibly empty if the API wasn't hit.
    """
    collected: list[dict] = []
    seen_urls: set[str]   = set()

    async def on_response(response: Response) -> None:
        if not _is_browse_response(response.url):
            return
        try:
            body = await response.body()
            data = json.loads(body)
        except Exception:
            return

        # CR responses are usually {"data": [...]} or {"items": [...]}
        items: list[Any] = []
        if isinstance(data, dict):
            for key in ("data", "items", "results", "listing"):
                if isinstance(data.get(key), list):
                    items = data[key]
                    break
        elif isinstance(data, list):
            items = data

        for item in items:
            if not isinstance(item, dict):
                continue
            parsed = _parse_series_item(item)
            if parsed and parsed["service_url"] not in seen_urls:
                seen_urls.add(parsed["service_url"])
                collected.append(parsed)
                logger.debug("API captured: %s", parsed["title"])

    page.on("response", on_response)

    # Try each browse URL in order, stop at the first that yields content
    for url in _BROWSE_URLS:
        logger.info("Trying browse URL: %s", url)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)
            # Give the React app time to fire its API calls
            await page.wait_for_load_state("networkidle", timeout=15_000)
        except PlaywrightTimeout:
            logger.warning("networkidle timed out on %s — continuing anyway.", url)
        except Exception as exc:
            logger.warning("Navigation error on %s: %s", url, exc)
            continue

        if collected:
            logger.info(
                "API interception: initial load yielded %d series from %s — scrolling for more.",
                len(collected), url,
            )
            # Scroll to trigger additional API batches; listener stays active
            await _scroll_to_load_all(page)
            logger.info("API interception total: %d series.", len(collected))
            break
        else:
            logger.warning("No API responses captured from %s.", url)

    page.remove_listener("response", on_response)
    return collected


# ── DOM fallback ──────────────────────────────────────────────────────────────

async def _get_series_via_dom(page: Page) -> list[dict]:
    """
    Fallback: extracts series links directly from the rendered DOM.
    Used when API interception returns nothing (e.g. the API path changed).
    """
    logger.info("Falling back to DOM scraping for series list.")
    try:
        await page.wait_for_selector("a[href*='/series/']", timeout=_SEL_TIMEOUT)
    except PlaywrightTimeout:
        logger.error(
            "DOM fallback: no series links found. "
            "The page may be Cloudflare-blocked or the URL structure has changed. "
            "Try setting HEADLESS = False and running the smoke test to inspect."
        )
        return []

    # Scroll to load all batches before reading links from the DOM
    await _scroll_to_load_all(page)

    items: list[dict] = await page.evaluate("""
        () => {
            const anchors = [...document.querySelectorAll('a[href*="/series/"]')];
            const seen    = new Set();
            const results = [];
            for (const a of anchors) {
                const href = a.href;
                if (!href || seen.has(href)) continue;
                seen.add(href);
                const title = (
                    a.querySelector('h4,h3,p,span[class*="title"],div[class*="title"]')
                        ?.textContent?.trim() ||
                    a.getAttribute('title') ||
                    a.getAttribute('aria-label') ||
                    a.textContent?.trim() || ''
                ).replace(/\\s+/g, ' ');
                if (title) results.push({title, url: href});
            }
            return results;
        }
    """)

    logger.info("DOM fallback found %d series links.", len(items))
    return [
        {"title": i["title"], "service_url": i["url"],
         "genres": [], "audio_languages": []}
        for i in items
    ]


async def _enrich_from_series_page(page: Page, entry: dict) -> dict:
    """
    Visits an individual series page to fill in any genres / audio_languages
    that were missing from the API response. Skips if both are already populated.
    """
    if entry["genres"] and entry["audio_languages"]:
        return entry  # already complete

    url = entry["service_url"]
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)
    except PlaywrightTimeout:
        logger.warning("Navigation timed out: %s", url)
        return entry
    except Exception as exc:
        logger.warning("Navigation error for %s: %s", url, exc)
        return entry

    page_title = await page.title()
    page_url   = page.url
    logger.debug("Server shell loaded: title=%r  url=%s", page_title, page_url)

    profile_name = os.getenv("CRUNCHYROLL_PROFILE", "").strip()

    # Wait for React to hydrate. We race h1 (page ready) against the profile
    # picker overlay button (needs dismissal before the page will render).
    #
    # The overlay appears AFTER React hydrates — which can be several seconds
    # after domcontentloaded — so a pre-check with a short timeout always
    # misses it. Instead we loop: wait for whichever comes first, dismiss the
    # overlay if it wins the race, then keep waiting for h1.
    h1_found = False
    for _attempt in range(5):
        try:
            el = await page.wait_for_selector(
                "h1, button[data-t='profile-button']",
                timeout=_SEL_TIMEOUT,
            )
        except PlaywrightTimeout:
            logger.warning(
                "h1 never appeared — page did not hydrate "
                "(server title=%r, url=%s).", page_title, page_url,
            )
            return entry

        tag: str = await el.evaluate("el => el.tagName.toLowerCase()")
        if tag == "h1":
            h1_found = True
            break

        # Profile overlay appeared — click the right profile then loop back
        logger.debug(
            "Profile overlay appeared on worker page (attempt %d) for %s.",
            _attempt + 1, url,
        )
        # Try the exact profile first; fall back to whatever button is there
        clicked = False
        if profile_name:
            try:
                await page.click(
                    f"button[data-t='profile-button']"
                    f"[aria-label='{profile_name} Profile']",
                    timeout=3_000,
                )
                clicked = True
            except Exception:
                try:
                    await page.click(
                        f"button[data-t='profile-button']"
                        f"[aria-label*='{profile_name}' i]",
                        timeout=3_000,
                    )
                    clicked = True
                except Exception:
                    pass
        if not clicked:
            try:
                await el.click(timeout=3_000)
                clicked = True
            except Exception:
                pass

        if not clicked:
            logger.warning(
                "Could not click profile button on worker page for %s — "
                "overlay may remain. Check CRUNCHYROLL_PROFILE in .env.", url,
            )
            return entry

        try:
            await page.wait_for_selector(
                "div.erc-multiple-profiles-layout",
                state="detached",
                timeout=8_000,
            )
        except PlaywrightTimeout:
            pass  # overlay may hide rather than detach — continue anyway
        await asyncio.sleep(0.5)

    if not h1_found:
        logger.warning(
            "h1 never appeared after %d overlay dismissal(s) for %s.",
            5, url,
        )
        return entry

    hydrated_title = await page.title()
    logger.debug("Hydrated: title=%r  url=%s", hydrated_title, page_url)

    # Wait for the details panel (genres, audio) — rendered by React after h1.
    try:
        await page.wait_for_selector(
            'dl[data-t="detail-row-genres"]',
            timeout=_SEL_TIMEOUT,
        )
    except PlaywrightTimeout:
        logger.warning(
            "Details panel never appeared (title=%r, url=%s).",
            hydrated_title, page_url,
        )

    if not entry["genres"]:
        entry["genres"] = await page.evaluate("""
            () => {
                const links = [
                    ...document.querySelectorAll(
                        'dl[data-t="detail-row-genres"] a'
                    )
                ];
                return [...new Set(
                    links.map(a => a.textContent.trim()).filter(Boolean)
                )];
            }
        """)

    if not entry["audio_languages"]:
        raw_audio: str = await page.evaluate("""
            () => {
                const el = document.querySelector(
                    'dl[data-t="detail-row-audio-language"] [data-t="details-item-description"]'
                );
                return el ? el.textContent.trim() : "";
            }
        """)
        entry["audio_languages"] = [
            lang.strip()
            for lang in raw_audio.split(",")
            if lang.strip()
        ]

    logger.debug(
        "Enriched '%s' (page title=%r): genres=%s  langs=%s",
        entry["title"], hydrated_title, entry["genres"], entry["audio_languages"],
    )
    return entry



async def _select_profile(page: Page, profile_name: str) -> None:
    """
    Handles Crunchyroll's profile picker overlay that appears after login.
    The picker is NOT at a separate URL — it is a full-page overlay rendered
    on whatever page Crunchyroll redirects to after login (e.g. /videos/popular).

    Confirmed DOM structure (from live page capture):

        <div class="erc-multiple-profiles-layout erc-profiles-select">
          <div class="erc-profile-item-wrapper">
            <button aria-label="{name} Profile"
                    data-t="profile-button"
                    class="erc-profile-item">

    We wait for `button[data-t='profile-button']` to appear after login,
    click the one whose aria-label starts with the configured profile name,
    then wait for the overlay container to leave the DOM before returning.
    If no overlay appears within the timeout, the account has only one profile
    and login already selected it automatically.
    """
    # Wait for the profile picker overlay — short timeout, it either appears
    # immediately after login or not at all.
    try:
        await page.wait_for_selector(
            "button[data-t='profile-button']",
            timeout=8_000,
        )
    except PlaywrightTimeout:
        logger.debug(
            "No profile picker appeared — assuming single-profile account."
        )
        return

    logger.info("Profile picker detected; selecting '%s'.", profile_name)

    # Crunchyroll aria-label format is "{username} Profile"
    selectors: list[str] = [
        f"button[data-t='profile-button'][aria-label='{profile_name} Profile']",
        f"button[data-t='profile-button'][aria-label*='{profile_name}' i]",
        f"button.erc-profile-item[aria-label*='{profile_name}' i]",
        # last resort: just click the first available profile button
        "button[data-t='profile-button']",
    ]

    clicked = False
    for sel in selectors:
        try:
            await page.click(sel, timeout=4_000)
            logger.info(
                "Clicked profile button via selector %r.", sel
            )
            clicked = True
            break
        except Exception:
            continue

    if not clicked:
        logger.warning(
            "Could not find a profile button matching '%s'. "
            "Check CRUNCHYROLL_PROFILE in .env.",
            profile_name,
        )
        return

    # Wait for the overlay container to leave the DOM
    try:
        await page.wait_for_selector(
            "div.erc-multiple-profiles-layout",
            state="detached",
            timeout=10_000,
        )
    except PlaywrightTimeout:
        # Some accounts dismiss the overlay by hiding it rather than removing it;
        # treat any exception here as non-fatal and continue.
        logger.debug("Overlay did not detach — continuing anyway.")

    # Brief settle so session cookies are committed before the next navigation
    await asyncio.sleep(1.0)
    logger.info("Profile selection complete.")


# ── Login ─────────────────────────────────────────────────────────────────────

async def _login(page: Page, email: str, password: str) -> bool:
    logger.info("Logging in to Crunchyroll as %s ...", email)
    try:
        await page.goto(_LOGIN_URL, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT)

        for sel in ("input[name='email']", "input[type='email']", "#login_form_email"):
            try:
                await page.fill(sel, email, timeout=5_000)
                break
            except Exception:
                continue

        for sel in ("input[name='password']", "input[type='password']", "#login_form_password"):
            try:
                await page.fill(sel, password, timeout=5_000)
                break
            except Exception:
                continue

        for sel in ("button[data-t='login-submit-button']", "button[type='submit']"):
            try:
                await page.click(sel, timeout=5_000)
                break
            except Exception:
                continue

        await page.wait_for_url(lambda url: "/login" not in url, timeout=15_000)
        logger.info("Login successful.")
        return True

    except PlaywrightTimeout:
        logger.warning("Login timed out — continuing without authentication.")
        return False
    except Exception as exc:
        logger.warning("Login failed (%s) — continuing without authentication.", exc)
        return False


# ── Public API ────────────────────────────────────────────────────────────────

async def scrape(
    email:             str | None                        = None,
    password:          str | None                        = None,
    progress_callback: Callable[[int, int], None] | None = None,
) -> list[dict]:
    """
    Scrapes the Crunchyroll anime catalogue using stealth mode.

    Attempts to collect series data from intercepted API responses first
    (faster, more structured). Falls back to DOM link extraction if the
    API yields nothing. Visits individual series pages only if genre or
    language data is missing from what was already collected.

    Args:
        email:             Optional Crunchyroll account email.
        password:          Optional Crunchyroll account password.
        progress_callback: Optional callable(current, total) for progress bars.

    Returns:
        List of dicts: title, service_url, genres, audio_languages.
    """
    results: list[dict] = []

    async with Stealth().use_async(async_playwright()) as pw:
        browser = await pw.chromium.launch(headless=HEADLESS)
        context = await browser.new_context(
            locale="en-US",
            viewport={"width": 1280, "height": 800},
        )
        page = await context.new_page()

        if email and password:
            logged_in = await _login(page, email, password)
            if logged_in:
                profile_name = os.getenv("CRUNCHYROLL_PROFILE", "").strip()
                if profile_name:
                    await _select_profile(page, profile_name)
        else:
            logger.info("No credentials — scraping as guest.")

        # Primary: collect from API interception
        series_list = await _get_series_via_api(page)

        # Fallback: DOM scraping if API yielded nothing
        if not series_list:
            series_list = await _get_series_via_dom(page)

        total = len(series_list)
        if total == 0:
            logger.error("No series found via API or DOM. See warnings above.")
            await browser.close()
            return []

        logger.info("Processing %d series serially...", total)

        for i, entry in enumerate(series_list, 1):
            try:
                await asyncio.sleep(_PAGE_DELAY)
                enriched = await _enrich_from_series_page(page, entry)
                logger.debug(
                    "%d/%d  %s  genres=%s  langs=%s",
                    i, total,
                    enriched["title"], enriched["genres"], enriched["audio_languages"],
                )
                results.append(enriched)
            except Exception as exc:
                logger.error(
                    "Error processing %s: %s", entry.get("service_url"), exc,
                    exc_info=True,
                )
            finally:
                if progress_callback is not None:
                    progress_callback(i, total)

        await browser.close()

    logger.info("Crunchyroll scrape done. %d/%d collected.", len(results), total)
    return results


# ── Smoke test ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    import os
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.DEBUG, format="%(levelname)s: %(message)s")

    _SMOKE_LIMIT = 100

    async def _smoke_test() -> None:
        email    = os.getenv("CRUNCHYROLL_EMAIL")
        password = os.getenv("CRUNCHYROLL_PASSWORD")

        if email and password:
            print(f"Credentials found — will log in as {email}.")
        else:
            print("No credentials found — running as guest.")
            email = password = None

        print(f"\nRunning smoke test (first {_SMOKE_LIMIT} series only)...\n")

        async with Stealth().use_async(async_playwright()) as pw:
            browser = await pw.chromium.launch(headless=HEADLESS)
            context = await browser.new_context(
                locale="en-US",
                viewport={"width": 1280, "height": 800},
            )
            page = await context.new_page()

            if email and password:
                await _login(page, email, password)

            series_list = await _get_series_via_api(page)
            if not series_list:
                print("API interception returned nothing — trying DOM fallback.")
                series_list = await _get_series_via_dom(page)

            print(f"Total series found: {len(series_list)}\n")

            if not series_list:
                print(
                    "ERROR: 0 series found.\n"
                    "Try setting HEADLESS = False at the top of this file\n"
                    "and re-running to see what the browser shows."
                )
                await browser.close()
                sys.exit(1)

            sample = series_list[:_SMOKE_LIMIT]
            for i, entry in enumerate(sample, 1):
                await asyncio.sleep(_PAGE_DELAY)
                entry = await _enrich_from_series_page(page, entry)
                print(f"[{i}/{_SMOKE_LIMIT}]")
                print(f"  title:      {entry['title']}")
                print(f"  url:        {entry['service_url']}")
                print(f"  genres:     {entry['genres']}")
                print(f"  languages:  {entry['audio_languages']}")
                print()

            await browser.close()

        print("Smoke test complete.")

    asyncio.run(_smoke_test())
