"""Credential sign-in for Google.

State machine, not a script: Google serves a different sequence depending on
account age, IP reputation and whether the profile has history. Each tick reads
the page, classifies it, and acts. Anything it cannot solve by itself is
reported with a screenshot so a human can finish it in the same window.

Terminal states raise LoginError. Intermediate challenge states (phone, TOTP,
captcha) raise ChallengeRequired, which the caller turns into "open it headed
and ask the human" — never a silent failure.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from enum import Enum

from playwright.sync_api import BrowserContext, Error as PWError, Page, TimeoutError as PWTimeout

from . import captcha as captcha_mod
from .browser import is_signed_in


class LoginError(RuntimeError):
    """Credentials rejected or the browser was refused. Not retryable."""


class ChallengeRequired(RuntimeError):
    """Google wants a human: phone code, TOTP, or a captcha."""


class State(str, Enum):
    SIGNED_IN = "signed_in"
    EMAIL = "email"
    PASSWORD = "password"
    CHOOSE_ACCOUNT = "choose_account"
    CONSENT = "consent"
    SPEEDBUMP = "speedbump"
    PASSKEY = "passkey"
    TOTP = "totp"
    PHONE = "phone"
    CAPTCHA = "captcha"
    UNSECURE = "unsecure_browser"
    WRONG_PASSWORD = "wrong_password"
    BLOCKED = "account_blocked"
    UNKNOWN = "unknown"


@dataclass
class LoginResult:
    ok: bool
    state: State
    detail: str = ""
    seconds: float = 0.0


# ---------------------------------------------------------------- selectors

SEL_EMAIL = [
    'input[type="email"]',
    '#identifierId',
    'input[name="identifier"]',
]
SEL_EMAIL_NEXT = [
    '#identifierNext button',
    '#identifierNext',
    'button:has-text("Next")',
]
SEL_PASSWORD = [
    'input[type="password"][name="Passwd"]',
    'input[name="Passwd"]',
    'input[type="password"]',
]
SEL_PASSWORD_NEXT = [
    '#passwordNext button',
    '#passwordNext',
    'button:has-text("Next")',
]
SEL_CONSENT = [
    'button:has-text("I agree")',
    'button:has-text("Accept all")',
    'button:has-text("Accept")',
    'button[aria-label*="Accept" i]',
]
SEL_SPEEDBUMP = [
    'button:has-text("Continue")',
    'button:has-text("I understand")',
    'button:has-text("Confirm")',
    'button:has-text("Yes, I\'m in")',
]
SEL_PASSKEY = [
    'button:has-text("Not now")',
    'button:has-text("Try another way")',
    'button:has-text("Use your password")',
    'button:has-text("Cancel")',
]
SEL_CHOOSE = [
    'div[data-identifier]',
    'li[data-identifier]',
]
SEL_CAPTCHA = [
    'iframe[src*="recaptcha"]',
    'iframe[title*="recaptcha" i]',
    'div[data-sitekey]',
    '#recaptcha',
    'div:has-text("unusual traffic")',
    'div:has-text("not a robot")',
    'div[jsname="P0iVSc"]',              # Google's audible/visual challenge card
]
TEXT_CAPTCHA = re.compile(
    r"confirm you'?re not a robot|verify you'?re not a robot|"
    r"i'?m not a robot|unusual traffic from your|recaptcha", re.I)
TEXT_TOTP = re.compile(r"enter (?:the )?(?:code|verification code)|authenticator|2-step", re.I)
TEXT_PHONE = re.compile(r"verify it'?s you|confirm your recovery|enter (?:your )?phone|"
                        r"a text message with a|get a verification code", re.I)
TEXT_UNSECURE = re.compile(r"browser or app may not be secure|couldn'?t sign you in.*browser", re.I | re.S)
TEXT_WRONG = re.compile(r"wrong password|password (?:is )?incorrect|couldn'?t find your google account", re.I)
TEXT_BLOCKED = re.compile(r"account (?:has been )?disabled|access blocked|this account was", re.I)


def _first_visible(page: Page, selectors: list[str], timeout_ms: int = 700):
    per = max(300, timeout_ms // max(1, len(selectors)))
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=per):
                return loc
        except (PWTimeout, PWError):
            continue
    return None


def _body_text(page: Page, limit: int = 4000) -> str:
    try:
        return page.locator("body").inner_text(timeout=1500)[:limit]
    except (PWTimeout, PWError):
        return ""


def _type(page: Page, locator, value: str) -> None:
    """Click, clear, then type with a human cadence. Google's field scripts
    ignore a bare `fill()` often enough to be worth the extra second."""
    locator.click()
    page.wait_for_timeout(180)
    try:
        locator.fill("")
    except PWError:
        pass
    locator.press_sequentially(value, delay=75)
    page.wait_for_timeout(250)


# ---------------------------------------------------------------- classify


def classify(page: Page, ctx: BrowserContext) -> State:
    if is_signed_in(ctx):
        return State.SIGNED_IN

    text = _body_text(page)

    if _first_visible(page, SEL_CAPTCHA, 400) or TEXT_CAPTCHA.search(text):
        return State.CAPTCHA
    if TEXT_UNSECURE.search(text):
        return State.UNSECURE
    if TEXT_BLOCKED.search(text):
        return State.BLOCKED
    if TEXT_WRONG.search(text):
        return State.WRONG_PASSWORD
    if _first_visible(page, SEL_PASSKEY, 400):
        return State.PASSKEY
    if TEXT_TOTP.search(text):
        return State.TOTP
    if TEXT_PHONE.search(text):
        return State.PHONE

    if _first_visible(page, SEL_PASSWORD, 400):
        return State.PASSWORD
    if _first_visible(page, SEL_EMAIL, 400):
        return State.EMAIL
    if _first_visible(page, SEL_CHOOSE, 400):
        return State.CHOOSE_ACCOUNT
    if _first_visible(page, SEL_CONSENT, 400):
        return State.CONSENT
    if _first_visible(page, SEL_SPEEDBUMP, 400):
        return State.SPEEDBUMP
    if "accounts.google.com" in page.url:
        return State.UNKNOWN
    return State.UNKNOWN


# ---------------------------------------------------------------- driver


def auto_login(page: Page, ctx: BrowserContext, email: str, password: str,
               timeout_s: int = 120, out=print,
               allow_challenge: bool = False, solver=None,
               max_captcha_attempts: int = 2,
               click_captcha: bool = True) -> LoginResult:
    """Drive the sign-in flow. Returns only when a SID cookie lands.

    allow_challenge=True  -> a phone/TOTP prompt is treated as recoverable:
                             the caller keeps the window open for a human.
    solver                -> a gmrev.captcha.Solver. When present, a captcha is
                             handed to the API before the human path is used.
    click_captcha         -> try a real mouse click on the reCAPTCHA checkbox
                             before spending solver credit. Free, and it is the
                             only step Google accepts without an image grid.
    """
    start = time.time()
    deadline = start + timeout_s
    filled_email = False
    filled_password = False
    last_state: State | None = None
    stuck = 0
    captcha_attempts = 0
    challenge: ChallengeRequired | None = None

    while time.time() < deadline:
        state = classify(page, ctx)

        if state != last_state:
            out(f"  [{int(time.time() - start):>3}s] {state.value}")
            last_state = state
            stuck = 0
        else:
            stuck += 1

        if state is State.SIGNED_IN:
            return LoginResult(True, state, "session cookie present",
                               time.time() - start)

        if state is State.EMAIL:
            box = _first_visible(page, SEL_EMAIL, 2000)
            if box:
                _type(page, box, email)
                nxt = _first_visible(page, SEL_EMAIL_NEXT, 2000)
                nxt.click() if nxt else box.press("Enter")
                filled_email = True
                page.wait_for_timeout(1800)
                continue

        if state is State.PASSWORD:
            box = _first_visible(page, SEL_PASSWORD, 2000)
            if box:
                _type(page, box, password)
                nxt = _first_visible(page, SEL_PASSWORD_NEXT, 2000)
                nxt.click() if nxt else box.press("Enter")
                filled_password = True
                page.wait_for_timeout(2200)
                continue

        if state is State.CHOOSE_ACCOUNT:
            # Pick the row matching the email we were handed.
            picked = False
            try:
                rows = page.locator("div[data-identifier]")
                for i in range(min(rows.count(), 8)):
                    row = rows.nth(i)
                    if row.get_attribute("data-identifier", timeout=800) == email:
                        row.click()
                        picked = True
                        break
            except (PWTimeout, PWError):
                pass
            if not picked:
                loc = _first_visible(page, SEL_CHOOSE, 1500)
                loc.click() if loc else None
            page.wait_for_timeout(1600)
            continue

        if state in (State.CONSENT, State.SPEEDBUMP, State.PASSKEY):
            loc = _first_visible(page, SEL_CONSENT + SEL_SPEEDBUMP + SEL_PASSKEY, 1500)
            if loc:
                try:
                    loc.click(timeout=2500)
                except (PWTimeout, PWError):
                    pass
                page.wait_for_timeout(1400)
                continue

        if state in (State.TOTP, State.PHONE, State.CAPTCHA):
            # A captcha has three exits, cheapest first: a real mouse click on
            # the checkbox (free), an API solve (paid), a human (last resort).
            if state is State.CAPTCHA and captcha_attempts < max_captcha_attempts:
                captcha_attempts += 1

                if click_captcha:
                    verdict = captcha_mod.click_checkbox(page, out=out)
                    if verdict == "solved":
                        page.wait_for_timeout(1800)
                        continue
                    if verdict == "escalated":
                        out("  image grid — a click alone will not clear it")

                if solver is not None:
                    out(f"  captcha — attempt {captcha_attempts}/"
                        f"{max_captcha_attempts} via {solver.name}")
                    try:
                        captcha_mod.solve_on_page(page, solver, out=out)
                        page.wait_for_timeout(2500)
                        continue
                    except captcha_mod.CaptchaError as exc:
                        out(f"  solver failed: {exc}")

            detail = {
                State.TOTP: "Google wants an authenticator code",
                State.PHONE: "Google wants a phone verification code",
                State.CAPTCHA: ("Google served a 'confirm you're not a robot' "
                                "challenge"),
            }[state]
            if allow_challenge:
                raise ChallengeRequired(f"{detail} — clear it in the open window")
            if solver is not None and state is State.CAPTCHA:
                raise ChallengeRequired(
                    f"{detail} — the solver also failed; warm the profile "
                    f"(`gmrev warm`) so Google stops asking, or run "
                    f"`gmrev solve` and clear it by hand"
                )
            raise ChallengeRequired(
                f"{detail} — a blank browser profile is the usual cause. Run "
                f"`gmrev warm <label>` first (10 min of real browsing buys more "
                f"than any solver), or `gmrev solve` to clear it once by hand"
            )

        if state is State.UNSECURE:
            raise LoginError(
                "Google refused the browser as insecure. Warm the profile with "
                "normal browsing first, or sign in by hand once with "
                "`add-account --manual`."
            )
        if state is State.WRONG_PASSWORD:
            raise LoginError(f"Google rejected the password for {email}")
        if state is State.BLOCKED:
            raise LoginError(f"account blocked or disabled: {email}")

        # UNKNOWN: give SPA navigation a beat before re-classifying.
        page.wait_for_timeout(900)

        if stuck > 25:
            raise LoginError(
                f"stuck on '{state.value}' for ~{stuck}s at {page.url} — "
                "no known field or button was actionable"
            )

    raise LoginError(
        f"login timed out after {timeout_s}s (url={page.url}, "
        f"email_filled={filled_email}, password_filled={filled_password})"
    )


GOOGLE_LOGIN_URL = ("https://accounts.google.com/signin/v2/identifier"
                    "?flowName=GlifWebSignIn&hl=en")
