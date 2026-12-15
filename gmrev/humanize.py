"""Timing, typing cadence, and comment spin syntax."""
from __future__ import annotations

import random
import re
import time

from playwright.sync_api import Locator


def pause(bounds: tuple[float, float]) -> None:
    time.sleep(random.uniform(*bounds))


def jitter_ms(bounds: tuple[int, int]) -> int:
    return random.randint(bounds[0], bounds[1])


def human_click(locator: Locator, settle: tuple[float, float] = (0.4, 1.6)) -> None:
    """Hover, small pause, click. Playwright already dispatches real input
    events; this only removes the zero-latency tell."""
    locator.scroll_into_view_if_needed()
    time.sleep(random.uniform(0.15, 0.5))
    locator.hover()
    time.sleep(random.uniform(0.1, 0.45))
    locator.click()
    time.sleep(random.uniform(*settle))


def human_type(locator: Locator, text: str,
               char_delay: tuple[int, int],
               chunk_pause: tuple[float, float]) -> None:
    """Type in chunks with a varying per-char delay, so the keystroke
    interval distribution isn't a constant."""
    locator.click()
    time.sleep(random.uniform(0.2, 0.6))
    i = 0
    while i < len(text):
        chunk = random.randint(6, 24)
        piece = text[i:i + chunk]
        locator.press_sequentially(piece, delay=jitter_ms(char_delay))
        i += chunk
        if i < len(text):
            time.sleep(random.uniform(*chunk_pause))


SPIN_RE = re.compile(r"\{([^{}]*)\}")


def spin(text: str) -> str:
    """`{good|great|excellent}` picks one option per render."""
    return SPIN_RE.sub(lambda m: random.choice(m.group(1).split("|")), text)


def render_comment(template: str, place_name: str | None = None) -> str:
    out = spin(template)
    if place_name:
        out = out.replace("{place}", place_name)
    return out.strip()
