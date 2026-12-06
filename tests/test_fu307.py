"""FU307 — a fan-out prompt's own controls have to be visible without hunting.

Reported as two missing features: no way to add a post or comment under a fan-out prompt, and
no way to delete a fan-out prompt itself. Both existed since FU303 — inside the fan-out's
`<details>`, which FU304 then rendered shut. A control behind a caret nobody noticed is a
missing control, so this is a real defect and not a misreading.

The fix is where the defect was: fan-outs render open. The collapse exists so a brand's LIST
of target prompts is scannable, and a fan-out is already behind a shut target — shutting it
again bought nothing.

These tests assert reachability, not just existence: every control is checked inside the
fan-out's own card, and for the add form, with both kinds actually offered. Asserting "a form
posting to this prompt exists somewhere on the page" is what let the defect ship.
"""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SKIP_BG", "1")


def _open_db(path):
    from db import Database
    d = Database(path)
    d.connect()
    d.initialize()
    return d


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import app as A
    db_path = str(tmp_path / "portal.db")
    monkeypatch.setattr(A, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(A, "get_db", lambda: _open_db(db_path), raising=False)
    A.app.config["TESTING"] = True
    A.app.secret_key = "test"
    monkeypatch.setattr(A, "_auth_enabled", True, raising=False)

    d = _open_db(db_path)
    sub = d.ensure_live_subreddit("testsub")
    brand = d.add_brand(sub["id"], "MyBrand", context="c")
    cid = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('Acme', 'x')").lastrowid
    d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)", (cid, brand))
    d.conn.commit()
    d.close()
    return {"app": A, "db_path": db_path, "cid": cid, "brand": brand}


def _client(env, *, admin):
    c = env["app"].app.test_client()
    with c.session_transaction() as sess:
        sess["client_id"] = env["cid"]
        if admin:
            sess["user_email"] = "admin@example.com"
    return c


def _seed(env):
    d = _open_db(env["db_path"])
    try:
        target = d.elite_add_prompt(env["brand"], "target prompt")
        child = d.elite_add_prompt(env["brand"], "fan-out prompt", parent_id=target)
        d.elite_add_mention(target, "post", "https://reddit.com/target-post")
        d.elite_add_mention(child, "comment", "https://reddit.com/child-comment")
        return target, child
    finally:
        d.close()


def _fanout_card(html):
    """The markup of the fan-out's own `<details>`, from its tag to its close.

    Sliced rather than regex-matched across the whole page, because the fan-out card sits
    INSIDE the target's card: a lazy match would hand back the target's markup and every
    assertion below would pass by accident.
    """
    start = html.index('<details class="mt-5 pl-4')
    end = html.index("</details>", start) + len("</details>")
    card = html[start:end]
    assert "fan-out prompt" in card
    return card


def test_the_fan_out_card_is_open_so_its_controls_are_reachable(env):
    """The defect itself: shut, every assertion below is still true of the document and false
    of what the operator can see."""
    _seed(env)
    card = _fanout_card(_client(env, admin=True).get(
        f"/portal/brand/{env['brand']}/elite?as={env['cid']}").get_data(as_text=True))
    tag = re.match(r"<details([^>]*)>", card).group(1)
    assert re.search(r"\bopen\b", tag), "the fan-out's controls are behind a second click"


def test_a_fan_out_offers_both_a_post_and_a_comment(env):
    _target, child = _seed(env)
    card = _fanout_card(_client(env, admin=True).get(
        f"/portal/brand/{env['brand']}/elite?as={env['cid']}").get_data(as_text=True))
    form = re.search(r"<form[^>]*/prompts/(\d+)/mentions[^>]*>(.*?)</form>", card, re.S)
    assert form, "no add-a-mention form inside the fan-out's own card"
    assert int(form.group(1)) == child, "the form posts to the target, not the fan-out"
    assert '<option value="post">' in form.group(2)
    assert '<option value="comment">' in form.group(2), "comment is not offered"


def test_both_kinds_actually_save_under_a_fan_out(env):
    """Through the route, because "the option is on the page" and "the write lands on the
    child" are different claims."""
    target, child = _seed(env)
    c = _client(env, admin=True)
    q = f"?as={env['cid']}"
    for kind, url in (("post", "https://reddit.com/new-post"),
                      ("comment", "https://reddit.com/new-comment")):
        c.post(f"/portal/elite/prompts/{child}/mentions{q}",
               data={"kind": kind, "url": url, "month": "2026-12"})
    d = _open_db(env["db_path"])
    try:
        kid = d.elite_tree(env["brand"])[0]["children"][0]
        got = {(m["kind"], m["url"]) for m in kid["mentions"]}
        assert ("post", "https://reddit.com/new-post") in got
        assert ("comment", "https://reddit.com/new-comment") in got
        assert len(d.elite_tree(env["brand"])[0]["mentions"]) == 1, \
            "the fan-out's mentions landed on its target"
    finally:
        d.close()


def test_the_fan_out_card_carries_its_own_delete(env):
    target, child = _seed(env)
    card = _fanout_card(_client(env, admin=True).get(
        f"/portal/brand/{env['brand']}/elite?as={env['cid']}").get_data(as_text=True))
    actions = re.findall(r'<form[^>]*action="([^"]+)"', card)
    assert f"/portal/elite/prompts/{child}/delete" in " ".join(actions), \
        "the fan-out prompt itself cannot be deleted, only its mentions"
    # And it is labelled as deleting the PROMPT: next to a row of "Remove" links for
    # mentions, a bare "Delete" reads as another one of those.
    assert "Delete fan-out prompt" in card


def test_deleting_a_fan_out_leaves_its_target_standing(env):
    target, child = _seed(env)
    c = _client(env, admin=True)
    r = c.post(f"/portal/elite/prompts/{child}/delete?as={env['cid']}")
    assert r.status_code in (301, 302)
    d = _open_db(env["db_path"])
    try:
        tree = d.elite_tree(env["brand"])
        assert len(tree) == 1 and tree[0]["id"] == target, "the target went with it"
        assert tree[0]["children"] == []
        assert len(tree[0]["mentions"]) == 1, "the target's own mention was taken too"
        assert d.conn.execute("SELECT COUNT(*) FROM elite_mentions").fetchone()[0] == 1, \
            "the fan-out's mentions were orphaned rather than deleted"
    finally:
        d.close()


def test_a_client_gets_neither_control(env):
    """The fan-out card is open for everyone now, so its admin controls have to be gated by
    role rather than by being hidden inside a shut element."""
    _seed(env)
    card = _fanout_card(_client(env, admin=False).get(
        f"/portal/brand/{env['brand']}/elite").get_data(as_text=True))
    assert "<form" not in card
    assert "Delete fan-out prompt" not in card
    assert "https://reddit.com/child-comment" in card, "but the client still sees the mention"
