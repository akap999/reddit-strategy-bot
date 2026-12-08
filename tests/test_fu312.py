"""FU312 — a brand with no elite programme yet needs a way in, and until now it had none.

THE DEAD END. Adding the first target prompt happens on `/portal/brand/<id>/elite`, and
every link to that page was conditional on the brand already having something:

  * the elite landing page drops a card with nothing on it (FU308), and
  * the dashboard's By Brand grid is built from REPORTED COMMENTS, so a brand nobody has
    reported on yet has no card there either — and the brand page is where the
    "★ Elite mentions" button lives.

So for a brand-new client the page that starts a programme was reachable only by typing its
URL, while the empty state cheerfully pointed at a dashboard button that did not exist. The
fix is an admin-only "Not set up yet" list on the landing page.

WHAT IT IS NOT. Not a card: a card carries counts, and these brands have none to carry —
FU308 removed those on purpose and this must not put them back. Not for clients either,
since only an admin can add a prompt.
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
    """A client whose three brands cover every state: one maintained, one started but with no
    links yet, one untouched. No brand has a reported comment, which is the point — that is
    what keeps them off the dashboard."""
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
    fresh = d.add_brand(sub["id"], "Freshbrand", context="c")
    cid = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('NewCo', 'x')").lastrowid
    for b in (stocked, started, fresh):
        d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)",
                       (cid, b))
    # Another client's brand, to prove the list is scoped like every other portal query.
    other_cid = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('NotOurs', 'x')").lastrowid
    theirs = d.add_brand(sub["id"], "Theirbrand", context="c")
    d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)",
                   (other_cid, theirs))
    d.conn.commit()
    target = d.elite_add_prompt(stocked, "target prompt")
    d.elite_add_mention(target, "post", "https://reddit.com/a", month="2026-11")
    d.elite_add_prompt(started, "a prompt with nothing under it yet")
    d.close()
    return {"app": A, "db_path": db_path, "cid": cid, "stocked": stocked,
            "started": started, "fresh": fresh, "theirs": theirs, "target": target}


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


def _setup_links(html):
    """The brand ids offered in the "Not set up yet" block, and only those — the cards link
    to the same page, so matching bare hrefs would pass on the cards alone."""
    block = re.search(r"Not set up yet(.*?)</div>\s*</div>", html, re.S)
    if not block:
        return set()
    return set(re.findall(r'href="/portal/brand/(\d+)/elite', block.group(1)))


def _card_brand_ids(html):
    return set(re.findall(r'href="/portal/brand/(\d+)/elite[^"]*" class="stat-card', html))


# ── the way in exists ─────────────────────────────────────────────────────────────────────────
def test_an_admin_can_reach_a_brand_that_has_nothing_yet(env):
    """The whole follow-up in one line: Freshbrand has no prompt, no link and no reported
    comment, and the landing page must still offer a way to open it."""
    html = _get(env, "/portal/elite", admin=True)
    assert str(env["fresh"]) in _setup_links(html)
    assert "Freshbrand" in html


def test_the_link_goes_to_the_page_that_adds_the_first_prompt(env):
    """Following it has to land on a page with the add form on it, or the list is decoration."""
    page = _client(env, admin=True).get(
        f"/portal/brand/{env['fresh']}/elite?as={env['cid']}").get_data(as_text=True)
    assert f'action="/portal/brand/{env["fresh"]}/elite/prompts' in page, \
        "the brand's elite page must carry the add-target-prompt form"


def test_a_brand_with_no_reported_comment_is_on_no_other_page(env):
    """Why the list has to be on THIS page. The dashboard is built from reported comments, so
    it cannot be the answer — if this ever stops being true the list could move, but it must
    not be deleted on the assumption that the dashboard covers it."""
    dash = _get(env, "/portal/dashboard", admin=True)
    assert f'/portal/brand/{env["fresh"]}/elite' not in dash
    assert f'/portal/brand/{env["fresh"]}"' not in dash


# ── who sees it, and what it is not ───────────────────────────────────────────────────────────
def test_a_client_never_sees_the_setup_list(env):
    """A client cannot add a prompt, so the list would be a row of brands whose only content
    is that we have not started on them — which is what FU308 took off this page."""
    html = _get(env, "/portal/elite", admin=False)
    assert "Not set up yet" not in html
    assert "Freshbrand" not in html


def test_a_started_brand_is_not_listed_twice(env):
    """Started has a prompt but no links, so FU308 already gives it an admin card. Listing it
    here as well would be two entries to one page."""
    html = _get(env, "/portal/elite", admin=True)
    assert str(env["started"]) in _card_brand_ids(html)
    assert str(env["started"]) not in _setup_links(html)


def test_a_maintained_brand_is_not_listed(env):
    html = _get(env, "/portal/elite", admin=True)
    assert str(env["stocked"]) not in _setup_links(html)


def test_the_setup_list_is_not_a_card(env):
    """FU308 removed cards of zeroes on purpose. The counts must not come back under a new
    heading."""
    html = _get(env, "/portal/elite", admin=True)
    assert str(env["fresh"]) not in _card_brand_ids(html)


def test_the_list_is_scoped_to_the_client(env):
    """Another client's unstarted brand is still another client's."""
    html = _get(env, "/portal/elite", admin=True)
    assert str(env["theirs"]) not in _setup_links(html)
    assert "Theirbrand" not in html


# ── the page still reads right in every state ─────────────────────────────────────────────────
def test_the_cards_survive_alongside_the_list(env):
    """The two have to coexist: a client part-way through setup has both."""
    html = _get(env, "/portal/elite", admin=True)
    assert str(env["stocked"]) in _card_brand_ids(html)
    assert str(env["fresh"]) in _setup_links(html)
    assert "Nothing here yet" not in html


def test_a_client_with_nothing_started_gets_the_list_instead_of_the_empty_state(env):
    """The admin's first visit for a new client: no cards at all, so the list IS the page.
    Leaving the old empty state here would send them to a dashboard button that is not there."""
    d = _open_db(env["db_path"])
    d.elite_delete_prompt(env["target"])
    for pid in [r["id"] for r in d.conn.execute(
            "SELECT id FROM elite_prompts").fetchall()]:
        d.elite_delete_prompt(pid)
    d.close()
    html = _get(env, "/portal/elite", admin=True)
    assert "Nothing here yet" not in html
    assert _setup_links(html) == {str(env["stocked"]), str(env["started"]),
                                  str(env["fresh"])}


def test_a_client_with_no_brands_at_all_still_gets_the_empty_state(env):
    """The empty state is not dead code — it is what a client with nothing to start on sees,
    and an admin looking at one must not get an empty panel with a heading."""
    d = _open_db(env["db_path"])
    d.conn.execute("DELETE FROM client_brands WHERE client_id = ?", (env["cid"],))
    d.conn.commit()
    d.close()
    for admin in (False, True):
        html = _get(env, "/portal/elite", admin=admin)
        assert "Nothing here yet" in html, f"admin={admin}"
        assert "Not set up yet" not in html, f"admin={admin}"


def test_the_admin_view_is_carried_through_the_link(env):
    """Without ?as= the link drops the admin out of the client they are looking at, which is
    the bug FU307 had to fix on the other elite links."""
    html = _get(env, "/portal/elite", admin=True)
    assert f'href="/portal/brand/{env["fresh"]}/elite?as={env["cid"]}"' in html


def test_the_setup_list_is_not_a_form(env):
    """FU309's script intercepts form submits on this page and swaps the response in. These
    are navigations, so they must stay plain links."""
    html = _get(env, "/portal/elite", admin=True)
    for form in re.findall(r"<form[^>]*>", html):
        assert "/elite'" not in form and 'action="/portal/brand' not in form


# ── the helper itself ─────────────────────────────────────────────────────────────────────────────
def test_the_helper_is_the_complement_of_the_card_filter(env):
    """THE INVARIANT. An admin sees every brand either as a card or as a way to start one,
    never both and never neither. Written as the complement for exactly this reason: a rule
    of its own about prompt counts would be a second place for FU308's rule to be restated,
    and the two would drift."""
    import app as A
    cards = [{"id": 1, "name": "no prompts", "targets_total": 0, "fanouts_total": 0,
              "links_total": 0},
             {"id": 2, "name": "prompt, no links", "targets_total": 1, "fanouts_total": 0,
              "links_total": 0},
             {"id": 3, "name": "maintained", "targets_total": 2, "fanouts_total": 3,
              "links_total": 9},
             {"id": 4, "name": "orphan fan-out only", "targets_total": 0, "fanouts_total": 1,
              "links_total": 0}]
    carded = [c["id"] for c in A._elite_visible_cards(cards, True)]
    startable = [b["id"] for b in A._elite_startable_brands(cards, True)]
    assert not set(carded) & set(startable), "a brand is listed twice"
    assert sorted(carded + startable) == [1, 2, 3, 4], "a brand is listed nowhere"
    assert A._elite_startable_brands(cards, False) == []


def test_a_brand_with_a_prompt_but_no_links_belongs_to_the_cards(env):
    """FU308's deliberate exception. It already has a way in, so it must be on the card side
    of the split."""
    import app as A
    cards = [{"id": 2, "name": "prompt, no links", "targets_total": 1, "fanouts_total": 0,
              "links_total": 0}]
    assert [c["id"] for c in A._elite_visible_cards(cards, True)] == [2]
    assert A._elite_startable_brands(cards, True) == []


def test_an_orphaned_fan_out_is_still_reachable(env):
    """A brand left holding only a fan-out whose parent was deleted gets no card, because the
    card filter counts targets. It therefore has to land in the setup list, or it is the same
    dead end wearing a different hat."""
    import app as A
    cards = [{"id": 1, "name": "orphan only", "targets_total": 0, "fanouts_total": 1,
              "links_total": 0}]
    assert A._elite_visible_cards(cards, True) == []
    assert [b["id"] for b in A._elite_startable_brands(cards, True)] == [1]


def test_the_order_is_the_order_of_the_brands(env):
    """db.elite_brand_cards sorts by name and the list must not reshuffle it — brands that
    move between visits read as a different set of brands."""
    d = _open_db(env["db_path"])
    for pid in [r["id"] for r in d.conn.execute("SELECT id FROM elite_prompts").fetchall()]:
        d.elite_delete_prompt(pid)
    d.close()
    html = _get(env, "/portal/elite", admin=True)
    block = re.search(r"Not set up yet(.*?)</div>\s*</div>", html, re.S).group(1)
    assert re.findall(r"([A-Za-z]+)</a>", block) == ["Freshbrand", "Started", "Stocked"]
