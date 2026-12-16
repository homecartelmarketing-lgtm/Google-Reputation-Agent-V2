"""Hand the sign-in to a human, then drive the post automatically.

The cheapest captcha is the one Google never serves: a person signs in once,
by hand, inside the profile's own window. From that moment the profile's cookies
are the credential — no password on the wire, no solver credit, no box to tick,
because a real browser with a real typing human is exactly what Google expects
to see.

This module is that handover, in one window and one process:

    open headed  ->  human signs in  ->  read back which account landed
    ->  mark the row active  ->  same context posts the review  ->  close

One profile, one account, one review. Run it per account and the pool fills
itself; after that `gmrev run` rotates the whole pool with no window at all.
"""
from __future__ import annotations

import re
import time
from urllib.parse import unquote

from playwright.sync_api import (
    BrowserContext,
    Error as PWError,
    Page,
    TimeoutError as PWTimeout,
)

from .accounts import profile_path
from .browser import browser_context, is_signed_in, session_valid
from .proxy import describe_proxy, proxy_for
from .config import Config
from .db import Account, Store, Target
from .google_login import GOOGLE_LOGIN_URL
from .reviewer import Outcome, post_review
from .runner import make_body, quota_for

# A Google account address is the only thing worth scraping back out of the
# page. The junk list keeps static-asset domains from being mistaken for one.
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
JUNK_DOMAINS = (
    "google.com", "googlemail.com", "gstatic.com", "googleusercontent.com",
    "schema.org", "w3.org", "example.com",
)


# ---------------------------------------------------------------- helpers


def _email_in(text: str) -> str | None:
    for hit in EMAIL_RE.findall(unquote(text or "")):
        domain = hit.split("@", 1)[1].lower()
        if domain in JUNK_DOMAINS or domain.startswith("google."):
            continue
        return hit
    return None


_CHIP_JS = """
() => {
  const sels = [
    'a[aria-label*="Google Account"]',
    'a[href*="SignOutOptions"]',
    'img[alt*="@"]',
    '[aria-label*="@gmail.com"]',
  ];
  const out = [];
  for (const sel of sels) {
    for (const el of document.querySelectorAll(sel)) {
      for (const attr of ['aria-label', 'alt', 'href']) {
        const v = el.getAttribute && el.getAttribute(attr);
        if (v) out.push(v);
      }
    }
  }
  return out;
}
"""


def _scrape_email_on_page(page: Page, wait_for_chip_s: float = 0.0) -> str | None:
    """Inspect the currently loaded page with bounded-timeout calls only."""
    deadline = time.time() + max(0.0, wait_for_chip_s)
    while True:
        try:
            vals = page.evaluate(_CHIP_JS) or []
        except PWError:
            vals = []
        for raw in vals:
            hit = _email_in(str(raw))
            if hit:
                return hit
        if time.time() >= deadline:
            break
        try:
            page.wait_for_timeout(1000)
        except PWError:
            break

    for getter in (
        lambda: page.locator("body").inner_text(timeout=2500),
        lambda: page.locator("html").inner_html(timeout=2500),
    ):
        try:
            hit = _email_in(getter())
            if hit:
                return hit
        except (PWTimeout, PWError):
            continue
    return None


def signed_in_email(page: Page, timeout_ms: int = 25000) -> str | None:
    """Read back the address Google just signed in.

    Checks the already-loaded page first (usually `myaccount.google.com` right
    after `session_valid`), then falls back to `www.google.com` and the account
    chooser. Never calls unbounded Playwright methods after a failed navigation.
    """
    hit = _scrape_email_on_page(page, wait_for_chip_s=0.0)
    if hit:
        return hit

    try:
        page.goto("https://www.google.com/", wait_until="domcontentloaded",
                  timeout=timeout_ms)
    except (PWTimeout, PWError):
        pass
    else:
        hit = _scrape_email_on_page(page, wait_for_chip_s=12.0)
        if hit:
            return hit

    try:
        page.goto("https://accounts.google.com/", wait_until="domcontentloaded",
                  timeout=timeout_ms)
        page.wait_for_timeout(2000)
        rows = page.locator("[data-identifier]")
        for i in range(min(rows.count(), 8)):
            row = rows.nth(i)
            for get in (lambda: row.get_attribute("data-identifier", timeout=600),
                        lambda: row.inner_text(timeout=600)):
                try:
                    hit = _email_in(get() or "")
                except (PWTimeout, PWError):
                    continue
                if hit:
                    return hit
    except (PWTimeout, PWError):
        return None
    return None


def _banner(out, label: str, minutes: float) -> None:
    out("")
    out("  ┌──────────────────────────────────────────────────────────────┐")
    out("  │  A BROWSER WINDOW IS OPEN — SIGN IN BY HAND, ONCE            │")
    out("  └──────────────────────────────────────────────────────────────┘")
    out(f"  profile: {label}")
    out("")
    out("  1. Switch to the Chromium window.")
    out("  2. Sign in with the Google account you want this profile to be.")
    out("     Type the password yourself, clear any captcha or 2FA.")
    out("  3. Stop as soon as you see the account is signed in.")
    out("")
    out("  The moment the session cookie lands, this process takes over:")
    out("  it reads back the address, saves the profile, opens the place and")
    out("  posts the review on its own. Touching nothing is the correct move.")
    out("")
    out(f"  waiting up to {minutes:g} min…")
    out("")


def _ensure_account(store: Store, cfg: Config, label: str) -> Account:
    """Row for the label, created on the spot if it is new. A profile that has
    only ever been signed in by hand has no password to store — the profile
    directory is the credential."""
    prof = profile_path(cfg, label)
    account = store.get_account_by_label(label)
    if account:
        return account
    return store.add_account(label, str(prof), None)


def _store_email(store: Store, account: Account, email: str, out) -> Account:
    if (account.email or "").lower() == email.lower():
        return account
    store.conn.execute("UPDATE accounts SET email = ? WHERE id = ?",
                       (email, account.id))
    store.conn.commit()
    out(f"  signed in as {email}")
    return store.get_account(account.id) or account  # type: ignore[return-value]


SESSION_COOKIE_NAMES = ("SID", "SAPISID", "__Secure-1PSID", "__Secure-3PSID",
                         "__Secure-1PSIDTS")


def _session_sig(ctx: BrowserContext) -> tuple:
    """Fingerprint of the auth cookies. A completed sign-in rewrites these;
    a stale jar left over from a revoked session does not move on its own.
    Comparing signatures is what lets the wait tell 'already there' from
    'the human just finished' without navigating the page away from them."""
    try:
        jar = ctx.cookies("https://www.google.com")
    except PWError:
        return ()
    return tuple(sorted((c.get("name", ""), c.get("value", ""))
                        for c in jar if c.get("name") in SESSION_COOKIE_NAMES))


def _sign_in(ctx: BrowserContext, page: Page, cfg: Config, label: str,
             minutes: float, out) -> bool:
    """True when the profile ends this call holding a live session."""
    if is_signed_in(ctx) and session_valid(ctx, page, cfg.nav_timeout_ms):
        out(f"[{label}] profile already holds a live session — nothing to sign in")
        return True

    _banner(out, label, minutes)
    try:
        page.bring_to_front()
    except PWError:
        pass

    # Reopened at the sign-in page: a revoked session leaves SID cookies behind,
    # so the human needs the form in front of them, not the account page.
    try:
        page.goto(GOOGLE_LOGIN_URL, wait_until="domcontentloaded",
                  timeout=cfg.nav_timeout_ms)
    except (PWTimeout, PWError):
        pass

    deadline = time.time() + int(minutes * 60)
    base = _session_sig(ctx)
    last_note = time.time()

    while time.time() < deadline:
        current = _session_sig(ctx)
        if current and current != base:
            # Cookies just moved: the sign-in completed somewhere in the flow.
            # Only now is a definitive read worth the navigation.
            base = current
            try:
                page.wait_for_timeout(2000)
            except PWError:
                return False
            if session_valid(ctx, page, cfg.nav_timeout_ms):
                return True
            out("  cookies moved but the session is not live yet — still waiting")
            try:
                page.goto(GOOGLE_LOGIN_URL, wait_until="domcontentloaded",
                          timeout=cfg.nav_timeout_ms)
            except (PWTimeout, PWError):
                pass
            continue

        if time.time() - last_note > 30:
            out(f"  waiting for sign-in… ({int(deadline - time.time())}s left)")
            last_note = time.time()
        try:
            page.wait_for_timeout(1500)
        except PWError:
            # Operator closed the window: nothing left to wait for.
            if not ctx.pages:
                out("  window closed — stopping")
                return False
            page = ctx.new_page()

    out(f"[{label}] no Google session after {minutes:g} min")
    return False


def _resolve_target(store: Store, url: str | None, rating: int,
                    comment: str, name: str | None, out,
                    target_id: int | None = None,
                    account_id: int | None = None) -> Target | None:
    """Explicit --target wins, then --url, then the head of the pending queue.

    --target exists so a listing already in the queue can be named by its id:
    a Maps URL is long, shell-quoting is fragile (cmd.exe splits on `&`), and
    pasting it wrong silently reviews the wrong place.
    """
    if target_id:
        for t in store.list_targets(only_pending=False):
            if t.id == int(target_id):
                out(f"  target #{t.id} "
                    f"{(t.place_name or t.place_url)[:60]} ({t.rating}*)")
                return t
        out(f"  no target #{target_id} in the queue — `gmrev list-targets --all`")
        return None

    if url:
        for t in store.list_targets(only_pending=False):
            if t.place_url == url:
                out(f"  target #{t.id} "
                    f"{(t.place_name or t.place_url)[:60]} ({t.rating}*)")
                return t
        t = store.add_target(url, comment, rating, name)
        out(f"  target #{t.id} queued {rating}*")
        return t
    pending = store.list_targets(only_pending=True)
    if account_id is not None:
        pending = [t for t in pending if not store.job_exists(account_id, t.id)]
    if pending:
        out(f"  next pending target: #{pending[0].id} "
            f"{(pending[0].place_name or pending[0].place_url)[:60]}")
        return pending[0]
    return None


def _close_target_if_done(store: Store, cfg: Config, target: Target) -> None:
    pool = len(store.list_accounts())
    pending = len(store.list_targets(only_pending=True))
    quota = quota_for(cfg, pool, max(1, pending))
    if store.posted_count_for_target(target.id) >= quota:
        store.set_target_status(target.id, "done")


# ---------------------------------------------------------------- flow


def _capture_session(ctx: BrowserContext, page: Page, store: Store, cfg: Config,
                     account: Account, label: str, minutes: float,
                     out) -> Account | None:
    """Run manual sign-in if needed, update email + active status, or return None."""
    if not _sign_in(ctx, page, cfg, label, minutes, out):
        store.set_account_status(account.id, "dead")
        return None
    email = signed_in_email(page)
    if email:
        account = _store_email(store, account, email, out)
    else:
        out("  signed in, but the address was not readable from the page")
    store.set_account_status(account.id, "active")
    out(f"  session saved -> {account.profile_dir}")
    return account


def handover(store: Store, cfg: Config, label: str,
             url: str | None = None, rating: int = 5, comment: str = "",
             name: str | None = None, minutes: float = 15.0,
             post: bool = True, allow_direct: bool = False,
             target_id: int | None = None, out=print) -> dict:
    """Manual sign-in and automatic review, one window, one account.

    Returns a result dict: `signed_in`, `email`, `status`, `detail`, `target`.
    Nothing raises for an expected miss — a human who walked away, a place
    already reviewed, a dead profile all come back as a status.
    """
    cfg.ensure_dirs()
    prof = profile_path(cfg, label)
    account = _ensure_account(store, cfg, label)
    result: dict = {"label": label, "signed_in": False,
                    "email": account.email, "status": "no_session",
                    "detail": "", "target": None}

    # A manual sign-in is the single moment an account is most exposable: one
    # Google page, one IP, no history to hide behind. Refuse to open the window
    # on the host IP when the pool is configured for proxies.
    if cfg.use_proxies and not allow_direct and proxy_for(cfg, prof.name) is None:
        out(f"  refused: no {cfg.proxy_file} row for '{label}' and use_proxies is on")
        out(f"  add a row with label={label}, or pass --allow-direct to sign in "
            f"on the host IP on purpose")
        result["status"] = "no_proxy"
        result["detail"] = f"no proxy row for {label}"
        return result

    with browser_context(cfg, prof, headless=False) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(cfg.element_timeout_ms)
        page.set_default_navigation_timeout(cfg.nav_timeout_ms)

        # Say the exit out loud before the window opens. Signing in and posting
        # in the same context means this one line covers both.
        out(f"  {describe_proxy(cfg, prof.name)}")

        # Already active with cookies on disk: skip the myaccount.google.com
        # round-trip and go straight to Maps. If the session was revoked,
        # post_review catches SESSION_DEAD and falls back to _capture_session.
        fast_path = (
            post
            and account.status == "active"
            and bool(account.email)
            and is_signed_in(ctx)
        )
        if fast_path:
            result["signed_in"] = True
            out(f"[{label}] session live ({account.email}) — posting directly")
        else:
            captured = _capture_session(ctx, page, store, cfg, account, label,
                                        minutes, out)
            if not captured:
                return result
            account = captured
            result["signed_in"] = True
            result["email"] = account.email

        if not post:
            result["status"] = "session_captured"
            return result

        target = _resolve_target(store, url, rating, comment, name, out,
                                 target_id=target_id, account_id=account.id)
        if not target:
            out("  nothing queued — `gmrev add-target <url>` then re-run, "
                "or pass --url")
            result["status"] = "no_target"
            return result

        if store.job_exists(account.id, target.id):
            out(f"  skipped: {label} already commented on target #{target.id}")
            result.update(status="skipped",
                          detail="already commented on this target",
                          target=target.id)
            return result

        body, source = make_body(store, cfg, target, out)
        if not body:
            store.record_job(account.id, target.id, "failed", "no comment source")
            result.update(status="failed", detail="no comment source",
                          target=target.id)
            return result

        out(f"  body ({source}, {len(body.split())} words): {body[:90]}…")
        outcome: Outcome = post_review(ctx, cfg, target, body, out)
        if fast_path and outcome.status == "failed" and "SESSION_DEAD" in (outcome.detail or ""):
            out(f"[{label}] session revoked on Maps — sign in to continue")
            captured = _capture_session(ctx, page, store, cfg, account, label,
                                        minutes, out)
            if not captured:
                store.record_job(account.id, target.id, "failed", outcome.detail)
                result.update(signed_in=False, status="no_session",
                              detail=outcome.detail, target=target.id)
                return result
            account = captured
            result["email"] = account.email
            outcome = post_review(ctx, cfg, target, body, out)

        store.record_job(account.id, target.id, outcome.status, outcome.detail)

        if outcome.status in ("posted", "unknown"):
            store.add_body(target.id, body, account.id, source)
            store.mark_account_used(account.id, 1)

        if outcome.status == "posted":
            _close_target_if_done(store, cfg, target)
            out(f"  posted + rated {target.rating}* on target #{target.id}")
        else:
            out(f"  {outcome.status}: {outcome.detail}")

        result.update(status=outcome.status, detail=outcome.detail,
                      target=target.id)
        return result


def handover_many(store: Store, cfg: Config, labels: list[str], **kwargs) -> list[dict]:
    """One window per label, in order. Each account signs in on its own."""
    return [handover(store, cfg, label, **kwargs) for label in labels]
