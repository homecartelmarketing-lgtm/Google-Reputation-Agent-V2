"""Account onboarding.

Three paths, same destination — a profile directory holding a live Google
session:

  credential  email + password, driven by google_login.auto_login
  manual      window opens, a human signs in
  relogin     credential path against an existing profile whose session died

The profile directory is the artefact. Passwords are only held in memory
during the login call unless you keep them in accounts.csv for relogin.
"""
from __future__ import annotations

import csv
import shutil
import time
from pathlib import Path

from playwright.sync_api import Error as PWError

from .browser import (
    SessionExpired,
    browser_context,
    is_signed_in,
    session_valid,
    wait_for_login,
)
from .captcha import make_solver
from .config import ROOT, Config
from .db import Account, Store
from .google_login import (
    GOOGLE_LOGIN_URL,
    ChallengeRequired,
    LoginError,
    State,
    auto_login,
    classify,
)


def profile_path(cfg: Config, label: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in label)
    return cfg.profiles_dir / safe


# Deleting the whole profile throws away browsing history, cache and localStorage.
# A blank profile is exactly what makes Google ask for a captcha on sign-in, so
# the default reset only drops the auth cookies and keeps everything else.
COOKIE_FILES = (
    "Default/Network/Cookies",
    "Default/Network/Cookies-journal",
    "Default/Cookies",
    "Default/Cookies-journal",
)


def clear_session_cookies(prof: Path) -> int:
    killed = 0
    for rel in COOKIE_FILES:
        p = prof / rel
        if p.exists():
            try:
                p.unlink()
                killed += 1
            except OSError:
                pass
    return killed


def load_credentials(path: Path) -> list[dict[str, str]]:
    """CSV: label,email,password  (header optional, order fixed)."""
    if not path.exists():
        return []
    rows: list[dict[str, str]] = []
    with path.open(newline="", encoding="utf-8-sig") as fh:
        sample = fh.read(2048)
        fh.seek(0)
        has_header = "email" in sample.splitlines()[0].lower() if sample else False
        if has_header:
            reader = csv.DictReader(fh)
            for r in reader:
                if r.get("email") and r.get("password"):
                    rows.append({
                        "label": (r.get("label") or r["email"].split("@")[0]).strip(),
                        "email": r["email"].strip(),
                        "password": r["password"],
                    })
        else:
            reader = csv.reader(fh)
            for r in reader:
                if len(r) >= 3 and r[1].strip() and r[2]:
                    rows.append({"label": r[0].strip(), "email": r[1].strip(),
                                 "password": r[2]})
    return rows


def _finish_manual(page, ctx, cfg: Config, out) -> bool:
    out("")
    out("  a browser window is open. finish the challenge by hand")
    out("  (phone code, authenticator, captcha), then leave it alone.")
    out("")
    return wait_for_login(page, ctx, cfg.login_wait_seconds, out=out)


def add_account(store: Store, cfg: Config, label: str,
                email: str | None = None, password: str | None = None,
                manual: bool = False, out=print,
                allow_challenge: bool = True, fresh: bool = False,
                wipe: bool = False) -> Account:
    existing = store.get_account_by_label(label)
    prof = profile_path(cfg, label)
    if wipe and prof.exists():
        shutil.rmtree(prof, ignore_errors=True)
        out(f"profile wiped entirely: {prof}")
    elif fresh and prof.exists():
        n = clear_session_cookies(prof)
        out(f"auth cookies cleared ({n} file(s)) — history and cache kept")
    if existing:
        account = existing
        if email and account.email != email:
            store.conn.execute("UPDATE accounts SET email = ? WHERE id = ?", (email, account.id))
            store.conn.commit()
            account = store.get_account(account.id)  # type: ignore[assignment]
        out(f"account '{label}' exists (id={account.id}) — reusing profile")
    else:
        account = store.add_account(label, str(prof), email)

    with browser_context(cfg, prof, headless=False) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        if not manual and is_signed_in(ctx) and session_valid(ctx, page, cfg.nav_timeout_ms):
            out(f"profile already signed in — nothing to do for '{label}'")
            return account

        if manual or not password:
            page.goto(GOOGLE_LOGIN_URL, wait_until="domcontentloaded")
            if not _finish_manual(page, ctx, cfg, out):
                raise SessionExpired(
                    f"no Google session after {cfg.login_wait_seconds}s for '{label}'"
                )
            out(f"session captured for '{label}' -> {prof}")
            return account

        out(f"[{label}] signing in as {email}")
        page.goto(GOOGLE_LOGIN_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(1200)

        try:
            auto_login(page, ctx, email or "", password,
                       timeout_s=cfg.login_wait_seconds, out=out,
                       solver=make_solver(cfg.captcha),
                       max_captcha_attempts=cfg.captcha.max_attempts,
                       click_captcha=cfg.captcha.click_checkbox)
        except ChallengeRequired as exc:
            out(f"  challenge: {exc}")
            if not allow_challenge:
                raise
            if not _finish_manual(page, ctx, cfg, out):
                raise SessionExpired(
                    f"challenge not completed for '{label}' within "
                    f"{cfg.login_wait_seconds}s"
                )
        except LoginError:
            store.set_account_status(account.id, "dead")
            raise

        if not is_signed_in(ctx):
            raise SessionExpired(f"login reported done but no SID cookie for '{label}'")
        if not session_valid(ctx, page, cfg.nav_timeout_ms):
            store.set_account_status(account.id, "dead")
            raise SessionExpired(
                f"cookies landed for '{label}' but Google reports the session as "
                f"signed out — account likely flagged; retry later"
            )
        out(f"session captured for '{label}' -> {prof}")
    return account


def relogin(store: Store, cfg: Config, account: Account, password: str,
            out=print, headless: bool = True) -> bool:
    """Re-authenticate a dead profile in place. Returns True on success.

    Raises ChallengeRequired when Google wants a human — the caller decides
    whether to surface that to the operator or skip the account.
    """
    prof = Path(account.profile_dir)
    prof.mkdir(parents=True, exist_ok=True)
    with browser_context(cfg, prof, headless=headless) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if is_signed_in(ctx):
            return True
        page.goto(GOOGLE_LOGIN_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(1200)
        try:
            auto_login(page, ctx, account.email or "", password,
                       timeout_s=min(cfg.login_wait_seconds, 120),
                       out=out, allow_challenge=False,
                       click_captcha=cfg.captcha.click_checkbox)
        except ChallengeRequired:
            raise
        except LoginError as exc:
            store.set_account_status(account.id, "dead")
            out(f"[{account.label}] relogin failed: {exc}")
            return False
        ok = is_signed_in(ctx)
        if ok and not session_valid(ctx, page, cfg.nav_timeout_ms):
            ok = False
            out(f"[{account.label}] relogin produced cookies but no live session")
        if ok:
            store.set_account_status(account.id, "active")
        return ok


def verify_account(store: Store, cfg: Config, account: Account, out=print) -> bool:
    """Definitive liveness check. Cookie presence is not enough — Google keeps
    SID in place after revoking a session, so this reads the account page."""
    prof = Path(account.profile_dir)
    if not prof.exists():
        out(f"[{account.label}] profile dir missing: {prof}")
        return False
    with browser_context(cfg, prof, headless=True) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        ok = session_valid(ctx, page, cfg.nav_timeout_ms)
    if not ok:
        store.set_account_status(account.id, "dead")
        out(f"[{account.label}] session dead — needs relogin")
    return ok


def _announce_challenge(out, account: Account, challenge: str,
                        timeout_s: int) -> None:
    out("")
    out("  ┌──────────────────────────────────────────────────────────────┐")
    out("  │  ACTION NEEDED — ONE CLICK IN THE OPEN BROWSER WINDOW        │")
    out("  └──────────────────────────────────────────────────────────────┘")
    out(f"  Google is asking: {challenge}")
    out("")
    out(f"  1. Switch to the Chromium window. It is signing in as")
    out(f"     {account.email or account.label}")
    out("  2. Tick 'I'm not a robot'. If it shows an image grid, clear it.")
    out("  3. Touch nothing else. The password is typed for you and the")
    out("     flow continues on its own once the box is ticked.")
    out("")
    out(f"  This process holds for {timeout_s // 60} min and resumes automation")
    out("  the moment the challenge disappears.")
    out("")


def solve_account(store: Store, cfg: Config, account: Account,
                  timeout_s: int = 600, out=print) -> bool:
    prof = Path(account.profile_dir)
    prof.mkdir(parents=True, exist_ok=True)

    with browser_context(cfg, prof, headless=False) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        if is_signed_in(ctx) and session_valid(ctx, page, cfg.nav_timeout_ms):
            store.set_account_status(account.id, "active")
            out(f"[{account.label}] already signed in")
            return True

        page.goto(GOOGLE_LOGIN_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(1200)

        solver = make_solver(cfg.captcha)
        if solver:
            out(f"[{account.label}] captcha solver armed: {solver.name}")
        elif cfg.captcha.enabled:
            out(f"[{account.label}] captcha solving enabled but no API key "
                f"({cfg.captcha.api_key_env}) — human path only")

        challenge: str | None = None
        password = _password_for(account)

        if password and account.email:
            # The captcha arrives *before* the password field on a flagged
            # account. One shot at automation leaves the human to finish the
            # whole flow by hand, so this loops: automate -> stop at the
            # challenge -> wait for the human to clear it -> automate again.
            # Ticking the box is the only manual step; the password typing
            # resumes on its own.
            deadline = time.time() + timeout_s
            announced = False

            while time.time() < deadline and not is_signed_in(ctx):
                try:
                    auto_login(page, ctx, account.email, password,
                               timeout_s=max(30, min(180, int(deadline - time.time()))),
                               out=out, allow_challenge=True,
                               solver=solver,
                               max_captcha_attempts=cfg.captcha.max_attempts,
                               click_captcha=cfg.captcha.click_checkbox)
                    break
                except ChallengeRequired as exc:
                    challenge = str(exc)
                    if not announced:
                        _announce_challenge(out, account, challenge, timeout_s)
                        announced = True
                    try:
                        page.bring_to_front()
                    except PWError:
                        pass

                    # Watch the classified state. As soon as it is no longer a
                    # challenge, the human acted — hand back to automation.
                    while time.time() < deadline and not is_signed_in(ctx):
                        state = classify(page, ctx)
                        if state not in (State.CAPTCHA, State.TOTP, State.PHONE):
                            out(f"  challenge cleared — resuming automation ({state.value})")
                            break
                        try:
                            page.wait_for_timeout(2000)
                        except PWError:
                            if not ctx.pages:
                                try:
                                    page = ctx.new_page()
                                except PWError:
                                    out(f"[{account.label}] window closed — stopping")
                                    return False
                except LoginError as exc:
                    out(f"[{account.label}] credential sign-in refused: {exc}")
                    break

        if not is_signed_in(ctx):
            out(f"[{account.label}] no session after {timeout_s}s")
            return False

        # Let Google finish writing its cookies before judging them.
        try:
            page.wait_for_timeout(2500)
        except PWError:
            pass
        if not session_valid(ctx, page, cfg.nav_timeout_ms):
            store.set_account_status(account.id, "dead")
            out(f"[{account.label}] cookies appeared but the session reads as signed out")
            return False

        store.set_account_status(account.id, "active")
        out(f"[{account.label}] session captured -> {prof}")
        return True


def _password_for(account: Account) -> str | None:
    """Pull the password out of accounts.csv when the account has an email."""
    if not account.email:
        return None
    for row in load_credentials(ROOT / "accounts.csv"):
        if row["email"].lower() == account.email.lower():
            return row["password"]
    return None
