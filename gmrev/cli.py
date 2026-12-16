"""CLI. Run as `python -m gmrev <command>`."""
from __future__ import annotations

import argparse
import csv
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from .accounts import add_account, load_credentials, solve_account, verify_account
from .captcha import CaptchaError, make_solver, solve_on_page
from .bootstrap import bootstrap
from .config import Config
from .db import Store, Target
from .discover import discover
from .google_login import ChallengeRequired
from .handoff import handover
from .llm import LLMError, generate_review
from .runner import build_plan, run, run_due
from .scheduler import describe, plan_schedule, write_schedule
from .warm import warm_account


def _store(cfg: Config) -> Store:
    return Store(cfg.db_path)


def cmd_init(args, cfg: Config) -> int:
    cfg.ensure_dirs()
    store = _store(cfg)
    store.close()
    print(f"store ready: {cfg.db_path}")
    print(f"profiles:   {cfg.profiles_dir}")
    print(f"artifacts:  {cfg.artifacts_dir}")
    return 0


def cmd_add_account(args, cfg: Config) -> int:
    cfg.ensure_dirs()
    store = _store(cfg)
    try:
        acc = add_account(store, cfg, args.label, args.email, args.password,
                          manual=args.manual, fresh=args.fresh, wipe=args.wipe)
        print(f"account ready: id={acc.id} label={acc.label}")
    except Exception as exc:  # noqa: BLE001
        print(f"add-account failed: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
    return 0


def cmd_login_all(args, cfg: Config) -> int:
    """Sign every row of accounts.csv into its own profile."""
    cfg.ensure_dirs()
    rows = load_credentials(Path(args.csv))
    if not rows:
        print(f"no usable rows in {args.csv} (need label,email,password)", file=sys.stderr)
        return 1
    store = _store(cfg)
    ok = 0
    for row in rows:
        label = row["label"]
        print(f"\n=== {label} <{row['email']}>")
        try:
            add_account(store, cfg, label, row["email"], row["password"],
                        allow_challenge=not args.strict)
            ok += 1
        except ChallengeRequired as exc:
            print(f"  needs a human: {exc}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"  failed: {exc.__class__.__name__}: {exc}", file=sys.stderr)
    store.close()
    print(f"\n{ok}/{len(rows)} signed in")
    return 0 if ok else 1


def cmd_verify(args, cfg: Config) -> int:
    store = _store(cfg)
    # An explicit --account must reach a dead row too — that is the whole point
    # of asking about it by id, and the only way to re-check one profile.
    targets = store.list_accounts(only_active=not (args.all or args.account))
    if args.account:
        targets = [a for a in targets if a.id in set(args.account)]
    ok = 0
    for a in targets:
        if verify_account(store, cfg, a):
            ok += 1
            print(f"[{a.label}] live")
    store.close()
    print(f"{ok}/{len(targets)} live")
    return 0 if ok == len(targets) else 1


def cmd_list_accounts(args, cfg: Config) -> int:
    store = _store(cfg)
    rows = store.list_accounts(only_active=not args.all)
    if not rows:
        print("(none)")
    for a in rows:
        print(f"{a.id:>3}  {a.label:<24} {a.status:<7} "
              f"posted={a.reviews_posted:<4} last={a.last_used_at or '-'}")
    store.close()
    return 0


def cmd_add_target(args, cfg: Config) -> int:
    cfg.ensure_dirs()
    store = _store(cfg)
    t = store.add_target(
        place_url=args.url,
        comment=args.comment or "",
        rating=args.rating,
        place_name=args.name,
    )
    print(f"target #{t.id} queued (rating {t.rating})")
    store.close()
    return 0


def cmd_import_targets(args, cfg: Config) -> int:
    cfg.ensure_dirs()
    store = _store(cfg)
    path = Path(args.csv)
    if not path.exists():
        print(f"file not found: {path}", file=sys.stderr)
        return 1
    n = 0
    with path.open(newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            url = (row.get("url") or "").strip()
            if not url:
                continue
            store.add_target(url, (row.get("comment") or "").strip(),
                             int(row.get("rating") or 4), (row.get("name") or None))
            n += 1
    print(f"imported {n} target(s)")
    store.close()
    return 0


def cmd_list_targets(args, cfg: Config) -> int:
    store = _store(cfg)
    rows = store.list_targets(only_pending=not args.all)
    if not rows:
        print("(none)")
    for t in rows:
        head = (t.place_name or t.place_url)[:60]
        print(f"{t.id:>3}  {t.status:<8} {t.rating}*  {head}")
    store.close()
    return 0


def cmd_plan(args, cfg: Config) -> int:
    store = _store(cfg)
    all_active = store.list_accounts()
    accounts = [a for a in all_active
                if not store.account_cooling_down(a, cfg.account_cooldown_hours)]
    targets = store.list_targets(only_pending=True)
    plan = build_plan(store, cfg, accounts, targets, args.limit,
                      pool_size=len(all_active))
    if not plan:
        print("empty plan — no accounts, no pending targets, or quotas already met")
    for i, s in enumerate(plan, 1):
        name = s.target.place_name or s.target.place_url
        print(f"{i:>3}. {s.account.label:<22} -> #{s.target.id} "
              f"{s.target.rating}* {name[:56]}")
    print(f"\n{len(plan)} step(s), rotation={cfg.rotation}, source={cfg.comment_source}")
    store.close()
    return 0


def cmd_gen(args, cfg: Config) -> int:
    """Preview a generated body without touching a browser."""
    store = _store(cfg)
    target = None
    if args.target:
        for t in store.list_targets(only_pending=False):
            if t.id == args.target:
                target = t
                break
        if not target:
            print(f"target #{args.target} not found", file=sys.stderr)
            store.close()
            return 1
    else:
        target = Target(id=0, place_url="", place_name=args.name,
                        rating=args.rating, comment="", status="pending", created_at="")

    avoid = store.recent_bodies(target.id, cfg.llm.avoid_window) if target.id else []
    n = args.n
    for i in range(n):
        try:
            body = generate_review(cfg, target, args.rating or target.rating, avoid, log=print)
        except LLMError as exc:
            print(f"llm error: {exc}", file=sys.stderr)
            store.close()
            return 1
        print(f"\n[{i + 1}/{n}] {len(body.split())} words\n{body}")
        avoid = [body] + avoid
    store.close()
    return 0


def cmd_discover(args, cfg: Config) -> int:
    """Read-only Maps sweep using a signed-in profile. No review composer."""
    store = _store(cfg)
    accounts = store.list_accounts()
    if args.account:
        accounts = [a for a in accounts if a.id == args.account]
    if not accounts:
        print("no accounts", file=sys.stderr)
        store.close()
        return 1
    account = accounts[0]

    try:
        places = discover(cfg, account, args.query, args.scrolls,
                          headless=not args.headed)
    except Exception as exc:  # noqa: BLE001
        print(f"discover failed: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        store.close()
        return 1

    if not places:
        print("(no places found)")
        store.close()
        return 0

    ranked = sorted(places, key=lambda p: (p.reviews is None, p.reviews or 0))
    for p in ranked[: args.limit]:
        count = f"{p.reviews:>5}" if p.reviews is not None else "    ?"
        star = f"{p.rating:.1f}" if p.rating is not None else " ? "
        print(f"{count} reviews  {star}*  {p.name[:44]:<44} {p.href}")
    print(f"\n{len(places)} place(s) harvested, showing {len(ranked[: args.limit])}")
    store.close()
    return 0


def cmd_solve(args, cfg: Config) -> int:
    """Open a profile headed and hold it open until a human clears any captcha."""
    cfg.ensure_dirs()
    store = _store(cfg)
    labels = args.label or [a.label for a in store.list_accounts(only_active=not args.all)]
    if not labels:
        print("no accounts", file=sys.stderr)
        store.close()
        return 1
    ok = 0
    for label in labels:
        account = store.get_account_by_label(label)
        if not account:
            print(f"{label}: not in the store — run add-account first", file=sys.stderr)
            continue
        print(f"\n=== {label} <{account.email or '?'}>")
        if solve_account(store, cfg, account, timeout_s=args.minutes * 60):
            ok += 1
    store.close()
    print(f"\n{ok}/{len(labels)} signed in")
    return 0 if ok else 1


def cmd_login_run(args, cfg: Config) -> int:
    """Human signs in once; the same window then posts the review on its own.

    Batch mode: pass many labels and the windows come one after another, each
    with its own proxy row and its own approved comment. This is the onboarding
    path for a fresh pool — ten accounts in one sitting, no password in the
    tool, no captcha farming.
    """
    cfg.ensure_dirs()
    store = _store(cfg)

    labels = list(args.label or [])
    if not labels and args.from_csv:
        labels = [r["label"] for r in load_credentials(Path(args.from_csv))]
    if not labels:
        labels = [a.label for a in store.list_accounts(only_active=False)]
    if not labels:
        print("no accounts — pass a label: gmrev login-run acct3", file=sys.stderr)
        store.close()
        return 1

    if args.skip_live:
        keep = []
        for label in labels:
            acc = store.get_account_by_label(label)
            if acc and acc.status == "active":
                print(f"{label:<14} already active — skipped")
                continue
            keep.append(label)
        labels = keep
        if not labels:
            print("every label is already active", file=sys.stderr)
            store.close()
            return 0

    minutes = args.minutes if args.minutes is not None else cfg.manual_login_minutes
    signed = posted = 0
    results = []
    try:
        for i, label in enumerate(labels, 1):
            print(f"\n=== [{i}/{len(labels)}] {label}")
            try:
                r = handover(store, cfg, label,
                             url=args.url, rating=args.rating,
                             comment=args.comment or "", name=args.name,
                             minutes=minutes, post=not args.no_post,
                             allow_direct=args.allow_direct,
                             target_id=args.target)
            except Exception as exc:  # noqa: BLE001 — one bad profile must not sink the batch
                print(f"  {label}: {exc.__class__.__name__}: {exc}", file=sys.stderr)
                r = {"label": label, "signed_in": False, "email": None,
                     "status": "error", "detail": str(exc)}
            results.append(r)
            signed += 1 if r["signed_in"] else 0
            posted += 1 if r["status"] == "posted" else 0

            if i < len(labels) and args.spacing > 0:
                left = args.spacing
                print(f"\n  next window in {int(left)}s — close this one if you like")
                while left > 0:
                    time.sleep(min(10, left))
                    left -= 10
    except KeyboardInterrupt:
        print("\ninterrupted — finished accounts are saved, rerun to continue")
    finally:
        store.close()

    print("")
    for r in results:
        mark = "live" if r["signed_in"] else "no session"
        print(f"  {r['label']:<22} {mark:<11} {r['status']:<16} {r['email'] or '-'}")
    print(f"{signed}/{len(labels)} signed in, {posted} review(s) posted")
    return 0 if signed else 1


def cmd_schedule(args, cfg: Config) -> int:
    """Spread the rotation across days. Nothing posts until `run --due`."""
    cfg.ensure_dirs()
    store = _store(cfg)
    try:
        if args.clear:
            n = store.clear_schedule(pending_only=not args.all)
            print(f"cleared {n} row(s)")
            return 0

        if args.reset:
            n = 0
            for j in store.list_schedule(only_pending=False):
                if j.status in ("failed", "skipped", "cancelled"):
                    store.set_schedule_status(j.id, "pending", None)
                    n += 1
            print(f"reopened {n} row(s) for another attempt")
            return 0

        if args.list:
            describe(store)
            nxt = store.next_schedule_at()
            print(f"\nnext due: {nxt.replace('T', ' ')[:16] if nxt else '-'}")
            return 0

        s = cfg.schedule
        days = args.days or s.days
        per_day = args.per_day or s.per_day
        planned = plan_schedule(store, cfg, days=days, per_day=per_day,
                                seed=args.seed, account_ids=args.account or None)
        if not planned:
            return 1
        print(f"{len(planned)} review(s)  window {days} day(s) x {per_day}/day  "
              f"hours {s.start_hour:g}-{s.end_hour:g}  "
              f"gap >= {s.min_gap_minutes:g} min")
        for line in write_schedule(store, planned):
            print(line)
        print("")
        print(f"queued {len(planned)} row(s). post them with: "
              f"python -m gmrev run --due")
    finally:
        store.close()
    return 0


def cmd_watch(args, cfg: Config) -> int:
    """The unattended loop: post what is due, sleep, check again."""
    cfg.ensure_dirs()
    store = _store(cfg)
    headless = True if args.headless else (False if args.headed else None)
    passwords: dict[str, str] = {}
    if not args.no_relogin:
        for row in load_credentials(Path(args.accounts_csv)):
            passwords[row["email"]] = row["password"]

    print(f"watching — interval {args.interval}s, headless={headless}")
    try:
        while True:
            tally = run_due(store, cfg, headless=headless, passwords=passwords)
            if args.once:
                break
            nxt = store.next_schedule_at()
            wait = float(args.interval)
            if nxt:
                try:
                    gap = (datetime.fromisoformat(nxt) - datetime.now()).total_seconds()
                    wait = max(30.0, min(wait, gap)) if gap > 0 else 30.0
                except ValueError:
                    pass
            when = f" (next due {nxt.replace('T', ' ')[:16]})" if nxt else " (nothing queued)"
            print(f"  idle — checking again in {int(wait)}s{when}")
            time.sleep(wait)
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        store.close()
    return 0


def _proxy_url(row) -> str:
    server = row.server
    if not row.username and not row.password:
        return server
    scheme, sep, host = server.partition("://")
    if not sep:
        return f"http://{row.username}:{row.password}@{server}"
    return f"{scheme}://{row.username}:{row.password}@{host}"


def _egress(row, timeout_s: int = 25) -> tuple[bool, str]:
    """Real request through the proxy. curl when it is on the box (Windows 10+
    ships it), urllib otherwise. Prints what the exit node says, not what we
    hoped it would say."""
    proxy = _proxy_url(row)
    try:
        done = subprocess.run(
            ["curl.exe", "-sS", "-m", str(timeout_s), "-x", proxy,
             "https://api.ipify.org"],
            capture_output=True, text=True, timeout=timeout_s + 10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        body = (done.stdout or "").strip()
        if done.returncode == 0 and body:
            return True, body[:40]
        err = (done.stderr or done.stdout or "").strip().splitlines()
        return False, (err[0] if err else f"curl exit {done.returncode}")[:110]
    except FileNotFoundError:
        pass
    except subprocess.SubprocessError as exc:
        return False, f"curl: {exc.__class__.__name__}"

    import urllib.error
    import urllib.request

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    try:
        with opener.open("https://api.ipify.org", timeout=timeout_s) as resp:
            return True, resp.read().decode("utf-8", "replace").strip()[:40]
    except (urllib.error.URLError, OSError) as exc:
        return False, str(exc)[:110]


def cmd_preflight(args, cfg: Config) -> int:
    """Read-only check: is every account row actually ready to post?

    Four things must line up per label — an accounts.csv row, a store row, a
    profile directory holding a pinned identity, and its own proxies.csv row.
    Missing any of them is one line of output here instead of a surprise in the
    middle of a scheduled post.
    """
    from .accounts import profile_path
    from .proxy import load_proxies

    store = _store(cfg)
    proxies = load_proxies(Path(cfg.proxy_file))
    csv_rows = {r["label"]: r for r in load_credentials(Path(args.csv))}
    by_label = {a.label: a for a in store.list_accounts(only_active=False)}
    # CSV order first, then anything the store knows that the CSV does not —
    # a profile signed in by hand lives in the store before it lives in the CSV,
    # and hiding it here would be exactly the surprise this command exists for.
    labels = list(csv_rows) + [l for l in by_label if l not in csv_rows]
    if not labels:
        print(f"nothing to check — {args.csv} is empty and the store has no accounts")
        store.close()
        return 1
    ready = 0
    print(f"{'label':<14} {'email':<28} {'csv':<6} {'row':<8} {'profile':<9} "
          f"{'proxy':<11} state")
    for label in labels:
        acc = by_label.get(label)
        prof = profile_path(cfg, label)
        px = proxies.get(label.lower())
        csv_email = csv_rows.get(label, {}).get("email", "")
        store_email = (acc.email or "") if acc else ""
        # The label keys the profile directory. A CSV row carrying a different
        # address than the one the profile signed in with is a trap: the next
        # login would put a second Google account inside the same cookie jar.
        mismatch = bool(csv_email and store_email
                        and csv_email.lower() != store_email.lower())
        has_prof = (prof / "gmrev-id.json").exists()
        csv_mark = "yes" if label in csv_rows else "MISSING"
        row_mark = "yes" if acc else "MISSING"
        prof_mark = "pinned" if has_prof else ("dir" if prof.exists() else "none")
        px_mark = (px.password.rsplit("_session-", 1)[-1]
                   if px and "_session-" in px.password else ("row" if px else "NO ROW"))
        state = "EMAIL MISMATCH" if mismatch else (acc.status if acc else "-")
        ok = bool(acc and has_prof and px and acc.status == "active" and not mismatch)
        ready += 1 if ok else 0
        print(f"{label:<14} {(csv_email or store_email or '-')[:27]:<28} "
              f"{csv_mark:<6} {row_mark:<8} {prof_mark:<9} {px_mark:<11} {state}")
    store.close()

    print(f"\n{ready}/{len(labels)} ready to post")
    if ready < len(labels):
        missing_csv = [l for l in labels if l not in csv_rows]
        if missing_csv:
            print(f"  not in {args.csv}:          {', '.join(missing_csv)}")
            print("                              (fine for login-run, needed for auto re-login)")
        print("  no store row / no profile:  python -m gmrev login-run <label>")
        print("  session dead:               python -m gmrev login-run <label>")
        print("  proxy NO ROW:               add a proxies.csv line with the same label")
        print("  re-check sessions:          python -m gmrev verify --all")
    return 0 if ready == len(labels) else 1


def cmd_proxy(args, cfg: Config) -> int:
    """Show the sticky proxy each profile will use, optionally with a live
    egress test. One account, one exit IP — this is the command that proves it."""
    from .proxy import load_proxies

    rows = load_proxies(Path(cfg.proxy_file))
    if not rows:
        print(f"no proxy rows in {cfg.proxy_file}", file=sys.stderr)
        return 1
    print(f"{len(rows)} row(s)  file={cfg.proxy_file}  use_proxies={cfg.use_proxies}")
    bad = 0
    for name, row in sorted(rows.items()):
        user = (row.username[:8] + "…") if row.username else "-"
        tag = (row.password.rsplit("_session-", 1)[-1]
               if "_session-" in row.password else "-")
        line = f"  {name:<10} {row.server:<32} {user:<10} session={tag:<10}"
        if args.test:
            ok, info = _egress(row)
            bad += 0 if ok else 1
            line += f"  {'OK' if ok else 'FAIL'}  {info}"
        print(line)
    if args.test:
        print(f"\n{len(rows) - bad}/{len(rows)} proxies answered")
        return 0 if bad == 0 else 1
    if not cfg.use_proxies:
        print("\nuse_proxies: false — profiles run on the host IP. Set it true "
              "in config.yaml to switch every launch to its row.")
    return 0


def cmd_warm(args, cfg: Config) -> int:
    """Browse normally on a profile so Google stops serving a captcha."""
    cfg.ensure_dirs()
    store = _store(cfg)
    labels = args.label or [a.label for a in store.list_accounts()]
    if not labels:
        print("no accounts", file=sys.stderr)
        store.close()
        return 1
    good = 0
    for label in labels:
        report = warm_account(store, cfg, label, minutes=args.minutes,
                              headless=args.headless)
        if report and report.ok():
            good += 1
    store.close()
    print(f"\n{good}/{len(labels)} profiles warmed")
    return 0 if good else 1


def cmd_captcha(args, cfg: Config) -> int:
    """Report solver state, or solve one page's captcha on demand."""
    if args.check:
        key = cfg.captcha.resolved_key()
        solver = make_solver(cfg.captcha)
        print(f"enabled:  {cfg.captcha.enabled}")
        print(f"provider: {cfg.captcha.provider}")
        print(f"key env:  {cfg.captcha.api_key_env}")
        print(f"key:      {'set (' + key[:6] + '…)' if key else 'MISSING'}")
        print(f"armed:    {solver.name if solver else 'no'}")
        print(f"timeout:  {cfg.captcha.timeout_s}s, "
              f"attempts {cfg.captcha.max_attempts}")
        return 0 if solver else 1

    solver = make_solver(cfg.captcha)
    if not solver:
        print("no solver armed — set captcha.enabled + CAPTCHA_API_KEY", file=sys.stderr)
        return 1
    cfg.ensure_dirs()
    store = _store(cfg)
    account = store.get_account_by_label(args.label)
    store.close()
    if not account:
        print(f"no account '{args.label}'", file=sys.stderr)
        return 1

    from .browser import browser_context
    from pathlib import Path

    with browser_context(cfg, Path(account.profile_dir), headless=False) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(args.url, wait_until="domcontentloaded",
                  timeout=cfg.nav_timeout_ms)
        page.wait_for_timeout(4000)
        try:
            solve_on_page(page, solver)
        except CaptchaError as exc:
            print(f"solve failed: {exc}", file=sys.stderr)
            return 1
        print("token injected — check the window")
    return 0


def cmd_bootstrap(args, cfg: Config) -> int:
    """Warm, sign in and verify a whole accounts.csv batch, spaced out."""
    cfg.ensure_dirs()
    rows = load_credentials(Path(args.csv))
    if not rows:
        print(f"no usable rows in {args.csv} (need label,email,password)",
              file=sys.stderr)
        return 1

    store = _store(cfg)
    try:
        results = bootstrap(store, cfg, rows,
                            warm_minutes=args.minutes,
                            spacing_s=args.spacing,
                            limit=args.limit,
                            rewarm=args.rewarm,
                            headless=args.headless,
                            dry_run=args.dry_run)
    finally:
        store.close()

    if args.dry_run:
        return 0
    return 0 if any(r.status == "live" for r in results) else 1


def cmd_identity(args, cfg: Config) -> int:
    """Show the pinned fingerprint each profile will present."""
    from .fingerprint import load_or_create, reset
    from .proxy import proxy_for

    cfg.ensure_dirs()
    store = _store(cfg)
    labels = args.label or [a.label for a in store.list_accounts(only_active=False)]
    store.close()
    if not labels:
        print("no accounts", file=sys.stderr)
        return 1

    for label in labels:
        prof = cfg.profiles_dir / label
        if args.repin:
            fp = reset(prof, label, cfg.timezone_id, cfg.locale)
            print(f"{label:<20} repinned")
        fp = load_or_create(prof, label, cfg.timezone_id, cfg.locale)
        px = proxy_for(cfg, label)
        print(f"{label:<20} {fp.summary()}")
        print(f"{'':<20} ua: {fp.user_agent[:78]}")
        print(f"{'':<20} gpu: {fp.webgl_renderer[:78]}")
        print(f"{'':<20} proxy: {px['server'] if px else 'direct'}")
    return 0


def cmd_unlock(args, cfg: Config) -> int:
    """Kill whatever is holding a profile open, so the next launch can take it."""
    from .browser import profile_holders, reclaim_profile

    cfg.ensure_dirs()
    store = _store(cfg)
    labels = args.label or [a.label for a in store.list_accounts(only_active=False)]
    store.close()

    freed = 0
    for label in labels:
        prof = cfg.profiles_dir / label
        pids = profile_holders(prof)
        if not pids:
            print(f"{label:<20} free")
            continue
        print(f"{label:<20} held by {len(pids)} process(es): {pids}")
        killed = reclaim_profile(prof)
        print(f"{'':<20} reclaimed {killed}, remaining: "
              f"{profile_holders(prof) or 'none'}")
        freed += 1
    return 0 if freed >= 0 else 1


def cmd_run(args, cfg: Config) -> int:
    cfg.ensure_dirs()
    store = _store(cfg)
    headless = True if args.headless else (False if args.headed else None)
    keep_open = True if args.keep_open else (False if args.close_profiles else None)
    passwords: dict[str, str] = {}
    if not args.no_relogin:
        for row in load_credentials(Path(args.accounts_csv)):
            passwords[row["email"]] = row["password"]
    try:
        if args.due:
            tally = run_due(store, cfg,
                            headless=headless,
                            keep_open=keep_open,
                            dry_run=args.dry_run,
                            passwords=passwords)
        else:
            tally = run(store, cfg,
                        account_ids=args.account or None,
                        limit=args.limit,
                        headless=headless,
                        keep_open=keep_open,
                        dry_run=args.dry_run,
                        passwords=passwords)
    finally:
        store.close()
    if not tally:
        return 1
    return 0


def cmd_status(args, cfg: Config) -> int:
    store = _store(cfg)
    accs = store.list_accounts(only_active=False)
    tgts = store.list_targets(only_pending=False)
    print(f"accounts: {len(accs)}  (active {sum(1 for a in accs if a.status == 'active')})")
    print(f"targets:  {len(tgts)}  (pending {sum(1 for t in tgts if t.status == 'pending')})")
    s = store.summary()
    if s:
        for k, v in sorted(s.items()):
            print(f"  jobs {k:<8} {v}")
    print(f"comment_source={cfg.comment_source}  rotation={cfg.rotation}  "
          f"reviews_per_target={cfg.reviews_per_target or 'all accounts'}")
    pending = store.list_schedule(only_pending=True)
    nxt = store.next_schedule_at()
    print(f"schedule: {len(pending)} pending"
          + (f", next {nxt.replace('T', ' ')[:16]}" if nxt else "")
          + f"  window {cfg.schedule.days}d x {cfg.schedule.per_day}/day")
    print(f"proxies:  {'on' if cfg.use_proxies else 'off'} ({cfg.proxy_file})")
    key = cfg.llm.resolved_key()
    print(f"llm: model={cfg.llm.model} key={'present' if key else 'MISSING'}")
    if not key:
        print(f"  set {cfg.llm.api_key_env} or llm.api_key in config.yaml")
    store.close()
    return 0


def cmd_reset_failed(args, cfg: Config) -> int:
    store = _store(cfg)
    n = store.clear_failed_jobs()
    for t in store.list_targets(only_pending=False):
        if t.status == "done":
            store.set_target_status(t.id, "pending")
    print(f"cleared {n} failed job(s); targets reopened")
    store.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gmrev", description="Google Maps review runner")
    p.add_argument("--config", default=None, help="path to config.yaml")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create db + directories").set_defaults(func=cmd_init)

    a = sub.add_parser("add-account", help="sign a profile in (credential or manual)")
    a.add_argument("label")
    a.add_argument("--email", default=None)
    a.add_argument("--password", default=None)
    a.add_argument("--manual", action="store_true", help="hand the login to a human")
    a.add_argument("--fresh", action="store_true",
                   help="clear auth cookies, keep history (default reset)")
    a.add_argument("--wipe", action="store_true",
                   help="delete the whole profile (blank profile = captcha risk)")
    a.set_defaults(func=cmd_add_account)

    la = sub.add_parser("login-all", help="sign every row of accounts.csv in")
    la.add_argument("--csv", default="accounts.csv")
    la.add_argument("--strict", action="store_true",
                    help="do not hand challenges to a human, fail instead")
    la.set_defaults(func=cmd_login_all)

    so = sub.add_parser("solve", help="open profiles headed and wait out a captcha")
    so.add_argument("label", nargs="*", help="account labels (default: all)")
    so.add_argument("--minutes", type=int, default=10)
    so.add_argument("--all", action="store_true")
    so.set_defaults(func=cmd_solve)

    lr = sub.add_parser("login-run", aliases=["handoff"],
                        help="sign in by hand once, then post automatically in the "
                             "same window")
    lr.add_argument("label", nargs="*",
                    help="account label(s); the profile is created if it is new")
    lr.add_argument("--url", default=None,
                    help="place URL (default: next pending target)")
    lr.add_argument("--target", type=int, default=None,
                    help="queue target id instead of a URL — no quoting, no paste risk")
    lr.add_argument("--rating", type=int, default=4, choices=[1, 2, 3, 4, 5])
    lr.add_argument("--comment", default="",
                    help='template fallback, spin: "{great|solid}"')
    lr.add_argument("--name", default=None)
    lr.add_argument("--minutes", type=float, default=None,
                    help="how long to wait for the manual sign-in (default: config)")
    lr.add_argument("--no-post", action="store_true",
                    help="only capture the session, post nothing")
    lr.add_argument("--skip-live", action="store_true",
                    help="skip labels already marked active (resume a batch)")
    lr.add_argument("--from-csv", default=None,
                    help="take labels from accounts.csv when none are given")
    lr.add_argument("--spacing", type=int, default=45,
                    help="seconds between windows in a batch (default: 45)")
    lr.add_argument("--allow-direct", action="store_true",
                    help="open the window on the host IP even without a proxy row")
    lr.set_defaults(func=cmd_login_run)

    wa = sub.add_parser("warm", help="browse normally so Google stops asking for a captcha")
    wa.add_argument("label", nargs="*", help="account labels (default: all)")
    wa.add_argument("--minutes", type=float, default=8.0)
    wa.add_argument("--headless", action="store_true")
    wa.set_defaults(func=cmd_warm)

    ca = sub.add_parser("captcha", help="solver status, or solve one page now")
    ca.add_argument("--check", action="store_true", help="report solver state")
    ca.add_argument("--label", default=None, help="profile to drive")
    ca.add_argument("--url", default=None, help="page holding the captcha")
    ca.set_defaults(func=cmd_captcha)

    bo = sub.add_parser("bootstrap",
                        help="warm + sign in + verify a batch, spaced out")
    bo.add_argument("--csv", default="accounts.csv")
    bo.add_argument("--minutes", type=float, default=None,
                    help="warm-up per account (default: config)")
    bo.add_argument("--spacing", type=int, default=None,
                    help="seconds between sign-ins (default: config)")
    bo.add_argument("--limit", type=int, default=None)
    bo.add_argument("--rewarm", action="store_true")
    bo.add_argument("--headless", action="store_true")
    bo.add_argument("--dry-run", action="store_true", help="print the schedule")
    bo.set_defaults(func=cmd_bootstrap)

    idp = sub.add_parser("identity", help="show each profile's pinned fingerprint")
    idp.add_argument("label", nargs="*")
    idp.add_argument("--repin", action="store_true",
                     help="mint a new identity (only for a profile with no history)")
    idp.set_defaults(func=cmd_identity)

    pr = sub.add_parser("preflight",
                        help="is every account row ready (row + profile + proxy + live)?")
    pr.add_argument("--csv", default="accounts.csv")
    pr.set_defaults(func=cmd_preflight)

    px = sub.add_parser("proxy",
                        help="show each profile's sticky proxy, with an egress test")
    px.add_argument("--test", action="store_true",
                    help="make a real request through every row and print the exit IP")
    px.set_defaults(func=cmd_proxy)

    ul = sub.add_parser("unlock", help="free a profile held open by a dead run")
    ul.add_argument("label", nargs="*")
    ul.set_defaults(func=cmd_unlock)

    v = sub.add_parser("verify", help="check stored sessions")
    v.add_argument("--account", type=int, action="append")
    v.add_argument("--all", action="store_true")
    v.set_defaults(func=cmd_verify)

    la = sub.add_parser("list-accounts")
    la.add_argument("--all", action="store_true")
    la.set_defaults(func=cmd_list_accounts)

    t = sub.add_parser("add-target", help="queue a place; comment optional when comment_source: llm")
    t.add_argument("url")
    t.add_argument("--comment", default="", help='template/fallback, spin: "{great|solid}"')
    t.add_argument("--rating", type=int, default=4, choices=[1, 2, 3, 4, 5])
    t.add_argument("--name", default=None)
    t.set_defaults(func=cmd_add_target)

    it = sub.add_parser("import-targets", help="CSV: url,name,rating,comment")
    it.add_argument("csv")
    it.set_defaults(func=cmd_import_targets)

    lt = sub.add_parser("list-targets")
    lt.add_argument("--all", action="store_true")
    lt.set_defaults(func=cmd_list_targets)

    pl = sub.add_parser("plan", help="show the account->target rotation without running it")
    pl.add_argument("--limit", type=int, default=None)
    pl.set_defaults(func=cmd_plan)

    sc = sub.add_parser("schedule",
                        help="spread the rotation over random days/times; run --due posts it")
    sc.add_argument("--days", type=int, default=None, help="window to fill (default: config)")
    sc.add_argument("--per-day", type=int, default=None,
                    help="reviews per day at most (default: config)")
    sc.add_argument("--seed", type=int, default=None, help="reproduce a layout")
    sc.add_argument("--account", type=int, action="append",
                    help="limit to account id(s)")
    sc.add_argument("--list", action="store_true", help="print the queue")
    sc.add_argument("--clear", action="store_true", help="delete pending rows")
    sc.add_argument("--all", action="store_true", help="with --clear: delete posted rows too")
    sc.add_argument("--reset", action="store_true",
                    help="reopen failed/skipped rows for another attempt")
    sc.set_defaults(func=cmd_schedule)

    w = sub.add_parser("watch", help="unattended loop: post what is due, sleep, repeat")
    w.add_argument("--interval", type=int, default=300, help="seconds between sweeps")
    w.add_argument("--once", action="store_true", help="single sweep then exit")
    w.add_argument("--headless", action="store_true")
    w.add_argument("--headed", action="store_true")
    w.add_argument("--accounts-csv", default="accounts.csv")
    w.add_argument("--no-relogin", action="store_true")
    w.set_defaults(func=cmd_watch)

    dc = sub.add_parser("discover", help="read-only Maps sweep for candidate places")
    dc.add_argument("query", help='e.g. "coffee shop near me"')
    dc.add_argument("--account", type=int, default=None)
    dc.add_argument("--scrolls", type=int, default=4)
    dc.add_argument("--limit", type=int, default=15)
    dc.add_argument("--headed", action="store_true")
    dc.set_defaults(func=cmd_discover)

    g = sub.add_parser("gen", help="preview generated review bodies")
    g.add_argument("--target", type=int, default=None)
    g.add_argument("--name", default=None, help="business name when not using --target")
    g.add_argument("--rating", type=int, default=5, choices=[1, 2, 3, 4, 5])
    g.add_argument("-n", type=int, default=3)
    g.set_defaults(func=cmd_gen)

    r = sub.add_parser("run")
    r.add_argument("--account", type=int, action="append", help="limit to account id(s)")
    r.add_argument("--limit", type=int, default=None)
    r.add_argument("--headless", action="store_true")
    r.add_argument("--headed", action="store_true")
    r.add_argument("--keep-open", action="store_true", help="hold every profile open (fast, RAM heavy)")
    r.add_argument("--close-profiles", action="store_true", help="open/close per review (default)")
    r.add_argument("--dry-run", action="store_true", help="print the rotation, post nothing")
    r.add_argument("--accounts-csv", default="accounts.csv",
                   help="credentials used for automatic re-login")
    r.add_argument("--no-relogin", action="store_true", help="never re-authenticate mid-run")
    r.add_argument("--due", action="store_true",
                   help="post only what the schedule says is due right now")
    r.set_defaults(func=cmd_run)

    sub.add_parser("status").set_defaults(func=cmd_status)
    sub.add_parser("reset-failed").set_defaults(func=cmd_reset_failed)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = Config.load(args.config)
    return args.func(args, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
