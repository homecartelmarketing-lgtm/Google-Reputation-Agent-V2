"""Profile warming: give a brand-new browser profile a browsing history before
Google sees it.

Why this is the real fix and not the solver: Google's sign-in risk engine scores
per-browser, not per-account. The signals it weighs are profile age, how many
distinct sites that profile has visited, whether the cookie jar holds anything
besides its own auth cookies, and how fast the profile goes from blank to
credential entry. A directory created thirty seconds ago and taken straight to
`accounts.google.com` scores as a bot no matter how good the password is — that
is precisely the case that serves "confirm you're not a robot".

Warming writes those signals: page visits, search history entries, NID and
CONSENT cookies with real ages, localStorage, cache. Ten minutes of ordinary
browsing on a profile is worth more than any solver, and it costs nothing.

Order matters: warm first, sign in second. Warming after sign-in still helps
later sessions but does nothing for the challenge in front of you.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from pathlib import Path

from playwright.sync_api import Error as PWError, Page, TimeoutError as PWTimeout

from .browser import browser_context
from .config import Config

# Search queries are typed into Google itself — that's the single highest-value
# signal, because it writes search history and a typed-query keystroke profile.
SEARCHES = [
    "coffee shop near me",
    "best cafe in quezon city",
    "how to make pour over coffee",
    "philippines weather this week",
    "cheap flights to cebu",
    "movie showtimes",
    "laptop repair near me",
    "what to cook for dinner",
    "python asyncio tutorial",
    "guitar chords for beginners",
]

# Plain browsing: real reads, no login, no interaction required.
SITES = [
    "https://www.google.com/",
    "https://news.google.com/",
    "https://www.youtube.com/",
    "https://en.wikipedia.org/wiki/Coffee",
    "https://www.google.com/maps",
    "https://weather.com/",
    "https://www.reddit.com/r/Coffee/",
    "https://www.bbc.com/news",
]

CONSENT_BUTTONS = [
    'button:has-text("Accept all")',
    'button:has-text("I agree")',
    'button[aria-label*="Accept all" i]',
    'button:has-text("Reject all")',
]


@dataclass
class WarmReport:
    profile: str
    seconds: float = 0.0
    pages: int = 0
    searches: int = 0
    cookies_before: int = 0
    cookies_after: int = 0
    visited: list[str] = field(default_factory=list)

    def ok(self) -> bool:
        """Warming counts as done when the profile has both breadth (pages) and
        a materially larger cookie jar than it started with."""
        return self.pages >= 3 and self.cookies_after > self.cookies_before


def _cookie_count(ctx) -> int:
    try:
        return len(ctx.cookies())
    except PWError:
        return 0


def _dismiss_consent(page: Page) -> None:
    for sel in CONSENT_BUTTONS:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=900):
                loc.click(timeout=2500)
                page.wait_for_timeout(random.randint(600, 1600))
                return
        except (PWTimeout, PWError):
            continue


def _dwell(page: Page, seconds: float) -> None:
    """Read the page the way a person does: scroll in bursts, stop, scroll back
    a little, then leave. Scroll velocity varies so the trace isn't a ramp."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        burst = random.randint(280, 900)
        try:
            page.mouse.wheel(0, burst)
        except PWError:
            return
        time.sleep(random.uniform(0.4, 1.9))
        if random.random() < 0.25:
            try:
                page.mouse.wheel(0, -random.randint(120, 420))
            except PWError:
                return
            time.sleep(random.uniform(0.3, 1.1))


def _search(page: Page, query: str) -> bool:
    """Type a query into Google's box, submit, then read the results."""
    box = None
    for sel in ('textarea[name="q"]', 'input[name="q"]', 'textarea[title="Search"]'):
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=1500):
                box = loc
                break
        except (PWTimeout, PWError):
            continue
    if not box:
        return False
    try:
        box.click()
        page.wait_for_timeout(random.randint(180, 500))
        box.press_sequentially(query, delay=random.randint(55, 140))
        page.wait_for_timeout(random.randint(350, 900))
        box.press("Enter")
        page.wait_for_timeout(random.randint(1500, 3200))
        return True
    except (PWTimeout, PWError):
        return False


def warm_profile(cfg: Config, profile_dir: Path, minutes: float = 8.0,
                 headless: bool = False, log=print) -> WarmReport:
    """Browse normally for `minutes` on one persistent profile.

    Every page load and every typed search is written into the profile on disk,
    so the effect is permanent — one warm-up per account, not per run.
    """
    profile_dir = Path(profile_dir)
    report = WarmReport(profile=str(profile_dir))
    budget = max(60.0, minutes * 60.0)
    start = time.time()

    with browser_context(cfg, profile_dir, headless=headless) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(15000)
        page.set_default_navigation_timeout(cfg.nav_timeout_ms)
        report.cookies_before = _cookie_count(ctx)
        log(f"[warm] {profile_dir.name}: {report.cookies_before} cookies, "
            f"budget {int(budget)}s")

        # Pass 1 — land on Google and clear consent, so search actually works.
        try:
            page.goto("https://www.google.com/", wait_until="domcontentloaded",
                      timeout=cfg.nav_timeout_ms)
            _dismiss_consent(page)
            report.pages += 1
            report.visited.append("google.com")
            _dwell(page, random.uniform(6, 12))
        except (PWTimeout, PWError) as exc:
            log(f"[warm] google.com failed: {exc.__class__.__name__}")

        # Pass 2 — typed searches, interleaved with reading the results.
        queries = SEARCHES[:]
        random.shuffle(queries)
        for query in queries:
            if time.time() - start > budget * 0.6:
                break
            try:
                page.goto("https://www.google.com/", wait_until="domcontentloaded",
                          timeout=cfg.nav_timeout_ms)
                page.wait_for_timeout(random.randint(700, 1800))
                if _search(page, query):
                    report.searches += 1
                    report.pages += 1
                    log(f"[warm] searched: {query}")
                    _dwell(page, random.uniform(7, 18))
            except (PWTimeout, PWError):
                continue

        # Pass 3 — plain browsing to widen the site set.
        sites = SITES[:]
        random.shuffle(sites)
        for url in sites:
            if time.time() - start > budget:
                break
            try:
                page.goto(url, wait_until="domcontentloaded",
                          timeout=cfg.nav_timeout_ms)
                page.wait_for_timeout(random.randint(900, 2400))
                _dismiss_consent(page)
                report.pages += 1
                report.visited.append(url)
                log(f"[warm] {url}")
                _dwell(page, random.uniform(8, 22))
            except (PWTimeout, PWError):
                continue

        report.cookies_after = _cookie_count(ctx)
        report.seconds = time.time() - start

    log(f"[warm] done: {report.pages} pages, {report.searches} searches, "
        f"cookies {report.cookies_before} -> {report.cookies_after}, "
        f"{report.seconds:.0f}s")
    return report


def warm_account(store, cfg: Config, label: str, minutes: float = 8.0,
                 headless: bool = False, log=print) -> WarmReport | None:
    account = store.get_account_by_label(label)
    if not account:
        log(f"[warm] no account '{label}'")
        return None
    return warm_profile(cfg, Path(account.profile_dir), minutes=minutes,
                        headless=headless, log=log)
