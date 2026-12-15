"""Run engine.

Two jobs: decide *who posts where*, and drive it.

Rotation is the point of the build — one account posts one review, then the
bench hands off to the next account. A profile is opened only for the review
it is about to make, so account A's cookies are never on screen while account
B is posting.

Flow per step:
    render body (model or template) -> open that account's profile
    -> nav place -> stars -> body -> post -> verify -> close -> next account

A dead session is re-authenticated from accounts.csv once, then the same step
is retried — the rotation does not stop for one expired cookie jar.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import BrowserContext

from .browser import SessionExpired, browser_context
from .config import Config
from .db import Account, Store, Target
from .google_login import ChallengeRequired
from .humanize import pause, render_comment
from .llm import LLMError, generate_review
from .reviewer import Outcome, post_review


@dataclass
class Step:
    account: Account
    target: Target


# ---------------------------------------------------------------- planning


def _account_rank(a: Account) -> tuple:
    """Least recently used first, then fewest lifetime posts."""
    return (a.last_used_at or "", a.reviews_posted, a.id)


def quota_for(cfg: Config, n_accounts: int, n_targets: int) -> int:
    """How many reviews each place should end up with.

    `n_accounts` must be the full pool the run was configured with, not the
    accounts still available after cooldown filtering — otherwise the quota
    shrinks every time one account posts and the rotation stalls.
    """
    if cfg.reviews_per_target > 0:
        return cfg.reviews_per_target
    return max(1, n_accounts // max(1, n_targets))


def build_plan(store: Store, cfg: Config, accounts: list[Account],
               targets: list[Target], limit: int | None,
               pool_size: int | None = None) -> list[Step]:
    order = sorted(accounts, key=_account_rank)
    used: dict[int, int] = {a.id: 0 for a in order}
    plan: list[Step] = []
    quota = quota_for(cfg, pool_size if pool_size is not None else len(order),
                      len(targets))

    for target in targets:
        have = store.posted_count_for_target(target.id)
        need = max(0, quota - have)
        if need == 0:
            continue

        taken = store.account_ids_for_target(target.id)
        picked = 0

        while picked < need:
            candidates = [
                a for a in order
                if a.id not in taken
                and used[a.id] < cfg.max_reviews_per_account_per_run
                and (not cfg.one_review_per_account_per_run or used[a.id] == 0)
            ]
            if not candidates:
                break

            if cfg.rotation == "round_robin":
                account = min(candidates, key=lambda a: (used[a.id], _account_rank(a)))
            else:
                account = candidates[0]

            plan.append(Step(account, target))
            used[account.id] += 1
            taken = taken | {account.id}
            picked += 1
            if limit and len(plan) >= limit:
                return plan

    return plan


# ---------------------------------------------------------------- context pool


class ContextPool:
    """Holds one persistent profile per account.

    keep_open=False  -> open, post, close. Lowest memory, one launch per review.
    keep_open=True   -> every touched profile stays resident until the run ends.
                        Much faster on rotation, ~250-400 MB per account.
    """

    def __init__(self, cfg: Config, headless: bool | None, keep_open: bool):
        self.cfg = cfg
        self.headless = headless
        self.keep_open = keep_open
        self._resident: dict[int, tuple] = {}
        self._transient: list = []

    def get(self, account: Account) -> BrowserContext:
        if account.id in self._resident:
            return self._resident[account.id][1]
        cm = browser_context(self.cfg, Path(account.profile_dir), headless=self.headless)
        ctx = cm.__enter__()
        if self.keep_open:
            self._resident[account.id] = (cm, ctx)
        else:
            self._transient.append(cm)
        return ctx

    def drop(self, account: Account) -> None:
        """Close a dead profile now so the next login can take the lock."""
        if account.id in self._resident:
            cm, _ = self._resident.pop(account.id)
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            return
        self.release_transient()

    def release_transient(self) -> None:
        while self._transient:
            cm = self._transient.pop()
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        self.release_transient()
        for aid in list(self._resident):
            cm, _ = self._resident.pop(aid)
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------- body


def make_body(store: Store, cfg: Config, target: Target, log) -> tuple[str | None, str]:
    """Returns (body, source). Calls the model when configured, falls back to
    the target's stored template so a dead API never stops the rotation."""
    avoid = store.recent_bodies(target.id, cfg.llm.avoid_window) if cfg.llm.avoid_duplicates else []

    if cfg.comment_source == "llm":
        try:
            body = generate_review(cfg, target, target.rating, avoid, log=log)
            return body, "llm"
        except LLMError as exc:
            log(f"    llm unavailable: {exc}")
            if target.comment.strip():
                log("    fallback -> stored template")
                return render_comment(target.comment, target.place_name), "template"
            return None, "none"

    if target.comment.strip():
        return render_comment(target.comment, target.place_name), "template"
    return None, "none"


# ---------------------------------------------------------------- execution


def _execute(pool: ContextPool, cfg: Config, account: Account,
             target: Target, body: str, log) -> Outcome:
    try:
        ctx = pool.get(account)
    except SessionExpired as exc:
        return Outcome("failed", f"SESSION_DEAD {exc}")
    except Exception as exc:  # noqa: BLE001
        return Outcome("failed", f"profile: {exc.__class__.__name__}: {exc}")
    return post_review(ctx, cfg, target, body, log)


def _try_relogin(store: Store, cfg: Config, account: Account,
                 passwords: dict[str, str], headless: bool | None, log) -> bool:
    from .accounts import relogin  # local import: avoids a cycle at module load

    password = passwords.get((account.email or "").lower())
    if not password:
        log("    no stored password — cannot re-authenticate automatically")
        return False
    try:
        log(f"    re-authenticating {account.email} …")
        return relogin(store, cfg, account, password, out=log, headless=bool(headless))
    except ChallengeRequired as exc:
        log(f"    re-login needs a human: {exc}")
        return False


# ---------------------------------------------------------------- run


def run(store: Store, cfg: Config,
        account_ids: list[int] | None = None,
        limit: int | None = None,
        headless: bool | None = None,
        keep_open: bool | None = None,
        dry_run: bool = False,
        passwords: dict[str, str] | None = None,
        out=print) -> dict[str, int]:

    accounts = store.list_accounts(only_active=True)
    if account_ids:
        wanted = set(account_ids)
        accounts = [a for a in accounts if a.id in wanted]
    pool_size = len(accounts)
    accounts = [a for a in accounts
                if not store.account_cooling_down(a, cfg.account_cooldown_hours)]

    if not accounts:
        out("no usable accounts — add one, or wait out account_cooldown_hours")
        return {}

    targets = store.list_targets(only_pending=True)
    if not targets:
        out("no pending targets")
        return {}

    plan = build_plan(store, cfg, accounts, targets, limit, pool_size=pool_size)
    if not plan:
        out("nothing to do — every target already has its reviews")
        return {}

    keep_open = cfg.raw.get("keep_contexts_open", False) if keep_open is None else keep_open
    passwords = {k.lower(): v for k, v in (passwords or {}).items()}

    out(f"plan: {len(plan)} review(s) across {len({s.account.id for s in plan})} account(s)")
    out(f"rotation={cfg.rotation}  comment_source={cfg.comment_source}  "
        f"keep_contexts_open={bool(keep_open)}")

    if dry_run:
        for i, step in enumerate(plan, 1):
            name = step.target.place_name or step.target.place_url
            out(f"  {i:>2}. {step.account.label:<20} -> #{step.target.id} "
                f"{step.target.rating}* {name[:56]}")
        return {"planned": len(plan)}

    tally: dict[str, int] = {}
    pool = ContextPool(cfg, headless, bool(keep_open))
    posted_per_account: dict[int, int] = {}
    relogin_tried: set[int] = set()

    try:
        for i, step in enumerate(plan, 1):
            account, target = step.account, step.target
            name = target.place_name or target.place_url
            out(f"[{i}/{len(plan)}] {account.label} -> #{target.id} "
                f"{target.rating}* {name[:56]}")

            body, source = make_body(store, cfg, target, out)
            if not body:
                store.record_job(account.id, target.id, "failed", "no comment source")
                tally["failed"] = tally.get("failed", 0) + 1
                out("    failed: no comment source (empty template, llm off or down)")
                continue

            out(f"    body ({source}, {len(body.split())} words): {body[:90]}...")

            outcome = _execute(pool, cfg, account, target, body, out)

            # One automatic re-auth per account, then the step is retried once.
            if outcome.status == "failed" and "SESSION_DEAD" in (outcome.detail or "") \
                    and account.id not in relogin_tried:
                relogin_tried.add(account.id)
                store.set_account_status(account.id, "dead")
                pool.drop(account)
                if _try_relogin(store, cfg, account, passwords, headless, out):
                    out("    session restored — retrying the step")
                    outcome = _execute(pool, cfg, account, target, body, out)
                else:
                    out("    account left disabled for this run")

            tally[outcome.status] = tally.get(outcome.status, 0) + 1
            store.record_job(account.id, target.id, outcome.status, outcome.detail)

            if outcome.status in ("posted", "unknown"):
                store.add_body(target.id, body, account.id, source)
                posted_per_account[account.id] = posted_per_account.get(account.id, 0) + 1

            if outcome.status == "posted":
                out(f"    posted + rated {target.rating}*")
            elif outcome.status == "unknown":
                out(f"    unknown: {outcome.detail}")
            elif outcome.status == "skipped":
                out(f"    skipped: {outcome.detail}")
            else:
                out(f"    failed: {outcome.detail}")
                if "SESSION_DEAD" in (outcome.detail or ""):
                    store.set_account_status(account.id, "dead")
                    pool.drop(account)
                    out("    account disabled — dropped from the rotation")

            if not keep_open:
                pool.release_transient()

            if i < len(plan):
                same_next = plan[i].account.id == account.id
                pause(cfg.delay_between_reviews if same_next else cfg.delay_between_accounts)
    finally:
        pool.close()

    for account_id, count in posted_per_account.items():
        store.mark_account_used(account_id, count)

    quota = quota_for(cfg, pool_size, len(targets))
    for t in targets:
        if store.posted_count_for_target(t.id) >= quota:
            store.set_target_status(t.id, "done")

    out("")
    out(f"run complete — {tally}")
    return tally
