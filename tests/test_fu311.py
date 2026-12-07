"""FU311 — elite mentions as a CSV, per brand or across every brand a client has.

The ask was an export with a DEFINED STRUCTURE: target prompts, their fan-out prompts, and
the links under each, brand by brand. So the shape is the thing under test here, not merely
that a file comes back:

  * ONE ROW PER LINK, carrying its prompt. The target prompt is in every row; the fan-out
    columns are filled only when the link hangs on a fan-out. Flattening it the other way —
    a row per prompt with the links crammed into one cell — is not something a spreadsheet
    can filter or pivot, which is the whole reason to export.
  * A PROMPT WITH NO LINKS STILL GETS A ROW. A target we are maintaining but have not won
    yet would otherwise be missing from the file entirely, and read as dropped.
  * THE ORDER IS THE PAGE'S ORDER, so the file can be checked against the page it came from.
  * `counts_as_active` IS THE EFFECTIVE FLAG. A fan-out under an inactive target reads "no"
    while its own column still says what its own switch is set to — the distinction FU306
    exists to make, and the one most easily lost in a flattening.
  * THE HEADER CANNOT DRIFT FROM THE ROWS. Both come from db.ELITE_EXPORT_COLUMNS; a file
    whose columns are all one out still looks plausible, which is worse than no file.

Scope is the other half: the export reaches exactly as far as the page that offers it, which
is tested through the routes rather than the helper.
"""
import csv
import io
import os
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
    """Two brands on one client, plus another client's brand to try to reach.

    Koru carries every shape the file has to handle at once: a target with two links, a
    fan-out with one, an inactive fan-out, and a target with nothing attached.
    """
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
        "INSERT INTO clients (name, password_hash) VALUES ('Acme Health', 'x')").lastrowid
    other = d.conn.execute(
        "INSERT INTO clients (name, password_hash) VALUES ('Other', 'x')").lastrowid
    for c_, b in ((cid, koru), (cid, aster), (other, theirs)):
        d.conn.execute("INSERT INTO client_brands (client_id, brand_id) VALUES (?, ?)", (c_, b))
    d.conn.commit()

    target = d.elite_add_prompt(koru, "best UX agency for clinical software")
    child = d.elite_add_prompt(koru, "clinical UX vs enterprise UX", parent_id=target)
    paused = d.elite_add_prompt(koru, "EHR-adjacent design partners", parent_id=target)
    empty = d.elite_add_prompt(koru, "healthcare design consultancies 2026")
    d.elite_add_mention(target, "post", "https://reddit.com/a", label="vetting thread",
                        published_at="2026-11-04", month="2026-11", upvotes=1204)
    d.elite_add_mention(target, "comment", "https://reddit.com/b", month="2026-10")
    d.elite_add_mention(child, "comment", "https://reddit.com/c", month="2026-09", upvotes=12)
    d.elite_add_mention(paused, "post", "https://reddit.com/d", month="2026-08")
    d.elite_add_prompt(aster, "a prompt on the other brand")
    # The other client's brand is given a real programme on purpose: with nothing under it,
    # an export that forgot to scope by client still came back looking correct, and the
    # scope test below passed against a route reading every brand in the database.
    theirs_prompt = d.elite_add_prompt(theirs, "a prompt that is none of our business")
    d.elite_add_mention(theirs_prompt, "post", "https://reddit.com/not-ours")
    d.elite_set_active(paused, False)
    d.close()
    return {"app": A, "db_path": db_path, "cid": cid, "other": other, "koru": koru,
            "aster": aster, "theirs": theirs, "target": target, "child": child,
            "paused": paused, "empty": empty}


def _client(env, *, admin, as_client=None):
    c = env["app"].app.test_client()
    with c.session_transaction() as sess:
        sess["client_id"] = as_client or env["cid"]
        if admin:
            sess["user_email"] = "admin@example.com"
    return c


def _fetch(env, path, *, admin=True):
    sep = "&" if "?" in path else "?"
    url = f"{path}{sep}as={env['cid']}" if admin else path
    return _client(env, admin=admin).get(url)


def _rows(resp):
    """Parsed back out with a real CSV reader, so quoting and escaping are exercised rather
    than assumed — a substring check on the raw body passes on a file no reader can open."""
    body = resp.get_data(as_text=True)
    assert body.startswith("﻿"), "no BOM: Excel will mangle every accented character"
    return list(csv.DictReader(io.StringIO(body[1:])))


def _cols():
    from db import ELITE_EXPORT_COLUMNS
    return list(ELITE_EXPORT_COLUMNS)


# ── the structure ─────────────────────────────────────────────────────────────────────────────
def test_the_header_is_the_defined_column_list(env):
    body = _fetch(env, f"/portal/brand/{env['koru']}/elite.csv").get_data(as_text=True)
    assert next(csv.reader(io.StringIO(body[1:]))) == _cols()


def test_the_rows_carry_every_defined_column(env):
    """A row dict missing a key would be written as a blank cell and shift nothing, so the
    helper is checked against the same list the header comes from."""
    d = _open(env["db_path"])
    try:
        rows = d.elite_export_rows([env["koru"]])
    finally:
        d.close()
    assert rows and all(list(r) == _cols() for r in rows), \
        "a row's keys differ from the header, in name or in order"


def test_a_link_row_names_its_target_prompt(env):
    rows = _rows(_fetch(env, f"/portal/brand/{env['koru']}/elite.csv"))
    row = next(r for r in rows if r["url"] == "https://reddit.com/a")
    assert row["brand"] == "Koru"
    assert row["target_prompt"] == "best UX agency for clinical software"
    assert row["fan_out_prompt"] == "", "a link on the target must not claim a fan-out"
    assert row["type"] == "post"
    assert row["label"] == "vetting thread"
    assert row["upvotes"] == "1204" and row["month"] == "2026-11"
    assert row["published"] == "2026-11-04"
    assert row["counts_as_active"] == "yes"


def test_a_fan_out_link_names_both_prompts(env):
    """The column that makes the file readable: without the target on the fan-out's rows,
    sorting by prompt scatters a programme across the sheet."""
    rows = _rows(_fetch(env, f"/portal/brand/{env['koru']}/elite.csv"))
    row = next(r for r in rows if r["url"] == "https://reddit.com/c")
    assert row["target_prompt"] == "best UX agency for clinical software"
    assert row["fan_out_prompt"] == "clinical UX vs enterprise UX"
    assert row["fan_out_status"] == "Active"


def test_a_prompt_with_no_links_still_gets_a_row(env):
    rows = _rows(_fetch(env, f"/portal/brand/{env['koru']}/elite.csv"))
    row = next((r for r in rows
                if r["target_prompt"] == "healthcare design consultancies 2026"), None)
    assert row, "a target with nothing attached is missing from the export"
    assert row["url"] == "" and row["type"] == "" and row["link_id"] == ""
    assert row["prompt_id"] == str(env["empty"]), "the row cannot say which prompt it is"
    assert row["counts_as_active"] == "yes", "it is still being maintained"


def test_an_empty_brand_exports_a_header_and_nothing_else(env):
    d = _open(env["db_path"])
    d.elite_delete_prompt(env["target"])
    d.elite_delete_prompt(env["empty"])
    d.close()
    resp = _fetch(env, f"/portal/brand/{env['koru']}/elite.csv")
    assert resp.status_code == 200
    assert _rows(resp) == [], "rows came back for a brand with no prompts"
    assert resp.get_data(as_text=True)[1:].startswith("brand,"), "the header was dropped too"


# ── the order ─────────────────────────────────────────────────────────────────────────────────
def test_the_file_reads_in_the_same_order_as_the_page(env):
    """Target, its own links, then each fan-out with its links underneath — and an inactive
    prompt last, exactly as the page sorts it."""
    rows = _rows(_fetch(env, f"/portal/brand/{env['koru']}/elite.csv"))
    shape = [(r["target_prompt"][:4], r["fan_out_prompt"][:4], r["url"][-1:]) for r in rows]
    assert shape == [
        ("best", "", "a"),          # the target's own links first
        ("best", "", "b"),
        ("best", "clin", "c"),      # then the active fan-out
        ("best", "EHR-", "d"),      # then the inactive one, sunk below it
        ("heal", "", ""),           # then the next target, which has nothing attached
    ], shape


# ── active, and effectively active ────────────────────────────────────────────────────────────
def test_an_inactive_fan_out_is_marked_inactive_and_counts_as_no(env):
    rows = _rows(_fetch(env, f"/portal/brand/{env['koru']}/elite.csv"))
    row = next(r for r in rows if r["url"] == "https://reddit.com/d")
    assert row["fan_out_status"] == "Inactive"
    assert row["counts_as_active"] == "no"
    assert row["target_status"] == "Active", "its target is still being maintained"


def test_a_fan_out_under_an_inactive_target_keeps_its_own_status(env):
    """The FU306 distinction, which a flattening is the easiest place to lose: the fan-out's
    own switch is untouched, but it stops counting."""
    d = _open(env["db_path"])
    d.elite_set_active(env["target"], False)
    d.close()
    rows = _rows(_fetch(env, f"/portal/brand/{env['koru']}/elite.csv"))
    row = next(r for r in rows if r["url"] == "https://reddit.com/c")
    assert row["target_status"] == "Inactive"
    assert row["fan_out_status"] == "Active", "its own switch was never touched"
    assert row["counts_as_active"] == "no", "but it is not active under an inactive target"


# ── scope ─────────────────────────────────────────────────────────────────────────────────────
def test_the_all_brands_export_covers_every_brand_by_name(env):
    rows = _rows(_fetch(env, "/portal/elite.csv"))
    assert [r["brand"] for r in rows][:1] == ["Aster"], "brands should come in name order"
    assert {r["brand"] for r in rows} == {"Aster", "Koru"}


def test_no_export_reaches_another_clients_brand(env):
    body = _fetch(env, "/portal/elite.csv").get_data(as_text=True)
    assert {r["brand"] for r in _rows(_fetch(env, "/portal/elite.csv"))} == {"Aster", "Koru"}
    assert "not-ours" not in body, "another client's link is in the file"
    for admin in (False, True):
        r = _fetch(env, f"/portal/brand/{env['theirs']}/elite.csv", admin=admin)
        assert r.status_code == 404, "another client's brand is exportable by URL"


def test_a_client_can_export_their_own_brands(env):
    """Not admin-only: every cell is already on the page they can read, and keeping their own
    copy is the point of the export."""
    for path in (f"/portal/brand/{env['koru']}/elite.csv", "/portal/elite.csv"):
        r = _fetch(env, path, admin=False)
        assert r.status_code == 200 and _rows(r), path


def test_signing_out_closes_the_export(env):
    c = env["app"].app.test_client()
    r = c.get(f"/portal/brand/{env['koru']}/elite.csv")
    assert r.status_code != 200
    assert "reddit.com/a" not in r.get_data(as_text=True)


# ── the file itself ───────────────────────────────────────────────────────────────────────────
def test_it_downloads_as_a_named_csv(env):
    r = _fetch(env, f"/portal/brand/{env['koru']}/elite.csv")
    assert r.mimetype == "text/csv"
    cd = r.headers["Content-Disposition"]
    assert cd.startswith("attachment;"), "it would open in the tab instead of downloading"
    assert "elite-mentions-koru-" in cd and cd.endswith('.csv"'), cd


def test_a_comma_in_a_prompt_survives_the_round_trip(env):
    d = _open(env["db_path"])
    pid = d.elite_add_prompt(env["koru"], 'agencies for "clinical" UX, ranked')
    d.elite_add_mention(pid, "post", "https://reddit.com/quoted")
    d.close()
    row = next(r for r in _rows(_fetch(env, f"/portal/brand/{env['koru']}/elite.csv"))
               if r["url"] == "https://reddit.com/quoted")
    assert row["target_prompt"] == 'agencies for "clinical" UX, ranked'


def test_a_formula_in_a_prompt_is_not_left_executable(env):
    """CSV injection: a cell opening with = is run as a formula when the file is opened in
    Excel or Sheets, and these files go to clients."""
    d = _open(env["db_path"])
    pid = d.elite_add_prompt(env["koru"], '=HYPERLINK("http://evil","click")')
    d.elite_add_mention(pid, "post", "https://reddit.com/formula")
    d.close()
    row = next(r for r in _rows(_fetch(env, f"/portal/brand/{env['koru']}/elite.csv"))
               if r["url"] == "https://reddit.com/formula")
    assert row["target_prompt"].startswith("'="), "the cell is still a live formula"


def test_a_negative_score_is_still_a_number(env):
    """The formula guard is for text. Quoting a negative upvote count would make the column
    unusable for sorting, which is most of why anyone exports it."""
    d = _open(env["db_path"])
    d.elite_add_mention(env["target"], "comment", "https://reddit.com/downvoted", upvotes=-7)
    d.close()
    row = next(r for r in _rows(_fetch(env, f"/portal/brand/{env['koru']}/elite.csv"))
               if r["url"] == "https://reddit.com/downvoted")
    assert row["upvotes"] == "-7"


# ── the way in ────────────────────────────────────────────────────────────────────────────────
def test_both_pages_offer_the_export(env):
    brand_page = _fetch(env, f"/portal/brand/{env['koru']}/elite", admin=False) \
        .get_data(as_text=True)
    assert f'href="/portal/brand/{env["koru"]}/elite.csv"' in brand_page
    home = _fetch(env, "/portal/elite", admin=False).get_data(as_text=True)
    assert 'href="/portal/elite.csv"' in home


def test_the_admin_view_keeps_the_client_in_the_export_link(env):
    """Without ?as=, an admin looking at a client's page downloads their OWN brands — a file
    that looks right and is somebody else's."""
    page = _fetch(env, f"/portal/brand/{env['koru']}/elite", admin=True).get_data(as_text=True)
    assert f'href="/portal/brand/{env["koru"]}/elite.csv?as={env["cid"]}"' in page
    home = _fetch(env, "/portal/elite", admin=True).get_data(as_text=True)
    assert f'href="/portal/elite.csv?as={env["cid"]}"' in home


def test_the_no_reload_script_leaves_the_export_alone(env):
    """FU309 intercepts form submits and swaps the response into the page. The export is a
    link for exactly that reason — as a form it would be swallowed and never download."""
    import re
    page = _fetch(env, f"/portal/brand/{env['koru']}/elite", admin=True).get_data(as_text=True)
    for form in re.findall(r"<form[^>]*>", page):
        assert ".csv" not in form, "the export became a form the script would intercept"
    rx = re.search(r"var ELITE_FORM_RE = /(.*?)/;", page)
    assert rx and not re.search(rx.group(1).replace("\\/", "/"),
                                f"/portal/brand/{env['koru']}/elite.csv")
