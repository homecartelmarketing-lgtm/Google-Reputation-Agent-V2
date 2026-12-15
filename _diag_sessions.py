"""Diagnose acct2: is the profile really authenticated?"""
from pathlib import Path

from gmrev.config import Config
from gmrev.db import Store
from gmrev.browser import browser_context, is_signed_in

cfg = Config.load()
store = Store(cfg.db_path)

for label in ("acct1", "acct2"):
    acc = store.get_account_by_label(label)
    print(f"\n=== {label}  {acc.profile_dir}")
    with browser_context(cfg, Path(acc.profile_dir), headless=True) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        print("  cookies at google.com:", sorted(
            {c["name"] for c in ctx.cookies("https://www.google.com")} & {
                "SID", "HSID", "SSID", "APISID", "SAPISID",
                "__Secure-1PSID", "__Secure-3PSID", "OSID",
            }))
        page.goto("https://myaccount.google.com/", wait_until="domcontentloaded",
                  timeout=cfg.nav_timeout_ms)
        page.wait_for_timeout(3000)
        body = page.locator("body").inner_text(timeout=4000)[:300].replace("\n", " ")
        print("  myaccount url:", page.url[:80])
        print("  myaccount text:", body[:200])
        print("  is_signed_in:", is_signed_in(ctx))
        page.screenshot(path=f"artifacts/diag-{label}.png")

store.close()
