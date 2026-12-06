#!/usr/bin/env python3
"""Run the portal against a throwaway, pre-seeded database, signed in, for looking at pages.

Why this exists: the elite mentions page is now partly a browser behaviour — forms that post
with fetch and swap a subtree instead of reloading (FU309). The test suite can pin the markup
those swaps depend on, but it cannot tell you the script runs, and a silent JavaScript error
looks exactly like a passing test suite. This gets a real page into a real browser in one
command, without touching the project's own database.

    DB is a temp file, re-seeded on every start. Nothing here can write to strategy_bot.db.
    The session is signed in as the seeded client, in admin view, so every control is visible.

    python3 tools/elite_preview.py          # http://localhost:5055/portal/elite
    PORT=5056 python3 tools/elite_preview.py

Not imported by the app and not part of any deploy.
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DB = os.environ.setdefault("DB_PATH", os.path.join(tempfile.gettempdir(),
                                                   "elite_preview.db"))
os.environ.setdefault("SKIP_BG", "1")          # no scheduler threads in a preview
for stale in (DB, DB + "-wal", DB + "-shm"):
    if os.path.exists(stale):
        os.remove(stale)


def seed():
    """A brand with enough shape to see every state at once: an active target with mentions,
    an active fan-out, an inactive fan-out, an inactive target, and a second brand with
    nothing (which the landing page should leave out for a client)."""
    from db import Database
    d = Database(DB)
    d.connect()
    d.initialize()
    sub = d.ensure_live_subreddit("clinicalsoftware")
    koru = d.add_brand(sub["id"], "Koru", context="clinical UX agency")
    d.add_brand(sub["id"], "Aster Health", context="nothing maintained yet")
    cid = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('Koru Health', 'preview')"
    ).lastrowid
    for b in d.conn.execute("SELECT id FROM brands").fetchall():
        d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)",
                       (cid, b["id"]))
    d.conn.commit()

    t1 = d.elite_add_prompt(koru, "best UX agency for clinical software")
    c1 = d.elite_add_prompt(koru, "clinical UX vs enterprise UX", parent_id=t1)
    c2 = d.elite_add_prompt(koru, "EHR-adjacent SaaS design partners", parent_id=t1)
    t2 = d.elite_add_prompt(koru, "healthcare product design consultancies 2026")
    d.elite_add_mention(t1, "post", "https://www.reddit.com/r/UXDesign/comments/1abcd/which_agencies_understand_clinical_software/",
                        label="r/UXDesign — vetting thread", published_at="2026-11-04",
                        upvotes="1,204")
    d.elite_add_mention(t1, "comment", "https://www.reddit.com/r/healthIT/comments/1xyz/comment/kq12abc/",
                        published_at="2026-09-22", upvotes=84)
    d.elite_add_mention(c1, "comment", "https://www.reddit.com/r/UXResearch/comments/1def/comment/lm45xyz/",
                        label="nurse workflow reply", published_at="2026-10-08", upvotes=12)
    d.elite_add_mention(c2, "post", "https://www.reddit.com/r/SaaS/comments/1ghi/design_partner_for_ehr_adjacent_product/",
                        published_at="2026-08-15", month="2026-12", upvotes=0)
    d.elite_add_mention(t2, "comment", "https://www.reddit.com/r/startups/comments/1jkl/comment/mn67opq/",
                        published_at="2026-05-02", upvotes=7)
    d.elite_set_active(c2, False)
    d.elite_set_active(t2, False)
    d.close()
    return cid


def main():
    cid = seed()
    import app as A
    from flask import session

    @A.app.before_request
    def _preview_session():                     # preview only — never shipped in app.py
        session["client_id"] = cid
        session["user_email"] = "preview@example.com"
        session.setdefault("as_client_id", cid)

    A.app.secret_key = A.app.secret_key or "elite-preview"
    port = int(os.environ.get("PORT", 5055))
    print(f"\nelite preview: http://localhost:{port}/portal/elite?as={cid}")
    print(f"  database: {DB} (temporary, reseeded on every start)")
    A.app.run(port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
