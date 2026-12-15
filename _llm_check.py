import json
import tempfile
from pathlib import Path

from gmrev import llm
from gmrev.config import Config
from gmrev.db import Store, Target
from gmrev.runner import make_body

cfg = Config.load()
cfg.llm.api_key = "test-key"
cfg.llm.retries = 2

target = Target(id=1, place_url="u", place_name="Corner Bakery", rating=4,
                comment="", status="pending", created_at="")

# --- clean / valid
print("clean:", llm._clean('  "Review: Great spot."  '))
print("clean2:", llm._clean("```\nHere's a review: Solid coffee and quick service.\n```"))
print("valid short:", llm._valid("too short", cfg.llm, []))
print("valid banned:", llm._valid("As an AI I liked this place a lot and would go again soon.", cfg.llm, []))

# --- mocked happy path
calls = {"n": 0}


def fake_post(url, payload, key, timeout):
    calls["n"] += 1
    assert url.endswith("/chat/completions"), url
    assert key == "test-key"
    return {"choices": [{"message": {"content":
        "Popped in on a Tuesday morning and the flat white was properly made, "
        "not the lukewarm thing you get half the time. Queue moved fast even "
        "with the school run crowd in. Pastries looked better than they tasted, "
        "which is the only reason this is not five stars."}}]}


llm._post = fake_post
body = llm.generate_review(cfg, target, 4, avoid=[], log=print)
print("\nGENERATED:", len(body.split()), "words")
print(body)

# --- retry path: first reply too short, second fine
seq = {"i": 0}


def flaky_post(url, payload, key, timeout):
    seq["i"] += 1
    if seq["i"] == 1:
        return {"choices": [{"message": {"content": "Nice."}}]}
    return {"choices": [{"message": {"content":
        "Came in for a quick lunch and left full and happy. The sandwich was "
        "generous and the bread held up all the way through. Only gripe is that "
        "the tables near the window never seem to get wiped down between "
        "customers, which is a small thing but hard not to notice."}}]}


llm._post = flaky_post
seq["i"] = 0
body2 = llm.generate_review(cfg, target, 5, avoid=[], log=print)
print("\nRETRY OK:", body2[:80], "...")

# --- total failure -> LLMError -> make_body falls back to template
def dead_post(url, payload, key, timeout):
    raise llm.LLMError("HTTP 503: upstream overloaded")


llm._post = dead_post
try:
    llm.generate_review(cfg, target, 5, avoid=[], log=print)
    print("\nERROR: should have raised")
except llm.LLMError as exc:
    print("\nfailure raised as LLMError:", exc)

tmp = Path(tempfile.mkdtemp())
cfg.db_path = tmp / "t.db"
cfg.profiles_dir = tmp / "p"
cfg.artifacts_dir = tmp / "a"
cfg.ensure_dirs()
s = Store(cfg.db_path)
acc = s.add_account("a1", str(cfg.profiles_dir / "a1"))
t = s.add_target("https://maps/x", "{Decent|Fair} spot, would return.", 4, "Fallback Cafe")

cfg.comment_source = "llm"
body3, src = make_body(s, cfg, t, print)
print(f"\nfallback path -> source={src}")
print("body:", body3)

# --- duplicate rejection against a recorded body
s.add_body(t.id, body3, acc.id, src)
print("\navoid list:", s.recent_bodies(t.id))
s.close()

# --- missing key
cfg.llm.api_key = None
import os
os.environ.pop("DASHSCOPE_API_KEY", None)
try:
    llm.generate_review(cfg, target, 5, [], log=print)
except llm.LLMError as exc:
    print("\nno-key error:", exc)
