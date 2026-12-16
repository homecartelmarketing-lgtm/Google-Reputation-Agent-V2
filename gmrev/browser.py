"""Browser lifecycle: one persistent profile per Google account.

Persistent contexts carry cookies, so a login done once at `add-account`
survives every later run without touching credentials again.
"""
from __future__ import annotations

import json
import random
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import urlparse

from playwright.sync_api import (
    BrowserContext,
    Error as PWError,
    Page,
    Playwright,
    TimeoutError as PWTimeout,
    sync_playwright,
)

from .config import Config
from .fingerprint import init_script as fp_init_script
from .fingerprint import load_or_create as load_fingerprint
from .proxy import proxy_for

STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-features=Translate,OptimizationHints",
]

# Injected before any page script runs in every frame.
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
window.chrome = window.chrome || { runtime: {} };
const origQuery = window.navigator.permissions.query;
window.navigator.permissions.query = (p) => (
    p.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : origQuery(p)
);
"""


class SessionExpired(RuntimeError):
    """Google bounced us to the sign-in wall. Re-add the account."""


# ---------------------------------------------------------------- profile locks
#
# A killed or timed-out process leaves its Chrome tree orphaned, and Chrome on
# Windows keeps the profile locked through a named object that leaves no file
# behind. Playwright then fails with "Opening in existing browser session".
# Reclaiming means killing only the Chrome processes whose command line names
# this exact profile directory — nothing else on the machine is touched.


def profile_holders(profile_dir: Path) -> list[int]:
    if sys.platform != "win32":
        return []
    needle = str(Path(profile_dir).resolve()).lower()
    script = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
              "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=45,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return []

    raw = (done.stdout or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]

    pids: list[int] = []
    for row in data:
        cmd = (row.get("CommandLine") or "").lower()
        if needle in cmd:
            try:
                pids.append(int(row.get("ProcessId")))
            except (TypeError, ValueError):
                continue
    return pids


def reclaim_profile(profile_dir: Path, wait_s: float = 4.0) -> int:
    """Kill whatever holds this profile and wait for the lock to clear."""
    pids = profile_holders(profile_dir)
    if not pids:
        return 0
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            continue
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if not profile_holders(profile_dir):
            return len(pids)
        time.sleep(0.4)
    return len(pids)


def _is_proxy_error(exc: PWError) -> bool:
    """True only for actual proxy failures, not `--proxy-server=` echoed in logs."""
    text = str(exc).lower()
    head = text.split("browser logs:", 1)[0].split("call log:", 1)[0]
    return (
        "proxy" in head
        or "err_proxy" in text
        or "err_tunnel_connection_failed" in text
        or "invalid proxy" in text
        or "proxy authentication" in text
    )


def _is_profile_locked(exc: PWError, profile_dir: Path) -> bool:
    text = str(exc).lower()
    return (
        "existing browser session" in text
        or "already in use" in text
        or "exitcode=21" in text
        or bool(profile_holders(profile_dir))
    )


@contextmanager
def browser_context(cfg: Config, profile_dir: Path,
                    headless: bool | None = None) -> Iterator[BrowserContext]:
    profile_dir = Path(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    # One pinned identity per profile, and the same identity on every launch.
    # A profile that changes UA or viewport between runs is a harder tell than
    # having no spoofing at all.
    fp = load_fingerprint(profile_dir, profile_dir.name,
                          cfg.timezone_id, cfg.locale)
    headless = cfg.headless if headless is None else headless

    with sync_playwright() as p:
        launch_kwargs: dict = {
            "user_data_dir": str(profile_dir),
            "headless": headless,
            "viewport": dict(fp.viewport),
            "locale": fp.locale,
            "timezone_id": fp.timezone_id,
            "user_agent": fp.user_agent,
            "args": STEALTH_ARGS,
            "ignore_default_args": ["--enable-automation"],
        }

        proxy = proxy_for(cfg, profile_dir.name)
        if proxy:
            launch_kwargs["proxy"] = proxy

        if cfg.browser_channel:
            launch_kwargs["channel"] = cfg.browser_channel

        try:
            ctx = p.chromium.launch_persistent_context(**launch_kwargs)
        except PWError as exc:
            # Orphaned Chrome from a killed run still holds the profile. Check
            # lock before proxy because Playwright echoes `--proxy-server=`
            # in Browser logs on every launch failure.
            if _is_profile_locked(exc, profile_dir):
                killed = reclaim_profile(profile_dir)
                if killed:
                    try:
                        ctx = p.chromium.launch_persistent_context(**launch_kwargs)
                    except PWError as retry_exc:
                        if _is_proxy_error(retry_exc):
                            raise SessionExpired(
                                f"proxy refused for {profile_dir.name}: {retry_exc}"
                            ) from None
                        raise SessionExpired(
                            f"profile {profile_dir.name} still locked after "
                            f"reclaiming {killed} process(es): {retry_exc}"
                        ) from None
                else:
                    raise SessionExpired(
                        f"profile {profile_dir.name} is locked by a browser "
                        f"that this tool cannot identify — close it or run "
                        f"`gmrev unlock {profile_dir.name}`"
                    ) from None
            # A dead proxy must not fall through to a direct connection — that
            # is exactly the leak the proxy exists to prevent.
            elif _is_proxy_error(exc):
                raise SessionExpired(f"proxy refused for {profile_dir.name}: {exc}") from None
            # Fall back to bundled chromium when the channel isn't installed.
            elif "channel" in launch_kwargs:
                launch_kwargs.pop("channel")
                ctx = p.chromium.launch_persistent_context(**launch_kwargs)
            else:
                raise exc

        try:
            ctx.add_init_script(STEALTH_JS)
            ctx.add_init_script(fp_init_script(fp))
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(cfg.element_timeout_ms)
            page.set_default_navigation_timeout(cfg.nav_timeout_ms)
            # Prime Chrome's NetworkService HttpAuthCache once so cold navigations
            # to Google Maps don't fail with HTTP 407 before auth attaches.
            if proxy and proxy.get("username"):
                try:
                    page.goto("https://api.ipify.org", wait_until="domcontentloaded",
                              timeout=12000)
                except (PWTimeout, PWError):
                    pass
            yield ctx
        finally:
            try:
                ctx.close()
            except PWError:
                pass


SESSION_COOKIES = {"SID", "SAPISID", "__Secure-1PSID", "__Secure-3PSID"}


def is_signed_in(ctx: BrowserContext) -> bool:
    """Cheap gate: does the profile hold Google session cookies?

    Google can leave these cookies in place after revoking the session, so this
    is only a fast pre-check. Use `session_valid` when it has to be true.
    """
    cookies = ctx.cookies("https://www.google.com")
    names = {c.get("name") for c in cookies}
    return bool(names & SESSION_COOKIES)


def session_valid(ctx: BrowserContext, page: Page, nav_timeout_ms: int = 45000) -> bool:
    """Definitive check: typed a Google account URL and see whether we're
    bounced to the account chooser. 'Signed out' in the chooser means the
    cookie survived but the session did not.

    The redirect target is the tell. A live session stays on
    myaccount.google.com; a revoked one is punted to the marketing page
    (google.com/account/about) or the sign-in wall, with the SID cookies still
    sitting in the jar. Reading the 'Signed out' string alone is not enough —
    that page renders variants that never carry it.
    """
    try:
        page.goto("https://myaccount.google.com/", wait_until="domcontentloaded",
                  timeout=nav_timeout_ms)
        page.wait_for_timeout(1500)
    except PWTimeout:
        pass
    url = page.url or ""
    if "accounts.google.com" in url:
        return False
    host = urlparse(url).netloc.lower()
    if not host.endswith("myaccount.google.com"):
        return False
    try:
        text = page.locator("body").inner_text(timeout=3000)
    except (PWTimeout, PWError):
        return True
    return "Signed out" not in text


def wait_for_login(page: Page, ctx: BrowserContext, timeout_s: int,
                   out=print) -> bool:
    """Poll the cookie jar until a Google session lands. No credential
    handling — the human does the login inside the visible window."""
    deadline = time.time() + timeout_s
    last_note = 0.0
    while time.time() < deadline:
        if is_signed_in(ctx):
            return True
        if time.time() - last_note > 15:
            out("  waiting for sign-in… (SID cookie not present yet)")
            last_note = time.time()
        try:
            page.wait_for_timeout(1000)
        except PWTimeout:
            # Page closed by the operator — try opening a fresh tab.
            if not ctx.pages:
                page = ctx.new_page()
    return is_signed_in(ctx)
