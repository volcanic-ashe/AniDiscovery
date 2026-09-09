# scrapers/crunchyroll.py - High-speed Crunchyroll scraper using Playwright (for session) + httpx (for data).

import asyncio
import httpx
import logging
from typing import Callable
from urllib.parse import urlencode

from playwright.async_api import async_playwright
from playwright_stealth import Stealth

logger = logging.getLogger(__name__)

_BROWSE_URL = "https://www.crunchyroll.com/browse?sort_by=alphabetical&type=series"
_API_BASE = "https://www.crunchyroll.com/content/v2/discover/browse"
_PAGE_SIZE = 36
HEADLESS = True

def _parse_series_item(item: dict) -> dict | None:
    item_id    = item.get("id") or ""
    slug_title = item.get("slug_title") or ""
    title      = item.get("title") or ""
    type_      = item.get("type", "")

    if not title or not item_id:
        return None
    if type_ and type_.lower() not in ("", "series"):
        return None

    service_url = f"https://www.crunchyroll.com/series/{item_id}/{slug_title}" if slug_title else f"https://www.crunchyroll.com/series/{item_id}"

    # The browse endpoint nests the rich data inside series_metadata
    meta = item.get("series_metadata") or {}

    genres = [g.strip() for g in meta.get("tenant_categories", []) if isinstance(g, str)]
    audio_languages = [str(x) for x in meta.get("audio_locales", [])]
    maturity_ratings = [m.strip() for m in meta.get("maturity_ratings", []) if isinstance(m, str)]
    launch_year = meta.get("series_launch_year")
    episode_count = meta.get("episode_count")

    return {
        "title": title,
        "service_url": service_url,
        "genres": genres,
        "audio_languages": audio_languages,
        "maturity_ratings": maturity_ratings,
        "launch_year": launch_year,
        "episode_count": episode_count,
    }

async def scrape(
    email: str | None = None,
    password: str | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
) -> list[dict]:
    logger.info("Starting Crunchyroll scrape (httpx pagination mode).")
    stolen_headers = {}

    # Phase 1: Use Playwright + Stealth to bypass Cloudflare and steal session cookies
    async with Stealth().use_async(async_playwright()) as pw:
        browser = await pw.chromium.launch(headless=HEADLESS)
        page = await browser.new_page()

        async def on_request(request):
            nonlocal stolen_headers
            # Steal headers from the first successful browse API call
            if not stolen_headers and "content/v2" in request.url and "browse" in request.url:
                stolen_headers = dict(request.headers)

        page.on("request", on_request)
        
        try:
            logger.info("Loading browse page to establish session...")
            await page.goto(_BROWSE_URL, wait_until="domcontentloaded", timeout=45000)
            # Wait for the initial API call to fire
            for _ in range(20):
                if stolen_headers: break
                await asyncio.sleep(0.5)
        except Exception as e:
            logger.error(f"Failed to load browse page: {e}")
        finally:
            await browser.close()

    if not stolen_headers:
        logger.error("Failed to steal session headers from Cloudflare. Aborting.")
        return []

    logger.info("Session established. Switching to httpx for high-speed pagination.")

    # Filter down to the essential auth/session headers
    clean_headers = {
        "User-Agent": stolen_headers.get("user-agent", ""),
        "Accept": stolen_headers.get("accept", "application/json, text/plain, */*"),
        "Authorization": stolen_headers.get("authorization", ""),
        "Cookie": stolen_headers.get("cookie", ""),
    }

    # Phase 2: Paginate the API directly with httpx
    collected = []
    seen_urls = set()
    start = 0
    
    async with httpx.AsyncClient(headers=clean_headers, timeout=15.0) as client:
        while True:
            params = {
                "n": _PAGE_SIZE,
                "start": start,
                "sort_by": "alphabetical",
                "type": "series",
                "locale": "en-US"
            }
            url = f"{_API_BASE}?{urlencode(params)}"
            
            try:
                r = await client.get(url)
                if r.status_code != 200:
                    logger.warning(f"API returned {r.status_code} at start={start}. Stopping.")
                    break
                    
                data = r.json()
                items = data.get("data", [])
                total = data.get("total", 0)
                
                if not items:
                    logger.info("No more items returned. Pagination complete.")
                    break
                    
                for item in items:
                    parsed = _parse_series_item(item)
                    if parsed and parsed["service_url"] not in seen_urls:
                        seen_urls.add(parsed["service_url"])
                        collected.append(parsed)
                
                logger.info(f"Fetched page start={start}. Total collected: {len(collected)}/{total}")
                
                if progress_callback:
                    progress_callback(len(collected), total)
                    
                if len(collected) >= total or len(items) < _PAGE_SIZE:
                    break
                    
                start += _PAGE_SIZE
                
            except Exception as e:
                logger.error(f"Error fetching page start={start}: {e}")
                break

    logger.info(f"Crunchyroll scrape complete. {len(collected)} series collected via API.")
    return collected
