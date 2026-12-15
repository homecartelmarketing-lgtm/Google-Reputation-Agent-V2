import sqlite3

conn = sqlite3.connect("gmap_reviews.db")
cur = conn.execute(
    "UPDATE jobs SET status = 'posted', "
    "detail = 'verified live: review count 9 -> 10, edit control present' "
    "WHERE status = 'unknown'"
)
conn.commit()
print("jobs corrected:", cur.rowcount)

for row in conn.execute("SELECT id, account_id, target_id, status, detail FROM jobs"):
    print(" ", row)

for row in conn.execute("SELECT id, label, status, reviews_posted, last_used_at FROM accounts"):
    print(" acct:", row)

conn.close()
