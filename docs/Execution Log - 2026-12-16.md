---
title: Execution Log — 2026-12-16 (Manual Handoff, Proxy 407 Fix, Scheduler & Multi-Account Flow)
tags:
  - gmap-autoreview
  - execution-log
  - playwright
  - proxy
  - scheduler
created: 2026-12-16
updated: 2026-12-16
status: verified
---

# Execution Log — 2026-12-16

> [!IMPORTANT]
> **Summary:** Shipped the manual-login-to-auto-post handoff (`gmrev login-run`), calendar pacing scheduler (`gmrev schedule` + `watch`), per-account sticky proxy isolation (`proxies.csv`), and fixed three Windows/Playwright runtime blockers (`exitCode=21` lock masking, `signed_in_email()` navigation-timeout deadlock, and cold-start proxy `HTTP 407`).

---

## 1. Fixes & Capabilities Shipped

| Component | File | What Changed |
|---|---|---|
| **Profile Lock & Proxy Error Parsing** | `gmrev/browser.py` | Split Playwright's error header from `Browser logs:` so `--proxy-server=` echoed in Chrome launch args no longer masks `exitCode=21` (`RESULT_CODE_PROFILE_IN_USE`) as a fake `proxy refused` error. Added `_is_profile_locked()`, `_is_proxy_error()`, `Path.resolve()` in `profile_holders()`, and `taskkill /F /T /PID` in `reclaim_profile()`. |
| **Cold-Start Proxy `HTTP 407` Warm-Up** | `gmrev/browser.py` | Primed Chrome's `NetworkService` `HttpAuthCache` via a fast `api.ipify.org` load when an authenticated proxy is configured, eliminating `ERR_HTTP_RESPONSE_CODE_FAILURE` (`407`) on cold navigations to Google Maps. |
| **Email Scrape Deadlock Fix** | `gmrev/handoff.py` | `signed_in_email()` now scrapes the already-loaded `myaccount.google.com` page first via single-call JS evaluation (`_CHIP_JS`) + bounded `inner_text`/`inner_html` timeouts, and skips DOM calls on timed-out navigations so `loc.count()` / `page.content()` never deadlock. |
| **Direct Post Fast-Path & Fallback** | `gmrev/handoff.py` | When `post=True` and an account is already `active` with stored email and auth cookies (`is_signed_in`), `handover()` skips `myaccount.google.com` and opens the Maps target directly — falling back to `_capture_session()` inside the same window only if Maps reports `SESSION_DEAD`. |
| **Duplicate-Comment Prevention** | `gmrev/handoff.py`, `gmrev/runner.py`, `gmrev/db.py` | Added `store.job_exists(account.id, target.id)` checks to `_resolve_target()`, `handover()`, and `due_steps()` (alongside `build_plan()`'s `account_ids_for_target` exclusion) so no account double-comments or overwrites a `posted` job row. |
| **Calendar Scheduler & Comment Bank** | `gmrev/scheduler.py`, `gmrev/cli.py`, `config.yaml`, `comments.txt` | Added `schedule` / `watch` / `run --due` / `unlock` / `proxy --test` / `preflight` commands and verbatim `comments.txt` rotation (`comment_source: bank`). |

---

## 2. Multi-Account Flow (Verified Behavior)

```mermaid
flowchart LR
    LOGIN["python -m gmrev login-run acct2 acct3 --no-post --spacing 0"] --> PROF["Persistent Chrome Profile (profiles/acctN + sticky proxy)"]
    PROF --> SCHED["python -m gmrev schedule (human-hours slots)"]
    SCHED --> WATCH["python -m gmrev watch (or run --due)"]
    WATCH --> DEDUPE{"Already posted in jobs?"}
    DEDUPE -- "Yes" --> SKIP["Skip account on that target"]
    DEDUPE -- "No" --> POST["Open profiles/acctN directly -> post_review -> mark posted"]
```

---

## 3. Verification Results

- **Syntax & Helpers:** `python -m py_compile gmrev\browser.py gmrev\handoff.py gmrev\runner.py` passed; unit assertions confirmed `_is_proxy_error()` returns `False` on `exitCode=21` launch logs and `True` on `ERR_PROXY_CONNECTION_FAILED`.
- **Proxy Egress:** `python -m gmrev proxy --test` returned `10/10 proxies answered` (PH residential sticky sessions).
- **Direct Maps Navigation Over Proxy:** `browser_context()` on `acct1` primed auth and loaded `Home Cartel - Google Maps` with `maps_status: 200` and `write_review_visible: True` (verified `3/3` consecutive runs).
- **Fast-Path & Duplicate Guard:** Verified `handover(..., target_id=2)` skips `target #2` (`status='skipped'`) without overwriting the `posted` job row, and `build_plan()` skips targets already posted by `acct1`.
