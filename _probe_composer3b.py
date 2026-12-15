"""Probe 3b: global locator sweep with geometry, so shadow-DOM nodes show up."""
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


def describe(loc, tag=""):
    try:
        info = loc.evaluate(
            "el => ({tag: el.tagName, role: el.getAttribute('role'), "
            "aria: el.getAttribute('aria-label'), "
            "cls: (el.className || '').toString().slice(0,50)})",
            timeout=2000,
        )
        box = loc.bounding_box()
        b = (f"x{box['x']:.0f} y{box['y']:.0f} w{box['width']:.0f} h{box['height']:.0f}"
             if box else "no-box")
        return f"{tag} <{info['tag']}> role={info['role']} aria={info['aria']!r} cls={info['cls'][:34]!r} {b}"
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
    page.wait_for_timeout(4500)

    print("viewport:", page.viewport_size)

    for label, sel in [
        ("textarea", "textarea"),
        ("contenteditable", 'div[contenteditable="true"]'),
        ("star-aria", '[aria-label*="star" i]'),
        ("radio", '[role="radio"]'),
        ("Post-button", 'button:has-text("Post")'),
        ("kvMYJc", '.kvMYJc'),
    ]:
        loc = page.locator(sel)
        n = loc.count()
        print(f"\n=== {label}: {n}")
        for i in range(min(n, 12)):
            print("   ", describe(loc.nth(i), f"[{i}]"))

    page.screenshot(path="artifacts/probe3b.png")
    print("\nscreenshot -> artifacts/probe3b.png")

store.close()
