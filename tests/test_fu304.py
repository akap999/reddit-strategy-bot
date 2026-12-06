"""FU304 — elite mentions: collapsed prompts, and a month on every post and comment.

Two changes to the FU303 page, both asked for by the operator:

  * COLLAPSED BY DEFAULT. A brand with twenty prompts was a wall of tables. Each prompt is a
    `<details>` now. The risk this introduces is that a write bounces the operator back to a
    shut page with no sign of what they just added, so every write redirects with `open=<id>`
    and the page re-opens that card (and its parent, when the card is a fan-out child).
  * A MONTH PER MENTION. Separate from the publish date: the month we report a mention in is
    not always the month it went live. Stored canonically as YYYY-MM so rows entered by
    different people sort and group together, and derived from the publish date when left
    blank, because that is what the operator would have typed anyway.

The month tests are mostly about the normaliser: a month that is accepted in a shape nobody
else writes is a row that groups wrongly for ever, and nothing downstream will notice.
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
    ("2026-11", "2026-11"),
    ("  2026-11  ", "2026-11"),
    ("2026-1", "2026-01"),          # zero-padded, or '2026-1' sorts after '2026-09'
    ("2026-11-20", "2026-11"),      # a date pasted into the month box
    ("", None),
    (None, None),
    ("   ", None),
])
def test_month_is_normalised_to_yyyy_mm(given, want):
    from db import elite_month
    assert elite_month(given) == want


@pytest.mark.parametrize("bad", [
    "November 2026", "11-2026", "2026", "26-11", "2026-13", "2026-00", "next month",
    "2026/11", "2026-11-99-bogus",
])
def test_an_unparseable_month_is_refused(bad):
    """Refused rather than stored as typed: a month nothing can sort is worse than no month."""
    from db import elite_month
    with pytest.raises(ValueError):
        elite_month(bad)


def test_month_label_reads_as_a_month():
    from db import elite_month_label
    assert elite_month_label("2026-11") == "Nov 2026"
    assert elite_month_label("2026-01") == "Jan 2026"
    assert elite_month_label("2026-11-20") == "Nov 2026"
    assert elite_month_label("") is None
    assert elite_month_label(None) is None
    # A value we cannot format is shown, not swallowed — otherwise a bad row looks empty.
    assert elite_month_label("whenever") == "whenever"


# ── storing it ─────────────────────────────────────────────────────────────────────────────────
@pytest.fixture()
def db(tmp_path):
    from db import Database
    d = Database(str(tmp_path / "m.db"))
    d.connect()
    d.initialize()
    sub = d.ensure_live_subreddit("testsub")
    d.brand_id = d.add_brand(sub["id"], "MyBrand", context="c")
    try:
        yield d
    finally:
        d.close()


def test_the_month_is_stored_and_labelled(db):
    pid = db.elite_add_prompt(db.brand_id, "t")
    db.elite_add_mention(pid, "post", "https://reddit.com/a", month="2026-11")
    m = db.elite_tree(db.brand_id)[0]["mentions"][0]
    assert m["month"] == "2026-11"
    assert m["month_label"] == "Nov 2026"


def test_a_blank_month_falls_back_to_the_publish_month(db):
    pid = db.elite_add_prompt(db.brand_id, "t")
    db.elite_add_mention(pid, "post", "https://reddit.com/a", published_at="2026-09-14")
    m = db.elite_tree(db.brand_id)[0]["mentions"][0]
    assert m["month"] == "2026-09", "the publish month is the obvious default"
    assert m["published_at"] == "2026-09-14", "and the exact date is still kept"


def test_an_explicit_month_beats_the_publish_date(db):
    """The one that matters: a post published in September can be reported in November."""
    pid = db.elite_add_prompt(db.brand_id, "t")
    db.elite_add_mention(pid, "post", "https://reddit.com/a",
                         published_at="2026-09-14", month="2026-11")
    assert db.elite_tree(db.brand_id)[0]["mentions"][0]["month"] == "2026-11"


def test_a_bad_month_is_refused_but_a_bad_publish_date_is_not(db):
    pid = db.elite_add_prompt(db.brand_id, "t")
    with pytest.raises(ValueError):
        db.elite_add_mention(pid, "post", "https://reddit.com/a", month="Novemberish")
    assert db.conn.execute("SELECT COUNT(*) FROM elite_mentions").fetchone()[0] == 0

    # A publish date is free text and always has been. Deriving a month from it must never be
    # the reason a mention cannot be saved.
    db.elite_add_mention(pid, "comment", "https://reddit.com/b", published_at="last autumn")
    m = db.elite_tree(db.brand_id)[0]["mentions"][0]
    assert m["month"] is None and m["published_at"] == "last autumn"


def test_mentions_are_ordered_newest_month_first(db):
    pid = db.elite_add_prompt(db.brand_id, "t")
    for month in ("2026-09", "2026-11", "2026-10"):
        db.elite_add_mention(pid, "post", f"https://reddit.com/{month}", month=month)
    got = [m["month"] for m in db.elite_tree(db.brand_id)[0]["mentions"]]
    assert got == ["2026-11", "2026-10", "2026-09"]


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 35),
                    reason="DROP COLUMN, used here only to simulate the pre-FU304 schema")
def test_an_existing_database_gains_the_column_without_losing_rows(tmp_path):
    """FU303 shipped the table without `month` and prod already holds rows, so the column
    arrives by ALTER. If the migration were missing, every read would fail on `ORDER BY
    month` — not just the new field."""
    from db import Database
    path = str(tmp_path / "old.db")
    d = Database(path)
    d.connect()
    d.initialize()
    sub = d.ensure_live_subreddit("testsub")
    brand = d.add_brand(sub["id"], "MyBrand", context="c")
    pid = d.elite_add_prompt(brand, "t")
    d.elite_add_mention(pid, "post", "https://reddit.com/kept", published_at="2026-08-01")
    d.conn.execute("ALTER TABLE elite_mentions DROP COLUMN month")   # back to the FU303 shape
    d.conn.commit()
    assert "month" not in [r[1] for r in
                           d.conn.execute("PRAGMA table_info(elite_mentions)").fetchall()]
    d.close()

    d = Database(path)
    d.connect()
    d.initialize()
    try:
        assert "month" in [r[1] for r in
                           d.conn.execute("PRAGMA table_info(elite_mentions)").fetchall()]
        rows = d.elite_tree(brand)[0]["mentions"]
        assert len(rows) == 1 and rows[0]["url"] == "https://reddit.com/kept"
        assert rows[0]["month"] is None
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


def _card(html, title):
    """The attributes of the `<details>` whose own summary heading is exactly `title`.

    Matched on the heading text and not on "is the title anywhere in the summary": a target's
    summary says "1 fan-out prompt", which made an earlier version of this helper hand back
    the target card when asked for the child — and the open/shut assertions then measured the
    wrong element (caught by mutation testing, not by the tests).
    """
    for m in re.finditer(r"<details([^>]*)>(.*?)</summary>", html, re.S):
        headings = [t.strip() for t in re.findall(
            r'class="elite-title[^"]*"[^>]*>(.*?)<', m.group(2), re.S)]
        if title in headings:
            return m.group(1)
    raise AssertionError(f"no card found for {title!r}")


def _is_open(html, title):
    return re.search(r"\bopen\b", _card(html, title)) is not None


def _seed(env):
    d = _open(env["db_path"])
    try:
        target = d.elite_add_prompt(env["brand"], "target prompt")
        child = d.elite_add_prompt(env["brand"], "fan-out prompt", parent_id=target)
        d.elite_add_mention(target, "post", "https://reddit.com/a", month="2026-11")
        d.elite_add_mention(child, "comment", "https://reddit.com/b", month="2026-09")
        return target, child
    finally:
        d.close()


def test_target_prompts_render_collapsed_by_default(env):
    """Targets only. Fan-outs were shut here too at first, and the operator reported their
    add-a-mention and delete controls as missing features — see FU307. The collapse is for
    making the LIST of target prompts scannable, and a fan-out is already behind a shut
    target, so shutting it a second time bought nothing and hid its own controls."""
    _seed(env)
    for admin in (False, True):
        c = _client(env, admin=admin)
        q = f"?as={env['cid']}" if admin else ""
        html = c.get(f"/portal/brand/{env['brand']}/elite{q}").get_data(as_text=True)
        assert not _is_open(html, "target prompt"), "the target card is open on load"
        assert _is_open(html, "fan-out prompt"), "a fan-out inside an open target must be open"
        # Collapsed, but the links are in the document — the detail is one click away, and
        # Ctrl-F / a screen reader still finds it.
        assert "https://reddit.com/a" in html


def test_the_summary_says_what_is_inside_without_opening_it(env):
    _seed(env)
    c = _client(env, admin=False)
    html = c.get(f"/portal/brand/{env['brand']}/elite").get_data(as_text=True)
    summary = re.search(r"<summary>(.*?)</summary>", html, re.S).group(1)
    # The target's counts include its fan-out's mentions, so a shut card still tells you
    # how much is under it: 1 post (its own) + 1 comment (the child's).
    assert "1 post" in summary and "1 comment" in summary
    assert "1 fan-out prompt" in summary
    assert "Sep 2026" in summary and "Nov 2026" in summary, "the month span is on the summary"


def test_a_prompt_named_in_the_url_is_opened(env):
    target, child = _seed(env)
    c = _client(env, admin=False)
    html = c.get(f"/portal/brand/{env['brand']}/elite?open={child}&open={target}"
                 ).get_data(as_text=True)
    assert _is_open(html, "target prompt") and _is_open(html, "fan-out prompt")


def test_adding_a_mention_leaves_its_card_open(env):
    """The regression the collapse introduces: without this the operator is returned to a shut
    page and cannot see what they just added."""
    target, child = _seed(env)
    c = _client(env, admin=True)
    q = f"?as={env['cid']}"
    r = c.post(f"/portal/elite/prompts/{child}/mentions{q}",
               data={"kind": "post", "url": "https://reddit.com/new", "month": "2026-12"},
               follow_redirects=True)
    html = r.get_data(as_text=True)
    assert _is_open(html, "fan-out prompt"), "the card written to came back shut"
    assert _is_open(html, "target prompt"), "a fan-out is invisible unless its target is open"
    assert "Dec 2026" in html


def test_adding_a_fan_out_prompt_leaves_its_target_open(env):
    target, _child = _seed(env)
    c = _client(env, admin=True)
    q = f"?as={env['cid']}"
    html = c.post(f"/portal/brand/{env['brand']}/elite/prompts{q}",
                  data={"title": "second fan-out", "parent_id": str(target)},
                  follow_redirects=True).get_data(as_text=True)
    assert _is_open(html, "target prompt")
    assert _is_open(html, "second fan-out")


def test_removing_a_mention_leaves_its_card_open(env):
    target, child = _seed(env)
    d = _open(env["db_path"])
    mid = d.elite_tree(env["brand"])[0]["children"][0]["mentions"][0]["id"]
    d.close()
    c = _client(env, admin=True)
    html = c.post(f"/portal/elite/mentions/{mid}/delete?as={env['cid']}",
                  follow_redirects=True).get_data(as_text=True)
    assert _is_open(html, "fan-out prompt") and _is_open(html, "target prompt")


def test_the_form_offers_a_month_and_the_table_shows_it(env):
    _seed(env)
    admin = _client(env, admin=True).get(
        f"/portal/brand/{env['brand']}/elite?as={env['cid']}").get_data(as_text=True)
    assert 'name="month" type="month"' in admin, "no way to enter the month"
    client = _client(env, admin=False).get(
        f"/portal/brand/{env['brand']}/elite").get_data(as_text=True)
    for html in (admin, client):
        assert "<th>Month</th>" in html
        assert "Nov 2026" in html and "Sep 2026" in html


def test_a_month_entered_through_the_form_is_stored(env):
    target, _ = _seed(env)
    c = _client(env, admin=True)
    c.post(f"/portal/elite/prompts/{target}/mentions?as={env['cid']}",
           data={"kind": "comment", "url": "https://reddit.com/c",
                 "published_at": "2026-07-04", "month": "2026-08"})
    d = _open(env["db_path"])
    try:
        rows = {m["url"]: m for m in d.elite_tree(env["brand"])[0]["mentions"]}
        assert rows["https://reddit.com/c"]["month"] == "2026-08"
    finally:
        d.close()


def test_a_bad_month_from_the_form_is_reported_not_stored(env):
    target, _ = _seed(env)
    c = _client(env, admin=True)
    r = c.post(f"/portal/elite/prompts/{target}/mentions?as={env['cid']}",
               data={"kind": "post", "url": "https://reddit.com/d", "month": "soon"})
    assert "err=" in r.headers["Location"]
    d = _open(env["db_path"])
    try:
        urls = [m["url"] for m in d.elite_tree(env["brand"])[0]["mentions"]]
        assert "https://reddit.com/d" not in urls
    finally:
        d.close()


def test_a_fan_out_with_an_unusable_parent_id_is_refused(env):
    """A parent the route cannot read is an error, not "no parent". Filing the fan-out as a
    second target prompt instead would look like it worked."""
    c = _client(env, admin=True)
    r = c.post(f"/portal/brand/{env['brand']}/elite/prompts?as={env['cid']}",
               data={"title": "orphan", "parent_id": "nonsense"})
    assert "err=" in r.headers["Location"]
    d = _open(env["db_path"])
    try:
        assert d.elite_tree(env["brand"]) == []
    finally:
        d.close()
