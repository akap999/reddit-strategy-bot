"""FU310 — one prompt is one elite mention, so the card's headline counts prompts.

Reported from the live dashboard: a brand with two prompts, both active, showed "7 active
mentions". Nothing was miscounted — the tile was counting the posts and comments attached to
those prompts, and there were seven of them. The vocabulary was the bug. An elite mention is a
PROMPT we maintain; the posts and comments under it are the links that win it.

So the two tiles now count prompts and are disjoint — target prompts under "Active mentions",
fan-out prompts under "Active fan-outs" — and together they are every prompt on the brand's
page. The posts and comments keep their count, in the footer line, where it informs without
being mistaken for the headline.

What these tests defend, in the order the mistake could come back:

  * THE HEADLINE IS NOT THE LINK COUNT. The fixture reproduces the report (two prompts, seven
    links) so a regression reads "7" again and fails here.
  * THE TILES DO NOT OVERLAP. Target + fan-out is every prompt, counted once each; a tile
    counting all prompts would double-count the fan-outs sitting beside it.
  * THE LINKS ARE STILL THERE. Moving a number off the headline is not the same as deleting
    it, and the posts and comments are the evidence the mention exists.
  * THE FIELDS ARE NAMED WHAT THE TEMPLATE READS. An undefined variable in Jinja renders as
    an empty string, not an error — a rename on one side only would silently blank the tile.
"""
import os
import re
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
    """The reported shape: TWO prompts, both active, with SEVEN posts and comments between
    them. Plus a brand with a prompt and nothing attached, for the admin's own card."""
    import app as A
    db_path = str(tmp_path / "portal.db")
    monkeypatch.setattr(A, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(A, "get_db", lambda: _open(db_path), raising=False)
    A.app.config["TESTING"] = True
    A.app.secret_key = "test"
    monkeypatch.setattr(A, "_auth_enabled", True, raising=False)

    d = _open(db_path)
    sub = d.ensure_live_subreddit("testsub")
    stocked = d.add_brand(sub["id"], "Stocked", context="c")
    started = d.add_brand(sub["id"], "Started", context="c")
    cid = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('Acme', 'x')").lastrowid
    for b in (stocked, started):
        d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)",
                       (cid, b))
    d.conn.commit()
    first = d.elite_add_prompt(stocked, "best UX agency for clinical software")
    second = d.elite_add_prompt(stocked, "healthcare product design consultancies")
    for i in range(4):
        d.elite_add_mention(first, "comment", f"https://reddit.com/first-{i}", month="2026-11")
    for i in range(3):
        d.elite_add_mention(second, "post", f"https://reddit.com/second-{i}", month="2026-10")
    d.elite_add_prompt(started, "a prompt with nothing attached yet")
    d.close()
    return {"app": A, "db_path": db_path, "cid": cid, "stocked": stocked, "started": started,
            "first": first, "second": second}


def _client(env, *, admin):
    c = env["app"].app.test_client()
    with c.session_transaction() as sess:
        sess["client_id"] = env["cid"]
        if admin:
            sess["user_email"] = "admin@example.com"
    return c


def _get(env, path, *, admin):
    sep = "&" if "?" in path else "?"
    url = f"{path}{sep}as={env['cid']}" if admin else path
    return _client(env, admin=admin).get(url).get_data(as_text=True)


def _card(html, name):
    """One brand's card, sliced from its own `<a>` — the landing page holds several, and a
    regex over the whole page would happily read a number out of the wrong one."""
    start = html.index(f">{name}</div>")
    start = html.rindex("<a ", 0, start)
    return html[start:html.index("</a>", start)]


def _tiles(card):
    return re.findall(r'tabular-nums;">(\d+)</div>', card)


# ── the headline ──────────────────────────────────────────────────────────────────────────────
def test_the_headline_counts_prompts_and_not_posts_and_comments(env):
    """The report itself. Two prompts, seven links: the tile reads 2."""
    card = _card(_get(env, "/portal/elite", admin=False), "Stocked")
    assert _tiles(card)[0] == "2", \
        "the active-mentions tile is counting posts and comments again"
    assert "7" not in _tiles(card), "a link count leaked into a tile"


def test_the_card_agrees_with_the_db_helper(env):
    d = _open(env["db_path"])
    try:
        card = next(c for c in d.elite_brand_cards(env["cid"]) if c["name"] == "Stocked")
        assert card["targets_active"] == 2, "two active prompts"
        assert card["links_active"] == 7 and card["links_total"] == 7, \
            "the posts and comments are still counted, just not as the headline"
    finally:
        d.close()


def test_an_inactive_prompt_drops_out_of_the_headline(env):
    d = _open(env["db_path"])
    d.elite_set_active(env["second"], False)
    d.close()
    card = _card(_get(env, "/portal/elite", admin=False), "Stocked")
    assert _tiles(card)[0] == "1", "an inactive prompt is not an active mention"
    assert "1 prompt inactive" in card, "the card does not say anything is inactive"


def test_a_prompt_with_nothing_attached_is_still_one_mention(env):
    """Literally what was asked: the count is of prompts marked active, with no hidden "and
    it has links" qualifier — a prompt reading 0 would send the admin looking for a bug."""
    card = _card(_get(env, "/portal/elite", admin=True), "Started")
    assert _tiles(card)[0] == "1"
    assert "0 posts &amp; comments" in card, "the empty link count should still be honest"


# ── the two tiles together ────────────────────────────────────────────────────────────────────
def test_the_two_tiles_are_disjoint_and_cover_every_prompt(env):
    """A fan-out must be counted once, under fan-outs. A headline counting ALL prompts would
    add it twice on one card."""
    d = _open(env["db_path"])
    kid = d.elite_add_prompt(env["stocked"], "clinical UX vs enterprise UX",
                             parent_id=env["first"])
    d.elite_add_mention(kid, "comment", "https://reddit.com/kid")
    card = next(c for c in d.elite_brand_cards(env["cid"]) if c["name"] == "Stocked")
    try:
        assert card["targets_active"] == 2, "the fan-out was counted as a target as well"
        assert card["fanouts_active"] == 1
        total = d.conn.execute(
            "SELECT COUNT(*) FROM elite_prompts WHERE brand_id = ? AND active = 1",
            (env["stocked"],)).fetchone()[0]
        assert card["targets_active"] + card["fanouts_active"] == total == 3
    finally:
        d.close()
    html = _card(_get(env, "/portal/elite", admin=False), "Stocked")
    assert _tiles(html)[:2] == ["2", "1"]


def test_a_fan_out_under_an_inactive_target_counts_in_neither_tile(env):
    """FU306's effective-active rule, re-asserted against the new headline: the tiles changed
    what they count, and a rewrite of them could easily have dropped it."""
    d = _open(env["db_path"])
    d.elite_add_prompt(env["stocked"], "a fan-out", parent_id=env["first"])
    d.elite_set_active(env["first"], False)
    try:
        card = next(c for c in d.elite_brand_cards(env["cid"]) if c["name"] == "Stocked")
        assert card["targets_active"] == 1 and card["fanouts_active"] == 0
        assert card["fanouts_total"] == 1, "nothing was deleted"
    finally:
        d.close()
    # And the footer counts both of them: the target itself and the fan-out it carries down
    # with it. A line that counted only one level would read "1" here.
    assert "2 prompts inactive" in _card(
        _get(env, "/portal/elite", admin=False), "Stocked")


# ── the links keep their number ───────────────────────────────────────────────────────────────
def test_the_posts_and_comments_are_on_the_card_as_a_detail(env):
    card = _card(_get(env, "/portal/elite", admin=False), "Stocked")
    footer = card[card.index("border-t"):]
    assert "7 posts &amp; comments" in footer, \
        "the link count was dropped rather than moved"
    assert "7" not in _tiles(card)


def test_one_link_is_not_pluralised(env):
    d = _open(env["db_path"])
    d.conn.execute("DELETE FROM elite_mentions WHERE id NOT IN "
                   "(SELECT MIN(id) FROM elite_mentions)")
    d.conn.commit()
    d.close()
    card = _card(_get(env, "/portal/elite", admin=False), "Stocked")
    assert "1 post or comment" in card
    assert "1 posts" not in card


def test_the_brand_page_says_what_its_own_total_counts(env):
    """The card says 2 and the page it opens lists 7 links. The page therefore has to name
    what its number is, or the two read as a contradiction."""
    html = _get(env, f"/portal/brand/{env['stocked']}/elite", admin=False)
    head = html[:html.index('id="elite-list"')]
    assert "7 posts &amp; comments in total" in head, \
        "the brand page's total is unlabelled again"


# ── the two places the card is drawn ──────────────────────────────────────────────────────────
def test_the_dashboard_panel_shows_the_same_numbers(env):
    """One partial, two pages — but the dashboard passes its own variable into it, and that
    mismatch has silently blanked this panel once already (FU306)."""
    for admin in (False, True):
        home = _tiles(_card(_get(env, "/portal/elite", admin=admin), "Stocked"))
        dash = _tiles(_card(_get(env, "/portal/dashboard", admin=admin), "Stocked"))
        assert home[:2] == dash[:2] == ["2", "0"], f"home={home} dash={dash} admin={admin}"


def test_the_template_reads_fields_the_helper_actually_returns(env):
    """Jinja renders an unknown variable as an empty string, so a half-finished rename shows
    a blank tile and no error anywhere. Checked against the helper's own keys."""
    d = _open(env["db_path"])
    try:
        keys = set(d.elite_brand_cards(env["cid"])[0])
    finally:
        d.close()
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "templates", "portal", "_elite_cards.html"),
               encoding="utf-8").read()
    used = set(re.findall(r"\bc\.([a-z_]+)\b", src))
    assert used, "the card template reads no fields at all"
    assert used <= keys, f"the template reads fields the helper does not return: {used - keys}"
