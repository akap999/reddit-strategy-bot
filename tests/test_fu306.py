"""FU306 — elite mentions on the client's own dashboard, a landing page of brand cards, and
an active/paused switch for the admin.

Three decisions, all the operator's, and each with a failure mode worth designing out:

FU310 renamed the link counts this file asserts: `links_active` / `links_total` are the posts
and comments, and the card's headline "active mentions" is `targets_active` — one prompt, one
mention. The effective-active rule these tests pin is unchanged, and still governs both.

  * NO MONTH BUCKETING on the landing page. The elite mentions worth the most are usually the
    oldest ones still live, so a month window would hide exactly the wrong rows. Tested as
    "a mention from years ago still counts", which is the part that would break if someone
    later bolted a month filter onto the counts.
  * PAUSE, NOT DELETE. A paused prompt keeps every mention and stays on the page; it stops
    counting as active. Clients see paused prompts — they are deliverables we built for them,
    and hiding them would read as losing them.
  * A FAN-OUT UNDER A PAUSED TARGET IS PAUSED TOO, whatever its own flag says. A card
    claiming twelve active mentions under a target nobody is maintaining is worse than no
    card at all. The stored flag and the effective one therefore differ for a child, and the
    page draws one while the admin's button toggles the other.

Only the admin may pause. The authorisation tests drive the real route, because the thing
most likely to be wrong is a write that forgets the admin check or the brand check.
"""
import os
import re
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SKIP_BG", "1")


def _open(path):
    from db import Database
    d = Database(path)
    d.connect()
    d.initialize()
    return d


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """One client with two brands, plus a second client's brand to try to reach."""
    import app as A
    db_path = str(tmp_path / "portal.db")
    monkeypatch.setattr(A, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(A, "get_db", lambda: _open(db_path), raising=False)
    A.app.config["TESTING"] = True
    A.app.secret_key = "test"
    monkeypatch.setattr(A, "_auth_enabled", True, raising=False)

    d = _open(db_path)
    sub = d.ensure_live_subreddit("testsub")
    koru = d.add_brand(sub["id"], "Koru", context="c")
    aster = d.add_brand(sub["id"], "Aster", context="c")
    theirs = d.add_brand(sub["id"], "Somebody Else", context="c")
    cid = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('Acme', 'x')").lastrowid
    other = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('Other', 'x')").lastrowid
    for c_, b in ((cid, koru), (cid, aster), (other, theirs)):
        d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)", (c_, b))
    d.conn.commit()
    d.close()
    return {"app": A, "db_path": db_path, "cid": cid, "other": other,
            "koru": koru, "aster": aster, "theirs": theirs}


def _client(env, *, admin, as_client=None):
    c = env["app"].app.test_client()
    with c.session_transaction() as sess:
        sess["client_id"] = as_client or env["cid"]
        if admin:
            sess["user_email"] = "admin@example.com"
    return c


def _q(env, admin):
    return f"?as={env['cid']}" if admin else ""


def _seed(env):
    """Koru: one target with two mentions, one fan-out with one. Aster: nothing."""
    d = _open(env["db_path"])
    try:
        target = d.elite_add_prompt(env["koru"], "best UX agency for clinical software")
        child = d.elite_add_prompt(env["koru"], "clinical UX vs enterprise UX",
                                   parent_id=target)
        d.elite_add_mention(target, "post", "https://reddit.com/a", month="2026-11")
        d.elite_add_mention(target, "comment", "https://reddit.com/b", month="2026-10")
        d.elite_add_mention(child, "comment", "https://reddit.com/c", month="2026-09")
        return target, child
    finally:
        d.close()


def _card(cards, name):
    return next(c for c in cards if c["name"] == name)


# ── the counts behind the cards ────────────────────────────────────────────────────────────────
def test_a_card_per_brand_with_active_counts(env):
    _seed(env)
    d = _open(env["db_path"])
    try:
        cards = d.elite_brand_cards(env["cid"])
        assert [c["name"] for c in cards] == ["Aster", "Koru"], "one card per brand, by name"
        koru = _card(cards, "Koru")
        assert koru["links_active"] == 3
        assert koru["fanouts_active"] == 1
        assert koru["targets_active"] == 1
        # A brand with no elite programme still gets a card, at zero: on the landing page it
        # is the prompt to start one.
        assert _card(cards, "Aster")["links_total"] == 0
    finally:
        d.close()


def test_another_clients_brand_is_not_on_the_cards(env):
    d = _open(env["db_path"])
    try:
        d.elite_add_prompt(env["theirs"], "their prompt")
        assert "Somebody Else" not in [c["name"] for c in d.elite_brand_cards(env["cid"])]
    finally:
        d.close()


def test_a_years_old_mention_still_counts(env):
    """The month decision, asserted where it could actually regress: the counts have no window
    at all. An elite mention is maintained for as long as it earns, and the oldest are usually
    the ones earning most."""
    d = _open(env["db_path"])
    try:
        pid = d.elite_add_prompt(env["koru"], "t")
        d.elite_add_mention(pid, "comment", "https://reddit.com/old", month="2019-01",
                            published_at="2019-01-20")
        assert _card(d.elite_brand_cards(env["cid"]), "Koru")["links_active"] == 1
    finally:
        d.close()


def test_pausing_a_target_pauses_everything_under_it(env):
    target, child = _seed(env)
    d = _open(env["db_path"])
    try:
        d.elite_set_active(target, False)
        koru = _card(d.elite_brand_cards(env["cid"]), "Koru")
        assert koru["links_active"] == 0, "the fan-out's mention is still counting"
        assert koru["fanouts_active"] == 0, "a fan-out under a paused target is not active"
        assert koru["targets_active"] == 0
        # Nothing was deleted or moved: pause is a label, not a bin.
        assert koru["links_total"] == 3 and koru["fanouts_total"] == 1
    finally:
        d.close()


def test_pausing_a_fan_out_leaves_its_target_alone(env):
    target, child = _seed(env)
    d = _open(env["db_path"])
    try:
        d.elite_set_active(child, False)
        koru = _card(d.elite_brand_cards(env["cid"]), "Koru")
        assert koru["links_active"] == 2, "only the child's mention should drop out"
        assert koru["fanouts_active"] == 0
        assert koru["targets_active"] == 1
    finally:
        d.close()


def test_resuming_puts_the_counts_back(env):
    target, _child = _seed(env)
    d = _open(env["db_path"])
    try:
        d.elite_set_active(target, False)
        d.elite_set_active(target, True)
        assert _card(d.elite_brand_cards(env["cid"]), "Koru")["links_active"] == 3
    finally:
        d.close()


def test_the_tree_carries_both_flags_and_sinks_paused_prompts(env):
    """`active` is what the admin's button toggles; `eff_active` is what the page draws. They
    differ for a child under a paused target, and conflating them would either mislabel the
    child or give it a button that does nothing visible."""
    target, child = _seed(env)
    d = _open(env["db_path"])
    try:
        second = d.elite_add_prompt(env["koru"], "another target")
        d.elite_set_active(target, False)
        tree = d.elite_tree(env["koru"])
        assert [p["title"] for p in tree][-1] == "best UX agency for clinical software", \
            "a paused prompt should sort below the active ones"
        paused = next(p for p in tree if p["id"] == target)
        assert paused["active"] == 0 and paused["eff_active"] is False
        kid = paused["children"][0]
        assert kid["active"] == 1, "its own switch was never touched"
        assert kid["eff_active"] is False, "but it is not active while its target is paused"
        assert len(paused["mentions"]) == 2, "a paused prompt keeps its mentions"
    finally:
        d.close()


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 35),
                    reason="DROP COLUMN, used here only to simulate the pre-FU306 schema")
def test_prompts_that_predate_the_switch_are_active(env):
    """The default has to be active: a prompt being maintained before this shipped has not
    stopped being maintained, and a migration that paused the lot would empty every card."""
    d = _open(env["db_path"])
    pid = d.elite_add_prompt(env["koru"], "from before")
    d.elite_add_mention(pid, "post", "https://reddit.com/a")
    d.conn.execute("ALTER TABLE elite_prompts DROP COLUMN active")
    d.conn.commit()
    d.close()

    d = _open(env["db_path"])
    try:
        assert "active" in [r[1] for r in
                            d.conn.execute("PRAGMA table_info(elite_prompts)").fetchall()]
        assert _card(d.elite_brand_cards(env["cid"]), "Koru")["links_active"] == 1
    finally:
        d.close()


# ── the landing page ──────────────────────────────────────────────────────────────────────────
def test_the_landing_page_shows_a_card_per_brand(env):
    """Aster has no elite mentions and is left off by FU308; this test covers the card that
    IS there, and that another client's brand never is."""
    _seed(env)
    for admin in (False, True):
        html = _client(env, admin=admin).get(
            f"/portal/elite{_q(env, admin)}").get_data(as_text=True)
        assert "Koru" in html
        assert "Active mentions" in html and "Active fan-outs" in html
        assert f'href="/portal/brand/{env["koru"]}/elite' in html, "a card must open its brand"
        assert "Somebody Else" not in html


def test_the_landing_page_is_not_bucketed_by_month(env):
    """Asked for explicitly. The page carries no month control and no month heading — the
    per-brand card is the whole unit."""
    _seed(env)
    html = _client(env, admin=False).get("/portal/elite").get_data(as_text=True)
    body = html[html.index("Elite mentions"):]
    assert not re.search(r"\b(2026-1[01]|Nov 2026|Oct 2026)\b", body), \
        "a month leaked onto the landing page"
    assert "<select" not in body and 'type="month"' not in body


def test_a_client_reaches_elite_mentions_from_their_dashboard(env):
    """Two ways in, because a nav item alone is easy to miss: a panel on the dashboard and a
    link in the header on every page."""
    _seed(env)
    html = _client(env, admin=False).get("/portal/dashboard").get_data(as_text=True)
    # Checked inside <header>: the dashboard panel has a "View all" link to the same URL, so
    # "the string is somewhere on the page" passed with the nav item deleted.
    header = re.search(r"<header.*?</header>", html, re.S).group(0)
    assert 'href="/portal/elite"' in header, "no link to elite mentions in the header"
    assert "Elite mentions" in header
    assert f'href="/portal/brand/{env["koru"]}/elite"' in html, "no dashboard panel"


def test_the_dashboard_panel_is_absent_when_there_is_no_programme(env):
    """Nobody should meet an empty section. The header link stays — it is how an admin starts
    one — but the panel is dropped."""
    html = _client(env, admin=False).get("/portal/dashboard").get_data(as_text=True)
    assert f'href="/portal/brand/{env["koru"]}/elite"' not in html
    assert 'href="/portal/elite"' in html


# ── the switch ────────────────────────────────────────────────────────────────────────────────
def test_only_an_admin_can_pause(env):
    target, _child = _seed(env)
    c = _client(env, admin=False)
    assert c.post(f"/portal/elite/prompts/{target}/active",
                  data={"active": "0"}).status_code == 403
    d = _open(env["db_path"])
    try:
        assert d.elite_tree(env["koru"])[0]["active"] == 1
    finally:
        d.close()


def test_the_admin_can_mark_inactive_and_active_through_the_page(env):
    target, _child = _seed(env)
    c = _client(env, admin=True)
    q = _q(env, True)

    html = c.post(f"/portal/elite/prompts/{target}/active{q}",
                  data={"active": "0"}, follow_redirects=True).get_data(as_text=True)
    assert "Inactive" in html
    assert "Mark active" in html, "the button should now offer the other direction"
    d = _open(env["db_path"])
    try:
        assert d.elite_tree(env["koru"])[0]["active"] == 0
    finally:
        d.close()

    html = c.post(f"/portal/elite/prompts/{target}/active{q}",
                  data={"active": "1"}, follow_redirects=True).get_data(as_text=True)
    assert "Mark inactive" in html
    d = _open(env["db_path"])
    try:
        assert d.elite_tree(env["koru"])[0]["active"] == 1
    finally:
        d.close()


def test_an_inactive_prompt_and_its_mentions_stay_on_the_page_for_the_client(env):
    target, _child = _seed(env)
    d = _open(env["db_path"])
    d.elite_set_active(target, False)
    d.close()
    html = _client(env, admin=False).get(
        f"/portal/brand/{env['koru']}/elite").get_data(as_text=True)
    assert "best UX agency for clinical software" in html
    assert "https://reddit.com/a" in html, "a paused deliverable must not vanish on the client"
    # On the target's own summary line, not merely somewhere in the page: the fan-out's chip
    # carries the word "paused" in a tooltip and passed this on its own.
    summary = re.search(r"<summary>(.*?)</summary>", html, re.S).group(1)
    assert re.search(r'class="chip[^"]*"[^>]*>\s*Inactive\s*<', summary), \
        "the inactive target is not tagged as inactive"


def test_another_clients_prompt_cannot_be_paused(env):
    d = _open(env["db_path"])
    theirs = d.elite_add_prompt(env["theirs"], "their prompt")
    d.close()
    for admin in (False, True):
        c = _client(env, admin=admin)
        assert c.post(f"/portal/elite/prompts/{theirs}/active{_q(env, admin)}",
                      data={"active": "0"}).status_code == 404
    d = _open(env["db_path"])
    try:
        assert d.elite_tree(env["theirs"])[0]["active"] == 1
    finally:
        d.close()


def test_pausing_a_prompt_that_does_not_exist_is_a_404(env):
    c = _client(env, admin=True)
    assert c.post(f"/portal/elite/prompts/987654/active{_q(env, True)}",
                  data={"active": "0"}).status_code == 404


def test_the_landing_page_is_scoped_to_the_acting_client(env):
    """The page takes no brand in the URL, so the only thing standing between two clients is
    the client id the session resolves to."""
    _seed(env)
    d = _open(env["db_path"])
    pid = d.elite_add_prompt(env["theirs"], "their prompt")
    # With a mention, so the card survives FU308's "no mentions, no card" rule and the
    # assertion below is about scoping rather than about an empty brand.
    d.elite_add_mention(pid, "post", "https://reddit.com/theirs")
    d.close()
    html = _client(env, admin=False, as_client=env["other"]).get(
        "/portal/elite").get_data(as_text=True)
    assert "Koru" not in html and "Aster" not in html
    assert "Somebody Else" in html


def test_a_fan_outs_own_switch_still_offers_inactive_while_its_target_is(env):
    """The button follows the stored flag, not the effective one. Labelled from `eff_active`
    it would offer "Mark active" on a fan-out whose own flag was never touched, and pressing
    it would change nothing visible."""
    target, _child = _seed(env)
    c = _client(env, admin=True)
    q = _q(env, True)
    html = c.post(f"/portal/elite/prompts/{target}/active{q}",
                  data={"active": "0"}, follow_redirects=True).get_data(as_text=True)
    assert html.count("Mark active") == 1, "only the inactive target offers Mark active"
    assert html.count("Mark inactive") == 1, "the fan-out's own flag is still active"
