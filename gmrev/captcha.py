"""Captcha solving: two API families and the token injection that puts a
solution back into the page.

Covered kinds — these are the ones Google, Cloudflare and hCaptcha actually
serve on the pages this tool drives:

    recaptcha_v2   checkbox "I'm not a robot"            (Google sign-in)
    recaptcha_v3   score-based, no checkbox             (some Maps surfaces)
    hcaptcha       checkbox                             (third-party logins)
    turnstile      Cloudflare managed challenge         (some proxies)

Two providers, one interface:

    2captcha  family — in.php / res.php        (2captcha, rucaptcha, capmonster
                                                sell the same wire protocol)
    capsolver — createTask / getTaskResult

The solver returns a token string. Injecting it is a separate concern and it
is provider-independent: the page reads `g-recaptcha-response` (or the
hCaptcha / Turnstile equivalent) out of the form, so writing that field and
firing the change event is enough for the host page to accept the submission.

A token is valid ~120 s and is bound to the sitekey + URL it was solved for.
Solve, inject, submit — nothing in between.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from playwright.sync_api import Error as PWError, Page, TimeoutError as PWTimeout

from .config import CaptchaSettings

# Kinds, spelled the same everywhere so config and code can't drift.
RECAPTCHA_V2 = "recaptcha_v2"
RECAPTCHA_V3 = "recaptcha_v3"
HCAPTCHA = "hcaptcha"
TURNSTILE = "turnstile"

KINDS = (RECAPTCHA_V2, RECAPTCHA_V3, HCAPTCHA, TURNSTILE)


class CaptchaError(RuntimeError):
    """Provider refused, timed out, or returned no token."""


# ---------------------------------------------------------------- transport


def _http(url: str, data: dict | None = None, timeout_s: int = 30) -> dict:
    """POST form/JSON and decode the JSON reply. Providers answer 200 with an
    error body far more often than they answer 4xx, so the body decides."""
    body = None
    headers = {"Accept": "application/json", "User-Agent": "gmrev/1.0"}
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise CaptchaError(f"{url} -> HTTP {exc.code}: "
                           f"{exc.read()[:200].decode('utf-8', 'replace')}") from None
    except urllib.error.URLError as exc:
        raise CaptchaError(f"{url} unreachable: {exc.reason}") from None
    except TimeoutError:
        raise CaptchaError(f"{url} timed out after {timeout_s}s") from None

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise CaptchaError(f"{url} returned non-JSON: {raw[:200]}") from None


# ---------------------------------------------------------------- solvers


class Solver:
    """Interface. `solve` returns a token; everything else is provider detail."""

    name = "solver"

    def __init__(self, settings: CaptchaSettings):
        self.s = settings

    def usable(self) -> bool:
        return bool(self.s.resolved_key())

    def solve(self, kind: str, page_url: str, sitekey: str,
              action: str | None = None, min_score: float = 0.3) -> str:
        raise NotImplementedError


class TwoCaptcha(Solver):
    """in.php / res.php. Works unchanged against 2captcha, rucaptcha,
    capmonster's compat endpoint and most resellers."""

    name = "2captcha"

    METHOD = {
        RECAPTCHA_V2: "userrecaptcha",
        RECAPTCHA_V3: "userrecaptcha",
        HCAPTCHA: "hcaptcha",
        TURNSTILE: "turnstile",
    }

    def solve(self, kind: str, page_url: str, sitekey: str,
              action: str | None = None, min_score: float = 0.3) -> str:
        if kind not in self.METHOD:
            raise CaptchaError(f"{self.name} cannot solve '{kind}'")

        form = {
            "key": self.s.resolved_key() or "",
            "method": self.METHOD[kind],
            "pageurl": page_url,
            "json": "1",
        }
        if kind in (RECAPTCHA_V2, RECAPTCHA_V3):
            form["googlekey"] = sitekey
        else:
            form["sitekey"] = sitekey
        if kind == RECAPTCHA_V3:
            form["version"] = "v3"
            form["action"] = action or "verify"
            form["min_score"] = f"{min_score:g}"
        if kind == RECAPTCHA_V2:
            # The checkbox variant is invisible=0; sending it explicitly stops
            # some resellers defaulting to the invisible task and failing.
            form["invisible"] = "0"

        created = _http(self.s.submit_url, form, self.s.timeout_s)
        if str(created.get("status")) != "1":
            raise CaptchaError(f"{self.name} submit refused: {created.get('request')}")
        task_id = created.get("request")

        deadline = time.time() + self.s.timeout_s
        while time.time() < deadline:
            time.sleep(self.s.poll_interval_s)
            query = urllib.parse.urlencode({
                "key": self.s.resolved_key() or "",
                "action": "get",
                "id": task_id,
                "json": "1",
            })
            got = _http(f"{self.s.result_url}?{query}", None, self.s.timeout_s)
            status = str(got.get("status"))
            if status == "1":
                token = got.get("request") or ""
                if len(token) < 20:
                    raise CaptchaError(f"{self.name} returned a stub token")
                return token
            if got.get("request") != "CAPCHA_NOT_READY":
                raise CaptchaError(f"{self.name} solve failed: {got.get('request')}")

        raise CaptchaError(f"{self.name} timed out after {self.s.timeout_s}s")


class CapSolver(Solver):
    """createTask / getTaskResult."""

    name = "capsolver"

    TASK = {
        RECAPTCHA_V2: "ReCaptchaV2TaskProxyLess",
        RECAPTCHA_V3: "ReCaptchaV3TaskProxyLess",
        HCAPTCHA: "HCaptchaTaskProxyLess",
        TURNSTILE: "AntiTurnstileTaskProxyLess",
    }

    def solve(self, kind: str, page_url: str, sitekey: str,
              action: str | None = None, min_score: float = 0.3) -> str:
        if kind not in self.TASK:
            raise CaptchaError(f"{self.name} cannot solve '{kind}'")

        task: dict = {"type": self.TASK[kind], "websiteURL": page_url}
        if kind in (RECAPTCHA_V2, RECAPTCHA_V3):
            task["websiteKey"] = sitekey
        elif kind == HCAPTCHA:
            task["websiteKey"] = sitekey
        else:
            task["websiteKey"] = sitekey
        if kind == RECAPTCHA_V3:
            task["pageAction"] = action or "verify"
            task["minScore"] = min_score

        created = _http(f"{self.s.base_url}/createTask",
                        {"clientKey": self.s.resolved_key(), "task": task},
                        self.s.timeout_s)
        if created.get("errorId"):
            raise CaptchaError(f"{self.name} submit refused: "
                               f"{created.get('errorCode')} {created.get('errorDescription')}")
        task_id = created.get("taskId")
        if not task_id:
            raise CaptchaError(f"{self.name} returned no taskId: {created}")

        deadline = time.time() + self.s.timeout_s
        while time.time() < deadline:
            time.sleep(self.s.poll_interval_s)
            got = _http(f"{self.s.base_url}/getTaskResult",
                        {"clientKey": self.s.resolved_key(), "taskId": task_id},
                        self.s.timeout_s)
            if got.get("errorId"):
                raise CaptchaError(f"{self.name} solve failed: "
                                   f"{got.get('errorCode')} {got.get('errorDescription')}")
            if got.get("status") == "ready":
                sol = got.get("solution") or {}
                token = (sol.get("gRecaptchaResponse")
                         or sol.get("token")
                         or sol.get("captchaResponse") or "")
                if len(token) < 20:
                    raise CaptchaError(f"{self.name} returned a stub token: {sol}")
                return token

        raise CaptchaError(f"{self.name} timed out after {self.s.timeout_s}s")


PROVIDERS = {
    "2captcha": TwoCaptcha,
    "rucaptcha": TwoCaptcha,
    "twocaptcha": TwoCaptcha,
    "capsolver": CapSolver,
}


def make_solver(settings: CaptchaSettings) -> Solver | None:
    """None when captcha solving is off or unkeyed — callers then fall back to
    the human-in-the-window path."""
    if not settings.enabled:
        return None
    cls = PROVIDERS.get(settings.provider.lower())
    if not cls:
        return None
    solver = cls(settings)
    return solver if solver.usable() else None


# ---------------------------------------------------------------- page side

# Sitekeys are readable from the page even across the cross-origin iframe,
# because the host embeds the key in the iframe src or a data attribute.
DETECT_JS = r"""
() => {
  const out = {sitekey: null, kind: null, frame: null};
  const grab = (s) => (s && /^[0-9A-Za-z_-]{20,}$/.test(s)) ? s : null;

  for (const f of document.querySelectorAll('iframe')) {
    const src = f.getAttribute('src') || '';
    if (!src) continue;
    if (src.includes('/recaptcha/')) {
      out.kind = 'recaptcha';
      const u = new URL(src, location.href);
      out.sitekey = grab(u.searchParams.get('k'))
                 || grab(u.searchParams.get('render'))
                 || out.sitekey;
      if (out.sitekey) out.frame = src;
    } else if (src.includes('/hcaptcha/')) {
      out.kind = out.kind || 'hcaptcha';
      const u = new URL(src, location.href);
      out.sitekey = out.sitekey || grab(u.searchParams.get('sitekey'));
    } else if (src.includes('challenges.cloudflare.com')) {
      out.kind = out.kind || 'turnstile';
      const u = new URL(src, location.href);
      out.sitekey = out.sitekey || grab(u.searchParams.get('k'))
                 || grab(u.searchParams.get('sitekey'));
    }
  }

  for (const el of document.querySelectorAll('[data-sitekey]')) {
    out.sitekey = out.sitekey || grab(el.getAttribute('data-sitekey'));
    const cls = (el.className || '').toString();
    if (!out.kind && cls.includes('h-captcha')) out.kind = 'hcaptcha';
    if (!out.kind && cls.includes('cf-turnstile')) out.kind = 'turnstile';
  }

  if (!out.sitekey) {
    for (const s of document.querySelectorAll('script')) {
      const t = s.textContent || '';
      const m = t.match(/grecaptcha\.(?:execute|render)\s*\(\s*['"]([0-9A-Za-z_-]{20,})['"]/);
      if (m) { out.sitekey = out.sitekey || m[1]; out.kind = out.kind || 'recaptcha'; }
    }
  }

  if (out.kind === 'recaptcha') {
    // Invisible/v3 embeds carry size=invisible or a render param and no
    // checkbox shell. Default to v2 — that's what the sign-in flow serves.
    out.kind = (out.frame && /size=invisible/.test(out.frame)) ? 'recaptcha_v3'
             : 'recaptcha_v2';
  }
  return out;
}
"""

INJECT_JS = r"""
(token) => {
  const set = (el) => {
    if (!el) return 0;
    el.value = token;
    el.innerHTML = token;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    return 1;
  };

  let n = 0;
  n += set(document.querySelector('textarea[name="g-recaptcha-response"]'));
  n += set(document.querySelector('textarea#g-recaptcha-response'));
  n += set(document.querySelector('textarea[name="h-captcha-response"]'));
  n += set(document.querySelector('input[name="cf-turnstile-response"]'));
  n += set(document.querySelector('input[name="g-recaptcha-response"]'));

  // reCAPTCHA v2 callback mode: the host page registered a success handler
  // and never reads the textarea. Walk the render config and fire it.
  try {
    const cfg = window.___grecaptcha_cfg;
    if (cfg && cfg.clients) {
      Object.values(cfg.clients).forEach((client) => {
        Object.values(client).forEach((entry) => {
          if (entry && typeof entry.callback === 'function') {
            entry.callback(token);
            n += 1;
          }
        });
      });
    }
  } catch (e) { /* no config, textarea path is enough */ }

  return n;
}
"""

# After a token lands, the host page usually still needs its own submit. The
# captcha's own "Verify" button lives inside the cross-origin frame and is
# unreachable — this only presses the host page's control.
SUBMIT_CANDIDATES = [
    'button:has-text("Next")',
    'button:has-text("Continue")',
    'button:has-text("Verify")',
    'button:has-text("Submit")',
    'button[type="submit"]',
]

# ---------------------------------------------------------------- checkbox

# reCAPTCHA v2 renders its checkbox in a cross-origin anchor frame. Its DOM is
# unreachable, but real mouse input is not: Playwright dispatches trusted events
# at coordinates, and the checkbox is a plain click target. On a browser Google
# does not hate, that single click returns a token with no image grid.
ANCHOR_IFRAME = [
    'iframe[src*="recaptcha/api2/anchor"]',
    'iframe[title*="reCAPTCHA" i]',
    'iframe[src*="/recaptcha/"][title]',
]
CHALLENGE_IFRAME = [
    'iframe[src*="recaptcha/api2/bframe"]',
    'iframe[title*="challenge" i]',
]
TOKEN_FIELDS = [
    'textarea[name="g-recaptcha-response"]',
    'textarea#g-recaptcha-response',
    'input[name="g-recaptcha-response"]',
]


def token_present(page: Page) -> bool:
    """The host page's hidden response field gets filled the moment the
    checkbox is accepted. That's readable even though the frame isn't."""
    for sel in TOKEN_FIELDS:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            value = loc.input_value(timeout=800) or ""
            if len(value) > 20:
                return True
        except (PWTimeout, PWError):
            continue
    return False


def _challenge_visible(page: Page) -> bool:
    for sel in CHALLENGE_IFRAME:
        try:
            if page.locator(sel).first.is_visible(timeout=600):
                return True
        except (PWTimeout, PWError):
            continue
    return False


def click_checkbox(page: Page, timeout_s: int = 40, log=print) -> str:
    """Click the reCAPTCHA checkbox with real mouse input.

    Returns:
      "solved"    — token landed in the host page, nothing else needed
      "escalated" — Google wants the image grid; only a solver or a human can
      "absent"    — no anchor frame found, caller falls back
    """
    box = None
    for sel in ANCHOR_IFRAME:
        try:
            loc = page.locator(sel).first
            if not loc.is_visible(timeout=1500):
                continue
            box = loc.bounding_box()
            if box and box["width"] > 20:
                break
        except (PWTimeout, PWError):
            continue
    if not box:
        return "absent"

    # The checkbox sits on the left edge of the 74px anchor frame.
    x = box["x"] + 28
    y = box["y"] + box["height"] / 2
    log(f"  checkbox at ({x:.0f}, {y:.0f}) — clicking")

    try:
        page.mouse.move(x - 40, y - 10, steps=8)
        page.wait_for_timeout(180)
        page.mouse.click(x, y)
    except PWError:
        return "absent"

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if token_present(page):
            log("  checkbox accepted — token present")
            return "solved"
        if _challenge_visible(page):
            log("  checkbox escalated to an image grid")
            return "escalated"
        try:
            page.wait_for_timeout(700)
        except PWError:
            break

    if token_present(page):
        return "solved"
    return "escalated" if _challenge_visible(page) else "absent"


def detect(page: Page) -> tuple[str | None, str]:
    """Return (sitekey, kind). kind falls back to recaptcha_v2 when the page
    plainly has a reCAPTCHA but the marker is not readable."""
    try:
        info = page.evaluate(DETECT_JS) or {}
    except PWError:
        return None, RECAPTCHA_V2
    sitekey = info.get("sitekey")
    kind = info.get("kind") or RECAPTCHA_V2
    if kind == "recaptcha":
        kind = RECAPTCHA_V2
    return sitekey, kind


def inject_token(page: Page, token: str) -> int:
    """Write the token into every response field the page exposes. Returns how
    many fields were filled — 0 means the page shape is unknown and the caller
    should not claim success."""
    try:
        return int(page.evaluate(INJECT_JS, token) or 0)
    except PWError:
        return 0


def submit(page: Page) -> bool:
    for sel in SUBMIT_CANDIDATES:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=1200) and loc.is_enabled(timeout=800):
                loc.click(timeout=2500)
                return True
        except (PWTimeout, PWError):
            continue
    return False


def solve_on_page(page: Page, solver: Solver, kind: str | None = None,
                  action: str | None = None, log=print) -> bool:
    """Detect → solve → inject → submit. True only when a token was written
    into the page. The caller re-classifies; a bad token shows up as the same
    captcha state and is not retried more than the caller allows."""
    sitekey, detected = detect(page)
    if not sitekey:
        raise CaptchaError("no captcha sitekey found on the page")
    kind = kind or detected
    log(f"  captcha {kind} sitekey {sitekey[:12]}… -> {solver.name}")

    token = solver.solve(kind, page.url, sitekey, action=action)
    log(f"  token received ({len(token)} chars)")

    filled = inject_token(page, token)
    if not filled:
        raise CaptchaError("token solved but no response field on the page accepted it")
    log(f"  token injected into {filled} field(s)")

    if submit(page):
        log("  submit pressed")
    try:
        page.wait_for_timeout(2500)
    except PWError:
        pass
    return True
