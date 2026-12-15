"""Probe 5: read the LoadWriteWidget iframe and print exact hooks."""
import sys
from pathlib import Path

from gmrev.config import Config
from gmrev.db import Store
from gmrev.browser import browser_context
from gmrev import selectors as S

cfg = Config.load()
store = Store(cfg.db_path)
acc = store.get_account_by_label("acct1")
target = store.list_targets()[0]

IFRAME = 'iframe[src*="ReviewsService.LoadWriteWidget"]'


def describe(loc, tag=""):
    try:
        info = loc.evaluate(
            "el => ({tag: el.tagName, role: el.getAttribute('role'), "
            "aria: el.getAttribute('aria-label'), "
            "ph: el.getAttribute('aria-placeholder') || el.getAttribute('placeholder'), "
            "cls: (el.className || '').toString().slice(0,40), "
            "dis: !!el.disabled})",
            timeout=2000,
        )
        return (f"{tag} <{info['tag']}> role={info['role']} aria={info['aria']!r} "
                f"ph={info['ph']!r} cls={info['cls'][:30]!r} disabled={info['dis']}")
    except Exception as exc:
        return f"{tag} ERR {type(exc).__name__}"


with browser_context(cfg, Path(acc.profile_dir), headless=False) as ctx:
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(target.place_url, wait_until="domcontentloaded", timeout=cfg.nav_timeout_ms)
    page.wait_for_timeout(3000)

    for sel in S.CONSENT:
        try:
            if page.locator(sel).first.is_visible(timeout=600):
                page.locator(sel).first.click()
                page.wait_for_timeout(1200)
                break
        except Exception:
            pass

    btn = None
    for sel in S.WRITE_REVIEW:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=2000):
                btn = loc
                break
        except Exception:
            pass
    if not btn:
        print("no write-review button")
        sys.exit(1)

    btn.click()
    page.mouse.move(8, 8)
    page.wait_for_timeout(5000)

    frame = page.frame_locator(IFRAME)

    print("=== star elements inside the composer iframe")
    stars = frame.locator('[aria-label*="star" i]')
    n = stars.count()
    print("  count:", n)
    for i in range(min(n, 30)):
        print("   ", describe(stars.nth(i), f"[{i}]"))

    print("\n=== role=radio inside iframe")
    radios = frame.locator('[role="radio"]')
    print("  count:", radios.count())
    for i in range(min(radios.count(), 30)):
        print("   ", describe(radios.nth(i), f"[{i}]"))

    print("\n=== textareas inside iframe")
    tas = frame.locator("textarea")
    print("  count:", tas.count())
    for i in range(min(tas.count(), 8)):
        print("   ", describe(tas.nth(i), f"[{i}]"))

    print("\n=== buttons inside iframe")
    bts = frame.locator("button, [role='button']")
    print("  count:", bts.count())
    for i in range(min(bts.count(), 20)):
        print("   ", describe(bts.nth(i), f"[{i}]"))

    print("\n=== radiogroups inside iframe")
    rgs = frame.locator('[role="radiogroup"]')
    print("  count:", rgs.count())
    for i in range(min(rgs.count(), 8)):
        print("   ", describe(rgs.nth(i), f"[{i}]"))

    page.screenshot(path="artifacts/probe5.png")
    print("\nscreenshot -> artifacts/probe5.png")

store.close()
