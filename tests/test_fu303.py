"""FU303 — elite mentions in the client portal.

The posts and comments we keep alive for a brand over time, grouped under the prompts they
are meant to win. Three decisions, all the operator's:

  * ADMIN WRITES ONLY. Clients see elite mentions; only an admin in admin view (?as=<id>)
    can change them. A client editing a deliverable we maintain for them is the failure mode
    worth designing out.
  * TWO LEVELS. A target prompt has fan-out children; both levels hold mentions. A child
    cannot have children of its own.
  * NO LIVENESS. Each mention is a URL and a publish date, entered by hand. Nothing here is
    touched by check-live, reporting or dedup — these rows must not move when a status run
    reclassifies something.

The tests drive the real Flask routes rather than the DB layer alone, because the parts most
likely to be wrong are the authorisation ones: a write that forgets the admin check, or a
brand check that lets one client reach another's data by editing the URL.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SKIP_BG", "1")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """A client with one brand, plus a second client's brand to attempt to reach."""
    import app as A
    db_path = str(tmp_path / "portal.db")
    monkeypatch.setattr(A, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(A, "get_db", lambda: _open(db_path), raising=False)
    A.app.config["TESTING"] = True
    A.app.secret_key = "test"
    # Pin auth ON. With it off, `_admin_authed()` returns True for everyone, so the
    # client-cannot-write test would be measuring dev mode rather than the guard.
    monkeypatch.setattr(A, "_auth_enabled", True, raising=False)

    d = _open(db_path)
    sub = d.ensure_live_subreddit("testsub")
    mine = d.add_brand(sub["id"], "MyBrand", context="c")
    theirs = d.add_brand(sub["id"], "TheirBrand", context="c")
    cid = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('Acme', 'x')").lastrowid
    other_cid = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('Other', 'x')").lastrowid
    d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)", (cid, mine))
    d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)",
                   (other_cid, theirs))
    d.conn.commit()
    d.close()
    return {"app": A, "db_path": db_path, "cid": cid, "other_cid": other_cid,
            "mine": mine, "theirs": theirs}


def _open(path):
    from db import Database
    d = Database(path)
    d.connect()
    d.initialize()
    return d


def _client(env, *, admin):
    """A test client logged in as the client, optionally with admin view available."""
    A = env["app"]
    c = A.app.test_client()
    with c.session_transaction() as sess:
        sess["client_id"] = env["cid"]
        if admin:
            sess["user_email"] = "admin@example.com"   # what _admin_authed() looks for
    return c


def _qs(env, admin):
    return f"?as={env['cid']}" if admin else ""


# ── the shape the operator asked for ───────────────────────────────────────────────────────────
def test_two_levels_both_holding_mentions(env):
    d = _open(env["db_path"])
    try:
        target = d.elite_add_prompt(env["mine"], "best UX agency for clinical software")
        child = d.elite_add_prompt(env["mine"], "clinical UX vs enterprise UX", parent_id=target)
        d.elite_add_mention(target, "post", "https://reddit.com/a", published_at="2026-11-01")
        d.elite_add_mention(target, "comment", "https://reddit.com/b", published_at="2026-11-02")
        d.elite_add_mention(child, "comment", "https://reddit.com/c", published_at="2026-11-03")

        tree = d.elite_tree(env["mine"])
        assert len(tree) == 1
        assert len(tree[0]["mentions"]) == 2
        assert len(tree[0]["children"]) == 1
        assert len(tree[0]["children"][0]["mentions"]) == 1
    finally:
        d.close()


def test_a_fan_out_prompt_cannot_have_children(env):
    """Two levels by decision — the rule lives in the DB layer so every caller gets it."""
    d = _open(env["db_path"])
    try:
        target = d.elite_add_prompt(env["mine"], "target")
        child = d.elite_add_prompt(env["mine"], "child", parent_id=target)
        with pytest.raises(ValueError, match="cannot have children"):
            d.elite_add_prompt(env["mine"], "grandchild", parent_id=child)
    finally:
        d.close()


def test_a_prompt_cannot_be_parented_across_brands(env):
    d = _open(env["db_path"])
    try:
        theirs = d.elite_add_prompt(env["theirs"], "their target")
        with pytest.raises(ValueError, match="different brand"):
            d.elite_add_prompt(env["mine"], "mine", parent_id=theirs)
    finally:
        d.close()


def test_validation_rejects_blanks_and_bad_kinds(env):
    d = _open(env["db_path"])
    try:
        with pytest.raises(ValueError):
            d.elite_add_prompt(env["mine"], "   ")
        pid = d.elite_add_prompt(env["mine"], "t")
        with pytest.raises(ValueError):
            d.elite_add_mention(pid, "tweet", "https://x.com/a")
        with pytest.raises(ValueError):
            d.elite_add_mention(pid, "post", "  ")
        with pytest.raises(ValueError):
            d.elite_add_mention(99999, "post", "https://reddit.com/a")
    finally:
        d.close()


def test_deleting_a_target_takes_its_children_and_mentions(env):
    """Otherwise the rows survive, invisible but still in the table."""
    d = _open(env["db_path"])
    try:
        target = d.elite_add_prompt(env["mine"], "target")
        child = d.elite_add_prompt(env["mine"], "child", parent_id=target)
        d.elite_add_mention(target, "post", "https://reddit.com/a")
        d.elite_add_mention(child, "comment", "https://reddit.com/b")
        d.elite_delete_prompt(target)
        assert d.conn.execute("SELECT COUNT(*) FROM elite_prompts").fetchone()[0] == 0
        assert d.conn.execute("SELECT COUNT(*) FROM elite_mentions").fetchone()[0] == 0
    finally:
        d.close()


# ── authorisation: the part most likely to be wrong ────────────────────────────────────────────
def test_a_client_can_read_but_not_write(env):
    d = _open(env["db_path"])
    pid = d.elite_add_prompt(env["mine"], "visible to the client")
    d.close()

    c = _client(env, admin=False)
    page = c.get(f"/portal/brand/{env['mine']}/elite")
    assert page.status_code == 200
    assert b"visible to the client" in page.data

    for url, data in (
        (f"/portal/brand/{env['mine']}/elite/prompts", {"title": "sneaky"}),
        (f"/portal/elite/prompts/{pid}/mentions", {"kind": "post", "url": "https://x/y"}),
        (f"/portal/elite/prompts/{pid}/delete", {}),
    ):
        assert c.post(url, data=data).status_code == 403, f"{url} accepted a client write"

    d = _open(env["db_path"])
    try:
        assert d.conn.execute("SELECT COUNT(*) FROM elite_prompts").fetchone()[0] == 1
        assert d.conn.execute("SELECT COUNT(*) FROM elite_mentions").fetchone()[0] == 0
    finally:
        d.close()


def test_an_admin_in_admin_view_can_write(env):
    c = _client(env, admin=True)
    q = _qs(env, True)
    r = c.post(f"/portal/brand/{env['mine']}/elite/prompts{q}",
               data={"title": "a target"}, follow_redirects=False)
    assert r.status_code in (301, 302)

    d = _open(env["db_path"])
    try:
        rows = d.elite_tree(env["mine"])
        assert len(rows) == 1 and rows[0]["title"] == "a target"
        pid = rows[0]["id"]
    finally:
        d.close()

    c.post(f"/portal/elite/prompts/{pid}/mentions{q}",
           data={"kind": "comment", "url": "https://reddit.com/x",
                 "label": "the good one", "published_at": "2026-11-20"})
    d = _open(env["db_path"])
    try:
        m = d.elite_tree(env["mine"])[0]["mentions"]
        assert len(m) == 1
        assert m[0]["kind"] == "comment" and m[0]["published_at"] == "2026-11-20"
        assert m[0]["label"] == "the good one"
    finally:
        d.close()


def test_a_brand_belonging_to_another_client_is_not_reachable(env):
    """The URL carries a brand id; without the client_brands check an admin could read or
    write another client's data by editing it."""
    d = _open(env["db_path"])
    theirs_prompt = d.elite_add_prompt(env["theirs"], "their prompt")
    d.close()

    for admin in (False, True):
        c = _client(env, admin=admin)
        q = _qs(env, admin)
        assert c.get(f"/portal/brand/{env['theirs']}/elite{q}").status_code == 404
        assert c.post(f"/portal/brand/{env['theirs']}/elite/prompts{q}",
                      data={"title": "x"}).status_code == 404
        # and by prompt id, which does not carry the brand in the URL at all
        assert c.post(f"/portal/elite/prompts/{theirs_prompt}/mentions{q}",
                      data={"kind": "post", "url": "https://x/y"}).status_code == 404
        assert c.post(f"/portal/elite/prompts/{theirs_prompt}/delete{q}").status_code == 404

    d = _open(env["db_path"])
    try:
        assert d.conn.execute("SELECT COUNT(*) FROM elite_prompts "
                              "WHERE brand_id = ?", (env["theirs"],)).fetchone()[0] == 1
    finally:
        d.close()


def test_a_missing_prompt_or_mention_is_a_404_not_a_crash(env):
    c = _client(env, admin=True)
    q = _qs(env, True)
    assert c.post(f"/portal/elite/prompts/987654/mentions{q}",
                  data={"kind": "post", "url": "https://x/y"}).status_code == 404
    assert c.post(f"/portal/elite/mentions/987654/delete{q}").status_code == 404


# ── independence from the generated pipelines ──────────────────────────────────────────────────
def test_elite_tables_are_not_wired_into_the_pipelines():
    """The whole point of a separate table: a check-live run or a report sweep must not be
    able to move these rows. If some other module starts writing them, that has stopped
    being true and this needs rethinking."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for mod in ("search/reddit_bot.py", "bulk_deploy.py",
                os.path.join("generators", "comment_gen.py")):
        src = open(os.path.join(root, mod), encoding="utf-8").read()
        assert "elite_prompts" not in src and "elite_mentions" not in src, \
            f"{mod} now touches the elite tables"


def test_the_portal_brand_page_links_to_it():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    html = open(os.path.join(root, "templates", "portal", "brand.html"),
                encoding="utf-8").read()
    assert "/elite{{ qs }}" in html, "the page is unreachable from the brand view"
