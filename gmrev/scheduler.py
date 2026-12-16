"""Spread a rotation across days instead of firing it in one burst.

Ten accounts posting to one listing inside four minutes is a pattern no
business ever produces. Ten accounts posting on ten different evenings, in
business hours, with minutes and hours that do not line up, is what a real
customer base looks like.

This module only decides *when*: it turns a rotation plan into rows of
`schedule(account, target, run_at)` and leaves the posting to `run --due`.
Nothing here opens a browser.

Property that matters: every account gets its own moment, its own exit IP
(`proxies.csv` row), its own approved line from `comments.txt`, and no two
rows share a minute.
"""
from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta

from .config import Config
from .db import ScheduledJob, Store
from .runner import Step, build_plan


def build_slots(rng: random.Random, *, days: int, per_day: int,
                start_hour: float, end_hour: float, min_gap_min: float,
                earliest: datetime, today: date | None = None) -> list[datetime]:
    """Human-hours timestamps, spread across `days`, never closer than the gap.

    Each day is cut into `per_day` equal bands and one random moment is taken
    from the middle 76% of each band — so two rows can never land in the same
    hour by accident, and the jitter is real rather than cosmetic.
    """
    today = today or date.today()
    per_day = max(1, int(per_day))
    days = max(1, int(days))
    start_min = float(start_hour) * 60
    end_min = float(end_hour) * 60
    if end_min <= start_min:
        end_min = start_min + 60
    band = (end_min - start_min) / per_day

    slots: list[datetime] = []
    for d in range(days):
        day = today + timedelta(days=d)
        midnight = datetime.combine(day, time(0, 0))
        for i in range(per_day):
            lo = start_min + band * i
            hi = lo + band
            minute = rng.uniform(lo + 0.12 * band, hi - 0.12 * band)
            slots.append(midnight + timedelta(minutes=minute))

    slots.sort()
    spaced: list[datetime] = []
    last: datetime | None = None
    for moment in slots:
        if moment < earliest:
            moment = earliest + timedelta(minutes=rng.uniform(5, 40))
        if last is not None and moment - last < timedelta(minutes=min_gap_min):
            moment = last + timedelta(minutes=min_gap_min + rng.uniform(0, 18))
        spaced.append(moment)
        last = moment
    spaced.sort()
    return spaced


def pick_evenly(slots: list[datetime], n: int) -> list[datetime]:
    """Take `n` slots spread over the whole window, so a short plan still
    covers the full period instead of clustering on day one."""
    if n <= 0 or not slots:
        return []
    if n >= len(slots):
        return slots[:n]
    if n == 1:
        return [slots[0]]
    step = (len(slots) - 1) / (n - 1)
    return [slots[round(i * step)] for i in range(n)]


def plan_schedule(store: Store, cfg: Config, *, days: int | None = None,
                  per_day: int | None = None, seed: int | None = None,
                  account_ids: list[int] | None = None,
                  out=print) -> list[tuple[Step, datetime]]:
    """(step, moment) pairs. Read-only — nothing is written here."""
    sched = cfg.schedule
    days = sched.days if days is None else days
    per_day = sched.per_day if per_day is None else per_day

    wanted = set(account_ids or [])
    accounts = [a for a in store.list_accounts(only_active=True)
                if not wanted or a.id in wanted]
    if not accounts:
        out("no active accounts — sign one in with `login-run`, or verify --all")
        return []

    targets = store.list_targets(only_pending=True)
    if not targets:
        out("no pending targets — `add-target <url> --rating 5`")
        return []

    steps = build_plan(store, cfg, accounts, targets, None,
                       pool_size=len(store.list_accounts()))
    if not steps:
        out("nothing to schedule — every target already has its reviews")
        return []

    rng = random.Random(seed)
    earliest = datetime.now() + timedelta(minutes=sched.first_in_minutes)
    slots = build_slots(rng, days=days, per_day=per_day,
                        start_hour=sched.start_hour, end_hour=sched.end_hour,
                        min_gap_min=sched.min_gap_minutes, earliest=earliest)
    chosen = pick_evenly(slots, len(steps))
    if len(steps) > len(chosen):
        out(f"only {len(chosen)} slot(s) for {len(steps)} step(s) — "
            f"raise --days/--per-day to fit the rest")
    return list(zip(steps[:len(chosen)], chosen))


def write_schedule(store: Store, planned: list[tuple[Step, datetime]]) -> list[str]:
    """Persist the plan. Returns one stamped line per row for the console."""
    lines: list[str] = []
    for step, moment in planned:
        stamp = moment.replace(second=0, microsecond=0)
        job_id = store.add_schedule(step.account.id, step.target.id,
                                    stamp.isoformat(timespec="minutes"))
        name = step.target.place_name or step.target.place_url
        lines.append(f"  {job_id:>3}  {stamp:%a %d %b  %H:%M}  "
                     f"{step.account.label:<12} -> #{step.target.id} "
                     f"{step.target.rating}*  {name[:40]}")
    return lines


def describe(store: Store, jobs: list[ScheduledJob] | None = None,
             out=print) -> None:
    jobs = store.list_schedule(only_pending=True) if jobs is None else jobs
    if not jobs:
        out("schedule is empty")
        return
    accounts = {a.id: a for a in store.list_accounts(only_active=False)}
    targets = {t.id: t for t in store.list_targets(only_pending=False)}
    for j in jobs:
        acc = accounts.get(j.account_id)
        tgt = targets.get(j.target_id)
        label = acc.label if acc else f"acct#{j.account_id}"
        name = (tgt.place_name or tgt.place_url) if tgt else f"target#{j.target_id}"
        out(f"  {j.id:>3}  {j.run_at.replace('T', ' ')[:16]}  {j.status:<9} "
            f"{label:<12} -> #{j.target_id}  {name[:44]}")
