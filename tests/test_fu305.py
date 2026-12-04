"""FU305 — upvotes on an elite mention.

Asked for on the comment links; stored for posts too, because it is one column on one table
and a post with no score in a table that has a Upvotes column reads as missing data rather
than as a deliberate blank.

Entered by hand, like the URL and the dates: nothing on this page is fetched or refreshed,
and that separation is the point of the elite tables (see tests/test_fu303.py). The decision
worth defending with tests is the normaliser — a score kept as text cannot be totalled or
sorted, and nothing downstream would notice it had happened.
"""
import os
import re
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SKIP_BG", "1")


# ── the normaliser ─────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("given,want", [
    (42, 42),
    ("42", 42),
    ("  42 ", 42),
    ("1,204", 1204),            # pasted from Reddit's own display
    ("+17", 17),
    ("-3", -3),                 # a real score, and a real signal: keep it
    ("0", 0),
    ("", None),
    ("   ", None),
    (None, None),
])
def test_upvotes_are_normalised_to_an_integer(given, want):
    from db import elite_upvotes
    assert elite_upvotes(given) == want


@pytest.mark.parametrize("bad", ["lots", "42ish", "1.2k", "4.5", "", " "])
def test_a_score_that_is_not_a_number_is_refused_or_blank(bad):
    """Blank is fine — not every mention has been checked. Text is not."""
    from db import elite_upvotes
    if bad.strip():
        with pytest.raises(ValueError):
            elite_upvotes(bad)
    else:
        assert elite_upvotes(bad) is None


def test_zero_is_kept_and_not_confused_with_blank(db):
    """A comment sitting at 0 is a different fact from one nobody has checked, and the page
    draws them differently."""
    pid = db.elite_add_prompt(db.brand_id, "t")
    db.elite_add_mention(pid, "comment", "https://reddit.com/zero", upvotes=0)
    db.elite_add_mention(pid, "comment", "https://reddit.com/unchecked")
    rows = {m["url"]: m["upvotes"] for m in db.elite_tree(db.brand_id)[0]["mentions"]}
    assert rows["https://reddit.com/zero"] == 0
    assert rows["https://reddit.com/unchecked"] is None


# ── storing it ─────────────────────────────────────────────────────────────────────────────────
@pytest.fixture()
def db(tmp_path):
    from db import Database
    d = Database(str(tmp_path / "u.db"))
    d.connect()
    d.initialize()
    sub = d.ensure_live_subreddit("testsub")
    d.brand_id = d.add_brand(sub["id"], "MyBrand", context="c")
    try:
        yield d
    finally:
        d.close()


def test_the_score_is_stored_as_a_number(db):
    pid = db.elite_add_prompt(db.brand_id, "t")
    db.elite_add_mention(pid, "comment", "https://reddit.com/a", upvotes="1,204")
    m = db.elite_tree(db.brand_id)[0]["mentions"][0]
    assert m["upvotes"] == 1204
    assert isinstance(m["upvotes"], int), "stored as text it cannot be summed on the summary"


def test_a_bad_score_refuses_the_whole_mention(db):
    pid = db.elite_add_prompt(db.brand_id, "t")
    with pytest.raises(ValueError):
        db.elite_add_mention(pid, "comment", "https://reddit.com/a", upvotes="lots")
    assert db.conn.execute("SELECT COUNT(*) FROM elite_mentions").fetchone()[0] == 0, \
        "a mention was saved with the score silently dropped"


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 35),
                    reason="DROP COLUMN, used here only to simulate the pre-FU305 schema")
def test_an_existing_database_gains_the_column_without_losing_rows(tmp_path):
    from db import Database
    path = str(tmp_path / "old.db")
    d = Database(path)
    d.connect()
    d.initialize()
    sub = d.ensure_live_subreddit("testsub")
    brand = d.add_brand(sub["id"], "MyBrand", context="c")
    pid = d.elite_add_prompt(brand, "t")
    d.elite_add_mention(pid, "comment", "https://reddit.com/kept", month="2026-08")
    d.conn.execute("ALTER TABLE elite_mentions DROP COLUMN upvotes")
    d.conn.commit()
    d.close()

    d = Database(path)
    d.connect()
    d.initialize()
    try:
        assert "upvotes" in [r[1] for r in
                             d.conn.execute("PRAGMA table_info(elite_mentions)").fetchall()]
        rows = d.elite_tree(brand)[0]["mentions"]
        assert len(rows) == 1 and rows[0]["url"] == "https://reddit.com/kept"
        assert rows[0]["upvotes"] is None
        assert rows[0]["month"] == "2026-08", "the FU304 column survived the FU305 migration"
    finally:
        d.close()


# ── the page ───────────────────────────────────────────────────────────────────────────────────
@pytest.fixture()
def env(tmp_path, monkeypatch):
    import app as A
    db_path = str(tmp_path / "portal.db")
    monkeypatch.setattr(A, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(A, "get_db", lambda: _open(db_path), raising=False)
    A.app.config["TESTING"] = True
    A.app.secret_key = "test"
    monkeypatch.setattr(A, "_auth_enabled", True, raising=False)

    d = _open(db_path)
    sub = d.ensure_live_subreddit("testsub")
    brand = d.add_brand(sub["id"], "MyBrand", context="c")
    cid = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('Acme', 'x')").lastrowid
    d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)", (cid, brand))
    d.conn.commit()
    d.close()
    return {"app": A, "db_path": db_path, "cid": cid, "brand": brand}


def _open(path):
    from db import Database
    d = Database(path)
    d.connect()
    d.initialize()
    return d


def _client(env, *, admin):
    c = env["app"].app.test_client()
    with c.session_transaction() as sess:
        sess["client_id"] = env["cid"]
        if admin:
            sess["user_email"] = "admin@example.com"
    return c


def _seed(env):
    d = _open(env["db_path"])
    try:
        target = d.elite_add_prompt(env["brand"], "target prompt")
        child = d.elite_add_prompt(env["brand"], "fan-out prompt", parent_id=target)
        d.elite_add_mention(target, "comment", "https://reddit.com/a",
                            month="2026-11", upvotes=84)
        d.elite_add_mention(child, "comment", "https://reddit.com/b",
                            month="2026-09", upvotes=12)
        d.elite_add_mention(target, "post", "https://reddit.com/c", month="2026-10")
        return target, child
    finally:
        d.close()


def test_the_column_is_on_the_table_for_both_viewers(env):
    _seed(env)
    for admin in (False, True):
        c = _client(env, admin=admin)
        q = f"?as={env['cid']}" if admin else ""
        html = c.get(f"/portal/brand/{env['brand']}/elite{q}").get_data(as_text=True)
        assert "<th>Upvotes</th>" in html
        assert "84" in html and "12" in html


def test_the_admin_form_offers_the_field(env):
    _seed(env)
    html = _client(env, admin=True).get(
        f"/portal/brand/{env['brand']}/elite?as={env['cid']}").get_data(as_text=True)
    assert 'name="upvotes"' in html


def test_a_score_entered_through_the_form_is_stored(env):
    target, _ = _seed(env)
    c = _client(env, admin=True)
    c.post(f"/portal/elite/prompts/{target}/mentions?as={env['cid']}",
           data={"kind": "comment", "url": "https://reddit.com/new", "upvotes": "1,337"})
    d = _open(env["db_path"])
    try:
        rows = {m["url"]: m["upvotes"] for m in d.elite_tree(env["brand"])[0]["mentions"]}
        assert rows["https://reddit.com/new"] == 1337
    finally:
        d.close()


def test_a_bad_score_from_the_form_is_reported_not_stored(env):
    target, _ = _seed(env)
    c = _client(env, admin=True)
    r = c.post(f"/portal/elite/prompts/{target}/mentions?as={env['cid']}",
               data={"kind": "comment", "url": "https://reddit.com/d", "upvotes": "a few"})
    assert "err=" in r.headers["Location"]
    d = _open(env["db_path"])
    try:
        urls = [m["url"] for m in d.elite_tree(env["brand"])[0]["mentions"]]
        assert "https://reddit.com/d" not in urls
    finally:
        d.close()


def test_the_shut_card_totals_the_score_beneath_it(env):
    """The reason the total is on the summary: the page is collapsed by default (FU304), and
    "is this prompt carrying any weight?" is the first question asked of it."""
    _seed(env)
    html = _client(env, admin=False).get(
        f"/portal/brand/{env['brand']}/elite").get_data(as_text=True)
    summary = re.search(r"<summary>(.*?)</summary>", html, re.S).group(1)
    assert "96" in summary, "84 (its own) + 12 (its fan-out's), unscored rows skipped"


def test_an_unscored_mention_is_drawn_as_blank_not_zero(env):
    _seed(env)
    html = _client(env, admin=False).get(
        f"/portal/brand/{env['brand']}/elite").get_data(as_text=True)
    cells = re.findall(r'<td data-label="Upvotes"[^>]*>(.*?)</td>', html, re.S)
    assert any("—" in c for c in cells), "the unscored post should read as blank"
    assert not any(re.search(r"\b0\b", c) for c in cells), "and never as 0"


# ── still not a pipeline ───────────────────────────────────────────────────────────────────────
def test_nothing_refreshes_these_scores():
    """FU303's separation, re-asserted for the column most likely to break it: upvotes are
    exactly the field someone would be tempted to wire to the stats refresher that already
    exists for `comments`. If that happens, a hand-entered record starts moving on its own,
    and this test should make it a decision rather than a side effect.

    Asserted as "no SQL names the table", not "the string does not appear": app.py's own
    comment block explains the separation, and a test that forbids talking about it would be
    deleted the first time it got in the way.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sql = re.compile(r"(?:FROM|INTO|UPDATE|JOIN)\s+elite_mentions", re.I)
    for mod in ("app.py", "search/reddit_bot.py", "search/interactive_search.py",
                "bulk_deploy.py", os.path.join("generators", "comment_gen.py")):
        src = open(os.path.join(root, mod), encoding="utf-8").read()
        assert not sql.search(src), f"{mod} now runs SQL against elite_mentions"

    # And in db.py the table is written in exactly two places: the insert, and the deletes
    # that a prompt cascade performs. No UPDATE at all — there is no code path that can
    # change a stored score, by hand or otherwise. (Re-adding the row is the way, for now.)
    db_src = open(os.path.join(root, "db.py"), encoding="utf-8").read()
    assert len(re.findall(r"INSERT INTO elite_mentions", db_src)) == 1
    assert not re.search(r"UPDATE\s+elite_mentions", db_src, re.I)


def test_a_mention_sitting_at_zero_is_shown_as_zero(env):
    """The truthiness trap: `{% if m.upvotes %}` and `selectattr('upvotes')` both treat a
    score of 0 as "not checked". A comment that has been checked and is at 0 is a fact, and
    on a collapsed page the total is the only thing a shut card says about weight."""
    d = _open(env["db_path"])
    pid = d.elite_add_prompt(env["brand"], "only prompt")
    d.elite_add_mention(pid, "comment", "https://reddit.com/z", upvotes=0)
    d.close()
    html = _client(env, admin=False).get(
        f"/portal/brand/{env['brand']}/elite").get_data(as_text=True)
    summary = re.search(r"<summary>(.*?)</summary>", html, re.S).group(1)
    assert "▲ 0" in summary, "a checked-but-zero card shows no total at all"
    cell = re.search(r'<td data-label="Upvotes"[^>]*>(.*?)</td>', html, re.S).group(1)
    assert "0" in cell and "—" not in cell, "a checked zero is drawn as unchecked"


def test_a_four_figure_score_is_grouped_for_reading(env):
    """Stored as an integer, shown as 1,204 — the column is read at a glance beside months
    and dates, and 1204 is the one number on the row nobody checks twice."""
    d = _open(env["db_path"])
    pid = d.elite_add_prompt(env["brand"], "only prompt")
    d.elite_add_mention(pid, "comment", "https://reddit.com/k", upvotes=1204)
    d.close()
    html = _client(env, admin=False).get(
        f"/portal/brand/{env['brand']}/elite").get_data(as_text=True)
    # Checked per place it is drawn. "1,204 is somewhere in the page" passed with the cell
    # unformatted, because the summary total happened to carry the same number.
    cell = re.search(r'<td data-label="Upvotes"[^>]*>(.*?)</td>', html, re.S).group(1)
    assert "1,204" in cell
    summary = re.search(r"<summary>(.*?)</summary>", html, re.S).group(1)
    assert "1,204" in summary
    d = _open(env["db_path"])
    try:
        assert d.elite_tree(env["brand"])[0]["mentions"][0]["upvotes"] == 1204
    finally:
        d.close()
