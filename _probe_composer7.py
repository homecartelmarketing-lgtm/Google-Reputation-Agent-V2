"""Probe 7: remove the sticky tooltip node, then click the stars."""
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

KILL_TOOLTIP = """
() => {
  const killed = {tooltips: 0, infoButtons: 0};
  const all = [];
  const walk = (root) => {
    root.querySelectorAll('*').forEach(el => {
      all.push(el);
      if (el.shadowRoot) walk(el.shadowRoot);
    });
  };
  walk(document);

  all.forEach(el => {
    if (el.tagName === 'DIV' || el.tagName === 'SPAN') {
      const t = (el.innerText || '');
      if (t.startsWith('How your posts appear') && t.includes('How your posts are used')
          && el.parentElement) {
        el.remove();
        killed.tooltips++;
      }
    }
    const aria = el.getAttribute && el.getAttribute('aria-label');
    if (aria && /learn more about writing reviews/i.test(aria)) {
      el.remove();
      killed.infoButtons++;
    }
  });
  return killed;
}
"""


def checked(frame, tag):
    out = []
    for i in range(5):
        r = frame.locator(S.STAR_GROUP).locator('[role="radio"]').nth(i)
        try:
            out.append(f"{i + 1}:{r.get_attribute('aria-checked', timeout=1500)}")
        except Exception:
            out.append(f"{i + 1}:?")
    print(f"  {tag} -> {' '.join(out)}")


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

    frame = None
    for f in page.frames:
        if "LoadWriteWidget" in f.url:
            frame = f
            break
    if not frame:
        print("composer frame not found")
        sys.exit(1)
    print("composer frame:", frame.url[:80])

    frame.locator(S.REVIEW_TEXTAREA[0]).wait_for(state="visible", timeout=15000)
    print("composer ready")

    print("killed:", frame.evaluate(KILL_TOOLTIP))
    page.wait_for_timeout(400)
    page.screenshot(path="artifacts/probe7-cleared.png")

    star5 = frame.locator(S.STAR_GROUP).locator(S.star_in_group(5))
    box = star5.bounding_box()
    print("star5 box:", box)

    try:
        star5.click(timeout=6000)
        print("click: OK")
    except Exception as exc:
        print(f"click failed -> {type(exc).__name__}: {str(exc)[:100]}")

    page.wait_for_timeout(900)
    checked(frame, "after click")
    page.screenshot(path="artifacts/probe7-after.png")

    # type a body and inspect the Post button state
    ta = frame.locator(S.REVIEW_TEXTAREA[0])
    ta.click()
    ta.press_sequentially("Testing the composer end to end, ignore.", delay=40)
    page.wait_for_timeout(1200)

    posts = frame.locator('button:has-text("Post")')
    print("post buttons:", posts.count())
    for i in range(posts.count()):
        p = posts.nth(i)
        try:
            info = p.evaluate(
                "el => ({dis: !!el.disabled, txt: (el.innerText||'').trim(), "
                "aria: el.getAttribute('aria-label')})", timeout=2000)
            print(f"  [{i}] text={info['txt']!r} disabled={info['dis']} aria={info['aria']!r}")
        except Exception as exc:
            print(f"  [{i}] err {type(exc).__name__}")

    page.screenshot(path="artifacts/probe7-typed.png")
    print("screenshots written")

store.close()
