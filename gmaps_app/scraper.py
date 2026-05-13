"""Playwright primitives for scraping a single Google Maps query.

This module is a refactor of the original ``gmaps_scraper (1).py``. The logic
(navigation, consent, CAPTCHA, scrolling, extraction) is preserved verbatim;
it is just split into reusable async functions that the orchestrator calls.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
from typing import Awaitable, Callable, Optional

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from .models import Business


log = logging.getLogger(__name__)


# ─── Default keyword / area lists (London services) ───────
SERVICE_KEYWORDS = [
    "Plumber", "Electrician", "Handyman", "Carpenter", "Painter",
    "Roofer", "HVAC contractor", "Locksmith",
    "Appliance repair service", "Pest control service",
]

LONDON_AREAS = [
    "London", "Central London", "East London", "West London",
    "North London", "South London", "South East London", "South West London",
    "North East London", "North West London",
    "Soho", "Covent Garden", "Mayfair", "Marylebone", "Fitzrovia",
    "Bloomsbury", "Holborn", "Westminster", "Pimlico", "Belgravia",
    "Piccadilly", "Strand", "Temple",
    "Shoreditch", "Hackney", "Bethnal Green", "Whitechapel", "Stratford",
    "Bow", "Mile End", "Leyton", "Leytonstone", "Walthamstow",
    "Plaistow", "East Ham", "West Ham", "Canning Town", "Barking",
    "Dagenham", "Ilford", "Romford", "Poplar", "Canary Wharf",
    "Docklands", "Wanstead", "Forest Gate", "Woodford", "Chingford",
    "Camden", "Islington", "Highbury", "Holloway", "Finsbury Park",
    "Highgate", "Hampstead", "Kentish Town", "Crouch End",
    "Muswell Hill", "Wood Green", "Tottenham", "Edmonton", "Enfield",
    "Barnet", "Finchley", "Hendon", "Golders Green", "Edgware",
    "Mill Hill", "Stoke Newington", "Dalston", "Hornsey",
    "Brixton", "Clapham", "Battersea", "Wandsworth", "Tooting",
    "Balham", "Streatham", "Lambeth", "Camberwell", "Peckham",
    "Dulwich", "Bermondsey", "Deptford", "Lewisham", "Greenwich",
    "Blackheath", "Eltham", "Woolwich", "Catford", "Sydenham",
    "Crystal Palace", "Kennington", "Vauxhall", "Borough", "Southwark",
    "New Cross", "Brockley", "Charlton", "Croydon", "Bromley",
    "Sutton", "Kingston upon Thames", "Wimbledon", "Putney",
    "Richmond", "Twickenham", "Mitcham", "Morden",
    "Kensington", "Chelsea", "Fulham", "Hammersmith", "Shepherds Bush",
    "Notting Hill", "Bayswater", "Paddington", "Earls Court",
    "Chiswick", "Acton", "Ealing", "Southall", "Uxbridge",
    "Harrow", "Wembley", "Kilburn", "Willesden", "Cricklewood",
    "Maida Vale", "St Johns Wood", "Holland Park",
    "City of London", "Clerkenwell", "Farringdon", "Aldgate",
    "Spitalfields", "Brick Lane", "Barbican",
]


USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36 Edg/123.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_1) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4.1 Safari/605.1.15",
]
VIEWPORT_SIZES = [
    {"width": 1366, "height": 768},
    {"width": 1440, "height": 900},
    {"width": 1920, "height": 1080},
]


async def _async_random_delay(min_s: float = 0.5, max_s: float = 1.5) -> None:
    await asyncio.sleep(random.uniform(min_s, max_s))


# ─── Browser / context factory ─────────────────────────────
async def create_browser_context(
    playwright, headless: bool = True
) -> tuple[Browser, BrowserContext]:
    ua = random.choice(USER_AGENTS)
    viewport = random.choice(VIEWPORT_SIZES)

    browser = await playwright.chromium.launch(
        headless=headless,
        args=[
            "--no-sandbox",
            "--disable-blink-features=AutomationControlled",
            "--disable-infobars",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--window-size={width},{height}".format(**viewport),
        ],
    )
    context = await browser.new_context(
        user_agent=ua,
        viewport=viewport,
        locale="en-GB",
        timezone_id="Europe/London",
        extra_http_headers={
            "Accept-Language": "en-GB,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "DNT": "1",
        },
    )
    await context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    log.info("Browser launched | UA: %s | Viewport: %s", ua[:60], viewport)
    return browser, context


# ─── Consent / CAPTCHA ─────────────────────────────────────
async def accept_google_consent(page: Page) -> None:
    try:
        for selector in [
            'button[aria-label*="Accept all"]',
            'button:has-text("Accept all")',
            'button:has-text("Reject all")',
            "#L2AGLb",
        ]:
            btn = page.locator(selector).first
            if await btn.is_visible(timeout=3000):
                await btn.click()
                await _async_random_delay(1, 2)
                return
    except Exception:
        pass


async def detect_captcha(page: Page) -> bool:
    indicators = [
        'iframe[src*="recaptcha"]',
        'iframe[title*="reCAPTCHA"]',
        "#captcha-form",
        "form#captcha-form",
        "div.g-recaptcha",
        'text="unusual traffic"',
        'text="not a robot"',
        'text="automated queries"',
        'text="verify you\'re not a robot"',
        'text="detected unusual traffic"',
    ]
    for sel in indicators:
        try:
            if sel.startswith("text="):
                content = await page.content()
                phrase = sel[6:-1] if sel.endswith('"') else sel[5:]
                if phrase.lower() in content.lower():
                    return True
            else:
                el = page.locator(sel).first
                if await el.is_visible(timeout=500):
                    return True
        except Exception:
            continue
    return False


async def handle_captcha(page: Page, headless: bool) -> bool:
    if not await detect_captcha(page):
        return True
    if headless:
        log.warning("CAPTCHA detected in headless mode — caller should restart browser.")
        return False
    log.warning("CAPTCHA detected — please solve it in the browser window.")
    for i in range(60):
        await asyncio.sleep(2)
        if not await detect_captcha(page):
            log.info("CAPTCHA solved — resuming.")
            return True
    log.error("CAPTCHA not solved after 120s.")
    return False


# ─── Navigation + scroll ───────────────────────────────────
async def navigate_to_search(page: Page, query: str, headless: bool) -> bool:
    url = f"https://www.google.com/maps/search/{query.replace(' ', '+')}"
    try:
        await page.goto(url, wait_until="networkidle", timeout=30_000)
        await accept_google_consent(page)
        if not await handle_captcha(page, headless):
            return False
        await _async_random_delay(2, 4)
        return True
    except PlaywrightTimeoutError:
        log.warning("Page load timed out for %s — proceeding.", query)
        return True
    except Exception as exc:
        log.error("Navigation failed for %s: %s", query, exc)
        return False


async def scroll_results_panel(page: Page, max_scrolls: int) -> int:
    PANEL = 'div[role="feed"]'
    try:
        await page.wait_for_selector(PANEL, timeout=15_000)
    except PlaywrightTimeoutError:
        return 0

    prev = 0
    stale = 0
    MAX_STALE = 3
    for n in range(1, max_scrolls + 1):
        await page.eval_on_selector(
            PANEL, f"el => el.scrollBy(0, {random.randint(600, 1200)})"
        )
        await _async_random_delay(1.5, 3.0)

        cards = await page.query_selector_all('a[href*="/maps/place/"]')
        curr = len(cards)

        try:
            end_marker = page.locator('span:has-text("You\'ve reached the end")')
            if await end_marker.is_visible(timeout=500):
                break
        except Exception:
            pass

        if curr == prev:
            stale += 1
            if stale >= MAX_STALE:
                break
        else:
            stale = 0
        prev = curr
    return prev


# ─── Detail-panel extraction ───────────────────────────────
async def extract_business_from_panel(page: Page) -> Business:
    biz = Business()

    async def _txt(selectors: list[str]) -> str:
        for sel in selectors:
            try:
                el = page.locator(sel).first
                if await el.is_visible(timeout=3000):
                    text = (await el.inner_text()).strip()
                    if text:
                        return text
            except Exception:
                continue
        return ""

    biz.name = await _txt(['h1[class*="fontHeadlineLarge"]', "h1.DUwDvf", "h1"])
    biz.rating = re.sub(
        r"[^\d.]",
        "",
        await _txt([
            'span[aria-hidden="true"].fontDisplayLarge',
            'div.F7nice span[aria-hidden="true"]',
            "span.ceNzKf",
        ]),
    )
    biz.reviews = re.sub(
        r"[^\d]",
        "",
        await _txt([
            'span[aria-label*="review"]',
            'button[jsaction*="pane.rating"] span',
            "div.F7nice span:nth-child(2)",
        ]),
    )
    biz.category = await _txt([
        "button.DkEaL", "span.mgr77e button", '[jsaction*="category"]',
    ])
    biz.address = await _txt([
        'button[data-item-id="address"] div.fontBodyMedium',
        '[data-tooltip="Copy address"] div',
        'div[aria-label*="Address"]',
    ])
    biz.phone = await _txt([
        'button[data-item-id*="phone"] div.fontBodyMedium',
        '[data-tooltip="Copy phone number"] div',
        'div[aria-label*="Phone"]',
    ])
    try:
        ws = page.locator('a[data-item-id="authority"]').first
        if await ws.is_visible(timeout=3000):
            biz.website = (await ws.get_attribute("href") or "").strip()
    except Exception:
        pass

    biz.url = page.url
    return biz


# ─── Single-listing worker ─────────────────────────────────
async def scrape_single_listing(
    context: BrowserContext,
    href: str,
    headless: bool,
    semaphore: asyncio.Semaphore,
) -> Optional[Business]:
    async with semaphore:
        for attempt in range(1, 3):  # up to 2 attempts
            page = await context.new_page()
            try:
                await page.goto(href, wait_until="domcontentloaded", timeout=20_000)
                await _async_random_delay(0.5, 1.5)
                if await detect_captcha(page):
                    if not await handle_captcha(page, headless):
                        await page.close()
                        await asyncio.sleep(random.uniform(5, 15))
                        continue
                biz = await extract_business_from_panel(page)
                biz.url = page.url
                return biz if biz.is_valid() else None
            except PlaywrightTimeoutError:
                return None
            except Exception as exc:
                log.error("Listing error: %s", exc)
                return None
            finally:
                await page.close()
        return None


# Cancellation-aware sleep used by the orchestrator between queries.
async def sleep_or_cancel(seconds: float, cancel_event: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(cancel_event.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


# ─── Public single-query function used by the runner ──────
ProgressCb = Callable[[str], Awaitable[None]]


async def scrape_one_query(
    context: BrowserContext,
    query: str,
    max_scrolls: int,
    concurrency: int,
    headless: bool,
    seen_keys: set[str],
    on_log: Optional[ProgressCb] = None,
) -> list[Business]:
    """Scrape a single keyword × area query.

    Mutates ``seen_keys`` to add each newly accepted dedup key, so callers can
    share one set across many queries.
    """
    async def _log(msg: str) -> None:
        log.info(msg)
        if on_log:
            await on_log(msg)

    page = await context.new_page()
    new_records: list[Business] = []
    try:
        if not await navigate_to_search(page, query, headless=headless):
            await _log(f"nav failed: {query}")
            return []

        await scroll_results_panel(page, max_scrolls=max_scrolls)

        hrefs: list[str] = []
        seen_href: set[str] = set()
        for link in await page.query_selector_all('a[href*="/maps/place/"]'):
            h = await link.get_attribute("href")
            if h and h not in seen_href:
                seen_href.add(h)
                hrefs.append(h)
        await page.close()

        if not hrefs:
            await _log(f"  0 links for: {query}")
            return []

        await _log(f"  {len(hrefs)} links for: {query} — scraping")

        sem = asyncio.Semaphore(concurrency)
        results = await asyncio.gather(
            *[scrape_single_listing(context, h, headless, sem) for h in hrefs]
        )

        for biz in results:
            if biz is None:
                continue
            biz.search_query = query
            key = biz.dedup_key
            if key not in seen_keys:
                seen_keys.add(key)
                new_records.append(biz)
        await _log(f"  +{len(new_records)} new records ({query})")
    except Exception as exc:
        log.error("query '%s' failed: %s", query, exc)
        try:
            await page.close()
        except Exception:
            pass
        raise
    return new_records


# Convenience re-export so the orchestrator can build a playwright session.
__all__ = [
    "SERVICE_KEYWORDS",
    "LONDON_AREAS",
    "async_playwright",
    "create_browser_context",
    "scrape_one_query",
    "sleep_or_cancel",
]
