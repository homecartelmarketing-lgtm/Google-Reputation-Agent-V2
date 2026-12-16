"""Config load + path resolution. Nothing else lives here."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Read KEY=VALUE pairs from .env into os.environ (no override).
    Keeps the API key out of config.yaml."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass
class LLMSettings:
    base_url: str = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    model: str = "qwen-flash"
    api_key_env: str = "DASHSCOPE_API_KEY"
    api_key: str | None = None
    temperature: float = 0.95
    top_p: float = 0.9
    max_tokens: int = 400
    timeout_s: int = 45
    retries: int = 2
    language: str = "en"
    min_words: int = 16
    max_words: int = 60
    avoid_duplicates: bool = True
    avoid_window: int = 40

    def resolved_key(self) -> str | None:
        return (self.api_key
                or os.environ.get(self.api_key_env)
                or os.environ.get("LLM_API_KEY"))


@dataclass
class CaptchaSettings:
    """Auto-solve settings. Off by default — the human-in-the-window path is
    free and works; a solver API is for unattended runs."""

    enabled: bool = False
    provider: str = "2captcha"          # 2captcha | capsolver | rucaptcha
    api_key_env: str = "CAPTCHA_API_KEY"
    api_key: str | None = None
    kind: str = "auto"                  # auto | recaptcha_v2 | recaptcha_v3 | hcaptcha
    timeout_s: int = 240                # total wall clock for one token
    poll_interval_s: int = 5
    max_attempts: int = 2               # per captcha encounter, then hand to human
    click_checkbox: bool = True         # free: real mouse click on the checkbox
    submit_url: str = "https://2captcha.com/in.php"
    result_url: str = "https://2captcha.com/res.php"
    base_url: str = "https://api.capsolver.com"

    def resolved_key(self) -> str | None:
        return (self.api_key
                or os.environ.get(self.api_key_env)
                or os.environ.get("CAPTCHA_API_KEY"))


@dataclass
class ScheduleSettings:
    """How a batch is spread over the calendar. Local wall-clock hours."""

    days: int = 14                 # window to fill
    per_day: int = 2               # reviews per day at most
    start_hour: float = 9.0        # first allowed hour of the day
    end_hour: float = 22.0         # last allowed hour of the day
    min_gap_minutes: float = 45.0  # never two reviews closer than this
    first_in_minutes: float = 90.0  # earliest slot, measured from now


@dataclass
class Config:
    db_path: Path
    profiles_dir: Path
    artifacts_dir: Path
    headless: bool = False
    browser_channel: str | None = "chrome"
    locale: str = "en-US"
    timezone_id: str = "Europe/London"

    rotation: str = "per_target"
    reviews_per_target: int = 0
    one_review_per_account_per_run: bool = True
    comment_source: str = "llm"
    comment_bank_path: Path = Path("comments.txt")
    default_rating: int = 4

    delay_between_accounts: tuple[float, float] = (20, 55)
    delay_between_reviews: tuple[float, float] = (25, 70)
    pre_submit_pause: tuple[float, float] = (2.5, 6.0)
    type_delay_ms: tuple[int, int] = (35, 95)
    type_chunk_pause: tuple[float, float] = (0, 0.35)
    max_reviews_per_account_per_run: int = 5
    account_cooldown_hours: int = 12
    nav_timeout_ms: int = 45000
    element_timeout_ms: int = 20000
    post_verify_timeout_ms: int = 25000
    login_wait_seconds: int = 300
    manual_login_minutes: float = 15.0
    screenshot_on_failure: bool = True

    use_proxies: bool = False
    proxy_file: str = "proxies.csv"

    # Onboarding pipeline: warm -> sign in -> verify, spaced out.
    bootstrap_warm_minutes: float = 10.0
    bootstrap_spacing_s: int = 420
    bootstrap_skip_live: bool = True

    captcha: CaptchaSettings = field(default_factory=CaptchaSettings)
    llm: LLMSettings = field(default_factory=LLMSettings)
    schedule: ScheduleSettings = field(default_factory=ScheduleSettings)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Config":
        cfg_path = Path(path) if path else ROOT / "config.yaml"
        _load_dotenv(ROOT / ".env")
        data: dict[str, Any] = {}
        if cfg_path.exists():
            data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

        base = Path(os.environ.get("GMREV_ROOT", ROOT))

        def resolve(key: str, default: str) -> Path:
            p = Path(str(data.get(key, default)))
            return p if p.is_absolute() else base / p

        def pair(key: str, default: tuple) -> tuple[float, float]:
            v = data.get(key, list(default))
            return (float(v[0]), float(v[1]))

        def ipair(key: str, default: tuple[int, int]) -> tuple[int, int]:
            v = data.get(key, list(default))
            return (int(v[0]), int(v[1]))

        llm_raw = data.get("llm") or {}
        llm = LLMSettings(
            base_url=str(os.environ.get("LLM_BASE_URL")
                         or llm_raw.get("base_url", LLMSettings.base_url)),
            model=str(os.environ.get("LLM_MODEL")
                      or llm_raw.get("model", LLMSettings.model)),
            api_key_env=str(llm_raw.get("api_key_env", LLMSettings.api_key_env)),
            api_key=os.environ.get("LLM_API_KEY") or llm_raw.get("api_key"),
            temperature=float(llm_raw.get("temperature", 0.95)),
            top_p=float(llm_raw.get("top_p", 0.9)),
            max_tokens=int(llm_raw.get("max_tokens", 400)),
            timeout_s=int(llm_raw.get("timeout_s", 45)),
            retries=int(llm_raw.get("retries", 2)),
            language=str(llm_raw.get("language", "en")),
            min_words=int(llm_raw.get("min_words", 16)),
            max_words=int(llm_raw.get("max_words", 60)),
            avoid_duplicates=bool(llm_raw.get("avoid_duplicates", True)),
            avoid_window=int(llm_raw.get("avoid_window", 40)),
        )

        sched_raw = data.get("schedule") or {}
        schedule = ScheduleSettings(
            days=int(sched_raw.get("days", 14)),
            per_day=int(sched_raw.get("per_day", 2)),
            start_hour=float(sched_raw.get("start_hour", 9.0)),
            end_hour=float(sched_raw.get("end_hour", 22.0)),
            min_gap_minutes=float(sched_raw.get("min_gap_minutes", 45.0)),
            first_in_minutes=float(sched_raw.get("first_in_minutes", 90.0)),
        )

        captcha_raw = data.get("captcha") or {}
        captcha = CaptchaSettings(
            enabled=bool(captcha_raw.get("enabled", False)),
            provider=str(captcha_raw.get("provider", "2captcha")),
            api_key_env=str(captcha_raw.get("api_key_env", "CAPTCHA_API_KEY")),
            api_key=os.environ.get("CAPTCHA_API_KEY") or captcha_raw.get("api_key"),
            kind=str(captcha_raw.get("kind", "auto")),
            timeout_s=int(captcha_raw.get("timeout_s", 240)),
            poll_interval_s=int(captcha_raw.get("poll_interval_s", 5)),
            max_attempts=int(captcha_raw.get("max_attempts", 2)),
            click_checkbox=bool(captcha_raw.get("click_checkbox", True)),
            submit_url=str(captcha_raw.get("submit_url", "https://2captcha.com/in.php")),
            result_url=str(captcha_raw.get("result_url", "https://2captcha.com/res.php")),
            base_url=str(captcha_raw.get("base_url", "https://api.capsolver.com")),
        )

        return cls(
            db_path=resolve("db_path", "gmap_reviews.db"),
            profiles_dir=resolve("profiles_dir", "profiles"),
            artifacts_dir=resolve("artifacts_dir", "artifacts"),
            headless=bool(data.get("headless", False)),
            browser_channel=data.get("browser_channel", "chrome") or None,
            locale=str(data.get("locale", "en-US")),
            timezone_id=str(data.get("timezone_id", "Europe/London")),
            rotation=str(data.get("rotation", "per_target")),
            reviews_per_target=int(data.get("reviews_per_target", 0)),
            one_review_per_account_per_run=bool(data.get("one_review_per_account_per_run", True)),
            comment_source=str(data.get("comment_source", "llm")).lower(),
            comment_bank_path=resolve("comment_bank_file", "comments.txt"),
            default_rating=int(data.get("default_rating", 4)),
            delay_between_accounts=pair("delay_between_accounts", (20, 55)),
            delay_between_reviews=pair("delay_between_reviews", (25, 70)),
            pre_submit_pause=pair("pre_submit_pause", (2.5, 6.0)),
            type_delay_ms=ipair("type_delay_ms", (35, 95)),
            type_chunk_pause=pair("type_chunk_pause", (0, 0.35)),
            max_reviews_per_account_per_run=int(data.get("max_reviews_per_account_per_run", 5)),
            account_cooldown_hours=int(data.get("account_cooldown_hours", 12)),
            nav_timeout_ms=int(data.get("nav_timeout_ms", 45000)),
            element_timeout_ms=int(data.get("element_timeout_ms", 20000)),
            post_verify_timeout_ms=int(data.get("post_verify_timeout_ms", 25000)),
            login_wait_seconds=int(data.get("login_wait_seconds", 300)),
            manual_login_minutes=float(data.get("manual_login_minutes", 15.0)),
            screenshot_on_failure=bool(data.get("screenshot_on_failure", True)),
            use_proxies=bool(data.get("use_proxies", False)),
            proxy_file=str(data.get("proxy_file", "proxies.csv")),
            bootstrap_warm_minutes=float(data.get("bootstrap_warm_minutes", 10.0)),
            bootstrap_spacing_s=int(data.get("bootstrap_spacing_s", 420)),
            bootstrap_skip_live=bool(data.get("bootstrap_skip_live", True)),
            captcha=captcha,
            llm=llm,
            schedule=schedule,
            raw=data,
        )

    def ensure_dirs(self) -> None:
        self.profiles_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
