"""Comment generation against a Qwen chat-completions endpoint.

OpenAI-compatible wire shape (DashScope compatible-mode). Pure stdlib HTTP so
the only dependencies stay playwright + pyyaml.

Failure contract: raises LLMError. The runner catches it and falls back to the
target's stored template, so one bad API call never kills a run.
"""
from __future__ import annotations

import json
import random
import re
import socket
import urllib.error
import urllib.request

from .config import Config, LLMSettings
from .db import Target

SYSTEM_PROMPT = (
    "You write Google Maps reviews that read like a real customer wrote them.\n"
    "Rules:\n"
    "- Output ONLY the review body. No quotes, no labels, no preamble, no markdown.\n"
    "- First person, past tense, specific and concrete.\n"
    "- Vary sentence length. At most one exclamation mark, usually zero.\n"
    "- No emoji. No hashtags. No placeholders like [name] or {x}.\n"
    "- Never mention that you are an AI, a model, or that this was generated.\n"
    "- Never invent staff names, phone numbers, or prices.\n"
    "- Do not reuse wording from any example provided."
)

ANGLES = [
    "focus on the food or product quality",
    "focus on the service and how staff handled a busy moment",
    "focus on value for money",
    "focus on the atmosphere and the physical space",
    "focus on a small specific detail that stuck with you",
    "focus on the wait time and whether it was worth it",
    "focus on returning again in the future",
]

TONE_BY_RATING = {
    5: "clearly positive, enthusiastic but not gushing",
    4: "positive with one small honest caveat",
    3: "mixed, balanced, mentions both a good and a weak point",
    2: "disappointed, specific about what went wrong",
    1: "frustrated, specific about what went wrong, still civil",
}

BANNED_PATTERNS = re.compile(
    r"as an ai|as a language model|chatgpt|openai|\[|\]|\{|\}|<|>|lorem ipsum",
    re.IGNORECASE,
)


class LLMError(RuntimeError):
    pass


def _post(url: str, payload: dict, api_key: str, timeout_s: int) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:500]
        except Exception:  # noqa: BLE001
            pass
        raise LLMError(f"HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"network: {exc.reason}") from exc
    except (TimeoutError, socket.timeout) as exc:
        raise LLMError(f"timed out after {timeout_s}s") from exc
    except (ConnectionResetError, OSError) as exc:
        raise LLMError(f"socket: {exc.__class__.__name__}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise LLMError(f"bad json from endpoint: {exc}") from exc


def _build_messages(target: Target, rating: int, avoid: list[str],
                    settings: LLMSettings) -> list[dict]:
    angle = random.choice(ANGLES)
    tone = TONE_BY_RATING.get(max(1, min(5, rating)), "neutral and specific")
    name = target.place_name or "this business"

    lines = [
        f"Business: {name}",
        f"Star rating this customer gave: {rating} of 5",
        f"Tone: {tone}",
        f"Angle: {angle}",
        f"Language: {settings.language}",
        f"Length: between {settings.min_words} and {settings.max_words} words.",
        "Write one review body and nothing else.",
    ]
    if avoid and settings.avoid_duplicates:
        lines.append("")
        lines.append("Do NOT reuse these already-posted wordings, not even partially:")
        for prev in avoid[: settings.avoid_window]:
            lines.append(f"- {prev[:180]}")

    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _clean(text: str) -> str:
    out = text.strip()
    out = re.sub(r"^```[a-z]*\n?|```$", "", out, flags=re.IGNORECASE).strip()
    if len(out) >= 2 and out[0] in "\"'“”" and out[-1] in "\"'“”":
        out = out[1:-1].strip()
    out = re.sub(r"^(review|here'?s?( a)? review)\s*[:\-]\s*", "", out, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", out).strip()


def _valid(body: str, settings: LLMSettings, avoid: list[str]) -> str | None:
    if not body:
        return "empty"
    words = body.split()
    if len(words) < settings.min_words:
        return f"too short ({len(words)} words)"
    if len(words) > settings.max_words * 1.6:
        return f"too long ({len(words)} words)"
    if BANNED_PATTERNS.search(body):
        return "contains banned token"
    if not body[0].isupper() and settings.language.lower().startswith("en"):
        return "does not start with a capital"
    for prev in avoid:
        if body and body[:60].lower() == prev[:60].lower():
            return "duplicate opener"
    return None


def generate_review(cfg: Config, target: Target, rating: int,
                    avoid: list[str] | None = None, log=print) -> str:
    """One review body from the model. Raises LLMError if it can't land a
    valid body in `retries + 1` attempts."""
    settings = cfg.llm
    key = settings.resolved_key()
    if not key:
        raise LLMError(
            f"no API key — set the {settings.api_key_env} environment variable "
            f"or llm.api_key in config.yaml"
        )

    avoid = avoid or []
    url = settings.base_url.rstrip("/") + "/chat/completions"
    problems: list[str] = []
    last_transport: str | None = None

    for attempt in range(settings.retries + 1):
        payload = {
            "model": settings.model,
            "messages": _build_messages(target, rating, avoid, settings),
            "temperature": min(1.5, settings.temperature + attempt * 0.05),
            "top_p": settings.top_p,
            "max_tokens": settings.max_tokens,
            "stream": False,
        }
        try:
            data = _post(url, payload, key, settings.timeout_s)
        except LLMError as exc:
            last_transport = str(exc)
            # Auth and quota failures will not fix themselves on a retry.
            if any(tag in last_transport for tag in ("HTTP 401", "HTTP 403", "HTTP 429")):
                raise
            log(f"    llm transport ({attempt + 1}/{settings.retries + 1}): {last_transport}")
            continue

        try:
            raw = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected response shape: {str(data)[:300]}") from exc

        body = _clean(raw or "")
        problem = _valid(body, settings, avoid)
        if problem is None:
            if attempt > 0:
                log(f"    llm ok on attempt {attempt + 1}")
            return body

        problems.append(problem)
        log(f"    llm attempt {attempt + 1} rejected: {problem}")

    if last_transport and not problems:
        raise LLMError("transport failed on every attempt: " + last_transport)
    raise LLMError("no valid body after retries: " + "; ".join(problems))
