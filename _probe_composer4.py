"""Probe 4: is the composer in a child frame, or behind a closed shadow root?"""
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


def frame_report(page):
    print(f"frames: {len(page.frames)}")
    for f in page.frames:
        try:
            n_area = f.locator("textarea").count()
            n_star = f.locator('[aria-label*="star" i]').count()
            n_post = f.locator('button:has-text("Post")').count()
            n_edit = f.locator('div[contenteditable="true"]').count()
            body = f.locator("body").inner_text(timeout=1200)[:80].replace("\n", " ")
        except Exception as exc:
            n_area = n_star = n_post = n_edit = -1
            body = f"<err {type(exc).__name__}>"
        print(f"  url={f.url[:90]}")
        print(f"     textarea={n_area} star={n_star} post={n_post} editable={n_edit}")
        print(f"     body={body!r}")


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

    print("--- frames BEFORE click")
    frame_report(page)

    btn.click()
    page.mouse.move(8, 8)
    page.wait_for_timeout(5000)

    print("\n--- frames AFTER click")
    frame_report(page)

    # Does any element anywhere have a shadow root that we can't reach?
    shadow = page.evaluate("""
    () => {
      let open = 0, closed = 0;
      const walk = (root) => {
        root.querySelectorAll('*').forEach(el => {
          if (el.shadowRoot) { open++; walk(el.shadowRoot); }
        });
      };
      walk(document);
      return {open};
    }
    """)
    print("\nopen shadow roots in main doc:", shadow)

    # Deep text search for the composer placeholder across the whole DOM graph
    hit = page.evaluate("""
    () => {
      const needle = 'Share details of your own experience';
      const found = [];
      const walk = (root, depth) => {
        root.querySelectorAll('*').forEach(el => {
          if (el.shadowRoot) walk(el.shadowRoot, depth + 1);
        });
        const all = root.querySelectorAll('textarea, div[contenteditable="true"]');
        all.forEach(el => found.push({
          tag: el.tagName, depth,
          aria: el.getAttribute('aria-label'),
          ph: el.getAttribute('placeholder') || el.getAttribute('aria-placeholder'),
        }));
      };
      walk(document, 0);
      return {count: found.length, sample: found.slice(0, 8), needle};
    }
    """)
    print("\nshadow-piercing editable scan:", hit)

    page.screenshot(path="artifacts/probe4.png")
    print("\nscreenshot -> artifacts/probe4.png")

store.close()
