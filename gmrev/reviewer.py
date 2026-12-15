"""The build: post one review on one place with one account.

Two DOM worlds per review:
  1. the place page      — navigate, dismiss consent, click "Write a review"
  2. the composer iframe — stars, body, Post

The composer lives in a child frame (`ReviewsService.LoadWriteWidget`), and it
mounts a sticky "How your posts appear" tooltip over the star row that swallows
pointer events. Both facts come from the same Google build; both are handled
here so nothing upstream has to know about them.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from playwright.sync_api import (
    BrowserContext,
    Error as PWError,
    Frame,
    Locator,
    Page,
    TimeoutError as PWTimeout,
)

from . import selectors as S
from .browser import SessionExpired
from .config import Config
from .db import Target
from .humanize import human_click, human_type, pause


class StepFailed(RuntimeError):
    def __init__(self, step: str, detail: str = ""):
        self.step = step
        super().__init__(f"{step}: {detail}" if detail else step)


@dataclass
class Outcome:
    status: str          # posted | failed | unknown | skipped
    detail: str = ""


# Remove the info tooltip and its trigger. The tooltip is anchored over the
# star row and never hides on mouse-out, so the stars are unclickable until
# it's gone. Removing the buttons stops it coming back.
CLEAR_OVERLAYS_JS = """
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
    if (!el.parentElement) return;
    if (el.tagName === 'DIV' || el.tagName === 'SPAN') {
      const t = (el.innerText || '');
      if (t.startsWith('How your posts appear')
          && t.includes('How your posts are used')) {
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


# ---------------------------------------------------------------- helpers


def _find(root, candidates: list[str], timeout_ms: int) -> Locator | None:
    """Walk the fallback chain. Each candidate gets an equal share of the
    budget so one dead selector can't eat the whole timeout."""
    per = max(1200, timeout_ms // max(1, len(candidates)))
    for sel in candidates:
        try:
            loc = root.locator(sel).first
            loc.wait_for(state="visible", timeout=per)
            return loc
        except (PWTimeout, PWError):
            continue
    return None


def _dismiss_consent(page: Page, log) -> None:
    for sel in S.CONSENT:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=800):
                loc.click(timeout=2500)
                log("  consent dismissed")
                pause((0.8, 1.8))
                return
        except (PWTimeout, PWError):
            continue


def _composer_frame(page: Page, timeout_ms: int) -> Frame | None:
    """The composer is a cross-document iframe. Find its Frame object."""
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        for f in page.frames:
            if "LoadWriteWidget" in (f.url or ""):
                return f
        try:
            page.wait_for_timeout(250)
        except PWError:
            return None
    return None


def _clear_overlays(frame: Frame, log) -> None:
    try:
        killed = frame.evaluate(CLEAR_OVERLAYS_JS)
        if killed.get("tooltips") or killed.get("infoButtons"):
            log(f"  cleared overlays {killed}")
    except PWError as exc:
        log(f"  overlay clear skipped: {exc.__class__.__name__}")


def _dump(page: Page, cfg: Config, tag: str, log) -> str | None:
    if not cfg.screenshot_on_failure:
        return None
    cfg.artifacts_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    png = cfg.artifacts_dir / f"{tag}-{stamp}.png"
    try:
        page.screenshot(path=str(png), full_page=False)
        log(f"  screenshot -> {png}")
        return str(png)
    except PWError:
        return None


def _composer_present(page: Page) -> bool:
    try:
        return page.locator(S.COMPOSER_IFRAME).count() > 0
    except PWError:
        return False


def _signin_modal(page: Page) -> bool:
    """True when Maps is asking for a sign-in instead of opening the composer."""
    for sel in S.SIGNIN_MODAL:
        try:
            if page.locator(sel).first.is_visible(timeout=1200):
                return True
        except (PWTimeout, PWError):
            continue
    return False


# ---------------------------------------------------------------- flow


def post_review(ctx: BrowserContext, cfg: Config, target: Target, body: str,
                log=print) -> Outcome:
    """Full flow for one target with one pre-rendered body.

    Rating is applied and committed by the same submit that posts the text —
    Google's composer sends stars and body together, so a posted review always
    carries the star count from `target.rating`.
    """
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.set_default_timeout(cfg.element_timeout_ms)

    body = (body or "").strip()
    if not body:
        return Outcome("failed", "empty review body")

    try:
        log(f"  nav -> {target.place_url}")
        page.goto(target.place_url, wait_until="domcontentloaded",
                  timeout=cfg.nav_timeout_ms)
        pause((2.0, 4.5))
        _dismiss_consent(page, log)
        try:
            page.mouse.move(4, 4)
        except PWError:
            pass

        if S.SIGNIN_URL_HINT in page.url:
            raise SessionExpired("bounced to sign-in wall")

        for sel in S.ALREADY_REVIEWED:
            try:
                if page.locator(sel).first.is_visible(timeout=900):
                    return Outcome("skipped", "already reviewed by this account")
            except (PWTimeout, PWError):
                continue

        write_btn = _find(page, S.WRITE_REVIEW, cfg.element_timeout_ms)
        if not write_btn:
            raise StepFailed("write-review", "entry button not found")
        human_click(write_btn)
        pause((1.0, 2.2))

        # ---- composer frame
        frame = _composer_frame(page, cfg.element_timeout_ms)
        if not frame:
            if _signin_modal(page):
                raise SessionExpired(
                    "Maps swapped the composer for a sign-in modal — session revoked"
                )
            raise StepFailed("composer-iframe", "LoadWriteWidget frame never appeared")

        textarea = _find(frame, S.REVIEW_TEXTAREA, cfg.element_timeout_ms)
        if not textarea:
            raise StepFailed("textarea", "review body field not in composer")
        _clear_overlays(frame, log)
        log("  composer mounted")

        # ---- stars (overall rating group only)
        group = _find(frame, [S.STAR_GROUP], cfg.element_timeout_ms)
        if not group:
            raise StepFailed("star-group", 'radiogroup "Rating stars" not found')
        star = _find(group, [S.star_in_group(target.rating)], 6000)
        if not star:
            raise StepFailed("stars", f"rating radio for {target.rating} not found")
        human_click(star)
        pause((0.6, 1.5))

        checked = star.get_attribute("aria-checked", timeout=3000)
        if checked != "true":
            raise StepFailed("stars", f"rating did not take (aria-checked={checked})")
        log(f"  rated {target.rating}*")

        # ---- body
        human_type(textarea, body, cfg.type_delay_ms, cfg.type_chunk_pause)
        pause(cfg.pre_submit_pause)

        # ---- submit
        post = _find(frame, S.POST_BUTTON, cfg.element_timeout_ms)
        if not post:
            raise StepFailed("post-button", "Post button not found in composer")
        try:
            if not post.is_enabled(timeout=8000):
                raise StepFailed("post-disabled", "Post stayed disabled after rating + body")
        except PWTimeout:
            pass
        human_click(post, settle=(1.5, 3.0))
        log("  post clicked")

        # ---- verify. A submit that shows no confirmation is UNKNOWN, never
        # retried, because the click may have landed.
        deadline = time.time() + cfg.post_verify_timeout_ms / 1000
        while time.time() < deadline:
            for sel in S.POSTED_TOAST:
                try:
                    if page.locator(sel).first.is_visible(timeout=500):
                        done = _find(page, S.DONE_BUTTON, 2500)
                        if done:
                            try:
                                done.click(timeout=2500)
                            except (PWTimeout, PWError):
                                pass
                        return Outcome("posted", "confirmation modal seen")
                except (PWTimeout, PWError):
                    pass

            for sel in S.COMPOSER_ERROR:
                try:
                    err = frame.locator(sel).first
                    if err.is_visible(timeout=300):
                        return Outcome("failed",
                                       f"composer rejected: {err.inner_text()[:160]}")
                except (PWTimeout, PWError):
                    pass

            if not _composer_present(page):
                for sel in S.ALREADY_REVIEWED:
                    try:
                        if page.locator(sel).first.is_visible(timeout=1500):
                            return Outcome("posted", "composer closed, edit control present")
                    except (PWTimeout, PWError):
                        continue
                return Outcome("posted", "composer closed after submit")

            time.sleep(0.8)

        _dump(page, cfg, "unknown-post", log)
        return Outcome("unknown", "no confirmation signal; not retried to avoid a double post")

    except SessionExpired as exc:
        _dump(page, cfg, "session-expired", log)
        return Outcome("failed", f"SESSION_DEAD {exc}")
    except StepFailed as exc:
        _dump(page, cfg, f"fail-{exc.step}", log)
        return Outcome("failed", str(exc))
    except PWError as exc:
        _dump(page, cfg, "fail-browser", log)
        return Outcome("failed", f"browser: {exc.__class__.__name__}: {str(exc)[:220]}")
    except Exception as exc:  # noqa: BLE001 — last net, logged not swallowed
        _dump(page, cfg, "fail-unexpected", log)
        return Outcome("failed", f"{exc.__class__.__name__}: {str(exc)[:220]}")
