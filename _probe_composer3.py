"""Probe the composer through Playwright locators (shadow-DOM piercing)."""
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
        handle = loc.element_handle(timeout=2000)
        if not handle:
            return f"{tag} <no handle>"
        info = loc.evaluate(
            "el => ({tag: el.tagName, role: el.getAttribute('role'), "
            "aria: el.getAttribute('aria-label'), "
            "cls: (el.className || '').toString().slice(0,60), "
            "txt: (el.innerText||'').trim().slice(0,30)})",
            timeout=2000,
        )
        box = loc.bounding_box()
        return f"{tag} <{info['tag']}> role={info['role']} aria={info['aria']!r} cls={info['cls'][:40]!r} txt={info['txt']!r} box={box}"
    except Exception as exc:
        return f"{tag} ERR {type(exc).__name__}: {exc}"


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
    page.wait_for_timeout(4000)

    # The dialog that actually holds the composer.
    dialogs = page.locator('div[role="dialog"]')
    print("dialogs:", dialogs.count())
    dlg = None
    for i in range(dialogs.count()):
        d = dialogs.nth(i)
        try:
            t = d.inner_text(timeout=1500)
        except Exception:
            continue
        if "Share details of your own experience" in t:
            dlg = d
            print(f"composer dialog = dialog[{i}], text len {len(t)}")
            break

    if dlg is None:
        print("composer dialog not found via role=dialog")
        page.screenshot(path="artifacts/probe3.png")
        store.close()
        sys.exit(0)

    print("\n--- textarea / contenteditable inside dialog")
    for sel in ('textarea', 'div[contenteditable="true"]', 'div[role="textbox"]'):
        loc = dlg.locator(sel)
        print(f"  {sel}: {loc.count()}")
        for i in range(min(loc.count(), 3)):
            print("   ", describe(loc.nth(i)))

    print("\n--- elements with a star in the accessible name, inside dialog")
    star_loc = dlg.locator('[aria-label*="star" i]')
    print("  count:", star_loc.count())
    for i in range(min(star_loc.count(), 14)):
        print("   ", describe(star_loc.nth(i), f"[{i}]"))

    print("\n--- role=radio inside dialog")
    radios = dlg.locator('[role="radio"]')
    print("  count:", radios.count())
    for i in range(min(radios.count(), 10)):
        print("   ", describe(radios.nth(i), f"[{i}]"))

    print("\n--- buttons inside dialog")
    btns = dlg.locator('button, [role="button"]')
    print("  count:", btns.count())
    for i in range(min(btns.count(), 14)):
        print("   ", describe(btns.nth(i), f"[{i}]"))

    page.screenshot(path="artifacts/probe3.png")
    print("\nscreenshot -> artifacts/probe3.png")

store.close()
