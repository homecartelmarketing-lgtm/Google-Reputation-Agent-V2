"""Probe 6: get past the 'How your posts are used' tooltip covering the stars.

Strategy A: real mouse moves (does the tooltip clear?)
Strategy B: keyboard focus + Space on the radio (no pointer involved)
"""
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

IFRAME = S.COMPOSER_IFRAME


def checked(frame, tag=""):
    out = []
    for i in range(5):
        r = frame.locator(S.STAR_GROUP).locator('[role="radio"]').nth(i)
        try:
            out.append(f"{i + 1}:{r.get_attribute('aria-checked', timeout=1500)}")
        except Exception:
            out.append(f"{i + 1}:?")
    print(f"  {tag} aria-checked -> {' '.join(out)}")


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
    btn.click()
    page.wait_for_timeout(3500)

    frame = page.frame_locator(IFRAME)
    frame.locator(S.REVIEW_TEXTAREA[0]).wait_for(state="visible", timeout=15000)
    print("composer ready")

    # ---- Strategy A: sweep the mouse out through real move events
    page.mouse.move(1400, 30, steps=12)
    page.wait_for_timeout(500)
    page.mouse.move(6, 6, steps=12)
    page.wait_for_timeout(1200)
    page.screenshot(path="artifacts/probe6-a.png")

    group = frame.locator(S.STAR_GROUP)
    star5 = group.locator(S.star_in_group(5))

    clicked = False
    try:
        star5.click(timeout=5000)
        print("A: plain click OK")
        clicked = True
    except Exception as exc:
        print(f"A: plain click failed -> {type(exc).__name__}: {str(exc)[:120]}")

    if not clicked:
        try:
            star5.click(timeout=4000, force=True)
            print("A2: force click OK")
            clicked = True
        except Exception as exc:
            print(f"A2: force click failed -> {type(exc).__name__}: {str(exc)[:120]}")

    page.wait_for_timeout(800)
    checked(frame, "after-A")
    page.screenshot(path="artifacts/probe6-after-a.png")

    # ---- Strategy B: keyboard
    if not clicked:
        try:
            star5.focus(timeout=4000)
            page.wait_for_timeout(300)
            page.keyboard.press("Space")
            page.wait_for_timeout(900)
            print("B: focus + Space sent")
        except Exception as exc:
            print(f"B failed -> {type(exc).__name__}: {str(exc)[:120]}")
        checked(frame, "after-B")
        page.screenshot(path="artifacts/probe6-after-b.png")

    # what is actually on top at the star position?
    try:
        box = star5.bounding_box()
        print("star5 box:", box)
        if box:
            top = page.evaluate(
                "([x, y]) => { const el = document.elementFromPoint(x, y);"
                " return el ? el.tagName + ' ' + (el.className||'') : 'none'; }",
                [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2],
            )
            print("elementFromPoint at star centre:", top)
    except Exception as exc:
        print("hit-test failed:", exc)

store.close()
