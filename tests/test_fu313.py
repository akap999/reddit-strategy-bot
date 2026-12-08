"""FU313 — a client's password hash never leaves the server in a client listing.

`db.list_clients()` did `SELECT c.*` and `/api/clients` handed that straight to the browser,
so every client's hash sat in the admin's devtools, in the response cache and in anything
that logs response bodies. `/api/clients/<id>` had been stripping it at the route all along
under a comment saying never to leak it — one of the two was wrong, and it was the list.

NOT A PUBLIC EXPOSURE: /api/* is behind the admin Google-OAuth gate (`require_login`), which
is pinned below, because it is the assumption the severity rests on. A hash in an admin's
browser is still a hash outside the process that needs it.

THE OTHER HALF of this follow-up is what must NOT change. Authentication reads one client and
needs the hash: `get_client_by_email` for the portal login, `get_client` for the password
change. A later pass at "strip it everywhere" would break sign-in, and the tests here are
written so that it breaks loudly instead.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SKIP_BG", "1")

PASSWORD = "correct-horse-battery"


def _open_db(path):
    from db import Database
    d = Database(path)
    d.connect()
    d.initialize()
    return d


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Two clients with real hashes, so a leak has something to leak."""
    from werkzeug.security import generate_password_hash
    import app as A
    db_path = str(tmp_path / "portal.db")
    monkeypatch.setattr(A, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(A, "get_db", lambda: _open_db(db_path), raising=False)
    A.app.config["TESTING"] = True
    A.app.secret_key = "test"
    monkeypatch.setattr(A, "_auth_enabled", True, raising=False)

    d = _open_db(db_path)
    hashes = {}
    for name, email in (("Acme", "boss@acme.example"), ("Umbrella", "ops@umbrella.example")):
        h = generate_password_hash(PASSWORD)
        hashes[name] = h
        cid = d.conn.execute(
            "INSERT INTO clients (name, password_hash) VALUES (?, ?)", (name, h)).lastrowid
        d.conn.execute(
            "INSERT INTO client_emails (client_id, email, is_primary) VALUES (?, ?, 1)",
            (cid, email))
        if name == "Acme":
            acme = cid
    d.conn.commit()
    d.close()
    return {"app": A, "db_path": db_path, "acme": acme, "hashes": hashes,
            "email": "boss@acme.example"}


def _admin(env):
    c = env["app"].app.test_client()
    with c.session_transaction() as sess:
        sess["user_email"] = "admin@example.com"
    return c


# ── the leak ──────────────────────────────────────────────────────────────────────────────────
def test_the_clients_listing_carries_no_password_hash(env):
    r = _admin(env).get("/api/clients")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    for name, h in env["hashes"].items():
        assert h not in body, f"{name}'s hash is in the response body"
    for row in json.loads(body):
        assert "password_hash" not in row


def test_the_hash_is_absent_even_as_an_empty_or_null_field(env):
    """A blanked-out field still says a hash exists and how it is stored. The key goes."""
    for row in _admin(env).get("/api/clients").get_json():
        assert not any("password" in k for k in row), row


def test_the_listing_still_carries_what_the_admin_view_needs(env):
    """The fix must not thin the payload out — the Clients view reads these."""
    rows = _admin(env).get("/api/clients").get_json()
    assert [r["name"] for r in rows] == ["Acme", "Umbrella"], "name, and still sorted by it"
    row = rows[0]
    for key in ("id", "monthly_target", "notes", "created_at", "last_login_at",
                "email_count", "brand_count"):
        assert key in row, f"{key} went missing with the hash"


def test_the_single_client_endpoint_is_clean_too(env):
    """It always was. Asserted here so the two endpoints are checked by one suite and cannot
    drift apart again — that drift IS this follow-up."""
    row = _admin(env).get(f"/api/clients/{env['acme']}").get_json()
    assert "password_hash" not in row
    assert env["hashes"]["Acme"] not in json.dumps(row)


def test_the_db_helper_is_where_it_is_stripped(env):
    """Not in the route: a second caller of list_clients must get the same treatment without
    having to remember to pop anything."""
    d = _open_db(env["db_path"])
    try:
        rows = d.list_clients()
    finally:
        d.close()
    assert rows, "nothing was read at all"
    assert all("password_hash" not in r for r in rows)


def test_no_other_client_endpoint_hands_back_a_hash(env):
    """The write endpoints answer with a receipt, not the row. Pinned so that "return the
    updated client" as a convenience does not quietly reopen this."""
    c = _admin(env)
    put = c.put(f"/api/clients/{env['acme']}", json={"notes": "renewal in March"})
    assert put.status_code == 200
    assert "password_hash" not in put.get_data(as_text=True)
    made = c.post("/api/clients", json={"name": "Third", "emails": ["new@third.example"],
                                        "password": PASSWORD})
    assert made.status_code in (200, 201), made.get_data(as_text=True)
    assert "password_hash" not in made.get_data(as_text=True)


# ── the gate the severity rests on ────────────────────────────────────────────────────────────
def test_the_listing_needs_an_admin_session(env):
    """Signed out, /api/* is a 401. If this ever stops being true the listing is a public
    endpoint and everything on it is public with it."""
    r = env["app"].app.test_client().get("/api/clients")
    assert r.status_code == 401
    assert "Unauthorized" in r.get_data(as_text=True)


# ── what must keep the hash ───────────────────────────────────────────────────────────────────
def test_login_still_works(env):
    """The end-to-end guard. Sign-in reads the hash and compares it; strip it from the
    getters and this is the test that says so, rather than a locked-out client."""
    r = env["app"].app.test_client().post(
        "/portal/login", data={"email": env["email"], "password": PASSWORD})
    assert r.status_code in (302, 303), r.get_data(as_text=True)[:400]
    assert "/portal/dashboard" in r.headers.get("Location", "")


def test_the_single_client_getters_still_read_the_hash(env):
    """`get_client_by_email` authenticates the portal login and `get_client` the password
    change. Both MUST keep the field — this is the line between "do not serialize it" and
    "do not read it", and only the first one is the fix."""
    d = _open_db(env["db_path"])
    try:
        by_email = d.get_client_by_email(env["email"])
        by_id = d.get_client(env["acme"])
    finally:
        d.close()
    assert by_email["password_hash"] == env["hashes"]["Acme"]
    assert by_id["password_hash"] == env["hashes"]["Acme"]


def test_a_wrong_password_is_still_refused(env):
    """The other half of a working comparison: a hash that is read but never checked would
    pass the test above and let anyone in."""
    r = env["app"].app.test_client().post(
        "/portal/login", data={"email": env["email"], "password": "not-the-password"})
    assert r.status_code == 401
