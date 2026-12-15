"""Selector block. Google rotates this markup — when a step reports
"selector not found", fix it here and nowhere else.

Verified against Google Maps as of 2026-12: the review composer is NOT part of
the place page. Clicking "Write a review" mounts a child iframe
(`ReviewsService.LoadWriteWidget`). Everything inside it — stars, body, Post —
must be addressed through `page.frame_locator(COMPOSER_IFRAME)`.
"""
from __future__ import annotations

# Page-level: the place panel.
CONSENT = [
    'button:has-text("Accept all")',
    'button:has-text("I agree")',
    'button[aria-label*="Accept all" i]',
    'button:has-text("Reject all")',
    'form[action*="consent"] button',
]

WRITE_REVIEW = [
    'button[aria-label*="Write a review" i]',
    'button[data-item-id="action:write-review"]',
    'button:has-text("Write a review")',
    '[jsaction*="review"][role="button"]',
]

ALREADY_REVIEWED = [
    'button[aria-label*="Edit your review" i]',
    'button:has-text("Edit your review")',
    'span:has-text("You reviewed")',
]

# ------------------------------------------------------------------ composer

COMPOSER_IFRAME = 'iframe[src*="ReviewsService.LoadWriteWidget"]'

# The overall star group. The composer also renders "Food rating stars",
# "Service rating stars" and "Atmosphere rating stars" — those are optional
# sub-scores and are deliberately left alone.
STAR_GROUP = '[role="radiogroup"][aria-label="Rating stars"]'

STAR_WORDS = {1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five"}


def star_in_group(rating: int) -> str:
    r = max(1, min(5, rating))
    return f'[role="radio"][aria-label="{STAR_WORDS[r]} stars"]'


REVIEW_TEXTAREA = [
    'textarea[aria-label="Enter review"]',
    'textarea[placeholder*="Share details of your own experience" i]',
    'textarea',
]

POST_BUTTON = [
    'button:has-text("Post")',
    'button[jsname="LgbsSe"]:has-text("Post")',
]

# In-frame failure text (validation refused the submit).
COMPOSER_ERROR = [
    '[role="alert"]',
    'div[jsname="B34EJ"]',
]

# ------------------------------------------------------------------ outcomes

# Post-success signals. After a successful submit Google shows either a
# "+N points / You've earned points for helping others" celebration or a
# plain confirmation toast, then unmounts the composer iframe.
POSTED_TOAST = [
    'div:has-text("earned points for helping others")',
    'div:has-text("You\'ve earned points")',
    'span:has-text("See your reviews")',
    'span:has-text("Your review")',
    'div:has-text("Thanks for sharing")',
    'span:has-text("Your review has been posted")',
]

# Celebration modal dismiss, so a kept-open profile isn't blocked by it.
DONE_BUTTON = [
    'button:has-text("Done")',
    'button[jsname]:has-text("Done")',
]

# Maps can hold a revoked session and still render the place page signed-out.
# The composer then swaps for a sign-in modal instead of mounting an iframe.
SIGNIN_MODAL = [
    'div:has-text("Sign in with your Google Account to write a review")',
    'div:has-text("Sign in with your Google Account to continue")',
    'div[role="dialog"]:has-text("Sign In")',
]

SIGNIN_URL_HINT = "accounts.google.com"
