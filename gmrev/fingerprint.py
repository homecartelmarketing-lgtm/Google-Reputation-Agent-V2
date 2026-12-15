"""One pinned identity per profile.

The single loudest tell in a multi-account setup is not the accounts — it's a
profile whose fingerprint changes between launches. Playwright's default
`user_agent` is randomised per call, which means a browser that was "Chrome 131
on Windows, 1536x864" yesterday is "Chrome 129 on Windows, 1920x1080" today.
Google sees one browser changing hardware overnight and refuses the session.

So the identity is generated once per profile directory, written to
`gmrev-id.json`, and read back on every launch forever. Deterministic seeding
also means a profile keeps its identity even if the file is lost, so a wiped
JSON can't silently rotate the fingerprint.

Everything inside one fingerprint has to agree with everything else: a Windows
UA gets `Win32` platform, Windows-valued `hardwareConcurrency`, and an ANGLE /
Direct3D WebGL renderer. A mismatched pair is worse than no spoofing at all.
"""
from __future__ import annotations

import hashlib
import json
import random
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

FP_FILE = "gmrev-id.json"

# Coherent bundles: Windows UA always pairs with an ANGLE/Direct3D renderer.
# The Chrome major is not invented — it's read from the browser that will
# actually run (see `host_chrome_major`), because a UA claiming 131 while the
# binary is 159 is a worse tell than no UA override at all.
BUNDLES = [
    {
        "webgl_vendor": "Google Inc. (NVIDIA)",
        "webgl_renderer": ("ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER "
                           "(0x000021C4) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    },
    {
        "webgl_vendor": "Google Inc. (Intel)",
        "webgl_renderer": ("ANGLE (Intel, Intel(R) UHD Graphics 630 "
                           "(0x00003E92) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    },
    {
        "webgl_vendor": "Google Inc. (AMD)",
        "webgl_renderer": ("ANGLE (AMD, AMD Radeon RX 580 Series "
                           "(0x000067DF) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    },
    {
        "webgl_vendor": "Google Inc. (NVIDIA)",
        "webgl_renderer": ("ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 "
                           "(0x00002504) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    },
    {
        "webgl_vendor": "Google Inc. (Intel)",
        "webgl_renderer": ("ANGLE (Intel, Intel(R) Iris(R) Xe Graphics "
                           "(0x00009A49) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    },
    {
        "webgl_vendor": "Google Inc. (AMD)",
        "webgl_renderer": ("ANGLE (AMD, AMD Radeon(TM) Graphics "
                           "(0x00001638) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    },
]

WIDTHS = [1280, 1366, 1440, 1536, 1600, 1680, 1920]
# Real window sizes, not independent width/height draws — a 1366x1080 viewport
# does not exist on any display.
PAIRS = [
    (1280, 720), (1280, 800), (1366, 768), (1440, 810), (1440, 900),
    (1536, 864), (1600, 900), (1680, 1050), (1920, 1080),
]
CORES = [4, 6, 8, 12, 16]
MEMORY = [4, 8, 16]

DEFAULT_CHROME_MAJOR = "159"

# `timezone_id: auto` in config resolves here. Kept as a list so a future
# proxy-per-region setup only needs this table extended.
AUTO_TIMEZONES = ["Asia/Manila"]
AUTO_LOCALES = ["en-US"]


@dataclass
class Fingerprint:
    label: str
    user_agent: str
    viewport: dict
    platform: str
    timezone_id: str
    locale: str
    hardware_concurrency: int
    device_memory: int
    webgl_vendor: str
    webgl_renderer: str
    chrome_major: str = ""
    created_at: str = field(default="")

    def as_dict(self) -> dict:
        return asdict(self)

    def summary(self) -> str:
        return (f"{self.platform} · {self.viewport['width']}x{self.viewport['height']}"
                f" · {self.hardware_concurrency}c/{self.device_memory}GB"
                f" · {self.timezone_id} · chrome {self.chrome_major or '?'}")


def host_chrome_major() -> str:
    """Major version of the browser that will actually launch.

    Read from the registry first (exact), then from the versioned directory
    under Program Files, then fall back to a constant. This has to track the
    real install: Chrome auto-updates, and a pinned UA that drifts behind it
    contradicts the client hints the browser sends on every request.
    """
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Google\Chrome\BLBeacon") as key:
            version, _ = winreg.QueryValueEx(key, "version")
            major = str(version).split(".")[0]
            if major.isdigit():
                return major
    except (ImportError, OSError):
        pass

    for base in (r"C:\Program Files\Google\Chrome\Application",
                 r"C:\Program Files (x86)\Google\Chrome\Application"):
        try:
            for path in Path(base).iterdir():
                head = path.name.split(".")[0]
                if path.is_dir() and head.isdigit() and len(head) >= 2:
                    return head
        except OSError:
            continue

    return DEFAULT_CHROME_MAJOR


def _seed(name: str) -> int:
    return int(hashlib.sha256(name.encode("utf-8")).hexdigest()[:12], 16)


def generate(label: str, timezone_id: str, locale: str) -> Fingerprint:
    """Deterministic: the same profile label always yields the same identity.

    Entropy is spread across GPU, viewport, cores and memory rather than a tiny
    bundle table, so a twenty-account batch doesn't collide onto two identities
    (a four-bundle table collides about a third of the time at that size).
    """
    rng = random.Random(_seed(label))
    bundle = rng.choice(BUNDLES)
    major = host_chrome_major()
    tz = timezone_id if timezone_id and timezone_id != "auto" else rng.choice(AUTO_TIMEZONES)
    loc = locale if locale and locale != "auto" else rng.choice(AUTO_LOCALES)
    w, h = rng.choice(PAIRS)

    return Fingerprint(
        label=label,
        user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    f"Chrome/{major}.0.0.0 Safari/537.36"),
        viewport={"width": w, "height": h},
        platform="Win32",
        timezone_id=tz,
        locale=loc,
        hardware_concurrency=int(rng.choice(CORES)),
        device_memory=int(rng.choice(MEMORY)),
        webgl_vendor=bundle["webgl_vendor"],
        webgl_renderer=bundle["webgl_renderer"],
        chrome_major=major,
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


def load_or_create(profile_dir: Path, label: str, timezone_id: str = "auto",
                   locale: str = "auto") -> Fingerprint:
    """Read the pinned identity, or mint one on first launch.

    Chrome updates, so the UA is re-derived from the host when the stored major
    no longer matches. Everything else — GPU, viewport, cores, memory — stays
    frozen for the life of the profile.
    """
    profile_dir = Path(profile_dir)
    path = profile_dir / FP_FILE

    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            fp = Fingerprint(**data)
            return _sync_ua(fp, path)
        except (json.JSONDecodeError, TypeError):
            pass  # corrupt file -> fall through and rewrite from the seed

    fp = generate(label, timezone_id, locale)
    profile_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fp.as_dict(), indent=2), encoding="utf-8")
    return fp


def _sync_ua(fp: Fingerprint, path: Path) -> Fingerprint:
    major = host_chrome_major()
    if fp.chrome_major == major:
        return fp
    fp.user_agent = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) "
                     f"Chrome/{major}.0.0.0 Safari/537.36")
    fp.chrome_major = major
    try:
        path.write_text(json.dumps(fp.as_dict(), indent=2), encoding="utf-8")
    except OSError:
        pass
    return fp


def reset(profile_dir: Path, label: str, timezone_id: str = "auto",
          locale: str = "auto") -> Fingerprint:
    """Mint a different identity — only for a profile whose history is gone."""
    path = Path(profile_dir) / FP_FILE
    path.unlink(missing_ok=True)
    fp = generate(label + "-" + datetime.now(timezone.utc).isoformat(), timezone_id, locale)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fp.as_dict(), indent=2), encoding="utf-8")
    return fp


def init_script(fp: Fingerprint) -> str:
    """Per-profile overrides, layered on top of the shared stealth script."""
    return f"""
(() => {{
  const vendor = {json.dumps(fp.webgl_vendor)};
  const renderer = {json.dumps(fp.webgl_renderer)};

  Object.defineProperty(navigator, 'platform', {{
    get: () => {json.dumps(fp.platform)}
  }});
  Object.defineProperty(navigator, 'hardwareConcurrency', {{
    get: () => {fp.hardware_concurrency}
  }});
  Object.defineProperty(navigator, 'deviceMemory', {{
    get: () => {fp.device_memory}
  }});

  for (const proto of [WebGLRenderingContext.prototype,
                       window.WebGL2RenderingContext
                         ? WebGL2RenderingContext.prototype : null]) {{
    if (!proto || !proto.getParameter) continue;
    const orig = proto.getParameter;
    proto.getParameter = function (p) {{
      if (p === 37445) return vendor;
      if (p === 37446) return renderer;
      return orig.call(this, p);
    }};
  }}
}})();
"""
