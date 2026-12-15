"""Probe the review composer DOM. Read-only — never clicks Post."""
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

JS = """
() => {
  const out = {radiogroups: [], radios: [], buttons: [], textareas: []};

  document.querySelectorAll('[role="radiogroup"]').forEach((g, i) => {
    const radios = Array.from(g.querySelectorAll('[role="radio"]')).slice(0, 6);
    out.radiogroups.push({
      index: i,
      aria: g.getAttribute('aria-label') || '',
      cls: g.className || '',
      count: g.querySelectorAll('[role="radio"]').length,
      labels: radios.map(r => r.getAttribute('aria-label')),
      outer: g.outerHTML.slice(0, 400),
    });
  });

  document.querySelectorAll('[role="radio"]').forEach(r => {
    if ((r.getAttribute('aria-label') || '').match(/star/i)) {
      out.radios.push({
        aria: r.getAttribute('aria-label'),
        outer: r.outerHTML.slice(0, 220),
      });
    }
  });

  document.querySelectorAll('button').forEach(b => {
    const t = (b.innerText || '').trim();
    const a = b.getAttribute('aria-label') || '';
    if (t === 'Post' || /post/i.test(a)) {
      out.buttons.push({text: t, aria: a, disabled: b.disabled,
                        outer: b.outerHTML.slice(0, 240)});
    }
  });

  document.querySelectorAll('textarea, div[contenteditable="true"]').forEach(t => {
    out.textareas.push({
      tag: t.tagName,
      aria: t.getAttribute('aria-label') || '',
      cls: t.className || '',
      outer: t.outerHTML.slice(0, 240),
    });
  });

  return out;
}
"""

with browser_context(cfg, Path(acc.profile_dir), headless=False) as ctx:
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(target.place_url, wait_until="domcontentloaded", timeout=cfg.nav_timeout_ms)
    page.wait_for_timeout(3000)

    for sel in S.CONSENT:
        try:
            if page.locator(sel).first.is_visible(timeout=700):
                page.locator(sel).first.click()
                page.wait_for_timeout(1500)
                break
        except Exception:
            pass

    btn = None
    for sel in S.WRITE_REVIEW:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=2000):
                btn = loc
                print("write-review selector:", sel)
                break
        except Exception:
            pass
    if not btn:
        print("no write-review button")
        sys.exit(1)

    btn.click()
    page.wait_for_timeout(3500)

    data = page.evaluate(JS)
    print("\n=== radiogroups:", len(data["radiogroups"]))
    for g in data["radiogroups"][:8]:
        print(f"  [{g['index']}] count={g['count']} aria={g['aria']!r} cls={g['cls'][:60]!r}")
        print(f"       labels={g['labels']}")

    print("\n=== star radios:", len(data["radios"]))
    for r in data["radios"][:8]:
        print(f"  aria={r['aria']!r}")
        print(f"    {r['outer'][:200]}")

    print("\n=== post buttons:", len(data["buttons"]))
    for b in data["buttons"][:5]:
        print(f"  text={b['text']!r} aria={b['aria']!r} disabled={b['disabled']}")
        print(f"    {b['outer'][:220]}")

    print("\n=== text targets:", len(data["textareas"]))
    for t in data["textareas"][:6]:
        print(f"  <{t['tag']}> aria={t['aria']!r} cls={t['cls'][:50]!r}")

    page.screenshot(path="artifacts/composer-probe.png")
    print("\nscreenshot -> artifacts/composer-probe.png")

store.close()
