"""FU309 — adding and removing without reloading the page.

Every control on the elite page was an ordinary form POST, so each add and each remove cost a
full navigation: scroll position gone, every other card shut again. The fix is progressive
enhancement — the forms stay exactly as they were, and a script intercepts the submit, posts
the same form with fetch, and swaps in the `#elite-list` the server sends back. The server
does identical work either way; what is saved is the navigation.

The script itself is not under test here — no browser — so these tests pin the three things it
depends on, each of which would otherwise break silently:

  * THE HOOKS EXIST. `#elite-list` and `#elite-err` are present whether or not they have
    anything in them, and everything a write can change lives inside them.
  * THE RESPONSE IS SELF-SUFFICIENT. What the server returns after a write has to carry the
    result inside `#elite-list`, because that subtree is all the script copies.
  * EVERY FORM IS COVERED. The regex the script matches against is read out of the template
    and applied to every form the page renders, so a control added later cannot quietly fall
    outside the enhancement and start reloading the page again.

And the forms keep working with no JavaScript at all, which is also how the other elite tests
drive them — if that ever stops being true, those tests stop testing the real page.
"""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SKIP_BG", "1")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "templates", "portal", "elite.html")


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
    target = d.elite_add_prompt(brand, "target prompt")
    child = d.elite_add_prompt(brand, "clinical UX vs enterprise UX", parent_id=target)
    d.elite_add_mention(target, "post", "https://reddit.com/a", month="2026-11")
    d.close()
    return {"app": A, "db_path": db_path, "cid": cid, "brand": brand,
            "target": target, "child": child}


def _admin(env):
    c = env["app"].app.test_client()
    with c.session_transaction() as sess:
        sess["client_id"] = env["cid"]
        sess["user_email"] = "admin@example.com"
    return c


def _q(env):
    return f"?as={env['cid']}"


def _page(env):
    return _admin(env).get(
        f"/portal/brand/{env['brand']}/elite{_q(env)}").get_data(as_text=True)


def _inner(html, opening):
    """The contents of a container, found by counting `<div>` depth rather than by a lazy
    regex — the containers here hold dozens of nested divs, and `.*?</div>` stops at the
    first one, which made an earlier version of this helper return the page header."""
    start = html.index(opening) + len(opening)
    depth, i = 1, start
    for m in re.finditer(r"<div\b|</div>", html[start:]):
        depth += 1 if m.group(0) != "</div>" else -1
        if depth == 0:
            i = start + m.start()
            break
    else:
        raise AssertionError(f"{opening} is never closed")
    return html[start:i]


def _list_html(html):
    """The `#elite-list` subtree — all the script copies, so what is not in here is not
    what the operator sees after a write."""
    assert '<div id="elite-list">' in html, "#elite-list is missing from the page"
    return _inner(html, '<div id="elite-list">')


def _err_html(html):
    assert '<div id="elite-err">' in html, "#elite-err is missing from the page"
    return _inner(html, '<div id="elite-err">')


def _script_regex():
    """The script's own form matcher, translated to Python. Read from the template rather
    than copied, so the two cannot drift."""
    src = open(TEMPLATE, encoding="utf-8").read()
    m = re.search(r"var ELITE_FORM_RE = /(.*?)/;", src)
    assert m, "ELITE_FORM_RE is gone from the template — the script cannot match any form"
    return re.compile(m.group(1).replace("\\/", "/"))


# ── the hooks ─────────────────────────────────────────────────────────────────────────────────
def test_the_swap_hooks_are_always_present(env):
    html = _page(env)
    assert '<div id="elite-err">' in html
    assert '<div id="elite-list">' in html


def test_the_hooks_are_present_on_an_empty_page_too(env):
    """Both containers exist even with nothing in them. Rendered only when non-empty, the
    first write after a page load would find nothing to swap and silently do nothing."""
    d = _open_db(env["db_path"])
    d.elite_delete_prompt(env["target"])
    d.close()
    html = _page(env)
    assert '<div id="elite-err">' in html and '<div id="elite-list">' in html
    assert "No elite mentions yet" in _list_html(html), \
        "the empty state sits outside the swapped subtree"


def test_every_card_carries_its_id_so_open_state_survives_a_swap(env):
    html = _page(env)
    ids = re.findall(r'<details[^>]*data-prompt-id="(\d+)"', html)
    assert str(env["target"]) in ids and str(env["child"]) in ids, \
        "a card without an id is reopened from scratch on every write"


# ── the response the script copies ────────────────────────────────────────────────────────────
def test_an_added_mention_comes_back_inside_the_list(env):
    c = _admin(env)
    html = c.post(f"/portal/elite/prompts/{env['child']}/mentions{_q(env)}",
                  data={"kind": "comment", "url": "https://reddit.com/new", "month": "2026-12"},
                  follow_redirects=True).get_data(as_text=True)
    assert "https://reddit.com/new" in _list_html(html)


def test_a_removed_mention_is_gone_from_the_list(env):
    d = _open_db(env["db_path"])
    mid = d.elite_tree(env["brand"])[0]["mentions"][0]["id"]
    d.close()
    c = _admin(env)
    html = c.post(f"/portal/elite/mentions/{mid}/delete{_q(env)}",
                  follow_redirects=True).get_data(as_text=True)
    assert "https://reddit.com/a" not in _list_html(html)


def test_an_added_fan_out_comes_back_inside_the_list(env):
    c = _admin(env)
    html = c.post(f"/portal/brand/{env['brand']}/elite/prompts{_q(env)}",
                  data={"title": "second fan-out", "parent_id": str(env["target"])},
                  follow_redirects=True).get_data(as_text=True)
    assert "second fan-out" in _list_html(html)


def test_a_deleted_fan_out_is_gone_from_the_list(env):
    c = _admin(env)
    html = c.post(f"/portal/elite/prompts/{env['child']}/delete{_q(env)}",
                  follow_redirects=True).get_data(as_text=True)
    assert "clinical UX vs enterprise UX" not in _list_html(html)


def test_marking_inactive_comes_back_in_the_list(env):
    c = _admin(env)
    html = c.post(f"/portal/elite/prompts/{env['target']}/active{_q(env)}",
                  data={"active": "0"}, follow_redirects=True).get_data(as_text=True)
    assert "Inactive" in _list_html(html)


def test_a_validation_error_comes_back_in_the_error_box(env):
    """The one thing that is NOT in #elite-list. The script swaps both, and an error left
    outside either container would simply never appear."""
    c = _admin(env)
    html = c.post(f"/portal/elite/prompts/{env['target']}/mentions{_q(env)}",
                  data={"kind": "post", "url": "https://x/y", "month": "soonish"},
                  follow_redirects=True).get_data(as_text=True)
    assert "month must look like" in _err_html(html), \
        "the validation message is outside #elite-err"


def test_a_stale_error_is_cleared_by_the_next_write(env):
    """The script copies #elite-err whether or not it has content, so the container has to be
    empty on a clean page — otherwise an error sticks until the next full reload."""
    assert _err_html(_page(env)).strip() == "", \
        "#elite-err is not empty on a page with no error"


# ── coverage of the forms ─────────────────────────────────────────────────────────────────────
def test_every_form_on_the_page_is_one_the_script_intercepts(env):
    """The invariant that keeps this from rotting: add a control later with an action shaped
    differently and this fails rather than quietly reloading the page again."""
    rx = _script_regex()
    actions = re.findall(r'<form[^>]*\baction="([^"]+)"', _page(env))
    assert actions, "no forms on the page at all"
    missed = [a for a in actions if not rx.search(a)]
    assert not missed, f"the no-reload script does not match: {missed}"


def test_the_regex_does_not_swallow_the_rest_of_the_portal(env):
    """It is matched against every submitted form in the document, so it has to be specific.
    A regex that also caught the portal's other forms would hijack them into a swap of a
    list that is not even on the page."""
    rx = _script_regex()
    for other in ("/portal/account/password", "/portal/login", "/portal/month/2026-11/check-live",
                  f"/portal/brand/{env['brand']}/check-live", "/portal/check-live-all"):
        assert not rx.search(other), f"the script would hijack {other}"


def test_the_forms_still_work_with_no_javascript(env):
    """Progressive enhancement, and not only in principle: every other elite test drives
    these forms as plain POSTs, so if the no-JS path ever broke, those tests would be passing
    against a page no operator could use."""
    c = _admin(env)
    r = c.post(f"/portal/elite/prompts/{env['target']}/mentions{_q(env)}",
               data={"kind": "post", "url": "https://reddit.com/plain"})
    assert r.status_code in (301, 302), "the form no longer works without fetch"
    assert "/portal/brand/" in r.headers["Location"]
    d = _open_db(env["db_path"])
    try:
        urls = [m["url"] for m in d.elite_tree(env["brand"])[0]["mentions"]]
        assert "https://reddit.com/plain" in urls
    finally:
        d.close()


def test_the_confirm_dialogs_still_guard_the_deletes(env):
    """The script bails on a submit event that a declined confirm() already cancelled. If the
    inline confirms were dropped, a delete would go through on one click."""
    html = _page(env)
    for form in re.findall(r"<form[^>]*>", html):
        if "/delete" in form:
            assert "confirm(" in form, f"a delete form lost its confirmation: {form[:90]}"
