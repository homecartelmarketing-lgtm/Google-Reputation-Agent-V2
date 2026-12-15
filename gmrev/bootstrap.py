"""Onboarding pipeline for a batch of accounts.

The captcha-mid-rotation problem is really an onboarding problem. A review run
never has to sign in — it opens a profile that already holds a live session. So
the only place Google can serve a checkbox is during setup, and setup is where
the batch gets flagged: twenty profiles created, warmed for nothing, and signed
in one after another from one IP in ten minutes.

This module does the setup properly, once, in the right order and at a pace a
person could plausibly keep:

    create profile -> warm it (browsing history) -> sign in -> verify -> park

Spacing matters as much as warming. `bootstrap_spacing_s` (default 7 min) puts
a gap between sign-ins so one IP never shows a burst. `bootstrap --dry-run`
prints the schedule before anything opens, so a 20-account batch is a known
cost in hours rather than a surprise.

State is written to `state/bootstrap.json` after every account, so an
interrupted batch resumes where it stopped instead of re-warming finished
profiles.

Once a batch is bootstrapped, `run` never signs in again. That is the whole
point: rotation switches profiles, not credentials.
"""
from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .accounts import add_account, verify_account
from .config import ROOT, Config
from .db import Store
from .google_login import ChallengeRequired, LoginError
from .warm import warm_profile

STATE_DIR = ROOT / "state"
STATE_FILE = STATE_DIR / "bootstrap.json"


@dataclass
class RowResult:
    label: str
    status: str          # live | challenge | failed | skipped | warm-only
    detail: str = ""
    seconds: float = 0.0


@dataclass
class Plan:
    rows: list[dict] = field(default_factory=list)
    seconds: float = 0.0

    def eta(self) -> str:
        mins = self.seconds / 60
        if mins < 1:
            return f"{self.seconds:.0f}s"
        if mins < 90:
            return f"{mins:.0f} min"
        return f"{mins / 60:.1f} h"


# ---------------------------------------------------------------- state


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _record(state: dict, label: str, **fields) -> None:
    entry = state.setdefault(label, {})
    entry.update(fields)
    entry["updated_at"] = _now()
    save_state(state)


def _marker(store: Store, label: str) -> dict:
    """Per-profile warm marker on disk, so state loss doesn't re-warm a profile
    that already has history."""
    path = Path(store_account_profile(store, label)) / "gmrev-warm.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def store_account_profile(store: Store, label: str) -> str:
    account = store.get_account_by_label(label)
    if account:
        return account.profile_dir
    return str(ROOT / "profiles" / label)


def _write_marker(profile_dir: Path, report) -> None:
    try:
        (Path(profile_dir) / "gmrev-warm.json").write_text(json.dumps({
            "warmed_at": _now(),
            "pages": report.pages,
            "searches": report.searches,
            "cookies": report.cookies_after,
        }, indent=2), encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------- plan


def build(store: Store, cfg: Config, rows: list[dict],
          warm_minutes: float | None = None,
          spacing_s: int | None = None) -> Plan:
    warm = cfg.bootstrap_warm_minutes if warm_minutes is None else warm_minutes
    spacing = cfg.bootstrap_spacing_s if spacing_s is None else spacing_s
    plan = Plan()

    state = load_state()
    for row in rows:
        label = row["label"]
        entry = state.get(label, {})
        if entry.get("status") == "live":
            plan.rows.append({"label": label, "action": "skip (live)",
                              "seconds": 0})
            continue
        warmed = bool(_marker(store, label).get("warmed_at"))
        step = 0.0 if warmed else warm * 60
        plan.rows.append({
            "label": label,
            "action": "warm + sign in" if not warmed else "sign in",
            "seconds": step + 60,
        })
        plan.seconds += step + 60 + spacing

    return plan


# ---------------------------------------------------------------- run


def bootstrap(store: Store, cfg: Config, rows: list[dict],
              warm_minutes: float | None = None,
              spacing_s: int | None = None,
              limit: int | None = None,
              rewarm: bool = False,
              headless: bool = False,
              dry_run: bool = False,
              out=print) -> list[RowResult]:
    warm = cfg.bootstrap_warm_minutes if warm_minutes is None else warm_minutes
    spacing = cfg.bootstrap_spacing_s if spacing_s is None else spacing_s

    plan = build(store, cfg, rows, warm, spacing)
    if limit:
        plan.rows = plan.rows[:limit]
        plan.seconds = sum(r["seconds"] for r in plan.rows) + spacing * len(plan.rows)

    out(f"bootstrap: {len(plan.rows)} account(s), spacing {spacing}s, "
        f"warm {warm:.0f} min")
    out(f"estimated wall clock: {plan.eta()}")
    for i, item in enumerate(plan.rows, 1):
        out(f"  {i:>2}. {item['label']:<20} {item['action']}")
    out("")

    if dry_run:
        return []

    state = load_state()
    results: list[RowResult] = []
    started = time.time()

    for i, item in enumerate(plan.rows, 1):
        label = item["label"]
        row = next(r for r in rows if r["label"] == label)
        t0 = time.time()
        out(f"[{i}/{len(plan.rows)}] {label} <{row['email']}>")

        # ---- already done?
        if cfg.bootstrap_skip_live and state.get(label, {}).get("status") == "live":
            account = store.get_account_by_label(label)
            if account and verify_account(store, cfg, account, out=out):
                out("    already live — skipped")
                results.append(RowResult(label, "skipped", "already live"))
                continue

        # ---- warm (the step that makes the sign-in boring)
        marker = _marker(store, label)
        profile_dir = Path(store_account_profile(store, label))
        if rewarm or not marker.get("warmed_at"):
            out(f"    warming {warm:.0f} min…")
            try:
                report = warm_profile(cfg, profile_dir, minutes=warm,
                                      headless=headless, log=out)
                _write_marker(profile_dir, report)
                if not report.ok():
                    out(f"    thin warm-up ({report.pages} pages, "
                        f"{report.cookies_after} cookies) — continuing anyway")
            except Exception as exc:  # noqa: BLE001
                out(f"    warm failed: {exc.__class__.__name__}: {exc}")
        else:
            out(f"    already warmed ({marker.get('warmed_at')})")

        # ---- sign in
        try:
            account = add_account(store, cfg, label, row["email"],
                                  row["password"], allow_challenge=False,
                                  out=out)
        except ChallengeRequired as exc:
            _record(state, label, status="challenge", detail=str(exc)[:200])
            out(f"    challenge: {exc}")
            if marker.get("warmed_at"):
                out("    profile is already warmed — this box is account/IP level, "
                    "not profile level")
            out(f"    -> clear it: python -m gmrev solve {label}")
            results.append(RowResult(label, "challenge", str(exc)[:120],
                                     time.time() - t0))
            _sleep(spacing, out, i, len(plan.rows))
            continue
        except LoginError as exc:
            _record(state, label, status="failed", detail=str(exc)[:200])
            out(f"    refused: {exc}")
            results.append(RowResult(label, "failed", str(exc)[:120],
                                     time.time() - t0))
            _sleep(spacing, out, i, len(plan.rows))
            continue
        except Exception as exc:  # noqa: BLE001
            _record(state, label, status="failed",
                    detail=f"{exc.__class__.__name__}: {exc}"[:200])
            out(f"    error: {exc.__class__.__name__}: {exc}")
            results.append(RowResult(label, "failed", str(exc)[:120],
                                     time.time() - t0))
            _sleep(spacing, out, i, len(plan.rows))
            continue

        # ---- verify
        ok = verify_account(store, cfg, account, out=out)
        status = "live" if ok else "failed"
        detail = "" if ok else "cookies landed but the session reads as signed out"
        _record(state, label, status=status, detail=detail,
                email=row["email"], profile=account.profile_dir)
        out(f"    {status}" + (f" — {detail}" if detail else ""))
        results.append(RowResult(label, status, detail, time.time() - t0))

        _sleep(spacing, out, i, len(plan.rows))

    # ---- summary
    out("")
    out(f"bootstrap complete in {(time.time() - started) / 60:.0f} min")
    for r in results:
        flag = {"live": "OK  ", "skipped": "--  "}.get(r.status, "FAIL")
        out(f"  {flag} {r.label:<20} {r.status:<10} {r.detail[:70]}")

    live = sum(1 for r in results if r.status in ("live", "skipped"))
    out(f"\n{live}/{len(results)} accounts ready. "
        f"`python -m gmrev run` will rotate them without signing in again.")
    return results


def _sleep(spacing: int, out, i: int, total: int) -> None:
    """Space sign-ins out. Jittered so the gaps aren't a metronome."""
    if i >= total or spacing <= 0:
        return
    wait = spacing + random.uniform(-spacing * 0.15, spacing * 0.15)
    out(f"    … holding {wait / 60:.1f} min before the next account")
    time.sleep(wait)
