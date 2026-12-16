"""Per-account proxy resolution.

One IP carrying twenty Google sign-ins is the fastest way to get all twenty
accounts reviewed as a cluster. Google's risk engine links accounts by
sign-in IP, so accounts that never share an IP never appear to know each other.

`proxies.csv` — one row per account, sticky:

    label,server,username,password
    acct1,http://gate.provider.com:8000,user1,pass1
    acct2,http://gate.provider.com:8000,user2,pass2

`server` takes a full scheme (`http://`, `https://`, `socks5://`). Playwright
resolves it; no parsing here.

The lookup key is the profile directory name, which is the account label
sanitised the same way `accounts.profile_path` does it — so every code path that
opens a browser gets the right proxy for free, with no plumbing through the
call stack.

A label with no row simply runs direct. That is deliberate: an account without
a proxy still works, it just shares the host IP.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from .config import ROOT, Config


@dataclass
class ProxyRow:
    label: str
    server: str
    username: str = ""
    password: str = ""

    def as_playwright(self) -> dict:
        out = {"server": self.server}
        if self.username:
            out["username"] = self.username
        if self.password:
            out["password"] = self.password
        return out


_cache: dict[tuple[str, float], dict[str, ProxyRow]] = {}


def load_proxies(path: Path) -> dict[str, ProxyRow]:
    path = Path(path)
    if not path.is_absolute():
        path = ROOT / path
    if not path.exists():
        return {}

    mtime = path.stat().st_mtime
    key = (str(path), mtime)
    if key in _cache:
        return _cache[key]

    rows: dict[str, ProxyRow] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            label = (raw.get("label") or "").strip()
            server = (raw.get("server") or "").strip()
            # Example rows are commented with a leading '#', which CSV readers
            # hand back as part of the label. Skip those.
            if not label or label.startswith("#") or not server:
                continue
            rows[label.lower()] = ProxyRow(
                label=label,
                server=server,
                username=(raw.get("username") or "").strip(),
                password=(raw.get("password") or "").strip(),
            )
    _cache[key] = rows
    return rows


def proxy_for(cfg: Config, profile_name: str) -> dict | None:
    """Playwright proxy dict for a profile directory name, or None."""
    if not cfg.use_proxies:
        return None
    rows = load_proxies(Path(cfg.proxy_file))
    if not rows:
        return None
    row = rows.get(profile_name.lower())
    return row.as_playwright() if row else None


def describe_proxy(cfg: Config, profile_name: str) -> str:
    """One line naming the exit this profile will leave by.

    Printed before a window opens, because "is the proxy on?" must never be a
    guess. A typo in the label silently runs direct, and a direct sign-in welds
    the account to the host IP — that is a leak worth seeing out loud.
    """
    if not cfg.use_proxies:
        return "proxy: OFF (use_proxies: false) — host IP"

    rows = load_proxies(Path(cfg.proxy_file))
    if not rows:
        return f"proxy: use_proxies is on but {cfg.proxy_file} is empty — host IP"

    row = rows.get(profile_name.lower())
    if not row:
        return (f"proxy: NO ROW for '{profile_name}' in {cfg.proxy_file} — "
                f"host IP (add a row or fix the label)")
    tag = (row.password.rsplit("_session-", 1)[-1]
           if "_session-" in row.password else "-")
    host = row.server.split("://", 1)[-1]
    return f"proxy: {host}  session={tag}"
