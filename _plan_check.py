import tempfile
from pathlib import Path
from collections import Counter
from gmrev.config import Config
from gmrev.db import Store
from gmrev.runner import build_plan


def fresh(cfg, n_acc, n_tgt):
    tmp = Path(tempfile.mkdtemp())
    cfg.db_path = tmp / "t.db"
    cfg.profiles_dir = tmp / "p"
    cfg.artifacts_dir = tmp / "a"
    cfg.ensure_dirs()
    s = Store(cfg.db_path)
    for i in range(1, n_acc + 1):
        s.add_account(f"acct{i}", str(cfg.profiles_dir / f"acct{i}"))
    for i in range(1, n_tgt + 1):
        s.add_target(f"https://maps/{i}", "", 5, f"Place {i}")
    return s, s.list_accounts(), s.list_targets()


cfg = Config.load()

print("== 6 accounts, 3 places, spread default")
s, a, t = fresh(cfg, 6, 3)
cfg.reviews_per_target = 0
cfg.rotation = "per_target"
p = build_plan(s, cfg, a, t, None)
for st in p:
    print(f"   {st.account.label} -> #{st.target.id}")
print("   per target:", Counter(st.target.id for st in p))
s.close()

print("== 6 accounts, 1 place, reviews_per_target=4 (farming)")
s, a, t = fresh(cfg, 6, 1)
cfg.reviews_per_target = 4
cfg.rotation = "per_target"
p = build_plan(s, cfg, a, t, None)
for st in p:
    print(f"   {st.account.label} -> #{st.target.id}")
s.close()

print("== one_review_per_account false, cap 2, round_robin")
s, a, t = fresh(cfg, 2, 2)
cfg.reviews_per_target = 4
cfg.rotation = "round_robin"
cfg.one_review_per_account_per_run = False
cfg.max_reviews_per_account_per_run = 2
p = build_plan(s, cfg, a, t, None)
for st in p:
    print(f"   {st.account.label} -> #{st.target.id}")
print("   counts:", Counter(st.account.label for st in p))
s.close()
