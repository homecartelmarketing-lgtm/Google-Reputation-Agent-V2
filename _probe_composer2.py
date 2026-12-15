"""Deeper probe: what are the rating stars actually made of?"""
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

JS = r"""
() => {
  const res = {starish: [], composer: null, buttons: [], editors: []};

  // Anything whose accessible name mentions a star.
  document.querySelectorAll('*').forEach(el => {
    if (el.children.length > 3) return;
    const a = (el.getAttribute('aria-label') || '') + '|' +
              (el.getAttribute('title') || '') + '|' +
              (el.getAttribute('data-tooltip') || '');
    if (/star/i.test(a)) {
      res.starish.push({
        tag: el.tagName, role: el.getAttribute('role'),
        aria: el.getAttribute('aria-label'),
        cls: (el.className || '').toString().slice(0, 70),
        outer: el.outerHTML.slice(0, 200),
      });
    }
  });

  // Anything classed like a star widget.
  document.querySelectorAll('.kvMYJc, [class*="star" i], [data-rating]').forEach(el => {
    if (res.starish.length > 40) return;
    res.starish.push({
      tag: el.tagName, role: el.getAttribute('role'),
      aria: el.getAttribute('aria-label'),
      cls: (el.className || '').toString().slice(0, 70),
      outer: el.outerHTML.slice(0, 200),
    });
  });

  // The composer dialog: pick the largest dialog-ish container.
  let best = null, bestLen = 0;
  document.querySelectorAll('div[role="dialog"], div[jsname]').forEach(d => {
    const t = d.innerText || '';
    if (t.includes('Share details of your own experience') && t.length > bestLen) {
      best = d; bestLen = t.length;
    }
  });
  if (best) {
    res.composer = {
      len: bestLen,
      html: best.innerHTML.slice(0, 6000),
    };
  }

  document.querySelectorAll('[role="button"], button, span[jsaction]').forEach(b => {
    if (b.children.length > 2) return;
    const t = (b.innerText || '').trim();
    if (t === 'Post' || /^post$/i.test(t)) {
      res.buttons.push({tag: b.tagName, text: t,
                        cls: (b.className || '').toString().slice(0, 60),
                        outer: b.outerHTML.slice(0, 260)});
    }
  });

  document.querySelectorAll('textarea, div[contenteditable="true"], div[role="textbox"]').forEach(t => {
    if (t.offsetParent === null) return;
    res.editors.push({
      tag: t.tagName, role: t.getAttribute('role'),
      aria: t.getAttribute('aria-label'),
      cls: (t.className || '').toString().slice(0, 60),
      outer: t.outerHTML.slice(0, 260),
    });
  });

  return res;
}
"""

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
    page.wait_for_timeout(1200)
    page.mouse.move(8, 8)          # park the cursor so tooltips don't cover the stars
    page.wait_for_timeout(2600)

    data = page.evaluate(JS)

    print(f"=== star-ish nodes: {len(data['starish'])}")
    seen = set()
    for s in data["starish"]:
        key = (s["tag"], s["role"], s["aria"], s["cls"])
        if key in seen:
            continue
        seen.add(key)
        print(f"  <{s['tag']}> role={s['role']} aria={s['aria']!r} cls={s['cls'][:48]!r}")
        print(f"     {s['outer'][:180]}")

    print(f"\n=== post-ish buttons: {len(data['buttons'])}")
    for b in data["buttons"][:6]:
        print(f"  <{b['tag']}> text={b['text']!r} cls={b['cls'][:40]!r}")
        print(f"     {b['outer'][:200]}")

    print(f"\n=== editors: {len(data['editors'])}")
    for e in data["editors"][:6]:
        print(f"  <{e['tag']}> role={e['role']} aria={e['aria']!r} cls={e['cls'][:40]!r}")
        print(f"     {e['outer'][:200]}")

    if data["composer"]:
        print(f"\n=== composer html (len {data['composer']['len']}) ===")
        print(data["composer"]["html"][:5000])
    else:
        print("\n=== composer dialog not located by text ===")

    page.screenshot(path="artifacts/composer-probe2.png")
    print("\nscreenshot -> artifacts/composer-probe2.png")

store.close()
