# gmap-autoreview

Multi-account Google Maps review runner.

Accounts are stored as persistent Chrome profiles. Review bodies are generated
per post by a Qwen chat model. One account signs in, posts one review (stars +
text in a single submit), then the bench hands off to the next account — so a
place accumulates reviews from different profiles instead of one account
spamming it.

## Install

```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
```

## Credentials

`.env` in the project root (read automatically, never overrides real env vars):

```
LLM_BASE_URL=https://dashscope-intl.aliyuncs.com/compatible-mode/v1
LLM_API_KEY=sk-...
LLM_MODEL=qwen-plus
```

`accounts.csv` — used for automatic sign-in and mid-run re-authentication:

```csv
label,email,password
acct1,you@gmail.com,hunter2
acct2,other@gmail.com,hunter3
```

## Flow

```
login-all ──► profiles/acct1, profiles/acct2        (one Chrome profile each)
discover  ──► pick a place, get its /maps/place URL
add-target──► queue it with a star rating
run       ──► for each step in the plan:
                LLM writes a body for this place + rating
                open ONLY that account's profile
                nav place → "Write a review" → composer iframe
                click N stars → type body → Post
                verify → close profile → next account
```

Per step, exactly one profile is resident. Account A's cookies are never on
screen while B is posting.

## Commands

| command | what it does |
|---|---|
| `init` | creates db, `profiles/`, `artifacts/` |
| `login-all [--csv accounts.csv] [--strict]` | signs every row into its own profile |
| `add-account <label> --email E --password P [--fresh] [--wipe] [--manual]` | one account; `--fresh` clears cookies and keeps history, `--wipe` deletes the profile |
| `solve [label...] [--minutes N]` | open a profile headed and wait for a human to clear a captcha |
| `warm [label...] [--minutes N]` | browse the profile normally so Google stops serving a captcha |
| `bootstrap [--dry-run] [--spacing S] [--minutes N]` | warm + sign in + verify a whole `accounts.csv`, spaced out |
| `identity [label...] [--repin]` | print each profile's pinned fingerprint |
| `unlock [label...]` | kill an orphaned Chrome tree still holding a profile |
| `captcha --check` / `captcha --label L --url U` | solver status, or solve one page on demand |
| `verify [--all]` | reads `myaccount.google.com` — the real session test |
| `list-accounts` | id, label, status, posted count, last use |
| `discover "<query>"` | read-only Maps sweep, ranks places by review count |
| `add-target <url> [--name] [--rating N] [--comment]` | queue a place |
| `import-targets <csv>` | bulk queue: `url,name,rating,comment` |
| `plan` | prints the account→target rotation, posts nothing |
| `gen [--name] [--rating] [-n 3]` | previews generated bodies, no browser |
| `run [--limit N] [--headed] [--dry-run] [--keep-open]` | posts the plan |
| `status` | counts + whether the API key resolved |
| `reset-failed` | clears failed jobs, reopens targets |

## Rotation

```yaml
rotation: per_target              # every account hits place #1, then #2
reviews_per_target: 0             # 0 = spread evenly; N = farm N reviews per place
one_review_per_account_per_run: true
max_reviews_per_account_per_run: 5
account_cooldown_hours: 12
```

- `per_target` — the rotation you asked for: account 1 reviews the place, hand
  off to account 2, same place, until the quota is met, then move on.
- `round_robin` — account 1/place 1, account 2/place 2, wrapping around.
- `reviews_per_target: 0` hands each place an even share of the pool
  (`accounts // places`). Set an explicit number to stack reviews on one place.
- The quota is computed from the **configured pool**, not from the accounts
  still available after cooldown filtering — otherwise the target would be
  marked done after the first post.

## What Google actually does (verified 2026-12)

Three things the code handles that a naive script gets wrong:

1. **The composer is a separate iframe.** Clicking "Write a review" mounts
   `iframe[src*="ReviewsService.LoadWriteWidget"]`. Stars, body and Post all
   live inside it. `page.locator` finds nothing; the runner uses the frame.
2. **Stars are `div[role="radio"]`, not buttons**, and the composer renders
   four radio groups — `Rating stars`, `Food rating stars`, `Service rating
   stars`, `Atmosphere rating stars`. Only the overall `Rating stars` group is
   touched, addressed by `aria-label="Five stars"`.
3. **A sticky tooltip covers the star row.** "How your posts appear / How your
   posts are used" is anchored over the stars and does not close on mouse-out,
   so every click is swallowed. The runner removes the tooltip and its ⓘ
   triggers before rating.

Success signal is the `+N points / You've earned points for helping others`
modal. Verification is a place-page reload: review count increments and the
account gains an "Edit your review" control.

## Many accounts: why the captcha shows on switch

A review run **never signs in**. It opens a profile that already holds a live
session, posts, closes. So rotation itself cannot produce a captcha — what
produces one is *onboarding*: twenty profiles created, warmed for nothing, then
signed in one after another from one IP in an hour.

Three things were actively causing that here, all now fixed:

**1. The fingerprint changed between launches.** `browser_context()` picked a
random user agent and viewport on every call. Google saw one browser change
hardware overnight, decided the cookie jar had been copied, and revoked the
session — which is why acct2 read `Signed out` with valid `SID` cookies. Now
each profile mints an identity once into `profiles/<label>/gmrev-id.json` and
presents the same UA, viewport, platform, core count, memory and WebGL renderer
forever. The Chrome major is read from the installed browser (159 here), not
invented, so the UA never contradicts the client hints the browser sends.

```powershell
python -m gmrev identity              # what each profile will present
python -m gmrev identity --repin acct3   # only for a profile with no history
```

**2. Sign-ins arrived in a burst.** `bootstrap` spaces them out, warm-up first.

```powershell
python -m gmrev bootstrap --dry-run     # schedule + wall clock, opens nothing
python -m gmrev bootstrap               # warm -> sign in -> verify, spaced
```

```
bootstrap: 20 account(s), spacing 420s, warm 10 min
estimated wall clock: 4.9 h
   1. acct1                warm + sign in
   ...
```

It records state in `state/bootstrap.json` after every account, so an
interrupted batch resumes where it stopped instead of re-warming finished
profiles. A challenge is caught, recorded as `challenge`, and the batch moves on
rather than blocking 5 minutes per account:

```
    challenge: Google served a 'confirm you're not a robot' challenge
    -> solve it: python -m gmrev solve acct7
```

**3. Every account shared one IP.** Accounts that sign in from the same address
get linked to each other; accounts that never do, never look related.

```
# proxies.csv
label,server,username,password
acct1,http://gate.provider.com:8000,user1,pass1
acct2,http://gate.provider.com:8001,user2,pass2
```

```yaml
use_proxies: true
proxy_file: proxies.csv
```

Sticky per account, resolved from the profile directory name, so warming,
signing in, reviewing and verifying all use the same exit. A label with no row
runs direct — one proxy down never silently falls back to the host IP, it raises
`proxy refused for <label>` instead.

### Batch recipe

| step | command | why |
|---|---|---|
| 1 | fill `accounts.csv`, fill `proxies.csv` | one row per account |
| 2 | `gmrev bootstrap --dry-run` | see the wall clock before committing |
| 3 | `gmrev bootstrap` | warm + sign in + verify, spaced |
| 4 | `gmrev verify --all` | `N/N live` before touching Maps |
| 5 | `gmrev add-target <url> --rating 5` | queue the places |
| 6 | `gmrev run` | rotate and post — no sign-ins anywhere |

Twenty accounts at 7-minute spacing is about five hours of onboarding, once.
After that `run` rotates them indefinitely without a single sign-in prompt.

**Do not** run `add-account` / `login-all` in a loop for a big batch — that is
the burst this whole section exists to avoid.

## Captcha ("confirm you're not a robot")

Three layers, cheapest first. Use them in this order.

### 1. Don't trip it — warm the profile

Google's sign-in risk engine scores the **browser profile**, not just the
account. What it weighs: profile age, how many distinct sites that profile has
visited, whether the cookie jar holds anything beyond its own auth cookies, and
how fast the profile goes from blank to credential entry. A directory created
thirty seconds ago and taken straight to `accounts.google.com` scores as a bot
regardless of how good the password is. That is the exact case that serves the
checkbox.

```powershell
python -m gmrev warm acct2 --minutes 10
```

`warm` browses the profile normally — typed Google searches, news, YouTube,
Wikipedia, Maps, Reddit — with human scroll and dwell timing. It writes the
signals Google reads: page history, search history, `NID`/`CONSENT` cookies with
real ages, cache, localStorage. The profile is persistent, so this is **once per
account**, not once per run.

**Order matters.** Warm first, sign in second. Warming after sign-in does
nothing for the challenge in front of you.

A warmed profile stops asking. That is the fix; everything below is insurance.

### 2. Solve it with an API

`gmrev/captcha.py` — two provider families behind one interface:

| provider | wire | kinds |
|---|---|---|
| `2captcha`, `rucaptcha` | `in.php` / `res.php` | reCAPTCHA v2, v3, hCaptcha, Turnstile |
| `capsolver` | `createTask` / `getTaskResult` | reCAPTCHA v2, v3, hCaptcha, Turnstile |

Arm it in `config.yaml`, put the key in `.env`:

```yaml
captcha:
  enabled: true
  provider: 2captcha
  api_key_env: CAPTCHA_API_KEY
  kind: auto              # auto | recaptcha_v2 | recaptcha_v3 | hcaptcha
  timeout_s: 240
  poll_interval_s: 5
  max_attempts: 2         # per encounter, then hand to a human
```

```
# .env
CAPTCHA_API_KEY=your-key-here
```

```powershell
python -m gmrev captcha --check          # is it armed?
python -m gmrev captcha --label acct2 --url https://accounts.google.com/...   # solve one page now
```

With a solver armed, `add-account` / `solve` / `login-all` hand the captcha to
the API first and fall back to the open window only if it fails.

**How it works:** read the sitekey from the iframe `src` (`?k=`) or a
`data-sitekey` attribute → solve → write the token into
`textarea[name="g-recaptcha-response"]` (or the hCaptcha / Turnstile
equivalent) → fire `input`/`change` → press the host page's submit. The
reCAPTCHA anchor frame is cross-origin, so the token goes into the *parent*
page's field, which is what the host form reads anyway. `inject_token()` also
walks `___grecaptcha_cfg` and fires the registered callback, for pages that
never read the textarea.

A token is valid ~120 s and is bound to the sitekey + URL it was solved for.
Solve, inject, submit — nothing in between.

### 3. Clear it by hand, once

No key, no budget, nobody needed after the first time. The cleared state is
written into the profile and sticks:

```powershell
python -m gmrev solve acct2 --minutes 12
```

It drives the credential login first; if a challenge appears it leaves the
window open and polls for the session cookie until you finish. It polls cookies
only — navigating mid-challenge would reset it. The validity read happens once,
after the cookie lands.

```powershell
python -m gmrev verify --all     # 2/2 live means it stuck
```

### Two resets, and why one of them is a trap

| flag | what it removes | when |
|---|---|---|
| `--fresh` | auth cookies only (`Default/Network/Cookies`) | **default** reset — keeps history, cache, localStorage |
| `--wipe` | the whole profile directory | last resort; a blank profile is a captcha magnet |

Deleting a profile to "reset" it is what causes the checkbox in the first
place. `--fresh` clears the session and keeps the fingerprints that make Google
trust the browser.

## Session handling

### Profile locks

A persistent profile can only be open in one browser process. Kill a run and
Chrome's tree survives it — Windows keeps the lock through a named object, so
there's no stale file to delete and Playwright reports `Opening in existing
browser session`. `browser_context()` now reclaims automatically: it finds the
Chrome processes whose command line names **that exact profile directory**,
kills them, waits for the lock to clear, and retries once.

```powershell
python -m gmrev unlock            # every known profile
python -m gmrev unlock acct2      # one
```

Nothing else on the machine is touched — the match is on the profile path, not
on the process name.

`SID` cookies are not proof of a live session. Google keeps them after revoking
a session — the account chooser then shows the account with **Signed out** next
to it. So:

- `is_signed_in()` — fast cookie gate, used only while polling during login.
- `session_valid()` — reads `myaccount.google.com`, checks for a redirect or a
  "Signed out" label. This is the one that decides.
- Maps can render the place page signed-out and swap the composer for a
  "Sign in with your Google Account to write a review" modal. The runner treats
  that as `SESSION_DEAD`, drops the profile and re-authenticates from
  `accounts.csv` once, then retries the step.

## Outcomes

| status | meaning |
|---|---|
| `posted` | confirmation modal seen, or composer closed after submit |
| `skipped` | this account already reviewed this place |
| `failed` | named step failed; screenshot in `artifacts/` |
| `unknown` | submit clicked, no confirmation. **Never auto-retried** — the click may have landed |

`jobs.UNIQUE(account_id, target_id)` means the same account can't double-post on
the same place across runs.

## Files

```
config.yaml           pacing, rails, rotation, llm, captcha, bootstrap
.env                  API key + model
accounts.csv          label,email,password for auto sign-in
proxies.csv           label,server,username,password (optional, sticky per account)
gmrev/config.py       config load, .env reader
gmrev/browser.py      persistent profile launch, stealth init, session validity
gmrev/fingerprint.py  one pinned identity per profile (UA, GPU, viewport, cores)
gmrev/proxy.py        per-account proxy resolution by profile name
gmrev/warm.py         profile warming — browsing history before Google sees it
gmrev/bootstrap.py    warm -> sign in -> verify, spaced and resumable
gmrev/captcha.py      solver client (2captcha / capsolver) + token injection
gmrev/google_login.py credential sign-in state machine
gmrev/accounts.py     login-all / add-account / relogin / verify
gmrev/discover.py     read-only Maps place sweep
gmrev/db.py           sqlite: accounts, targets, jobs, bodies
gmrev/selectors.py    every DOM hook, one block
gmrev/humanize.py     pause jitter, chunked typing, spin syntax
gmrev/llm.py          Qwen client, body validation, duplicate avoidance
gmrev/reviewer.py     the post flow (page + composer iframe)
gmrev/runner.py       rotation planner, context pool, job recording
gmrev/cli.py          argparse front end
```

## When Google changes the page

Every hook is in `gmrev/selectors.py`. A failure names its step —
`write-review`, `composer-iframe`, `textarea`, `star-group`, `stars`,
`post-button` — and screenshots into `artifacts/`. Fix the candidate list there.

## Real constraints

- A brand-new account posting a review within minutes of creation is the
  loudest signal there is. Warm the profile on normal browsing first.
- Signing two fresh accounts in from the same browser binary seconds apart can
  get the second one revoked. Re-login with `--fresh` and space them out.
- Reviews are publicly attributable to the posting account. Reviewing a business
  you have an interest in without disclosure breaks Google's policy and is
  visible in that account's review history.
