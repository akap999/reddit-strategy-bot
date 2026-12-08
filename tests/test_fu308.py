"""FU308 — the landing page carries only brands that have elite mentions, and every prompt
wears its state where the client can see it.

Three asks, each with a wrinkle:

  * NO EMPTY BRANDS on the landing page. A card reading zero tells a client nothing. The
    exception is the admin's own view, which keeps a card for a brand that has prompts but no
    mentions yet — the card is the way in to the page where mentions get added, and hiding it
    would leave a half-built programme reachable only from the brand page. That dead end is
    how FU307 started.
  * ACTIVE / INACTIVE is the vocabulary, replacing FU306's "pause". The flag and the routes
    were always `active`; it was only the buttons and the chip that said something else.
  * THE TAG IS FOR CLIENTS, and it shows in BOTH states. An inactive-only chip leaves the
    client unable to tell a maintained prompt from a page that forgot to draw the label.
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
    """Three brands on one client: one with mentions, one with a prompt but no mentions, one
    with nothing at all."""
    import app as A
    db_path = str(tmp_path / "portal.db")
    monkeypatch.setattr(A, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(A, "get_db", lambda: _open_db(db_path), raising=False)
    A.app.config["TESTING"] = True
    A.app.secret_key = "test"
    monkeypatch.setattr(A, "_auth_enabled", True, raising=False)

    d = _open_db(db_path)
    sub = d.ensure_live_subreddit("testsub")
    stocked = d.add_brand(sub["id"], "Stocked", context="c")
    started = d.add_brand(sub["id"], "Started", context="c")
    bare = d.add_brand(sub["id"], "Bare", context="c")
    cid = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('Acme', 'x')").lastrowid
    for b in (stocked, started, bare):
        d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)",
                       (cid, b))
    d.conn.commit()
    target = d.elite_add_prompt(stocked, "target prompt")
    child = d.elite_add_prompt(stocked, "fan-out prompt", parent_id=target)
    d.elite_add_mention(target, "post", "https://reddit.com/a", month="2026-11")
    d.elite_add_mention(child, "comment", "https://reddit.com/b", month="2026-10")
    d.elite_add_prompt(started, "a prompt with nothing under it yet")
    d.close()
    return {"app": A, "db_path": db_path, "cid": cid,
            "stocked": stocked, "started": started, "bare": bare,
            "target": target, "child": child}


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


def _card_brand_ids(html):
    """The brand ids that got a CARD, which is what this follow-up is about.

    Not every link to a brand's elite page is a card: FU312 added an admin-only "Not set up
    yet" list of the brands with no prompt at all, whose whole job is to be a link to a page
    that has no card. Matching the card's own class keeps these tests measuring the filter
    and not the number of links on the page.
    """
    return set(re.findall(r'href="/portal/brand/(\d+)/elite[^"]*" class="stat-card', html))


# ── which brands get a card ───────────────────────────────────────────────────────────────────
def test_a_client_sees_only_brands_that_have_elite_mentions(env):
    html = _get(env, "/portal/elite", admin=False)
    assert "Stocked" in html
    assert "Started" not in html, "a brand with no mentions should not get a card"
    assert "Bare" not in html


def test_an_admin_keeps_a_card_for_a_brand_they_have_started(env):
    """Otherwise the only route to a half-built programme is the brand page, and the page
    where mentions are added becomes unreachable from the landing page that lists it."""
    html = _get(env, "/portal/elite", admin=True)
    assert "Stocked" in html and "Started" in html
    cards = _card_brand_ids(html)
    assert str(env["bare"]) not in cards, \
        "a brand with nothing at all is still not a card (FU312 lists it to set up instead)"
    assert str(env["started"]) in cards, \
        "the started brand's card must open its page"


def test_the_dashboard_panel_picks_the_same_brands(env):
    """One rule, used in both places: a brand on the dashboard panel but missing from the
    landing page (or the reverse) reads as a bug in whichever page you saw second."""
    for admin in (False, True):
        home = _get(env, "/portal/elite", admin=admin)
        dash = _get(env, "/portal/dashboard", admin=admin)
        home_cards, dash_cards = _card_brand_ids(home), _card_brand_ids(dash)
        for key in ("stocked", "started", "bare"):
            bid = str(env[key])
            assert (bid in home_cards) == (bid in dash_cards), \
                f"{key} has a card on one page and not the other (admin={admin})"
        assert str(env["stocked"]) in dash_cards, "the panel rendered nothing"


def test_a_client_with_nothing_maintained_gets_the_empty_state(env):
    """Three brands, none with mentions, and the page must not be a row of zeroes."""
    d = _open_db(env["db_path"])
    d.elite_delete_prompt(env["target"])
    d.close()
    html = _get(env, "/portal/elite", admin=False)
    assert "Nothing here yet" in html
    assert "Stocked" not in html and "Started" not in html


def test_the_counts_on_a_card_are_unchanged_by_the_filter(env):
    """Stocked has one target and one fan-out, with one post and one comment between them.
    Since FU310 the two tiles count PROMPTS, so both read 1, and the two posts and comments
    are the footer line — asserted here so a filter change cannot quietly zero the card."""
    html = _get(env, "/portal/elite", admin=False)
    nums = re.findall(r'tabular-nums;">(\d+)</div>', html)
    assert nums[:2] == ["1", "1"], "1 active target prompt, 1 active fan-out for Stocked"
    assert "2 posts &amp; comments" in html


# ── the vocabulary and the tag ────────────────────────────────────────────────────────────────
def test_an_active_prompt_is_tagged_active_for_the_client(env):
    """Both states tagged. With a tag on the inactive case only, a client cannot tell a
    maintained prompt from a missing label."""
    html = _get(env, f"/portal/brand/{env['stocked']}/elite", admin=False)
    summary = re.search(r"<summary>(.*?)</summary>", html, re.S).group(1)
    assert "target prompt" in summary
    assert re.search(r'class="chip[^"]*"[^>]*>\s*Active\s*<', summary), \
        "an active target prompt carries no state tag"


def test_an_inactive_prompt_is_tagged_inactive_for_the_client(env):
    d = _open_db(env["db_path"])
    d.elite_set_active(env["target"], False)
    d.close()
    html = _get(env, f"/portal/brand/{env['stocked']}/elite", admin=False)
    summary = re.search(r"<summary>(.*?)</summary>", html, re.S).group(1)
    assert re.search(r'class="chip[^"]*"[^>]*>\s*Inactive\s*<', summary)
    assert not re.search(r'class="chip[^"]*"[^>]*>\s*Active\s*<', summary), \
        "the same prompt is tagged both ways"


def test_a_fan_out_is_tagged_too(env):
    html = _get(env, f"/portal/brand/{env['stocked']}/elite", admin=False)
    start = html.index('<details class="mt-5 pl-4')
    card = html[start:html.index("</details>", start)]
    assert re.search(r'class="chip[^"]*"[^>]*>\s*Active\s*<', card)


def test_the_page_no_longer_talks_about_pausing(env):
    """The ask was for active/inactive wording. Half-renamed is worse than either: the client
    would see "Inactive" on the tag and the admin "Resume prompt" on the button.

    Run with something inactive, because several of the strings that said "paused" only
    render in that state — the brand card's own footer line among them, which survived this
    test until the fixture stopped being all-active.
    """
    d = _open_db(env["db_path"])
    d.elite_set_active(env["child"], False)
    d.close()
    for admin in (False, True):
        for path in ("/portal/elite", f"/portal/brand/{env['stocked']}/elite",
                     "/portal/dashboard"):
            html = _get(env, path, admin=admin)
            body = html[html.index("<body"):]
            assert not re.search(r"\bpaused?\b", body, re.I), f"{path} still says pause"


def test_the_admin_switch_says_mark_inactive(env):
    html = _get(env, f"/portal/brand/{env['stocked']}/elite", admin=True)
    assert "Mark inactive" in html
    assert "Mark active" not in html, "nothing is inactive yet"
    d = _open_db(env["db_path"])
    d.elite_set_active(env["target"], False)
    d.close()
    html = _get(env, f"/portal/brand/{env['stocked']}/elite", admin=True)
    assert "Mark active" in html


def test_a_client_cannot_see_the_switch(env):
    """The tag is for everyone; the switch is not."""
    html = _get(env, f"/portal/brand/{env['stocked']}/elite", admin=False)
    assert "Mark inactive" not in html and "Mark active" not in html
    assert "/active" not in html
