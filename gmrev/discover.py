"""Find candidate places on Google Maps using an already-signed-in profile.

Read-only: navigates the results feed and reads place links. Never opens a
review composer, so it's safe to run before a posting test.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import Error as PWError

from .browser import SessionExpired, browser_context, is_signed_in
from .config import Config
from .db import Account

HARVEST_JS = """
() => {
  const out = [];
  const seen = new Set();
  document.querySelectorAll('a[href*="/maps/place/"]').forEach(a => {
    const href = a.href.split('?')[0];
    if (seen.has(href)) return;
    seen.add(href);

    const card = a.closest('div[role="feed"] > div') || a.parentElement;

    // Google puts the count in an aria-label: "4.6 stars 128 Reviews"
    let reviews = null, rating = null;
    if (card) {
      const labelled = card.querySelectorAll('[aria-label]');
      for (const el of labelled) {
        const l = el.getAttribute('aria-label') || '';
        const m = l.match(/([\\d,]+)\\s+Reviews?/i);
        if (m) { reviews = parseInt(m[1].replace(/,/g, ''), 10); }
        const r = l.match(/([\\d.]+)\\s+stars?/i);
        if (r) { rating = parseFloat(r[1]); }
        if (reviews !== null && rating !== null) break;
      }
    }

    const txt = (card ? card.innerText : a.textContent || '')
                  .replace(/\\s+/g, ' ').trim();

    // Fallback: the "(23)" style count next to the rating.
    if (reviews === null) {
      const p = txt.match(/\\(([\\d,]+)\\)/);
      if (p) reviews = parseInt(p[1].replace(/,/g, ''), 10);
    }
    if (rating === null) {
      const r = txt.match(/([\\d.]+)\\s*\\(/);
      if (r) rating = parseFloat(r[1]);
    }

    out.push({
      href: href,
      name: (a.getAttribute('aria-label') || '').trim(),
      text: txt.slice(0, 200),
      reviews: reviews,
      rating: rating,
    });
  });
  return out;
}
"""


@dataclass
class Place:
    href: str
    name: str
    text: str
    reviews: int | None
    rating: float | None = None


def discover(cfg: Config, account: Account, query: str,
             scrolls: int = 4, headless: bool = True, out=print) -> list[Place]:
    prof = Path(account.profile_dir)
    if not prof.exists():
        out(f"profile missing: {prof}")
        return []

    url = "https://www.google.com/maps/search/" + query.replace(" ", "+")
    places: dict[str, Place] = {}

    with browser_context(cfg, prof, headless=headless) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=cfg.nav_timeout_ms)
        page.wait_for_timeout(3500)

        if not is_signed_in(ctx):
            raise SessionExpired(f"{account.label}: no Google session in this profile")

        # Consent wall can swallow the feed.
        for sel in ('button:has-text("Accept all")', 'button:has-text("I agree")'):
            try:
                if page.locator(sel).first.is_visible(timeout=1200):
                    page.locator(sel).first.click(timeout=2500)
                    page.wait_for_timeout(2000)
                    break
            except PWError:
                continue

        try:
            page.wait_for_selector('a[href*="/maps/place/"]', timeout=20000)
        except PWError:
            out("no place links in the feed — query may have gone straight to one place")

        for _ in range(scrolls):
            try:
                feed = page.locator('div[role="feed"]').first
                feed.evaluate("el => el.scrollBy(0, 2400)")
            except PWError:
                page.mouse.wheel(0, 2000)
            page.wait_for_timeout(1400)

        for row in page.evaluate(HARVEST_JS):
            href = row["href"]
            if href in places:
                continue
            name = row["name"] or row["text"].split(",")[0][:80]
            places[href] = Place(href, name, row["text"], row["reviews"], row.get("rating"))

    return list(places.values())
