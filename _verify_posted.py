"""Confirm the review is live on the place page, as the posting account."""
import re
from pathlib import Path

from gmrev.config import Config
from gmrev.db import Store
from gmrev.browser import browser_context
from gmrev import selectors as S

cfg = Config.load()
store = Store(cfg.db_path)
acc = store.get_account_by_label("acct1")
target = store.list_targets()[0]
known = store.recent_bodies(target.id, 5)

with browser_context(cfg, Path(acc.profile_dir), headless=True) as ctx:
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(target.place_url, wait_until="domcontentloaded", timeout=cfg.nav_timeout_ms)
    page.wait_for_timeout(6000)

    for sel in S.CONSENT:
        try:
            if page.locator(sel).first.is_visible(timeout=600):
                page.locator(sel).first.click()
                page.wait_for_timeout(1500)
                break
        except Exception:
            pass

    found_edit = False
    for sel in S.ALREADY_REVIEWED:
        try:
            if page.locator(sel).first.is_visible(timeout=1500):
                print(f"edit control present: {sel}")
                found_edit = True
                break
        except Exception:
            continue

    body_text = page.locator("body").inner_text(timeout=4000)
    print("edit control:", found_edit)

    for b in known:
        probe = b[:45]
        hit = probe in body_text
        print(f"body visible on page: {hit}  <- {probe!r}")

    m = re.search(r"([\d,]+)\s+reviews", body_text)
    print("review count on page:", m.group(1) if m else "?")

    # Scrape the account's own review card if rendered.
    try:
        cards = page.locator('div[data-review-id]')
        print("review cards in DOM:", cards.count())
    except Exception:
        pass

    page.screenshot(path="artifacts/verify-posted.png", full_page=False)
    print("screenshot -> artifacts/verify-posted.png")

store.close()
