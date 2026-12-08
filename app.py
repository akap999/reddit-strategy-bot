#!/usr/bin/env python3
"""Reddit Strategy Bot — Flask Web Dashboard."""

import sys
import os
import csv
import io
import json
import uuid
import threading
from functools import wraps

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ---------------------------------------------------------------------------
# Strip standard forward-proxy env vars at startup.
#
# `requests` (and httpx, used by the Anthropic SDK) automatically route
# through HTTP_PROXY / HTTPS_PROXY / ALL_PROXY env vars if set. A leftover
# residential-proxy var (e.g. from an IPRoyal experiment) that's since
# gone stale makes EVERY outbound call return 407 Proxy Authentication
# Required — silently breaking Reddit RSS, Check Live, and even Claude.
#
# This app never needs a forward proxy for outbound traffic (the Reddit
# Cloudflare worker is a URL-rewrite proxy fetched directly, not a tunnel;
# Pullpush/Arctic/Claude are hit directly). So we proactively clear these
# vars so a stray one can't hijack the process. The residential proxy, if
# ever wanted, is honored explicitly via REDDIT_HTTP_PROXY + proxies=,
# never via these globals.
for _pv in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
            "http_proxy", "https_proxy", "all_proxy"):
    if os.environ.pop(_pv, None):
        print(f"[startup] cleared forward-proxy env var {_pv} "
              f"(prevents 407 hijack of outbound calls)", flush=True)

from flask import Flask, render_template, request, jsonify, Response, redirect, url_for, session
from authlib.integrations.flask_client import OAuth
from config import (
    ANTHROPIC_API_KEY, DB_PATH, DEFAULT_BRAND_MENTION_RATIO, DEFAULT_MODEL,
    SECRET_KEY, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, ALLOWED_EMAILS,
    REDDIT_PROXY_URL, REDDIT_USER_AGENT,
    WRITER_MODE, WRITER_ENDPOINT_URL, WRITER_API_KEY, WRITER_MODEL, WRITER_GPU_HOURLY,
)
from db import Database, ELITE_EXPORT_COLUMNS
from generators.base import ClaudeClient, WriterClient
from generators.subreddit_gen import SubredditGenerator
from generators.post_gen import PostGenerator, body_names_target


def _ai_crawl_arg(data, default):
    """FU290: read the three-valued retrieval strength off a request body.

    False → normal · "casual" → the casual middle ground · True → the original dense block.
    `bool(...)` was collapsing "casual" to True, which silently promoted every casual request
    to full density. Anything unrecognised falls back to the endpoint's own default rather
    than guessing, so a typo can never quietly change what gets written.
    """
    v = (data or {}).get("ai_crawl", default)
    if isinstance(v, str):
        t = v.strip().lower()
        if t == "casual":
            return "casual"
        if t in ("full", "true", "1", "on", "yes"):
            return True
        if t in ("", "none", "off", "false", "0", "no", "normal"):
            return False
        return default
    return bool(v)
from generators.comment_gen import CommentGenerator
from generators.blog_gen import scrub_markdown_formatting   # FU201

# ---------------------------------------------------------------------------
# Guard against REDDIT_PROXY_URL being set to a FORWARD proxy by mistake.
#
# REDDIT_PROXY_URL must be a URL-rewrite proxy (the Cloudflare worker) —
# the code builds `{REDDIT_PROXY_URL}/r/<sub>/...` and fetches it directly.
# If someone pastes a forward/tunnel proxy here (e.g. a residential proxy
# like http://user:pass@host:port), every fetch becomes a malformed URL
# with embedded credentials hitting the proxy host as if it were a Reddit
# mirror → 407, AND the credentials leak into logs / debug output.
#
# Detect the forward-proxy shape (embedded `user:pass@` credentials) and
# refuse to use it: blank both the module global and the env var so the
# code falls back to direct Reddit instead of leaking creds / 407-ing.
# (The operator still needs to set the correct worker URL for RSS to work
# from a blocked cloud IP — this just prevents the broken/leaky state.)
if REDDIT_PROXY_URL and "@" in REDDIT_PROXY_URL:
    print("[startup] ⚠ REDDIT_PROXY_URL looks like a FORWARD proxy "
          "(contains embedded credentials). That variable must be your "
          "Cloudflare worker URL, not a residential/forward proxy. "
          "Ignoring it to avoid leaking credentials and 407 errors. "
          "Set REDDIT_PROXY_URL to your worker URL.", flush=True)
    REDDIT_PROXY_URL = ""
    os.environ.pop("REDDIT_PROXY_URL", None)

app = Flask(__name__)
app.secret_key = SECRET_KEY or os.urandom(32)

# --- Proxy / HTTPS support (Railway, Render, etc.) ---
# Flask needs to know it's behind a reverse proxy serving HTTPS
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config['PREFERRED_URL_SCHEME'] = 'https'

# --- Session security ---
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
if os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RENDER"):
    app.config['SESSION_COOKIE_SECURE'] = True

# --- Google OAuth ---
_auth_enabled = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)

oauth = OAuth(app)
if _auth_enabled:
    google = oauth.register(
        'google',
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
        client_kwargs={'scope': 'openid email profile'},
    )

_PUBLIC_PATHS = {'/login', '/auth/google', '/auth/callback', '/auth/logout'}

@app.before_request
def require_login():
    if not _auth_enabled:
        return  # Auth disabled in dev (no Google creds configured)
    if request.path in _PUBLIC_PATHS or request.path.startswith('/static/'):
        return
    # Client portal has its own auth (email + password); the admin
    # Google-OAuth gate doesn't apply to /portal/* routes.
    if request.path.startswith('/portal'):
        return
    if not session.get('user_email'):
        if request.path.startswith('/api/'):
            return jsonify({"error": "Unauthorized"}), 401
        return redirect('/login')

def login_required(f):
    """Kept for explicit use if needed; before_request handles global auth."""
    @wraps(f)
    def decorated(*args, **kwargs):
        return f(*args, **kwargs)
    return decorated

# FU128: identifies THIS deployed build. The SPA polls /api/version and prompts a reload
# when it changes — a long-open tab otherwise keeps running old JS against a new server
# (the stale-tab class of bug behind the FU122 sweep and days of "it's still broken").
import time as _fu128_time
_APP_BUILD_ID = (os.environ.get("RAILWAY_GIT_COMMIT_SHA")
                 or os.environ.get("RAILWAY_DEPLOYMENT_ID")
                 or _fu128_time.strftime("boot-%Y%m%d%H%M%S", _fu128_time.gmtime()))


@app.route("/api/version")
def api_version():
    return jsonify({"build": _APP_BUILD_ID})


@app.after_request
def set_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    # FU122: the SPA page must be revalidated on every load — a cached copy keeps
    # running the PREVIOUS deploy's JS against the new server (the stale-page class
    # of bug: unscoped report sweeps, "fixed but still broken until hard-refresh").
    # no-cache = the browser may keep a copy but must revalidate before using it.
    if (response.mimetype or '').startswith('text/html'):
        response.headers['Cache-Control'] = 'no-cache'
    return response

# ---------------------------------------------------------------------------
# Database helper — main thread DB
# ---------------------------------------------------------------------------

_db_initialized = False
_karma_backfill_started = False

def _maybe_kick_off_karma_backfill(db):
    """One-time-ever background refresh of accounts that look like silent-failure
    victims (low karma + no recorded error). Runs exactly once per DB because it
    is guarded by the app_meta flag `karma_backfill_done`."""
    global _karma_backfill_started
    if _karma_backfill_started:
        return
    try:
        if db.meta_get("karma_backfill_done") == "1":
            _karma_backfill_started = True
            return
    except Exception:
        return
    _karma_backfill_started = True

    def task():
        import time as _time
        db2 = Database(DB_PATH)
        db2.connect()
        db2.initialize()
        try:
            rows = db2.conn.execute(
                """SELECT username FROM accounts
                   WHERE (COALESCE(link_karma,0) + COALESCE(comment_karma,0)) < 10
                     AND (last_refresh_error IS NULL OR last_refresh_error = '')"""
            ).fetchall()
            refreshed = 0
            failed = 0
            for r in rows:
                uname = r["username"]
                data = _fetch_reddit_user_data(uname)
                if data and "_error" not in data:
                    db2.update_account_reddit_data(
                        uname, data["link_karma"], data["comment_karma"], data["created_utc"]
                    )
                    refreshed += 1
                else:
                    db2.record_refresh_failure(uname, (data or {}).get("_error", "Unknown"))
                    failed += 1
                _time.sleep(1.5)
            db2.meta_set("karma_backfill_done", "1")
            return {"ok": True, "refreshed": refreshed, "failed": failed, "total": len(rows)}
        finally:
            db2.close()

    try:
        start_task("karma-backfill-once", task)
    except Exception as e:
        print(f"[karma-backfill] failed to enqueue: {e}", flush=True)

def get_db():
    global _db_initialized
    db = Database(DB_PATH)
    db.connect()
    if not _db_initialized:
        db.initialize()
        _db_initialized = True
        try:
            _maybe_kick_off_karma_backfill(db)
        except Exception as e:
            print(f"[karma-backfill] init error: {e}", flush=True)
        try:
            _maybe_start_cron_scheduler()
        except Exception as e:
            print(f"[cron-check-live] init error: {e}", flush=True)
    return db


# ---------------------------------------------------------------------------
# Auto "Update status" (live-check) for ALL clients — in-app cron.
# Mirrors the dashboard's per-client "Update status" but spans every client,
# on a schedule. Config + the run-claim lock live in app_meta so it fires once
# per window across the 2 gunicorn workers and is tunable from Settings.
# ---------------------------------------------------------------------------
_cron_scheduler_started = False


def run_check_live_all_clients(task_id=None, month=None):
    """Run the live-check over EVERY client's reported deliverables for ONE month (the
    CURRENT calendar month by default), deduped into a single batch. Same engine as the
    manual per-client 'Update status' — scoped to the current month so the live dashboard
    stays accurate without rechecking historical reports."""
    from datetime import datetime as _dt
    month = month or _dt.utcnow().strftime("%Y-%m")
    bg = Database(DB_PATH)
    bg.connect(); bg.initialize()
    try:
        clients = bg.list_clients()
        seen = set()
        items = []
        for c in clients:
            rows = bg.get_check_live_items_for_client_month(c["id"], month)
            for it in _build_check_live_items(rows):
                key = (it.get("source", "comment"), it.get("id"))
                if key in seen:
                    continue
                seen.add(key)
                items.append(it)
        result = _check_live_batch(
            items, bg, log_prefix=f"CRON-CHECK-LIVE-ALL m={month}", task_id=task_id)
        result["clients"] = len(clients)
        result["considered"] = len(items)
        result["month"] = month
        return result
    finally:
        try: bg.close()
        except Exception: pass


def run_targeted_check_live(brand_id=None, month=None, status=None, task_id=None):
    """Live-check a specific slice — comments matching the given brand / report_month / status
    (any combination; None = no constraint on that axis). Only URL-bearing rows are checked
    (never flips a no-URL comment to 'deleted'). Powers the Settings 'targeted status check'."""
    bg = Database(DB_PATH)
    bg.connect(); bg.initialize()
    try:
        rows = bg.get_check_live_items_by_filter(
            brand_id=brand_id, month=(month or None), status=(status or None))
        seen = set()
        items = []
        for it in _build_check_live_items(rows):
            if not (it.get("reddit_comment_url") or "").strip():
                continue
            key = (it.get("source", "comment"), it.get("id"))
            if key in seen:
                continue
            seen.add(key)
            items.append(it)
        result = _check_live_batch(
            items, bg,
            log_prefix=f"TARGETED-CHECK-LIVE b={brand_id} m={month or '*'} s={status or '*'}",
            task_id=task_id)
        result["considered"] = len(items)
        result["filter"] = {"brand_id": brand_id, "month": month, "status": status}
        return result
    finally:
        try: bg.close()
        except Exception: pass


def _cron_check_live_task(_task_id=None):
    """Tracked wrapper: runs the all-clients current-month refresh and records the summary.
    Shared by the scheduler (auto) and the Settings 'Run now' button, so the run always
    appears as a normal background task (pollable at /api/tasks/<id>) while in progress."""
    res = run_check_live_all_clients(task_id=_task_id)
    try:
        bg = Database(DB_PATH); bg.connect()
        bg.meta_set("cron_check_live_last_summary", json.dumps({
            "at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
            "month": res.get("month"),
            "clients": res.get("clients"), "considered": res.get("considered"),
            "checked": res.get("checked"), "live": res.get("live"),
            "dead": res.get("dead"), "restored": res.get("restored"),
            "errors": res.get("errors"),
            # Per-category breakdown (forbidden/rate_limited/timeout/...) so the
            # Settings card can show WHY checks errored, not just the total.
            "error_details": res.get("error_details") or {},
            # FU149: OAuth liveness-source health, so the Settings card can flag when the
            # userless OAuth leg is down (and we've silently fallen back to Arctic).
            "oauth_state": _OAUTH_HEALTH["state"], "oauth_detail": _OAUTH_HEALTH["detail"],
        }))
        _maybe_alert_oauth_health(bg)   # FU149: edge-triggered email on down/recovery
        bg.close()
    except Exception:
        pass
    return res


def _maybe_alert_oauth_health(db):
    """FU149 — notify the operator when the OAuth liveness source changes health, so a blocked
    client_id / flagged IP doesn't silently degrade removal detection to Arctic-only. Edge-
    triggered (emails only on a state CHANGE, tracked in meta) so it never spams. Recipient =
    OAUTH_ALERT_EMAIL, else the first ALLOWED_EMAILS entry; if SMTP isn't configured, _send_email
    logs it. Never raises."""
    try:
        cur = _OAUTH_HEALTH.get("state") or "unknown"
        if cur in ("unknown", "disabled"):
            return
        prev = (db.meta_get("oauth_alert_state") or "").strip()
        if cur == prev:
            return
        db.meta_set("oauth_alert_state", cur)
        bad = cur in ("token_failed", "ip_blocked", "unauthorized")
        was_bad = prev in ("token_failed", "ip_blocked", "unauthorized")
        # Only email on a meaningful transition: healthy→down, or down→recovered.
        if not (bad or (was_bad and cur == "ok")):
            return
        to = (os.environ.get("OAUTH_ALERT_EMAIL") or "").strip()
        if not to:
            allowed = (os.environ.get("ALLOWED_EMAILS") or "").strip()
            to = allowed.split(",")[0].strip() if allowed else ""
        if bad:
            subject = "⚠ Reddit liveness (OAuth) is DOWN — action needed"
            body = (f"The Reddit OAuth liveness source went unhealthy: {cur}\n"
                    f"Detail: {_OAUTH_HEALTH.get('detail')}\n\n"
                    f"Removal detection has fallen back to the Arctic archive, which CANNOT see "
                    f"removals that happen long after a comment is posted — so removed comments "
                    f"may show as live until this is fixed.\n\n"
                    f"Fix:\n"
                    f"  • token_failed → the public app client_id was blocked by Reddit. Set a "
                    f"fresh one in the REDDIT_OAUTH_CLIENT_IDS env var (comma-separated list; "
                    f"the app rotates through them). A real Reddit 'script' app "
                    f"(REDDIT_OAUTH_CLIENT_ID + REDDIT_OAUTH_CLIENT_SECRET) is the durable option.\n"
                    f"  • ip_blocked → the server IP was flagged. It often clears on its own; if "
                    f"not, redeploy / change egress, or route OAuth through the residential "
                    f"proxy.\n")
        else:
            subject = "✓ Reddit liveness (OAuth) recovered"
            body = ("The Reddit OAuth liveness source is healthy again — real-time removal "
                    "detection is back. No action needed.")
        if to:
            _send_email(to, subject, body)
            print(f"[liveness] oauth-health alert emailed ({prev or 'unknown'} → {cur}) to {to}",
                  flush=True)
        else:
            print(f"[liveness] oauth-health changed {prev or 'unknown'} → {cur} "
                  f"(no OAUTH_ALERT_EMAIL/ALLOWED_EMAILS to notify): {subject}", flush=True)
    except Exception as e:
        print(f"[liveness] oauth-health alert skipped: {e}", flush=True)


def _maybe_start_cron_scheduler():
    """Start (once per worker process) a daemon thread that runs the all-clients live-check
    on a cadence. Guarded by a module global; the actual fire is gated by an atomic DB claim
    (`claim_periodic`) so only ONE worker runs it per window. Config (enabled / interval) is
    read live from app_meta each cycle, so the Settings UI tunes it without a redeploy."""
    global _cron_scheduler_started
    if _cron_scheduler_started:
        return
    _cron_scheduler_started = True

    def loop():
        import time as _t
        _t.sleep(120)  # let the app settle after boot
        while True:
            try:
                db = Database(DB_PATH); db.connect(); db.initialize()
                try:
                    enabled = (db.meta_get("cron_check_live_enabled")
                               or os.environ.get("CRON_CHECK_LIVE_ENABLED", "1"))
                    try:
                        hours = float(db.meta_get("cron_check_live_hours")
                                      or os.environ.get("CRON_CHECK_LIVE_HOURS", "48"))
                    except (TypeError, ValueError):
                        hours = 48.0
                    claimed = False
                    if str(enabled).strip() not in ("0", "false", "False", "no", ""):
                        claimed = db.claim_periodic("cron_check_live_last_run", hours)
                finally:
                    db.close()
                if claimed:
                    # Run as a tracked background task so it's pollable while in progress
                    # (the Settings card + /api/tasks/<id> show live X/Y progress).
                    tid = start_task("cron-check-live-all", _cron_check_live_task,
                                     pass_task_id=True)
                    try:
                        db = Database(DB_PATH); db.connect()
                        db.meta_set("cron_check_live_task_id", tid)
                        db.close()
                    except Exception:
                        pass
                    print(f"[cron-check-live] claimed — started tracked run task {tid}", flush=True)
            except Exception as e:
                print(f"[cron-check-live] loop error: {e}", flush=True)
            # FU118 — daily DB backup (DB-claimed so multi-worker/gunicorn runs it once/day).
            try:
                dbb = Database(DB_PATH); dbb.connect()
                try:
                    if dbb.claim_periodic("db_backup_last_run", 24):
                        dest = _backup_db_now("daily")
                        print(f"[db-backup] daily backup written: {dest}", flush=True)
                finally:
                    dbb.close()
            except Exception as e:
                print(f"[db-backup] failed: {e}", flush=True)
            _t.sleep(3600)  # re-check hourly; the DB claim enforces the real interval

    threading.Thread(target=loop, daemon=True).start()
    print("[cron-check-live] scheduler thread started", flush=True)


def _backup_db_now(tag="daily"):
    """FU118 — copy the live SQLite DB (safe against a live WAL via the sqlite backup API)
    to <db-dir>/backups/strategy_bot-<tag>-<ts>.db. Prunes: keep newest 7 daily, 2 manual.
    Returns the written path. Raises on failure (callers log)."""
    import sqlite3 as _sq
    import glob as _glob
    bdir = os.path.join(os.path.dirname(DB_PATH), "backups")
    os.makedirs(bdir, exist_ok=True)
    name = f"strategy_bot-{tag}-{datetime.utcnow().strftime('%Y%m%d-%H%M%S-%f')}.db"
    dest = os.path.join(bdir, name)
    srcc = _sq.connect(DB_PATH)
    dstc = _sq.connect(dest)
    try:
        with dstc:
            srcc.backup(dstc)
    finally:
        srcc.close(); dstc.close()
    for tagx, keep in (("daily", 7), ("manual", 2), ("pre-purge", 3)):
        files = sorted(_glob.glob(os.path.join(bdir, f"strategy_bot-{tagx}-*.db")))
        for f in files[:-keep]:
            try:
                os.remove(f)
            except OSError:
                pass
    return dest

# ---------------------------------------------------------------------------
# Reddit proxy helper
# ---------------------------------------------------------------------------

def _normalize_reddit_comment_url(url):
    """Normalize a Reddit comment URL to a path suitable for .json fetch.
    Returns the path (e.g. /r/sub/comments/id/.../cid.json) or None if unrecognizable."""
    import re
    if not url:
        return None
    clean = url.split("?")[0].rstrip("/")
    # Strip any reddit domain variant (www, old, new, np, m, etc.)
    path = re.sub(r'^https?://(?:www\.|old\.|new\.|np\.|m\.)?reddit\.com', '', clean)
    # If the path still starts with http, it's an unrecognized domain (e.g. redd.it)
    if path.startswith('http://') or path.startswith('https://'):
        return None
    # Reject share URLs (/s/...) — they return HTML, not JSON
    if path.startswith('/s/'):
        return None
    # Ensure path starts with /
    if not path.startswith('/'):
        return None
    return path + ".json"

# FU58: browser UA — Reddit serves RSS/JSON more readily to a browser UA than to a bot UA like
# REDDIT_USER_AGENT, especially from a residential IP. Used by _reddit_get + _reddit_rss_fetch.
_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def _reddit_http_proxies():
    """Return a requests-style proxies dict for the residential HTTP
    proxy (IPRoyal etc.) when REDDIT_HTTP_PROXY is set, else None.

    This is a FORWARD proxy (tunnel): requests go to the real
    reddit.com URL but egress through the residential IP. Unlike the
    Cloudflare worker (REDDIT_PROXY_URL, which rewrites the path),
    this lets us hit Reddit's JSON endpoints — which Reddit serves to
    residential IPs but blocks for datacenter IPs.
    """
    p = os.environ.get("REDDIT_HTTP_PROXY", "").strip()
    if not p:
        # Explicit no-proxy dict (NOT None). Passing this to requests
        # disables any HTTP_PROXY/HTTPS_PROXY env-var hijack for the
        # call. (None would let requests fall back to env proxies.)
        return {"http": None, "https": None}
    return {"http": p, "https": p}


def _reddit_rss_fetch(rel_path, params=None, timeout=15, resi_fallback=False):
    """FU58: fetch a Reddit RSS/Atom path and return the requests Response (caller inspects
    .status_code / .text), or None if every attempt raised.

    FU130: the residential retry now DEFAULTS OFF — old.reddit ignores the .rss suffix on
    permalink/post paths and serves the full ~320KB HTML page, so for these reads the
    fallback could never yield XML and only burned metered GB (every current caller is a
    permalink/post reader). The dedicated old-HTML leg (`_fetch_old_reddit_html`) is the
    residential door now; pass resi_fallback=True only for a path known to serve XML.

    PRIMARY = worker/direct (REDDIT_PROXY_URL or www.reddit.com), forward-proxy OFF, BROWSER UA, up
    to 3 tries honoring a capped Retry-After. A CONCLUSIVE result — 200 XML, or 404 (gone) — is
    returned as-is. On a BLOCK (403 / 429 / 5xx / non-XML challenge / network error) the request is
    retried DIRECT at old.reddit.com through the residential proxy (REDDIT_HTTP_PROXY) when it's set —
    FALLBACK-ONLY, so metered residential GB is spent only on a real block. `rel_path` starts with '/'
    (e.g. /r/<sub>/comments/<id>/.rss). This is the shared fetch behind every Check-Live liveness read
    (comment/post RSS) AND the dashboard Check Live, which flow through it."""
    import requests as _rq
    import time as _t
    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    base = proxy.rstrip("/") if proxy else "https://www.reddit.com"
    # FU75: liveness reads MUST be fresh — a stale cached feed makes a removed comment read "live" — AND
    # must not consume a Worker KV put (these permalink URLs are unique + never reused, so caching them
    # only burns the 1000/day cap). The Cloudflare worker bypasses BOTH cache tiers when it sees this
    # header; a direct/residential fetch (Reddit) simply ignores it.
    headers = {"User-Agent": _BROWSER_UA,
               "Accept": "application/atom+xml, application/xml;q=0.9, */*;q=0.5",
               "X-Reddit-Nocache": "1"}

    # FU288: a 404 is "gone" ONLY when Reddit itself said it. Reddit 404-walls Cloudflare's
    # shared egress, so the worker answers 404 "Not Found" (9 bytes) for EVERY path — including
    # ones that return 200 XML when asked directly from this box. Treating that as conclusive
    # made a dead proxy indistinguishable from deleted content: the liveness read never reached
    # the healthy direct leg, RSS could never return a verdict, and the stale archive became the
    # only voice in the room. So a proxy 404 falls through; a DIRECT 404 still counts.
    def _conclusive(r, allow_404=True):
        return r is not None and ((allow_404 and r.status_code == 404) or
                                  (r.status_code == 200 and (r.text or "").lstrip().startswith("<?xml")))

    last = None
    for attempt in range(3):
        try:
            r = _rq.get(f"{base}{rel_path}", params=params, headers=headers, timeout=timeout,
                        proxies={"http": None, "https": None})
            last = r
            if _conclusive(r, allow_404=not proxy):
                return r
        except Exception:
            pass
        if attempt < 2:
            wait = 2.0 * (attempt + 1)
            if last is not None:
                try:
                    ra = float(last.headers.get("Retry-After") or 0)
                    if ra > 0:
                        wait = min(ra, 5.0)
                except (TypeError, ValueError):
                    pass
            _t.sleep(wait)

    # FU288: the worker is blocked (or 404-walled) → ask Reddit from THIS box before giving up.
    # Direct still answers 200 XML today, so this is the leg that keeps liveness working while
    # Cloudflare's IPs are walled. Skipped when no proxy is set (we already came from here).
    if proxy:
        for attempt in range(2):
            try:
                dr = _rq.get(f"https://www.reddit.com{rel_path}", params=params, headers=headers,
                             timeout=timeout, proxies={"http": None, "https": None})
                last = dr
                if _conclusive(dr):
                    print("    ✓ liveness RSS direct (worker was walled)", flush=True)
                    return dr
            except Exception:
                pass
            if attempt < 1:
                _t.sleep(2.0)

    # Blocked on the normal path → retry DIRECT at old.reddit.com through the residential proxy.
    hp = _reddit_http_proxies() if resi_fallback else None
    if hp and hp.get("http"):
        try:
            pr = _rq.get(f"https://old.reddit.com{rel_path}", params=params, headers=headers,
                         timeout=timeout, proxies=hp)
            if _conclusive(pr):
                print("    ✓ liveness RSS via residential proxy", flush=True)
                return pr
            last = last if last is not None else pr
        except Exception:
            pass
    return last


def _rss_entry_is_removed(entry, ns):
    """True when an Atom comment <entry> is a removed/deleted SHELL.

    Reddit keeps a comment's entry in both the permalink RSS and the post
    comment RSS even after it's removed/deleted — it just blanks it out
    (body '[removed]' or '[deleted]', author '[deleted]'). The liveness
    checks key off id-presence, so without this they'd score these dead
    comments as LIVE. Body is the reliable signal; a '[deleted]' author
    corroborates."""
    content_el = entry.find("atom:content", ns)
    raw = (content_el.text or "") if content_el is not None else ""
    text = re.sub(r"<[^>]+>", " ", raw)
    text = re.sub(r"&[a-z#0-9]+;", " ", text)
    text = " ".join(text.split()).strip().lower()
    # Comments read exactly '[deleted]'; a removed POST entry reads
    # '[removed] submitted by /u/<author> [link] [comments]' — so match a
    # leading marker, not only an exact string.
    if text.startswith("[removed]") or text.startswith("[deleted]"):
        return True
    # FU75: broaden — mod / anti-spam removals, and a blanked-out (empty) comment body. A live comment
    # always carries body text, so an empty <content> on the matched entry is a removed shell.
    if text.startswith("removed by moderator") or text.startswith("removed by reddit"):
        return True
    if content_el is not None and text == "":
        return True
    author_el = entry.find("atom:author/atom:name", ns)
    author = (author_el.text or "").strip().lower() if author_el is not None else ""
    return author in ("[deleted]", "/u/[deleted]", "u/[deleted]")


_OLDHTML_WALL = {"until": 0.0}   # FU144: old.reddit login-wall latch (see below)
# FU147 — session-cookie state, surfaced to the operator: "" (never checked), "ok" (a
# cookie-authed fetch rendered a real page), "expired" (a cookie was set but old.reddit still
# login-redirected → re-paste REDDIT_SESSION_COOKIE), "none" (no cookie configured).
_COOKIE_STATE = {"state": ""}


def _reddit_session_cookie():
    """FU147: the operator's pasted Reddit session Cookie header (a logged-in BURNER account),
    from REDDIT_SESSION_COOKIE. When set, old.reddit serves the REAL page (current state)
    instead of the lor2 login redirect, so liveness catches removals that happen long after
    posting (which the Arctic archive — a one-time ~1.5-day-post snapshot — cannot). Empty
    when unset. Accepts either a full Cookie header ('reddit_session=…; token_v2=…') or a bare
    reddit_session value."""
    v = (os.environ.get("REDDIT_SESSION_COOKIE") or "").strip()
    if v and "=" not in v:
        v = "reddit_session=" + v
    return v


def _reddit_cookie_configured():
    return bool(_reddit_session_cookie())


def _fetch_old_reddit_html(rel_path, timeout=20):
    """FU130/FU147: fetch an old.reddit.com page THROUGH THE RESIDENTIAL PROXY and return the
    Response (or None). Sends the operator's REDDIT_SESSION_COOKIE when set.

    FU144: logged-OUT traffic gets 302'd to /login/?reason=lor2 (a 344KB login page that
    yields nothing and burns metered GB) — so without a cookie this leg is dead and we latch
    a 6h cooldown. FU147: WITH a valid session cookie, old.reddit serves the real page (current
    state). If a cookie IS set but old.reddit still login-redirects, the cookie is EXPIRED —
    flag it (so the UI/logs tell the operator to re-paste) and latch only briefly so a re-paste
    is picked up fast. Residential-only: without REDDIT_HTTP_PROXY this returns None."""
    import time as _t
    import requests as _rq
    hp = _reddit_http_proxies()
    if not (hp and hp.get("http")):
        return None
    if _t.time() < _OLDHTML_WALL["until"]:
        return None
    cookie = _reddit_session_cookie()
    headers = {"User-Agent": _BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"}
    if cookie:
        headers["Cookie"] = cookie
    try:
        r = _rq.get(f"https://old.reddit.com{rel_path}",
                    headers=headers, timeout=timeout, proxies=hp, allow_redirects=True)
    except Exception:
        return None
    if "/login" in (getattr(r, "url", "") or ""):
        if cookie:
            _COOKIE_STATE["state"] = "expired"
            _OLDHTML_WALL["until"] = _t.time() + 15 * 60   # short — re-paste picked up fast
            print("[liveness] REDDIT_SESSION_COOKIE appears EXPIRED — old.reddit still "
                  "login-redirected. Re-paste a fresh cookie. (falling back to Arctic for 15m)",
                  flush=True)
        else:
            _COOKIE_STATE["state"] = "none"
            _OLDHTML_WALL["until"] = _t.time() + 6 * 3600
            print("[liveness] old.reddit is login-walled (reason=lor2) — leg disabled for 6h "
                  "(set REDDIT_SESSION_COOKIE to re-enable current-state liveness)", flush=True)
        return None
    # FU147b: an authenticated request replayed from a server IP that isn't the session's origin
    # gets Reddit's hard "Blocked" 403 (proven: anon via the same proxy = 200 login page, but
    # cookie = 403 Blocked — session/IP-mismatch protection). That's not fixable from here, so
    # latch the leg OFF (don't burn residential GB on doomed fetches) and flag it honestly so the
    # operator knows the cookie is being IP-blocked, not expired.
    _blocked = (r.status_code == 403) or ("<title>blocked</title>" in (r.text or "")[:400].lower())
    if _blocked:
        if cookie:
            _COOKIE_STATE["state"] = "blocked"
            _OLDHTML_WALL["until"] = _t.time() + 60 * 60   # 1h — cookie-from-server is a dead end
            print("[liveness] REDDIT_SESSION_COOKIE is IP-BLOCKED by Reddit (session/IP mismatch — "
                  "a cookie can't be replayed from the server). Cookie leg OFF 1h; using Arctic. "
                  "Real-time removal detection needs Reddit OAuth.", flush=True)
        return None
    if r.status_code != 200:
        return None
    if cookie:
        _COOKIE_STATE["state"] = "ok"
    return r


def _comment_liveness_via_old_html(comment_url, timeout=20):
    """FU130: PRIMARY comment-liveness signal — parse the comment's own block out of its
    old.reddit permalink HTML page (fetched via the residential proxy).

    Reddit shut off anonymous comment-permalink RSS globally (www = 403 even residential;
    worker/datacenter = 404 wall), so the old RSS signal is dead. The old.reddit HTML page
    still renders the comment: its <div class="thing …"> carries data-fullname="t1_<cid>",
    and a removed/deleted comment's body div reads [removed]/[deleted].

    Returns 'live' / 'removed' / 'absent' (page rendered but the comment's block is not in
    it — weak, caller treats as unverified) / None (couldn't fetch — no proxy / block)."""
    if not comment_url:
        return None
    m = re.search(r"/r/([^/]+)/comments/([a-z0-9]+)(?:/[^/]*)*?/([a-z0-9]{4,12})/?(?:\?|$)",
                  comment_url, re.IGNORECASE)
    if not m:
        return None
    sub, post_id, cid = m.group(1), m.group(2), m.group(3).lower()
    if cid == post_id.lower():
        return None   # a post URL, not a comment URL
    r = _fetch_old_reddit_html(f"/r/{sub}/comments/{post_id}/comment/{cid}/", timeout=timeout)
    if r is None:
        return None
    if r.status_code == 404:
        return "absent"
    body = (r.text or "")
    if r.status_code != 200 or "<html" not in body[:2000].lower():
        return None
    low = body.lower()
    idx = low.find(f'data-fullname="t1_{cid}"')
    if idx < 0:
        return "absent"
    # The comment's own body is the FIRST <div class="md"> after its thing marker (children
    # come later). A removed/deleted comment renders exactly "<p>[removed]</p>" there — so
    # compare ONLY the body's own first paragraph text (exact match), never a windowed
    # substring search that could bleed into a CHILD comment's removed body.
    md = low.find('class="md"', idx)
    if 0 <= md - idx < 6000:
        p = low.find("<p>", md)
        if 0 <= p - md < 200:
            p_end = low.find("</p>", p)
            ptext = low[p + 3:p_end].strip() if p_end > 0 else ""
            if ptext in ("[removed]", "[deleted]"):
                return "removed"
    return "live"


# ---------------------------------------------------------------------------
# FU148 — REAL current-state liveness via a "userless" Reddit OAuth token (installed_client
# grant, impersonating Reddit's own app — no account, no app registration, empty secret; the
# technique Redlib uses). oauth.reddit.com/api/info?id=t1_… returns each comment's CURRENT
# state (body=[removed]/[deleted], removed_by_category, banned_by, author=[deleted]), batches
# 100 ids/call, and works DIRECT from the datacenter IP (no residential proxy → no metered GB).
# This is the ONLY signal that catches removals happening long after posting — which Arctic (a
# one-time ~1.5-day-post snapshot) cannot. Live-verified. Rate limit ~100 req/window (headers).
# Reddit periodically rotates/blocks reverse-engineered app client_ids → the id list is an env
# var (REDDIT_OAUTH_CLIENT_IDS) so a swap needs no deploy; an optional real script-app secret
# (REDDIT_OAUTH_CLIENT_SECRET) maximises durability.
# ---------------------------------------------------------------------------
_OAUTH = {"token": "", "exp": 0.0, "cid_idx": 0, "device": ""}   # module-cached userless token
_OAUTH_COOL = {"until": 0.0}   # short backoff on 429/total failure
# FU149 — OAuth health, for the notifier: 'ok' | 'token_failed' (all client_ids rejected — swap
# REDDIT_OAUTH_CLIENT_IDS) | 'ip_blocked' (token OK but /api/info 403 — datacenter IP flagged) |
# 'unauthorized' (persistent 401) | 'rate_limited' (429) | 'disabled' | 'unknown'.
_OAUTH_HEALTH = {"state": "unknown", "detail": "", "at": 0.0}


def _set_oauth_health(state, detail=""):
    import time as _t
    _OAUTH_HEALTH.update(state=state, detail=detail, at=_t.time())


def _reddit_oauth_client_ids():
    raw = (os.environ.get("REDDIT_OAUTH_CLIENT_IDS") or "ohXpoqrZYub1kg").strip()
    return [c.strip() for c in raw.split(",") if c.strip()]


def _reddit_oauth_ua():
    return (os.environ.get("REDDIT_OAUTH_USER_AGENT")
            or "android:com.reddit.strategybot.livecheck:v1.0 (by /u/strategybot)").strip()


def _reddit_oauth_enabled():
    return not (os.environ.get("REDDIT_OAUTH_DISABLE") or "").strip()


def _reddit_oauth_token(force_refresh=False):
    """FU148: a cached userless OAuth bearer token (installed_client grant). Refreshes on
    expiry or when forced (401). Rotates through REDDIT_OAUTH_CLIENT_IDS on failure. Direct
    (no proxy). Returns "" on total failure — callers then fall back to Arctic."""
    import time as _t
    import uuid as _uuid
    import requests as _rq
    if not _reddit_oauth_enabled():
        _set_oauth_health("disabled")
        return ""
    if not force_refresh and _OAUTH["token"] and _t.time() < _OAUTH["exp"]:
        return _OAUTH["token"]
    if _t.time() < _OAUTH_COOL["until"]:
        return _OAUTH["token"] or ""   # cooling down after a recent total failure
    if not _OAUTH["device"]:
        _OAUTH["device"] = str(_uuid.uuid4())
    secret = (os.environ.get("REDDIT_OAUTH_CLIENT_SECRET") or "").strip()
    ids = _reddit_oauth_client_ids()
    ua = _reddit_oauth_ua()
    for _n in range(len(ids)):
        cid = ids[(_OAUTH["cid_idx"] + _n) % len(ids)]
        try:
            r = _rq.post("https://www.reddit.com/api/v1/access_token",
                         auth=(cid, secret),
                         data={"grant_type": "https://oauth.reddit.com/grants/installed_client",
                               "device_id": _OAUTH["device"]},
                         headers={"User-Agent": ua}, timeout=20,
                         proxies={"http": None, "https": None})
            if r.status_code == 200:
                j = r.json()
                tok = j.get("access_token") or ""
                if tok:
                    _OAUTH["token"] = tok
                    _OAUTH["exp"] = _t.time() + max(int(j.get("expires_in") or 3600) - 120, 300)
                    _OAUTH["cid_idx"] = (_OAUTH["cid_idx"] + _n) % len(ids)   # stick with the winner
                    return tok
            else:
                print(f"[liveness] oauth token client_id '{cid[:10]}…' → HTTP {r.status_code} "
                      f"(rotating)", flush=True)
        except Exception as e:
            print(f"[liveness] oauth token fetch error ({cid[:10]}…): {e}", flush=True)
    # every client_id failed → back off briefly so we don't hammer the token endpoint
    _OAUTH_COOL["until"] = _t.time() + 5 * 60
    _set_oauth_health("token_failed",
                      "all client_ids rejected by Reddit — swap REDDIT_OAUTH_CLIENT_IDS")
    print("[liveness] oauth: all client_ids failed to get a token — falling back to Arctic "
          "(set/rotate REDDIT_OAUTH_CLIENT_IDS)", flush=True)
    return ""


def _reddit_info_batch(cids):
    """FU148: batch-fetch CURRENT comment state from oauth.reddit.com/api/info (100 ids/call,
    direct/no-proxy). Returns {cid_lower: data-dict}; ids Reddit omits (hard-removed / gone /
    nonexistent) simply won't be in the map → caller treats as 'absent'. Never raises. Returns
    None when OAuth is unavailable so callers can fall back to Arctic."""
    import time as _t
    import requests as _rq
    cids = sorted({str(c).strip().lower() for c in (cids or []) if str(c).strip()})
    if not cids:
        return {}
    tok = _reddit_oauth_token()
    if not tok:
        return None
    ua = _reddit_oauth_ua()
    out = {}
    for i in range(0, len(cids), 100):
        chunk = cids[i:i + 100]
        ids_param = ",".join("t1_" + c for c in chunk)
        tok = _reddit_oauth_token()
        if not tok:
            break
        try:
            r = _rq.get("https://oauth.reddit.com/api/info", params={"id": ids_param},
                        headers={"Authorization": "Bearer " + tok, "User-Agent": ua},
                        timeout=25, proxies={"http": None, "https": None})
            if r.status_code == 401:                       # token died → refresh once, retry chunk
                tok = _reddit_oauth_token(force_refresh=True)
                if not tok:
                    break
                r = _rq.get("https://oauth.reddit.com/api/info", params={"id": ids_param},
                            headers={"Authorization": "Bearer " + tok, "User-Agent": ua},
                            timeout=25, proxies={"http": None, "https": None})
            if r.status_code == 429:                       # rate-limited → stop; use what we have
                _set_oauth_health("rate_limited",
                                  f"429 (reset {r.headers.get('x-ratelimit-reset')}s)")
                print(f"[liveness] oauth /api/info 429 — stopping early "
                      f"(reset {r.headers.get('x-ratelimit-reset')}s)", flush=True)
                break
            if r.status_code in (401, 403):                # 401 (after refresh) / 403 = IP flagged
                _set_oauth_health("ip_blocked" if r.status_code == 403 else "unauthorized",
                                  f"/api/info HTTP {r.status_code} (datacenter IP flagged or token "
                                  f"rejected)")
                print(f"[liveness] oauth /api/info HTTP {r.status_code} — datacenter IP likely "
                      f"flagged; falling back to Arctic", flush=True)
                break
            if r.status_code != 200:
                _set_oauth_health("error", f"/api/info HTTP {r.status_code}")
                print(f"[liveness] oauth /api/info HTTP {r.status_code} — stopping", flush=True)
                break
            _set_oauth_health("ok")
            rem = r.headers.get("x-ratelimit-remaining")
            for ch in ((r.json().get("data") or {}).get("children") or []):
                d = ch.get("data") or {}
                cid = str(d.get("id") or "").lower()
                if cid:
                    out[cid] = d
            if rem is not None:
                try:
                    if float(rem) < 5:                     # nearly out → pause the rest of the run
                        print(f"[liveness] oauth /api/info near rate limit ({rem}) — stopping "
                              f"early", flush=True)
                        break
                except (TypeError, ValueError):
                    pass
        except Exception as e:
            print(f"[liveness] oauth /api/info error: {e}", flush=True)
            break
    return out


def _oauth_comment_verdict(d):
    """'removed' / 'live' from a live /api/info comment record. Matches the Arctic verdict
    shape so the same downstream logic applies."""
    if not d:
        return None
    body = (d.get("body") or "").strip().lower()
    if body in ("[removed]", "[deleted]") or d.get("removed_by_category") or d.get("banned_by"):
        return "removed"
    if (d.get("author") or "") in ("[deleted]", "[removed]") and not body:
        return "removed"
    return "live"


def _comment_current_via_oauth(comment_url_or_cid, prefetched=None):
    """FU148 PRIMARY: current comment liveness via OAuth /api/info. Accepts a permalink URL or
    a bare cid. 'live' here is POSITIVE CURRENT confirmation (may restore a dead row). Returns
    'live'/'removed'/'absent' (id not returned by Reddit — likely hard-removed) / None (OAuth
    unavailable → caller falls back to Arctic)."""
    s = (comment_url_or_cid or "").strip()
    if "/" in s or "reddit.com" in s:
        _p, cid = _parse_comment_url(s)
    else:
        cid = s.lower()
    if not cid:
        return None
    if prefetched is not None:
        d = prefetched.get(cid)
        return _oauth_comment_verdict(d) if d else "absent"
    m = _reddit_info_batch([cid])
    if m is None:
        return None
    d = m.get(cid)
    return _oauth_comment_verdict(d) if d else "absent"


# ---------------------------------------------------------------------------
# FU144 — Reddit completed the anonymous lockout (staged closure: .json 403 → permalink
# .rss 403/404 → old.reddit login-wall reason=lor2; www is a JS-only shell; embed and
# search.rss 403 even from residential — probe-verified from a home IP AND the IPRoyal
# egress). The ONE working source left is the Arctic-Shift archive: IP-independent,
# ingests comments within SECONDS of posting, and re-crawls state ~1.5 days later
# (_meta.retrieved_2nd_on), so removals/edits are captured. Liveness is therefore
# "state as of the archive's last retrieval": an intact record = live, a captured
# [removed]/[deleted] shell (or removed_by_category) = STRONG removal, a missing id =
# weak 'absent' (never a status change).
# ---------------------------------------------------------------------------
_ARCTIC_API = "https://arctic-shift.photon-reddit.com/api"
_ARCTIC_LIVE_COOL = {"until": 0.0}   # short politeness backoff on 429/5xx


def _arctic_ids_fetch(kind, ids, timeout=25):
    """Batch-fetch full records for up to ~75 base36 ids from the Arctic-Shift by-id API.
    kind ∈ {'comments','posts'}. Returns {id_lower: record} (missing ids simply absent
    from the map), or None on transport failure / rate-limit. Never raises. NO proxy —
    the API is IP-independent, so this must never burn metered residential GB."""
    import time as _t
    import requests as _rq
    ids = sorted({str(i).strip().lower() for i in (ids or []) if str(i).strip()})
    if not ids:
        return {}
    if _t.time() < _ARCTIC_LIVE_COOL["until"]:
        return None
    try:
        r = _rq.get(f"{_ARCTIC_API}/{kind}/ids", params={"ids": ",".join(ids)},
                    timeout=timeout, proxies={"http": None, "https": None},
                    headers={"User-Agent": _BROWSER_UA})
        if r.status_code in (429, 503):
            _ARCTIC_LIVE_COOL["until"] = _t.time() + 60
            return None
        if r.status_code != 200:
            return None
        data = (r.json() or {}).get("data") or []
        return {str(rec.get("id") or "").lower(): rec for rec in data if isinstance(rec, dict)}
    except Exception:
        return None


def _arctic_meta_removed(rec):
    """FU145 — Arctic's ~1.5-day re-crawl records a removal that happened AFTER first ingest
    in `_meta`, NOT by overwriting `body`: a comment removed later keeps its ORIGINAL live text
    and gets `_meta.was_deleted_later=true` + `_meta.removal_type` ('removed' | 'deleted' |
    'removed by reddit' — all mean the content is gone from Reddit). Live-probe verified across
    400 re-crawled comments: 11/57 dead ones were visible ONLY via these `_meta` flags, which
    the body-only verdict missed → the "marks everything live" regression. Any removal_type
    counts as dead (a user-deleted own-account comment is still gone for reporting)."""
    m = (rec or {}).get("_meta") or {}
    return bool(m.get("was_deleted_later") or m.get("removal_type"))


def _arctic_comment_verdict(rec):
    """'removed' (STRONG — the archive captured the removal, at ingest OR on re-crawl) / 'live'
    (record intact as of its last retrieval) / None for a missing record (caller decides
    'absent'). NOTE 'live' here means "not confirmed removed as of the last crawl", NOT positive
    proof of CURRENT liveness — the re-crawl lags ~1.5d, so callers must NOT resurrect a dead
    row on this verdict (see _mark_live's allow_restore, FU43/FU126)."""
    if not rec:
        return None
    body = (rec.get("body") or "").strip().lower()
    if body in ("[removed]", "[deleted]") or rec.get("removed_by_category") \
            or rec.get("mod_removed") or _arctic_meta_removed(rec):
        return "removed"
    if (rec.get("author") or "") in ("[deleted]", "[removed]") and not body:
        return "removed"
    return "live"


def _arctic_post_verdict(rec):
    """Post-level analog. A LINK post has an empty selftext — empty is NOT removed;
    only the explicit shells / removed_by_category / re-crawl _meta flags count (FU145)."""
    if not rec:
        return None
    st = (rec.get("selftext") or "").strip().lower()
    ttl = (rec.get("title") or "").strip().lower()
    if st in ("[removed]", "[deleted]") or rec.get("removed_by_category") \
            or ttl == "[removed by reddit]" or _arctic_meta_removed(rec):
        return "removed"
    return "live"


def _comment_liveness_via_arctic(comment_url, prefetched=None):
    """FU144 PRIMARY comment-liveness signal. Returns 'live' / 'removed' / 'absent'
    (id not in the archive — weak, never a status change) / None (API unreachable —
    with prefetched maps this means the id wasn't prefetched either)."""
    _purl, cid = _parse_comment_url(comment_url or "")
    if not cid:
        return None
    if prefetched is not None:
        rec = prefetched.get(cid)
        return _arctic_comment_verdict(rec) if rec else "absent"
    m = _arctic_ids_fetch("comments", [cid])
    if m is None:
        return None
    rec = m.get(cid)
    return _arctic_comment_verdict(rec) if rec else "absent"


def _post_id_from_url(u):
    m = re.search(r"/comments/([a-z0-9]+)", (u or ""), re.IGNORECASE)
    return m.group(1).lower() if m else ""


def _post_liveness_via_arctic(post_url, prefetched=None):
    """FU144 post-liveness via the archive. Same verdict semantics as the comment fn."""
    pid = _post_id_from_url(post_url)
    if not pid:
        return None
    if prefetched is not None:
        rec = prefetched.get(pid)
        return _arctic_post_verdict(rec) if rec else "absent"
    m = _arctic_ids_fetch("posts", [pid])
    if m is None:
        return None
    rec = m.get(pid)
    return _arctic_post_verdict(rec) if rec else "absent"


def _comment_liveness_via_rss(comment_url, timeout=15):
    """Determine whether a specific Reddit comment is still live using
    its permalink RSS feed — the bypass for the JSON API being
    auth-gated for cloud IPs.

    How it works (verified empirically): requesting a comment's
    permalink RSS, `/r/<sub>/comments/<post>/comment/<cid>/.rss`,
    returns an <entry> for that comment when it's LIVE. When the
    comment is removed / deleted / nonexistent, Reddit omits it and
    serves the post (or parent) entries instead — so the comment id
    simply won't appear in the feed.

    Returns:
      'live'    — the comment id appears in its own permalink RSS
      'removed' — STRONG: the comment's own entry is a [removed]/[deleted] shell
      'absent'  — WEAK (FU43): feed fetched OK but the comment id isn't in it; a
                  capped/nested/flaky-proxy feed can omit a LIVE comment, so this is
                  NOT a confirmed removal (callers require stronger confirmation for
                  a reported deliverable)
      None      — couldn't fetch / parse (caller should fall back or
                  treat as inconclusive, NOT as removed)

    Routes through REDDIT_PROXY_URL (the worker that reaches Reddit
    RSS) when set, else direct www.reddit.com.
    """
    import requests as _requests
    import xml.etree.ElementTree as _ET
    if not comment_url:
        return None
    # Parse /r/SUB/comments/POSTID/.../COMMENTID from the URL.
    m = re.search(r"/r/([^/]+)/comments/([a-z0-9]+)(?:/[^/]*)*?/([a-z0-9]{4,12})/?(?:\?|$)",
                  comment_url, re.IGNORECASE)
    if not m:
        # Fallback: simpler parse — post id after /comments/, comment
        # id = last path segment.
        mp = re.search(r"/r/([^/]+)/comments/([a-z0-9]+)", comment_url, re.IGNORECASE)
        seg = [s for s in comment_url.split("?")[0].rstrip("/").split("/") if s]
        if not mp or not seg:
            return None
        sub, post_id, cid = mp.group(1), mp.group(2), seg[-1]
    else:
        sub, post_id, cid = m.group(1), m.group(2), m.group(3)
    cid = cid.lower()
    # Guard: if the "comment id" we parsed equals the post id, the URL
    # was a post link, not a comment link — can't check a comment.
    if cid == post_id.lower():
        return None
    # FU58: fetch via the shared helper (worker/direct primary + residential old.reddit.com fallback
    # on a block). Verdict logic below is unchanged.
    r = _reddit_rss_fetch(f"/r/{sub}/comments/{post_id}/comment/{cid}/.rss", timeout=timeout)
    if r is None or r.status_code != 200:
        return None
    body = r.text or ""
    if not body.lstrip().startswith("<?xml"):
        return None
    try:
        root = _ET.fromstring(body)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entries = root.findall("atom:entry", ns)
        for entry in entries:
            eid = (entry.find("atom:id", ns).text or "")
            if cid in eid.lower():
                # Reddit keeps a removed/deleted comment as a blanked-out shell — don't score it live.
                return "removed" if _rss_entry_is_removed(entry, ns) else "live"
        # FU75: our comment id isn't in the feed. Trust this as a removal ONLY when the feed is genuinely
        # WORKING (>=1 OTHER entry — the documented gone-behavior: Reddit serves the post/parent entries
        # and omits a removed comment). A parsed-but-EMPTY feed (zero entries) is a broken/blocked response
        # → inconclusive (None), never a removal. Callers (Option A) treat a working 'absent' as confirmed.
        if entries:
            return "absent"
        return None
    except Exception as e:
        print(f"[COMMENT-RSS] liveness parse failed for {comment_url}: {e}", flush=True)
        return None


def _comment_posted_at_via_rss(comment_url, timeout=15):
    """FU69: the comment's REAL publish time as a UTC 'YYYY-MM-DD HH:MM:SS' string, read from its
    permalink RSS <entry><published>, or None.

    Reddit now 403s the anonymous .json comment API broadly (verified: 403 to a browser UA on BOTH
    www + old.reddit.com, from a clean residential IP — so `fetch_reddit_comment_meta`'s created_utc
    path fails everywhere, proxy or not). But the SAME `/r/<sub>/comments/<post>/comment/<cid>/.rss`
    feed the liveness check uses still returns 200 and carries the comment's <published> date, and
    routes through the worker/residential RSS path (`_reddit_rss_fetch`). This is the reliable source.
    Mirrors `_comment_liveness_via_rss`'s parse (same entry-id match)."""
    import xml.etree.ElementTree as _ET
    from datetime import datetime as _dt, timezone as _tz
    if not comment_url:
        return None
    m = re.search(r"/r/([^/]+)/comments/([a-z0-9]+)(?:/[^/]*)*?/([a-z0-9]{4,12})/?(?:\?|$)",
                  comment_url, re.IGNORECASE)
    if not m:
        mp = re.search(r"/r/([^/]+)/comments/([a-z0-9]+)", comment_url, re.IGNORECASE)
        seg = [s for s in comment_url.split("?")[0].rstrip("/").split("/") if s]
        if not mp or not seg:
            return None
        sub, post_id, cid = mp.group(1), mp.group(2), seg[-1]
    else:
        sub, post_id, cid = m.group(1), m.group(2), m.group(3)
    cid = cid.lower()
    if cid == post_id.lower():
        return None
    r = _reddit_rss_fetch(f"/r/{sub}/comments/{post_id}/comment/{cid}/.rss", timeout=timeout)
    if r is None or r.status_code != 200:
        return None
    body = r.text or ""
    if not body.lstrip().startswith("<?xml"):
        return None
    try:
        root = _ET.fromstring(body)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("atom:entry", ns):
            eid = ((entry.find("atom:id", ns) is not None and entry.find("atom:id", ns).text) or "")
            if cid in eid.lower():
                # FU70: a Reddit COMMENT Atom entry has NO <published> (only the POST entry does) — its
                # real timestamp is in <updated>. Prefer <published> when present, else <updated>.
                pub = entry.find("atom:published", ns)
                raw = ((pub is not None and pub.text) or "").strip()
                if not raw:
                    upd = entry.find("atom:updated", ns)
                    raw = ((upd is not None and upd.text) or "").strip()
                if not raw:
                    return None
                try:
                    dt = _dt.fromisoformat(raw.replace("Z", "+00:00"))
                except ValueError:
                    return None
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=_tz.utc)
                return dt.astimezone(_tz.utc).strftime("%Y-%m-%d %H:%M:%S")
        return None
    except Exception as e:
        print(f"[COMMENT-RSS] posted_at parse failed for {comment_url}: {e}", flush=True)
        return None


def _fetch_comment_posted_at(comment_url):
    """FU69: fetch a comment's real publish time, returning (posted_at | None, reason). reason ∈
    {'filled','bad_url','not_found','no_created_utc'}. RSS FIRST (the .json comment API is broadly
    403'd now); the legacy .json created_utc path is a fallback for when a proxy/worker serves JSON."""
    from bulk_deploy import fetch_reddit_comment_meta, classify_reddit_url
    url = (comment_url or "").strip()
    info = classify_reddit_url(url) if url else None
    if not info or not info.get("comment_id"):
        return None, "bad_url"
    # FU148: OAuth /api/info created_utc is the comment's EXACT publish time (current, reliable);
    # FU144 Arctic created_utc is the fallback. Every anonymous Reddit door is login-walled.
    _cid144 = (info.get("comment_id") or "").lower()
    _cu = None
    if _cid144 and _reddit_oauth_enabled():
        _om144 = _reddit_info_batch([_cid144])
        _cu = ((_om144 or {}).get(_cid144) or {}).get("created_utc")
    if not _cu and _cid144:
        _m144 = _arctic_ids_fetch("comments", [_cid144])
        _cu = ((_m144 or {}).get(_cid144) or {}).get("created_utc")
    if _cu:
        import datetime as _dt144
        try:
            return (_dt144.datetime.utcfromtimestamp(int(_cu)).strftime("%Y-%m-%d %H:%M:%S"),
                    "filled")
        except (ValueError, TypeError, OSError):
            pass
    pa = _comment_posted_at_via_rss(url)
    if pa:
        return pa, "filled"
    # Fallback: the old JSON path (created_utc). Works only where JSON isn't 403'd.
    try:
        meta = fetch_reddit_comment_meta(url, reddit_get=_reddit_get_json)
    except Exception:
        meta = None
    pa = (meta or {}).get("posted_at")
    if pa:
        return pa, "filled"
    if meta and meta.get("found"):
        return None, "no_created_utc"
    return None, "not_found"


def _post_liveness_via_rss(post_url, timeout=15):
    """Liveness check for a POST url via its comment RSS feed.

    /r/<sub>/comments/<postid>/.rss returns the post's own entry (t3_<postid>)
    plus comment entries. A REMOVED/DELETED post keeps its comment tree (so the
    feed is NOT empty) but its t3_ entry becomes a blanked-out shell
    ('[removed]'/'[deleted]' body, '[deleted]' author) — so 'feed has entries =
    live' is WRONG. We key off the post's own t3_ entry instead.

    Returns 'live' / 'removed' / None(inconclusive). Retries transient
    failures (429 / proxy hiccup) so they don't read as inconclusive→error.
    """
    import requests as _requests
    import xml.etree.ElementTree as _ET
    import time as _t_post
    if not post_url:
        return None
    m = re.search(r"(/r/[^/]+/comments/([a-z0-9]+))", post_url, re.IGNORECASE)
    if not m:
        return None
    post_path, pid = m.group(1), m.group(2).lower()
    # FU58: shared fetch (worker/direct primary + residential old.reddit.com fallback on a block).
    r = _reddit_rss_fetch(f"{post_path}/.rss", params={"limit": 25}, timeout=timeout)
    if r is None:
        return None
    if r.status_code == 404:
        # FU75: a single 404 can be a transient/misrouted proxy blip; via _resolve_live_or_orphaned /
        # the post-URL path a false 404 would mark a live comment (or a whole group) dead. Confirm with
        # ONE re-read before trusting it — only a repeated 404 counts as gone.
        r2 = _reddit_rss_fetch(f"{post_path}/.rss", params={"limit": 25}, timeout=timeout)
        if r2 is not None and r2.status_code == 404:
            # FU130: Reddit now 404-WALLS datacenter traffic on these paths, so even a
            # DOUBLE 404 through the worker is not proof the post is gone — trusting it
            # would mass-flip live posts (and their comment groups) to removed. Confirm
            # via the one door that still works: the old.reddit HTML page (residential).
            pr = _fetch_old_reddit_html(f"{post_path}/")
            if pr is not None and pr.status_code == 200 and f"t3_{pid}" in (pr.text or "").lower():
                return None            # post demonstrably renders — the 404 was the wall
            if pr is not None and pr.status_code == 404:
                return "removed"       # residential ALSO 404s → genuinely gone
            return None                # can't confirm either way → never flip on a wall
        if r2 is None:
            return None                                    # re-read couldn't fetch → inconclusive
        r = r2                                             # fall through with the fresh result
    if r.status_code == 200 and (r.text or "").lstrip().startswith("<?xml"):
        try:
            root = _ET.fromstring(r.text)
        except Exception:
            return None
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entries = root.findall("atom:entry", ns)
        if not entries:
            # FU75: a removed POST keeps its comment tree, so a live OR removed post ALWAYS has entries
            # (at minimum its own t3_ shell). An empty feed is a broken/blocked response → inconclusive,
            # NOT a removal (matches the comment-liveness empty-feed guard).
            return None
        # The post's own t3_ entry carries the removal signal.
        for e in entries:
            eid = (e.find("atom:id", ns).text or "").lower()
            if eid == f"t3_{pid}":
                return "removed" if _rss_entry_is_removed(e, ns) else "live"
        # Post entry absent from its own feed → inconclusive; don't guess 'live' off the comments.
        return None
    return None


def _comment_liveness_via_pullpush(comment_url, timeout=12):
    """Best-effort liveness via the PullPush archive API — the fallback we consult ONLY when
    the live signal (comment-permalink RSS) couldn't be fetched (proxy hiccup / rate-limit),
    so a genuinely-live comment isn't lost to a flaky check.

    Queries https://api.pullpush.io/reddit/comment/search?ids=<cid> (direct, NOT through the
    Reddit proxy — PullPush is a separate host). Returns:
      'live'    — a record exists with a real body (the comment was posted and not archived
                  as removed/deleted)
      'removed' — the record's body is '[removed]' / '[deleted]'
      None      — no record / fetch error (inconclusive — caller should keep trying or skip)

    CAVEAT: PullPush is an ARCHIVE, not live state. A very recent comment may not be ingested
    yet (→ None), and a comment removed AFTER archival can still read 'live' here. It is only
    a tie-breaker for the inconclusive case, never an override of a confirmed RSS verdict."""
    import requests as _requests
    if not comment_url:
        return None
    info = None
    try:
        from bulk_deploy import classify_reddit_url
        info = classify_reddit_url(comment_url)
    except Exception:
        info = None
    cid = ((info or {}).get("comment_id") or "").strip().lower()
    if not cid:
        # Fallback: last path segment of the URL.
        seg = [s for s in comment_url.split("?")[0].rstrip("/").split("/") if s]
        cid = (seg[-1].lower() if seg else "")
    if not cid:
        return None
    try:
        r = _requests.get(
            "https://api.pullpush.io/reddit/comment/search",
            params={"ids": cid},
            headers={"User-Agent": REDDIT_USER_AGENT},
            timeout=timeout,
            proxies={"http": None, "https": None},
        )
        if r.status_code != 200:
            return None
        data = (r.json() or {}).get("data")
        if not isinstance(data, list) or not data:
            return None
        body = ((data[0] or {}).get("body") or "").strip().lower()
        if body in ("[removed]", "[deleted]"):
            return "removed"
        if body:
            return "live"
        return None
    except Exception as e:
        print(f"[PULLPUSH] liveness check failed for {comment_url}: {e}", flush=True)
        return None


def _parse_comment_url(u):
    """Return (post_url, comment_id) for a Reddit comment permalink, or (None, None) for /s/
    share links / unparseable URLs. comment_id is lowercased. Used to group comments by their
    parent post so a single post-feed fetch can confirm many comments at once."""
    import re as _re
    from urllib.parse import urlparse as _urlparse
    if not u or "/s/" in u:
        return (None, None)
    u_clean = u.strip().split("?")[0].rstrip("/")
    m = _re.search(
        r"(/r/[^/]+/comments/[^/]+(?:/[^/]+)?)(?:/([A-Za-z0-9]{4,12}))?$",
        u_clean,
    )
    if not m:
        return (None, None)
    post_path = m.group(1)
    comment_id = (m.group(2) or "").lower()
    try:
        parsed = _urlparse(u_clean)
        host = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else "https://www.reddit.com"
    except Exception:
        host = "https://www.reddit.com"
    return (f"{host}{post_path}", comment_id)


def _post_feed_scan(post_url, timeout=15):
    """Fetch a POST's comment RSS feed ONCE and return
    `(present_comment_ids | None, post_removed)`:
      - present_comment_ids: lowercased t1_<id> comment ids that are LIVE in the feed
        (removed/deleted comment shells excluded), or None when the feed can't be read.
      - post_removed: True when the post's OWN t3_<postid> entry is a [removed]/[deleted]
        shell (a removed POST keeps its comment tree, so the feed is still non-empty — the
        post's own entry is the signal). False/None otherwise.

    One fetch powers both the bulk live-confirm AND the orphaned-under-removed-post check."""
    import requests as _requests
    import re as _re
    import xml.etree.ElementTree as _ET
    if not post_url:
        return (None, False)
    m = _re.search(r"(/r/[^/]+/comments/([a-z0-9]+))", post_url, _re.IGNORECASE)
    if not m:
        return (None, False)
    pid = m.group(2).lower()
    # FU58: shared fetch (worker/direct primary + residential old.reddit.com fallback on a block).
    resp = _reddit_rss_fetch(f"{m.group(1)}/.rss", params={"limit": 100}, timeout=timeout)
    if resp is None:
        return (None, False)
    if resp.status_code == 404:
        # FU130: Reddit 404-WALLS datacenter traffic on these paths now — a worker 404 is
        # NOT proof the post is gone. Trusting it made this pre-pass mark WHOLE comment
        # groups dead (fresh reports flipped to 'replace' en masse). Only a residential
        # confirmation may kill a group: old.reddit HTML 404 = genuinely gone; a rendered
        # page (or no residential read) = never flip on a wall.
        pr = _fetch_old_reddit_html(f"{m.group(1)}/")
        if pr is not None and pr.status_code == 404:
            return (None, True)   # post gone entirely (confirmed via residential)
        return (None, False)
    if resp.status_code != 200 or not (resp.text or "").lstrip().startswith("<?xml"):
        return (None, False)
    try:
        root = _ET.fromstring(resp.text)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        present = set()
        post_removed = False
        for e in root.findall("atom:entry", ns):
            eid = (e.find("atom:id", ns).text or "")
            if eid.lower() == f"t3_{pid}":
                # The post's own entry — a [removed]/[deleted] shell means the post is gone.
                post_removed = _rss_entry_is_removed(e, ns)
                continue
            mm = _re.search(r"t1_(\w+)", eid)
            if not mm:
                continue
            # A removed/deleted comment appears as a blanked-out shell — don't count it present/live.
            if _rss_entry_is_removed(e, ns):
                continue
            present.add(mm.group(1).lower())
        return (present, post_removed)
    except Exception as e:
        print(f"[POST-FEED-RSS] parse failed for {post_url}: {e}", flush=True)
        return (None, False)


def _post_feed_present_comment_ids(post_url, timeout=15):
    """Backward-compatible wrapper around `_post_feed_scan` — returns just the set of
    live comment ids present in the post feed (or None when unreadable)."""
    present, _post_removed = _post_feed_scan(post_url, timeout=timeout)
    return present


def _reddit_comment_meta_via_rss(comment_url, timeout=15):
    """Fetch a comment's metadata via its permalink RSS feed — the
    cloud-IP-safe replacement for the JSON API that bulk-deploy relies
    on (Reddit gates `.json` for datacenter IPs, so the JSON path returns
    nothing on Railway and every row falls through to 'missing').

    Returns the SAME dict shape as
    `bulk_deploy.fetch_reddit_comment_meta`:
        {"body","posted_at","is_removed","found","author"}

    found=False  → feed couldn't be fetched/parsed (inconclusive; the
                   caller treats this as 'missing' and may fall back to
                   the JSON fetcher for local dev).
    found=True + is_removed=False → comment is live; `body`/`posted_at`/
                   `author` populated from the Atom entry.
    found=True + is_removed=True  → feed parsed but the comment id is
                   absent (removed/deleted) — same signal Check Live uses.

    Routes through REDDIT_PROXY_URL (the worker) when set.
    """
    import requests as _requests
    import xml.etree.ElementTree as _ET
    from html import unescape as _unescape
    from datetime import datetime as _dt, timezone as _tz

    out = {"body": None, "posted_at": None, "is_removed": False,
           "found": False, "author": None}
    if not comment_url:
        return out

    m = re.search(r"/r/([^/]+)/comments/([a-z0-9]+)(?:/[^/]*)*?/([a-z0-9]{4,12})/?(?:\?|$)",
                  comment_url, re.IGNORECASE)
    if not m:
        mp = re.search(r"/r/([^/]+)/comments/([a-z0-9]+)", comment_url, re.IGNORECASE)
        seg = [s for s in comment_url.split("?")[0].rstrip("/").split("/") if s]
        if not mp or not seg:
            return out
        sub, post_id, cid = mp.group(1), mp.group(2), seg[-1]
    else:
        sub, post_id, cid = m.group(1), m.group(2), m.group(3)
    cid = cid.lower()
    if cid == post_id.lower():
        return out  # post link, not a comment link

    # Use the POST-LEVEL comment feed (/comments/<post>/.rss?limit=100), NOT the comment-permalink
    # feed (which redirects to new-reddit and 403s the cloud IP). It carries every live comment's
    # entry (t1_<cid>) with body + author, so we locate <cid> within it. (FU58: fetched via
    # _reddit_rss_fetch — worker/direct primary + residential old.reddit.com fallback on a block.)
    rel_rss = f"/r/{sub}/comments/{post_id}/.rss"

    def _strip_tags(html):
        txt = re.sub(r"<[^>]+>", " ", html or "")
        return re.sub(r"\s+", " ", _unescape(txt)).strip()

    def _pub_to_stored(s):
        if not s:
            return None
        try:
            d = _dt.fromisoformat(s.strip().replace("Z", "+00:00"))
            if d.tzinfo:
                d = d.astimezone(_tz.utc).replace(tzinfo=None)
            return d.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return None

    # FU58: shared fetch — worker/direct primary (retries + capped Retry-After) then residential
    # old.reddit.com fallback on a block. Reddit's IP block is intermittent, so this recovers the feed
    # instead of falling straight through to 'missing' (which made bulk deploy report whole-run failures).
    r = _reddit_rss_fetch(rel_rss, params={"limit": 100}, timeout=timeout)
    text = (r.text if (r is not None and r.status_code == 200
                       and (r.text or "").lstrip().startswith("<?xml")) else None)
    if text is None:
        return out
    try:
        root = _ET.fromstring(text)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("atom:entry", ns):
            eid = (entry.findtext("atom:id", default="", namespaces=ns) or "")
            # The post feed also carries the post's own t3_<postid> entry and
            # every other comment; match ONLY this comment's t1_<cid> entry.
            if f"t1_{cid}" not in eid.lower():
                continue
            content = entry.findtext("atom:content", default="", namespaces=ns) or ""
            body = _strip_tags(content)
            author = entry.findtext("atom:author/atom:name", default="", namespaces=ns) or ""
            out["found"] = True
            out["body"] = body or None
            out["posted_at"] = _pub_to_stored(
                entry.findtext("atom:published", default="", namespaces=ns)
                or entry.findtext("atom:updated", default="", namespaces=ns))
            out["author"] = (author or "").strip().lstrip("/").replace("u/", "").strip() or None
            stripped = (body or "").strip().lower()
            out["is_removed"] = stripped in ("[removed]", "[deleted]")
            return out
        # Feed parsed but the comment id isn't in it → removed/deleted.
        out["found"] = True
        out["is_removed"] = True
        return out
    except Exception as e:
        print(f"[COMMENT-RSS-META] failed for {comment_url}: {e}", flush=True)
        return out


def _reddit_get(path, timeout=15, max_retries=3):
    """GET a Reddit API path. FU94 — FREE path first, metered residential LAST:

    1. Cloudflare worker (REDDIT_PROXY_URL) when set, else direct
       old.reddit.com — no proxy, costs nothing.
    2. Residential HTTP proxy (REDDIT_HTTP_PROXY) — ONE fallback attempt at
       old.reddit.com through the residential IP, only when the free path
       failed (blocked / HTML / exception). Before FU94 every JSON call was
       forced through the metered proxy, silently burning GB on check-live
       stats, subreddit fit/dup checks, user enrichment, etc. — and a dead
       (out-of-credit) proxy made all of them ~55s doomed calls.

    path should start with / e.g. /user/spez/about.json
    Retries transient errors (403/429/5xx, HTML-instead-of-JSON) on the FREE
    path; the residential attempt is single-shot.
    """
    import requests as _requests
    import time as _time
    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    base = proxy.rstrip("/") if proxy else "https://old.reddit.com"
    url = f"{base}{path}"
    # Browser UA: Reddit serves .json to a browser UA in places where it 403s a bot UA.
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
    headers = {"User-Agent": ua, "Accept": "application/json"}
    no_proxy = {"http": None, "https": None}   # pin the free path off any env HTTP(S)_PROXY

    def _is_json_ok(r):
        return r is not None and r.status_code == 200 and r.text.lstrip()[:1] != "<"

    last_exc = None
    last_resp = None
    for attempt in range(max_retries):
        try:
            if attempt > 0:
                wait = min(2 ** attempt * 2, 15)
                print(f"[REDDIT_GET] Retry {attempt}/{max_retries-1} in {wait}s for {path}", flush=True)
                _time.sleep(wait)
            print(f"[REDDIT_GET] {url} (transport={'worker' if proxy else 'direct'}, "
                  f"attempt={attempt+1})", flush=True)
            resp = _requests.get(url, headers=headers, timeout=timeout, proxies=no_proxy)
            # Retry on transient errors
            if resp.status_code in (429, 403, 500, 502, 503, 504) and attempt < max_retries - 1:
                print(f"[REDDIT_GET] Got {resp.status_code}, will retry", flush=True)
                last_resp = resp
                continue
            # Retry if we got HTML instead of JSON (blocked / interstitial)
            if resp.status_code == 200 and resp.text.lstrip()[:1] == "<" and attempt < max_retries - 1:
                print(f"[REDDIT_GET] Got HTML instead of JSON "
                      f"(Content-Type: {resp.headers.get('Content-Type','')}), will retry", flush=True)
                last_resp = resp
                continue
            last_resp = resp
            break
        except (_requests.exceptions.Timeout, _requests.exceptions.ConnectionError) as e:
            last_exc = e
            print(f"[REDDIT_GET] {type(e).__name__} on attempt {attempt+1}: {e}", flush=True)
            if attempt >= max_retries - 1:
                break

    if _is_json_ok(last_resp):
        return last_resp

    # FU94 — the free path is blocked/HTML/down: ONE metered residential attempt at
    # old.reddit.com (lighter bot-blocking than www; the browser UA is what gets .json through).
    hp = _reddit_http_proxies()
    if hp.get("http"):
        fb_url = f"https://old.reddit.com{path}"
        print(f"[REDDIT_GET] free path failed — residential fallback: {fb_url}", flush=True)
        try:
            fb = _requests.get(fb_url, headers=headers, timeout=timeout, proxies=hp)
            if _is_json_ok(fb):
                print("[REDDIT_GET] ✓ JSON via residential proxy", flush=True)
                return fb
            print(f"[REDDIT_GET] residential fallback failed (status={fb.status_code}, "
                  f"html={fb.text.lstrip()[:1] == '<'})", flush=True)
            if last_resp is None:
                last_resp = fb
        except Exception as fb_err:
            print(f"[REDDIT_GET] residential fallback error: {fb_err}", flush=True)

    if last_resp is not None:
        return last_resp
    if last_exc:
        raise last_exc
    raise RuntimeError(f"_reddit_get: no response for {path}")

# ---------------------------------------------------------------------------
# Background task system
# ---------------------------------------------------------------------------

@app.route("/api/debug/reddit-proxy")
def api_debug_reddit_proxy():
    """Test what the proxy returns for a Reddit .json URL — for debugging live checker."""
    import requests as _requests
    test_path = request.args.get("path") or "/r/test/comments/abc.json"
    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    ua = REDDIT_USER_AGENT
    results = {}
    # Test proxy
    if proxy:
        try:
            url = f"{proxy.rstrip('/')}{test_path}"
            resp = _requests.get(url, headers={"User-Agent": ua, "Accept": "application/json"}, timeout=15)
            results["proxy"] = {
                "url": url, "status": resp.status_code,
                "content_type": resp.headers.get("Content-Type", ""),
                "body_preview": resp.text[:500],
                "is_json": not resp.text.lstrip().startswith("<"),
            }
        except Exception as e:
            results["proxy"] = {"error": str(e)}
    else:
        results["proxy"] = {"error": "REDDIT_PROXY_URL not configured"}
    # Test direct
    try:
        url = f"https://www.reddit.com{test_path}"
        resp = _requests.get(url, headers={"User-Agent": ua, "Accept": "application/json"}, timeout=15)
        results["direct"] = {
            "url": url, "status": resp.status_code,
            "content_type": resp.headers.get("Content-Type", ""),
            "body_preview": resp.text[:500],
            "is_json": not resp.text.lstrip().startswith("<"),
        }
    except Exception as e:
        results["direct"] = {"error": str(e)}
    return jsonify(results)


def run_task(task_id, func, *args, **kwargs):
    """Run a function in background thread, storing result in DB."""
    try:
        result = func(*args, **kwargs)
        task_db = Database(DB_PATH)
        task_db.connect()
        task_db.update_task(task_id, "complete", result=result)
        task_db.close()
    except Exception as e:
        print(f"[TASK ERROR] {task_id}: {e}", flush=True)
        try:
            task_db = Database(DB_PATH)
            task_db.connect()
            task_db.update_task(task_id, "error", error=str(e))
            task_db.close()
        except Exception as e2:
            print(f"[TASK DB ERROR] {task_id}: {e2}", flush=True)

_task_threads = {}  # task_id -> threading.Thread
_inflight_lock = threading.Lock()
_inflight_tasks = {}  # dedup_key -> task_id (only while RUNNING)

def start_task(task_type, func, *args, pass_task_id=False, dedup_key=None, **kwargs):
    # In-flight dedup: if an identical generation for the same target is already
    # RUNNING, return that task_id instead of spawning a duplicate. This stops a
    # double-submit (page refresh re-firing the request, or a double-click) from
    # running the generation twice and producing duplicate/double output. Only
    # CONCURRENT duplicates are collapsed — a sequential re-generate (after the
    # first finished) still starts fresh.
    if dedup_key:
        with _inflight_lock:
            existing = _inflight_tasks.get(dedup_key)
        if existing:
            db = get_db()
            try:
                t = db.get_task(existing)
            finally:
                db.close()
            if t and t.get("status") == "running":
                print(f"[TASK] dedup: '{dedup_key}' already running as {existing} — reusing", flush=True)
                return existing
            # stale entry (task finished/gone) → drop it and start fresh
            with _inflight_lock:
                if _inflight_tasks.get(dedup_key) == existing:
                    del _inflight_tasks[dedup_key]

    task_id = str(uuid.uuid4())
    db = get_db()
    db.create_task(task_id, task_type)
    db.close()
    if pass_task_id:
        kwargs["_task_id"] = task_id
    if dedup_key:
        with _inflight_lock:
            _inflight_tasks[dedup_key] = task_id

    def _runner():
        try:
            run_task(task_id, func, *args, **kwargs)
        finally:
            if dedup_key:
                with _inflight_lock:
                    if _inflight_tasks.get(dedup_key) == task_id:
                        del _inflight_tasks[dedup_key]

    t = threading.Thread(target=_runner, daemon=True)
    _task_threads[task_id] = t
    t.start()
    return task_id

def make_generators():
    """Create fresh DB + generators for a background thread."""
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
    reddit_base = REDDIT_PROXY_URL.rstrip("/") if REDDIT_PROXY_URL else None
    db = Database(DB_PATH)
    db.connect()
    db.initialize()
    claude = ClaudeClient(api_key)
    sub_gen = SubredditGenerator(claude, reddit_base=reddit_base)
    post_gen = PostGenerator(claude, db)
    comment_gen = CommentGenerator(claude, db, reddit_base=reddit_base)
    return db, claude, sub_gen, post_gen, comment_gen

# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.route("/login")
def login_page():
    if session.get('user_email'):
        return redirect('/')
    error = request.args.get('error')
    return render_template("login.html", error=error)

@app.route("/auth/google")
def auth_google():
    if not _auth_enabled:
        return redirect('/')
    redirect_uri = url_for('auth_callback', _external=True)
    return google.authorize_redirect(redirect_uri)

@app.route("/auth/callback")
def auth_callback():
    if not _auth_enabled:
        return redirect('/')
    try:
        token = google.authorize_access_token()
        user_info = token.get('userinfo') or google.userinfo()
        email = user_info.get('email', '').lower()
        if email not in ALLOWED_EMAILS:
            return redirect('/login?error=' + f'{email} is not authorized. Contact your admin.')
        session['user_email'] = email
        session['user_name'] = user_info.get('name', email)
        session.permanent = True
        app.permanent_session_lifetime = __import__('datetime').timedelta(days=7)
        return redirect('/')
    except Exception as e:
        return redirect('/login?error=Authentication failed. Please try again.')

@app.route("/auth/logout")
def auth_logout():
    session.clear()
    return redirect('/login')

# ---------------------------------------------------------------------------
# Page route
# ---------------------------------------------------------------------------

@app.route("/")
@login_required
def index():
    return render_template("index.html")

# ---------------------------------------------------------------------------
# API: Dashboard
# ---------------------------------------------------------------------------

@app.route("/api/dashboard")
def api_dashboard():
    db = get_db()
    try:
        subs = db.list_subreddits()
        total_brands = sum(s["brand_count"] for s in subs)
        total_posts = sum(s["post_count"] for s in subs)
        total_comments = sum(s["comment_count"] for s in subs)
        return jsonify({
            "subreddits": len(subs),
            "brands": total_brands,
            "posts": total_posts,
            "comments": total_comments,
        })
    finally:
        db.close()

@app.route("/api/analytics/live-status")
def api_live_status_analytics():
    db = get_db()
    try:
        return jsonify(db.get_live_status_analytics())
    finally:
        db.close()


@app.route("/api/analytics/deployments")
def api_deployment_analytics():
    db = get_db()
    try:
        sid = request.args.get("subreddit_id", type=int)
        bid = request.args.get("brand_id", type=int)
        date_from = request.args.get("date_from") or None
        date_to = request.args.get("date_to") or None
        result = db.get_deployment_analytics(subreddit_id=sid, brand_id=bid, date_from=date_from, date_to=date_to)
        return jsonify(result)
    finally:
        db.close()

# ---------------------------------------------------------------------------
# API: Subreddits
# ---------------------------------------------------------------------------

def _parse_live_param():
    """Parse ?live=0|1|all into the value db helpers expect.
    None = both (rare, mostly for admin/debug)
    False = regular only (default — existing pages behave as before)
    True = live only (Live Subreddits page calls with this)
    """
    raw = request.args.get("live")
    if raw is None or raw == "":
        return False
    if raw in ("1", "true", "yes"):
        return True
    if raw == "all":
        return None
    return False


@app.route("/api/subreddits")
def api_list_subreddits():
    db = get_db()
    try:
        return jsonify(db.list_subreddits(live=_parse_live_param()))
    finally:
        db.close()

@app.route("/api/subreddits/<int:sid>")
def api_get_subreddit(sid):
    db = get_db()
    try:
        sub = db.get_subreddit(sid)
        if not sub:
            return jsonify({"error": "Not found"}), 404
        sub["stats"] = db.get_stats_for_subreddit(sid)
        sub["brands"] = db.list_brands(sid)
        return jsonify(sub)
    finally:
        db.close()

@app.route("/api/subreddits/<int:sid>", methods=["DELETE"])
def api_delete_subreddit(sid):
    db = get_db()
    try:
        sub = db.get_subreddit(sid)
        if not sub:
            return jsonify({"error": "Not found"}), 404
        db.delete_subreddit(sid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/subreddits/<int:sid>/owner", methods=["PUT"])
def api_set_subreddit_owner(sid):
    db = get_db()
    try:
        data = request.json
        username = data.get("username", "")
        db.set_subreddit_owner(sid, username)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/subreddits", methods=["POST"])
def api_create_subreddit():
    db = get_db()
    try:
        data = request.json
        name = (data.get("name") or "").strip()
        if not name:
            return jsonify({"error": "Subreddit name is required"}), 400
        # Check for duplicate name
        existing = db.conn.execute("SELECT id FROM subreddits WHERE LOWER(name) = LOWER(?)", (name,)).fetchone()
        if existing:
            return jsonify({"error": f"Subreddit '{name}' already exists"}), 409
        sid = db.create_subreddit(
            name=name,
            domain=data.get("domain", ""),
            description=data.get("description", ""),
            rules=data.get("rules", "[]"),
            sidebar=data.get("sidebar", ""),
            welcome_message=data.get("welcome_message", ""),
        )
        return jsonify({"id": sid})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()

# ---------------------------------------------------------------------------
# API: Brands
# ---------------------------------------------------------------------------

def _persist_brand_personas(db, brand_id, data):
    """If the add-brand payload carries a reviewed `personas` list (from Auto-analyze),
    persist it onto the new brand. No-op when absent/empty/malformed — personas can
    still be generated later (lazily on first generation or via Regenerate)."""
    personas = data.get("personas")
    if isinstance(personas, list) and personas:
        try:
            db.update_brand(brand_id, personas=json.dumps(personas))
        except Exception as e:
            print(f"[add-brand] persona persist skipped: {e}", flush=True)


def _content_context_from_payload(data, stored=None):
    """FU212 — the Edit Brand / add-brand payload's `content_context` ({mine: [text], auto: [item],
    dismissed: [text]}) merged onto the stored value, so every reading whose text is unchanged is kept
    and an auto line removed in the UI is dismissed. Returns a JSON string, or None when absent."""
    cc = (data or {}).get("content_context")
    if not isinstance(cc, dict):
        return None
    from generators.brand_enrichment import ci_merge_state, ci_load
    base = ci_load(stored)
    if cc.get("auto_generated_at") and not base["auto_generated_at"]:
        base["auto_generated_at"] = str(cc.get("auto_generated_at"))
    merged = ci_merge_state(
        base,
        mine_texts=([str(t) for t in cc["mine"]] if isinstance(cc.get("mine"), list) else None),
        auto_items=(cc["auto"] if isinstance(cc.get("auto"), list) else None),
        dismissed=(cc["dismissed"] if isinstance(cc.get("dismissed"), list) else None))
    return json.dumps(merged, ensure_ascii=False)


def _persist_content_context(db, brand_id, data):
    """FU212: persist Auto-analyze's reviewed content instructions onto a new brand. Graceful."""
    try:
        cc = _content_context_from_payload(data)
        if cc is not None:
            db.update_brand(brand_id, content_context=cc)
    except Exception as e:
        print(f"[add-brand] content instructions persist skipped: {e}", flush=True)


def _extract_brand_enrichment_fields(data):
    """Pull the 7 GEO enrichment fields out of a request payload.

    List fields (use_cases/pain_points/features/competitors) are JSON-stringified
    for storage. Missing keys map to None so `update_brand` leaves them unchanged.
    """
    out = {}
    for scalar in ("category", "audience"):
        if scalar in data:
            val = data.get(scalar)
            out[scalar] = val.strip() if isinstance(val, str) else val
    # `use_cases` / `pain_points` / `features` / `competitors` /
    # `search_subreddits` are plain JSON list-of-strings.
    for listf in ("use_cases", "pain_points", "features", "competitors", "search_subreddits",
                  "manual_competitors"):   # FU210
        if listf in data:
            v = data.get(listf)
            if v is None:
                out[listf] = None
            elif isinstance(v, list):
                out[listf] = json.dumps([str(x).strip() for x in v if str(x).strip()])
            elif isinstance(v, str):
                # Accept newline- or comma-separated free text from the form
                items = [s.strip() for s in v.replace("\n", ",").split(",") if s.strip()]
                out[listf] = json.dumps(items)
    # `focus` is a JSON list of {phrase, applies_when} dicts. Two input
    # syntaxes are accepted from the textarea:
    #   1. plain phrase per line:        `fiberglass-free`
    #      → {phrase: "fiberglass-free", applies_when: []}  (auto-detect)
    #   2. phrase + manual scope keywords:
    #      `fiberglass-free | mattress, foam`
    #      → {phrase: "fiberglass-free", applies_when: ["mattress","foam"]}
    # API callers can also pass an explicit JSON list of dicts, which is
    # forwarded as-is after normalisation. Plain string entries inside a
    # list are coerced to {phrase: s, applies_when: []} for backwards
    # compatibility with the old `[str]` shape.
    if "focus" in data:
        v = data.get("focus")
        if v is None:
            out["focus"] = None
        else:
            entries = []
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, dict):
                        phrase = str(item.get("phrase", "")).strip()
                        if not phrase:
                            continue
                        aw = item.get("applies_when") or []
                        if not isinstance(aw, list):
                            aw = []
                        aw = [str(x).strip() for x in aw if str(x).strip()]
                        entries.append({"phrase": phrase, "applies_when": aw})
                    elif isinstance(item, str) and item.strip():
                        e = _parse_focus_line(item)
                        if e:
                            entries.append(e)
            elif isinstance(v, str):
                # Split on newlines only — commas are now part of the
                # applies_when keyword list (e.g. "X | a, b"). Each line
                # becomes one phrase entry.
                for line in v.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    e = _parse_focus_line(line)
                    if e:
                        entries.append(e)
            # De-duplicate by phrase (case-insensitive), keep last.
            dedup = {}
            for e in entries:
                if e and e.get("phrase"):
                    dedup[e["phrase"].lower()] = e
            out["focus"] = json.dumps(list(dedup.values()))
    if "enriched_at" in data:
        out["enriched_at"] = data.get("enriched_at")
    # EEAT byline (brand-supplied, never fabricated) + logo URL (publisher schema) — string fields.
    for sf in ("author_name", "author_title", "reviewer_name", "reviewer_title", "disclosure",
               "logo_url",
               "known_sources"):   # FU134: JSON list of operator-supplied source URLs
        if sf in data:
            v = data.get(sf)
            out[sf] = v.strip() if isinstance(v, str) else v
    # competitor_domains: {name: domain} map (from Auto-analyze or manual edit), JSON-stored.
    if "competitor_domains" in data:
        v = data.get("competitor_domains")
        if v is None:
            out["competitor_domains"] = None
        elif isinstance(v, dict):
            cd = {}
            for n, dom in v.items():
                n = str(n).strip()
                dom = str(dom or "").strip()
                if n and dom:
                    cd[n] = dom
            out["competitor_domains"] = json.dumps(cd)
        elif isinstance(v, str):
            out["competitor_domains"] = v  # already JSON
    return out


def _parse_focus_line(line):
    """Parse one focus textarea line into a {phrase, applies_when} dict.

    Accepts:
      "fiberglass-free"                  → applies_when=[]
      "fiberglass-free | mattress, foam" → applies_when=["mattress","foam"]
      "fiberglass-free|mattress|foam"    → applies_when=["mattress","foam"]
    Returns None if the phrase part is empty.
    """
    if not isinstance(line, str):
        return None
    parts = [p.strip() for p in line.split("|")]
    phrase = parts[0] if parts else ""
    if not phrase:
        return None
    applies_when = []
    if len(parts) > 1:
        # Anything after the first `|` is treated as keyword scope.
        # Join the remaining segments with commas so both
        # `phrase | a, b` and `phrase | a | b` shapes work.
        tail = ",".join(parts[1:])
        applies_when = [s.strip() for s in tail.split(",") if s.strip()]
    return {"phrase": phrase, "applies_when": applies_when}

@app.route("/api/subreddits/<int:sid>/brands")
def api_list_brands(sid):
    db = get_db()
    try:
        return jsonify(db.list_brands(sid))
    finally:
        db.close()

@app.route("/api/subreddits/<int:sid>/brands", methods=["POST"])
def api_add_brand(sid):
    db = get_db()
    try:
        data = request.json
        enrich_fields = _extract_brand_enrichment_fields(data)
        enrich_fields.pop("manual_competitors", None)   # FU210: set in Edit Brand, not at creation
        bid = db.add_brand(
            subreddit_id=sid,
            name=data["name"],
            domain_url=data.get("domain_url", ""),
            context=data.get("context", ""),
            keywords=json.dumps(data.get("keywords", [])),
            **enrich_fields,
        )
        _persist_brand_personas(db, bid, data)
        _persist_content_context(db, bid, data)   # FU212
        return jsonify({"id": bid})
    finally:
        db.close()

@app.route("/api/brands", methods=["POST"])
def api_add_brand_standalone():
    db = get_db()
    try:
        data = request.json
        enrich_fields = _extract_brand_enrichment_fields(data)
        enrich_fields.pop("manual_competitors", None)   # FU210: set in Edit Brand, not at creation
        bid = db.add_brand(
            subreddit_id=data.get("subreddit_id") or None,
            name=data["name"],
            domain_url=data.get("domain_url", ""),
            context=data.get("context", ""),
            keywords=json.dumps(data.get("keywords", [])),
            **enrich_fields,
        )
        _persist_brand_personas(db, bid, data)
        _persist_content_context(db, bid, data)   # FU212
        return jsonify({"id": bid})
    finally:
        db.close()

@app.route("/api/brands/<int:bid>", methods=["PUT"])
def api_update_brand(bid):
    db = get_db()
    try:
        data = request.json
        enrich_fields = _extract_brand_enrichment_fields(data)
        # FU212: content instructions — merged onto the stored value (readings kept, removed auto lines dismissed)
        try:
            _cc = _content_context_from_payload(data, (db.get_brand(bid) or {}).get("content_context"))
            if _cc is not None:
                enrich_fields["content_context"] = _cc
        except Exception as e:
            print(f"[brands] content instructions merge skipped: {e}", flush=True)
        # FU210: "your competitors" is always a SUBSET of the full competitor list, so every other
        # consumer of `competitors` (posts, comments, blog curation) still sees them.
        if enrich_fields.get("manual_competitors") is not None:
            try:
                _mine = [str(x).strip() for x in json.loads(enrich_fields["manual_competitors"]) if str(x).strip()]
                if enrich_fields.get("competitors") is not None:
                    _all = json.loads(enrich_fields["competitors"])
                else:
                    _all = json.loads((db.get_brand(bid) or {}).get("competitors") or "[]")
                _all = [str(x).strip() for x in (_all or []) if str(x).strip()]
                for _m in _mine:
                    if _m.lower() not in {a.lower() for a in _all}:
                        _all.append(_m)
                enrich_fields["competitors"] = json.dumps(_all)
            except Exception as e:
                print(f"[brands] manual competitors merge skipped: {e}", flush=True)
        # FU150 (#4): operator-set CANONICAL PER-PRODUCT pricing (durable fix when the site bot-walls
        # the fetch). Accept a full `key_facts` object, a per-product `key_facts_pricing_items` list
        # ([{product,value}], from the UI's `Product | Price` textarea), or a single `key_facts_pricing`
        # string. MERGE-UPSERTS by product so a routine save never drops an auto-synced product.
        kf_update = None
        kf_note = ""   # FU238: what the save removed, surfaced to the operator
        _kf_items_in = data.get("key_facts_pricing_items")
        if isinstance(data.get("key_facts"), dict):
            kf_update = json.dumps(data["key_facts"])
        elif isinstance(_kf_items_in, list) or (data.get("key_facts_pricing") or "").strip():
            from generators.blog_gen import _kf_pricing_items, _kf_slug, _drop_nameless_when_named
            import time as _time
            _existing = db.get_brand(bid) or {}
            try:
                kf = json.loads(_existing.get("key_facts") or "{}")
            except Exception:
                kf = {}
            if not isinstance(kf, dict):
                kf = {}
            _now = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())
            _dom = (_existing.get("domain_url") or "").strip()
            by = {_kf_slug(i.get("product")): i for i in _kf_pricing_items(kf)}   # migrate + key by product
            _incoming = _kf_items_in if isinstance(_kf_items_in, list) else \
                [{"product": "", "value": data.get("key_facts_pricing")}]
            _incoming_slugs = set()
            for it in _incoming:
                prod = str((it or {}).get("product") or "").strip()
                val = str((it or {}).get("value") or "").strip()
                if not val:
                    continue
                _incoming_slugs.add(_kf_slug(prod))
                by[_kf_slug(prod)] = {"product": prod, "value": val, "source_url": _dom,
                                      "verified_at": _now, "operator_set": True}
            # FU238: the textarea is AUTHORITATIVE for EVERY line it shows, operator-set or not.
            # FU163 exempted auto-synced items here, reasoning that the generation sync manages them
            # — but the box RENDERS them (it maps over every stored item), so the operator deletes a
            # line, saves, and the row silently survives with no way to tell which lines are
            # deletable. That is how a stale auto-synced TRT price outlived an operator who removed
            # it. What the box shows, the box owns.
            _removed = [it for s, it in by.items() if s not in _incoming_slugs]
            by = {s: it for s, it in by.items() if s in _incoming_slugs}
            # FU163: a nameless general item must not coexist with named products (a separate tier is NAMED).
            _final_items, _dropped_nameless = _drop_nameless_when_named(list(by.values()))
            # FU238: say what the save removed. It used to drop items silently, so an operator who
            # had just deleted a price had no way to know whether anything happened.
            if _removed or _dropped_nameless:
                _names = [str(it.get("product") or "").strip() or "the general price" for it in _removed]
                if _dropped_nameless:
                    _names.append("the general price (a named product price replaces it)")
                kf_note = "Removed from canonical pricing: " + ", ".join(_names)
                print(f"[app] canonical pricing ({_existing.get('name')}): {kf_note}", flush=True)
            if _final_items:
                kf["pricing"] = {"items": _final_items}
            else:
                kf.pop("pricing", None)   # operator cleared all pricing lines
            kf_update = json.dumps(kf)
        # FU177: operator-set CANONICAL BRAND FACTS — free-form lines carrying the SAME authority as a
        # locked price (rendered by _canonical_facts_block AND injected as citable subject evidence).
        # Independent of the pricing branch above so one save can set either or both. `key_facts_facts`
        # is the raw textarea and is AUTHORITATIVE: a line the operator deleted is removed.
        if "key_facts_facts" in data or isinstance(data.get("key_facts_fact_items"), list):
            from generators.blog_gen import _parse_fact_lines, _kf_fact_items
            if kf_update is not None:
                kf2 = json.loads(kf_update)
            else:
                try:
                    kf2 = json.loads((db.get_brand(bid) or {}).get("key_facts") or "{}")
                except Exception:
                    kf2 = {}
            if not isinstance(kf2, dict):
                kf2 = {}
            _fi_in = data.get("key_facts_fact_items")
            _fact_items = (_kf_fact_items({"facts": {"items": _fi_in}}) if isinstance(_fi_in, list)
                           else _parse_fact_lines(data.get("key_facts_facts") or ""))
            if _fact_items:
                kf2["facts"] = {"items": _fact_items}
            else:
                kf2.pop("facts", None)   # operator cleared every line
            kf_update = json.dumps(kf2)
        db.update_brand(
            brand_id=bid,
            name=(data.get("name") or "").strip() or None,   # FU84: rename (exact casing followed)
            context=data.get("context"),
            domain_url=data.get("domain_url"),
            keywords=json.dumps(data["keywords"]) if "keywords" in data else None,
            key_facts=kf_update,   # FU150
            **enrich_fields,
        )
        out = {"ok": True}
        if kf_note:
            out["pricing_note"] = kf_note      # FU238: what the canonical-pricing save removed
        # FU217: say what the Content instructions save kept and what it could not — lines past the
        # 20-line limit, merged duplicates and lines cut at 300 characters used to vanish silently.
        _cc_in = (data or {}).get("content_context")
        if isinstance(_cc_in, dict) and isinstance(_cc_in.get("mine"), list):
            from generators.brand_enrichment import ci_mine_report
            _rep = ci_mine_report(_cc_in["mine"])
            if _rep["dropped"] or _rep["duplicates"] or _rep["truncated"]:
                out["content_instructions"] = _rep
        return jsonify(out)
    finally:
        db.close()

@app.route("/api/brands/<int:bid>/competitor-cache/delete", methods=["POST"])
def api_brand_competitor_cache_delete(bid):
    """FU160: remove specific competitor entries (by cache slug) from the brand's competitor_facts."""
    db = get_db()
    try:
        slugs = [str(s).strip().lower() for s in ((request.json or {}).get("slugs") or [])
                 if str(s).strip()]
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        try:
            cf = json.loads(brand.get("competitor_facts") or "{}")
        except Exception:
            cf = {}
        if not isinstance(cf, dict):
            cf = {}
        removed = [s for s in slugs if s in cf]
        for s in removed:
            cf.pop(s, None)
        if removed:
            db.update_brand(bid, competitor_facts=json.dumps(cf))
        return jsonify({"ok": True, "removed": removed, "remaining": len(cf)})
    finally:
        db.close()

def _clean_price_links(payload, max_brands=12, max_urls=3):
    """FU213 (Change 5) — validate the operator's price-page links into the stored shape
    {slug: {name, urls, updated_at}}. http/https only, at most 3 links per brand, 12 brands. A brand
    sent with an EMPTY link box is returned in `drop` so the caller can remove its entry."""
    from generators.blog_gen import _kf_slug
    out, drop = {}, []
    now = _fu128_time.strftime("%Y-%m-%dT%H:%M:%SZ", _fu128_time.gmtime())
    for row in (payload or [])[:max_brands]:
        if not isinstance(row, dict):
            continue
        nm = str(row.get("name") or "").strip()
        if not nm:
            continue
        raw = row.get("urls")
        if isinstance(raw, str):
            raw = raw.replace(",", "\n").split("\n")
        urls = []
        for u in (raw or []):
            u = str(u).strip()
            if not u:
                continue
            if not re.match(r"^https?://\S+\.\S+", u, re.I):
                continue
            if u not in urls:
                urls.append(u)
            if len(urls) >= max_urls:
                break
        slug = _kf_slug(nm)
        if not slug:
            continue
        if urls:
            out[slug] = {"name": nm, "urls": urls, "updated_at": now}
        else:
            drop.append(slug)
    return out, drop


def _save_price_links(db, brand, rows):
    """Merge validated rows into EVERY stored copy of this brand (same name), the way Edit Brand
    already saves brand-level fields. A row sent with an empty box removes that brand's entry;
    brands not sent are untouched. Returns the merged map."""
    clean, drop = _clean_price_links(rows)
    try:
        cur = json.loads(brand.get("price_links") or "{}")
    except Exception:
        cur = {}
    if not isinstance(cur, dict):
        cur = {}
    cur.update(clean)
    for s in drop:
        cur.pop(s, None)
    blob = json.dumps(cur)
    targets = [brand["id"]]
    try:
        targets = [b["id"] for b in db.get_all_brands()
                   if (b.get("name") or "").strip().lower() == (brand.get("name") or "").strip().lower()] \
            or targets
    except Exception:
        pass
    for bid in targets:
        try:
            db.update_brand(bid, price_links=blob)
        except Exception as e:
            print(f"[price-links] save failed for brand {bid}: {e}", flush=True)
    return cur


# --------------------------------------------------------------- FU214: the pasted PRICE TABLE
# The operator already HAS the pricing — in a sheet, a doc, a few typed lines. Before this round the
# only ways to give it to the tool were a link, a one-row inline edit, or an answer to a pause, and a
# competitor price could only ever be ONE figure with no product attached. Here they paste it in
# whatever shape it is, a single small parse call turns it into rows, and CODE decides what survives.
_PRICE_TABLE_MAX_ROWS = 40
_PRICE_TABLE_MAX_BRANDS = 12


def _clean_price_rows(payload, known_names=None, subject="", max_rows=_PRICE_TABLE_MAX_ROWS,
                      max_brands=_PRICE_TABLE_MAX_BRANDS, verbatim_text=None):
    """FU214 (Change 2) — validate parsed/edited rows into the stored shape, keyed by brand slug:
    {slug: {name, rows: [{product, kind, value, value_max, basis, url, raw, updated_at}]}}.

    The FU213 discipline, applied to a paste: the MODEL parses, CODE decides. Every figure must appear
    VERBATIM in the pasted text when `verbatim_text` is supplied (so a number the model invented can
    never reach a cell), `kind` is normalised to the five allowed values, two figures typed as `exact`
    become a `range`, a brand name is matched to a known competitor by slug containment, a url must be
    http(s), and the caps bound the whole thing. Returns (stored_map, dropped[{raw, why}], flagged[]).
    `flagged` = rows whose brand matched none of `known_names` — kept, so a typo is VISIBLE rather than
    silently a new brand."""
    from generators.blog_gen import (_kf_slug, _PRICE_FIG_RE, _norm_price_kind, _fig_in_text,
                                     _norm_price_composition,   # FU251
                                     _SALE_WORD_RE,             # FU266
                                     _is_priced, _range_in_text)
    out, dropped, flagged = {}, [], []
    now = _fu128_time.strftime("%Y-%m-%dT%H:%M:%SZ", _fu128_time.gmtime())
    known = [str(n).strip() for n in (known_names or []) if str(n).strip()]
    if subject and subject.strip():
        known = known + [subject.strip()]

    def _match_known(nm):
        """Same question, same rule as the comparison field: whole-word matching, so "Ro" never
        swallows "Rory" and "Dr. Brown's" still finds "Dr Browns"."""
        for k in known:
            if _is_priced(nm, [k]):
                return k
        return ""

    # FU259 — a price TYPED into the Price column needs no currency symbol to be unambiguous: the
    # column is headed "Price" and the operator is the authority. Rejecting "28.99" dropped the row
    # silently, which on a real run threw away all seven rows an operator entered. Scoped to typed
    # rows: when `verbatim_text` is supplied the figure must still appear in the paste exactly as
    # written, so nothing a model produced can gain a symbol it never read.
    _cur = "$"
    if verbatim_text is None:
        for _r in (payload or []):
            if not isinstance(_r, dict):
                continue
            _m = re.search(r"[$£€¥₹]", str(_r.get("value") or "") + str(_r.get("value_max") or ""))
            if _m:
                _cur = _m.group(0)
                break

    def _with_currency(v):
        """A bare number becomes a figure in the currency the operator is already using."""
        if verbatim_text is not None:
            return v
        return (_cur + v) if re.fullmatch(r"\d[\d,]*(?:\.\d+)?", v.strip()) else v

    for row in (payload or [])[:max_rows]:
        if not isinstance(row, dict):
            continue
        raw = str(row.get("raw") or "").strip()[:200]
        nm = str(row.get("brand") or row.get("name") or "").strip()
        if not nm:
            dropped.append({"raw": raw or "(no brand)", "why": "no brand name"})
            continue
        kind = _norm_price_kind(row.get("kind"))
        figs = []
        for key in ("value", "value_max"):
            v = _with_currency(str(row.get(key) or "").strip())
            if not v:
                continue
            m = _PRICE_FIG_RE.search(v)
            if not m:
                if key == "value" and kind != "none":
                    dropped.append({"raw": raw or f"{nm} {v}",
                                    "why": f"'{v}' is not a price figure"})
                    figs = None
                    break
                continue
            fig = m.group(0).strip()
            # FU214: the upper bound of a range is commonly typed WITHOUT the currency symbol
            # ("$28.99-29.99"), so accept it when the pasted text shows the pair as a range.
            _ok = (not verbatim_text) or _fig_in_text(fig, verbatim_text) or (
                key == "value_max" and figs and _range_in_text(figs[0], fig, verbatim_text))
            if not _ok:
                dropped.append({"raw": raw or f"{nm} {fig}",
                                "why": f"{fig} is not in the text you pasted"})
                figs = None
                break
            figs.append(fig)
        if figs is None:
            continue
        if kind != "none" and not figs:
            dropped.append({"raw": raw or nm, "why": "no price given"})
            continue
        if len(figs) > 1 and kind in ("exact", "from"):
            kind = "range"      # two figures typed as one price ARE a range
        value = figs[0] if figs else ""
        value_max = figs[1] if (len(figs) > 1 and kind == "range") else ""
        url = str(row.get("url") or "").strip()
        if url and not re.match(r"^https?://\S+\.\S+", url, re.I):
            url = ""
        hit = _match_known(nm)
        display = hit or nm
        if not hit:
            flagged.append(display)
        slug = _kf_slug(display)
        if not slug:
            continue
        if slug not in out and len(out) >= max_brands:
            dropped.append({"raw": raw or display,
                            "why": f"more than {max_brands} brands — this one was not kept"})
            continue
        ent = out.setdefault(slug, {"name": display, "rows": []})
        ent["rows"].append({"product": str(row.get("product") or "").strip()[:80],
                            "kind": kind, "value": value, "value_max": value_max,
                            "basis": str(row.get("basis") or "").strip()[:80],
                            # FU251: what the price COVERS. A closed set, so it can be rendered,
                            # compared across rows and used to fill an "Included?" column — the one
                            # question a comparison table asks that the ledger could never answer.
                            "composition": _norm_price_composition(row.get("composition")),
                            # FU266 — a price the OPERATOR typed was never tested for sale wording:
                            # `_price_is_sale` has two call sites and both are page-fetch paths, on
                            # the reasoning that a typed figure has nothing to re-check. Meanwhile
                            # the article prints "regular list prices" over the whole table. This
                            # does not reject their figure — they are the authority on it — it
                            # records what their own words say, so the cell and the note can be
                            # honest. Read from what they TYPED, never inferred.
                            "sale": bool(_SALE_WORD_RE.search(
                                str(row.get("value") or "") + " " + str(row.get("basis") or "")
                                + " " + raw)),
                            "url": url, "raw": raw, "updated_at": now})
    return out, dropped, sorted(set(flagged))


def _parse_failure_message(claude, fallback):
    """What to tell the operator when a paste-parse call returns nothing usable. When the API itself
    failed (no credit, a bad key, an outage) that is the message — blaming the paste sends them off
    re-formatting text that was never the problem. Only an unreadable reply blames the paste."""
    le = (getattr(claude, "last_error", "") or "").strip()
    if le and not le.startswith("JSON parse error"):
        return le
    return fallback


def _brand_name_twins(db, brand):
    """Every stored brand record with this brand's name. Operator input is saved on all of them —
    the same rule `_save_price_links` and `_save_price_table` already follow, factored out."""
    try:
        return [b["id"] for b in db.get_all_brands()
                if (b.get("name") or "").strip().lower()
                == (brand.get("name") or "").strip().lower()] or [brand["id"]]
    except Exception:
        return [brand["id"]]


def _blog_price_rows_from_sets(brand, set_name=""):
    """FU265 — a named set flattened to the ROW LIST the UI and the pin both speak.

    The brand stores {<slug>: {name, rows}}; a blog's pin stores the flat list the operator edits,
    so re-opening a blog shows exactly the rows it was generated with."""
    from generators.blog_gen import price_set_rows
    out = []
    for _slug, ent in (price_set_rows(brand, set_name) or {}).items():
        if not isinstance(ent, dict):
            continue
        for r in (ent.get("rows") or []):
            if isinstance(r, dict):
                out.append(dict(r, brand=ent.get("name") or _slug))
    return out


def _brand_for_regenerate(brand, blog):
    """FU265 — a regenerate reproduces THIS blog's prices.

    It used to read the brand's table as it stands NOW, so rows entered for a DIFFERENT blog
    rewrote a published article's figures. The pin wins; a blog generated before the pin existed
    falls back to its named set, then to Default, which is exactly today's behaviour for all 226
    stored blogs. Extracted from the regenerate route so the rule can be tested at all.
    """
    from generators.blog_gen import price_sets_blob, PRICE_SET_DEFAULT
    pinned = (blog or {}).get("price_rows") or ""
    rows = []
    if pinned:
        try:
            rows = json.loads(pinned) if isinstance(pinned, str) else pinned
        except Exception:
            rows = []
    if not rows:
        return dict(brand, _price_set=str((blog or {}).get("price_set") or ""))
    clean, _d, _f = _clean_price_rows(rows, known_names=[], subject=(brand.get("name") or ""))
    if not clean:   # a pin that validates to nothing is no pin at all — fall back, do not blank
        return dict(brand, _price_set=str((blog or {}).get("price_set") or ""))
    print(f"[price-table] regenerate: using the {len(rows)} row(s) this blog was generated with, "
          f"not the brand's current set", flush=True)
    return dict(brand, price_table=price_sets_blob({PRICE_SET_DEFAULT: clean}),
                _price_set=PRICE_SET_DEFAULT)


def _save_price_table(db, brand, rows, subject="", set_name=""):
    """FU214 (Change 1) — persist the rows on EVERY stored copy of this brand (same name), the way
    `_save_price_links` already does, and route the SUBJECT's own rows into the CANONICAL price store.

    The subject's rows must NOT go through the Edit Brand save path: that treats what it is sent as the
    COMPLETE list and DELETES every operator-set price absent from it (the FU163 rule), so saving one
    pasted price there would silently wipe the others. `upsert_canonical_value` is the additive upsert
    built for exactly this. Returns (stored_map, dropped, flagged, canonical_saved)."""
    from generators.blog_gen import _kf_slug, upsert_canonical_value, _format_price_value
    known = []
    try:
        known = [str(c).strip() for c in json.loads(brand.get("competitors") or "[]")
                 if str(c).strip()]
    except Exception:
        known = []
    try:
        known += [str(c).strip() for c in json.loads(brand.get("manual_competitors") or "[]")
                  if str(c).strip()]
    except Exception:
        pass
    clean, dropped, flagged = _clean_price_rows(rows, known_names=known,
                                                subject=(brand.get("name") or ""))
    # The SUBJECT's own rows are canonical pricing — and FU260: they are ALSO kept in price_table,
    # rather than popped out of it. Popping them meant everything built on that column skipped the
    # publisher's own brand: `_price_span_block` could not state ITS range, so marking the cheapest
    # and dearest thing the publisher sells did nothing at all, and the rows vanished from the price
    # table UI after saving because `_blogPriceRowsFromBrand` reads that column too.
    #
    # Nothing downstream mistakes it for a competitor: `_priced_competitor_names` skips the subject
    # slug by name, and `_ensure_price_ledger` only ever looks up the brands in `tools`.
    subj_slug = _kf_slug(brand.get("name") or "")
    subj = clean.get(subj_slug) if subj_slug else None
    canonical = 0
    if subj:
        _dom_b = re.sub(r"^https?://", "", (brand.get("domain_url") or "").strip(),
                        flags=re.I).strip("/")
        _subj_url = f"https://{_dom_b}" if _dom_b else ""
        kf = brand.get("key_facts") or "{}"
        for r in (subj.get("rows") or []):
            shown = _format_price_value(r)
            if not shown:
                continue
            # FU214 (operator decision): no link on the row ⇒ cite the brand's own site, exactly as
            # FU158 stores an operator-set canonical price (FU178 kept that fallback on purpose).
            _su = (r.get("url") or "").strip() or _subj_url
            kf, ok = upsert_canonical_value(kf, "price", r.get("product") or "", shown,
                                            source_url=_su)
            canonical += 1 if ok else 0
        try:
            db.update_brand(brand["id"], key_facts=json.dumps(kf))
        except Exception as e:
            print(f"[price-table] canonical save failed for brand {brand['id']}: {e}", flush=True)
    # FU265 — a brand holds NAMED sets. This writes exactly ONE of them and leaves the others
    # alone, which is the whole point: before this, entering different rows for a second blog
    # overwrote the only table there was, and regenerating the first blog then adopted them.
    from generators.blog_gen import price_sets, price_sets_blob, PRICE_SET_DEFAULT
    _set = str(set_name or "").strip() or PRICE_SET_DEFAULT
    all_sets = price_sets(brand)          # migrate-on-read: a flat table becomes {Default: …}
    cur = dict(all_sets.get(_set) or {})
    # a brand SENT with no surviving row has its entry removed; a brand not sent is untouched
    sent = {_kf_slug(str((r or {}).get("brand") or (r or {}).get("name") or ""))
            for r in (rows or []) if isinstance(r, dict)}
    for sl in sent:
        if sl and sl not in clean:
            cur.pop(sl, None)
    cur.update(clean)
    all_sets[_set] = cur
    blob = price_sets_blob(all_sets)
    targets = [brand["id"]]
    try:
        targets = [b["id"] for b in db.get_all_brands()
                   if (b.get("name") or "").strip().lower() == (brand.get("name") or "").strip().lower()] \
            or targets
    except Exception:
        pass
    for tid in targets:
        try:
            db.update_brand(tid, price_table=blob)
        except Exception as e:
            print(f"[price-table] save failed for brand {tid}: {e}", flush=True)
    print(f"[price-table] saved {sum(len(v.get('rows') or []) for v in cur.values())} row(s) across "
          f"{len(cur)} brand(s) into set '{_set}' on {len(targets)} brand record(s); "
          f"{canonical} canonical subject price(s); {len(dropped)} dropped", flush=True)
    return cur, dropped, flagged, canonical


@app.route("/api/brands/<int:bid>/price-table/parse", methods=["POST"])
def api_brand_price_table_parse(bid):
    """FU214 (Change 2) — paste pricing in ANY shape (a table copied from a sheet, a few lines,
    prose); get back reviewable ROWS. ONE small Claude call, NO web search: the model parses, and the
    deterministic validation in `_clean_price_rows` decides what survives. Nothing is saved here."""
    data = request.json or {}
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "paste your pricing first"}), 400
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        names = [str(n).strip() for n in (data.get("names") or []) if str(n).strip()]
        subject = str(data.get("subject") or brand.get("name") or "").strip()
        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        if not api_key:
            return jsonify({"error": "no API key configured"}), 400
        claude = ClaudeClient(api_key)
        claude.reset_usage()   # FU54: cost this parse from real API usage
        prompt = (
            "Below is pricing information an operator pasted. It may be a table copied from a "
            "spreadsheet, a Markdown table, a few typed lines, or prose.\n\n"
            f"PASTED TEXT:\n{text[:8000]}\n\n"
            + (f"BRANDS ALREADY IN THIS COMPARISON: {', '.join(names[:15])}\n" if names else "")
            + (f"THE SUBJECT BRAND (the one publishing the article): {subject}\n" if subject else "")
            + "\nReturn ONE ROW PER PRICE STATEMENT. For each row give:\n"
              "  brand      - the brand/company the price belongs to, spelled as in the text\n"
              "  product    - the specific product/plan/size the price is for ('' if not stated)\n"
              "  kind       - one of: exact | from | range | upto | none\n"
              "                 exact = a single stated price; from = 'from/starting at $X';\n"
              "                 range = 'between $X and $Y'; upto = 'up to/under $X';\n"
              "                 none  = the text says this brand does NOT publish a price\n"
              "  value      - the price figure, copied EXACTLY as written ('' when kind is none)\n"
              "  value_max  - the upper figure when kind is range, else ''\n"
              "  basis      - the unit/quantity/term the price is for, e.g. '3-pack, 9 oz',\n"
              "               'per seat, billed annually' ('' if not stated)\n"
              "  composition- what the price COVERS, ONLY when the text says so, else '':\n"
              "                 all-in  = everything is included in this one figure\n"
              "                 program = a programme/membership/service fee only, the product is\n"
              "                           billed separately\n"
              "                 plus    = a membership AND the product, billed separately\n"
              "                 product = the product alone, no service or membership\n"
              "               NEVER guess this one: '' is the right answer unless the text states it\n"
              "  url        - a source link if the text gives one for that price, else ''\n"
              "  raw        - the line/cell of the pasted text this row came from, verbatim\n\n"
              "RULES: copy every figure EXACTLY as the text writes it, including the currency symbol "
              "and any comma. NEVER infer, convert, round or invent a figure that is not in the text — "
              "a row whose price is not in the text will be discarded. If a brand's price is not "
              "stated at all, do NOT create a row for it.\n"
              'Respond with JSON ONLY (no prose, no code fences): {"rows": [{"brand": "...", '
              '"product": "...", "kind": "exact", "value": "$23.97", "value_max": "", '
              '"basis": "...", "composition": "", "url": "", "raw": "..."}]}')
        try:
            out = claude.call(prompt, max_tokens=2500, temperature=0)
        except Exception as e:
            print(f"[price-table] parse call failed: {e}", flush=True)
            out = None
        parsed = (out or {}).get("rows") if isinstance(out, dict) else None
        if parsed is None:
            return jsonify({"error": _parse_failure_message(
                                claude, "couldn't read that pricing — try pasting it differently"),
                            "detail": (getattr(claude, "last_error", "") or "")[:200]}), 502
        clean, dropped, flagged = _clean_price_rows(
            parsed, known_names=names, subject=subject, verbatim_text=text)
        rows = []
        for slug, ent in clean.items():
            for r in (ent.get("rows") or []):
                rows.append({"brand": ent.get("name") or "", "slug": slug,
                             "unknown_brand": (ent.get("name") or "") in flagged, **r})
        print(f"[price-table] parsed {len(rows)} row(s) for brand {bid}; {len(dropped)} dropped; "
              f"{len(flagged)} unmatched brand name(s)", flush=True)
        return jsonify({"ok": True, "rows": rows, "dropped": dropped, "flagged": flagged,
                        "cost": round(claude.usage_cost(), 4)})
    finally:
        db.close()


@app.route("/api/brands/<int:bid>/price-table", methods=["PUT"])
def api_brand_price_table(bid):
    """FU214 — save the reviewed price rows on the brand (every copy), routing the subject's own rows
    into the canonical price store through the ADDITIVE upsert."""
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        body = request.json or {}
        # FU265 — into the NAMED set the operator is working in. Without this the save went to
        # Default whichever set was on screen, which is the overwrite the round exists to end.
        stored, dropped, flagged, canonical = _save_price_table(
            db, brand, body.get("rows") or [], set_name=str(body.get("set_name") or "").strip())
        # FU251 — the operator's own words for what the structure cannot express. Saved on the same
        # call as the rows because it is the same decision: "here is what this actually costs."
        notes = None
        if "pricing_notes" in body:
            notes = re.sub(r"[ \t]+\n", "\n", str(body.get("pricing_notes") or "").strip())[:4000]
            for tid in _brand_name_twins(db, brand):
                try:
                    db.update_brand(tid, pricing_notes=notes or "")
                except Exception as e:
                    print(f"[price-table] pricing notes save failed for brand {tid}: {e}", flush=True)
        # FU265 — `stored` is ONE set. The UI caches the brand's whole price_table, so hand back the
        # full blob as well: writing the single set into that cache would read back as a flat table
        # and silently drop every other set the brand has.
        _after = db.get_brand(bid) or {}
        return jsonify({"ok": True, "price_table": stored,
                        "price_table_blob": _after.get("price_table") or "",
                        "brands": len(stored),
                        "rows": sum(len(v.get("rows") or []) for v in stored.values()),
                        "dropped": dropped, "flagged": flagged, "canonical_saved": canonical,
                        "pricing_notes": notes if notes is not None else (brand.get("pricing_notes") or "")})
    finally:
        db.close()


# --------------------------------------------------------------- FU217: VERIFIED FACTS per brand
# The operator's verified facts for their own brand AND the competitors it names — licence numbers,
# classes, certifications, scores, legal names, corrections, notes. Before this they went into
# Content instructions, which keeps 20 lines, merges near-duplicates and cuts long lines, and treats
# what survives as a rule rather than a fact. Here they are stored per brand and used as cited facts.
def _vfact_known_names(brand):
    """The names a parsed brand is matched against: the brand's competitors (all and its own), the
    brands it priced, and the brands already in its verified facts."""
    from generators.blog_gen import _priced_competitor_names, _vfact_load
    known = []
    for col in ("competitors", "manual_competitors"):
        try:
            known += [str(c).strip() for c in json.loads(brand.get(col) or "[]") if str(c).strip()]
        except Exception:
            pass
    try:
        known += _priced_competitor_names(brand)
    except Exception:
        pass
    for e in _vfact_load(brand).values():
        if isinstance(e, dict) and not e.get("subject") and str(e.get("name") or "").strip():
            known.append(str(e["name"]).strip())
    seen, out = set(), []
    for n in known:
        if n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def _vfact_brand_fact_lines(brand):
    from generators.blog_gen import _kf_fact_items
    try:
        kf = json.loads(brand.get("key_facts") or "{}")
    except Exception:
        kf = {}
    return [f"{it.get('label') or ''} {it.get('value') or ''}".strip() for it in _kf_fact_items(kf)]


def _save_verified_facts(db, brand, entities):
    """Save the reviewed entries on EVERY stored copy of this brand (same name). The entries sent are
    the COMPLETE list — an entry not sent is removed. Hand-typed rows are not held to the paste."""
    from generators.blog_gen import _vfact_clean
    clean, dropped, flagged, overlaps = _vfact_clean(
        entities or [], known_names=_vfact_known_names(brand), subject=(brand.get("name") or ""),
        brand_fact_lines=_vfact_brand_fact_lines(brand))
    blob = json.dumps(clean)
    targets = [brand["id"]]
    try:
        targets = [b["id"] for b in db.get_all_brands()
                   if (b.get("name") or "").strip().lower() == (brand.get("name") or "").strip().lower()] \
            or targets
    except Exception:
        pass
    for tid in targets:
        try:
            db.update_brand(tid, verified_facts=blob)
        except Exception as e:
            print(f"[verified-facts] save failed for brand {tid}: {e}", flush=True)
    print(f"[verified-facts] saved {sum(len(v.get('rows') or []) for v in clean.values())} fact(s) "
          f"across {len(clean)} brand(s) on {len(targets)} brand record(s); {len(dropped)} dropped",
          flush=True)
    return clean, dropped, flagged, overlaps


@app.route("/api/brands/<int:bid>/verified-facts/parse", methods=["POST"])
def api_brand_verified_facts_parse(bid):
    """FU217 — paste verified facts in ANY shape; get back reviewable entries grouped by brand.
    ONE small Claude call, NO web search: the model parses, and `_vfact_clean` keeps only what is
    literally in the paste (licence numbers keep your exact spacing). Nothing is saved here."""
    data = request.json or {}
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "paste your facts first"}), 400
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        subject = (brand.get("name") or "").strip()
        known = _vfact_known_names(brand)
        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        if not api_key:
            return jsonify({"error": "no API key configured"}), 400
        claude = ClaudeClient(api_key)
        claude.reset_usage()   # FU54: cost this parse from real API usage
        prompt = (
            "An operator pasted VERIFIED FACTS about their own company and about competitors — "
            "licence numbers, licence classes, certifications, ratings/scores, legal names, "
            "corrections and notes. It may be headed sections, lines, a table or prose.\n\n"
            f"PASTED TEXT:\n{text[:12000]}\n\n"
            f"THE OPERATOR'S OWN BRAND: {subject}\n"
            + (f"COMPETITORS ALREADY KNOWN: {', '.join(known[:20])}\n" if known else "")
            + "\nReturn ONE ENTRY PER COMPANY. For each give:\n"
              "  name        - the company as the text heads it\n"
              "  trade_name  - the name the company is known/marketed as, when the text says it "
              "differs from the licensed entity ('' otherwise)\n"
              "  legal_name  - the licensed / registered legal entity when the text gives one ('' "
              "otherwise)\n"
              "  aliases     - other names the text gives it, e.g. a d/b/a in brackets\n"
              "  sources     - [{url, name}] from a 'Sources:' line or links given for this company; "
              "a source with no link (e.g. 'BBB profile') has url ''\n"
              "  rows        - [{fact, kind, wrong, source_url, raw}] one per fact line:\n"
              "      fact       - the fact COPIED EXACTLY as the text writes it\n"
              "      kind       - license | certification | rating | correction | note\n"
              "      wrong      - for a correction only: the exact wrong phrase the text says must "
              "not be used, else ''\n"
              "      source_url - a link given for this one fact, else ''\n"
              "      raw        - the pasted line this row came from, verbatim\n\n"
              "RULES:\n"
              "- Copy every fact, licence number, name and link EXACTLY as written, including the "
              "spacing inside a licence number ('CGC 1516665' stays with its space, 'CBC1264856' "
              "stays without). NEVER invent, reword, summarise, merge or add to a fact — a row not "
              "in the text will be discarded.\n"
              "- A heading that names several companies ('X and Y') becomes one entry PER company, "
              "each with the same rows.\n"
              "- A 'Sources:' line goes into sources, never into rows.\n"
              "- A note about HOW the text is formatted (e.g. 'numbers carry the space') is not a "
              "fact — leave it out.\n"
              "- A sentence that only explains which name is the trade name and which the licensed "
              "entity sets trade_name / legal_name and is not a row.\n"
              "- A line can be split into rows at a sentence or ' — ' boundary; each row must still "
              "read exactly as the text reads.\n"
              'Respond with JSON ONLY (no prose, no code fences): {"brands": [{"name": "...", '
              '"trade_name": "", "legal_name": "", "aliases": [], "sources": [{"url": "", '
              '"name": ""}], "rows": [{"fact": "...", "kind": "license", "wrong": "", '
              '"source_url": "", "raw": "..."}]}]}')
        try:
            out = claude.call(prompt, max_tokens=3500, temperature=0)
        except Exception as e:
            print(f"[verified-facts] parse call failed: {e}", flush=True)
            out = None
        parsed = (out or {}).get("brands") if isinstance(out, dict) else None
        if parsed is None:
            return jsonify({"error": _parse_failure_message(
                                claude, "couldn't read those facts — try pasting them differently"),
                            "detail": (getattr(claude, "last_error", "") or "")[:200]}), 502
        from generators.blog_gen import _vfact_clean
        clean, dropped, flagged, overlaps = _vfact_clean(
            parsed, known_names=known, subject=subject, verbatim_text=text,
            brand_fact_lines=_vfact_brand_fact_lines(brand))
        entities = [{"slug": sl, **e, "unknown_brand": e.get("name") in flagged}
                    for sl, e in clean.items()]
        entities.sort(key=lambda e: 0 if e.get("subject") else 1)
        print(f"[verified-facts] parsed {sum(len(e.get('rows') or []) for e in entities)} fact(s) "
              f"across {len(entities)} brand(s) for brand {bid}; {len(dropped)} dropped; "
              f"{len(flagged)} unmatched name(s)", flush=True)
        return jsonify({"ok": True, "entities": entities, "dropped": dropped, "flagged": flagged,
                        "overlaps": overlaps, "cost": round(claude.usage_cost(), 4)})
    finally:
        db.close()


@app.route("/api/brands/<int:bid>/verified-facts", methods=["PUT"])
def api_brand_verified_facts(bid):
    """FU217 — save the reviewed verified facts on the brand (every copy). The list sent is the
    complete list."""
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        stored, dropped, flagged, overlaps = _save_verified_facts(
            db, brand, (request.json or {}).get("entities") or [])
        return jsonify({"ok": True, "verified_facts": stored, "brands": len(stored),
                        "rows": sum(len(v.get("rows") or []) for v in stored.values()),
                        "dropped": dropped, "flagged": flagged, "overlaps": overlaps})
    finally:
        db.close()


@app.route("/api/brands/<int:bid>/price-links", methods=["PUT"])
def api_brand_price_links(bid):
    """FU213 (Change 5): save the operator's per-brand price-page links (used by the blog generator
    to read a price straight off the page instead of searching for it)."""
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        merged = _save_price_links(db, brand, (request.json or {}).get("price_links") or [])
        return jsonify({"ok": True, "price_links": merged, "brands": len(merged)})
    finally:
        db.close()


@app.route("/api/brands/<int:bid>/competitor-prices", methods=["PUT"])
def api_brand_competitor_prices(bid):
    """FU213 (4f): an inline edit in the competitor popup — saves the price as `yours`, the highest
    precedence in the ledger (it writes the cell and is never re-checked or re-asked)."""
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        from generators.blog_gen import (_kf_slug, _PRICE_FIG_RE, _norm_price_kind,
                                         _per_unit_price)   # FU214
        try:
            cf = json.loads(brand.get("competitor_facts") or "{}")
        except Exception:
            cf = {}
        if not isinstance(cf, dict):
            cf = {}
        saved, cleared = [], []
        now = _fu128_time.strftime("%Y-%m-%dT%H:%M:%SZ", _fu128_time.gmtime())
        for row in ((request.json or {}).get("prices") or [])[:20]:
            if not isinstance(row, dict):
                continue
            nm = str(row.get("name") or "").strip()
            slug = str(row.get("slug") or "").strip().lower() or _kf_slug(nm)
            if not slug:
                continue
            val = str(row.get("value") or "").strip()
            if not val:
                if isinstance(cf.get(slug), dict):
                    cf[slug].pop("price", None)
                    cleared.append(slug)
                continue
            # FU214: a price is no longer forced to be ONE figure. It carries a KIND (exact / from /
            # range / up to / they publish none) and an optional second figure, so "from $24.99" and
            # "$19.99-$29.99" are storable — and printable — for the first time.
            _kind = _norm_price_kind(row.get("kind"))
            _vmax = str(row.get("value_max") or "").strip()
            if _kind == "none":
                cf.setdefault(slug, {})["price"] = {
                    "value": "", "value_max": "", "kind": "none", "basis": "", "per_unit": "",
                    "url": str(row.get("url") or "").strip(), "source": "yours",
                    "quote": val[:220], "checked_at": now}
                saved.append(slug)
                continue
            if not _PRICE_FIG_RE.search(val):
                return jsonify({"error": f"'{val}' is not a price figure (e.g. $24.99)"}), 400
            _v = _PRICE_FIG_RE.search(val).group(0).strip()
            _m2 = _PRICE_FIG_RE.search(_vmax) if _vmax else None
            if _vmax and not _m2:
                return jsonify({"error": f"'{_vmax}' is not a price figure (e.g. $29.99)"}), 400
            if _m2 and _kind in ("exact", "from"):
                _kind = "range"
            _basis = str(row.get("basis") or "").strip()[:80]
            cf.setdefault(slug, {})["price"] = {
                "value": _v, "value_max": (_m2.group(0).strip() if (_m2 and _kind == "range") else ""),
                "kind": _kind, "basis": _basis, "per_unit": _per_unit_price(_v, _basis),
                "url": str(row.get("url") or "").strip(),
                "source": "yours", "quote": val[:220], "checked_at": now}
            saved.append(slug)
        db.update_brand(bid, competitor_facts=json.dumps(cf))
        return jsonify({"ok": True, "saved": saved, "cleared": cleared})
    finally:
        db.close()


@app.route("/api/brands/<int:bid>/competitor-prices/check", methods=["POST"])
def api_brand_competitor_prices_check(bid):
    """FU213 (4f) — run ONLY the price lookup for this brand's competitors: the stored price link
    first (Change 5), else one pinned search each. No blog is generated. Body may carry
    `price_links` (saved first, so "Save links & check prices" is one click) and `subject` (the
    topic the prices are for)."""
    data = request.json or {}
    if data.get("include_pricing") is False:
        return jsonify({"error": "Include pricing is off — turn it on to check prices."}), 400
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
    _rows = data.get("price_links") or []
    _subject = (data.get("subject") or "").strip()
    _names = [str(n).strip() for n in (data.get("names") or []) if str(n).strip()]

    def task(_task_id=None):
        from generators.blog_gen import BlogGenerator, _biz_topic_tokens, _as_list
        from generators.base import ClaudeClient
        db = Database(DB_PATH)
        db.initialize()
        try:
            brand = db.get_brand(bid)
            if not brand:
                raise ValueError("brand not found")
            if _rows:
                _save_price_links(db, brand, _rows)
                brand = db.get_brand(bid)
            claude = ClaudeClient(api_key)
            claude.reset_usage()
            gen = BlogGenerator(claude, db)
            tools = _names or [str(c).strip() for c in _as_list(brand.get("competitors")) if str(c).strip()]
            tools = [t for t in tools if t.lower() != (brand.get("name") or "").lower()][:12]
            try:
                cf = json.loads(brand.get("competitor_facts") or "{}")
            except Exception:
                cf = {}
            if not isinstance(cf, dict):
                cf = {}
            toks = _biz_topic_tokens(_subject, brand.get("category") or "")
            state = {t: {"dom": (json.loads(brand.get("competitor_domains") or "{}") or {}).get(t, "")}
                     for t in tools}
            ledger, missing, dirty = gen._ensure_price_ledger(
                brand, tools, state, cf, toks, _subject or (brand.get("category") or ""),
                refresh_all=bool(data.get("refresh")))
            if dirty:
                db.update_brand(bid, competitor_facts=json.dumps(cf))
            return {"brand_id": bid, "checked": len(tools), "verified": len(ledger),
                    "missing": missing, "prices": ledger,
                    "cost": round(claude.usage_cost(), 4)}
        finally:
            db.close()

    return jsonify({"task_id": start_task("Checking competitor prices", task, pass_task_id=True)})


@app.route("/api/brands/<int:bid>/reset-cached-data", methods=["POST"])
def api_brand_reset_cached_data(bid):
    """FU160: clear the brand's AUTO-generated caches — competitor_facts + auto-resolved
    competitor_domains + auto-synced key_facts pricing — while KEEPING operator-set pricing and
    brand identity/profile (name/domain/personas/enrichment/competitor names)."""
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        from generators.blog_gen import _kf_pricing_items
        try:
            kf = json.loads(brand.get("key_facts") or "{}")
        except Exception:
            kf = {}
        if not isinstance(kf, dict):
            kf = {}
        _all = _kf_pricing_items(kf)
        kept = [it for it in _all if it.get("operator_set")]   # keep ONLY operator-set pricing
        if kept:
            kf["pricing"] = {"items": kept}
        else:
            kf.pop("pricing", None)
        db.update_brand(bid, competitor_facts="{}", competitor_domains="{}",
                        key_facts=json.dumps(kf))
        return jsonify({"ok": True, "cleared": {
            "competitor_facts": True, "competitor_domains": True,
            "auto_pricing_items_removed": len(_all) - len(kept)}})
    finally:
        db.close()

@app.route("/api/brands/enrich", methods=["POST"])
def api_enrich_brand_draft():
    """Enrich a brand from its homepage + LLM. Returns a draft dict — does NOT save.

    Payload: { "name": str, "domain_url": str }
    Response: { category, audience, use_cases[], pain_points[], features[],
                competitors[], context_summary, _page_fetched, personas[] }
    """
    from generators.brand_enrichment import enrich_brand, generate_brand_personas
    data = request.json or {}
    name = (data.get("name") or "").strip()
    domain_url = (data.get("domain_url") or "").strip()
    # URL-only is allowed: enrich_brand derives the brand name from the homepage
    # so the user doesn't have to type the name first. Require at least one.
    if not name and not domain_url:
        return jsonify({"error": "name or domain_url is required"}), 400

    # FU112 — BACKGROUND task. The full Auto-analyze chain (homepage fetch ladder incl.
    # the FU111 residential fallback + FU110 web-search grounding + enrichment LLM +
    # personas LLM + byline/logo fetches) can exceed gunicorn's 120s on a blocked site —
    # the worker got killed mid-request and the browser saw a message-less 502 (the
    # "empty red toast"). A task can take as long as it needs; the UI polls.
    def task():
        claude = ClaudeClient(ANTHROPIC_API_KEY)
        draft = enrich_brand(claude, name, domain_url)
        if not draft:
            # Surface the ACTUAL reason (auth / model / JSON-parse / rate-limit)
            # instead of a generic message, so the toast tells us what to fix.
            raise ValueError("Enrichment failed: " + (
                getattr(claude, "last_error", None)
                or "LLM returned no usable data. Check the URL and try again, "
                   "or fill fields manually."))
        # Effective name = provided, else the name enrich_brand derived from the page.
        eff_name = name or (draft.get("name") or "")
        # Auto-analyze does everything: also generate personas from the freshly-enriched
        # fields so they're shown for review and saved with the brand. Graceful — a persona
        # failure must never break the enrichment draft.
        try:
            draft["personas"] = generate_brand_personas(
                claude, eff_name, domain_url,
                category=draft.get("category") or "", audience=draft.get("audience") or "",
                use_cases=draft.get("use_cases"), pain_points=draft.get("pain_points")) or []
        except Exception as e:
            print(f"[enrich] persona generation skipped: {e}", flush=True)
            draft["personas"] = []
        # Also fetch a REAL author (founder/owner/team) + logo from the brand's own site, for
        # review. Graceful — a byline/logo failure must never break the enrichment draft.
        try:
            from generators.brand_enrichment import fetch_brand_byline_logo
            bl = fetch_brand_byline_logo(claude, eff_name, domain_url)
            draft["author_name"] = bl.get("author_name", "")
            draft["author_title"] = bl.get("author_title", "")
            draft["logo_url"] = bl.get("logo_url", "")
        except Exception as e:
            print(f"[enrich] byline/logo fetch skipped: {e}", flush=True)
        # FU212: propose the brand's AUTO content instructions for review (saved with the brand).
        try:
            from generators.brand_enrichment import build_content_context
            from generators.blog_gen import _is_ymyl_brand
            _db = dict(draft, name=eff_name, domain_url=domain_url)
            draft["content_context"] = build_content_context(
                claude, _db, stored={}, regenerate_auto=True, vertical=_is_ymyl_brand(_db))
        except Exception as e:
            print(f"[enrich] content instructions skipped: {e}", flush=True)
        return draft

    tid = start_task("enrich-brand", task)
    return jsonify({"task_id": tid})

@app.route("/api/brands/<int:bid>/enrich", methods=["POST"])
def api_enrich_existing_brand(bid):
    """Enrich an existing brand by its ID. Uses the brand's stored name + domain_url.
    Returns a draft dict (does NOT save)."""
    from generators.brand_enrichment import enrich_brand
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
    finally:
        db.close()

    claude = ClaudeClient(ANTHROPIC_API_KEY)
    draft = enrich_brand(claude, brand["name"], brand.get("domain_url") or "")
    if not draft:
        return jsonify({
            "error": "Enrichment failed — LLM returned no usable data. "
                     "Check the brand's domain URL and try again."
        }), 502
    return jsonify(draft)


@app.route("/api/brands/<int:bid>/personas/regenerate", methods=["POST"])
def api_regenerate_brand_personas(bid):
    """Clear + regenerate this brand's auto personas now (grounded in its site +
    enrichment). Returns the new personas. Manual context is never touched."""
    from generators.brand_enrichment import generate_brand_personas
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        claude = ClaudeClient(ANTHROPIC_API_KEY)
        personas = generate_brand_personas(
            claude, brand["name"], brand.get("domain_url") or "",
            category=brand.get("category") or "", audience=brand.get("audience") or "",
            use_cases=brand.get("use_cases"), pain_points=brand.get("pain_points"))
        db.update_brand(bid, personas=json.dumps(personas))
        return jsonify({"personas": personas})
    finally:
        db.close()


@app.route("/api/brands/<int:bid>/content-context/regenerate", methods=["POST"])
def api_regenerate_content_context(bid):
    """FU212 — save the operator's current lines (+ dismissed), read them, and replace ONLY the auto
    lines. Body: {mine: [text], dismissed: [text], auto: [item] (the auto lines still shown)}.
    Returns the full content context for re-render. The operator's lines are never changed."""
    from generators.brand_enrichment import build_content_context, ci_load, ci_merged
    from generators.blog_gen import _is_ymyl_brand
    data = request.json or {}
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        cc = _content_context_from_payload({"content_context": data}, brand.get("content_context"))
        stored = cc if cc is not None else brand.get("content_context")
        claude = ClaudeClient(ANTHROPIC_API_KEY)
        before = ci_load(stored)
        after = build_content_context(claude, brand, stored=stored, regenerate_auto=True,
                                      vertical=_is_ymyl_brand(brand))
        db.update_brand(bid, content_context=json.dumps(after, ensure_ascii=False))
        out = {"content_context": after, "merged": ci_merged(after)}
        if isinstance(data.get("mine"), list):   # FU217: report what the save could not keep
            from generators.brand_enrichment import ci_mine_report
            _rep = ci_mine_report(data["mine"])
            if _rep["dropped"] or _rep["duplicates"] or _rep["truncated"]:
                out["content_instructions"] = _rep
        if after.get("auto_generated_at") == before.get("auto_generated_at"):
            out["warning"] = ("Couldn't generate auto instructions: "
                              + (getattr(claude, "last_error", None) or "the model returned nothing usable"))
        return jsonify(out)
    finally:
        db.close()


@app.route("/api/brands/<int:bid>/focus-coverage")
def api_brand_focus_coverage(bid):
    """Aggregate focus-pairing hit/miss counts for a brand.

    Reads `comments.focus_phrase` and `comments.focus_hit` (set on save by
    the comment generator when a focus-phrase pairing was attempted) and
    returns a per-phrase breakdown:

        {
          "fiberglass-free": {"assigned": 18, "hit": 16, "miss": 2},
          "toxic-free":      {"assigned": 6,  "hit": 4,  "miss": 2}
        }

    Surfaces the focus strategy's reliability per phrase so the user can
    spot phrases that are systematically missing the brand-pairing target.
    """
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        rows = db.conn.execute(
            """SELECT focus_phrase, focus_hit, COUNT(*) AS n
               FROM comments
               WHERE brand_id = ? AND focus_phrase IS NOT NULL
               GROUP BY focus_phrase, focus_hit""",
            (bid,),
        ).fetchall()
    finally:
        db.close()

    coverage = {}
    for r in rows:
        phrase = r["focus_phrase"]
        hit = r["focus_hit"]
        n = r["n"] or 0
        bucket = coverage.setdefault(phrase, {"assigned": 0, "hit": 0, "miss": 0})
        bucket["assigned"] += n
        if hit == 1:
            bucket["hit"] += n
        else:
            # focus_hit = 0 (assigned-but-missed) or NULL on this row
            # (shouldn't happen given the WHERE clause, but treat as miss
            # for safety).
            bucket["miss"] += n
    return jsonify(coverage)

# ---------------------------------------------------------------------------
# API: Blogs (GEO articles + LinkedIn adaptations; manual export + publish track)
# ---------------------------------------------------------------------------

@app.route("/api/blogs")
def api_blogs_list():
    db = get_db()
    try:
        return jsonify(db.get_all_blogs(
            brand_id=request.args.get("brand_id", type=int),
            status=request.args.get("status") or None,
            has=request.args.get("has") or None,        # FU248: list rows that HAVE a derived asset
        ))
    finally:
        db.close()

@app.route("/api/blogs/<int:blog_id>")
def api_blog_get(blog_id):
    db = get_db()
    try:
        blog = db.get_blog(blog_id)
        if not blog:
            return jsonify({"error": "blog not found"}), 404
        return jsonify(blog)
    finally:
        db.close()

@app.route("/api/blogs/suggest-keywords", methods=["POST"])
def api_blog_suggest_keywords():
    """Ranked query-variant set for a (brand, seed): reused AI-Search fan-out +
    LLM expansion + manual. Runs inline (fast: cluster read + one LLM call)."""
    from generators.blog_gen import BlogGenerator
    data = request.get_json() or {}
    brand_id = data.get("brand_id")
    seed = (data.get("seed") or "").strip()
    if not brand_id or not seed:
        return jsonify({"error": "brand_id and seed are required"}), 400
    db = get_db()
    try:
        brand = db.get_brand(brand_id)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        claude = ClaudeClient(ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", ""))
        gen = BlogGenerator(claude, db)
        kws = gen.suggest_keywords(brand, seed, manual=data.get("manual"))
        return jsonify({"keywords": kws})
    finally:
        db.close()


def _blog_reddit_evidence(claude, db, reddit_url):
    """Fetch a live Reddit thread (post body + top comments, incl. the brand comment) so a
    blog can cite it as COMMUNITY social proof. Returns (thread, status) where `thread` is
    {subreddit,title,url,text} or None, and `status` is one of
    "ok" | "empty" | "failed" | "bad_url" | "skipped" — surfaced to the UI so an attach that
    couldn't be fetched isn't a silent no-op. Reuses CommentGenerator.fetch_comments
    (RSS-via-proxy, cloud-IP safe)."""
    url = (reddit_url or "").strip()
    if not url:
        return None, "skipped"
    if "reddit.com" not in url.lower() or "/comments/" not in url.lower():
        print(f"[blog_gen] reddit thread skipped — not a reddit post URL: {url}", flush=True)
        return None, "bad_url"
    try:
        from generators.comment_gen import CommentGenerator
        proxy = REDDIT_PROXY_URL.rstrip("/") if REDDIT_PROXY_URL else None
        cg = CommentGenerator(claude, db, reddit_base=proxy)
        comments, post_body, _arch = cg.fetch_comments(url, limit=25)
        sub = cg.extract_subreddit(url) or ""
    except Exception as e:
        print(f"[blog_gen] reddit thread fetch failed for {url}: {e}", flush=True)
        return None, "failed"
    # Title from the URL slug (no extra fetch): /comments/<id>/<slug>/
    title = ""
    m = re.search(r"/comments/[a-z0-9]+/([^/?#]+)", url, re.IGNORECASE)
    if m:
        title = m.group(1).replace("_", " ").replace("-", " ").strip()
    bodies = []
    for c in (comments or [])[:18]:
        bdy = (c.get("body") or "").strip()
        if bdy:
            bodies.append("- " + bdy)
    if not (post_body or "").strip() and not bodies:
        print(f"[blog_gen] reddit thread {url} returned no usable post/comments", flush=True)
        return None, "empty"
    parts = []
    if title:
        parts.append(f'Thread title: "{title}"')
    if (post_body or "").strip():
        parts.append("Original post: " + post_body.strip()[:800])
    if bodies:
        parts.append("Comments from the discussion:\n" + "\n".join(bodies))
    print(f"[blog_gen] reddit thread r/{sub}: post + {len(bodies)} comment(s) loaded as "
          f"community evidence", flush=True)
    return {"subreddit": sub, "title": title, "url": url, "text": "\n".join(parts)}, "ok"


def _save_blog_evidence(bg, blog_id, gen):
    """FU220: persist the evidence snapshot of the blog `gen` just finished (see
    BlogGenerator.evidence_snapshot). Best-effort — a failure here never fails the generation."""
    try:
        snap = gen.evidence_snapshot() if gen is not None else {}
        if snap and blog_id:
            bg.save_blog_evidence(blog_id, snap)
    except Exception as e:
        print(f"[blog] evidence snapshot for #{blog_id} not saved: {e}", flush=True)


def _reddit_status_note(status):
    """Human-readable note for a _blog_reddit_evidence status, surfaced in the generate/
    regenerate task result so an attached-but-unfetchable Reddit URL isn't a silent no-op.
    Empty string = nothing to say (no URL was attached)."""
    return {
        "ok": "Reddit thread fetched and cited.",
        "empty": "Reddit thread returned no usable post/comments — blog generated without it.",
        "failed": "Reddit thread couldn't be fetched (rate-limited/unreachable) — blog generated without it.",
        "bad_url": "That Reddit URL isn't a post link (need a /comments/ URL) — skipped.",
        "skipped": "",
    }.get(status, "")


def _blog_published_url(blog):
    """FU197 — a blog's LIVE website URL, or "" when it was never published.

    A blog row exists the moment it is generated; only a `blog_platforms` row with
    platform='website' and a real `published_url` means a reader can actually reach it. Anything
    without one must never be offered to the writer as a page it may reference, or the article
    advertises a guide that exists nowhere."""
    for pl in ((blog or {}).get("platforms") or []):
        if pl.get("platform") == "website" and (pl.get("published_url") or "").strip():
            return pl["published_url"].strip()
    return ""


def _blog_link_target(blog, brand):
    """FU81 — the URL the LinkedIn `{link}` placeholder should resolve to. A LinkedIn CTA names the
    BRAND, so the brand's own site wins; fall back to the blog's published website URL; "" when
    neither exists (the caller then strips the placeholder instead of shipping a literal `{link}`)."""
    dom = ((brand or {}).get("domain_url") or "").strip()
    if dom:
        return dom if dom.startswith(("http://", "https://")) else "https://" + dom
    for p in ((blog or {}).get("platforms") or []):
        if p.get("platform") == "website" and (p.get("published_url") or "").strip():
            return p["published_url"].strip()
    return ""


def _sub_link(text, url):
    """FU81 — substitute the `{link}` placeholder with a real URL, or (when no URL is resolvable)
    scrub it cleanly — never ship a literal `{link}` (the reported "Outsail ({link})" defect)."""
    if not text or "{link}" not in text:
        return text
    if url:
        return text.replace("{link}", url)
    text = re.sub(r"\s*\(\s*\{link\}\s*\)", "", text)   # "Outsail ({link})" -> "Outsail"
    return text.replace("{link}", "").replace("  ", " ")


def _ensure_content_context(claude, db, brand):
    """FU212 — lazily read the brand's unread content-instruction lines and, once, generate its AUTO
    lines. A no-op (no model call) when every line is read and the auto lines exist. Persists and
    returns the refreshed brand; never raises, never touches the operator's own lines."""
    if not isinstance(brand, dict) or brand.get("id") is None:
        return brand
    try:
        from generators.brand_enrichment import build_content_context, ci_load
        from generators.blog_gen import _is_ymyl_brand
        before = ci_load(brand.get("content_context"))
        if before["auto_generated_at"] and all(it.get("kind") for it in before["mine"]):
            return brand
        after = build_content_context(claude, brand, vertical=_is_ymyl_brand(brand))
        if after != before:
            db.update_brand(brand["id"], content_context=json.dumps(after, ensure_ascii=False))
            return db.get_brand(brand["id"]) or brand
    except Exception as e:
        print(f"[content-instructions] lazy fill skipped: {e}", flush=True)
    return brand


def _ensure_brand_byline_logo(claude, db, brand):
    """Lazy auto-fill of the brand LOGO (for publisher schema) from the brand's own site, with a
    NEGATIVE CACHE. FU152: the AUTHOR is NO LONGER auto-guessed — blogs render a generic
    "[Add author byline before publishing]" placeholder for the client to replace, so a guessed
    author name is never fetched, persisted, or shown. Persists ONLY the logo (never clobbers a
    manual value), stamps `meta_autofetched_at`, best-effort.

    Cache semantics (logo-only), tuned so it self-heals yet doesn't hammer:
      - no `domain_url`  → can't fetch; skip WITHOUT caching (set a website → next gen fetches).
      - logo present     → nothing to fetch; return.
      - logo MISSING     → almost always a failed/blocked fetch (a real site has an og:image/icon),
                           NOT "not found" → retry until reachable."""
    if not isinstance(brand, dict) or brand.get("id") is None:
        return brand
    has_logo = bool((brand.get("logo_url") or "").strip())
    if has_logo:
        return brand   # logo present — nothing to fetch (author is never auto-guessed anymore)
    if not (brand.get("domain_url") or "").strip():
        print(f"[blog_gen] logo auto-fetch skipped: brand {brand.get('id')} has no "
              "domain_url (set it to enable logo + own-site sourcing)", flush=True)
        return brand   # no site to fetch from — do NOT cache; self-heals once a domain is set
    from generators.brand_enrichment import fetch_brand_byline_logo
    found = {"logo_url": ""}
    try:
        # (fetch_brand_byline_logo also returns an author; FU152 deliberately IGNORES it.)
        found = fetch_brand_byline_logo(claude, brand.get("name") or "", brand.get("domain_url") or "")
    except Exception as e:
        print(f"[blog_gen] logo auto-fetch skipped: {e}", flush=True)
    updates = {"meta_autofetched_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")}
    if found.get("logo_url"):
        updates["logo_url"] = found["logo_url"]
    try:
        db.update_brand(brand["id"], **updates)
        return db.get_brand(brand["id"]) or brand
    except Exception as e:
        print(f"[blog_gen] logo persist skipped: {e}", flush=True)
        return brand


@app.route("/api/blogs/import", methods=["POST"])
def api_blog_import():
    """FU180 — import an EXISTING blog file (HTML / .doc / .docx / Markdown) as a blog row for a
    brand, so everything the tool does to a generated blog also works on one written elsewhere: the
    watermark-free Qwen rewrite, the LinkedIn post + article, the YouTube package, the exports and
    publish tracking.

    Multipart: `file` + `brand_id`, plus OPTIONAL `title` / `seed` / `meta_title` /
    `meta_description` / `keywords`. An operator value always WINS; anything left blank is detected
    from the file (<h1> -> title, <title> -> meta_title, meta description, meta keywords; for a
    .docx, the Heading 1 or first line). Synchronous: parsing is local and fast; the ONE LLM call is
    FU221's label pass (a few seconds) that marks the lead-in labels an outside file wrote without the
    bold — it is skipped on any failure, and the deterministic rule stands in for it."""
    from generators.blog_import import import_blog_file, BlogImportError

    f = request.files.get("file")
    if not f:
        return jsonify({"error": "no file uploaded"}), 400
    try:
        brand_id = int(request.form.get("brand_id") or 0)
    except (TypeError, ValueError):
        brand_id = 0
    if not brand_id:
        return jsonify({"error": "pick a brand for this blog"}), 400
    try:
        detected = import_blog_file(f.read(), f.filename or "")
    except BlogImportError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:            # a malformed file must not 500
        return jsonify({"error": f"could not read that file ({e})"}), 400

    def _field(key):
        return (request.form.get(key) or "").strip()

    # operator input wins; a blank field falls back to what the file said
    title = _field("title") or detected["title"] or (f.filename or "Imported blog").rsplit(".", 1)[0]
    seed = _field("seed") or title           # the seed IS the target query; the H1 is the best proxy
    meta_title = _field("meta_title") or detected["meta_title"]
    meta_description = _field("meta_description") or detected["meta_description"]
    kw_in = _field("keywords")
    keywords = [k.strip() for k in kw_in.split(",") if k.strip()] if kw_in else detected["keywords"]

    db = get_db()
    try:
        if not db.get_brand(brand_id):
            return jsonify({"error": "brand not found"}), 404
        # FU221: an imported article usually carries the label CONTENT without our bold, so its
        # sections do not read (or rewrite) like a generated one. Adding the two asterisks is a
        # formatting repair — the words are the author's and are never changed.
        from generators.blog_gen import BlogGenerator, promote_bold_labels
        # FU221: the model MARKS the lead-in labels an imported file wrote without bold; code applies the
        # asterisks (a phrase that is not the verbatim start of its line is dropped). The colon-shaped
        # rule below still runs as the fallback when the call is off or unavailable.
        _body, _n_lab = detected["body_markdown"], 0
        try:
            _gen = BlogGenerator(ClaudeClient(ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")),
                                 db)
            _body, _n_lab = _gen.mark_bold_labels(_body, seed, db.get_brand(brand_id))
        except Exception as _e:
            print(f"[blog_import] label pass skipped ({_e})", flush=True)
        if not _n_lab:
            _body, _n_lab = promote_bold_labels(_body)
        blog_id = db.save_blog(brand_id, seed, title=title, meta_description=meta_description,
                               keywords=keywords, body_markdown=_body,
                               status="draft", prompt_version="imported")
        if meta_title:
            db.update_blog(blog_id, meta_title=meta_title)
    finally:
        db.close()
    print(f"[blog_import] blog #{blog_id} from {f.filename!r} ({detected['format']}, "
          f"{len(detected['body_markdown'])} chars, {_n_lab} label(s) bolded) for brand {brand_id}",
          flush=True)
    return jsonify({"blog_id": blog_id, "format": detected["format"],
                    "title": title, "meta_title": meta_title,
                    "meta_description": meta_description, "keywords": keywords,
                    "chars": len(detected["body_markdown"]), "labels_bolded": _n_lab,
                    # which fields the FILE supplied (so the UI can say what it detected)
                    "detected": {k: bool(detected.get(k)) for k in
                                 ("title", "meta_title", "meta_description", "keywords")}})


@app.route("/api/blogs/<int:blog_id>/import-version", methods=["POST"])
def api_blog_import_version(blog_id):
    """FU250 — attach an IMPORTED version to an EXISTING blog.

    `/api/blogs/import` makes a whole new blog out of a file. This is the other half: the blog is
    already here, and what arrived is another copy of it — the client's edited draft, the version
    that actually went live, a rewrite someone did elsewhere. Storing that as a NEW blog splits one
    piece of work across two rows, each with its own publish state and its own rewrite; storing it
    beside the generated body keeps them one thing, and lets the watermark-free pass run on
    whichever body is the real one.

    Multipart `file` (HTML / .doc / .docx / Markdown), or `text` for a paste. The generated body is
    never touched. Re-uploading replaces the imported version — and drops its rewrite with it,
    because a rewrite of a body that no longer exists is worse than none."""
    from generators.blog_import import import_blog_file, BlogImportError

    f = request.files.get("file")
    pasted = ((request.form.get("text") or "") if f is None else "") \
        or ((request.get_json(silent=True) or {}).get("text") or "")
    pasted = pasted.strip()
    if not f and not pasted:
        return jsonify({"error": "upload a file or paste the text"}), 400
    try:
        raw, name = (f.read(), f.filename or "") if f else (pasted.encode("utf-8"), "pasted.md")
        detected = import_blog_file(raw, name)
    except BlogImportError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:                     # a malformed file must not 500
        return jsonify({"error": f"could not read that file ({e})"}), 400
    body = (detected.get("body_markdown") or "").strip()
    if not body:
        return jsonify({"error": "that file has no article text in it"}), 400

    db = get_db()
    try:
        blog = db.get_blog(blog_id)
        if not blog:
            return jsonify({"error": "blog not found"}), 404
        # FU221: an outside file carries its lead-in labels without our bold, so its sections do not
        # read — or rewrite — like a generated one. The words are the author's and never change.
        _n_lab = 0
        try:
            from generators.blog_gen import BlogGenerator
            _gen = BlogGenerator(ClaudeClient(ANTHROPIC_API_KEY
                                              or os.environ.get("ANTHROPIC_API_KEY", "")), db)
            body, _n_lab = _gen.mark_bold_labels(body, blog.get("seed") or "",
                                                 db.get_brand(blog.get("brand_id")) or {})
        except Exception as _e:
            print(f"[blog_import] label pass skipped ({_e})", flush=True)
        if not _n_lab:
            from generators.blog_gen import promote_bold_labels
            body, _n_lab = promote_bold_labels(body)
        import time as _t
        meta = {"name": name, "format": detected.get("format") or "", "chars": len(body),
                "labels_bolded": _n_lab, "at": _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime()),
                "title": detected.get("title") or ""}
        db.update_blog(blog_id, imported_body=body, imported_meta=meta, imported_rewritten="")
        print(f"[blog_import] blog #{blog_id} imported version from {name!r} "
              f"({meta['format']}, {meta['chars']} chars, {_n_lab} label(s) bolded)", flush=True)
        return jsonify(db.get_blog(blog_id))
    finally:
        db.close()


@app.route("/api/blogs/<int:blog_id>/import-version", methods=["DELETE"])
def api_blog_import_version_delete(blog_id):
    """Drop the imported version and its rewrite. The generated blog is untouched."""
    db = get_db()
    try:
        if not db.get_blog(blog_id):
            return jsonify({"error": "blog not found"}), 404
        db.update_blog(blog_id, imported_body="", imported_rewritten="", imported_meta={})
        return jsonify(db.get_blog(blog_id))
    finally:
        db.close()


@app.route("/api/blogs/generate", methods=["POST"])
def api_blog_generate():
    """Generate a blog (article → verify → LinkedIn) in the background. Returns a
    task_id; poll /api/tasks/<id> for {blog_id}."""
    data = request.get_json() or {}
    brand_id = data.get("brand_id")
    seed = (data.get("seed") or "").strip()
    keywords = data.get("keywords")
    # Optional evidence inputs: source URLs (list or newline/comma string) + free-text notes.
    raw_urls = data.get("source_urls")
    if isinstance(raw_urls, str):
        raw_urls = raw_urls.replace("\n", ",").split(",")
    source_urls = [u.strip() for u in (raw_urls or []) if str(u).strip()]
    research_notes = (data.get("research_notes") or "").strip()
    use_web_search = bool(data.get("use_web_search"))
    deep_verify = bool(data.get("deep_verify"))   # FU48: run the independent verify agent (opt-in)
    reddit_url = (data.get("reddit_url") or "").strip()
    geo = (data.get("geo") or "").strip()   # FU90: explicit geography — wins over seed auto-detect
    qualifier = (data.get("qualifier") or "").strip()   # FU93: explicit variant qualifier — wins too
    internal_links = bool(data.get("internal_links"))   # FU114: opt-in internal linking + meta title
    include_pricing = bool(data.get("include_pricing", True))   # FU162: default ON; unchecked = skip ALL pricing
    guide = bool(data.get("guide", False))   # FU216: a generic how-to guide — default OFF (a comparison)
    # FU263 — compare BRANDS or PRODUCTS. "" means the operator has not said, and everything behaves
    # exactly as it did before. Normalised here so nothing downstream has to guess at the spelling.
    compare_level = str(data.get("compare_level") or "").strip().lower()
    if compare_level not in ("brand", "product"):
        compare_level = ""
    price_set = str(data.get("price_set") or "").strip()   # FU265: which NAMED set to generate with
    refresh_competitor_facts = bool(data.get("refresh_competitor_facts"))   # FU151 (A): ignore the cache
    refresh_competitor_slugs = [str(s).strip() for s in (data.get("refresh_competitor_slugs") or [])
                                if str(s).strip()]   # FU160: selectively refresh only these competitors
    # FU213 (Change 5): per-brand PRICE PAGE links pasted on the generate form. Saved on the brand
    # (so the next blog is prefilled and "Re-check prices" uses them) and read by the generator.
    # IGNORED entirely when Include pricing is off.
    price_links_in = (data.get("price_links") or []) if include_pricing else []
    # FU214 (Change 1/5): the PRICE ROWS pasted on the generate form. Saved on the brand before
    # generating (so the priced set is in hand when the writer runs) and, like the links, ignored
    # entirely when Include pricing is off.
    price_table_in = (data.get("price_table") or []) if include_pricing else []
    # FU133: YMYL authoritative sourcing — checkbox True/False; absent = auto-detect from the brand.
    ymyl_in = data.get("ymyl")
    ymyl_arg = (True if ymyl_in is True else (False if ymyl_in is False else None))
    # Optional per-blog byline override (falls back to the brand byline when blank).
    byline = {k: (data.get(k) or "").strip() for k in
              ("author_name", "author_title", "reviewer_name", "reviewer_title",
               "disclosure", "image_url")}
    if not brand_id or not seed:
        return jsonify({"error": "brand_id and seed are required"}), 400
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")

    def task(_task_id=None):
        from generators.blog_gen import BlogGenerator
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            brand = bg.get_brand(brand_id)
            if not brand:
                raise ValueError("brand not found")
            claude = ClaudeClient(api_key)
            # Lazily fill a missing author/logo from the brand's own site (once; negative-cached)
            # so the byline/schema are populated without the user re-enriching the brand.
            brand = _ensure_brand_byline_logo(claude, bg, brand)
            brand = _ensure_content_context(claude, bg, brand)   # FU212: read new lines / auto once
            # FU259: rows the operator entered that did not survive validation. Declared HERE —
            # assigning it inside this closure makes it local to the closure, so an outer
            # declaration is shadowed and the read below raises UnboundLocalError on every run
            # where nothing was dropped.
            _price_table_note = ""
            if price_links_in:   # FU213 (Change 5): save the pasted links, then generate with them
                _save_price_links(bg, brand, price_links_in)
                brand = bg.get_brand(brand_id) or brand
            # FU265 — the brand carries which set THIS run uses, so `_brand_price_table` (the one
            # accessor) resolves it without every caller having to pass it down.
            brand = dict(brand, _price_set=price_set)
            if price_table_in:   # FU214: save the pasted price rows, then generate with them
                _stored, _pt_dropped, _pt_flagged, _canon = _save_price_table(
                    bg, brand, price_table_in, set_name=price_set)   # FU265: into THAT set only
                # the refetch drops the tag, so put it back — it is a per-run marker, not stored
                brand = dict(bg.get_brand(brand_id) or brand, _price_set=price_set)
                # FU259 — say what did not survive. The Save button returns the dropped rows to the
                # operator; this path threw them away, so a table that validated to NOTHING looked
                # exactly like a table that was never filled in. Measured on a real run: seven rows
                # sent, seven dropped, zero stored, and the only trace was a count in a server log
                # nobody reads. The article then priced everything from automatic sourcing and the
                # operator was told nothing at all.
                if _pt_dropped:
                    _why = "; ".join(
                        f"\u201c{str(d.get('raw') or d.get('brand') or '')[:40]}\u201d — "
                        f"{d.get('why') or 'rejected'}" for d in _pt_dropped[:4])
                    _price_table_note = (
                        f"price table: {len(_pt_dropped)} row(s) you entered were NOT saved "
                        f"({_why}"
                        + (f"; +{len(_pt_dropped) - 4} more" if len(_pt_dropped) > 4 else "")
                        + "). Every price needs its currency symbol ($28.99, not 28.99) and a brand "
                          "name. Any price on the page came from automatic sourcing instead")
                    print(f"[price-table] {_price_table_note}", flush=True)
            # Optional: pull the brand's live Reddit thread (post + comments incl. the brand
            # comment) so the article can cite it as community social proof.
            reddit_thread, reddit_status = _blog_reddit_evidence(claude, bg, reddit_url)
            # FU90: sibling titles so geo variants differentiate instead of converging.
            try:
                _sibs = bg.get_all_blogs(brand_id=brand_id)
                # FU197: only PUBLISHED siblings reach the prompt, each with its live URL. An
                # unpublished draft used to be listed here and the writer would then point readers
                # at it ("PeterMD has published a dedicated guide on ...") — a page that exists
                # nowhere. Consistency/de-duplication still works off the published set.
                sibling_titles = [{"title": b.get("title"), "meta_description": b.get("meta_description"),
                                   "url": _blog_published_url(b)} for b in _sibs
                                  if (b.get("title") or "").strip() and _blog_published_url(b)][:10]
                # FU114: PUBLISHED sibling-blog URLs — the cluster half of the internal-link targets.
                sibling_links = [(b.get("title") or "", _blog_published_url(b))
                                 for b in _sibs if _blog_published_url(b)][:8]
            except Exception:
                sibling_titles, sibling_links = [], []
            _writer, _wmode = _build_blog_writer(bg)   # FU153: off/None unless operator enabled it
            if _wmode != "off":
                _writer_touch()   # FU164: keep the self-hosted container warm across back-to-back blogs
            _bgen = BlogGenerator(claude, bg, writer=_writer, writer_mode=_wmode)
            blog = _bgen.generate_blog(
                brand, seed, extra_keywords=keywords,
                source_urls=source_urls, research_notes=research_notes,
                use_web_search=use_web_search, reddit_thread=reddit_thread,
                deep_verify=deep_verify, allow_pause=True,   # FU79: pause if a tool can't be sourced
                geo=geo, sibling_titles=sibling_titles,      # FU90
                qualifier=qualifier,                         # FU93
                internal_links=internal_links, sibling_links=sibling_links,  # FU114
                ymyl=ymyl_arg,                               # FU133
                refresh_competitor_facts=refresh_competitor_facts,   # FU151 (A)
                refresh_competitor_slugs=refresh_competitor_slugs,   # FU160
                include_pricing=include_pricing,   # FU162
                guide=guide,   # FU216
                compare_level=compare_level)   # FU263
            if not blog:
                raise ValueError(claude.last_error or "Blog generation failed")
            # FU79 — PAUSE: a tool couldn't be sourced after all retries. Persist the partial generation
            # (draft body + a JSON checkpoint) as 'awaiting_sources' and ask the user for a manual
            # link/fact; the blog is finished later via POST /api/blogs/<id>/provide-sources.
            pending = blog.get("_pending") if isinstance(blog, dict) else None
            if pending:
                ck = pending.get("checkpoint") or {}
                cart = ck.get("article") or {}
                gcost = pending.get("gen_cost", 0)
                blog_id = bg.save_blog(
                    brand_id, seed,
                    title=cart.get("title", ""),
                    meta_description=cart.get("meta_description", ""),
                    keywords=cart.get("keywords") or [],
                    body_markdown=cart.get("body_markdown", ""),
                    linkedin_text="",
                    claims_flagged=cart.get("claims_flagged") or [],
                    status="awaiting_sources",
                    prompt_version="",
                    source_urls=source_urls, research_notes=research_notes,
                    use_web_search=use_web_search, reddit_url=reddit_url,
                    reddit_status=reddit_status, deep_verify=deep_verify,
                    include_pricing=(1 if include_pricing else 0),   # FU162
                    gen_cost=gcost, **byline,
                )
                bg.update_blog(blog_id, pending_state=json.dumps(pending))
                if guide:
                    bg.update_blog(blog_id, guide=1)   # FU216: resume + regenerate reuse it
                bg.update_blog(blog_id, ymyl=("off" if ymyl_in is False else   # FU133
                                              (pending.get("checkpoint", {}).get("sourcing", {}).get("ymyl") or "")))
                if geo:
                    bg.update_blog(blog_id, geo=geo)   # FU90: reused by resume/regenerate
                if qualifier:
                    bg.update_blog(blog_id, qualifier=qualifier)   # FU93
                if internal_links:
                    bg.update_blog(blog_id, internal_links=1,      # FU114
                                   meta_title=(cart.get("meta_title") or ""))
                return {"blog_id": blog_id, "needs_sources": True,
                        "missing": pending.get("missing") or [],
                        "reddit_status": reddit_status,
                        "reddit_note": _reddit_status_note(reddit_status),
                        # FU205 (R6): tell the operator WHY these tools are unsourced. A starved run
                        # mass-pauses, and without this the modal asks for four links while saying
                        # nothing about the tool having stopped looking after the ceiling.
                        "budget_warning": pending.get("budget_warning", ""),
                        "gen_cost": gcost}
            # FU84: adaptive disclosure — a user-typed byline disclosure wins; else the article's
            # generated, factually-accurate line (e.g. "one of the platforms compared in this guide").
            if not byline.get("disclosure"):
                byline["disclosure"] = (blog.get("disclosure") or "").strip()
            blog_id = bg.save_blog(
                brand_id, seed,
                title=blog.get("title", ""),
                meta_description=blog.get("meta_description", ""),
                keywords=blog.get("keywords") or [],
                body_markdown=blog.get("body_markdown", ""),
                # FU81: resolve the short post's {link} placeholder (brand site) before persisting.
                linkedin_text=_sub_link(blog.get("linkedin_text", ""), _blog_link_target({}, brand)),
                claims_flagged=blog.get("claims_flagged") or [],
                status="draft",
                prompt_version=blog.get("prompt_version", ""),
                source_urls=source_urls, research_notes=research_notes,
                use_web_search=use_web_search, reddit_url=reddit_url,
                reddit_status=reddit_status, deep_verify=deep_verify,
                include_pricing=(1 if include_pricing else 0),   # FU162
                gen_cost=blog.get("gen_cost", 0), **byline,
            )
            _save_blog_evidence(bg, blog_id, _bgen)   # FU220: the evidence this blog was written from
            if geo:
                bg.update_blog(blog_id, geo=geo)   # FU90: persisted → regenerate reuses it
            if guide:
                bg.update_blog(blog_id, guide=1)   # FU216: persisted → regenerate reuses it
            if compare_level:
                bg.update_blog(blog_id, compare_level=compare_level)   # FU263: regenerate reuses it
            # FU265 — PIN the prices this blog was generated with. Without it a regenerate reads the
            # brand's table as it stands NOW, so a price entered for a DIFFERENT blog silently
            # rewrote this one's published figures. The set name is kept too, so the UI can show
            # which one it was and offer to re-pick.
            _pin = price_table_in or _blog_price_rows_from_sets(brand, price_set)
            if _pin:
                bg.update_blog(blog_id, price_rows=json.dumps(_pin),
                               price_set=(price_set or ""))
            # FU133: persist the RESOLVED vertical ('off' when the user explicitly unticked).
            bg.update_blog(blog_id, ymyl=("off" if ymyl_in is False else (blog.get("ymyl") or "")))
            if qualifier:
                bg.update_blog(blog_id, qualifier=qualifier)   # FU93: same
            if internal_links:
                bg.update_blog(blog_id, internal_links=1,      # FU114: regenerate re-reads the row
                               meta_title=(blog.get("meta_title") or ""))
            _qr = blog.get("quality_report") or {}   # FU151 (D): persist + return the quality scorecard
            if _qr:
                bg.update_blog(blog_id, quality_report=_qr)
            # FU205 (R2): the verification pass's full report was computed on EVERY generation and
            # then discarded — no column, no writer anywhere. Store it, and store the structured
            # warning list beside it so a reopened blog shows whole warnings, not a re-split string.
            if blog.get("verify_report"):
                bg.update_blog(blog_id, verify_report=blog["verify_report"])
            # FU259 — a price row that validated to nothing is the operator's own input vanishing,
            # so it belongs in the same list every other check writes to, not only in a server log.
            if _price_table_note:
                blog["warnings"] = (blog.get("warnings") or []) + [
                    {"check": "price-table", "detail": _price_table_note}]
                blog["geo_warning"] = "; ".join(
                    x for x in [(blog.get("geo_warning") or ""), _price_table_note] if x)
            if blog.get("warnings"):
                bg.update_blog(blog_id, warnings=blog["warnings"])
            # FU202: keep BOTH versions — the body as it stood before the verification pass edited it.
            # Written only when the pass actually changed something, so an untouched blog stores nothing.
            if blog.get("body_pre_verify"):
                bg.update_blog(blog_id, body_pre_verify=blog["body_pre_verify"])
            # FU164/167: persist the self-hosted writer-pass duration + outcome + watermark-removal LEVEL
            if blog.get("writer_secs") or blog.get("writer_mode_used"):
                bg.update_blog(blog_id, writer_secs=(blog.get("writer_secs") or 0),
                               writer_mode_used=(blog.get("writer_mode_used") or ""),
                               writer_overlap=(blog.get("writer_overlap") or 0),
                               writer_longest_run=(blog.get("writer_longest_run") or 0),
                               writer_residual_share=(blog.get("writer_residual_share") or 0),
                               writer_residual_discretionary=(blog.get("writer_residual_discretionary") or 0),
                               writer_longest_discretionary_run=(blog.get("writer_longest_discretionary_run") or 0),
                               writer_stage_secs=json.dumps(blog.get("writer_stage_secs") or {}),
                               writer_was_cold=(1 if blog.get("writer_was_cold") else 0),
                               writer_grade=(blog.get("writer_grade") or ""))
            return {"blog_id": blog_id, "reddit_status": reddit_status,
                    "reddit_note": _reddit_status_note(reddit_status),
                    "gen_cost": blog.get("gen_cost", 0),
                    "geo_warning": blog.get("geo_warning", ""),   # FU90: doorway signal → toast
                    "warnings": blog.get("warnings") or [],   # FU205 (R2): one entry per check that fired
                    "key_facts_warning": blog.get("key_facts_warning", ""),   # FU150: pricing-conflict toast
                    "writer_secs": blog.get("writer_secs", 0),   # FU164
                    "writer_mode_used": blog.get("writer_mode_used", ""),   # FU164 ('fallback' = watermark NOT stripped)
                    "writer_warning": blog.get("writer_warning", ""),   # FU164
                    "writer_overlap": blog.get("writer_overlap", 0),   # FU167: n=5 prose overlap
                    "writer_longest_run": blog.get("writer_longest_run", 0),   # FU167: longest verbatim run
                    "writer_residual_share": blog.get("writer_residual_share", 0),   # FU171: residual mass
                    "writer_residual_discretionary": blog.get("writer_residual_discretionary", 0),   # FU172
                    "writer_longest_discretionary_run": blog.get("writer_longest_discretionary_run", 0),
                    "writer_stage_secs": blog.get("writer_stage_secs") or {},   # FU173: where the time went
                    "writer_was_cold": bool(blog.get("writer_was_cold")),
                    "writer_grade": blog.get("writer_grade", ""),   # FU167: thorough|strong|not-confirmed|fallback
                    "quality_report": _qr}   # FU151 (D)
        finally:
            bg.close()

    return jsonify({"task_id": start_task("blog_generate", task, pass_task_id=True)})

@app.route("/api/blogs/<int:blog_id>/regenerate", methods=["POST"])
def api_blog_regenerate(blog_id):
    """Regenerate part of a blog ('article' | 'linkedin' | 'verify' | 'all') in the
    background. Returns a task_id."""
    data = request.get_json() or {}
    part = (data.get("part") or "all").lower()
    keywords = data.get("keywords")
    if part not in ("article", "linkedin", "verify", "all"):
        return jsonify({"error": "part must be article|linkedin|verify|all"}), 400
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")

    def task(_task_id=None):
        from generators.blog_gen import BlogGenerator, PROMPT_VERSION as _bg_prompt_version
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            blog = bg.get_blog(blog_id)
            if not blog:
                raise ValueError("blog not found")
            brand = bg.get_brand(blog.get("brand_id"))
            if not brand:
                raise ValueError("brand not found")
            claude = ClaudeClient(api_key)
            claude.reset_usage()   # FU54: cost this regeneration from real API usage
            try:
                from generators.blog_gen import _BLOG_COST_CEILING
                claude.set_cost_ceiling(_BLOG_COST_CEILING)   # FU56: keep a regen under ~$2
            except Exception:
                pass
            brand = _ensure_brand_byline_logo(claude, bg, brand)   # lazy byline/logo (negative-cached)
            brand = _ensure_content_context(claude, bg, brand)   # FU212
            _writer, _wmode = _build_blog_writer(bg)   # FU153: off/None unless operator enabled it
            if _wmode != "off":
                _writer_touch()   # FU164: keep the self-hosted container warm across back-to-back blogs
            gen = BlogGenerator(claude, bg, writer=_writer, writer_mode=_wmode)
            brand = _brand_for_regenerate(brand, blog)   # FU265: this blog's own prices
            seed = blog.get("seed") or ""
            # Reuse the sources captured at generate time so regeneration stays grounded.
            stored_urls = blog.get("source_urls") or []
            stored_notes = blog.get("research_notes") or ""
            stored_web = bool(blog.get("use_web_search"))
            stored_deep = bool(blog.get("deep_verify"))   # FU48: reuse the verify-agent choice
            stored_reddit = (blog.get("reddit_url") or "").strip()
            stored_geo = (blog.get("geo") or "").strip()   # FU90: reuse the blog's geography
            stored_qual = (blog.get("qualifier") or "").strip()   # FU93: reuse the qualifier
            _sy = (blog.get("ymyl") or "").strip()   # FU133: reuse the YMYL choice
            stored_ymyl = (False if _sy == "off" else (_sy or None))
            stored_il = bool(blog.get("internal_links"))   # FU114: reuse the linking choice
            stored_px = (blog.get("include_pricing", 1) != 0)   # FU162: reuse the pricing choice
            stored_guide = bool(blog.get("guide"))   # FU216: reuse the general-guide choice
            gen._compare_level = str(blog.get("compare_level") or "").strip().lower()   # FU263
            if gen._compare_level not in ("brand", "product"):
                gen._compare_level = ""
            # FU216: prepared BEFORE the evidence fetch below (its local filter needs the service area).
            # The effective geography may be a place the seed names; this blog's own stored source
            # URLs are the operator's input for THIS blog, so they are never filtered out.
            stored_geo = gen._prepare_guide(brand, seed, stored_geo, guide=stored_guide)
            gen._guide_keep_urls = {str(u).strip().rstrip("/").lower() for u in (stored_urls or [])
                                    if str(u).strip()}
            sib_links = []
            try:   # FU90: sibling titles (excluding this blog) so the regen stays differentiated
                _sibs = bg.get_all_blogs(brand_id=blog.get("brand_id"))
                # FU197: published-only, with the live URL (see the generate path).
                sib_titles = [{"title": b.get("title"), "meta_description": b.get("meta_description"),
                               "url": _blog_published_url(b)} for b in _sibs
                              if b.get("id") != blog_id and (b.get("title") or "").strip()
                              and _blog_published_url(b)][:10]
                # FU114: published sibling URLs (excluding this blog) — cluster link targets.
                sib_links = [(b.get("title") or "", _blog_published_url(b))
                             for b in _sibs if b.get("id") != blog_id and _blog_published_url(b)][:8]
            except Exception:
                sib_titles = []
            reddit_thread, reddit_status = _blog_reddit_evidence(claude, bg, stored_reddit)
            evidence = gen._gather_evidence(brand, seed, source_urls=stored_urls,
                                            research_notes=stored_notes,
                                            use_web_search=stored_web,
                                            reddit_thread=reddit_thread)
            article = {"title": blog.get("title") or "",
                       "body_markdown": blog.get("body_markdown") or "",
                       "keywords": blog.get("keywords") or []}
            # FU205 (R1/R2): the partial-regenerate paths now run the full check set, so they have
            # warnings and a scorecard to report. Previously they computed neither and the endpoint
            # returned an empty geo_warning for every part but "all".
            _part_warn, _part_qr, _part_warnings, _part_vrep = "", {}, [], {}

            def _park(pending):
                """FU207 — a regenerate that needs the operator's input. Stores the checkpoint and
                NOTHING else: the blog's body, title, LinkedIn post and status are left exactly as they
                are, so a published blog keeps serving its finished version while the question waits.
                (A first Generate has no finished version to protect, which is why that path saves
                the draft and sets `awaiting_sources` instead.) The cost of this partial run is kept
                on the checkpoint and added to the resume, so the finished regenerate reports its
                true total."""
                pend = dict(pending)
                pend["mode"] = "regenerate"
                pend["part"] = part
                bg.update_blog(blog_id, pending_state=pend)
                print(f"[blog_regenerate] blog #{blog_id} part={part}: PAUSED for "
                      f"{len(pend.get('missing') or [])} competitor(s) — the existing blog is untouched",
                      flush=True)
                return {"blog_id": blog_id, "needs_sources": True, "regenerate": True, "part": part,
                        "missing": pend.get("missing") or [],
                        "budget_warning": pend.get("budget_warning", ""),
                        "gen_cost": pend.get("gen_cost", 0)}
            if part == "all":
                fresh = gen.generate_blog(brand, seed, extra_keywords=keywords,
                                          source_urls=stored_urls, research_notes=stored_notes,
                                          use_web_search=stored_web, reddit_thread=reddit_thread,
                                          deep_verify=stored_deep,
                                          geo=stored_geo, sibling_titles=sib_titles,   # FU90
                                          qualifier=stored_qual,                       # FU93
                                          internal_links=stored_il, sibling_links=sib_links,  # FU114
                                          ymyl=stored_ymyl,                            # FU133
                                          include_pricing=stored_px,                   # FU162
                                          guide=stored_guide,                          # FU216
                                          allow_pause=True)                            # FU207: ask, like Generate
                if fresh and fresh.get("_pending"):
                    fresh["_pending"]["checkpoint"]["part"] = "all"
                    return _park(fresh["_pending"])
                if not fresh:
                    raise ValueError(claude.last_error or "Regeneration failed")
                bg.update_blog(
                    blog_id, title=fresh.get("title", ""),
                    meta_description=fresh.get("meta_description", ""),
                    meta_title=fresh.get("meta_title", ""),   # FU114

                    keywords=fresh.get("keywords") or [],
                    body_markdown=fresh.get("body_markdown", ""),
                    linkedin_text=_sub_link(fresh.get("linkedin_text", ""),
                                            _blog_link_target(blog, brand)),   # FU81
                    claims_flagged=fresh.get("claims_flagged") or [])
                # FU202: both versions. Always written (to "" when this run changed nothing) so a
                # regenerate can never leave the PREVIOUS run's snapshot beside a new body.
                bg.update_blog(blog_id, body_pre_verify=(fresh.get("body_pre_verify") or ""))
                # FU84: fill a BLANK stored disclosure from the fresh generation (never clobber an edit).
                if not (blog.get("disclosure") or "").strip() and (fresh.get("disclosure") or "").strip():
                    bg.update_blog(blog_id, disclosure=fresh["disclosure"].strip())
                if fresh.get("writer_secs") or fresh.get("writer_mode_used"):   # FU164/167
                    bg.update_blog(blog_id, writer_secs=(fresh.get("writer_secs") or 0),
                                   writer_mode_used=(fresh.get("writer_mode_used") or ""),
                                   writer_overlap=(fresh.get("writer_overlap") or 0),
                                   writer_longest_run=(fresh.get("writer_longest_run") or 0),
                                   writer_residual_share=(fresh.get("writer_residual_share") or 0),
                                   writer_residual_discretionary=(fresh.get("writer_residual_discretionary") or 0),
                                   writer_longest_discretionary_run=(fresh.get("writer_longest_discretionary_run") or 0),
                                   writer_stage_secs=json.dumps(fresh.get("writer_stage_secs") or {}),
                                   writer_was_cold=(1 if fresh.get("writer_was_cold") else 0),
                                   writer_grade=(fresh.get("writer_grade") or ""))
            elif part == "article":
                # FU114/115: rebuild verified targets via the shared builder (own evidence pages +
                # published siblings + the site's existing live posts discovered from the sitemap).
                _lt = gen._build_link_targets(brand, sib_links) if stored_il else None
                a = gen.generate_article(brand, seed, extra_keywords=keywords, evidence=evidence,
                                         geo=stored_geo, sibling_titles=sib_titles,   # FU90
                                         qualifier=stored_qual,                       # FU93
                                         internal_links=stored_il, link_targets=_lt,  # FU114
                                         guide=stored_guide)                          # FU216
                if not a:
                    raise ValueError(claude.last_error or "Article regeneration failed")
                # FU205 (R1): keep the pre-rewrite draft. `verify_claims` and the reconcile inside
                # `verify_and_complete` BOTH rewrite the whole body and are both allowed to drop
                # sections — `_restore_dropped_sections` exists precisely because of them. This path
                # never captured the draft, so a dropped section was lost permanently here while the
                # main path restored it.
                _draft = a.get("body_markdown", "")
                v = gen.verify_claims(brand, a, evidence=evidence)
                a["body_markdown"] = (v or {}).get("body_markdown") or a.get("body_markdown", "")
                flagged = (v or {}).get("flagged") or []
                # FU49: always source competitors + fill the comparison (deep = extra corroboration)
                a["claims_flagged"] = flagged   # FU207: carried through a pause, so the resume keeps it
                vc = gen.verify_and_complete(brand, seed, a, deep=stored_deep, geo=stored_geo,
                                             qualifier=stored_qual, include_pricing=stored_px,   # FU93/162
                                             allow_pause=True, draft_body=_draft, part="article",   # FU207
                                             guide=stored_guide)   # FU216
                if vc and vc.get("_pending"):
                    return _park(vc["_pending"])
                if vc:
                    a["body_markdown"] = vc["body_markdown"]
                    flagged = flagged + vc["flagged"]
                # FU205 (R1): the SAME composition the main path uses — substance guard, H1 re-pin,
                # symbol scrub, Sources rebuild, invisible-char strip and every deterministic check —
                # instead of the lone `_rebuild_sources` this branch used to hand-roll.
                gen._finalize_article(brand, seed, a, _draft, geo=stored_geo, qualifier=stored_qual,
                                      ymyl=stored_ymyl, link_targets=_lt, with_linkedin=False,
                                      include_pricing=stored_px,   # FU213
                                      guide=stored_guide)   # FU216
                body = a.get("body_markdown", "")
                _part_warn = a.get("geo_warning", "")
                _part_qr = a.get("quality_report") or {}
                _part_warnings = a.get("warnings") or []
                _part_vrep = a.get("verify_report") or {}
                bg.update_blog(
                    blog_id, title=a.get("title", ""),
                    meta_description=a.get("meta_description", ""),
                    meta_title=a.get("meta_title", ""),   # FU114
                    keywords=a.get("keywords") or [],
                    body_markdown=body,
                    claims_flagged=flagged,
                    # FU183: this body is now GENERATED, so drop the FU180 "imported" marker —
                    # otherwise the badge keeps asserting an origin the text no longer has.
                    prompt_version=_bg_prompt_version)
            elif part == "verify":
                # FU205 (R1): the STORED body is the draft these two rewrites are measured against.
                _draft = article.get("body_markdown", "")
                v = gen.verify_claims(brand, article, evidence=evidence)
                if not v:
                    raise ValueError(claude.last_error or "Verify pass failed")
                body_md = v["body_markdown"]
                flagged = v["flagged"]
                # FU49: always source competitors + fill the comparison (deep = extra corroboration)
                vc = gen.verify_and_complete(brand, seed,
                                             {**article, "body_markdown": body_md, "claims_flagged": flagged},
                                             deep=stored_deep, geo=stored_geo,
                                             qualifier=stored_qual, include_pricing=stored_px,   # FU93/162
                                             allow_pause=True, draft_body=_draft, part="verify",   # FU207
                                             guide=stored_guide)   # FU216
                if vc and vc.get("_pending"):
                    return _park(vc["_pending"])
                if vc:
                    body_md = vc["body_markdown"]
                    flagged = flagged + vc["flagged"]
                # FU205 (R1): same composition as the main path (see part=article above).
                _fa = {**article, "body_markdown": body_md}
                gen._finalize_article(brand, seed, _fa, _draft, geo=stored_geo,
                                      qualifier=stored_qual, ymyl=stored_ymyl, with_linkedin=False,
                                      include_pricing=stored_px,   # FU213
                                      guide=stored_guide)   # FU216
                _part_warn = _fa.get("geo_warning", "")
                _part_qr = _fa.get("quality_report") or {}
                _part_warnings = _fa.get("warnings") or []
                _part_vrep = _fa.get("verify_report") or {}
                bg.update_blog(blog_id, body_markdown=_fa.get("body_markdown", ""),
                               claims_flagged=flagged,
                               prompt_version=_bg_prompt_version)   # FU183: no longer "imported"
            elif part == "linkedin":
                li = gen.generate_linkedin(brand, seed, article, geo=stored_geo,   # FU91
                                           guide=stored_guide)   # FU216
                bg.update_blog(blog_id, linkedin_text=_sub_link(li or "",
                                                                _blog_link_target(blog, brand)))   # FU81
            # FU207: a regenerate that completed supersedes any pause still sitting on this blog —
            # an older regenerate nobody answered, or a first Generate that paused. Left in place, the
            # banner would keep asking, and answering it would overwrite this fresh result with the
            # stale checkpoint's. A blog that was only ever a paused draft is now a finished draft.
            if part in ("all", "article", "verify"):
                _save_blog_evidence(bg, blog_id, gen)   # FU220: the evidence this version was written from
                if blog.get("pending_state"):
                    bg.update_blog(blog_id, pending_state="")
                if blog.get("status") == "awaiting_sources":
                    bg.update_blog(blog_id, status="draft")
            if stored_reddit:
                bg.update_blog(blog_id, reddit_status=reddit_status)
            regen_cost = round(claude.usage_cost(), 4)   # FU54: cost of this regeneration
            bg.update_blog(blog_id, gen_cost=regen_cost)
            # FU90: surface the doorway signal from a full regen (part=all runs _finalize_article).
            _geo_warn = (fresh.get("geo_warning", "") if part == "all" else _part_warn)
            _kf_warn = (fresh.get("key_facts_warning", "") if part == "all" else "")   # FU150
            # FU205 (R1): part=article / part=verify now produce a real scorecard too — report and
            # persist it instead of dropping it on the floor.
            _qr = (fresh.get("quality_report") or {}) if part == "all" else _part_qr   # FU151 (D)
            if _qr:
                bg.update_blog(blog_id, quality_report=_qr)
            # FU205 (R2): persist the verification report + the structured warning list on every
            # regenerate part, so a reopened blog shows what the tool actually checked.
            _wl = (fresh.get("warnings") or []) if part == "all" else _part_warnings
            _vrep = (fresh.get("verify_report") or {}) if part == "all" else _part_vrep
            if _wl:
                bg.update_blog(blog_id, warnings=_wl)
            if _vrep:
                bg.update_blog(blog_id, verify_report=_vrep)
            return {"blog_id": blog_id, "part": part, "reddit_status": reddit_status,
                    "reddit_note": _reddit_status_note(reddit_status), "gen_cost": regen_cost,
                    "geo_warning": _geo_warn, "key_facts_warning": _kf_warn,
                    "warnings": _wl,   # FU205 (R2): one entry per check that fired
                    "writer_secs": (fresh.get("writer_secs", 0) if part == "all" else 0),   # FU164
                    "writer_mode_used": (fresh.get("writer_mode_used", "") if part == "all" else ""),   # FU164
                    "writer_warning": (fresh.get("writer_warning", "") if part == "all" else ""),   # FU164
                    "writer_overlap": (fresh.get("writer_overlap", 0) if part == "all" else 0),   # FU167
                    "writer_longest_run": (fresh.get("writer_longest_run", 0) if part == "all" else 0),   # FU167
                    "writer_residual_share": (fresh.get("writer_residual_share", 0) if part == "all" else 0),   # FU171
                    "writer_residual_discretionary": (fresh.get("writer_residual_discretionary", 0) if part == "all" else 0),
                    "writer_longest_discretionary_run": (fresh.get("writer_longest_discretionary_run", 0) if part == "all" else 0),
                    "writer_stage_secs": (fresh.get("writer_stage_secs", {}) if part == "all" else {}),
                    "writer_was_cold": (bool(fresh.get("writer_was_cold")) if part == "all" else False),
                    "writer_grade": (fresh.get("writer_grade", "") if part == "all" else ""),   # FU167
                    "quality_report": _qr}
        finally:
            bg.close()

    return jsonify({"task_id": start_task("blog_regenerate", task, pass_task_id=True)})

@app.route("/api/blogs/<int:blog_id>/check-links", methods=["POST"])
def api_blog_check_links(blog_id):
    """FU151 (D): on-demand HTTP-verify the blog's ## Sources URLs + emitted links (link-rot). Kept OFF
    the generation hot path — the operator triggers it. Persists the result into the quality_report."""
    def task(_task_id=None):
        import requests as _rq
        import time as _time
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            blog = bg.get_blog(blog_id)
            if not blog:
                raise ValueError("blog not found")
            body = blog.get("body_markdown") or ""
            urls = set(re.findall(r"\]\((https?://[^)\s]+)\)", body))          # markdown links
            urls |= set(re.findall(r"(?m)^\s*[-*].*?(https?://[^\s)]+)", body))  # ## Sources bullet URLs
            results = []
            for u in sorted(urls):
                u = u.rstrip(".,);]")
                ok, status, reason = False, 0, "error"
                try:
                    r = _rq.get(u, headers={"User-Agent": _BROWSER_UA}, timeout=8, allow_redirects=True)
                    status = r.status_code
                    ok = 200 <= status < 400
                    # FU221 (R5): a walled page (403 / 429 …) is NOT a dead link — it stops our
                    # checker, not the reader. Only a page that is gone (404 / 410) counts as dead.
                    reason = ("ok" if ok else "not-found" if status in (404, 410)
                              else "walled" if status in (401, 403, 429, 503) else "error")
                except Exception:
                    ok, status, reason = False, 0, "error"
                results.append({"url": u, "ok": ok, "status": status, "reason": reason})
            dead = [r for r in results if r["reason"] == "not-found"]
            qr = blog.get("quality_report") if isinstance(blog.get("quality_report"), dict) else {}
            qr = dict(qr or {})
            qr["link_check"] = {"checked": len(results), "dead": len(dead), "results": results,
                                "at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())}
            bg.update_blog(blog_id, quality_report=qr)
            return {"blog_id": blog_id, "checked": len(results), "dead": len(dead), "results": results}
        finally:
            bg.close()
    return jsonify({"task_id": start_task("blog_check_links", task, pass_task_id=True)})

@app.route("/api/blogs/<int:blog_id>/verify", methods=["POST"])
def api_blog_verify(blog_id):
    """FU201 — the MANUAL half of the verification layer. Body:
    {"surface": "blog"|"linkedin_post"|"linkedin_article", "use": "original"|"rewritten"}.

    `use="original"` checks `body_markdown` and CLAUDE writes the repairs.
    `use="rewritten"` checks the stored rewrite and QWEN writes them — the operator's "check the same
    thing using claude but correct it using qwen".

    Unlike the automatic pass (which is deterministic, free, and runs inside `_finalize_article`), this
    one spends a Claude call to read the article semantically and then REPAIRS prose — so every repair
    goes through `_verify_repair_gate` and a refused repair leaves the original untouched and is
    reported."""
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
    _COLS = {
        "blog": ("body_markdown", "rewritten_body", True),
        "linkedin_post": ("linkedin_text", "linkedin_rewritten", False),
        "linkedin_article": ("linkedin_article", "linkedin_article_rewritten", False),
        # FU250 — the imported version gets the same treatment as the generated one. The H1 is NOT
        # re-pinned to the seed: that guard keeps OUR heading on the target query, and this body's
        # heading is the operator's, so re-pinning it would edit what they uploaded.
        "imported": ("imported_body", "imported_rewritten", False),
    }
    _data = request.get_json(silent=True) or {}
    _surface = _data.get("surface") or "blog"
    _use = _data.get("use") or "original"
    if _surface not in _COLS:
        return jsonify({"error": f"unknown surface {_surface!r}"}), 400
    if _use not in ("original", "rewritten"):
        return jsonify({"error": f"unknown use {_use!r}"}), 400
    _orig_col, _rw_col, _pin_h1 = _COLS[_surface]
    _col = _orig_col if _use == "original" else _rw_col

    def task(_task_id=None):
        from generators.blog_gen import BlogGenerator
        import time as _t
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            blog = bg.get_blog(blog_id)
            if not blog:
                raise ValueError("blog not found")
            body = blog.get(_col) or ""
            if not body.strip():
                raise ValueError(f"nothing to verify — generate the "
                                 f"{_surface.replace('_', ' ')} {_use} first")
            brand = bg.get_brand(blog.get("brand_id")) or {}
            writer = None
            if _use == "rewritten":
                cfg = _resolve_writer_config(bg)
                if not cfg["endpoint_url"] or not cfg["key"]:
                    raise ValueError("configure the writer endpoint + API key in Settings first "
                                     "(the rewrite is repaired on the self-hosted model)")
                writer = WriterClient(cfg["endpoint_url"], cfg["key"], cfg["model"])
            claude = ClaudeClient(api_key)
            claude.reset_usage()
            gen = BlogGenerator(claude, bg, writer=writer,
                                writer_mode="rewrite" if writer else "off")
            article = {"body_markdown": body,
                       "meta_description": blog.get("meta_description") or ""}

            # 1. deterministic: formatting REPAIRED, consistency FLAGGED (identical to the auto pass)
            body, fmt_fixes = gen._verify_format_fix(body)
            article["body_markdown"] = body
            flags = gen._verify_consistency(brand, article)
            # 2. content: Claude READS the whole article; Claude or Qwen writes the repairs, gated.
            #    FU202 — the same code-side split as the automatic pass: only the mechanically safe
            #    kinds are ever repaired, everything else is reported beside the deterministic flags.
            issues, assessment = gen._verify_content(brand, body)
            _fixable = [i for i in issues if i.get("kind") in gen._VF_FIXABLE and i.get("fix")]
            for i in issues:
                if i not in _fixable:
                    flags.append({"kind": i.get("kind") or "content",
                                  "problem": i.get("problem") or "",
                                  "detail": (i.get("quote") or "")[:110]})
            body, applied, skipped = gen._verify_apply_repairs(
                body, _fixable, brand, repair=("writer" if _use == "rewritten" else "claude"))
            # 3. the guards this path does not get for free (it runs OUTSIDE _finalize_article):
            #    _rebuild_sources re-applies the punt scrub, the table resolver, the edit-narration
            #    scrub and the contiguous-[S#] renumber over whatever the repairs changed.
            body = gen._rebuild_sources(gen._sa(body), brand)   # FU217: keeps the verified wording
            if _pin_h1:
                body = gen._force_h1(body, blog.get("seed") or "")

            report = {"at": _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime()),
                      "use": _use, "repaired_by": "qwen" if _use == "rewritten" else "claude",
                      "fixed": fmt_fixes, "flagged": flags,
                      "applied": applied, "skipped": skipped,
                      "n_fixed": len(fmt_fixes), "n_flagged": len(flags),
                      "n_applied": len(applied), "n_skipped": len(skipped)}
            if assessment:
                report["assessment"] = assessment   # FU202: the overall quality read
            if _use == "original":
                qr = blog.get("quality_report") if isinstance(blog.get("quality_report"), dict) else {}
                qr = dict(qr or {})
                qr["verify"] = report
                bg.update_blog(blog_id, **{_col: body}, quality_report=qr)
            else:
                _meta = blog.get("rewrites_meta")
                _meta = dict(_meta) if isinstance(_meta, dict) else {}
                _entry = dict(_meta.get(_surface) or {})
                _entry["verify"] = report
                _meta[_surface] = _entry
                bg.update_blog(blog_id, **{_col: body}, rewrites_meta=_meta)
            return {"blog_id": blog_id, "ok": True, **report,
                    "cost": round(claude.usage_cost(), 4)}
        finally:
            bg.close()
    return jsonify({"task_id": start_task("blog_verify", task, pass_task_id=True)})

# ── FU208: verify a finished blog → review with the operator's input → a SEPARATE verified version ──
# The original body_markdown is never written by any of these endpoints. The verified version sits
# beside the original exactly like the watermark-free version (use=verified on every export).
def _vx_source_text(blog, source):
    """(body, meta_description) the analysis/apply works on: the original blog, or the verified
    version on a "Verify again" round."""
    if source == "verified":
        return ((blog.get("verified_body") or ""),
                (blog.get("verified_meta_description") or blog.get("meta_description") or ""))
    return (blog.get("body_markdown") or ""), (blog.get("meta_description") or "")


def _vx_merge_decisions(session, decisions):
    """Fold the review panel's per-item decisions into the stored items (so a re-check or a redo
    carries them). Unknown ids are ignored."""
    session = dict(session or {})
    decisions = decisions if isinstance(decisions, dict) else {}
    items = []
    for it in (session.get("items") or []):
        it = dict(it)
        d = decisions.get(it.get("id"))
        if isinstance(d, dict):
            merged = dict(it.get("decision") or {})
            for k in ("approved", "action", "new_value", "comment", "save_canonical", "fixes"):
                if k in d:
                    merged[k] = d[k]
            it["decision"] = merged
        items.append(it)
    session["items"] = items
    return session


def _vx_now():
    import time as _t
    return _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime())


@app.route("/api/blogs/<int:blog_id>/verify-analyze", methods=["POST"])
def api_blog_verify_analyze(blog_id):
    """FU208 — run the scrutiny ANALYSIS (background task). Body:
      {"notes": [{"text","value","url"}], "source": "original"|"verified"}  — a new analysis
      {"recheck": true, "decisions": {...}, "added": [...], "instructions": "..."}  — Re-check with my input
    Writes only `verify_session`."""
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
    data = request.get_json(silent=True) or {}
    recheck = bool(data.get("recheck"))
    source_req = (data.get("source") or "original").strip()
    if source_req not in ("original", "verified"):
        return jsonify({"error": f"unknown source {source_req!r}"}), 400

    def task(_task_id=None):
        from generators.blog_gen import BlogGenerator, _VX_COST_CEILING
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            blog = bg.get_blog(blog_id)
            if not blog:
                raise ValueError("blog not found")
            existing = blog.get("verify_session") if isinstance(blog.get("verify_session"), dict) else {}
            if recheck:
                if not existing.get("status"):
                    raise ValueError("there is no analysis to re-check — run Verify first")
                prior = _vx_merge_decisions(existing, data.get("decisions"))
                source = prior.get("source") or "original"
                notes = list(prior.get("notes") or []) + list(data.get("added") or [])
                instructions = (data.get("instructions") if data.get("instructions") is not None
                                else prior.get("instructions")) or ""
            else:
                prior, source = {}, source_req
                notes = data.get("notes") or []
                instructions = ""
            body, meta = _vx_source_text(blog, source)
            if not body.strip():
                raise ValueError("there is no verified version yet — create one first"
                                 if source == "verified" else "the blog has no body to verify")
            brand = bg.get_brand(blog.get("brand_id")) or {}
            claude = ClaudeClient(api_key)
            claude.reset_usage()
            claude.set_cost_ceiling(_VX_COST_CEILING)   # gates web search; skips are counted and shown
            gen = BlogGenerator(claude, bg)
            session = gen.verify_analyze(brand, body, meta, notes=notes, prior=prior,
                                         instructions=instructions)
            session["source"] = source
            session["cost"] = round(claude.usage_cost(), 4)
            session["total_cost"] = round(float(prior.get("total_cost") or 0) + session["cost"], 4)
            # a fresh analysis over an APPLIED one keeps the applied session aside, so Discard restores
            # "Redo corrections" instead of losing it
            _keep = existing if existing.get("status") == "applied" else existing.get("previous_applied")
            if _keep:
                session["previous_applied"] = {k: v for k, v in _keep.items()
                                               if k not in ("pages", "previous_applied")}
            bg.update_blog(blog_id, verify_session=session)
            st = session.get("stats") or {}
            return {"blog_id": blog_id, "ok": True, "items": len(session.get("items") or []),
                    "claims": st.get("claims", 0), "confirmed": st.get("confirmed", 0),
                    "searches": st.get("searches", 0), "skipped_searches": st.get("skipped_searches", 0),
                    "search_capped": st.get("search_capped", 0), "cost": session["cost"]}
        finally:
            bg.close()
    return jsonify({"task_id": start_task("blog_verify_analyze", task, pass_task_id=True,
                                     dedup_key=f"blog_verify_analyze:{blog_id}")})


def _vx_run_apply(blog_id, api_key, redo, data):
    from generators.blog_gen import BlogGenerator, upsert_canonical_value
    bg = Database(DB_PATH)
    bg.connect()
    bg.initialize()
    try:
        blog = bg.get_blog(blog_id)
        if not blog:
            raise ValueError("blog not found")
        session = blog.get("verify_session") if isinstance(blog.get("verify_session"), dict) else {}
        if redo:
            if session.get("status") != "applied" or not isinstance(session.get("applied_from"), dict):
                raise ValueError("there are no applied corrections to redo — create a verified version first")
            body = session["applied_from"].get("body") or ""
            meta = session["applied_from"].get("meta") or ""
            added = session.get("added") or []
            instructions = session.get("instructions") or ""
        else:
            if session.get("status") not in ("ready", "applied"):
                raise ValueError("there is no analysis to apply — run Verify first")
            session = _vx_merge_decisions(session, data.get("decisions"))
            added = data.get("added") or []
            instructions = (data.get("instructions") or "").strip()
            body, meta = _vx_source_text(blog, session.get("source") or "original")
        if not body.strip():
            raise ValueError("the source text is empty")
        brand = bg.get_brand(blog.get("brand_id")) or {}
        claude = ClaudeClient(api_key)
        claude.reset_usage()
        gen = BlogGenerator(claude, bg)
        out = gen.verify_apply(brand, body, meta, session, added=added, instructions=instructions,
                               seed=blog.get("seed") or "", redo=redo)
        report = out["report"]
        report["canonical"] = []
        if not redo:
            for req in report.get("canonical_requests") or []:
                try:
                    kf, saved = upsert_canonical_value(brand.get("key_facts"), req["kind"], req.get("product"),
                                                       req["value"], req.get("source_url") or "",
                                                       req.get("label") or "")
                    if saved:
                        bg.update_brand(brand["id"], key_facts=json.dumps(kf))
                        brand["key_facts"] = json.dumps(kf)
                    report["canonical"].append({**req, "saved": bool(saved),
                                                **({} if saved else {"reason": "this brand has named per-product "
                                                   "prices; a price with no product name is not kept"})})
                except Exception as e:
                    report["canonical"].append({**req, "saved": False, "reason": str(e)})
        cost = round(claude.usage_cost(), 4)
        report["cost"] = cost
        report["at"] = _vx_now()
        report["source"] = session.get("source") or "original"
        session = dict(session)
        if not redo:
            session.update({"status": "applied", "applied_at": report["at"], "added": added,
                            "instructions": instructions, "applied_from": {"body": body, "meta": meta}})
        else:
            session["redone_at"] = report["at"]
        total = round(float(session.get("total_cost") or 0) + cost, 4)
        session["total_cost"] = total
        bg.update_blog(blog_id, verified_body=out["body"], verified_meta_description=out["meta_description"],
                       verified_at=report["at"], verified_report=report, verified_cost=total,
                       verify_session=session)
        return {"blog_id": blog_id, "ok": True, "n_applied": report.get("n_applied", 0),
                "n_refused": report.get("n_refused", 0), "n_items": report.get("n_items", 0),
                "cost": cost, "total_cost": total, "redo": redo}
    finally:
        bg.close()


@app.route("/api/blogs/<int:blog_id>/verify-apply", methods=["POST"])
def api_blog_verify_apply(blog_id):
    """FU208 — "Create verified version": apply the approved items (+ comments, edits, added
    corrections, general instructions) to a copy of the source text. Body:
    {"decisions": {item_id: {approved, action, new_value, comment, save_canonical, fixes}},
     "added": [{text, value, url}], "instructions": "..."}"""
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
    data = request.get_json(silent=True) or {}
    return jsonify({"task_id": start_task("blog_verify_apply",
                                          lambda _task_id=None: _vx_run_apply(blog_id, api_key, False, data),
                                          pass_task_id=True, dedup_key=f"blog_verify_apply:{blog_id}")})


@app.route("/api/blogs/<int:blog_id>/verify-redo", methods=["POST"])
def api_blog_verify_redo(blog_id):
    """FU208 — "Redo corrections": the same approved analysis, re-written wording. No page fetch and
    no web search — the analysis is reused as stored."""
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
    return jsonify({"task_id": start_task("blog_verify_redo",
                                          lambda _task_id=None: _vx_run_apply(blog_id, api_key, True, {}),
                                          pass_task_id=True, dedup_key=f"blog_verify_apply:{blog_id}")})


@app.route("/api/blogs/<int:blog_id>/verify-discard", methods=["POST"])
def api_blog_verify_discard(blog_id):
    """FU208 — discard the analysis awaiting review. If it replaced an applied one, that one comes back
    (so "Redo corrections" still works). The verified version itself is kept."""
    db = get_db()
    try:
        blog = db.get_blog(blog_id)
        if not blog:
            return jsonify({"error": "blog not found"}), 404
        s = blog.get("verify_session") if isinstance(blog.get("verify_session"), dict) else {}
        restored = s.get("previous_applied") if s.get("status") != "applied" else None
        db.update_blog(blog_id, verify_session=(restored or {}))
        return jsonify({"ok": True, "restored": bool(restored)})
    finally:
        db.close()

@app.route("/api/blogs/<int:blog_id>/provide-sources", methods=["POST"])
def api_blog_provide_sources(blog_id):
    """FU79 — finish a blog PAUSED awaiting manual sources. Body: {sources:[{tool,url,fact}]}.
    Each provided tool's url (fetched verbatim) or pasted fact becomes a tool-labeled evidence block
    so the reconcile keeps that tool's row; any missing tool the user does NOT provide (blank / skipped
    / a 'Skip all' with empty sources) is dropped, exactly as the silent behavior would have. Only the
    reconcile TAIL runs (no re-gather / re-generate / re-source). Returns a task_id."""
    data = request.get_json() or {}
    raw = data.get("sources")
    sources = [s for s in raw if isinstance(s, dict)] if isinstance(raw, list) else []
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")

    def task(_task_id=None):
        from generators.blog_gen import BlogGenerator
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            blog = bg.get_blog(blog_id)
            if not blog:
                raise ValueError("blog not found")
            pending = blog.get("pending_state") or {}
            checkpoint = (pending or {}).get("checkpoint") or {}
            if not checkpoint:
                raise ValueError("blog is not awaiting sources")
            brand = bg.get_brand(blog.get("brand_id"))
            if not brand:
                raise ValueError("brand not found")
            claude = ClaudeClient(api_key)
            claude.reset_usage()   # cost only the resume (added to the prior gen_cost)
            try:
                from generators.blog_gen import _BLOG_COST_CEILING
                claude.set_cost_ceiling(_BLOG_COST_CEILING)
            except Exception:
                pass
            brand = _ensure_brand_byline_logo(claude, bg, brand)
            brand = _ensure_content_context(claude, bg, brand)   # FU212
            _writer, _wmode = _build_blog_writer(bg)   # FU153: resume path also runs the writer pass
            if _wmode != "off":
                _writer_touch()   # FU164: keep the self-hosted container warm across back-to-back blogs
            gen = BlogGenerator(claude, bg, writer=_writer, writer_mode=_wmode)
            seed = blog.get("seed") or ""
            # FU207: a paused REGENERATE resumes against the blog as it stands. "Re-verify" never
            # carried the title or meta through its checkpoint (it never changes them), so fill any
            # blank field from the live row — otherwise the scorecard written below would mark the
            # meta description missing on a blog that has one.
            _regen = (pending or {}).get("mode") == "regenerate"
            _rpart = (pending or {}).get("part") or "all"
            if _regen:
                _ca = checkpoint.setdefault("article", {})
                for _k in ("title", "meta_description", "meta_title", "keywords"):
                    if not _ca.get(_k) and blog.get(_k):
                        _ca[_k] = blog.get(_k)
            art = gen.finish_pending_blog(brand, seed, checkpoint, sources)
            if not art:
                raise ValueError(claude.last_error or "Finishing the blog failed")
            _save_blog_evidence(bg, blog_id, gen)   # FU220: incl. the operator's provided sources
            resume_cost = round(claude.usage_cost(), 4)
            # FU207: a regenerate reports what the REGENERATE cost (its partial run + this resume),
            # exactly as the regenerate endpoint does; a first Generate adds to the paused draft's cost.
            total_cost = round((float((pending or {}).get("gen_cost") or 0) if _regen
                                else float(blog.get("gen_cost") or 0)) + resume_cost, 4)
            # FU134: operator-provided links are KEPT — merged into this blog's source_urls (so a
            # regenerate re-fetches them) AND into the brand's known_sources (so every FUTURE blog
            # for this brand starts with them; capped, deduped).
            _prov_urls = [str(s.get("url") or "").strip() for s in sources
                          if isinstance(s, dict) and not s.get("skip") and str(s.get("url") or "").strip()]
            if _prov_urls:
                try:
                    _merged_blog = list(dict.fromkeys((blog.get("source_urls") or []) + _prov_urls))
                    bg.update_blog(blog_id, source_urls=_merged_blog)
                    _known = []
                    try:
                        _known = json.loads(brand.get("known_sources") or "[]")
                    except Exception:
                        _known = []
                    _merged_brand = list(dict.fromkeys(_known + _prov_urls))[-15:]
                    bg.update_brand(brand["id"], known_sources=json.dumps(_merged_brand))
                    print(f"[provide-sources] kept {len(_prov_urls)} operator link(s): blog source_urls "
                          f"+ brand known_sources ({len(_merged_brand)} total)", flush=True)
                except Exception as e:
                    print(f"[provide-sources] persist links failed: {e}", flush=True)
            if _regen:
                # FU207: write back EXACTLY what the paused button writes when it doesn't pause.
                # "Re-verify" never touched the title; "Regen article" never touched the LinkedIn
                # post. The blog's status is left alone — a published blog stays published — unless
                # it was only ever a paused draft, which it now no longer is.
                _w = {"body_markdown": art.get("body_markdown", ""),
                      "claims_flagged": art.get("claims_flagged") or [],
                      "prompt_version": art.get("prompt_version", ""),
                      "pending_state": "", "gen_cost": total_cost}
                if _rpart in ("all", "article"):
                    _w.update(title=art.get("title", ""),
                              meta_description=art.get("meta_description", ""),
                              meta_title=art.get("meta_title", ""),
                              keywords=art.get("keywords") or [])
                if _rpart == "all":
                    _w["linkedin_text"] = _sub_link(art.get("linkedin_text", ""),
                                                    _blog_link_target(blog, brand))   # FU81
                    _w["body_pre_verify"] = art.get("body_pre_verify") or ""   # FU202: both versions
                    if (not (blog.get("disclosure") or "").strip()
                            and (art.get("disclosure") or "").strip()):
                        _w["disclosure"] = art["disclosure"].strip()   # FU84: fill a blank, never clobber
                if blog.get("status") == "awaiting_sources":
                    _w["status"] = "draft"
                bg.update_blog(blog_id, **_w)
            else:
                bg.update_blog(
                    blog_id,
                    title=art.get("title", ""),
                    meta_description=art.get("meta_description", ""),
                    keywords=art.get("keywords") or [],
                    body_markdown=art.get("body_markdown", ""),
                    linkedin_text=art.get("linkedin_text", ""),
                    claims_flagged=art.get("claims_flagged") or [],
                    status="draft",
                    prompt_version=art.get("prompt_version", ""),
                    pending_state="",   # clear the checkpoint — no longer awaiting sources
                    gen_cost=total_cost,
                )
            # FU205 (R2): a RESUMED blog runs the exact same checks as an unpaused one, and every
            # one of them used to be thrown away here — this endpoint returned {blog_id, resumed,
            # gen_cost} and wrote no scorecard, so the operator never saw a single warning on a blog
            # that paused. FU204's price-ask deliberately routes MORE blogs down this path, which is
            # what made the gap worth closing first.
            _r_qr = art.get("quality_report") or {}
            if _r_qr:
                bg.update_blog(blog_id, quality_report=_r_qr)
            if art.get("verify_report"):
                bg.update_blog(blog_id, verify_report=art["verify_report"])
            if art.get("warnings"):
                bg.update_blog(blog_id, warnings=art["warnings"])
            return {"blog_id": blog_id, "resumed": True, "gen_cost": total_cost,
                    "regenerate": _regen, "part": (_rpart if _regen else ""),
                    "geo_warning": art.get("geo_warning", ""),
                    "warnings": art.get("warnings") or [],
                    "key_facts_warning": art.get("key_facts_warning", ""),
                    "quality_report": _r_qr}
        finally:
            bg.close()

    return jsonify({"task_id": start_task("blog_provide_sources", task, pass_task_id=True)})

@app.route("/api/blogs/<int:blog_id>/discard-pending", methods=["POST"])
def api_blog_discard_pending(blog_id):
    """FU207 — cancel a paused REGENERATE and keep the blog exactly as it is.

    A regenerate pause leaves the finished blog untouched while it waits, so walking away is a real
    choice and needs a real button — otherwise the banner asks forever. Refused for a first-generation
    pause: that blog has no finished version to fall back to, so the only ways forward are providing
    sources or skipping them."""
    db = get_db()
    try:
        blog = db.get_blog(blog_id)
        if not blog:
            return jsonify({"error": "blog not found"}), 404
        pending = blog.get("pending_state") or {}
        if not pending:
            return jsonify({"ok": True, "discarded": False})
        if pending.get("mode") != "regenerate":
            return jsonify({"error": "this blog has no finished version to keep yet — provide the "
                                     "sources or skip them to finish it"}), 400
        db.update_blog(blog_id, pending_state="")
        print(f"[blog_regenerate] blog #{blog_id}: paused regenerate discarded — blog kept as it was",
              flush=True)
        return jsonify({"ok": True, "discarded": True})
    finally:
        db.close()

@app.route("/api/blogs/<int:blog_id>/linkedin-article", methods=["POST"])
def api_blog_linkedin_article(blog_id):
    """FU59: rewrite a saved blog into a LONG-FORM LinkedIn ARTICLE in a chosen persona's VOICE
    (distinct from the short linkedin_text post). Background task; poll for {blog_id, gen_cost}."""
    data = request.get_json() or {}
    persona = (data.get("persona") or "").strip()
    manual_title = (data.get("title") or "").strip()   # FU83: user-entered headline → LOCKED verbatim
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")

    def task(_task_id=None):
        from generators.blog_gen import BlogGenerator
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            blog = bg.get_blog(blog_id)
            if not blog:
                raise ValueError("blog not found")
            brand = bg.get_brand(blog.get("brand_id")) or {}
            claude = ClaudeClient(api_key)
            claude.reset_usage()   # cost this article from real API usage (FU54 accumulator)
            gen = BlogGenerator(claude, bg)
            # FU92: the LinkedIn article carries NO disclosure line (removed per user request).
            art = gen.generate_linkedin_article(
                brand,
                {"title": blog.get("title") or "", "body_markdown": blog.get("body_markdown") or ""},
                persona_voice=persona,
                target_query=(blog.get("seed") or "").strip(),   # FU61: anchor to the exact target prompt
                manual_title=manual_title,                       # FU83: lock a user-typed headline
                geo=(blog.get("geo") or "").strip())             # FU91: preserve the geo focus
            if not art or not art.get("body_markdown"):
                raise ValueError(claude.last_error or "LinkedIn article generation failed")
            cost = round(claude.usage_cost(), 4)
            # FU81: resolve the {link} placeholder NOW (brand site, else published blog URL) so the
            # stored article / Copy / export never ship a literal "({link})".
            link = _blog_link_target(blog, brand)
            bg.update_blog(blog_id,
                           linkedin_article_title=art.get("title", ""),
                           linkedin_article=_sub_link(art.get("body_markdown", ""), link),
                           linkedin_article_persona=persona,
                           gen_cost=cost)
            return {"blog_id": blog_id, "gen_cost": cost}
        finally:
            bg.close()

    return jsonify({"task_id": start_task("blog_linkedin_article", task, pass_task_id=True)})

@app.route("/api/blogs/<int:blog_id>/youtube-script", methods=["POST"])
def api_blog_youtube_script(blog_id):
    """FU80: turn a saved blog into a full YouTube video PACKAGE — title, spoken script, description +
    chapters, a corrected caption transcript, a demo shot-list, thumbnail text, and an end-screen CTA —
    in a chosen presenter voice, constrained to the blog's already-verified facts. Background task; poll
    for {blog_id, gen_cost}. `variant` ∈ {question,demo} picks the head-query vs how/demo angle (rule 4)."""
    data = request.get_json() or {}
    persona = (data.get("persona") or "").strip()
    variant = (data.get("variant") or "question").strip().lower()
    if variant not in ("question", "demo"):
        variant = "question"
    try:   # FU97: operator-set target length in minutes (0/blank/garbage = model-decided, as today)
        duration_min = float(data.get("duration_min") or 0)   # FU203: FLOAT — 1.5 used to int() to 1
    except (TypeError, ValueError):
        duration_min = 0.0
    duration_min = 0.0 if duration_min <= 0 else max(0.5, min(30.0, duration_min))
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")

    def task(_task_id=None):
        from generators.blog_gen import BlogGenerator
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            blog = bg.get_blog(blog_id)
            if not blog:
                raise ValueError("blog not found")
            brand = bg.get_brand(blog.get("brand_id")) or {}
            claude = ClaudeClient(api_key)
            claude.reset_usage()
            gen = BlogGenerator(claude, bg)
            disclosure = (blog.get("disclosure") or brand.get("disclosure") or "").strip()
            pkg = gen.generate_youtube_script(
                brand,
                {"title": blog.get("title") or "", "body_markdown": blog.get("body_markdown") or ""},
                persona_voice=persona, disclosure=disclosure,
                target_query=(blog.get("seed") or "").strip(), variant=variant,   # FU61 anchor
                geo=(blog.get("geo") or "").strip(),                              # FU91 geo focus
                duration_min=duration_min)                                        # FU97 target length
            if not pkg or not pkg.get("script"):
                raise ValueError(claude.last_error or "YouTube script generation failed")
            cost = round(claude.usage_cost(), 4)
            bg.update_blog(blog_id,
                           youtube_title=pkg.get("title", ""),
                           youtube_script=pkg.get("script", ""),
                           youtube_description=pkg.get("description", ""),
                           youtube_captions=pkg.get("captions", ""),
                           youtube_persona=persona,
                           youtube_meta=pkg.get("meta") or {},
                           gen_cost=cost)
            return {"blog_id": blog_id, "gen_cost": cost}
        finally:
            bg.close()

    return jsonify({"task_id": start_task("blog_youtube_script", task, pass_task_id=True)})

@app.route("/api/blogs/<int:blog_id>", methods=["PATCH"])
def api_blog_patch(blog_id):
    """Manual edits to a blog's content fields."""
    data = request.get_json() or {}
    fields = {k: data[k] for k in
              ("title", "meta_description", "keywords", "body_markdown", "linkedin_text",
               "author_name", "author_title", "reviewer_name", "reviewer_title",
               "disclosure", "image_url",
               "linkedin_article", "linkedin_article_title", "linkedin_article_persona",
               "youtube_title", "youtube_script", "youtube_description", "youtube_captions",
               "youtube_persona",   # FU80
               "geo",               # FU90
               "qualifier",         # FU93
               "meta_title",        # FU114
               # FU154 fix: blogSave has always SENT rewritten_body, but it was never whitelisted —
               # so a manual edit to the watermark-free version was silently discarded on save.
               "rewritten_body",
               "linkedin_rewritten", "linkedin_article_rewritten",   # FU179
               "verified_body", "verified_meta_description",         # FU208
               "imported_body", "imported_rewritten",                # FU250
               "guide")                                              # FU216: flip, then regenerate
              if k in data}
    if "guide" in fields:
        fields["guide"] = 1 if fields["guide"] in (True, 1, "1", "true", "on") else 0
    if not fields:
        return jsonify({"error": "no editable fields supplied"}), 400
    db = get_db()
    try:
        if not db.get_blog(blog_id):
            return jsonify({"error": "blog not found"}), 404
        db.update_blog(blog_id, **fields)
        return jsonify(db.get_blog(blog_id))
    finally:
        db.close()

@app.route("/api/blogs/<int:blog_id>/publish", methods=["POST"])
def api_blog_publish(blog_id):
    """Mark a blog published (or update its live URL) on one platform."""
    data = request.get_json() or {}
    platform = (data.get("platform") or "").strip().lower()
    url = (data.get("published_url") or "").strip()
    if platform not in ("website", "linkedin", "youtube"):   # FU80: youtube video publish
        return jsonify({"error": "platform must be website|linkedin|youtube"}), 400
    # FU248: the URL is OPTIONAL. Marking a blog published and pasting its live link are two
    # different moments — a piece is often live before anyone has the URL to hand, and refusing the
    # mark until then meant the list could not be trusted as a record of what had shipped.
    db = get_db()
    try:
        if not db.get_blog(blog_id):
            return jsonify({"error": "blog not found"}), 404
        db.upsert_blog_platform(blog_id, platform, published_url=(url or None), status="published")
        return jsonify(db.get_blog(blog_id))
    finally:
        db.close()

@app.route("/api/blogs/<int:blog_id>/unpublish", methods=["POST"])
def api_blog_unpublish(blog_id):
    data = request.get_json() or {}
    platform = (data.get("platform") or "").strip().lower()
    if platform not in ("website", "linkedin", "youtube"):   # FU80: youtube video publish
        return jsonify({"error": "platform must be website|linkedin|youtube"}), 400
    db = get_db()
    try:
        if not db.get_blog(blog_id):
            return jsonify({"error": "blog not found"}), 404
        db.unpublish_blog_platform(blog_id, platform)
        return jsonify(db.get_blog(blog_id))
    finally:
        db.close()

def _normalize_md_lists(md_text):
    """python-markdown (classic Markdown rules) won't treat a list that directly follows a
    paragraph line — with no blank line between — as a list; it collapses the bullets into one
    <p> as literal "- item" text. Insert a blank line before the first item of any such list so
    it renders. Contiguous list items and fenced code blocks are left untouched."""
    lines = (md_text or "").split("\n")
    out = []
    in_fence = False
    list_re = re.compile(r"^\s*([-*+]\s+|\d+[.)]\s+)")
    for line in lines:
        s = line.lstrip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            out.append(line)
            continue
        if (not in_fence and list_re.match(line) and out
                and out[-1].strip() and not list_re.match(out[-1])):
            out.append("")  # blank line so the list starts a new block
        out.append(line)
    return "\n".join(out)


def _escape_md_hashtag_lines(md_text):
    """A line that is ENTIRELY hashtags (e.g. `#TikTokMarketing #AIMusic`) starts with `#`, which
    python-markdown parses as an H1 — turning an article's closing hashtags into a jumbo heading and
    eating the first `#`. Backslash-escape only the LEADING `#` so the line renders as a normal paragraph
    with a literal `#`. Real `##`/`###` subheads (a space after the hashes) never match this pattern."""
    import re
    line_re = re.compile(r"^\s*#\w[\w-]*(?:\s+#\w[\w-]*)*\s*$")
    out = []
    for ln in (md_text or "").split("\n"):
        if line_re.match(ln):
            ln = ln.replace("#", r"\#", 1)   # escape ONLY the leading hash → paragraph, literal '#'
        out.append(ln)
    return "\n".join(out)

def _linkify_md_urls(md_text):
    """Wrap bare http(s):// URLs in <…> so python-markdown renders them as clickable <a> links —
    it does NOT auto-link bare URLs, so the blog's ## Sources URLs were plain text. Skips URLs
    already inside a markdown link `](url)`, an autolink `<url>`, or link text `[url]`; trims
    trailing sentence punctuation out of the link; leaves fenced code blocks untouched."""
    bare = re.compile(r"(?<![\(<\[])https?://[^\s<>)\]]+")
    def _wrap(m):
        u = m.group(0)
        trail = ""
        while u and u[-1] in ".,;:!?":
            trail = u[-1] + trail
            u = u[:-1]
        return f"<{u}>{trail}"
    out = []
    in_fence = False
    for line in (md_text or "").split("\n"):
        s = line.lstrip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            out.append(line)
            continue
        out.append(line if in_fence else bare.sub(_wrap, line))
    return "\n".join(out)


def _inline_image_data_uri(url, timeout=6, max_bytes=1_200_000):
    """Fetch an image and return a base64 `data:` URI so the exported HTML is FULLY self-contained.
    A remote <img src="https://…"> frequently won't load in mobile file/email/preview viewers
    (external images blocked, or no network from a file:// context) — inlining makes the logo
    render everywhere, offline included. Returns "" on any failure / non-image / too-large, so the
    caller falls back to the remote URL."""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return ""
    try:
        import base64 as _b64
        import requests as _rq
        r = _rq.get(url, headers={"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")},
                    timeout=timeout)
        ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        if r.status_code != 200 or not ct.startswith("image/") or not r.content:
            return ""
        if len(r.content) > max_bytes:
            return ""
        return f"data:{ct};base64," + _b64.standard_b64encode(r.content).decode("ascii")
    except Exception as e:
        print(f"[blog export] logo inline failed for {url}: {e}", flush=True)
        return ""


# FU196 — the Google-Docs type scale, measured from the operator's reference document
# ("Can You Take TRT and a GLP-1 at the Same Time_.pdf", a Google Doc restyled by hand and
# exported). Manrope Regular + Bold throughout; H1 24pt, H2 18pt, H3 14pt, body 11pt. The last
# two are already Google Docs defaults — the reference is Docs' own defaults with the font
# swapped to Manrope and the top two heading levels raised.
#
# These land on the DRIVE/DOC surface only (fmt='gdoc'). The web export keeps its px-based
# stylesheet: 11pt in a browser is unreadably small.
_GDOC_FONT = "'Manrope',Arial,sans-serif"
_GDOC_TEXT = "#000000"
_GDOC_STYLES = {
    "h1": f"font-family:{_GDOC_FONT};font-size:24pt;font-weight:700;color:{_GDOC_TEXT};"
          f"line-height:1.2;margin:18pt 0 6pt",
    "h2": f"font-family:{_GDOC_FONT};font-size:18pt;font-weight:700;color:{_GDOC_TEXT};"
          f"line-height:1.2;margin:16pt 0 5pt",
    "h3": f"font-family:{_GDOC_FONT};font-size:14pt;font-weight:700;color:{_GDOC_TEXT};"
          f"line-height:1.2;margin:14pt 0 4pt",
    "h4": f"font-family:{_GDOC_FONT};font-size:12pt;font-weight:700;color:{_GDOC_TEXT};"
          f"line-height:1.2;margin:12pt 0 4pt",
    "p":  f"font-family:{_GDOC_FONT};font-size:11pt;color:{_GDOC_TEXT};line-height:1.2;"
          f"margin:0 0 10pt",
    "li": f"font-family:{_GDOC_FONT};font-size:11pt;color:{_GDOC_TEXT};line-height:1.2",
    "ul": "margin:0 0 10pt",
    "ol": "margin:0 0 10pt",
    "blockquote": f"font-family:{_GDOC_FONT};font-size:11pt;color:{_GDOC_TEXT};"
                  f"margin:0 0 10pt 18pt",
    "table": "border-collapse:collapse;width:100%;margin:0 0 10pt",
    "th": f"border:1px solid #cccccc;padding:5pt 7pt;vertical-align:top;text-align:left;"
          f"font-family:{_GDOC_FONT};font-size:11pt;font-weight:700;color:{_GDOC_TEXT}",
    "td": f"border:1px solid #cccccc;padding:5pt 7pt;vertical-align:top;text-align:left;"
          f"font-family:{_GDOC_FONT};font-size:11pt;color:{_GDOC_TEXT}",
    # Google Docs' own link blue, so imported links look native rather than browser-default.
    "a": "color:#1155cc;text-decoration:underline",
}


def _gdoc_css():
    """FU196 — the stylesheet half of the Docs styling (what Word reads when the .doc is opened
    locally). Drive's importer leans on the inline styles instead, so this is belt-and-braces."""
    rules = "".join(f"{tag}{{{decls}}}" for tag, decls in _GDOC_STYLES.items())
    return ("@page{margin:1in}"
            f"body{{font-family:{_GDOC_FONT};font-size:11pt;color:{_GDOC_TEXT};line-height:1.2;"
            "margin:0}" + rules)


def _apply_gdoc_inline_styles(html_fragment):
    """FU196 — write the Docs type scale onto every element as an INLINE style attribute.

    The Drive bridge hands our HTML to Google Drive's importer (the Apps Script posts it as
    text/html and asks for mimeType application/vnd.google-apps.document). That importer honours
    inline character formatting far more reliably than a <style> block, and inline formatting is
    what overrides Docs' built-in Heading 1/2/3 styles — without it every uploaded doc falls back
    to Arial at Docs' default sizes. Headings stay real <h1>/<h2>/<h3> so the Doc keeps the
    outline the reference document has.

    Any style already on the element WINS (ours are written first, and in one style attribute the
    later declaration of a property takes precedence). Never raises: on any failure the fragment
    is returned untouched, mirroring how the markdown render already degrades.
    """
    if not html_fragment or not html_fragment.strip():
        return html_fragment
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_fragment, "html.parser")
        # FU197: the operator's reference document has no section dividers, so the horizontal rules
        # the writer emits as "---" are dropped on the DOCS surface only. The stored markdown, the
        # Markdown export and the web HTML export keep them (FU191 still protects them there).
        for _hr in soup.find_all("hr"):
            _hr.decompose()
        for tag in soup.find_all(list(_GDOC_STYLES.keys())):
            base = _GDOC_STYLES.get(tag.name)
            if not base:
                continue
            existing = (tag.get("style") or "").strip().strip(";")
            tag["style"] = (base + ";" + existing) if existing else base
        return str(soup)
    except Exception as e:
        print(f"[gdoc] inline-style pass skipped: {e}", flush=True)
        return html_fragment


# FU202 — the reference formatting becomes a GUARANTEE that repairs itself.
#
# `_apply_gdoc_inline_styles` ends "Never raises: on any failure the fragment is returned untouched",
# and its own docstring states the consequence: without those inline styles "every uploaded doc falls
# back to Arial at Docs' default sizes". Nothing verified the styling landed, so there were two SILENT
# paths to a broken client deliverable:
#   * bs4 unavailable or the parse throws → zero inline styles → Arial at Docs' defaults;
#   * the markdown render throws → the whole body becomes one <pre> block: no headings (so no Docs
#     outline pane), no table, no type scale. `pre` is not even in _GDOC_STYLES.
# The operator's rule is "it should never fail", so this NEVER refuses an upload — it re-renders,
# re-styles with a dependency-free regex pass, and reports how much it had to rescue.
_GDOC_PRE_PAT = r"\A\s*<pre>(.*)</pre>\s*\Z"


def _gdoc_minimal_html(md_src):
    """Dependency-free markdown → HTML for the total-loss path (the markdown library itself failed).
    Covers what the reference document is actually made of: headings, paragraphs, lists and the
    comparison TABLE. Shipping one <pre> block instead would lose the Docs outline pane and the table,
    which is exactly the "overall structure" the operator asked to be maintained."""
    import re
    import html as _html
    out, rows, lst = [], [], None

    def _flush_list():
        nonlocal lst
        if lst:
            tag = lst[0]
            out.append(f"<{tag}>" + "".join(f"<li>{i}</li>" for i in lst[1]) + f"</{tag}>")
            lst = None

    def _flush_table():
        nonlocal rows
        if not rows:
            return
        hdr, body_rows = rows[0], [r for r in rows[1:] if not re.match(r"^[\s|:-]+$", "|".join(r))]
        out.append("<table><thead><tr>" + "".join(f"<th>{c}</th>" for c in hdr) + "</tr></thead><tbody>"
                   + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in body_rows)
                   + "</tbody></table>")
        rows = []

    def _inline(t):
        t = _html.escape(t)
        t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
        t = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', t)
        t = re.sub(r"&lt;(https?://[^&\s]+)&gt;", r'<a href="\1">\1</a>', t)
        return t

    para = []
    for ln in (md_src or "").split("\n"):
        st = ln.strip()
        if st.startswith("|"):
            _flush_list()
            if para:
                out.append("<p>" + _inline(" ".join(para)) + "</p>")
                para = []
            rows.append([c.strip() for c in st.strip("|").split("|")])
            continue
        _flush_table()
        m = re.match(r"^(#{1,6})\s+(.*)$", st)
        if m:
            _flush_list()
            if para:
                out.append("<p>" + _inline(" ".join(para)) + "</p>")
                para = []
            n = len(m.group(1))
            out.append(f"<h{n}>{_inline(m.group(2))}</h{n}>")
            continue
        m = re.match(r"^(?:[-*+]|(\d+)[.)])\s+(.*)$", st)
        if m:
            if para:
                out.append("<p>" + _inline(" ".join(para)) + "</p>")
                para = []
            tag = "ol" if m.group(1) else "ul"
            if not lst or lst[0] != tag:
                _flush_list()
                lst = (tag, [])
            lst[1].append(_inline(m.group(2)))
            continue
        _flush_list()
        if not st:
            if para:
                out.append("<p>" + _inline(" ".join(para)) + "</p>")
                para = []
            continue
        para.append(st)
    _flush_list()
    _flush_table()
    if para:
        out.append("<p>" + _inline(" ".join(para)) + "</p>")
    return "\n".join(out)


def _gdoc_regex_style(fragment):
    """Apply `_GDOC_STYLES` with NO dependency on bs4 — the fallback that covers the bs4-failure path.
    Mirrors `_apply_gdoc_inline_styles`' semantics: our declarations are written FIRST so any style
    already on the element still wins. Returns (fragment, n_elements_styled)."""
    import re
    n = 0
    frag = fragment or ""
    for tag, base in _GDOC_STYLES.items():
        def _fix(m, _base=base):
            nonlocal n
            attrs = m.group(2) or ""
            sm = re.search(r'style\s*=\s*"([^"]*)"', attrs, re.I)
            if sm:
                if sm.group(1).strip().startswith(_base):
                    return m.group(0)                       # already carries the spec, exactly
                merged = _base + ";" + sm.group(1).strip().strip(";")
                attrs = attrs[:sm.start()] + f'style="{merged}"' + attrs[sm.end():]
            else:
                attrs = attrs + f' style="{_base}"'
            n += 1
            return f"<{m.group(1)}{attrs}>"
        frag = re.sub(rf"<({re.escape(tag)})(?=[\s/>])([^>]*)>", _fix, frag, flags=re.I)
    return frag, n


def _gdoc_enforce_format(fragment, md_src=""):
    """Verify the reference spec landed on this fragment and REPAIR whatever did not — font, the
    24/18/14/11pt scale, the paragraph/heading MARGINS that give the Doc its rhythm, the table borders,
    and real <h1>/<h2>/<h3> tags so the Docs outline pane still works. Never raises, never refuses:
    an upload must not fail because of formatting. Returns (fragment, repairs)."""
    import re
    frag, repairs = fragment or "", 0
    try:
        # 1. total loss — the markdown render died and the whole body is one <pre> block.
        m = re.match(_GDOC_PRE_PAT, frag, re.S)
        if m:
            import html as _html
            src = md_src or _html.unescape(m.group(1))
            rebuilt = ""
            try:
                import markdown as _md
                rebuilt = _md.markdown(_linkify_md_urls(_normalize_md_lists(
                    _escape_md_hashtag_lines(scrub_markdown_formatting(src)[0]))),
                    extensions=["tables", "fenced_code"])
            except Exception:
                rebuilt = ""
            if not rebuilt.strip():
                rebuilt = _gdoc_minimal_html(src)
            if rebuilt.strip():
                frag = rebuilt
                repairs += 1
                print("[gdoc] format-guard: the body had collapsed to one <pre> block — re-rendered "
                      "with real headings, lists and tables", flush=True)
        # 2/3. verify the spec, and style anything that is missing it.
        frag, n = _gdoc_regex_style(frag)
        repairs += n
        if n:
            print(f"[gdoc] format-guard: {n} element(s) were missing the Manrope/type-scale spec "
                  "(the doc would have opened in Arial at Docs' defaults) — applied", flush=True)
    except Exception as e:                                  # never fail an upload over formatting
        print(f"[gdoc] format-guard skipped: {e}", flush=True)
        return fragment, 0
    return frag, repairs


def _gdoc_doc_page(page_title, inner_html, md_src=""):
    """FU196 — wrap already-rendered body HTML in the Manrope/Docs-targeted page shell.
    FU202: the styling is then VERIFIED and repaired — it can no longer fail silently."""
    import html as _html
    inner_html = _apply_gdoc_inline_styles(inner_html)
    inner_html = _gdoc_enforce_format(inner_html, md_src)[0]
    return (f'<!doctype html>\n<html lang="en"><head>\n<meta charset="utf-8">\n'
            f'<title>{_html.escape(page_title)}</title>\n<style>{_gdoc_css()}</style>\n</head>\n'
            f'<body>\n{inner_html}\n</body></html>\n')


def _render_blog_doc_page(blog, brand, body, page_title, desc, published, updated,
                          jsonld_str, slug, fmt):
    """FU131/FU137 — the shared html/gdoc page renderer: full byline + dates + content.
    fmt='html' embeds JSON-LD and downloads as .html; fmt='gdoc' omits the schema and
    serves a Word-compatible .doc (Drive converts it to a Google Doc). Returns a Response;
    the Drive-upload endpoint (FU137) reads .data off it."""
    import html as _html
    try:
        import markdown as _md
        # FU201: repair markdown FORMATTING before rendering. `_normalize_md_lists` only ever
        # covered LISTS; a "---" under a paragraph silently becomes a setext H2 (eating the
        # paragraph into a heading) and an unclosed "**" renders literally — both would ship
        # straight into the client's Google Doc. Applying it HERE also cleans bodies stored
        # before FU201 (notably the Qwen rewrite) with no GPU re-run.
        body = scrub_markdown_formatting(body)[0]
        inner = _md.markdown(_linkify_md_urls(_normalize_md_lists(_escape_md_hashtag_lines(body))),
                             extensions=["tables", "fenced_code"])
    except Exception:
        inner = "<pre>" + _html.escape(body) + "</pre>"
    # Open source/citation links in a new tab (the only <a> tags are the linkified URLs).
    inner = inner.replace("<a href=", '<a target="_blank" rel="noopener" href=')
    # Visible byline — a per-blog value overrides the brand byline; falls back to the brand's.
    def _bp(field):
        return ((blog.get(field) or (brand.get(field) if brand else "")) or "").strip()
    brand_name = (brand.get("name") if brand else "") or ""
    # Logo (per-blog image_url else brand logo_url), upgraded to https to avoid mixed content.
    logo = (blog.get("image_url") or "").strip() or ((brand.get("logo_url") or "").strip() if brand else "")
    if logo.startswith("http://"):
        logo = "https://" + logo[len("http://"):]
    byline_bits = []
    au = _bp("author_name")
    if au:   # show a byline ONLY when a real author is explicitly set — no auto "Editorial Team" attribution
        at = _bp("author_title")
        byline_bits.append("By " + _html.escape(au) + (f", {_html.escape(at)}" if at else ""))
    rv = _bp("reviewer_name")
    if rv:
        rt = _bp("reviewer_title")
        # FU133: on a medical YMYL page a named clinical reviewer is the E-E-A-T signal —
        # label it the way readers and engines expect.
        _rvverb = ("Medically reviewed by" if (blog.get("ymyl") or "") == "medical"
                   else "Reviewed by")
        byline_bits.append(f"{_rvverb} " + _html.escape(rv) + (f", {_html.escape(rt)}" if rt else ""))
    meta_byline = " · ".join(byline_bits)
    # Publisher disclosure line + the visible Published/Updated dateline are removed from blog
    # exports per operator request (the JSON-LD datePublished/dateModified are kept for SEO).
    disclosure = ""
    dline = []
    header = ""
    # FU196: the Drive/Docs surface opens on the byline placeholder, exactly like the operator's
    # reference document, so the brand logo is emitted for the WEB export only.
    if logo and fmt != "gdoc":
        # Inline the logo (base64) so it renders in mobile file/email viewers that block remote
        # images; fall back to the remote URL if the fetch fails or it's too large.
        logo_src = _inline_image_data_uri(logo) or logo
        header += (f'<p class="logo"><img src="{_html.escape(logo_src)}" '
                   f'alt="{_html.escape(brand_name)} logo"></p>\n')
    if meta_byline:
        header += f'<p class="byline">{meta_byline}</p>\n'
    if disclosure:
        header += f'<p class="byline"><em>{_html.escape(disclosure)}</em></p>\n'
    if dline:
        header += f'<p class="dates">{" · ".join(dline)}</p>\n'
    if fmt == "gdoc":
        # FU196: Docs-targeted styling — Manrope + the reference document's 24/18/14/11pt scale,
        # written onto every element inline so Drive's importer cannot fall back to Arial.
        css = _gdoc_css()
        header = _apply_gdoc_inline_styles(header)
        inner = _apply_gdoc_inline_styles(inner)
        # FU202: verify the spec actually landed and repair what did not. Covers BOTH silent paths —
        # a bs4 failure (no inline styles at all) and a markdown-render failure (one <pre> block).
        header = _gdoc_enforce_format(header)[0]
        inner, _gfix = _gdoc_enforce_format(inner, body)
        if _gfix:
            print(f"[gdoc] format-guard: rescued {_gfix} formatting problem(s) in {slug}", flush=True)
    else:
        css = ("body{max-width:740px;margin:2rem auto;padding:0 1rem;"
               "font:16px/1.6 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#1a1a1a}"
               "h1,h2,h3{line-height:1.25}table{border-collapse:collapse;width:100%}"
               "th,td{border:1px solid #ddd;padding:6px 10px;text-align:left}"
               ".byline,.dates{color:#666;font-size:.9rem;margin:.2rem 0}"
               ".logo{margin:0 0 .6rem}.logo img{max-height:56px;width:auto}")
    head = (f'<meta charset="utf-8">\n'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f'<title>{_html.escape(page_title)}</title>\n'
            + (f'<meta name="description" content="{_html.escape(desc)}">\n' if desc else "")
            + (f'<meta name="author" content="{_html.escape(meta_byline)}">\n' if meta_byline else "")
            + f'<style>{css}</style>\n'
            + (f'<script type="application/ld+json">\n{jsonld_str}\n</script>' if fmt == "html" else ""))
    page = (f'<!doctype html>\n<html lang="en"><head>\n{head}\n</head>\n<body>\n'
            f'{header}{inner}\n</body></html>\n')
    if fmt == "gdoc":
        resp = Response(page, mimetype="application/vnd.ms-word")
        resp.headers["Content-Disposition"] = f'attachment; filename="{slug}.doc"'
        return resp
    resp = Response(page, mimetype="text/html")
    resp.headers["Content-Disposition"] = f'attachment; filename="{slug}.html"'
    return resp


def _simple_doc_html(page_title, md_src):
    """FU143 — minimal doc page (title + rendered markdown, no byline/schema) for the Drive
    upload of the LinkedIn surfaces; same render chain as the linkedin export."""
    import html as _html
    try:
        import markdown as _md
        inner = _md.markdown(_linkify_md_urls(_normalize_md_lists(_escape_md_hashtag_lines(scrub_markdown_formatting(md_src)[0]))),
                             extensions=["tables", "fenced_code"])
    except Exception:
        inner = "<pre>" + _html.escape(md_src) + "</pre>"
    inner = inner.replace("<a href=", '<a target="_blank" rel="noopener" href=')
    # FU196: this doc is handed to a client too, so it carries the same Manrope type scale.
    return _gdoc_doc_page(page_title, inner, md_src)


@app.route("/api/blogs/<int:blog_id>/export")
def api_blog_export(blog_id):
    """Export the website article:
      - format=md (default): Markdown with a Last-updated dateline.
      - format=html: a SELF-CONTAINED, publish-ready HTML doc — Article + FAQPage JSON-LD embedded
        in <head>, meta tags, a visible byline + published/updated dates, light CSS — downloaded as
        an attachment.
      - format=jsonld: just the Article + FAQPage JSON-LD (to spot-check the structured data)."""
    import html as _html
    fmt = (request.args.get("format") or "md").lower()
    db = get_db()
    try:
        blog = db.get_blog(blog_id)
        brand = db.get_brand(blog.get("brand_id")) if blog else None
    finally:
        db.close()
    if not blog:
        return jsonify({"error": "blog not found"}), 404

    # FU59: the long-form LinkedIn ARTICLE, rendered as an INLINE HTML page (not an attachment) so the
    # user can open it and rich-text-copy it into LinkedIn's editor (which ignores raw Markdown).
    if fmt == "linkedin":
        art_title = (blog.get("linkedin_article_title") or "").strip()
        # FU179: ?use=rewritten serves the watermark-free version when one exists
        _uw = (request.args.get("use") or "").lower() == "rewritten"
        art_body = ((blog.get("linkedin_article_rewritten") if _uw else "") or "").strip() \
            or (blog.get("linkedin_article") or "").strip()
        if not art_body:
            return jsonify({"error": "no LinkedIn article generated yet"}), 404
        # FU81 backstop: articles generated BEFORE the persist-time substitution still carry a
        # literal {link} — resolve it at render so a re-export fixes them without a regen.
        art_body = _sub_link(art_body, _blog_link_target(blog, brand))
        md_src = (f"# {art_title}\n\n{art_body}") if art_title else art_body
        try:
            import markdown as _md
            inner = _md.markdown(_linkify_md_urls(_normalize_md_lists(_escape_md_hashtag_lines(scrub_markdown_formatting(md_src)[0]))),
                                 extensions=["tables", "fenced_code"])
        except Exception:
            inner = "<pre>" + _html.escape(md_src) + "</pre>"
        inner = inner.replace("<a href=", '<a target="_blank" rel="noopener" href=')
        li_css = ("body{max-width:740px;margin:2rem auto;padding:0 1rem;"
                  "font:16px/1.6 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#1a1a1a}"
                  "h1,h2,h3{line-height:1.25}")
        li_head = (f'<meta charset="utf-8">\n'
                   f'<meta name="viewport" content="width=device-width, initial-scale=1">\n'
                   f'<title>{_html.escape(art_title or "LinkedIn article")}</title>\n'
                   f'<style>{li_css}</style>')
        li_page = (f'<!doctype html>\n<html lang="en"><head>\n{li_head}\n</head>\n<body>\n'
                   f'{inner}\n</body></html>\n')
        li_resp = Response(li_page, mimetype="text/html")   # inline → select-all + rich-text copy
        if (request.args.get("dl") or "").strip():          # ?dl=1 → download as an .html file
            _base = art_title or blog.get("title") or "linkedin-article"
            _slug = (re.sub(r"[^a-z0-9]+", "-", _base.lower()).strip("-") or "linkedin-article")[:60]
            li_resp.headers["Content-Disposition"] = f'attachment; filename="{_slug}-linkedin.html"'
        return li_resp

    # FU87: the short LinkedIn POST — plain text (LinkedIn ignores Markdown anyway). Inline by
    # default; ?dl=1 downloads it as a .txt. The {link} placeholder is resolved at render as a
    # backstop for posts persisted before FU81.
    if fmt == "linkedin-post":
        # FU179: ?use=rewritten serves the watermark-free version when one exists
        _uw = (request.args.get("use") or "").lower() == "rewritten"
        post_txt = ((blog.get("linkedin_rewritten") if _uw else "") or "").strip() \
            or (blog.get("linkedin_text") or "").strip()
        if not post_txt:
            return jsonify({"error": "no LinkedIn post generated yet"}), 404
        post_txt = _sub_link(post_txt, _blog_link_target(blog, brand))
        lp_resp = Response(post_txt + "\n", mimetype="text/plain; charset=utf-8")
        if (request.args.get("dl") or "").strip():
            _base = blog.get("title") or "linkedin-post"
            _slug = (re.sub(r"[^a-z0-9]+", "-", _base.lower()).strip("-") or "linkedin-post")[:60]
            lp_resp.headers["Content-Disposition"] = f'attachment; filename="{_slug}-linkedin-post.txt"'
        return lp_resp

    # FU80: the YouTube CAPTION transcript — plain text (upload as a transcript; YouTube auto-syncs
    # timing). Corrected brand/license spelling so retrieval doesn't read a mangled auto-caption.
    if fmt == "youtube-captions":
        caps = (blog.get("youtube_captions") or "").strip()
        if not caps:
            return jsonify({"error": "no YouTube captions generated yet"}), 404
        yc_resp = Response(caps + "\n", mimetype="text/plain; charset=utf-8")
        if (request.args.get("dl") or "").strip():
            _base = blog.get("youtube_title") or blog.get("title") or "captions"
            _slug = (re.sub(r"[^a-z0-9]+", "-", _base.lower()).strip("-") or "captions")[:60]
            yc_resp.headers["Content-Disposition"] = f'attachment; filename="{_slug}-captions.txt"'
        return yc_resp

    # FU80: the full YouTube PACKAGE (title · script · description · chapters · shot-list · thumbnail ·
    # CTA), rendered INLINE. The description/CTA `{link}` placeholder is filled with the blog's published
    # website URL when one exists (owned-to-owned interlink, rule 16).
    if fmt == "youtube":
        yt_title = (blog.get("youtube_title") or "").strip()
        yt_script = (blog.get("youtube_script") or "").strip()
        if not yt_script:
            return jsonify({"error": "no YouTube script generated yet"}), 404
        yt_meta = blog.get("youtube_meta") or {}
        site_url = ""
        for p in (blog.get("platforms") or []):
            if p.get("platform") == "website" and (p.get("published_url") or "").strip():
                site_url = p["published_url"].strip()
                break
        _fill = (lambda s: (s or "").replace("{link}", site_url) if site_url else (s or ""))
        yt_desc = _fill(blog.get("youtube_description"))
        cta = _fill(yt_meta.get("cta"))
        shot_list = yt_meta.get("shot_list") or []
        thumb = (yt_meta.get("thumbnail_text") or "").strip()
        demo_title = (yt_meta.get("demo_title") or "").strip()
        chapters = [c for c in (yt_meta.get("chapters") or []) if isinstance(c, dict)]
        caps = (blog.get("youtube_captions") or "").strip()
        # The COMPLETE hand-off doc: everything needed to record + upload, in publish order.
        md_src = f"# {yt_title}\n\n## Video title\n\n{yt_title}\n"
        if demo_title:
            md_src += f"\n**Alternate title (how/demo angle):** {demo_title}\n"
        md_src += f"\n## Description (paste into YouTube)\n\n{yt_desc}\n"
        if chapters:
            md_src += ("\n## Chapters\n\n"
                       + "\n".join(f"- {(c.get('ts') or '00:00').strip()} — {(c.get('question') or '').strip()}"
                                   for c in chapters) + "\n")
        md_src += f"\n## Script\n\n{yt_script}\n"
        if shot_list:
            md_src += "\n## Shot list\n\n" + "\n".join(f"- {s}" for s in shot_list) + "\n"
        if thumb:
            md_src += f"\n## Thumbnail text\n\n{thumb}\n"
        if cta:
            md_src += f"\n## End-screen CTA\n\n{cta}\n"
        if caps:
            # fenced so the one-sentence-per-line transcript keeps its line breaks when rendered
            md_src += f"\n## Captions transcript (upload as the caption track)\n\n```\n{caps}\n```\n"
        # FU82 — pinned comment / tags / upload settings + checklist. Guarded on the new meta keys so
        # packages generated before FU82 render exactly as before.
        pinned = _fill((yt_meta.get("pinned_comment") or "").strip())
        yt_tags = [str(t).strip() for t in (yt_meta.get("tags") or []) if str(t).strip()]
        yt_category = (yt_meta.get("category") or "").strip()
        if pinned:
            md_src += f"\n## Pinned comment (post + pin after upload)\n\n{pinned}\n"
        if yt_tags:
            md_src += "\n## Tags\n\n" + ", ".join(yt_tags) + "\n"
        _yt_dur = yt_meta.get("duration_min")   # FU97: guarded — old packages have no key
        try:                                    # FU203: fractional — 1.5 must not print as "1"
            _dnum = float(_yt_dur or 0)
        except (TypeError, ValueError):
            _dnum = 0.0
        _dtxt = ("" if _dnum <= 0 else
                 str(int(round(_dnum))) if abs(_dnum - round(_dnum)) < 1e-9 else f"{_dnum:g}")
        # FU203: the deterministic length check — warning only, the operator decides.
        _len_warn = (yt_meta.get("length_warning") or "").strip()
        # FU215: the deterministic trade-offs balance check - warning only, same channel.
        _tradeoff_warn = (yt_meta.get("tradeoff_warning") or "").strip()
        # FU203: the checklist also carries the target length + length warning, so it renders for a
        # package that has one even when FU82's pinned/tags/category are all absent.
        if pinned or yt_tags or yt_category or _dtxt or _len_warn or _tradeoff_warn:
            # {link} resolution check — computed at render; auto-flips to ✓ once the blog's website
            # URL is published (the _fill above substitutes it everywhere).
            unresolved = sum((s or "").count("{link}") for s in (yt_desc, pinned, cta))
            link_line = (f"⚠ {unresolved} unresolved {{link}} placeholder(s) — publish the blog's "
                         f"website URL (or paste the link) before upload"
                         if unresolved else "✓ all links resolved")
            _dur_line = (f"- [ ] Target length: ~{_dtxt} min (the script was written to this "
                         f"budget)\n" if _dtxt else "")
            if _len_warn:
                _dur_line += f"- [ ] \u26a0 Length check: {_len_warn} — regenerate if that matters\n"
            if _tradeoff_warn:
                _dur_line += (f"- [ ] \u26a0 {_tradeoff_warn} — the trade-offs segment should "
                              f"close on this brand's lane; regenerate or edit before upload\n")
            md_src += ("\n## Upload settings & checklist\n\n"
                       + _dur_line +
                       f"- [ ] Links: {link_line}\n"
                       "- [ ] Upload the corrected captions transcript above (don't trust auto-captions "
                       "with brand / license terms)\n"
                       "- [ ] Post + PIN the pinned comment\n"
                       f"- [ ] Settings: category = {yt_category or 'Science & Technology'} · "
                       "language = English · audience = NOT made for kids\n"
                       "- [ ] Paid-promotion flag: NOT needed — this is the brand's own channel with the "
                       "disclosure in the description (the flag is for third-party paid endorsements); "
                       "do not flip it on\n")
        try:
            import markdown as _md
            inner = _md.markdown(_linkify_md_urls(_normalize_md_lists(_escape_md_hashtag_lines(scrub_markdown_formatting(md_src)[0]))),
                                 extensions=["tables", "fenced_code"])
        except Exception:
            inner = "<pre>" + _html.escape(md_src) + "</pre>"
        inner = inner.replace("<a href=", '<a target="_blank" rel="noopener" href=')
        yt_css = ("body{max-width:740px;margin:2rem auto;padding:0 1rem;"
                  "font:16px/1.6 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#1a1a1a}"
                  "h1,h2,h3{line-height:1.25}")
        yt_head = (f'<meta charset="utf-8">\n'
                   f'<meta name="viewport" content="width=device-width, initial-scale=1">\n'
                   f'<title>{_html.escape(yt_title or "YouTube script")}</title>\n'
                   f'<style>{yt_css}</style>')
        yt_page = (f'<!doctype html>\n<html lang="en"><head>\n{yt_head}\n</head>\n<body>\n'
                   f'{inner}\n</body></html>\n')
        yt_resp = Response(yt_page, mimetype="text/html")
        if (request.args.get("dl") or "").strip():
            _base = yt_title or blog.get("title") or "youtube-script"
            _slug = (re.sub(r"[^a-z0-9]+", "-", _base.lower()).strip("-") or "youtube-script")[:60]
            yt_resp.headers["Content-Disposition"] = f'attachment; filename="{_slug}-youtube.html"'
        return yt_resp

    # FU154: `?use=rewritten` exports the watermark-free rewrite (falls back to the original when
    # no rewrite exists). One swap covers md / html / gdoc below.
    _use = (request.args.get("use") or "").lower()
    _vf = _use == "verified" and bool((blog.get("verified_body") or "").strip())   # FU208
    if _use == "rewritten" and (blog.get("rewritten_body") or "").strip():
        # FU252 — a rewrite that changed what the article ASSERTS does not leave the building. The
        # article itself is untouched and exports normally; this refuses only the reworded copy,
        # which is the one handed to a client. `?force=1` is the deliberate override.
        _nr = (blog.get("rewritten_not_ready") or "").strip()
        if _nr and request.args.get("force") not in ("1", "true", "yes"):
            return jsonify({"error": "This rewrite is not ready to hand over.",
                            "not_ready": _nr,
                            "hint": "Re-run the rewrite, or add ?force=1 to export it anyway."}), 409
        body = blog["rewritten_body"]
    # FU250: the imported version and its own watermark-free rewrite export like any other body —
    # same renderer, same schema, same download — so whichever copy is the real one is the one you
    # can hand over. Each falls back to the generated body when it does not exist.
    elif _use == "imported" and (blog.get("imported_body") or "").strip():
        body = blog["imported_body"]
    elif _use == "imported_rewritten" and (blog.get("imported_rewritten") or "").strip():
        body = blog["imported_rewritten"]
    elif _vf:
        body = blog["verified_body"]
    else:
        body = blog.get("body_markdown") or ""
    title = blog.get("title") or "blog"
    # FU114: the exported <title> tag prefers the SEO meta_title (when generated); the H1
    # and the download slug stay seed-based (stable, FU88).
    page_title = (blog.get("meta_title") or "").strip() or title
    desc = ((blog.get("verified_meta_description") or "") if _vf else "") or blog.get("meta_description") or ""
    published = (blog.get("created_at") or "")[:10]
    updated = (blog.get("updated_at") or "")[:10]

    from generators.blog_gen import build_blog_jsonld, _validate_jsonld
    # Canonical URL from a published website platform — populates Article url + mainEntityOfPage
    # (empty before the blog is published anywhere, which is fine).
    page_url = ""
    for p in (blog.get("platforms") or []):
        if p.get("platform") == "website" and (p.get("published_url") or "").strip():
            page_url = p["published_url"].strip()
            break
    _graph = build_blog_jsonld(blog, brand, page_url=page_url)   # FU151 (C): now Article/FAQPage/HowTo/
    jsonld_str = json.dumps(_graph, ensure_ascii=False, indent=2)   # ItemList/Product/BreadcrumbList
    _schema_problems = _validate_jsonld(_graph.get("@graph"))   # FU151 (C): required-field validation
    if _schema_problems:
        print(f"[blog] schema-validation: blog {blog_id} — {'; '.join(_schema_problems)}", flush=True)
    if fmt == "jsonld":
        return Response(jsonld_str, mimetype="application/ld+json",
                        headers=({"X-Schema-Warnings": "; ".join(_schema_problems)} if _schema_problems else {}))

    slug = (re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "blog")[:60]
    # FU131: format=gdoc — the SAME rendered document served as a Word-compatible .doc.
    # Google Drive converts it into a real Google Doc on upload/open (headings, comparison
    # tables and source links survive); Word opens it directly too. Differences from html:
    # no JSON-LD script (schema markup is meaningless inside a document) + Word content type.
    if fmt in ("html", "gdoc"):
        return _render_blog_doc_page(blog, brand, body, page_title, desc, published,
                                     updated, jsonld_str, slug, fmt)

    # FU205 (R1): the Markdown export was the ONE body export that did not scrub at render — the
    # html/gdoc paths have run `scrub_markdown_formatting` since FU201, so a stored body written
    # before the DB-level guards landed rendered clean as HTML and shipped raw as .md. Same call,
    # same result: the two exports now carry identical source. Idempotent on a sanitised body.
    md_out = scrub_markdown_formatting(body)[0]   # visible "Last updated" dateline removed (per request)
    return Response(md_out, mimetype="text/markdown")

@app.route("/api/blogs/<int:blog_id>", methods=["DELETE"])
def api_blog_delete(blog_id):
    db = get_db()
    try:
        n = db.delete_blog(blog_id)
        return jsonify({"deleted": n})
    finally:
        db.close()


# ---------------------------------------------------------------------------
# API: Posts
# ---------------------------------------------------------------------------

@app.route("/api/posts/all")
def api_all_posts():
    db = get_db()
    try:
        posts = db.get_all_posts(
            brand_id=request.args.get("brand_id", type=int),
            subreddit_id=request.args.get("subreddit_id", type=int),
            status=request.args.get("status") or None,
            date=request.args.get("date") or None,
            limit=200,
            live=_parse_live_param(),
        )
        return jsonify(posts)
    finally:
        db.close()

@app.route("/api/subreddits/<int:sid>/posts")
def api_list_posts(sid):
    db = get_db()
    try:
        brand_id = request.args.get("brand_id", type=int)
        include_filler = request.args.get("include_filler", "true") == "true"
        date = request.args.get("date") or None
        posts = db.get_posts_with_details(sid, brand_id=brand_id, include_filler=include_filler, limit=200, date=date)
        return jsonify(posts)
    finally:
        db.close()

@app.route("/api/posts/<int:pid>")
def api_get_post(pid):
    db = get_db()
    try:
        post = db.get_post(pid)
        if not post:
            return jsonify({"error": "Not found"}), 404
        post["reddit_url"] = db.get_url_for_post(pid) or ""
        post["comment_count"] = db.conn.execute(
            "SELECT COUNT(*) FROM comments WHERE post_id = ?", (pid,)
        ).fetchone()[0]
        # Subreddit name for the post-detail modal's r/<sub> ↗ link.
        # `posts.subreddit_id` is the FK; the frontend wants the name.
        try:
            sid = post.get("subreddit_id")
            if sid:
                sr = db.conn.execute(
                    "SELECT name FROM subreddits WHERE id = ?", (sid,)
                ).fetchone()
                post["subreddit_name"] = sr["name"] if sr else None
        except Exception:
            post["subreddit_name"] = None
        brands = db.get_brands_for_post(pid)
        post["brands"] = [{"id": b["id"], "name": b["name"]} for b in brands]
        post["brand_names"] = ", ".join(b["name"] for b in brands) if brands else ""
        return jsonify(post)
    finally:
        db.close()

@app.route("/api/posts/<int:pid>/brand")
def api_get_post_brand(pid):
    """Resolve a single post's brand with the full fallback chain (post_brands
    junction -> posts.brand_id -> the post's first branded comment), INDEPENDENT
    of is_live / list pagination. Powers the Live Subs gen buttons so +HQ on an
    is_live=0 post (e.g. one that already has an HQ cluster) still finds its
    brand instead of toasting 'Post has no brand assigned'."""
    db = get_db()
    try:
        eff = db.get_effective_post_brand(pid)
        return jsonify({"brand_id": (eff or {}).get("id"),
                        "brand_name": (eff or {}).get("name")})
    finally:
        db.close()


@app.route("/api/posts/<int:pid>/regenerate-body", methods=["POST"])
def api_regenerate_post_body(pid):
    """Rewrite a post's BODY for the SAME title (title never changes). Synchronous —
    one Claude call. Grounds the new body in the post's brand(s) + its ai_search_meta
    (anchor/target_query/persona) and the shared ask-once body rules."""
    db, claude, _, post_gen, _ = make_generators()
    try:
        post = db.get_post(pid)
        if not post:
            return jsonify({"error": "Not found"}), 404
        brands = db.get_brands_for_post(pid)
        if not brands and post.get("brand_id"):
            # Reported/older posts often carry the brand on posts.brand_id only
            # (empty post_brands junction) — fall back to it.
            pb = db.get_brand(post["brand_id"])
            if pb:
                brands = [pb]
        if not brands:
            return jsonify({"error": "post has no linked brand to ground the body"}), 400
        # FU286: nothing on the row records brand-mention mode, so read it off the body
        # being replaced — a post generated WITH the brand keeps it after a regenerate.
        # An explicit brand_mention in the request wins (lets the UI flip it either way).
        _bm_req = (request.get_json(silent=True) or {}).get("brand_mention")
        brand_mention = (bool(_bm_req) if _bm_req is not None
                         else body_names_target(post.get("body"), brands))
        body = post_gen.regenerate_body(post, brands, brand_mention=brand_mention)
        if not body:
            return jsonify({"error": "regeneration returned no body"}), 502
        db.update_post_body(pid, body)
        return jsonify({"body": body})
    finally:
        db.close()

@app.route("/api/posts/custom", methods=["POST"])
def api_add_custom_post():
    db = get_db()
    try:
        data = request.json
        sid = data.get("subreddit_id")
        title = data.get("title", "").strip()
        body = data.get("body", "").strip()
        storyline = data.get("storyline", "custom")
        day = data.get("suggested_post_day", 0)
        brand_ids = data.get("brand_ids", [])
        if not sid or not title or not body:
            return jsonify({"error": "subreddit_id, title, and body are required"}), 400
        post_id = db.save_post(
            subreddit_id=sid,
            brand_id=brand_ids[0] if brand_ids else None,
            title=title, body=body, storyline=storyline,
            is_custom=1, status="draft",
            suggested_post_day=day,
            brand_ids=brand_ids if brand_ids else None,
        )
        return jsonify({"ok": True, "post_id": post_id})
    finally:
        db.close()

@app.route("/api/posts/<int:pid>/status", methods=["POST"])
def api_update_post_status(pid):
    db = get_db()
    try:
        data = request.json
        db.update_post_status(pid, data["status"])
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/posts/<int:pid>/publish", methods=["POST"])
def api_publish_post(pid):
    db = get_db()
    try:
        data = request.json
        reddit_url = data.get("reddit_url", "")
        owner_account = data.get("owner_account", "")
        hq_reddit_url = (data.get("hq_reddit_url") or "").strip()
        # If the post is currently in a monthly report, exit report cleanly
        # FIRST — this reverts its reported HQ anchor comment back to
        # 'deployed' so the anchor isn't stranded in 'report' (which would
        # make the report modal wrongly say "no HQ comment will anchor"),
        # and clears report_month/report_added_at. (Normally Deploy isn't
        # offered on a report post, but guard the API path regardless.)
        try:
            _cur = db.conn.execute("SELECT status FROM posts WHERE id = ?", (pid,)).fetchone()
            if _cur and _cur["status"] == "report":
                db.undo_post_report(pid, actor_email=_admin_email())
        except Exception as e:
            print(f"[publish] report-exit guard failed pid={pid}: {e}", flush=True)
        db.update_post_status(pid, "published")
        # Set deployed_at + clear any lingering report/undo breadcrumbs so a
        # live published post never carries stale report_month / prev_status.
        from datetime import datetime as _dt
        db.conn.execute(
            "UPDATE posts SET deployed_at = ?, report_month = NULL, "
            "report_added_at = NULL, prev_status = NULL WHERE id = ?",
            (_dt.now().strftime("%Y-%m-%d %H:%M:%S"), pid)
        )
        db.conn.commit()
        post = db.get_post(pid)
        if reddit_url and post:
            db.link_url_to_post(pid, reddit_url, post["subreddit_id"])
            # Piggy-back the Reddit-side publish timestamp so the
            # client dashboard's "Published Date" reflects when the
            # post actually went live on Reddit, not when the admin
            # clicked Mark Published. Best-effort + cached; the API
            # call already proxies through Cloudflare so it's cheap.
            try:
                _spawn_post_posted_at_fetch(pid, reddit_url)
            except Exception as e:
                print(f"[publish] posted_at fetch spawn failed pid={pid}: {e}", flush=True)
        if owner_account:
            db.set_post_owner(pid, owner_account)
        # Same place can set the HQ anchor comment's link too (deploys the anchor).
        if hq_reddit_url:
            try:
                db.set_hq_anchor_url(pid, hq_reddit_url)
            except Exception as e:
                print(f"[publish] set HQ anchor url failed pid={pid}: {e}", flush=True)
        return jsonify({"ok": True})
    finally:
        db.close()


def _fetch_post_posted_at(reddit_url):
    """Resolve a Reddit post URL to its `created_utc` (ISO string).
    Returns None on any failure — caller treats that as "leave NULL,
    use deployed_at fallback".
    """
    if not reddit_url:
        return None
    from urllib.parse import urlparse
    from bulk_deploy import _utc_seconds_to_iso
    try:
        parsed = urlparse(reddit_url.split("?")[0].rstrip("/"))
        path = parsed.path.rstrip("/") + ".json"
    except Exception:
        return None
    data = _reddit_get_json(path)
    if not data or not isinstance(data, list) or len(data) < 1:
        return None
    children = (data[0] or {}).get("data", {}).get("children", [])
    if not children:
        return None
    cu = (children[0] or {}).get("data", {}).get("created_utc")
    return _utc_seconds_to_iso(cu)


def _spawn_post_posted_at_fetch(pid, reddit_url):
    """Fire-and-forget background fetch + persist of a post's
    Reddit-side `created_utc`. Same pattern as the comment
    auto-stats hook on report — runs after the response is sent.
    """
    def task():
        bg = Database(DB_PATH)
        bg.connect(); bg.initialize()
        try:
            iso = _fetch_post_posted_at(reddit_url)
            if iso:
                bg.set_post_posted_at(pid, iso)
            return {"pid": pid, "posted_at": iso}
        finally:
            try: bg.close()
            except Exception: pass
    try:
        start_task("post-posted-at", task)
    except Exception as e:
        print(f"[posts.posted_at] spawn failed pid={pid}: {e}", flush=True)

@app.route("/api/posts/<int:pid>", methods=["DELETE"])
def api_delete_post(pid):
    db = get_db()
    try:
        db.delete_post(pid)
        return jsonify({"ok": True})
    finally:
        db.close()

# ---------------------------------------------------------------------------
# API: Comments
# ---------------------------------------------------------------------------

@app.route("/api/posts/<int:pid>/comments")
def api_get_comments(pid):
    db = get_db()
    try:
        tree = db.get_comment_tree(pid)
        return jsonify(tree)
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/mark-ours", methods=["POST"])
def api_mark_comment_ours(cid):
    db = get_db()
    try:
        data = request.json
        db.mark_comment_ours(cid, data.get("is_ours", True))
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/comments/save-organic", methods=["POST"])
def api_save_organic_comment():
    """Save an organic Reddit comment (not generated by us) into the DB and mark as ours."""
    db = get_db()
    try:
        data = request.json
        post_id = data.get("post_id")
        if not post_id:
            return jsonify({"error": "post_id required"}), 400

        post = db.get_post(post_id)
        if not post:
            return jsonify({"error": "Post not found"}), 404

        body = data.get("body", "")
        author = data.get("author", "")
        permalink = data.get("permalink", "")
        reddit_comment_url = data.get("reddit_comment_url", "")
        if permalink and not reddit_comment_url:
            reddit_comment_url = f"https://www.reddit.com{permalink}"

        # Save as a deployed comment (it's already live on Reddit)
        comment_id = db.save_comment(
            post_id=post_id,
            brand_id=post.get("brand_id"),
            body=body,
            persona_id=None,
            structure_id=None,
            is_reply=0,
            parent_comment_id=None,
            mentions_brand=0,
            validation_score=None,
            account_id=author,
            status="deployed",
            suggested_post_day=post.get("suggested_post_day", 0),
            suggested_order=0,
            prompt_version=None,
        )

        # Set is_ours, reddit_comment_url, deployed_at
        from datetime import datetime
        db.mark_comment_ours(comment_id, True)
        if reddit_comment_url:
            db.deploy_comment(comment_id, reddit_comment_url, datetime.utcnow().isoformat())

        # Detect brand keyword matches if brand exists
        brand = db.get_brand(post.get("brand_id")) if post.get("brand_id") else None
        if brand:
            import re
            keywords = json.loads(brand.get("keywords", "[]")) if brand.get("keywords") else []
            matched = [kw for kw in keywords if re.search(r'\b' + re.escape(kw) + r'\b', body, re.IGNORECASE)]
            if matched:
                db.update_matched_keywords(comment_id, json.dumps(matched))
            if any(re.search(r'\b' + re.escape(kw) + r'\b', body, re.IGNORECASE) for kw in keywords):
                db.conn.execute("UPDATE comments SET mentions_brand = 1 WHERE id = ?", (comment_id,))
                db.conn.commit()

        return jsonify({"ok": True, "comment_id": comment_id})
    finally:
        db.close()

@app.route("/api/posts/<int:pid>/live-comments")
def api_live_comments(pid):
    """Fetch live Reddit comments for a published post and cross-reference with our DB."""
    db = get_db()
    try:
        post = db.get_post(pid)
        if not post:
            return jsonify({"error": "Post not found"}), 404

        reddit_url = db.get_url_for_post(pid)
        if not reddit_url:
            return jsonify({"error": "No Reddit URL linked to this post"}), 400

        # Fetch live comments from Reddit
        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        claude = ClaudeClient(api_key)
        comment_gen = CommentGenerator(claude, db)
        live_comments, _, _ = comment_gen.fetch_comments(reddit_url, limit=50)

        # Get our DB comments for this post
        our_comments = db.get_comments(pid)

        # Cross-reference: fuzzy match live comments against our DB comments
        for lc in live_comments:
            lc["is_ours"] = False
            lc["our_comment_id"] = None
            live_body = lc["body"].strip().lower()[:200]
            for oc in our_comments:
                our_body = oc["body"].strip().lower()[:200]
                # Check if bodies are similar (first 200 chars match closely)
                if live_body == our_body or (len(live_body) > 50 and live_body[:100] in our_body):
                    lc["is_ours"] = True
                    lc["our_comment_id"] = oc["id"]
                    break

        return jsonify({
            "reddit_url": reddit_url,
            "comments": live_comments,
            "our_comment_count": len(our_comments),
        })
    finally:
        db.close()

@app.route("/api/subreddits/<int:sid>/published-posts")
def api_published_posts(sid):
    db = get_db()
    try:
        return jsonify(db.get_published_posts_with_urls(sid))
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/status", methods=["POST"])
def api_update_comment_status(cid):
    db = get_db()
    try:
        data = request.json
        db.update_comment_status(cid, data["status"])
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/assign", methods=["POST"])
def api_assign_comment(cid):
    db = get_db()
    try:
        data = request.json
        db.assign_comment(cid, data.get("account_id", ""))
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/reassign", methods=["POST"])
def api_reassign_comment(cid):
    """Change account_id on an already-assigned/informed comment without
    resetting status, assigned_at, informed_at, or prev_status."""
    db = get_db()
    try:
        data = request.json or {}
        new_account = (data.get("account_id") or "").strip()
        if not new_account:
            return jsonify({"error": "account_id is required"}), 400
        db.reassign_comment(cid, new_account)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/unassign", methods=["POST"])
def api_unassign_comment(cid):
    db = get_db()
    try:
        db.unassign_comment(cid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/auto-assign", methods=["POST"])
def api_auto_assign():
    from auto_assign import auto_assign_post
    db = get_db()
    try:
        data = request.json
        post_ids = data.get("post_ids") or ([data["post_id"]] if "post_id" in data else [])
        exclude = data.get("exclude_accounts", [])
        if not post_ids:
            return jsonify({"error": "post_id or post_ids required"}), 400
        results = []
        for pid in post_ids:
            result = auto_assign_post(db, pid, exclude_accounts=exclude)
            result["post_id"] = pid
            results.append(result)
        has_error = any(r.get("error") for r in results)
        return jsonify({"ok": not has_error, "results": results})
    finally:
        db.close()

@app.route("/api/auto-assign-posts", methods=["POST"])
def api_auto_assign_posts():
    from auto_assign import auto_assign_posts
    db = get_db()
    try:
        data = request.json
        subreddit_id = data.get("subreddit_id")
        if not subreddit_id:
            return jsonify({"error": "subreddit_id required"}), 400
        exclude = data.get("exclude_accounts", [])
        result = auto_assign_posts(db, subreddit_id, exclude_accounts=exclude)
        return jsonify({"ok": not result.get("error"), **result})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/auto-assign", methods=["POST"])
def api_auto_assign_single_comment(cid):
    from auto_assign import auto_assign_single_comment
    db = get_db()
    try:
        data = request.json or {}
        exclude = data.get("exclude_accounts")
        result = auto_assign_single_comment(db, cid, exclude_accounts=exclude)
        return jsonify(result), 200 if result.get("ok") else 400
    finally:
        db.close()

@app.route("/api/posts/<int:pid>/auto-assign", methods=["POST"])
def api_auto_assign_single_post(pid):
    from auto_assign import auto_assign_single_post
    db = get_db()
    try:
        data = request.json or {}
        exclude = data.get("exclude_accounts")
        result = auto_assign_single_post(db, pid, exclude_accounts=exclude)
        return jsonify(result), 200 if result.get("ok") else 400
    finally:
        db.close()

@app.route("/api/search/comments/<int:cid>/auto-assign", methods=["POST"])
def api_auto_assign_single_search_comment(cid):
    """Auto-assign a single search comment using scoring logic."""
    from auto_assign import auto_assign_single_search_comment
    db = get_db()
    try:
        data = request.json or {}
        exclude = data.get("exclude_accounts", [])
        result = auto_assign_single_search_comment(db, cid, exclude_accounts=exclude)
        return jsonify(result), 200 if result.get("ok") else 400
    finally:
        db.close()


@app.route("/api/search/auto-assign", methods=["POST"])
def api_auto_assign_search_comments():
    """Auto-assign all draft search comments using scoring logic."""
    from auto_assign import auto_assign_search_comments
    db = get_db()
    try:
        data = request.json or {}
        exclude = data.get("exclude_accounts", [])
        result = auto_assign_search_comments(db, exclude_accounts=exclude)
        return jsonify(result), 200 if not result.get("error") else 400
    finally:
        db.close()


@app.route("/api/posts/<int:pid>/unassign-all", methods=["POST"])
def api_unassign_all_for_post(pid):
    db = get_db()
    try:
        db.bulk_unassign_all_for_post(pid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/posts/<int:pid>/unassign-owner", methods=["POST"])
def api_unassign_post_owner(pid):
    db = get_db()
    try:
        db.unassign_post_owner(pid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/subreddits/<int:sid>/unassign-all-posts", methods=["POST"])
def api_unassign_all_posts(sid):
    db = get_db()
    try:
        count = db.bulk_unassign_posts_in_subreddit(sid)
        return jsonify({"ok": True, "unassigned": count})
    finally:
        db.close()

@app.route("/api/subreddits/<int:sid>/unassign-all-comments", methods=["POST"])
def api_unassign_all_comments(sid):
    db = get_db()
    try:
        count = db.bulk_unassign_comments_in_subreddit(sid)
        return jsonify({"ok": True, "unassigned": count})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/body", methods=["PUT"])
def api_update_comment_body(cid):
    db = get_db()
    try:
        data = request.json
        body = data.get("body", "").strip()
        if not body:
            return jsonify({"error": "Body cannot be empty"}), 400
        db.update_comment_body(cid, body)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/comments/<int:cid>/regenerate", methods=["POST"])
def api_regenerate_comment(cid):
    """Re-roll a single comment in place. Synchronous (one Claude call,
    ~10-30s) — caller shows a spinner. Returns the new body so the
    frontend can patch the row without a refetch.

    Body: { ai_crawl?: bool, mention_brand?: bool }
    """
    from generators.comment_gen import CommentGenerator
    from generators.base import ClaudeClient
    data = request.json or {}
    ai_crawl = _ai_crawl_arg(data, True)

    db = get_db()
    try:
        comment = db.get_comment(cid)
        if not comment:
            return jsonify({"error": "Comment not found"}), 404
        post = db.get_post(comment["post_id"])
        if not post:
            return jsonify({"error": "Post not found"}), 404
        # Default mention_brand to whatever the comment already is (preserves
        # the comment's original role in the thread) unless caller overrides.
        mention_brand = bool(data.get("mention_brand",
                                      bool(comment.get("mentions_brand"))))
        brand = None
        if comment.get("brand_id"):
            brand = db.get_brand(comment["brand_id"])
        if not brand:
            # Canonical resolution (post's OWN brand_id, then a single-brand
            # junction) — same chain the report flow + HQ add-replies use.
            # Reported/older comments often have a NULL brand_id with the brand
            # on posts.brand_id, which the junction-only lookup missed -> the
            # "No brand found" error on regenerate.
            resolved = db._resolve_post_brand(cid, "comment")
            if resolved:
                brand = db.get_brand(resolved)
        if not brand:
            brands = db.get_brands_for_post(post["id"])
            brand = brands[0] if brands else None
        if not brand:
            return jsonify({"error": "No brand found for this comment"}), 400
        subreddit = db.get_subreddit(post["subreddit_id"])

        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        cg = CommentGenerator(ClaudeClient(api_key), db)

        # Mock tone — the original comment's tone analysis isn't stored.
        mock_tone = {
            "formality": "casual to semi-formal",
            "humor_style": "occasional dry humor",
            "technical_level": "moderate",
            "common_phrases": [],
            "overall_vibe": "helpful community discussion",
            "sentence_structure": "mix of short and medium",
            "capitalization": "mostly lowercase with normal caps",
            "punctuation_style": "casual, minimal",
            "emotional_tone": "generally supportive",
        }
        mock_stats = {"avg_chars": 300, "avg_words": 60, "median_chars": 250,
                      "min_chars": 50, "max_chars": 600}

        # If this is a reply, pass the parent body via reply_targets so the
        # regenerated comment still engages with the thread.
        reply_targets = None
        if comment.get("parent_comment_id"):
            parent = db.get_comment(comment["parent_comment_id"])
            if parent:
                reply_targets = {0: {
                    "body": parent["body"], "score": 5,
                    "author": parent.get("account_id") or "community_member",
                    "id": "", "permalink": "",
                }}

        result = cg.generate_comments(
            post_title=post["title"],
            post_body=post.get("body", ""),
            subreddit=subreddit["name"] if subreddit else "",
            comments=[],
            brand_name=brand["name"],
            brand_context=brand.get("context", ""),
            num_comments=1,
            tone_analysis=mock_tone,
            comment_stats=mock_stats,
            mention_brand_flags=[mention_brand],
            reply_targets=reply_targets,
            relevance={"best_angle": "regenerate this comment with a fresh take",
                       "natural_fit": 2},
            brand_assignments=[brand if mention_brand else None],
            all_brand_names=[brand["name"]],
            ai_crawl=ai_crawl,
            post_intent=post.get("intent"),
            brand_focus=cg._extract_brand_focus(brand),
        )
        bodies = result.get("generated_comments") or []
        if not bodies:
            return jsonify({"error": "Regeneration returned no body"}), 500
        new_body = bodies[0]
        db.update_comment_body(cid, new_body)
        return jsonify({"ok": True, "body": new_body})
    finally:
        db.close()


@app.route("/api/search/comments/<int:cid>/regenerate", methods=["POST"])
def api_regenerate_search_comment(cid):
    """Re-roll a single search comment in place. Synchronous.

    Body: { ai_crawl?: bool }
    """
    from generators.comment_gen import CommentGenerator
    from generators.base import ClaudeClient
    data = request.json or {}
    # Pre-consolidation parity: default ai_crawl off for Live Search.
    ai_crawl = _ai_crawl_arg(data, False)

    db = get_db()
    try:
        row = db.conn.execute(
            """SELECT sc.*, sp.title as post_title, sp.reddit_url,
                      sp.subreddit as post_subreddit, sp.brand_id as post_brand_id
               FROM search_comments sc
               JOIN search_posts sp ON sc.search_post_id = sp.id
               WHERE sc.id = ?""", (cid,)
        ).fetchone()
        if not row:
            return jsonify({"error": "Search comment not found"}), 404
        comment = dict(row)
        brand_id = comment.get("brand_id") or comment.get("post_brand_id")
        brand = db.get_brand(brand_id) if brand_id else None
        if not brand:
            return jsonify({"error": "No brand found for this comment"}), 400

        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
        cg = CommentGenerator(
            ClaudeClient(api_key), db,
            reddit_base=proxy.rstrip("/") if proxy else None,
        )

        # Re-fetch live Reddit context so the regenerated comment is grounded
        # in the same conversation as the original generation.
        try:
            live_comments, post_body, _archived = cg.fetch_comments(
                comment["reddit_url"], limit=20)
        except Exception:
            live_comments, post_body = [], ""
        comment_stats = cg._compute_comment_stats(live_comments) if live_comments else {
            "avg_chars": 300, "avg_words": 60, "median_chars": 250,
            "min_chars": 50, "max_chars": 600,
        }
        # Best-effort tone — fall back to a casual default if the post has
        # no live comments to analyse.
        try:
            tone_analysis = cg.analyze_tone(
                comment["post_title"], post_body, comment["post_subreddit"],
                live_comments, comment_stats)
        except Exception:
            tone_analysis = None

        result = cg.generate_comments(
            post_title=comment["post_title"],
            post_body=post_body,
            subreddit=comment["post_subreddit"],
            comments=live_comments,
            brand_name=brand["name"],
            brand_context=brand.get("context", ""),
            num_comments=1,
            tone_analysis=tone_analysis,
            comment_stats=comment_stats,
            mention_brand_flags=[True],  # Live Search always brand-mentions
            all_brand_names=[brand["name"]],
            ai_crawl=ai_crawl,
            brand_focus=cg._extract_brand_focus(brand),
        )
        bodies = result.get("generated_comments") or []
        if not bodies:
            return jsonify({"error": "Regeneration returned no body"}), 500
        new_body = bodies[0]
        db.update_search_comment_body(cid, new_body)
        return jsonify({"ok": True, "body": new_body})
    finally:
        db.close()


@app.route("/api/comments/<int:cid>/context")
def api_comment_context(cid):
    """Get comment with its subreddit and brand context for the assignment modal."""
    db = get_db()
    try:
        row = db.conn.execute(
            """SELECT c.id, c.post_id, c.brand_id, p.subreddit_id,
                      s.name as subreddit_name, b.name as brand_name
               FROM comments c
               JOIN posts p ON c.post_id = p.id
               LEFT JOIN subreddits s ON p.subreddit_id = s.id
               LEFT JOIN brands b ON c.brand_id = b.id
               WHERE c.id = ?""", (cid,)
        ).fetchone()
        if not row:
            return jsonify({"error": "Not found"}), 404
        return jsonify(dict(row))
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/deploy", methods=["POST"])
def api_deploy_comment(cid):
    db = get_db()
    try:
        data = request.json
        url = data.get("reddit_comment_url", "")
        db.deploy_comment(
            cid,
            url,
            data.get("deployed_at"),
        )
    finally:
        db.close()
    # Kick off an async fetch to back-patch the real Reddit-posted
    # timestamp (Reddit's created_utc). The deploy already returned;
    # the user doesn't wait on Reddit availability. If the fetch fails
    # we leave posted_at NULL — the backfill button can pick it up later.
    if url:
        threading.Thread(
            target=_async_backpatch_posted_at,
            args=(cid, "comment", url),
            daemon=True,
        ).start()
    return jsonify({"ok": True})


def _async_backpatch_posted_at(comment_id, kind, comment_url):
    """Worker thread: fetch the Reddit comment's created_utc and store
    it on the row. Best-effort; failures are swallowed (a separate
    backfill job picks up missing rows on demand).
    """
    try:
        from bulk_deploy import fetch_reddit_comment_meta
    except Exception:
        return
    try:
        meta = fetch_reddit_comment_meta(comment_url, reddit_get=_reddit_get_json)
        posted_at = meta.get("posted_at")
        if not posted_at:
            return
        db = Database(DB_PATH)
        db.connect()
        try:
            db.update_posted_at(comment_id, kind, posted_at)
        finally:
            db.close()
    except Exception as e:
        print(f"[posted_at backpatch] cid={comment_id} kind={kind}: {e}", flush=True)


def _reddit_get_json(path, timeout=15, max_retries=3):
    """Thin wrapper around `_reddit_get` that decodes JSON. `_reddit_get`
    returns a raw Response object — every existing caller calls `.json()`
    on it. The bulk-deploy / backfill modules want the parsed JSON
    directly, so we centralise the decode here.
    """
    try:
        resp = _reddit_get(path, timeout=timeout, max_retries=max_retries)
    except Exception:
        return None
    if resp is None:
        return None
    try:
        return resp.json()
    except Exception:
        return None


def _resolve_reddit_share_url_proxy(short_url):
    """Module-level Reddit /s/ share-link resolver, proxy-aware.

    Bulk Deploy passes this into `run_bulk_deploy` so /s/ links from
    the sheet get expanded to their canonical /comments/<post_id>/
    <slug>/<comment_id> form before being classified. Without this,
    every /s/ row in the sheet silently dropped to "no_match".
    """
    import requests as _requests
    import re as _re
    if not short_url or "/s/" not in short_url:
        return short_url
    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    s_path = _re.sub(r'^https?://[^/]+', '', short_url)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    # Proxy path first — the Cloudflare proxy exposes /resolve<path>
    # that follows the redirect server-side (faster + avoids residential
    # / cloud egress restrictions).
    if proxy:
        try:
            r = _requests.get(
                f"{proxy.rstrip('/')}/resolve{s_path}", timeout=20,
            )
            resolved = ((r.json() or {}).get("url") or "").split("?")[0].rstrip("/")
            if "/comments/" in resolved:
                return resolved
        except Exception:
            pass
    # Direct HEAD then GET fallback.
    for method in (_requests.head, _requests.get):
        try:
            r = method(short_url, headers=headers,
                       allow_redirects=True, timeout=20)
            resolved = (r.url or "").split("?")[0].rstrip("/")
            if "/comments/" in resolved:
                return resolved
        except Exception:
            continue
    return None

@app.route("/api/comments/<int:cid>/url", methods=["PATCH"])
def api_update_comment_url(cid):
    db = get_db()
    try:
        url = request.json.get("reddit_comment_url", "")
        if not url:
            return jsonify({"error": "URL required"}), 400
        db.update_comment_url(cid, url)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/search/comments/<int:cid>/url", methods=["PATCH"])
def api_update_search_comment_url(cid):
    db = get_db()
    try:
        url = request.json.get("reddit_comment_url", "")
        if not url:
            return jsonify({"error": "URL required"}), 400
        db.update_search_comment_url(cid, url)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/undeploy", methods=["POST"])
def api_undeploy_comment(cid):
    db = get_db()
    try:
        db.undeploy_comment(cid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/inform", methods=["POST"])
def api_inform_comment(cid):
    db = get_db()
    try:
        db.inform_comment(cid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/mark-deleted", methods=["POST"])
def api_mark_comment_deleted(cid):
    db = get_db()
    try:
        db.mark_comment_deleted(cid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/mark-removed", methods=["POST"])
def api_mark_comment_removed(cid):
    db = get_db()
    try:
        db.mark_comment_removed(cid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/unremove", methods=["POST"])
def api_unremove_comment(cid):
    db = get_db()
    try:
        restored = db.unremove_comment(cid)
        return jsonify({"ok": True, "status": restored or "deployed"})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/mark-paid", methods=["POST"])
def api_mark_comment_paid(cid):
    db = get_db()
    try:
        db.mark_comment_paid(cid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/unmark-paid", methods=["POST"])
def api_unmark_comment_paid(cid):
    """Revert a paid comment back to deployed (clears paid_at). Reliable
    even when prev_status was cleared by an earlier flow."""
    db = get_db()
    try:
        restored = db.unmark_comment_paid(cid)
        if not restored:
            return jsonify({"error": "comment is not in paid state"}), 422
        return jsonify({"ok": True, "status": restored})
    finally:
        db.close()

@app.route("/api/comments/<int:cid>/undo", methods=["POST"])
def api_undo_comment(cid):
    db = get_db()
    try:
        prev = db.undo_comment_status(cid)
        if prev is None:
            return jsonify({"error": "No previous status to undo"}), 400
        return jsonify({"ok": True, "new_status": prev})
    finally:
        db.close()

@app.route("/api/posts/<int:pid>/undeploy", methods=["POST"])
def api_undeploy_post(pid):
    db = get_db()
    try:
        db.undeploy_post(pid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/posts/<int:pid>/mark-paid", methods=["POST"])
def api_mark_post_paid(pid):
    db = get_db()
    try:
        db.mark_post_paid(pid)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/posts/<int:pid>/mark-removed", methods=["POST"])
def api_mark_post_removed(pid):
    """Flip a post to status='removed'. Preserves the prior status
    in `prev_status` so the user can Undo. Idempotent — repeated
    calls are no-ops once the row is already removed.
    """
    db = get_db()
    try:
        row = db.conn.execute(
            "SELECT status FROM posts WHERE id = ?", (pid,)
        ).fetchone()
        if not row:
            return jsonify({"error": "not_found"}), 404
        if row["status"] == "removed":
            return jsonify({"ok": True, "noop": True})
        # `prev_status` already exists on the posts table.
        db.conn.execute(
            "UPDATE posts SET status = 'removed', prev_status = ? WHERE id = ?",
            (row["status"], pid)
        )
        db.conn.commit()
        return jsonify({"ok": True, "prev_status": row["status"]})
    finally:
        db.close()


@app.route("/api/posts/<int:pid>/undo-removed", methods=["POST"])
def api_undo_post_removed(pid):
    """Revert a 'removed' post back to its prev_status (default
    'complete' if missing). Lets the admin un-do a misclick.
    """
    db = get_db()
    try:
        row = db.conn.execute(
            "SELECT status, prev_status FROM posts WHERE id = ?", (pid,)
        ).fetchone()
        if not row:
            return jsonify({"error": "not_found"}), 404
        if row["status"] != "removed":
            return jsonify({"error": "not_in_removed_state"}), 422
        restore_to = row["prev_status"] or "complete"
        db.conn.execute(
            "UPDATE posts SET status = ?, prev_status = NULL WHERE id = ?",
            (restore_to, pid)
        )
        db.conn.commit()
        return jsonify({"ok": True, "restored_to": restore_to})
    finally:
        db.close()


@app.route("/api/subreddits/<int:sid>/all-comments")
def api_all_comments(sid):
    db = get_db()
    try:
        status = request.args.get("status")
        mentions_brand = request.args.get("mentions_brand")
        account_id = request.args.get("account_id")
        brand_id = request.args.get("brand_id")
        sort_by = request.args.get("sort_by")
        mb = None
        if mentions_brand == "1":
            mb = True
        elif mentions_brand == "0":
            mb = False
        comments = db.get_filtered_comments(
            sid, status=status or None, mentions_brand=mb,
            account_id=account_id or None,
            brand_id=int(brand_id) if brand_id else None,
            sort_by=sort_by or None
        )
        return jsonify(comments)
    finally:
        db.close()

@app.route("/api/brands/<int:bid>/all-comments")
def api_brand_all_comments(bid):
    """Get all comments (regular + search) for a brand across all subreddits."""
    db = get_db()
    try:
        status = request.args.get("status")
        sort_by = request.args.get("sort_by")
        comments = db.get_all_comments_by_brand(
            bid, status=status or None, sort_by=sort_by or None,
            live=_parse_live_param(),
        )
        return jsonify(comments)
    finally:
        db.close()


@app.route("/api/all-comments")
def api_global_all_comments():
    """Get all comments (regular + search) globally with filters and pagination."""
    db = get_db()
    try:
        status = request.args.get("status") or None
        brand_id = request.args.get("brand_id")
        subreddit_id = request.args.get("subreddit_id")
        account_id = request.args.get("account_id") or None
        sort_by = request.args.get("sort_by") or None
        source = request.args.get("source") or None
        limit = int(request.args.get("limit", 200))
        offset = int(request.args.get("offset", 0))
        date = request.args.get("date") or None
        result = db.get_all_comments_global(
            status=status,
            brand_id=int(brand_id) if brand_id else None,
            subreddit_id=int(subreddit_id) if subreddit_id else None,
            account_id=account_id,
            sort_by=sort_by,
            source=source,
            date=date,
            limit=limit,
            offset=offset,
            live=_parse_live_param(),
        )
        return jsonify(result)
    finally:
        db.close()


def _check_live_batch(deployed, db, log_prefix="CHECK-LIVE", task_id=None, detect_dead=True):
    """Shared live-check logic for a batch of comments.
    Each item must have: id, reddit_comment_url, source ('comment' or 'search_comment').

    `task_id` (optional) — when provided, the function writes
    incremental progress to the `tasks.progress` column after each
    item is processed. The portal's polling loop reads this so the
    'Update status & stats' UI can show 'Processing X of Y…' as
    work progresses instead of hanging on a single 'Refreshing…'.

    Returns dict with checked/live/dead/errors counts and error_details breakdown.
    """
    import time as _time
    import requests as _requests
    checked = 0
    live = 0
    dead = 0
    errors = 0
    error_details = {"forbidden": 0, "rate_limited": 0, "bad_url": 0,
                     "timeout": 0, "non_json": 0, "http_other": 0, "exception": 0}

    restored = 0
    changes = []

    total = len(deployed)

    def _emit_progress():
        """Best-effort progress write. Failure is silent — the live-
        check work itself is more important than the progress UI."""
        if not task_id:
            return
        try:
            db.update_task_progress(task_id, {
                "checked": checked, "total": total,
                "live": live, "dead": dead,
                "restored": restored, "errors": errors,
            })
        except Exception as e:
            print(f"[{log_prefix}] progress update failed: {e}", flush=True)

    # Initial progress so the UI shows '0 of N' immediately.
    _emit_progress()

    def _backfill_posted_at_if_missing(item):
        """If the comment row's posted_at is NULL but we have a Reddit
        URL, fetch metadata once and patch the row before we decide
        between 'replace' and 'removed'. Works for both the Live Subs
        `comments` table and the Live Search `search_comments` table.
        Best-effort: any failure leaves posted_at as-is (the chooser
        then defaults to 'removed', which is the safe fallback).
        """
        url = (item.get("reddit_comment_url") or "").strip()
        src = item.get("source", "comment")
        if not url or src not in ("comment", "search_comment"):
            return
        table = "comments" if src == "comment" else "search_comments"
        try:
            row = db.conn.execute(
                f"SELECT posted_at FROM {table} WHERE id = ?",
                (item["id"],)
            ).fetchone()
            if row and row["posted_at"]:
                return
        except Exception:
            pass
        try:
            # FU75: RSS-first. The comment .json API is broadly 403'd on cloud IPs (FU69/70), so the old
            # JSON-only fetch left posted_at NULL → the 14-day chooser defaulted to 'removed'.
            # _fetch_comment_posted_at reads the permalink RSS <published>/<updated> (JSON only as a
            # last-ditch), so posted_at is actually filled → correct Replace-vs-Removed.
            posted_at, _reason = _fetch_comment_posted_at(url)
            if posted_at:
                db.update_posted_at(item["id"], src, posted_at)
        except Exception as e:
            print(f"[{log_prefix}] posted_at backfill failed for "
                  f"#{item['id']} ({src}): {e}", flush=True)

    def _mark_dead(item, posted_at_hint=None):
        # FU136: stats-only runs (the post-report auto-stats fetch) may NEVER dead-mark —
        # the operator just deployed/reported these while looking at them live, and fresh
        # comments lag out of Reddit's feeds. Restores/stat updates still run.
        if not detect_dead:
            print(f"[{log_prefix}] detect_dead OFF — #{item['id']} left unchanged (stats-only run)",
                  flush=True)
            return False
        """Flip a comment to 'removed' or 'replace' via the 14-day
        chooser. `posted_at_hint` is the Reddit-side publish timestamp
        ("YYYY-MM-DD HH:MM:SS" UTC) extracted from the JSON we already
        fetched at the detection site — passing it through here avoids
        a second Reddit round trip that can fail under rate-limit and
        prevents the chooser from defaulting to 'removed' just because
        we never persisted posted_at.
        """
        src = item.get("source", "comment")
        prev = item.get("status", "")
        print(f"[{log_prefix}] _mark_dead #{item['id']} ({src}) prev_status={prev} hint={posted_at_hint!r}", flush=True)
        new_status = "removed"
        if src == "comment":
            # Reported comments that vanish on Reddit should land in
            # 'removed' or 'replace' (with report_month preserved) so
            # the client dashboard still shows them — just under the
            # "Removed" / "Replace" chip instead of "Live". The chooser
            # inside mark_comment_removed_or_replace decides which
            # based on the 14-day window.
            if prev == "report":
                if not posted_at_hint:
                    _backfill_posted_at_if_missing(item)
                chosen = db.mark_comment_removed_or_replace(
                    item["id"], posted_at_hint=posted_at_hint)
                new_status = chosen or "removed"
            else:
                # Non-reported deployed/paid/etc. comments: same rule
                # — auto-detected removal within 14 days → 'replace'.
                if (item.get("reddit_comment_url") or "").strip():
                    if not posted_at_hint:
                        _backfill_posted_at_if_missing(item)
                    chosen = db.mark_comment_removed_or_replace(
                        item["id"], posted_at_hint=posted_at_hint)
                    new_status = chosen or "removed"
                else:
                    # No Reddit URL — legacy mark_comment_deleted
                    # semantic for truly-local cleanup of never-
                    # deployed rows.
                    db.mark_comment_deleted(item["id"])
                    new_status = "deleted"
        else:
            # search_comment: same 14-day 'replace' rule.
            if (item.get("reddit_comment_url") or "").strip():
                if not posted_at_hint:
                    _backfill_posted_at_if_missing(item)
                chosen = db.mark_search_comment_removed_or_replace(
                    item["id"], posted_at_hint=posted_at_hint)
                new_status = chosen or "removed"
            else:
                db.mark_search_comment_removed(item["id"])
                new_status = "removed"
        # FU74: a REPLACED comment found dead but PAST its 14-day window is left
        # UNCHANGED by mark_*_removed_or_replace (returns 'replaced'). That is a
        # genuine no-op — don't log a phantom "marked_dead" event, don't record a
        # change, and signal the caller (return False) so it isn't counted as newly
        # dead. Any real transition (→ removed / replace / deleted) logs as before.
        if new_status == prev:
            print(f"[{log_prefix}] #{item['id']} ({src}) {prev} past 14d — left unchanged", flush=True)
            return False
        db.log_live_check(item["id"], src, item.get("reddit_comment_url", ""),
                          "marked_dead", prev, new_status,
                          item.get("account_id"), item.get("subreddit"), item.get("brand_name"))
        changes.append({"id": item["id"], "source": src, "url": item.get("reddit_comment_url", ""),
                        "action": "marked_dead", "prev_status": prev, "new_status": new_status})
        return True

    def _mark_live(item, allow_restore=True):
        nonlocal restored
        src = item.get("source", "comment")
        cur_status = item.get("status", "")
        # If comment was removed/replace/deleted but is actually live → restore to deployed.
        # 'replace' is the recent-removal sub-state — if Reddit now
        # shows the comment alive (e.g. mod approved, OP undeleted),
        # treat it identically to a restored 'removed' row.
        if cur_status in ("removed", "replace", "deleted"):
            # FU145 (FU43/FU126 rule) — a stale ARCHIVE "live" is NOT positive confirmation of
            # CURRENT liveness: Arctic's re-crawl lags ~1.5d, so a just-removed comment still
            # reads live until re-crawled, and Arctic is now the ONLY live source (all real-time
            # doors walled; PullPush is staler still). So an archive-live verdict must NOT
            # resurrect a dead row — that mass-resurrection was the "marks everything live" bug.
            # Keep the row in its dead state; the manual FU72 Undo handles a genuine re-approval.
            if not allow_restore:
                print(f"[{log_prefix}] #{item['id']} ({src}) archive-live is not positive "
                      f"confirmation — leaving {cur_status} (not resurrected)", flush=True)
                return
            # FU43: restore to a LIVE status that PRESERVES report membership — 'report' for a reported
            # deliverable (so it does not fall out of the monthly report), else 'deployed'. The DB decides
            # from report_month/report_added_at and returns the chosen status.
            if src == "comment":
                new_status = db.restore_comment_live(item["id"])
            else:
                new_status = db.restore_search_comment_live(item["id"])
            restored += 1
            db.log_live_check(item["id"], src, item.get("reddit_comment_url", ""),
                              "restored", cur_status, new_status,
                              item.get("account_id"), item.get("subreddit"), item.get("brand_name"))
            changes.append({"id": item["id"], "source": src, "url": item.get("reddit_comment_url", ""),
                            "action": "restored", "prev_status": cur_status, "new_status": new_status})
            print(f"[{log_prefix}] #{item['id']} ({src}) RESTORED to {new_status} (was {cur_status})", flush=True)
        else:
            if src == "comment":
                db.set_comment_live_check(item["id"])
            else:
                db.set_search_comment_live_check(item["id"])

    # FU144 — populated by the Arctic prefetch just before the per-item loop; the closures
    # below read them at call time.
    _arctic_cmap, _arctic_pmap = {}, {}
    _arc = {"ok": False}
    _oauth_cmap = {}          # FU148: current-state /api/info map (cid → data), the PRIMARY signal
    _oauth = {"ok": False}

    def _resolve_live_or_orphaned(item, clean_url, via, allow_restore=True, _pmap="__keep__"):
        """HQ ('comment' source) ONLY: a comment can be 'live' on its own permalink
        yet sit under a REMOVED post (mod-removed posts keep their comment tree, so
        the comment shell survives) — confirm the parent post before accepting a
        'live' verdict. FU99 (user decision): Live Search MENTIONS ('search_comment')
        are judged on the COMMENT's own liveness ONLY — no parent-post consideration.
        FU144: the parent check reads the Arctic post map first (RSS is login-walled)."""
        nonlocal live, dead
        src = item.get("source", "comment")
        parent = _parse_comment_url(clean_url)[0] if src == "comment" else None
        parent_removed = False
        if src == "comment" and parent:
            # FU146: a /s/-resolved parent post isn't in the prefetch map — live-fetch it. The
            # caller passes _pmap=None (explicit) to force that; "__keep__" (default) = prefetch map.
            _pm = _arctic_pmap if _pmap == "__keep__" else _pmap
            pav = _post_liveness_via_arctic(parent, prefetched=_pm) if _arc["ok"] else None
            # FU288: ANY verdict other than archive-live now needs a LIVE source to confirm before
            # it can orphan a comment. FU145 already refuses to RESURRECT a dead row on a stale
            # archive-LIVE verdict; the identical staleness forbids KILLING a live comment on a
            # stale archive-REMOVED one — and `removed_by_category` is most often Reddit's spam
            # filter catching a post that a mod cleared minutes later, which the archive never
            # re-crawls. Unconfirmed leaves the comment alone; `_post_liveness_via_rss` returns
            # 'removed' only when it is genuinely confirmed, and None on any wall.
            if pav != "live":
                parent_removed = (_post_liveness_via_rss(parent) == "removed")
                if pav == "removed" and not parent_removed:
                    print(f"[{log_prefix}] #{item['id']} parent {parent} is archive-removed but a live "
                          f"check does not confirm it — NOT orphaning the comment", flush=True)
        if parent_removed:
            print(f"[{log_prefix}] #{item['id']} ({src}) REMOVED (parent post gone; comment was {via}-live)", flush=True)
            if _mark_dead(item): dead += 1
        else:
            print(f"[{log_prefix}] #{item['id']} ({src}) LIVE ({via})", flush=True)
            _mark_live(item, allow_restore=allow_restore); live += 1

    # =====================================================================
    # Bulk pre-pass for Live Subs comments. Many HQ threads have 4-8
    # comments under a single post; the per-item loop below would issue
    # one Reddit fetch per comment (= 4-8x more network + 3s pacing
    # between each = minutes for a moderate batch). The post's
    # /comments/<id>.json endpoint already returns the entire comment
    # tree in one response, so we can mark every Live Subs comment under
    # a given post from a single fetch.
    #
    # Items handled in this pre-pass are added to `handled_ids` and
    # skipped in the per-item loop below. Search comments (which have
    # no parent post container in this app's data model) and /s/ short
    # URLs (which need resolving before classification) stay on the
    # per-item path.
    # =====================================================================
    handled_ids = set()
    import re as _re_grp
    from urllib.parse import urlparse as _urlparse_grp

    # (_parse_comment_url + _post_feed_present_comment_ids are module-level helpers now —
    #  shared with the report live-gate's bulk pre-pass.)

    # Group Live Subs items by parent post URL.
    post_groups = {}  # post_url → [(item, comment_id)]
    for item in deployed:
        if item.get("source", "comment") != "comment":
            continue
        raw_url = (item.get("reddit_comment_url") or "").strip()
        if not raw_url:
            continue
        post_url, comment_id = _parse_comment_url(raw_url)
        if not post_url or not comment_id:
            continue
        post_groups.setdefault(post_url, []).append((item, comment_id))

    # Only bother with the bulk path when grouping actually saves
    # fetches (≥2 items share a post). Singletons still go through
    # the per-item loop — same network cost, simpler code path.
    def _walk_comment_tree(node, out):
        if isinstance(node, dict):
            kind = node.get("kind")
            if kind == "Listing":
                for child in (node.get("data") or {}).get("children", []) or []:
                    _walk_comment_tree(child, out)
            elif kind == "t1":
                d = node.get("data") or {}
                cid = (d.get("id") or "").lower()
                if cid:
                    out[cid] = d
                replies = d.get("replies")
                if isinstance(replies, dict):
                    _walk_comment_tree(replies, out)
        elif isinstance(node, list):
            for el in node:
                _walk_comment_tree(el, out)

    for post_url, group in post_groups.items():
        if len(group) < 2:
            continue  # singleton — per-item path handles it
        # Bulk pre-pass via the POST-LEVEL comment RSS (shared helper). One fetch returns up
        # to ~100 comments under the post AND the post's own removal state; any comment NOT
        # found is left UNHANDLED so the per-item permalink check decides (distinguishes
        # 'beyond the cap' from 'removed').
        present_ids, post_removed = _post_feed_scan(post_url)
        if post_removed:
            # The PARENT POST is removed/deleted — every comment under it is dead
            # (not surfaced in the sub), even though comment shells linger live.
            print(f"[{log_prefix}] post removed → marking {len(group)} comment(s) dead: {post_url}", flush=True)
            for item, _cid in group:
                checked += 1
                if _mark_dead(item):
                    dead += 1
                handled_ids.add((item.get("source", "comment"), item["id"]))
                _emit_progress()
            _time.sleep(0.5)
            continue
        if present_ids is None:
            # Couldn't read the post feed — leave the whole group to the
            # per-item loop (which RSS-checks each comment individually).
            continue

        # Mark each comment present in the feed as LIVE. Absent ones
        # are left unhandled (per-item permalink RSS will decide
        # live/removed definitively).
        for item, comment_id in group:
            if comment_id in present_ids:
                checked += 1
                _mark_live(item)
                live += 1
                handled_ids.add((item.get("source", "comment"), item["id"]))
                _emit_progress()
            # else: not in top-100 feed — could be removed OR just
            # nested/low-ranked. Leave for the per-item permalink check.

        _time.sleep(0.5)

    # =====================================================================
    # FU148 — OAuth /api/info PREFETCH (the PRIMARY, current-state signal): batch every
    # unhandled comment id (non-/s/ — /s/ links resolve per-item then live-fetch) into
    # 100-id calls. This reflects the comment's CURRENT removal state (unlike Arctic's
    # one-time snapshot), so it catches late removals AND can restore wrongly-removed rows.
    # =====================================================================
    _oa_cids = []
    for _it in deployed:
        if (_it.get("source", "comment"), _it["id"]) in handled_ids:
            continue
        _u = (_it.get("reddit_comment_url") or "").strip().split("?")[0].rstrip("/")
        if not _u or "/s/" in _u:
            continue
        _pu, _cid0 = _parse_comment_url(_u)
        if _cid0:
            _oa_cids.append(_cid0)
    if _reddit_oauth_enabled() and _oa_cids:
        _om = _reddit_info_batch(sorted({c for c in _oa_cids if c}))
        if _om is not None:
            _oauth_cmap.update(_om)
            _oauth["ok"] = True
    print(f"[{log_prefix}] oauth prefetch: {len(_oauth_cmap)} current-state record(s) "
          f"(ok={_oauth['ok']})", flush=True)

    # =====================================================================
    # FU144 — Arctic prefetch (FALLBACK): batch the archive lookups for every unhandled item's
    # comment id + post id (and each HQ comment's PARENT post id, for the orphan gate)
    # into a handful of by-id calls, so the per-item loop reads a local map instead of
    # hammering Reddit's (now fully login-walled) endpoints one URL at a time.
    # =====================================================================
    _arc_cids, _arc_pids = [], []
    for _it in deployed:
        if (_it.get("source", "comment"), _it["id"]) in handled_ids:
            continue
        _u = (_it.get("reddit_comment_url") or "").strip().split("?")[0].rstrip("/")
        if not _u or "/s/" in _u:
            continue
        _pu, _cid0 = _parse_comment_url(_u)
        if _cid0:
            _arc_cids.append(_cid0)
            if _it.get("source", "comment") == "comment" and _pu:
                _arc_pids.append(_post_id_from_url(_pu))
        else:
            _pid0 = _post_id_from_url(_u)
            if _pid0:
                _arc_pids.append(_pid0)
    _arc["ok"] = True
    for _kind, _idlist, _target in (("comments", _arc_cids, _arctic_cmap),
                                    ("posts", _arc_pids, _arctic_pmap)):
        _idlist = sorted({i for i in _idlist if i})
        for _i in range(0, len(_idlist), 75):
            _m = _arctic_ids_fetch(_kind, _idlist[_i:_i + 75])
            if _m is None:
                _arc["ok"] = False
                break
            _target.update(_m)
        if not _arc["ok"]:
            break
    print(f"[{log_prefix}] arctic prefetch: {len(_arctic_cmap)} comment + "
          f"{len(_arctic_pmap)} post record(s) (ok={_arc['ok']})", flush=True)

    # =====================================================================
    # Per-item loop: handles search_comments, /s/ short URLs, singleton
    # Live Subs items, and any items whose bulk fetch failed. Sleep
    # between iterations stays at 3s for safety because individual
    # comment URLs are more likely to trip Reddit's anti-bot defenses.
    # =====================================================================
    for item in deployed:
        if (item.get("source", "comment"), item["id"]) in handled_ids:
            continue
        checked += 1
        raw_url = item["reddit_comment_url"]
        src = item.get("source", "comment")
        # FU146: /s/ share-links are SKIPPED in the Arctic prefetch (their comment id isn't in
        # the URL until resolved), so their resolved cid is NOT in _arctic_cmap/_arctic_pmap.
        # Consulting the prefetch map for them returns a false 'absent' → the item falls through
        # the (walled) legacy chain and is left unchanged — so removed /s/ comments stayed
        # live-looking ("marking all as live"). For these, force a LIVE Arctic fetch below.
        _was_slink = "/s/" in (raw_url or "")
        _arc_cmap_use = None if _was_slink else _arctic_cmap
        _arc_pmap_use = None if _was_slink else _arctic_pmap
        _oauth_cmap_use = None if _was_slink else _oauth_cmap   # FU148: /s/ → per-item live fetch
        if not raw_url:
            # A comment without a Reddit URL can't have been posted —
            # treat it as not-live so the dashboard's derived_status
            # rule flips its parent HQ Mention to 'removed'. Without
            # this the row would silently stay in 'report' (= live)
            # forever even though there's no actual mention on Reddit.
            print(f"[{log_prefix}] #{item['id']} ({src}): no URL — marking removed", flush=True)
            if _mark_dead(item):
                dead += 1
            _emit_progress()
            continue

        # Clean URL: strip query params, trailing slash
        clean_url = raw_url.strip().split("?")[0].rstrip("/")

        # Resolve Reddit share/short URLs (/s/ links) via Cloudflare proxy
        if "/s/" in clean_url:
            import re as _re2
            try:
                # Extract path from URL, route through proxy's /resolve/ endpoint
                s_path = _re2.sub(r'^https?://[^/]+', '', clean_url)  # e.g. /r/sub/s/xxxx
                proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
                if proxy:
                    resolve_url = f"{proxy.rstrip('/')}/resolve{s_path}"
                    print(f"[{log_prefix}] #{item['id']} ({src}) resolving short URL via proxy...", flush=True)
                    r = _requests.get(resolve_url, timeout=15)
                    resolved = r.json().get("url", "").split("?")[0].rstrip("/")
                else:
                    # No proxy — try direct (works from residential IPs)
                    print(f"[{log_prefix}] #{item['id']} ({src}) resolving short URL direct...", flush=True)
                    r = _requests.head(clean_url, headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                    }, allow_redirects=True, timeout=15)
                    resolved = r.url.split("?")[0].rstrip("/")

                if "/comments/" in resolved:
                    clean_url = resolved
                    print(f"[{log_prefix}] #{item['id']} ({src}) resolved to {clean_url}", flush=True)
                else:
                    print(f"[{log_prefix}] #{item['id']} ({src}) short URL resolved to non-comment: {resolved}", flush=True)
                    changes.append({"id": item["id"], "source": src, "url": raw_url,
                                    "action": "skipped", "prev_status": item.get("status", ""), "new_status": ""})
                    errors += 1
                    error_details["bad_url"] += 1
                    _time.sleep(3)
                    continue
            except Exception as e:
                print(f"[{log_prefix}] #{item['id']} ({src}) failed to resolve short URL: {e}", flush=True)
                changes.append({"id": item["id"], "source": src, "url": raw_url,
                                "action": "skipped", "prev_status": item.get("status", ""), "new_status": ""})
                errors += 1
                error_details["bad_url"] += 1
                _time.sleep(3)
                continue

        if "/comment/" not in clean_url and "/comments/" not in clean_url:
            print(f"[{log_prefix}] Skipping #{item['id']} ({src}): not a comment URL: {clean_url}", flush=True)
            errors += 1
            error_details["bad_url"] += 1
            continue

        # POST url (no comment id) — e.g. HQ deliverables that are submissions,
        # not comments. The comment-RSS logic can't classify these, so route
        # them to the post-liveness check (which reads the post's own t3_ entry
        # for a [removed]/[deleted] shell). A removed POST keeps its comment
        # tree, so this must NOT fall through to the comment path.
        _post_url_only, _cmt_id = _parse_comment_url(clean_url)
        if not _cmt_id:
            # FU144: the archive first — IP-independent and already prefetched.
            _apv = _post_liveness_via_arctic(clean_url, prefetched=_arc_pmap_use) if _arc["ok"] else None
            if _apv == "live":
                print(f"[{log_prefix}] #{item['id']} ({src}) LIVE (post via Arctic archive)", flush=True)
                _mark_live(item, allow_restore=False); live += 1   # FU145: archive-live can't resurrect
                handled_ids.add((item.get("source", "comment"), item["id"]))
                _emit_progress()
                continue
            if _apv == "removed":
                print(f"[{log_prefix}] #{item['id']} ({src}) REMOVED (post via Arctic archive — "
                      f"removal captured)", flush=True)
                if _mark_dead(item): dead += 1
                handled_ids.add((item.get("source", "comment"), item["id"]))
                _emit_progress()
                continue
            post_verdict = _post_liveness_via_rss(clean_url)
            if post_verdict == "live":
                print(f"[{log_prefix}] #{item['id']} ({src}) LIVE (post RSS)", flush=True)
                _mark_live(item); live += 1
            elif post_verdict == "removed":
                print(f"[{log_prefix}] #{item['id']} ({src}) REMOVED (post RSS — t3_ shell/absent)", flush=True)
                if _mark_dead(item): dead += 1
            else:
                print(f"[{log_prefix}] #{item['id']} ({src}) post liveness inconclusive", flush=True)
                errors += 1
                error_details["http_other"] += 1
            handled_ids.add((item.get("source", "comment"), item["id"]))
            _emit_progress()
            _time.sleep(1)
            continue

        # FU148 — PRIMARY: OAuth /api/info = the comment's CURRENT state (catches late removals
        # Arctic can't, and a 'live' is positive CURRENT confirmation so it may RESTORE a
        # wrongly-removed row). Authoritative when it yields a verdict; 'absent'/None → fall
        # through to Arctic.
        if _oauth["ok"] or _was_slink:
            _ov = _comment_current_via_oauth(clean_url, prefetched=_oauth_cmap_use)
            if _ov == "removed":
                print(f"[{log_prefix}] #{item['id']} ({src}) REMOVED (OAuth /api/info — current "
                      f"state)", flush=True)
                if _mark_dead(item):
                    dead += 1
                handled_ids.add((item.get("source", "comment"), item["id"]))
                _emit_progress()
                continue
            if _ov == "live":
                _resolve_live_or_orphaned(item, clean_url, "OAuth /api/info", allow_restore=True)
                handled_ids.add((item.get("source", "comment"), item["id"]))
                _emit_progress()
                continue

        # FU144 — Arctic archive fallback for a captured removal: free (batch-prefetched, zero
        # Reddit calls) and definitive, so an EARLY removal is caught even if OAuth is off/absent.
        # (Arctic 'live' is NOT trusted here — a removal AFTER Arctic's one-time ~1.5-day snapshot
        # is invisible to it; only OAuth above can confirm current liveness.)
        _acv = None
        if _arc["ok"]:
            _acv = _comment_liveness_via_arctic(clean_url, prefetched=_arc_cmap_use)
            if _acv == "removed":
                print(f"[{log_prefix}] #{item['id']} ({src}) REMOVED (Arctic archive — "
                      f"[removed]/[deleted] captured)", flush=True)
                if _mark_dead(item):
                    dead += 1
                handled_ids.add((item.get("source", "comment"), item["id"]))
                _emit_progress()
                continue

        # FU147 — PRIMARY current-state signal when a session cookie is configured: the
        # cookie-authed old.reddit HTML page reflects the comment's CURRENT state, so it catches
        # removals that happened long after posting (which Arctic cannot). A 'live' here is
        # POSITIVE current confirmation → it may restore a wrongly-removed row; a 'removed' is
        # the current shell. 'absent'/None (fetch failed / cookie expired) → fall through.
        if _reddit_cookie_configured():
            _hv = _comment_liveness_via_old_html(clean_url)
            if _hv == "removed":
                print(f"[{log_prefix}] #{item['id']} ({src}) REMOVED (old.reddit HTML, "
                      f"cookie — current state)", flush=True)
                if _mark_dead(item):
                    dead += 1
                handled_ids.add((item.get("source", "comment"), item["id"]))
                _emit_progress()
                _time.sleep(1)
                continue
            if _hv == "live":
                _resolve_live_or_orphaned(item, clean_url, "old.reddit HTML (cookie)",
                                          allow_restore=True)
                handled_ids.add((item.get("source", "comment"), item["id"]))
                _emit_progress()
                _time.sleep(1)
                continue

        # Arctic 'live' as the FALLBACK when the cookie leg is off/inconclusive (best available,
        # but never restores a dead row — it can't see a post-snapshot removal).
        if _acv == "live":
            _resolve_live_or_orphaned(item, clean_url, "Arctic archive", allow_restore=False,
                                      _pmap=_arc_pmap_use)
            handled_ids.add((item.get("source", "comment"), item["id"]))
            _emit_progress()
            continue

        # LEGACY chain (all of Reddit's anonymous doors are login-walled as of FU144 —
        # these fall through fast and leave the item unchanged unless one confirms):
        # comment-permalink RSS → old.reddit HTML (cooldown-gated) → PullPush → JSON.
        rss_verdict = _comment_liveness_via_rss(clean_url)
        if rss_verdict == "live":
            # Live on its own permalink — but confirm the parent post isn't removed
            # (a comment under a removed post is dead even though its shell lingers).
            _resolve_live_or_orphaned(item, clean_url, "comment RSS")
            handled_ids.add((item.get("source", "comment"), item["id"]))
            _emit_progress()
            _time.sleep(1)
            continue
        elif rss_verdict == "removed":
            # STRONG: the comment's own entry is a [removed]/[deleted] shell.
            print(f"[{log_prefix}] #{item['id']} ({src}) REMOVED (comment RSS — [removed]/[deleted] shell)", flush=True)
            if _mark_dead(item):
                dead += 1
            handled_ids.add((item.get("source", "comment"), item["id"]))
            _emit_progress()
            _time.sleep(1)
            continue
        elif rss_verdict == "absent":
            # FU136 (supersedes FU75 Option A — user rule: NO status change without POSITIVE
            # confirmation): 'absent' is a WEAK signal after all — a freshly-posted comment can
            # lag out of its own permalink feed for a while, and Reddit's wall degrades feeds.
            # Confirm via the residential old.reddit HTML page: a rendered [removed]/[deleted]
            # body flips it dead, a rendered live block restores/keeps it live, and anything
            # unverifiable leaves the status UNCHANGED.
            html_v = _comment_liveness_via_old_html(clean_url)
            if html_v == "removed":
                print(f"[{log_prefix}] #{item['id']} ({src}) REMOVED (absent from feed + "
                      f"old.reddit HTML shows [removed]/[deleted])", flush=True)
                if _mark_dead(item):
                    dead += 1
            elif html_v == "live":
                _resolve_live_or_orphaned(item, clean_url, "old.reddit HTML (feed lagged)")
            else:
                print(f"[{log_prefix}] #{item['id']} ({src}) absent from feed but UNVERIFIED "
                      f"via old.reddit HTML — left unchanged", flush=True)
            handled_ids.add((item.get("source", "comment"), item["id"]))
            _emit_progress()
            _time.sleep(1)
            continue
        # RSS inconclusive (couldn't fetch / empty-or-broken feed) → PullPush archive fallback BEFORE the
        # best-effort JSON path, so a live comment isn't left unverified by a flaky proxy.
        pp_verdict = _comment_liveness_via_pullpush(clean_url)
        if pp_verdict == "live":
            _resolve_live_or_orphaned(item, clean_url, "PullPush archive — RSS unreachable",
                                      allow_restore=False)   # FU145: stale archive, can't resurrect
            handled_ids.add((item.get("source", "comment"), item["id"]))
            _emit_progress()
            _time.sleep(1)
            continue
        elif pp_verdict == "removed":
            print(f"[{log_prefix}] #{item['id']} ({src}) REMOVED (PullPush archive body [removed]/[deleted])", flush=True)
            if _mark_dead(item):
                dead += 1
            handled_ids.add((item.get("source", "comment"), item["id"]))
            _emit_progress()
            _time.sleep(1)
            continue
        # else: PullPush also inconclusive → fall through to JSON (then leave unchanged).

        # Extract path from URL (strip domain) and append .json
        import re as _re
        path = _re.sub(r'^https?://(?:www\.|old\.|new\.|np\.|m\.)?reddit\.com', '', clean_url)
        if not path.startswith('/'):
            print(f"[{log_prefix}] Skipping #{item['id']} ({src}): bad path: {clean_url}", flush=True)
            errors += 1
            error_details["bad_url"] += 1
            continue
        json_path = path + ".json"

        try:
            # Use _reddit_get which routes through Cloudflare proxy (avoids
            # Railway cloud IP being 403'd by Reddit directly)
            resp = _reddit_get(json_path, timeout=15)

            if resp.status_code == 404:
                print(f"[{log_prefix}] #{item['id']} ({src}) 404 — removed", flush=True)
                if _mark_dead(item):
                    dead += 1
                _time.sleep(3)
                continue
            # FU75: the comment .json API is broadly 403'd on cloud IPs (and RSS/PullPush already had
            # their say). Treat 403/429/other-non-200/non-JSON as the EXPECTED "JSON unavailable" case:
            # leave the item UNCHANGED and do NOT count it as an error, so the run's error total reflects
            # real problems, not the dead JSON API. (Genuine timeouts/exceptions below stay counted.)
            if resp.status_code == 403:
                print(f"[{log_prefix}] #{item['id']} ({src}) 403 on JSON (expected on cloud IP) — leaving unchanged", flush=True)
                _time.sleep(1)
                continue
            if resp.status_code == 429:
                print(f"[{log_prefix}] #{item['id']} ({src}) 429 on JSON — leaving unchanged", flush=True)
                _time.sleep(5)
                continue
            if resp.status_code != 200:
                print(f"[{log_prefix}] #{item['id']} ({src}) HTTP {resp.status_code} on JSON — leaving unchanged", flush=True)
                _time.sleep(2)
                continue

            # Parse JSON — a 200 that isn't JSON (challenge/HTML) is the same JSON-unavailable case.
            try:
                data = resp.json()
            except (ValueError, Exception):
                ct = resp.headers.get("Content-Type", "")
                print(f"[{log_prefix}] #{item['id']} ({src}) non-JSON on JSON path ({ct}) — leaving unchanged", flush=True)
                _time.sleep(2)
                continue

            # Reddit returns [post_data, comment_data]
            if not isinstance(data, list) or len(data) < 2:
                print(f"[{log_prefix}] #{item['id']} ({src}) unexpected JSON structure — leaving unchanged", flush=True)
                _time.sleep(2)
                continue

            children = data[1].get("data", {}).get("children", [])
            if not children:
                print(f"[{log_prefix}] #{item['id']} ({src}) empty children — removed", flush=True)
                if _mark_dead(item):
                    dead += 1
                _time.sleep(3)
                continue

            comment = children[0].get("data", {})
            body = comment.get("body", "")
            author = comment.get("author", "")
            removed_flag = comment.get("removed", False)
            collapsed_reason = comment.get("collapsed_reason_code", "")
            # Reddit-side publish timestamp from the JSON we just
            # fetched. Pass to _mark_dead so the 14-day chooser has
            # something to compare even when our DB column is NULL —
            # no second Reddit round trip needed.
            from bulk_deploy import _utc_seconds_to_iso as _utc_iso_per
            posted_hint_per_item = _utc_iso_per(comment.get("created_utc")) or None

            body_stripped = body.strip().lower()
            is_removed = (
                body_stripped in ("[deleted]", "[removed]") or
                "removed by reddit" in body_stripped or
                "removed by moderator" in body_stripped or
                removed_flag is True or
                author in ("[deleted]", "[removed]")
            )
            if is_removed:
                print(f"[{log_prefix}] #{item['id']} ({src}) DEAD body={body[:60]!r} author={author} removed={removed_flag}", flush=True)
                if _mark_dead(item, posted_at_hint=posted_hint_per_item):
                    dead += 1
            elif not body.strip() and not author:
                print(f"[{log_prefix}] #{item['id']} ({src}) DEAD empty body+author", flush=True)
                if _mark_dead(item, posted_at_hint=posted_hint_per_item):
                    dead += 1
            else:
                print(f"[{log_prefix}] #{item['id']} ({src}) LIVE author={author} body={body[:40]!r}", flush=True)
                _mark_live(item)
                live += 1
                # Piggy-back engagement stats: we already have the
                # parsed JSON. Cheap to persist so the portal
                # dashboard / CSV can render them without a separate
                # Reddit fetch. NULL-safe — Reddit always returns
                # `score` on live comments; `replies` may be a string
                # placeholder when there are zero replies.
                try:
                    replies_obj = comment.get("replies", "")
                    num_replies = 0
                    if isinstance(replies_obj, dict):
                        num_replies = len(replies_obj.get("data", {}).get("children", []))
                    db.update_live_stats_by_id_url(
                        item["id"], item.get("reddit_comment_url", ""),
                        comment.get("score"), num_replies,
                    )
                except Exception as stats_err:
                    print(f"[{log_prefix}] #{item['id']} stats persist failed: {stats_err}", flush=True)
                # Piggy-back the post-side checks on the comment JSON
                # we already fetched (data[0] is the post listing).
                # For Live Subs comments only — search_comments have
                # no Live Subs post container.
                if src == "comment":
                    try:
                        post_children = (data[0] or {}).get("data", {}).get("children", [])
                        post_data = (post_children[0] or {}).get("data", {}) if post_children else {}
                        # Resolve parent post id once.
                        pid_row = db.conn.execute(
                            "SELECT post_id FROM comments WHERE id = ?",
                            (item["id"],)
                        ).fetchone()
                        parent_post_id = pid_row["post_id"] if pid_row else None

                        # 1. posted_at backfill (free Reddit-side
                        #    publish timestamp for the post — the
                        #    client portal renders this as Published
                        #    Date). NULL-safe + only writes when
                        #    posts.posted_at is still NULL.
                        if post_data:
                            from bulk_deploy import _utc_seconds_to_iso
                            cu = post_data.get("created_utc")
                            iso = _utc_seconds_to_iso(cu) if cu else None
                            if iso and parent_post_id:
                                db.set_post_posted_at(parent_post_id, iso)

                        # 2. Post-liveness check. The client portal's
                        #    "Update status & stats" used to verify
                        #    comments but never the parent post — so
                        #    a post mods removed on Reddit kept
                        #    showing 'Live' on the dashboard. Now we
                        #    inspect the post listing: empty children,
                        #    [removed]/[deleted] selftext, or
                        #    author='[deleted]' all flip the post to
                        #    status='removed' (preserving prev_status
                        #    via mark_post_removed). The HQ Mentions
                        #    derived_status will then read 'removed'
                        #    on next portal render.
                        if parent_post_id:
                            post_is_dead = False
                            if not post_children:
                                post_is_dead = True
                            elif post_data:
                                stxt = (post_data.get("selftext") or "").strip().lower()
                                author = (post_data.get("author") or "").strip().lower()
                                if (post_data.get("removed") is True
                                        or stxt in ("[removed]", "[deleted]")
                                        or author in ("[deleted]", "[removed]")):
                                    post_is_dead = True
                            cur_post = db.conn.execute(
                                "SELECT status FROM posts WHERE id = ?",
                                (parent_post_id,)
                            ).fetchone()
                            cur_status = cur_post["status"] if cur_post else None
                            if post_is_dead and cur_status not in ("removed", None):
                                # Reuse the existing helper — flips
                                # status='removed' + saves
                                # prev_status. Idempotent.
                                db.conn.execute(
                                    "UPDATE posts SET status='removed', prev_status=? WHERE id=? AND status != 'removed'",
                                    (cur_status, parent_post_id),
                                )
                                db.conn.commit()
                                print(f"[{log_prefix}] post #{parent_post_id} marked removed (Reddit shows it gone)", flush=True)
                    except Exception as pp_err:
                        print(f"[{log_prefix}] #{item['id']} post-side piggy-back failed: {pp_err}", flush=True)

        except (_requests.exceptions.Timeout, _requests.exceptions.ConnectionError) as e:
            print(f"[{log_prefix}] #{item['id']} ({src}) {type(e).__name__}: {e}", flush=True)
            errors += 1
            error_details["timeout"] += 1
        except Exception as e:
            print(f"[{log_prefix}] #{item['id']} ({src}) error: {e}", flush=True)
            errors += 1
            error_details["exception"] += 1
        _emit_progress()
        # End-of-iteration pacing. The proxy already handles per-IP
        # rate limiting and _reddit_get retries 429/5xx automatically,
        # so we don't need the full 3s gap between successful fetches.
        # Reserve heavier sleeps for the error branches above (which
        # already use 3s/5s).
        _time.sleep(1)

    # Final progress write so the polling UI sees a clean 'N of N'
    # state right before the task completes.
    _emit_progress()
    return {"checked": checked, "live": live, "dead": dead, "errors": errors,
            "restored": restored, "changes": changes, "error_details": error_details,
            "cookie_state": _COOKIE_STATE["state"],   # FU147: ok|expired|none|"" for the UI/logs
            "oauth_state": _OAUTH_HEALTH["state"],     # FU149: ok|token_failed|ip_blocked|… (notifier)
            "oauth_detail": _OAUTH_HEALTH["detail"]}


@app.route("/api/all-comments/check-live", methods=["POST"])
def api_check_live_all_comments():
    """Check comments against Reddit with optional filters."""
    data = request.get_json() or {}
    f_status = data.get("status") or None
    f_brand_id = int(data["brand_id"]) if data.get("brand_id") else None
    f_subreddit_id = int(data["subreddit_id"]) if data.get("subreddit_id") else None
    f_account_id = data.get("account_id") or None
    f_source = data.get("source") or None
    f_date = data.get("date") or None
    f_fresh = data.get("fresh", False)

    def task():
        db = Database(DB_PATH)
        db.connect()
        db.initialize()
        try:
            comments = db.get_filtered_comment_urls(
                status=f_status, brand_id=f_brand_id,
                subreddit_id=f_subreddit_id, account_id=f_account_id,
                source_filter=f_source, date=f_date,
                fresh_only=f_fresh,
            )
            label = "fresh" if f_fresh else (f_status or "all")
            return _check_live_batch(comments, db, f"CHECK-LIVE-ALL({label})")
        finally:
            db.close()

    tid = start_task("check-live-all", task)
    return jsonify({"task_id": tid})


@app.route("/api/all-comments/mark-paid-all", methods=["POST"])
def api_mark_paid_all_comments():
    db = get_db()
    try:
        data = request.get_json() or {}
        updated = db.bulk_mark_paid(
            brand_id=data.get("brand_id"),
            subreddit_id=data.get("subreddit_id"),
            account_id=data.get("account_id"),
            source=data.get("source"),
            date=data.get("date"),
        )
        return jsonify({"updated": updated})
    finally:
        db.close()


@app.route("/api/bulk-deploy/from-sheet", methods=["POST"])
def api_bulk_deploy_from_sheet():
    """Bulk-deploy a sheet's worth of Reddit URLs.

    Body: {"sheet_url": "https://docs.google.com/spreadsheets/d/..../edit"}
    The sheet must be set to "Anyone with the link → Viewer".

    Returns {"task_id": "..."} immediately. The client polls
    `GET /api/tasks/<task_id>` for progress + final report. See
    bulk_deploy.run_bulk_deploy for the per-URL matching strategy.
    """
    from bulk_deploy import run_bulk_deploy

    data = request.get_json() or {}
    sheet_url = (data.get("sheet_url") or "").strip()
    if not sheet_url:
        return jsonify({"error": "sheet_url is required"}), 400
    # `source` scopes the matcher to a single pipeline. The Bulk Deploy
    # modal sets this based on the calling view so URLs only match the
    # tables the user is operating on (avoids accidentally hitting the
    # OTHER pipeline's spurious copies).
    source_filter = data.get("source")
    if source_filter not in (None, "", "comment", "search_comment"):
        return jsonify({
            "error": "source must be 'comment' or 'search_comment' or omitted"
        }), 400
    source_filter = source_filter or None

    # Open a fresh DB on the background thread (request-thread DB
    # connections are not shareable across threads).
    def _db_factory():
        d = Database(DB_PATH)
        d.connect()
        d.initialize()
        return d

    def _task(_task_id=None):
        return run_bulk_deploy(
            sheet_url,
            db_factory=_db_factory,
            reddit_get=_reddit_get_json,
            resolve_share=_resolve_reddit_share_url_proxy,
            source_filter=source_filter,
            comment_meta_fetcher=_reddit_comment_meta_via_rss,
            _task_id=_task_id,
        )

    tid = start_task("bulk-deploy", _task, pass_task_id=True)
    return jsonify({"task_id": tid})


# =============================================================================
# Check Live — admin-side standalone health checker.
#
# Takes a Google Sheet with a "Comment Link" column (same shape as
# Bulk Deploy), classifies every URL as live/removed/missing/error
# using the existing fetch_reddit_comment_meta + classify_liveness
# helpers, and persists the run + per-URL details against a name
# the admin assigns. Does NOT touch any comment rows in the main DB
# — purely a reporting tool.
# =============================================================================

@app.route("/api/check-live/runs", methods=["GET"])
def api_check_live_list_runs():
    db = get_db()
    try:
        return jsonify({"runs": db.list_check_live_runs(limit=100)})
    finally:
        db.close()


@app.route("/api/check-live/removed-comments", methods=["GET"])
def api_check_live_removed_comments():
    """All comments currently marked removed / replace (with brand, subreddit, account)
    for the Check Live → Analyse view. The UI does all filtering + per-brand/subreddit/
    account aggregation client-side from this one list."""
    db = get_db()
    try:
        return jsonify({"items": db.get_removed_comments(),
                        "live": db.get_live_comment_counts()})
    finally:
        db.close()


def _valid_purge_month(m):
    return isinstance(m, str) and len(m) == 7 and m[4] == '-' and m[:4].isdigit() and m[5:].isdigit()


@app.route("/api/settings/ls-purge-preview", methods=["GET"])
def api_ls_purge_preview():
    """Dry-run count for the Live Search cleanup: how many saved/complete search posts
    (with no worked comments) created up to & including `month` would be deleted."""
    month = (request.args.get("month") or "").strip()
    if not _valid_purge_month(month):
        return jsonify({"error": "month must be YYYY-MM"}), 400
    db = get_db()
    try:
        return jsonify(db.purge_untouched_search_posts(month, dry_run=True))
    finally:
        db.close()


@app.route("/api/settings/ls-purge", methods=["POST"])
def api_ls_purge():
    """Permanently delete untouched Live Search posts (+ comments) up to & including
    `month`. Requires `confirm: true`. Only posts whose status is saved/complete AND whose
    every comment is still draft/complete are removed — anything worked is left intact."""
    data = request.get_json(silent=True) or {}
    month = (data.get("month") or "").strip()
    if not _valid_purge_month(month):
        return jsonify({"error": "month must be YYYY-MM"}), 400
    if data.get("confirm") is not True:
        return jsonify({"error": "confirm:true required"}), 400
    # FU123: the purge HARD-deletes posts + comments — snapshot the DB first so a
    # mistaken run is always recoverable. A failed backup ABORTS the purge.
    try:
        bpath = _backup_db_now("pre-purge")
        print(f"[ls-purge] pre-purge backup written: {bpath}", flush=True)
    except Exception as e:
        return jsonify({"error": f"pre-purge backup failed — purge aborted: {e}"}), 500
    db = get_db()
    try:
        return jsonify(db.purge_untouched_search_posts(month, dry_run=False))
    finally:
        db.close()


@app.route("/api/settings/gdoc-upload", methods=["GET"])
def api_gdoc_upload_get():
    """FU137 — config for one-click blog uploads to Google Drive via the operator's own
    Apps Script bridge (no OAuth changes; the script runs under the operator's account)."""
    db = get_db()
    try:
        return jsonify({
            "script_url": db.meta_get("gdoc_script_url") or "",
            "folder_id": db.meta_get("gdoc_folder_id") or "",
            "secret_set": bool(db.meta_get("gdoc_secret")),
        })
    finally:
        db.close()


def _normalize_drive_folder_id(v):
    """FU137: accept whatever the operator pastes — a bare ID, the full
    drive.google.com/drive/folders/<id> URL (with or without ?usp=… query), or an ID with
    stray whitespace — and return just the folder ID."""
    v = (v or "").strip()
    m = re.search(r"/folders/([A-Za-z0-9_-]+)", v)
    if m:
        return m.group(1)
    return v.split("?")[0].split("/")[-1].strip()


@app.route("/api/settings/gdoc-upload", methods=["POST"])
def api_gdoc_upload_set():
    data = request.get_json() or {}
    db = get_db()
    try:
        if "script_url" in data:
            db.meta_set("gdoc_script_url", (data.get("script_url") or "").strip())
        if "folder_id" in data:
            db.meta_set("gdoc_folder_id", _normalize_drive_folder_id(data.get("folder_id")))
        if (data.get("secret") or "").strip():
            db.meta_set("gdoc_secret", data["secret"].strip())
        return jsonify({"ok": True})
    finally:
        db.close()


def _resolve_writer_config(db):
    """FU153: resolve the self-hosted writer config — app_meta OVERRIDES the env defaults (so the
    operator flips it in Settings without a redeploy). Returns {mode, endpoint_url, model, key}."""
    def _pick(meta_key, env_default):
        v = db.meta_get(meta_key)
        return ((v if v is not None else env_default) or "").strip()
    mode = _pick("writer_mode", WRITER_MODE) or "off"
    return {
        "mode": mode,
        "endpoint_url": _pick("writer_endpoint_url", WRITER_ENDPOINT_URL),
        "model": _pick("writer_model", WRITER_MODEL),
        # the key is NOT stripped-empty-defaulted away — meta wins, else env
        "key": (db.meta_get("writer_api_key") if db.meta_get("writer_api_key") is not None
                else WRITER_API_KEY) or "",
    }


def _build_blog_writer(db):
    """FU153: build (WriterClient|None, mode) for a blog task. Returns (None, 'off') — a NO-OP,
    today's flow — unless mode is rewrite/compose AND an endpoint + key are configured."""
    cfg = _resolve_writer_config(db)
    if cfg["mode"] in ("rewrite", "compose") and cfg["endpoint_url"] and cfg["key"]:
        return WriterClient(cfg["endpoint_url"], cfg["key"], cfg["model"]), cfg["mode"]
    return None, "off"


# ── FU164: APP-LEVEL keep-warm for the self-hosted writer container ───────────────────────────
# The writer pass runs LAST (~15 min into a blog) on a Modal GPU that scales to zero after idle, so
# every blog cold-started (~2-5 min) + false-timed-out → fell back. This holds the container LOADED
# across BACK-TO-BACK blogs: each blog task calls `_writer_touch()` on start; a single daemon thread
# then pings the endpoint every few minutes while a blog ran recently, so blog #2, #3, … find the
# model already loaded. It stops pinging (→ Modal scales to zero, $0 idle) once the run goes quiet.
_writer_last_active = 0.0
_writer_warm_lock = threading.Lock()
_writer_warm_started = False
_WRITER_WARM_IDLE = float(os.environ.get("WRITER_WARM_IDLE", "600"))       # keep warm while a blog ran in the last N s
_WRITER_WARM_INTERVAL = float(os.environ.get("WRITER_WARM_INTERVAL", "180"))  # ping cadence (< Modal scaledown_window)


def _writer_warm_loop():
    while True:
        try:
            if _fu128_time.time() - _writer_last_active < _WRITER_WARM_IDLE:
                db = Database(DB_PATH)
                db.connect()
                try:
                    w, _mode = _build_blog_writer(db)
                finally:
                    db.close()
                if w is not None:
                    st = w.warm()
                    print(f"[writer-warm] ping -> {st}", flush=True)
        except Exception as e:
            print(f"[writer-warm] loop error: {e}", flush=True)
        _fu128_time.sleep(_WRITER_WARM_INTERVAL)


def _writer_touch():
    """FU164: mark blog activity so the keep-warm loop holds the self-hosted writer container loaded
    across back-to-back blogs. Starts the loop lazily on first use. No-op-safe (never raises)."""
    global _writer_last_active, _writer_warm_started
    _writer_last_active = _fu128_time.time()
    if not _writer_warm_started:
        with _writer_warm_lock:
            if not _writer_warm_started:
                _writer_warm_started = True
                threading.Thread(target=_writer_warm_loop, daemon=True, name="writer-warm").start()


@app.route("/api/settings/writer", methods=["GET"])
def api_writer_settings_get():
    """FU153: config for the self-hosted open-model FINAL writing pass (watermark strip).
    Never echoes the API key — only whether one is set."""
    db = get_db()
    try:
        cfg = _resolve_writer_config(db)
        return jsonify({
            "mode": cfg["mode"] if cfg["mode"] in ("off", "rewrite", "compose") else "off",
            "endpoint_url": cfg["endpoint_url"],
            "model": cfg["model"],
            "key_set": bool(cfg["key"]),
        })
    finally:
        db.close()


@app.route("/api/settings/writer", methods=["POST"])
def api_writer_settings_set():
    """Persist writer config to app_meta (read live per blog task — no redeploy). The API key is
    store-on-write: only overwritten when a non-blank one is submitted ('leave blank to keep')."""
    data = request.get_json(silent=True) or {}
    if "mode" in data and (data.get("mode") or "off").strip() not in ("off", "rewrite", "compose"):
        return jsonify({"error": "mode must be off, rewrite, or compose"}), 400
    db = get_db()
    try:
        if "mode" in data:
            db.meta_set("writer_mode", (data.get("mode") or "off").strip())
        if "endpoint_url" in data:
            db.meta_set("writer_endpoint_url", (data.get("endpoint_url") or "").strip())
        if "model" in data:
            db.meta_set("writer_model", (data.get("model") or "").strip())
        if (data.get("api_key") or "").strip():
            db.meta_set("writer_api_key", data["api_key"].strip())
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/settings/writer/test", methods=["POST"])
def api_writer_settings_test():
    """FU154: quick health probe of the writer endpoint for the Settings 'Test connection' button.
    Tests the CURRENTLY-ENTERED form values (falling back to the saved config for any omitted field),
    so the operator can test before saving. Returns {state, detail, sample?} — never the API key."""
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        cfg = _resolve_writer_config(db)
        url = ((data.get("endpoint_url") or cfg["endpoint_url"]) or "").strip()
        model = ((data.get("model") or cfg["model"]) or "").strip()
        key = (data.get("api_key") or "").strip() or cfg["key"]   # form key when typed, else saved
        if not url or not model:
            return jsonify({"state": "error", "detail": "set the endpoint URL and model first"})
        return jsonify(WriterClient(url, key, model).probe())
    finally:
        db.close()


@app.route("/api/blogs/<int:blog_id>/rewrite", methods=["POST"])
def api_blog_rewrite(blog_id):
    """FU154: produce an on-demand WATERMARK-FREE rewrite of an already-generated blog on the
    self-hosted open model. The original body_markdown is NEVER touched — the reworded version is
    stored in rewritten_body (regenerable). Uses REWRITE mode only (the finished blog has no live
    evidence for compose), and works whenever the writer endpoint is configured, independent of the
    global WRITER_MODE toggle.

    FU179: `{"surface": "blog"|"linkedin_post"|"linkedin_article"}` selects WHICH text is rewritten —
    the two derived LinkedIn surfaces get the SAME fact extraction / fact + price-cadence gates /
    attempt loop / semantic verification / grading, over their own structure. Default "blog" is
    byte-identical to FU154."""
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
    # source column, destination column, whether the blog H1 guard applies
    _SURFACES = {
        "blog": ("body_markdown", "rewritten_body", True),
        "linkedin_post": ("linkedin_text", "linkedin_rewritten", False),
        "linkedin_article": ("linkedin_article", "linkedin_article_rewritten", False),
        # FU250 — the imported version gets the same treatment as the generated one. The H1 is NOT
        # re-pinned to the seed: that guard keeps OUR heading on the target query, and this body's
        # heading is the operator's, so re-pinning it would edit what they uploaded.
        "imported": ("imported_body", "imported_rewritten", False),
    }
    _surface = (request.get_json(silent=True) or {}).get("surface") or "blog"
    if _surface not in _SURFACES:
        return jsonify({"error": f"unknown surface {_surface!r}"}), 400
    _src_col, _dst_col, _pin_h1 = _SURFACES[_surface]

    def task(_task_id=None):
        from generators.blog_gen import BlogGenerator
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            blog = bg.get_blog(blog_id)
            if not blog:
                raise ValueError("blog not found")
            body = blog.get(_src_col) or ""
            if not body.strip():
                raise ValueError(f"nothing to rewrite — generate the {_surface.replace('_', ' ')} first")
            cfg = _resolve_writer_config(bg)
            if not cfg["endpoint_url"] or not cfg["key"]:
                raise ValueError("configure the writer endpoint + API key in Settings first")
            brand = bg.get_brand(blog.get("brand_id")) or {}
            writer = WriterClient(cfg["endpoint_url"], cfg["key"], cfg["model"])
            gen = BlogGenerator(ClaudeClient(api_key), bg, writer=writer, writer_mode="rewrite")
            article = {"body_markdown": body}
            new_body = gen._apply_writer_pass(article, body, brand, blog.get("seed") or "",
                                              surface=_surface)
            if _pin_h1:   # blog only — re-pinning an H1 would corrupt either LinkedIn surface
                new_body = gen._force_h1(new_body, blog.get("seed") or "")
            if article.get("writer_mode_used") == "fallback" or not (new_body or "").strip():
                # The open model dropped citations / returned nothing → we did NOT get a usable
                # rewrite. Keep the original untouched; tell the UI so it doesn't mistake the
                # unchanged original for a watermark-free version.
                return {"blog_id": blog_id, "ok": False,
                        "warning": article.get("writer_warning")
                        or "rewrite failed validation — original kept, no watermark-free version produced; try again"}
            # FU185 — only NOW, on a body we are actually going to store: strip the obvious AI SYMBOLS,
            # then run the deterministic cleanup the IN-PIPELINE rewrite already gets. `_finalize_article`
            # runs the writer pass BEFORE `_rebuild_sources`, so a generated blog's Qwen body gets the
            # punt scrub, the FU138 table-punt resolver and the FU55 edit-narration scrub — this endpoint
            # called neither, and `rewritten_body` is exactly what the Drive upload and the
            # `use=rewritten` exports hand to clients. `_rebuild_sources` is safe here: with
            # `_evidence_blocks` empty (this task never calls `_gather_evidence`) it applies those three
            # scrubs and returns before touching a single [S#]. Placed AFTER the fallback check so a
            # fallback (which stores nothing) is never touched.
            new_body = gen._rebuild_sources(gen._sa(new_body), brand)   # FU217
            # FU201: the on-demand rewrite never passes through `_finalize_article`, so the
            # QWEN body — the one the Drive upload hands to a client — was the ONE body that
            # never got the formatting repair. Fix it at the SOURCE too (FU186: the stored
            # markdown must be correct for every consumer, not just the HTML render). The
            # LinkedIn POST is deliberate plain-text lines, not markdown, so it is left alone.
            if _surface != "linkedin_post":
                new_body, _vfx = scrub_markdown_formatting(new_body)
                if _vfx:
                    print(f"[blog_gen] verify: {len(_vfx)} formatting fix(es) on the "
                          f"{_surface} rewrite", flush=True)
                # FU221: the table rules inside `_rebuild_sources` re-ran on a FINISHED article and
                # dropped #158's pricing column (one "-" cell). The rewrite may reword prose, never
                # reshape a table, so the input's tables go back verbatim. Safe to do after the rebuild
                # here: with no evidence loaded this task never renumbers a single [S#].
                from generators.rewrite_guard import restore_tables
                new_body, _n_tab = restore_tables(body, new_body)
                if _n_tab:
                    print(f"[rewrite-guard] restored {_n_tab} table(s) the cleanup had reshaped",
                          flush=True)
            import time as _t
            secs = float(article.get("writer_secs") or 0)
            cost = round(secs * WRITER_GPU_HOURLY / 3600.0, 4)   # FU155: rough GPU-time cost estimate
            _now = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime())
            if _surface == "blog":
                bg.update_blog(blog_id,
                               rewritten_body=new_body,
                               rewritten_overlap=article.get("writer_overlap"),
                               rewritten_at=_now,
                               rewritten_warning=article.get("writer_warning") or "",
                               # FU252: "" when the rewrite may be handed over, otherwise why not
                               rewritten_not_ready=article.get("writer_not_ready") or "",
                               rewritten_cost=cost)
            else:
                # FU179: the body gets its own column (so manual edits persist through PATCH); the
                # telemetry the blog keeps in five columns rides in ONE JSON blob keyed by surface.
                _meta = blog.get("rewrites_meta")
                _meta = dict(_meta) if isinstance(_meta, dict) else {}
                _meta[_surface] = {
                    "mode_used": article.get("writer_mode_used") or "",
                    "overlap": article.get("writer_overlap"),
                    "longest_run": article.get("writer_longest_run"),
                    "residual_share": article.get("writer_residual_share"),
                    "residual_discretionary": article.get("writer_residual_discretionary"),
                    "grade": article.get("writer_grade") or "",
                    "facts_verified": bool(article.get("writer_facts_verified")),
                    "facts_reverted": int(article.get("writer_facts_reverted") or 0),
                    "warning": article.get("writer_warning") or "",
                    "stage_secs": article.get("writer_stage_secs") or {},
                    "was_cold": bool(article.get("writer_was_cold")),
                    "cost": cost, "secs": round(secs, 1), "at": _now,
                }
                bg.update_blog(blog_id, **{_dst_col: new_body}, rewrites_meta=_meta)
            return {"blog_id": blog_id, "ok": True, "surface": _surface,
                    "grade": article.get("writer_grade") or "",
                    "overlap": article.get("writer_overlap"),
                    "warning": article.get("writer_warning") or "",
                    "not_ready": article.get("writer_not_ready") or "",   # FU252
                    "findings": article.get("writer_findings") or [],
                    # FU173: where the time actually went + whether the GPU was cold
                    "stage_secs": article.get("writer_stage_secs") or {},
                    "was_cold": bool(article.get("writer_was_cold")),
                    "cost": cost, "secs": round(secs, 1)}
        finally:
            bg.close()

    return jsonify({"task_id": start_task("blog_rewrite", task, pass_task_id=True)})


@app.route("/api/blogs/<int:blog_id>/upload-gdoc", methods=["POST"])
def api_blog_upload_gdoc(blog_id):
    """FU137 — one-click: render the blog's document HTML and POST it to the operator's
    Apps Script web app, which creates a real, editable GOOGLE DOC in the configured Drive
    folder (Drive converts the HTML) and returns its URL. The script authenticates with a
    shared secret. Optional body {folder_id} overrides the default folder per upload."""
    import html as _html
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        script_url = (db.meta_get("gdoc_script_url") or "").strip()
        secret = (db.meta_get("gdoc_secret") or "").strip()
        folder_id = _normalize_drive_folder_id(
            (data.get("folder_id") or "").strip() or (db.meta_get("gdoc_folder_id") or ""))
        if not script_url or not secret:
            return jsonify({"error": "not_configured",
                            "message": "Set the Apps Script URL + secret in Settings → Google Drive upload first."}), 400
        blog = db.get_blog(blog_id)
        brand = db.get_brand(blog.get("brand_id")) if blog else None
        if not blog:
            return jsonify({"error": "blog not found"}), 404
        title = blog.get("title") or "blog"
        # FU143 — the LinkedIn surfaces upload through the same bridge (the Apps Script is
        # content-agnostic): variant = 'blog' (default) | 'linkedin_article' | 'linkedin_post'.
        variant = (data.get("variant") or "blog").strip()
        _gw = (data.get("use") or "") == "rewritten"   # FU179: upload the watermark-free version
        _gw_used = False   # FU182: set only when a rewrite actually EXISTED and was the one sent
        if variant == "linkedin_article":
            art_title = (blog.get("linkedin_article_title") or "").strip()
            _rw_src = ((blog.get("linkedin_article_rewritten") if _gw else "") or "").strip()
            art_body = _rw_src or (blog.get("linkedin_article") or "").strip()
            _gw_used = bool(_rw_src)
            if not art_body:
                return jsonify({"error": "no LinkedIn article generated yet — generate it first"}), 400
            art_body = _sub_link(art_body, _blog_link_target(blog, brand))
            doc_title = art_title or f"{title} — LinkedIn article"
            page_html = _simple_doc_html(doc_title,
                                         (f"# {art_title}\n\n{art_body}") if art_title else art_body)
        elif variant == "linkedin_post":
            _rw_src = ((blog.get("linkedin_rewritten") if _gw else "") or "").strip()
            post_txt = _rw_src or (blog.get("linkedin_text") or "").strip()
            _gw_used = bool(_rw_src)
            if not post_txt:
                return jsonify({"error": "no LinkedIn post generated yet — generate it first"}), 400
            post_txt = _sub_link(post_txt, _blog_link_target(blog, brand))
            doc_title = f"{title} — LinkedIn post"
            # a post is deliberate short plain-text lines — one <p> per line preserves them
            # exactly (markdown would re-flow the paragraphs and eat the line breaks)
            paras = "\n".join(f"<p>{_html.escape(l) if l.strip() else '&nbsp;'}</p>"
                               for l in post_txt.split("\n"))
            # FU196: route it through the shared Docs shell so it matches the other two.
            page_html = _gdoc_doc_page(doc_title, paras)
        else:
            # FU182: `use='rewritten'` uploads the WATERMARK-FREE body (FU154) instead of Claude's,
            # falling back to the original when no rewrite exists yet. The two LinkedIn variants above
            # already did this (FU179); the blog itself — the surface the operator actually hands to a
            # client — did not, so its watermark-free version could not reach Drive at all.
            _rw_src = ((blog.get("rewritten_body") if _gw else "") or "").strip()
            # FU208: `use='verified'` uploads the operator-approved verified version (falls back to the
            # original when none exists).
            _vf_src = ((blog.get("verified_body") if (data.get("use") or "") == "verified" else "") or "").strip()
            body = _rw_src or _vf_src or (blog.get("body_markdown") or "")
            _gw_used = bool(_rw_src)
            page_title = (blog.get("meta_title") or "").strip() or title
            desc = ((blog.get("verified_meta_description") or "") if _vf_src else "") \
                or blog.get("meta_description") or ""
            published = (blog.get("created_at") or "")[:10]
            updated = (blog.get("updated_at") or "")[:10]
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:80] or "blog"
            resp = _render_blog_doc_page(blog, brand, body, page_title, desc, published, updated,
                                         jsonld_str="", slug=slug, fmt="gdoc")
            page_html = resp.get_data(as_text=True)
            doc_title = title
        # FU197: the Drive doc is named with the blog title alone. This drops FU182's
        # "(watermark-free)" suffix at the operator's request — the trade-off they accepted is that
        # uploading BOTH versions of one blog now yields two Drive files with the same name, and
        # only the upload order tells them apart.
        import requests as _rq
        try:
            r = _rq.post(script_url, json={"secret": secret, "title": doc_title,
                                           "folder_id": folder_id, "html": page_html},
                         timeout=90)
        except Exception as e:
            return jsonify({"error": f"upload failed: {e}"}), 502
        try:
            out = r.json()
        except Exception:
            return jsonify({"error": f"script returned non-JSON (HTTP {r.status_code}): "
                                     f"{(r.text or '')[:200]}"}), 502
        if not out.get("ok") or not out.get("url"):
            return jsonify({"error": out.get("error") or "script did not return a doc URL"}), 502
        print(f"[gdoc-upload] blog {blog_id} ({variant}) → {out['url']}", flush=True)
        return jsonify({"ok": True, "doc_url": out["url"]})
    finally:
        db.close()


@app.route("/api/settings/check-live-cron", methods=["GET"])
def api_check_live_cron_get():
    """Current config + last-run summary for the auto 'Update status' cron (all clients)."""
    db = get_db()
    try:
        enabled = db.meta_get("cron_check_live_enabled")
        if enabled is None:
            enabled = os.environ.get("CRON_CHECK_LIVE_ENABLED", "1")
        try:
            hours = int(float(db.meta_get("cron_check_live_hours")
                              or os.environ.get("CRON_CHECK_LIVE_HOURS", "48")))
        except (TypeError, ValueError):
            hours = 48
        summary = db.meta_get("cron_check_live_last_summary")
        try:
            summary = json.loads(summary) if summary else None
        except (ValueError, TypeError):
            summary = None
        # Surface the in-flight run (auto OR 'Run now') so the UI can poll progress.
        task_id = db.meta_get("cron_check_live_task_id")
        task = db.get_task(task_id) if task_id else None
        return jsonify({
            "enabled": str(enabled).strip() not in ("0", "false", "False", "no", ""),
            "interval_hours": hours,
            "last_run": db.meta_get("cron_check_live_last_run"),
            "last_summary": summary,
            "task_id": task_id,
            "running": bool(task and task.get("status") == "running"),
            "progress": (task or {}).get("progress"),
            # FU149: live OAuth liveness-source health for the Settings card banner.
            "oauth_health": {"state": _OAUTH_HEALTH.get("state"),
                             "detail": _OAUTH_HEALTH.get("detail")},
        })
    finally:
        db.close()


@app.route("/api/settings/check-live-cron", methods=["POST"])
def api_check_live_cron_set():
    """Persist the auto-refresh cron config (read live by the scheduler — no redeploy)."""
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled"))
    try:
        hours = int(data.get("interval_hours"))
    except (TypeError, ValueError):
        return jsonify({"error": "interval_hours must be an integer"}), 400
    hours = max(1, min(720, hours))  # clamp 1h .. 30d
    db = get_db()
    try:
        db.meta_set("cron_check_live_enabled", "1" if enabled else "0")
        db.meta_set("cron_check_live_hours", str(hours))
        return jsonify({"ok": True, "enabled": enabled, "interval_hours": hours})
    finally:
        db.close()


@app.route("/api/settings/check-live-cron/run", methods=["POST"])
def api_check_live_cron_run():
    """Run the all-clients current-month live-check now (same work the cron does). Returns a
    task_id (poll /api/tasks/<id>)."""
    tid = start_task("settings-check-live-all", _cron_check_live_task, pass_task_id=True)
    db = get_db()
    try:
        db.meta_set("cron_check_live_task_id", tid)
    finally:
        db.close()
    return jsonify({"task_id": tid})


@app.route("/api/settings/check-live-targeted/run", methods=["POST"])
def api_check_live_targeted_run():
    """Live-check a specific slice chosen in Settings: optional brand_id / month (YYYY-MM) /
    status. Returns a task_id (poll /api/tasks/<id>)."""
    data = request.get_json(silent=True) or {}
    try:
        brand_id = int(data["brand_id"]) if data.get("brand_id") else None
    except (TypeError, ValueError):
        brand_id = None
    month = (data.get("month") or "").strip() or None
    if month and not _valid_report_month(month):
        return jsonify({"error": "month must be YYYY-MM"}), 400
    status = (data.get("status") or "").strip() or None
    if status and status not in ("report", "removed", "replace", "replaced", "deployed", "paid"):
        return jsonify({"error": "invalid status"}), 400

    def task(_task_id=None):
        return run_targeted_check_live(brand_id=brand_id, month=month, status=status,
                                       task_id=_task_id)
    tid = start_task("settings-check-live-targeted", task, pass_task_id=True)
    return jsonify({"task_id": tid})


@app.route("/api/check-live/runs/<int:run_id>", methods=["GET"])
def api_check_live_get_run(run_id):
    db = get_db()
    try:
        run = db.get_check_live_run(run_id)
        if not run:
            return jsonify({"error": "not_found"}), 404
        return jsonify(run)
    finally:
        db.close()


@app.route("/api/check-live/runs/<int:run_id>", methods=["DELETE"])
def api_check_live_delete_run(run_id):
    db = get_db()
    try:
        db.delete_check_live_run(run_id)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/check-live/start", methods=["POST"])
def api_check_live_start():
    """Body: {name: str, sheet_url: str}.
    Creates a check_live_runs row, then spawns a background task that:
      1. Fetches the sheet CSV.
      2. Extracts Reddit URLs from the "Comment Link" column.
      3. For each URL, calls fetch_reddit_comment_meta + classify.
      4. Stores per-URL detail rows on check_live_run_results.
      5. Flips the run header to status='complete' when done.
    Returns {run_id, task_id}.
    """
    import time as _time
    from bulk_deploy import (
        fetch_sheet_csv, extract_reddit_rows, classify_reddit_url,
        fetch_reddit_comment_meta, classify_liveness,
    )

    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    sheet_url = (data.get("sheet_url") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    if not sheet_url:
        return jsonify({"error": "sheet_url is required"}), 400

    db = get_db()
    try:
        run_id = db.create_check_live_run(name, sheet_url)
    finally:
        db.close()

    def task():
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            try:
                csv_text = fetch_sheet_csv(sheet_url)
            except Exception as e:
                bg.finish_check_live_run(run_id, status='error',
                                          error_detail=f"sheet fetch failed: {e}")
                return {"run_id": run_id, "error": str(e)}
            rows = extract_reddit_rows(csv_text)
            if not rows:
                bg.finish_check_live_run(run_id, status='error',
                                          error_detail="no Reddit URLs found in sheet")
                return {"run_id": run_id, "error": "no_urls"}

            def _classify_post_url(post_path):
                """Lightweight liveness check for a POST URL. Reddit
                returns a list with the post listing first; an empty
                children list means the post was removed/deleted.
                """
                try:
                    data = _reddit_get_json(post_path)
                except Exception as e:
                    return ('error', str(e))
                if not data:
                    return ('missing', 'fetch returned no data')
                if not isinstance(data, list) or len(data) < 1:
                    return ('missing', 'unexpected JSON shape')
                children = (data[0] or {}).get('data', {}).get('children', [])
                if not children:
                    return ('removed', 'post listing empty')
                cd = (children[0] or {}).get('data', {}) or {}
                body = (cd.get('selftext') or '').strip().lower()
                if cd.get('removed') is True or body in ('[removed]', '[deleted]'):
                    return ('removed', '[removed]/[deleted] selftext or flag')
                if cd.get('author') in ('[deleted]', '[removed]'):
                    return ('removed', f"author={cd.get('author')}")
                return ('live', None)

            for row in rows:
                url = row["url"]
                # If extract_reddit_rows flagged this row as
                # un-checkable (empty Comment Link cell, non-Reddit
                # URL, etc.) emit a 'missing' result row right away
                # so the total matches the sheet's row count and the
                # operator can see exactly which rows were skipped
                # and why.
                if row.get("skip_reason") or not url:
                    bg.add_check_live_result(
                        run_id, url=(url or ""),
                        comment_id=row.get("comment_id"),
                        post_id=None,
                        liveness="missing",
                        detail=row.get("skip_reason") or "no URL in Comment Link cell",
                    )
                    continue
                # 1. Resolve /s/ short URLs to their canonical form.
                #    Bulk Deploy does this; we were silently skipping
                #    it, causing every /s/ row to come back 'missing'.
                resolved = url
                try:
                    if '/s/' in url:
                        r = _resolve_reddit_share_url_proxy(url)
                        if r and '/comments/' in r:
                            resolved = r
                except Exception:
                    resolved = url

                # 2. Classify the resolved URL.
                classified = classify_reddit_url(resolved)
                # The operator's sheet may carry an explicit comment
                # ID column (assigned in their workflow). Prefer that
                # over the one we'd parse from the URL — the user is
                # tracking these by their sheet's IDs, not Reddit's.
                # Fall back to the URL-parsed id when the sheet has
                # no ID column or the cell is blank.
                comment_id = row.get("comment_id") or (
                    (classified or {}).get("comment_id") if classified else None
                )
                post_id = (classified or {}).get("post_id") if classified else None

                def _probe():
                    """One classification pass for the resolved URL.
                    Returned tuple: (liveness, detail). Pulled out so
                    we can re-run on transient 'missing' verdicts.

                    PRIMARY path is RSS-based: Reddit's JSON API is
                    auth-gated for cloud IPs (always 403), so the old
                    fetch_reddit_comment_meta/_reddit_get_json path
                    returned nothing → everything came back 'missing'.
                    The comment-permalink RSS feed includes the comment
                    when live and omits it when removed — a reliable
                    signal that works through the proxy. JSON stays as a
                    fallback for environments where it's reachable.
                    """
                    if not classified:
                        return 'missing', 'URL did not match Reddit comment/post pattern'
                    if classified.get('kind') == 'comment':
                        # FU144: Arctic archive first — the working, IP-independent signal.
                        a_v = _comment_liveness_via_arctic(resolved)
                        if a_v == 'live':
                            return 'live', 'via Arctic archive (record intact)'
                        if a_v == 'removed':
                            return 'removed', 'Arctic archive captured a [removed]/[deleted] shell'
                        rss_v = _comment_liveness_via_rss(resolved)
                        if rss_v == 'live':
                            return 'live', 'via comment-permalink RSS'
                        if rss_v == 'removed':
                            return 'removed', 'comment id absent from its permalink RSS feed'
                        # RSS couldn't fetch → PullPush archive fallback (separate host) before
                        # the cloud-403 JSON path, so a flaky proxy doesn't read live as 'missing'.
                        pp_v = _comment_liveness_via_pullpush(resolved)
                        if pp_v == 'live':
                            return 'live', 'via PullPush archive (RSS unreachable)'
                        if pp_v == 'removed':
                            return 'removed', 'PullPush archive body is [removed]/[deleted]'
                        # rss_v is None (inconclusive) → try JSON as fallback.
                        if comment_id:
                            try:
                                meta = fetch_reddit_comment_meta(
                                    resolved, reddit_get=_reddit_get_json,
                                )
                                lv = classify_liveness(meta)
                                if lv == 'missing':
                                    return lv, "RSS inconclusive + comment id not in JSON response (transient — proxy/rate-limit, or comment not in thread tree)"
                                return lv, None
                            except Exception as e:
                                return 'error', str(e)
                        return 'missing', 'RSS inconclusive and no comment id to JSON-check'
                    # POST url: try the post's RSS feed first, then JSON.
                    post_rss = _post_liveness_via_rss(resolved)
                    if post_rss in ('live', 'removed'):
                        return post_rss, f'post via RSS ({post_rss})'
                    try:
                        from urllib.parse import urlparse
                        path = urlparse(resolved).path.rstrip('/') + '.json'
                        return _classify_post_url(path)
                    except Exception as e:
                        return 'error', str(e)

                liveness, detail = _probe()
                # Most 'missing' verdicts are transient — Reddit
                # randomly fails to return a specific comment in the
                # thread tree, the proxy hiccups, or we hit a soft
                # rate-limit. Retry once after a longer pause before
                # marking the row missing for real.
                if liveness == 'missing':
                    _time.sleep(4)
                    retry_lv, retry_detail = _probe()
                    if retry_lv != 'missing':
                        liveness, detail = retry_lv, retry_detail
                    else:
                        # Append the retry note so the operator can
                        # tell apart 'truly missing both attempts'
                        # from a first-pass blip.
                        detail = (detail or '') + ' (retried once, still missing)'

                # Annotate detail with the resolved URL when we
                # rewrote it — helps the user spot /s/ inputs.
                if resolved != url and detail:
                    detail = f"(resolved to {resolved}) {detail}"
                elif resolved != url:
                    detail = f"resolved from /s/ → {resolved}"

                bg.add_check_live_result(
                    run_id, url=url, comment_id=comment_id,
                    post_id=post_id, liveness=liveness, detail=detail,
                )
                # Be polite — same pacing as the bulk deploy matcher.
                _time.sleep(1)
            bg.finish_check_live_run(run_id, status='complete')
            return {"run_id": run_id, "ok": True}
        finally:
            try: bg.close()
            except Exception: pass

    tid = start_task("check-live-sheet", task)
    return jsonify({"run_id": run_id, "task_id": tid})


@app.route("/api/subreddits/<int:sid>/check-live", methods=["POST"])
def api_check_live(sid):
    def task():
        db = Database(DB_PATH)
        db.connect()
        db.initialize()
        try:
            deployed = db.get_deployed_comment_urls(sid)
            # Add source field for shared helper
            for item in deployed:
                item["source"] = "comment"
            return _check_live_batch(deployed, db, "CHECK-LIVE")
        finally:
            db.close()

    tid = start_task("check-live", task)
    return jsonify({"task_id": tid})

# FU125: server mirror of the client's LS_STATUS_RANK — a post's derived status is the max
# rank across its comments, and the pipeline-STAGE filters select WHOLE post groups at that
# stage ("post and all its comments move together"). Terminal statuses stay exact row matches.
_LS_RANK = {"draft": 0, "complete": 1, "assigned": 2, "informed": 3, "deployed": 4,
            "paid": 5, "report": 6, "replace": 7, "removed": 8, "replaced": 9}
_LS_STAGE_STATUSES = {"draft", "assigned", "informed", "deployed"}


def _ls_filtered_search_comments(db, flt):
    """Authoritative server-side re-query of Live Search comments matching the
    client's Comments-tab filter (a server mirror of lsFilterComments, so the
    result covers EVERY matching comment — not just the client's loaded page).

    flt: {mode?, status?, brand_name?, search_post_id?, report_month?, subreddits?[]}
    Returns the matching rows from list_search_comments (full row dicts).
    Shared by the Comments-tab listing (FU123), check-live, and Mark Reported All (FU121).

    Status semantics (mirrors the tab's historical behavior):
      - STAGE statuses (draft/assigned/informed/deployed): select POSTS whose max-ranked
        comment is at that stage and return ALL of their comments (whole groups). 'draft'
        covers ranks {draft, complete} — FU124: 'complete' is what the restore mapped
        untouched rows to, and an all-complete group must still show under Draft.
      - Terminal statuses (paid/report/removed/replace/replaced) + 'archived': exact match.
    """
    status = (flt.get("status") or "").strip() or None
    mode = (flt.get("mode") or "").strip()
    brand_name = (flt.get("brand_name") or "").strip() or None
    search_post_id = flt.get("search_post_id") or None
    report_month = (flt.get("report_month") or "").strip() or None
    subs = flt.get("subreddits")
    sub_set = set(subs) if isinstance(subs, list) and subs else None
    try:
        search_post_id = int(search_post_id) if search_post_id else None
    except (TypeError, ValueError):
        search_post_id = None
    stage = status in _LS_STAGE_STATUSES
    query_status = None if stage else status
    rows = db.list_search_comments(search_post_id=search_post_id, status=query_status)
    pool = []
    for r in rows:
        st = r.get("status")
        # Mirror lsFilterComments: hide deleted/archived unless explicitly asked.
        if status != "archived" and st in ("deleted", "archived"):
            continue
        if brand_name and (r.get("brand_name") or "") != brand_name:
            continue
        if sub_set is not None and (r.get("post_subreddit") or "") not in sub_set:
            continue
        if report_month and (r.get("report_month") or "") != report_month:
            continue
        pool.append(r)
    if stage:
        # Whole-group selection: per-post max rank over the scoped pool, then keep every
        # comment of the posts whose max lands on the target stage.
        post_max = {}
        for r in pool:
            pid = r.get("search_post_id")
            rank = _LS_RANK.get(r.get("status"), -1)
            if pid not in post_max or rank > post_max[pid]:
                post_max[pid] = rank
        targets = {0, 1} if status == "draft" else {_LS_RANK[status]}
        pool = [r for r in pool if post_max.get(r.get("search_post_id")) in targets]
    matched = []
    for r in pool:
        st = r.get("status")
        # Mode refinement (server mirror of checkLiveLs).
        if mode == "removed" and st != "removed":
            continue
        if mode == "deployed" and st != "deployed":
            continue
        if mode == "paid" and not (r.get("paid_at") or st == "paid"):
            continue
        if mode == "fresh" and (r.get("last_live_check") or st not in ("deployed", "paid")):
            continue
        matched.append(r)
    return matched


@app.route("/api/search/comments/check-live", methods=["POST"])
def api_check_live_search_comments():
    """Check search comments against Reddit to find removed/deleted (or restored) ones.

    Body (either):
      { comment_ids: [1,2,3] }              — explicit id list (legacy), OR
      { filter: {mode, status?, brand_name?, search_post_id?, report_month?, subreddits?[]} }
                                            — AUTHORITATIVE: the server re-queries ALL matching
                                              comments itself (no dependence on the client's
                                              loaded/paginated list), so "All Filtered" / "Removed"
                                              truly covers every matching comment.

    Only comments that have a Reddit URL are checkable; URL-less rows (e.g. removed-before-deploy)
    are counted in `no_link_skipped` and never touched.
    """
    data = request.json or {}
    filter_ids = data.get("comment_ids")
    flt = data.get("filter") or None

    def task():
        db = Database(DB_PATH)
        db.connect()
        db.initialize()
        try:
            if flt is not None:
                # Authoritative re-query from the DB (no LIMIT) — mirrors the client's
                # lsFilterComments so the set is complete (shared helper, FU121).
                matched = _ls_filtered_search_comments(db, flt)
                to_check = [r for r in matched if (r.get("reddit_comment_url") or "").strip()]
                no_link = len(matched) - len(to_check)
                items = []
                for r in to_check:
                    items.append({
                        "id": r["id"], "source": "search_comment",
                        "reddit_comment_url": r.get("reddit_comment_url"),
                        "status": r.get("status") or "deployed",
                        "account_id": r.get("account_id"),
                        "subreddit": r.get("post_subreddit"),
                        "brand_name": r.get("brand_name"),
                    })
                result = _check_live_batch(items, db, "CHECK-LIVE-SEARCH")
                result["no_link_skipped"] = no_link
                result["considered"] = len(matched)
                return result
            # Legacy explicit-id path.
            deployed = db.get_deployed_search_comment_urls()
            if filter_ids:
                id_set = set(filter_ids)
                deployed = [d for d in deployed if d["id"] in id_set]
            for item in deployed:
                item["source"] = "search_comment"
                item.setdefault("status", "deployed")
            return _check_live_batch(deployed, db, "CHECK-LIVE-SEARCH")
        finally:
            db.close()

    tid = start_task("check-live-search", task)
    return jsonify({"task_id": tid})


@app.route("/api/check-live/logs", methods=["GET"])
def api_check_live_logs():
    db = get_db()
    try:
        limit = request.args.get("limit", 100, type=int)
        offset = request.args.get("offset", 0, type=int)
        action = request.args.get("action") or None
        source = request.args.get("source") or None
        logs = db.get_live_check_logs(limit=limit, offset=offset, action=action, source=source)
        return jsonify(logs)
    finally:
        db.close()


@app.route("/api/check-live/revert/preview", methods=["GET"])
def api_check_live_revert_preview():
    """Read-only: identify recent check-live 'runs' and (optionally)
    preview exactly what reverting a window would change. Nothing is
    modified. Use this to find the run that flipped your statuses.

    Query params:
      hours   — look-back window for the run list (default 48)
      minutes — convenience: preview reverting everything changed in the
                last N minutes
      since / until — explicit UTC 'YYYY-MM-DD HH:MM:SS' bounds to preview
      action  — repeatable; limit to 'marked_dead' and/or 'restored'
      brand   — optional brand name; scope runs + preview to one brand
    """
    db = get_db()
    try:
        hours = request.args.get("hours", 48, type=int)
        brand = request.args.get("brand") or None
        runs = db.get_check_live_log_runs(hours=hours, brand_name=brand)
        since = request.args.get("since") or None
        until = request.args.get("until") or None
        minutes = request.args.get("minutes", type=int)
        if minutes and not since:
            since = db.conn.execute(
                "SELECT datetime('now', ?)", (f"-{int(minutes)} minutes",)
            ).fetchone()[0]
        actions = request.args.getlist("action") or None
        preview = None
        if since or until:
            preview = db.revert_check_live_window(
                since=since, until=until, actions=actions,
                brand_name=brand, dry_run=True)
        return jsonify({"runs": runs, "preview": preview})
    finally:
        db.close()


@app.route("/api/check-live/revert", methods=["POST"])
def api_check_live_revert():
    """Revert a window of check-live status changes back to each row's
    prior status (from the check_live_log audit trail).

    Body: {minutes? | since?/until?, actions?, brand?, confirm?}
      - Provide `minutes` (last N minutes) OR `since`/`until`
        (UTC 'YYYY-MM-DD HH:MM:SS').
      - `actions` (optional): subset of ['marked_dead','restored'].
      - `brand` (optional): scope the revert to one brand's rows.
      - confirm must be true to APPLY; otherwise a dry-run preview is
        returned (changes nothing).
    """
    data = request.get_json() or {}
    since = data.get("since")
    until = data.get("until")
    minutes = data.get("minutes")
    actions = data.get("actions")
    brand = data.get("brand") or None
    confirm = bool(data.get("confirm"))
    db = get_db()
    try:
        if minutes and not since:
            since = db.conn.execute(
                "SELECT datetime('now', ?)", (f"-{int(minutes)} minutes",)
            ).fetchone()[0]
        if not since and not until:
            return jsonify({
                "error": "provide `minutes`, or `since`/`until` "
                         "(UTC 'YYYY-MM-DD HH:MM:SS')"
            }), 400
        report = db.revert_check_live_window(
            since=since, until=until, actions=actions,
            brand_name=brand, dry_run=not confirm)
        return jsonify(report)
    finally:
        db.close()


@app.route("/api/subreddits/<int:sid>/backfill-keywords", methods=["POST"])
def api_backfill_keywords(sid):
    def task():
        db = Database(DB_PATH)
        db.connect()
        db.initialize()
        try:
            return db.backfill_matched_keywords(sid)
        finally:
            db.close()

    tid = start_task("backfill-keywords", task)
    return jsonify({"task_id": tid})

@app.route("/api/debug/comment-dates")
def api_debug_comment_dates():
    """Read-only diagnostic: dump the raw date/status columns for a comment (regular OR search) so we can
    see which stored field drives the client 'Published' date and whether it drifted. Pass ?url=<permalink>
    or ?comment_id=<base36 id> (e.g. otdg75m)."""
    import re as _re
    url = (request.args.get("url") or "").strip()
    rid = (request.args.get("comment_id") or "").strip().lower()
    if url and not rid:
        m = (_re.search(r"/comment/([a-z0-9]+)", url)
             or _re.search(r"/comments/[a-z0-9]+/[^/]+/([a-z0-9]+)", url))
        if m:
            rid = m.group(1).lower()
    if not rid and not url:
        return jsonify({"error": "pass ?url=<permalink> or ?comment_id=<base36 id>"}), 400
    pattern = f"%{rid}%" if rid else f"%{url.split('?')[0].rstrip('/')}%"
    # Only surface date/status/id columns (whatever exists on the row).
    keep = {"id", "status", "prev_status", "posted_at", "deployed_at", "paid_at",
            "report_month", "report_added_at", "last_live_check", "created_at",
            "assigned_at", "deleted_at", "reddit_comment_url", "brand_id", "subreddit_id",
            "outcome", "replaced_at"}
    db = get_db()
    try:
        out = {}
        for tbl, kind in (("comments", "comment"), ("search_comments", "search_comment")):
            try:
                rows = db.conn.execute(
                    f"SELECT * FROM {tbl} WHERE reddit_comment_url LIKE ?", (pattern,)
                ).fetchall()
            except Exception as e:
                out[kind] = {"error": str(e)}
                continue
            out[kind] = [{k: r[k] for k in r.keys() if k in keep} for r in rows]
        # Which field the client dashboard would DISPLAY as "Published" (posted_at -> deployed_at).
        for kind in out:
            for row in (out[kind] if isinstance(out[kind], list) else []):
                row["_displayed_published_date"] = (row.get("posted_at") or row.get("deployed_at") or "")
        return jsonify({"match": rid or url, "results": out})
    finally:
        db.close()

@app.route("/api/admin/db-backup")
def api_admin_db_backup():
    """FU118 — stream a FRESH backup copy of the live DB as a download, so an off-Railway
    copy is one click away. Also kept on the volume (manual tag, newest 2 retained)."""
    try:
        path = _backup_db_now("manual")
    except Exception as e:
        return jsonify({"error": f"backup failed: {e}"}), 500
    from flask import send_file
    return send_file(path, as_attachment=True, download_name=os.path.basename(path))


@app.route("/api/admin/backfill-posted-at", methods=["POST"])
def api_backfill_posted_at_scoped():
    """FU67: backfill posted_at (real Reddit created_utc) for every currently-reported comment
    (status 'report'/'replaced') OR currently 'deployed' comment whose posted_at is NULL. Scoped by
    LIVE STATUS, not report_month (which can be mis-bucketed). Background task; poll for
    {scanned, filled, still_missing}.

    Body options:
      {"comment_id": <int>, "source": "comment"|"search_comment"} — SURGICAL: backfill exactly one
          comment, INLINE (one fetch), returns the result directly (no task polling). Guaranteed to
          hit that row regardless of its report_month.
      {"month": "YYYY-MM"} — OPTIONAL narrowing of the sweep to that report_month (deployed always
          included).
      {"client_id": <int>} — OPTIONAL: restrict the sweep + breakdown to one client's brand rows
          (numbers then match that client's dashboard).
      {"preview": true} — READ-ONLY: return only the `breakdown` (report_month histogram + per-status
          counts), no Reddit fetch, no writes — a zero-GB dry run to see where the comments actually sit.
      {} — sweep every currently-reported + deployed comment missing posted_at.

    Non-preview responses include a `breakdown` (FU68) so a single per-month run is self-diagnosing, and
    the task result carries a per-row `reasons` tally (filled / not_found / no_created_utc / bad_url)."""
    data = request.get_json(silent=True) or {}

    # --- Surgical single-comment path: inline, one fetch, immediate result. ---
    cid_one = data.get("comment_id")
    if cid_one not in (None, "", 0):
        try:
            cid_one = int(cid_one)
        except (TypeError, ValueError):
            return jsonify({"error": "comment_id must be an int"}), 400
        source_one = (data.get("source") or "comment").strip()
        if source_one not in ("comment", "search_comment"):
            return jsonify({"error": "source must be 'comment' or 'search_comment'"}), 400
        db = get_db()
        try:
            table = "comments" if source_one == "comment" else "search_comments"
            row = db.conn.execute(
                f"SELECT reddit_comment_url, posted_at FROM {table} WHERE id = ?",
                (cid_one,)).fetchone()
            if not row:
                return jsonify({"error": f"{source_one} {cid_one} not found"}), 404
            had = bool(row["posted_at"])
            url = ((row["reddit_comment_url"] or "")).strip()
            if had:
                return jsonify({"comment_id": cid_one, "source": source_one, "url": url,
                                "posted_at": row["posted_at"], "already_had": True,
                                "filled": False, "reason": "already_had"})
            # FU69: RSS-first fetch; `reason` makes the outcome visible (this field's presence also
            # confirms the FU69 build is live).
            posted_at, reason = _fetch_comment_posted_at(url)
            if posted_at:
                db.update_posted_at(cid_one, source_one, posted_at)
            resp = {"comment_id": cid_one, "source": source_one, "url": url,
                    "posted_at": posted_at, "already_had": False,
                    "filled": bool(posted_at), "reason": reason}
            if not posted_at:
                # Probe what Railway's RSS path actually returned for this comment, so a failure is
                # diagnosable (worker empty-200 vs 429 vs 200-XML-but-no-entry).
                try:
                    from bulk_deploy import classify_reddit_url as _cr
                    info = _cr(url) or {}
                    if info.get("comment_id"):
                        rel = (f"/r/{info['sub']}/comments/{info['post_id']}"
                               f"/comment/{info['comment_id']}/.rss")
                        rr = _reddit_rss_fetch(rel)
                        body = ((rr.text if rr is not None else "") or "")
                        resp["rss_debug"] = {
                            "path": rel,
                            "status": (rr.status_code if rr is not None else None),
                            "is_xml": body.lstrip().startswith("<?xml"),
                            "len": len(body),
                            "snippet": body[:200]}
                except Exception as e:
                    resp["rss_debug"] = {"error": str(e)}
            return jsonify(resp)
        finally:
            db.close()

    month = (data.get("month") or "").strip() or None
    client_id = data.get("client_id")
    try:
        client_id = int(client_id) if client_id not in (None, "", 0) else None
    except (TypeError, ValueError):
        client_id = None
    preview = bool(data.get("preview"))

    # Read-only breakdown (NO Reddit fetch) — cheap; explains where the reported comments actually sit.
    _db = get_db()
    try:
        breakdown = _db.report_posted_at_coverage(month, client_id)
    finally:
        _db.close()

    if preview:
        return jsonify({"preview": True, "month": month, "client_id": client_id,
                        "breakdown": breakdown})

    scope = (f"report_month={month} OR deployed" if month
             else "all reported (report/replaced) OR deployed")
    if client_id:
        scope += f" · client={client_id}"

    def task(_task_id=None):
        import time as _time
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            rows = bg.get_rows_missing_posted_at(month, client_id)
            scanned = len(rows)
            filled = 0
            reasons = {}        # reason -> count
            reason_examples = {}  # reason -> [ids] (first few)

            def _tally(reason, rid):
                reasons[reason] = reasons.get(reason, 0) + 1
                ex = reason_examples.setdefault(reason, [])
                if len(ex) < 5:
                    ex.append(rid)

            print(f"[backfill posted_at] scope=({scope}) missing={scanned}", flush=True)
            for i, r in enumerate(rows):
                rid, src = r["id"], r["source"]
                url = (r["reddit_comment_url"] or "").strip()
                # FU69: RSS-first (Reddit .json comment API is 403'd); reason ∈ filled/bad_url/
                # not_found/no_created_utc.
                posted_at, reason = _fetch_comment_posted_at(url)
                if posted_at:
                    bg.update_posted_at(rid, src, posted_at)
                    filled += 1
                _tally(reason, rid)
                if _task_id:
                    try:
                        bg.update_task_progress(_task_id, {"checked": i + 1, "total": scanned,
                                                           "filled": filled})
                    except Exception:
                        pass
                _time.sleep(0.3)  # pace Reddit / conserve residential GB
            print(f"[backfill posted_at] done scanned={scanned} filled={filled} reasons={reasons}",
                  flush=True)
            return {"month": month, "client_id": client_id, "scope": scope,
                    "scanned": scanned, "filled": filled, "still_missing": scanned - filled,
                    "reasons": reasons, "reason_examples": reason_examples,
                    "breakdown": breakdown}
        finally:
            bg.close()

    return jsonify({"task_id": start_task("backfill_posted_at", task, pass_task_id=True),
                    "breakdown": breakdown})

@app.route("/api/admin/recompute-removed-replace", methods=["POST"])
def api_recompute_removed_replace():
    """FU76: retroactively correct comments ALREADY marked 'removed' that should be 'replace' — a removal
    within 14 days of publish that got stamped 'removed' because posted_at was NULL at detection (the JSON
    date API 403s on cloud IPs). These rows are stuck: Check-Live won't re-touch a 'removed' row, the
    posted_at backfill skips 'removed', and reconcile_replace_window can't anchor a NULL posted_at. For each
    'removed'/'replace' row in scope this fills posted_at from RSS (best-effort), recomputes the 14-day
    verdict, and PROMOTES 'removed'→'replace' when it's genuinely within the window. Promote-only: a
    genuinely-old removal (≥14d, or no fetchable date) stays 'removed'; a prev_status='replaced' row (FU74
    failed replacement) is never touched.

    Body:
      {"comment_id": <int>, "source": "comment"|"search_comment"} — SURGICAL single, inline, immediate result.
      {"month": "YYYY-MM"}   — narrow the sweep to that report_month.
      {"client_id": <int>}   — restrict to one client's brand rows (matches their dashboard).
      {"preview": true}      — READ-ONLY scope counts (removed/replace in scope), no fetch, no writes.
      {}                     — sweep every removed/replace row with a URL.
    """
    data = request.get_json(silent=True) or {}

    # --- Surgical single-comment path: inline, immediate result. ---
    cid_one = data.get("comment_id")
    if cid_one not in (None, "", 0):
        try:
            cid_one = int(cid_one)
        except (TypeError, ValueError):
            return jsonify({"error": "comment_id must be an int"}), 400
        source_one = (data.get("source") or "search_comment").strip()
        if source_one not in ("comment", "search_comment"):
            return jsonify({"error": "source must be 'comment' or 'search_comment'"}), 400
        db = get_db()
        try:
            table = "comments" if source_one == "comment" else "search_comments"
            row = db.conn.execute(
                f"SELECT status, prev_status, reddit_comment_url, posted_at FROM {table} WHERE id = ?",
                (cid_one,)).fetchone()
            if not row:
                return jsonify({"error": f"{source_one} {cid_one} not found"}), 404
            status = row["status"]
            url = (row["reddit_comment_url"] or "").strip()
            if status not in ("removed", "replace"):
                return jsonify({"comment_id": cid_one, "source": source_one, "url": url,
                                "old_status": status, "changed": False, "reason": "not_removed_or_replace"})
            posted_at = row["posted_at"]
            if not posted_at and url:
                posted_at, _r = _fetch_comment_posted_at(url)   # RSS-first (FU69)
                if posted_at:
                    db.update_posted_at(cid_one, source_one, posted_at)
            if (row["prev_status"] or "") == "replaced":
                return jsonify({"comment_id": cid_one, "source": source_one, "url": url,
                                "old_status": status, "new_status": status, "changed": False,
                                "posted_at": posted_at, "reason": "skipped_prev_replaced"})
            verdict = (db._choose_removed_status(cid_one) if source_one == "comment"
                       else db._choose_removed_status_search(cid_one))
            new_status, reason = status, "kept_replace"
            if status == "removed":
                if verdict == "replace":
                    db.reclassify_removed_replace(cid_one, source_one, "replace")
                    new_status, reason = "replace", "promoted_to_replace"
                else:
                    reason = "stays_removed" if posted_at else "stays_removed_no_date"
            return jsonify({"comment_id": cid_one, "source": source_one, "url": url,
                            "old_status": status, "new_status": new_status,
                            "changed": new_status != status, "posted_at": posted_at, "reason": reason})
        finally:
            db.close()

    month = (data.get("month") or "").strip() or None
    client_id = data.get("client_id")
    try:
        client_id = int(client_id) if client_id not in (None, "", 0) else None
    except (TypeError, ValueError):
        client_id = None
    preview = bool(data.get("preview"))

    # Read-only scope counts (no Reddit fetch) — how many removed/replace rows the run would touch.
    _db = get_db()
    try:
        scope_rows = _db.get_removed_replace_rows(month, client_id)
    finally:
        _db.close()
    scope_counts = {"total": len(scope_rows),
                    "removed": sum(1 for r in scope_rows if r["status"] == "removed"),
                    "replace": sum(1 for r in scope_rows if r["status"] == "replace")}

    if preview:
        return jsonify({"preview": True, "month": month, "client_id": client_id,
                        "scope_counts": scope_counts})

    scope = (f"report_month={month}" if month else "all removed/replace")
    if client_id:
        scope += f" · client={client_id}"

    def task(_task_id=None):
        import time as _time
        bg = Database(DB_PATH)
        bg.connect()
        bg.initialize()
        try:
            rows = bg.get_removed_replace_rows(month, client_id)
            scanned = len(rows)
            filled = 0
            promoted = 0
            reasons = {}
            reason_examples = {}

            def _tally(reason, rid):
                reasons[reason] = reasons.get(reason, 0) + 1
                ex = reason_examples.setdefault(reason, [])
                if len(ex) < 5:
                    ex.append(rid)

            print(f"[recompute removed/replace] scope=({scope}) rows={scanned}", flush=True)
            for i, r in enumerate(rows):
                rid, src, status = r["id"], r["source"], r["status"]
                url = (r["reddit_comment_url"] or "").strip()
                posted_at = r["posted_at"]
                if not posted_at and url:
                    posted_at, _r = _fetch_comment_posted_at(url)   # RSS-first
                    if posted_at:
                        bg.update_posted_at(rid, src, posted_at)
                        filled += 1
                if (r.get("prev_status") or "") == "replaced":
                    _tally("skipped_prev_replaced", rid)            # FU74 failed replacement — never touch
                elif status == "replace":
                    _tally("kept_replace", rid)                     # promote-only: leave existing 'replace'
                else:  # currently 'removed' → recompute the 14-day verdict
                    verdict = (bg._choose_removed_status(rid) if src == "comment"
                               else bg._choose_removed_status_search(rid))
                    if verdict == "replace":
                        bg.reclassify_removed_replace(rid, src, "replace")
                        promoted += 1
                        _tally("promoted_to_replace", rid)
                    else:
                        _tally("stays_removed" if posted_at else "stays_removed_no_date", rid)
                if _task_id:
                    try:
                        bg.update_task_progress(_task_id, {"checked": i + 1, "total": scanned,
                                                           "filled": filled, "promoted": promoted})
                    except Exception:
                        pass
                _time.sleep(0.3)  # pace Reddit / conserve residential GB
            print(f"[recompute removed/replace] done scanned={scanned} filled={filled} "
                  f"promoted={promoted} reasons={reasons}", flush=True)
            return {"month": month, "client_id": client_id, "scope": scope,
                    "scanned": scanned, "filled": filled, "promoted": promoted,
                    "reasons": reasons, "reason_examples": reason_examples,
                    "scope_counts": scope_counts}
        finally:
            bg.close()

    return jsonify({"task_id": start_task("recompute_removed_replace", task, pass_task_id=True),
                    "scope_counts": scope_counts})

@app.route("/api/brands/all")
def api_all_brands():
    db = get_db()
    try:
        return jsonify(db.get_all_brands())
    finally:
        db.close()

@app.route("/api/brands/<int:bid>/deployed-comments")
def api_brand_deployed_comments(bid):
    db = get_db()
    try:
        return jsonify(db.get_deployed_comments_by_brand(brand_id=bid))
    finally:
        db.close()

@app.route("/api/calendar/events")
def api_calendar_events():
    """Get unified calendar events: published posts + assigned/deployed comments."""
    db = get_db()
    try:
        events = db.get_calendar_events(
            date_from=request.args.get("date_from"),
            date_to=request.args.get("date_to"),
            brand_id=request.args.get("brand_id") or None,
            subreddit_id=request.args.get("subreddit_id") or None,
            account_id=request.args.get("account_id") or None,
            status=request.args.get("status") or None,
            event_type=request.args.get("event_type") or None,
            ref=request.args.get("ref") or None,
        )
        return jsonify(events)
    finally:
        db.close()

@app.route("/api/calendar/account-summary")
def api_calendar_account_summary():
    """Get per-account counts for a given date."""
    date = request.args.get("date")
    if not date:
        return jsonify([])
    db = get_db()
    try:
        return jsonify(db.get_calendar_account_summary(
            date=date,
            brand_id=request.args.get("brand_id") or None,
            subreddit_id=request.args.get("subreddit_id") or None,
            ref=request.args.get("ref") or None,
        ))
    finally:
        db.close()

@app.route("/api/resolve-share-url", methods=["POST"])
def api_resolve_share_url():
    """Resolve a Reddit /s/ share URL to canonical URL server-side."""
    import requests as _requests
    url = (request.json or {}).get("url", "")
    if not url or "/s/" not in url:
        return jsonify({"error": "Not a share URL"}), 400
    try:
        resp = _requests.get(url, allow_redirects=True, timeout=10, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        })
        resolved = resp.url.split("?")[0].rstrip("/")
        if "/comments/" in resolved:
            return jsonify({"resolved": resolved})
        # Reddit may have returned the page HTML — try to extract canonical URL from it
        import re
        match = re.search(r'<link rel="canonical" href="(https://www\.reddit\.com/r/[^"]+)"', resp.text[:5000])
        if match:
            canonical = match.group(1).split("?")[0].rstrip("/")
            return jsonify({"resolved": canonical})
        return jsonify({"error": "Could not resolve", "final_url": resolved}), 422
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/comments/live-stats", methods=["POST"])
def api_comments_live_stats():
    """Fetch live Reddit stats (upvotes, replies) for a list of comment URLs.

    Mirrors the robustness of _check_live_batch:
    - Resolves /s/ share-URLs through the proxy (or HEAD-redirect fallback).
    - Strips every common Reddit subdomain (www / old / new / np / m).
    - Treats 404 as removed, retries 429 / 5xx once with backoff, surfaces 403,
      handles HTML-instead-of-JSON responses gracefully.
    - Per-cid liveness lets the CSV exporter distinguish "removed" / "rate-
      limited" / "fetch-failed" so missing rows are explainable.
    """
    import time as _time
    import re as _re
    import requests as _requests

    data = request.json or {}
    urls = data.get("urls", [])  # list of {id, reddit_comment_url}

    def _resolve_share(short_url):
        """Best-effort resolution of an /s/ share link to its /comments/ URL."""
        proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
        s_path = _re.sub(r'^https?://[^/]+', '', short_url)
        try:
            if proxy:
                r = _requests.get(f"{proxy.rstrip('/')}/resolve{s_path}", timeout=15)
                resolved = (r.json().get("url") or "").split("?")[0].rstrip("/")
            else:
                r = _requests.head(short_url, headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                }, allow_redirects=True, timeout=15)
                resolved = r.url.split("?")[0].rstrip("/")
            return resolved if "/comments/" in resolved else ""
        except Exception:
            return ""

    def _parse_comment_body(rdata):
        """Pull (score, author, num_replies, permalink, created_utc, liveness)
        out of a Reddit comment JSON response. Returns None if the response
        doesn't contain a t1 (comment) child."""
        if not isinstance(rdata, list) or len(rdata) < 2:
            return None
        children = rdata[1].get("data", {}).get("children", [])
        for child in children:
            if child.get("kind") != "t1":
                continue
            cd = child.get("data", {})
            replies_obj = cd.get("replies", "")
            num_replies = 0
            if isinstance(replies_obj, dict):
                num_replies = len(replies_obj.get("data", {}).get("children", []))
            body_text = cd.get("body", "")
            is_removed = body_text in ("[deleted]", "[removed]")
            return {
                "score": cd.get("score", 0),
                "author": cd.get("author", ""),
                "num_replies": num_replies,
                "permalink": cd.get("permalink", ""),
                "created_utc": cd.get("created_utc", 0),
                "liveness": "removed" if is_removed else "live",
            }
        return None

    def _fetch_one(json_path, attempt=1):
        """Single fetch with one retry on 429/5xx/timeout."""
        try:
            resp = _reddit_get(json_path, timeout=15)
        except Exception as e:
            if attempt < 2:
                _time.sleep(3)
                return _fetch_one(json_path, attempt + 1)
            return {"error": "fetch_exception", "detail": str(e)}

        sc = resp.status_code
        if sc == 200:
            try:
                return {"data": resp.json()}
            except Exception:
                return {"error": "non_json"}
        if sc == 404:
            return {"removed": True}
        if sc == 403:
            return {"error": "forbidden"}
        if sc == 429 or sc >= 500:
            if attempt < 2:
                _time.sleep(5)
                return _fetch_one(json_path, attempt + 1)
            return {"error": "rate_limited" if sc == 429 else f"http_{sc}"}
        return {"error": f"http_{sc}"}

    def task():
        results = {}
        total = len(urls)
        # Piggy-back: every time we successfully resolve a comment's
        # created_utc, we also patch posted_at on the DB row. Cheap
        # — same JSON we already parsed, one extra UPDATE per row.
        # Opened once per task; closed in `finally`.
        bg_db = Database(DB_PATH)
        try:
            bg_db.connect()
            bg_db.initialize()
        except Exception as e:
            print(f"[LIVE-STATS] bg db open failed: {e}", flush=True)
            bg_db = None
        try:
            for i, item in enumerate(urls):
                cid = item.get("id")
                url = (item.get("reddit_comment_url") or "").strip()
                key = str(cid)
                if not url:
                    results[key] = {"liveness": "no_url"}
                    continue

                clean = url.split("?")[0].rstrip("/")
                if "/s/" in clean:
                    resolved = _resolve_share(clean)
                    if not resolved:
                        results[key] = {"liveness": "share_unresolved"}
                        _time.sleep(1)
                        continue
                    clean = resolved

                if "/comment/" not in clean and "/comments/" not in clean:
                    results[key] = {"liveness": "bad_url"}
                    continue

                # Strip every common Reddit subdomain (was hardcoded www only)
                path = _re.sub(r'^https?://(?:www\.|old\.|new\.|np\.|m\.)?reddit\.com', '', clean)
                if not path.startswith('/'):
                    results[key] = {"liveness": "bad_url"}
                    continue
                json_path = path + ".json"

                res = _fetch_one(json_path)
                if "removed" in res:
                    results[key] = {
                        "score": 0, "author": "", "num_replies": 0,
                        "permalink": "", "created_utc": 0,
                        "liveness": "removed",
                    }
                elif "data" in res:
                    parsed = _parse_comment_body(res["data"])
                    if parsed:
                        results[key] = parsed
                        # Piggy-back the posted_at backfill — only when
                        # the parsed `created_utc` is a real value and
                        # the row in the DB still has NULL posted_at.
                        try:
                            from bulk_deploy import _utc_seconds_to_iso
                            posted_at = _utc_seconds_to_iso(parsed.get("created_utc"))
                            if posted_at and bg_db and cid:
                                bg_db.update_posted_at_by_id_url(cid, url, posted_at)
                        except Exception as bg_err:
                            print(f"[LIVE-STATS] posted_at piggy-back error cid={cid}: {bg_err}", flush=True)
                        # Persist the engagement numbers so the client
                        # portal dashboard / CSV can render them without
                        # re-hitting Reddit. id might be a source-prefixed
                        # string for some callers — guard with int().
                        try:
                            int_cid = int(cid) if isinstance(cid, (int, str)) and str(cid).isdigit() else None
                            if int_cid and bg_db:
                                bg_db.update_live_stats_by_id_url(
                                    int_cid, url,
                                    parsed.get("score"),
                                    parsed.get("num_replies"),
                                )
                        except Exception as bg_err:
                            print(f"[LIVE-STATS] persist error cid={cid}: {bg_err}", flush=True)
                    else:
                        results[key] = {"liveness": "no_comment_in_response"}
                else:
                    # error case — record it so the caller knows why this row is empty
                    results[key] = {"liveness": res.get("error") or "fetch_failed"}

                # Modest pacing — _reddit_get is already proxied; 1s/req is safe.
                # Bump to 3s after a transient error to be polite.
                _time.sleep(3 if "error" in res else 1)
            print(f"[LIVE-STATS] processed {total} url(s); successes={sum(1 for v in results.values() if v.get('liveness') == 'live')}", flush=True)
            return results
        finally:
            if bg_db:
                try:
                    bg_db.close()
                except Exception:
                    pass

    tid = start_task("live-stats", task)
    return jsonify({"task_id": tid})


@app.route("/api/comments/reconcile-replace-window", methods=["POST"])
def api_reconcile_replace_window():
    """One-shot: walk every 'removed' row whose anchor timestamp
    (posted_at, falling back to deployed_at) falls inside the
    14-day replace window and flip it to 'replace'.

    Useful when 'replace' was introduced after some comments were
    already auto-marked 'removed' — those rows otherwise stay in
    'removed' forever since the chooser only runs at detection time.

    Body: optional {"days": <int>} to override the default window.
    Returns counts per table.
    """
    data = request.get_json(silent=True) or {}
    days = int(data["days"]) if data.get("days") else None
    db = get_db()
    try:
        promoted = db.reconcile_replace_window(days=days)
    finally:
        db.close()
    return jsonify({"ok": True, "promoted": promoted})


@app.route("/api/comments/replace-window-diagnose", methods=["GET"])
def api_replace_window_diagnose():
    """Diagnostic: list every 'removed' comment + the timestamps the
    chooser would inspect, plus days-since-publish and what the
    chooser WOULD pick if re-run right now. Use this when an admin
    thinks a removed row should be Replace but reconcile didn't
    promote it — the row's posted_at / deployed_at / created_at
    will reveal why.

    Query params:
      ?source=comment|search_comment  (default: comment — HQ pipeline)
      ?days=<int>                     (default: 14)
      ?limit=<int>                    (default: 50)
    """
    from datetime import datetime, timedelta
    src = (request.args.get("source") or "comment").strip().lower()
    if src not in ("comment", "search_comment"):
        return jsonify({"error": "source must be 'comment' or 'search_comment'"}), 400
    days = int(request.args.get("days") or 14)
    limit = int(request.args.get("limit") or 50)
    table = "comments" if src == "comment" else "search_comments"
    db = get_db()
    try:
        rows = db.conn.execute(
            f"""SELECT id, status, posted_at, deployed_at, created_at,
                       reddit_comment_url
                  FROM {table}
                 WHERE status = 'removed'
                 ORDER BY id DESC
                 LIMIT ?""",
            (limit,)
        ).fetchall()
        now = datetime.utcnow()
        out = []
        for r in rows:
            anchor = r["posted_at"] or r["deployed_at"]
            anchor_days = None
            chooser_pick = "removed"
            if anchor:
                try:
                    s = str(anchor).replace("T", " ").split(".")[0].strip()
                    ts = datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
                    delta = now - ts
                    anchor_days = round(delta.total_seconds() / 86400.0, 2)
                    if delta.total_seconds() < 0 or delta.days < days:
                        chooser_pick = "replace"
                except Exception:
                    pass
            out.append({
                "id": r["id"],
                "url": r["reddit_comment_url"],
                "posted_at": r["posted_at"],
                "deployed_at": r["deployed_at"],
                "created_at": r["created_at"],
                "anchor_used": "posted_at" if r["posted_at"] else ("deployed_at" if r["deployed_at"] else None),
                "days_since_anchor": anchor_days,
                "chooser_would_pick": chooser_pick,
            })
        return jsonify({
            "ok": True,
            "source": src,
            "window_days": days,
            "count": len(out),
            "rows": out,
        })
    finally:
        db.close()


@app.route("/api/comments/refresh-replace-window", methods=["POST"])
def api_refresh_replace_window():
    """One-shot: backfill posted_at from Reddit for every 'removed'
    row that's missing it (and has a Reddit URL), then run reconcile.

    This is the "stronger" version of reconcile-replace-window — it
    closes the gap where a comment is genuinely within 14 days of
    publish on Reddit but our DB never persisted posted_at (so the
    chooser fell back to deployed_at or defaulted to 'removed').

    Body: optional {"days": <int>, "limit": <int>} — limit caps the
    Reddit fetch fan-out (default 200) to keep one run bounded.
    Returns counts per table.
    """
    from bulk_deploy import fetch_reddit_comment_meta
    data = request.get_json(silent=True) or {}
    days = int(data["days"]) if data.get("days") else None
    limit = int(data.get("limit", 200))
    db = get_db()
    backfilled = {"comments": 0, "search_comments": 0}
    try:
        for table, key in [("comments", "comments"),
                           ("search_comments", "search_comments")]:
            rows = db.conn.execute(
                f"""SELECT id, reddit_comment_url FROM {table}
                     WHERE status = 'removed'
                       AND posted_at IS NULL
                       AND TRIM(COALESCE(reddit_comment_url, '')) != ''
                     ORDER BY id DESC
                     LIMIT ?""",
                (limit,)
            ).fetchall()
            for r in rows:
                try:
                    meta = fetch_reddit_comment_meta(
                        r["reddit_comment_url"], reddit_get=_reddit_get_json
                    )
                    posted_at = meta.get("posted_at") if meta else None
                    if posted_at:
                        db.update_posted_at(r["id"], key, posted_at)
                        backfilled[key] += 1
                except Exception as e:
                    print(f"[refresh-replace] {key} #{r['id']}: backfill failed: {e}", flush=True)
                    continue
        promoted = db.reconcile_replace_window(days=days)
    finally:
        db.close()
    return jsonify({"ok": True, "backfilled": backfilled, "promoted": promoted})


@app.route("/api/comments/backfill-posted-at", methods=["POST"])
def api_backfill_posted_at():
    """Walk deployed comments missing `posted_at` and fetch Reddit's
    `created_utc` for each, writing it into the row.

    Body: {"brand_id"?: int, "subreddit_id"?: int}. Optional filters.
    Returns {"task_id": "..."} immediately; client polls
    GET /api/tasks/<task_id>.

    Idempotent — only touches rows that still have NULL `posted_at`.
    Re-running after a partial network blip picks up where it left off.
    """
    import time as _time
    data = request.get_json() or {}
    brand_id = data.get("brand_id")
    subreddit_id = data.get("subreddit_id")

    def task(_task_id=None):
        from bulk_deploy import fetch_reddit_comment_meta
        bg_db = Database(DB_PATH)
        bg_db.connect()
        bg_db.initialize()
        try:
            rows = bg_db.list_deployed_missing_posted_at(
                brand_id=brand_id, subreddit_id=subreddit_id, limit=2000,
            )
            total = len(rows)
            progress = {"total": total, "processed": 0,
                        "updated": 0, "failed": 0, "results": []}
            print(f"[BACKFILL-POSTED-AT] {total} rows to process "
                  f"(brand_id={brand_id}, subreddit_id={subreddit_id})", flush=True)
            for row in rows:
                cid = row["id"]
                kind = row["kind"]
                url = row["reddit_comment_url"]
                try:
                    meta = fetch_reddit_comment_meta(url, reddit_get=_reddit_get_json)
                    posted_at = meta.get("posted_at")
                except Exception as e:
                    posted_at = None
                    print(f"[BACKFILL-POSTED-AT] cid={cid} fetch error: {e}", flush=True)
                if posted_at:
                    try:
                        bg_db.update_posted_at(cid, kind, posted_at)
                        progress["updated"] += 1
                        progress["results"].append({
                            "id": cid, "kind": kind, "posted_at": posted_at,
                            "action": "updated",
                        })
                    except Exception as e:
                        progress["failed"] += 1
                        progress["results"].append({
                            "id": cid, "kind": kind,
                            "action": "error", "reason": str(e),
                        })
                else:
                    progress["failed"] += 1
                    progress["results"].append({
                        "id": cid, "kind": kind,
                        "action": "no_match",
                        "reason": "no created_utc in reddit response",
                    })
                progress["processed"] += 1
                if _task_id:
                    try:
                        bg_db.update_task_progress(_task_id, json.dumps(progress))
                    except Exception:
                        pass
                # Pacing — same shape as live-stats / check-live: 1s
                # per call, longer after a miss.
                _time.sleep(1 if posted_at else 2)
            return progress
        finally:
            try:
                bg_db.close()
            except Exception:
                pass

    tid = start_task("backfill-posted-at", task, pass_task_id=True)
    return jsonify({"task_id": tid})

@app.route("/api/comments/<int:cid>")
def api_get_comment(cid):
    db = get_db()
    try:
        comment = db.get_comment(cid)
        if not comment:
            return jsonify({"error": "Not found"}), 404
        return jsonify(comment)
    finally:
        db.close()

@app.route("/api/comments/<int:cid>", methods=["DELETE"])
def api_delete_comment(cid):
    db = get_db()
    try:
        db.delete_comment(cid)
        return jsonify({"ok": True})
    finally:
        db.close()

# ---------------------------------------------------------------------------
# API: Analytics
# ---------------------------------------------------------------------------

@app.route("/api/subreddits/<int:sid>/storylines")
def api_storylines(sid):
    db = get_db()
    try:
        return jsonify(db.get_storyline_distribution(sid))
    finally:
        db.close()

@app.route("/api/subreddits/<int:sid>/schedule")
def api_schedule(sid):
    db = get_db()
    try:
        schedule = db.get_schedule_status(sid)
        # Convert int keys to strings for JSON
        return jsonify({str(k): v for k, v in schedule.items()})
    finally:
        db.close()

@app.route("/api/brands/<name>/performance")
def api_brand_performance(name):
    db = get_db()
    try:
        mention = db.get_brand_mention_ratio(brand_name=name)
        personas = db.get_persona_distribution(brand_name=name)
        total_posts = len(db.get_all_post_titles_for_brand(name))
        return jsonify({
            "brand_name": name,
            "total_posts": total_posts,
            "mention_ratio": mention,
            "personas": personas,
        })
    finally:
        db.close()

@app.route("/api/subreddits/<int:sid>/health")
def api_content_health(sid):
    db = get_db()
    try:
        sub = db.get_subreddit(sid)
        if not sub:
            return jsonify({"error": "Not found"}), 404

        all_comments = [dict(r) for r in db.conn.execute(
            """SELECT c.* FROM comments c
               JOIN posts p ON c.post_id = p.id
               WHERE p.subreddit_id = ?""",
            (sid,)
        ).fetchall()]

        if not all_comments:
            return jsonify({
                "total_comments": 0,
                "duplicate_openings": [],
                "max_consecutive_persona": 0,
                "low_quality": [],
                "avg_length": 0,
                "brand_placement": {"early": 0, "mid": 0, "late": 0},
            })

        # Duplicate openings
        from collections import Counter
        openings = [" ".join(c["body"].split()[:5]).lower() for c in all_comments]
        opening_counts = Counter(openings)
        dupes = [{"text": o, "count": cnt} for o, cnt in opening_counts.items() if cnt > 1]

        # Consecutive persona runs
        personas_seq = [c.get("persona_id", "") for c in all_comments if c.get("persona_id")]
        max_consecutive = 1
        current_run = 1
        for i in range(1, len(personas_seq)):
            if personas_seq[i] == personas_seq[i - 1]:
                current_run += 1
                max_consecutive = max(max_consecutive, current_run)
            else:
                current_run = 1

        # Low quality
        low_quality = []
        for c in all_comments:
            if c.get("validation_score") and c["validation_score"] < 6:
                low_quality.append({
                    "id": c["id"],
                    "score": c["validation_score"],
                    "preview": c["body"][:80],
                })

        # Average length
        lengths = [len(c["body"].split()) for c in all_comments]
        avg_len = sum(lengths) / len(lengths) if lengths else 0

        # Brand placement
        brand_comments = [c for c in all_comments if c.get("mentions_brand")]
        brands = db.list_brands(sid)
        placements = {"early": 0, "mid": 0, "late": 0}
        for c in brand_comments:
            body = c["body"].lower()
            total_len = len(body)
            for b in brands:
                pos = body.find(b["name"].lower())
                if pos >= 0:
                    rel = pos / total_len if total_len > 0 else 0.5
                    if rel < 0.33:
                        placements["early"] += 1
                    elif rel < 0.66:
                        placements["mid"] += 1
                    else:
                        placements["late"] += 1
                    break

        return jsonify({
            "total_comments": len(all_comments),
            "duplicate_openings": dupes[:5],
            "max_consecutive_persona": max_consecutive,
            "low_quality": low_quality[:5],
            "avg_length": round(avg_len),
            "brand_placement": placements,
        })
    finally:
        db.close()

# ---------------------------------------------------------------------------
# API: Brand auto-analysis from website
# ---------------------------------------------------------------------------

@app.route("/api/analyze-brand", methods=["POST"])
def api_analyze_brand():
    data = request.json

    def task():
        db, claude, _, _, comment_gen = make_generators()
        try:
            domain = data.get("domain_url", "")
            if not domain:
                raise ValueError("domain_url is required")
            result = comment_gen.extract_brand_info(domain)
            if not result:
                raise ValueError(f"Could not extract brand info from {domain}")
            return result
        finally:
            db.close()

    tid = start_task("analyze-brand", task)
    return jsonify({"task_id": tid})

# ---------------------------------------------------------------------------
# API: Generation (background tasks)
# ---------------------------------------------------------------------------

@app.route("/api/generate/subreddit-names", methods=["POST"])
def api_gen_subreddit_names():
    data = request.json

    def task():
        db, claude, sub_gen, _, _ = make_generators()
        try:
            names = data.get("brand_names", [])
            contexts = data.get("brand_contexts", [])
            count = data.get("count", 5)
            return sub_gen.generate_names(names, contexts, count)
        finally:
            db.close()

    tid = start_task("subreddit-names", task)
    return jsonify({"task_id": tid})

@app.route("/api/generate/subreddit-info", methods=["POST"])
def api_gen_subreddit_info():
    data = request.json

    def task():
        db, claude, sub_gen, _, _ = make_generators()
        try:
            return sub_gen.generate_subreddit_info(data["name"], data["domain"])
        finally:
            db.close()

    tid = start_task("subreddit-info", task)
    return jsonify({"task_id": tid})

@app.route("/api/generate/welcome-post", methods=["POST"])
def api_gen_welcome_post():
    data = request.json

    def task():
        db, claude, _, post_gen, _ = make_generators()
        try:
            sub = db.get_subreddit(data["subreddit_id"])
            if not sub:
                raise ValueError("Subreddit not found")
            post = post_gen.generate_welcome_post(sub)
            if not post:
                raise ValueError("Failed to generate welcome post")
            return {"id": post["id"], "title": post["title"]}
        finally:
            db.close()

    tid = start_task("welcome-post", task)
    return jsonify({"task_id": tid})

@app.route("/api/generate/posts", methods=["POST"])
def api_gen_posts():
    from config import POST_BATCH_SIZES
    data = request.json
    count = int(data.get("count", 3))
    if count not in POST_BATCH_SIZES:
        return jsonify({
            "error": f"count must be one of {list(POST_BATCH_SIZES)} (GEO batches are "
                     f"strict 1:1:1 commercial/comparison/informational)"
        }), 400

    def task():
        db, claude, _, post_gen, _ = make_generators()
        try:
            sub = db.get_subreddit(data["subreddit_id"])
            # Support multi-brand: brand_ids list OR single brand_id
            brand_ids = data.get("brand_ids") or ([data["brand_id"]] if data.get("brand_id") else [])
            brands = [db.get_brand(bid) for bid in brand_ids]
            brands = [b for b in brands if b]  # filter None
            if not sub or not brands:
                raise ValueError("Subreddit or brand(s) not found")
            posts = post_gen.generate_posts(
                sub, brands, count,
                follow_persona=bool(data.get("follow_persona")),
                persona=data.get("persona"),
            )
            return [
                {
                    "id": p["id"],
                    "title": p["title"],
                    "storyline": p.get("storyline", ""),
                    "intent": p.get("intent") or "",
                }
                for p in posts
            ]
        finally:
            db.close()

    tid = start_task("posts", task, dedup_key=f"posts:{data.get('subreddit_id')}:{sorted(data.get('brand_ids') or [])}:{count}:{data.get('seed') or ''}")
    return jsonify({"task_id": tid})

@app.route("/api/generate/filler-posts", methods=["POST"])
def api_gen_filler_posts():
    data = request.json

    def task():
        db, claude, _, post_gen, _ = make_generators()
        try:
            sub = db.get_subreddit(data["subreddit_id"])
            if not sub:
                raise ValueError("Subreddit not found")
            posts = post_gen.generate_filler_posts(sub, data.get("count", 3))
            return [{"id": p["id"], "title": p["title"]} for p in posts]
        finally:
            db.close()

    tid = start_task("filler-posts", task, dedup_key=f"filler:{data.get('subreddit_id')}:{data.get('count', 3)}")
    return jsonify({"task_id": tid})


# ---------------------------------------------------------------------------
# Live Subreddits — generate posts targeting a brand's saved sub list
# ---------------------------------------------------------------------------

# Module-level cache for subreddit-fit checks: {(brand_id, sub_name_lower): (ts, dict)}
_LIVE_SUB_FIT_CACHE = {}
_LIVE_SUB_FIT_TTL = 24 * 3600  # 24h

def _normalize_sub_name(name):
    """Strip r/ prefix and trailing slashes, lowercased."""
    s = (name or "").strip()
    if s.lower().startswith("r/"):
        s = s[2:]
    return s.strip("/").lower()


def _brand_search_subs(brand):
    """Parse the brand's search_subreddits JSON list. Returns lowercase names."""
    raw = brand.get("search_subreddits") if brand else None
    if not raw:
        return []
    try:
        items = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(items, list):
            return []
        return [_normalize_sub_name(s) for s in items if str(s).strip()]
    except Exception:
        return []


def _check_subreddit_fit(brand, sub_name):
    """Ask Claude whether the brand's typical posts would fit r/<sub_name>.

    Pulls top 25 posts of the sub for 1-month window via the Reddit proxy,
    sends the title list + brand context to Claude, returns
    {fits: bool, reason: str, sample_titles: [...]}. Cached 24h per
    (brand_id, sub) so repeat clicks don't burn tokens.
    """
    bid = brand["id"]
    sname = _normalize_sub_name(sub_name)
    key = (bid, sname)
    import time as _time
    now = _time.time()
    cached = _LIVE_SUB_FIT_CACHE.get(key)
    if cached and (now - cached[0]) < _LIVE_SUB_FIT_TTL:
        return cached[1]

    titles = []
    try:
        resp = _reddit_get(f"/r/{sname}/top.json?limit=25&t=month", timeout=15)
        if resp.status_code == 200:
            jd = resp.json()
            for ch in jd.get("data", {}).get("children", []):
                t = ch.get("data", {}).get("title")
                if t:
                    titles.append(t)
    except Exception as e:
        print(f"[LIVE-FIT] fetch error r/{sname}: {e}", flush=True)

    if not titles:
        # Can't fetch — be permissive. Don't block; flag it.
        result = {"fits": True, "reason": "Could not fetch top posts; skipping fit check.", "sample_titles": []}
        _LIVE_SUB_FIT_CACHE[key] = (now, result)
        return result

    sample = "\n".join(f"  - {t}" for t in titles[:25])
    brand_ctx = (brand.get("context") or "").strip()[:1500]
    prompt = f"""You are checking whether posts about a brand's domain would fit on a specific subreddit.

BRAND CONTEXT (what the brand does / who it's for):
\"\"\"{brand_ctx or brand.get('name', '')}\"\"\"

TARGET SUBREDDIT: r/{sname}

TOP POSTS RECENTLY ON r/{sname} (sample of what the community actually posts):
{sample}

Decide whether posts about THIS BRAND'S domain would naturally fit r/{sname}.
- "fits" = true means a long-tail user query about the brand's category would be on-topic
  for this sub and likely get a useful response (not "wrong sub, try X" replies).
- "fits" = false means the sub is clearly off-topic for this brand (different field /
  audience), AND posting there would feel forced or get redirected.

Be lenient on close-but-different subs (a fitness brand on r/cooking is OFF; a fitness brand
on r/loseit is FINE). Only refuse on clearly mismatched pairs.

Return JSON only:
{{"fits": true|false, "reason": "one short sentence"}}"""
    try:
        from generators.base import ClaudeClient
        claude = ClaudeClient(ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", ""))
        out = claude.call(prompt, max_tokens=300, temperature=0.2)
        if isinstance(out, dict) and "fits" in out:
            result = {
                "fits": bool(out.get("fits")),
                "reason": str(out.get("reason") or ""),
                "sample_titles": titles[:10],
            }
        else:
            result = {"fits": True, "reason": "Fit check inconclusive; allowing.", "sample_titles": titles[:10]}
    except Exception as e:
        print(f"[LIVE-FIT] LLM error: {e}", flush=True)
        result = {"fits": True, "reason": f"Fit check failed: {e}", "sample_titles": titles[:10]}
    _LIVE_SUB_FIT_CACHE[key] = (now, result)
    return result


def _title_similarity(a, b):
    """Token-set ratio in [0,1] — a cheap stand-in for fuzzy matching."""
    import re as _re
    def _tokens(s):
        return set(_re.findall(r"[a-z0-9]+", (s or "").lower()))
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def _live_reddit_dup(sub_name, candidate_title, sim_threshold=0.85, min_score=3):
    """Search r/<sub>/search.json for a candidate title; return the matching
    post dict (with title, score, url) if any existing post has similarity >=
    threshold AND score >= min_score, else None.
    """
    import urllib.parse as _u
    sname = _normalize_sub_name(sub_name)
    q = _u.quote(candidate_title[:200])
    try:
        resp = _reddit_get(f"/r/{sname}/search.json?q={q}&restrict_sr=on&limit=10&sort=relevance", timeout=15)
        if resp.status_code != 200:
            return None
        jd = resp.json()
        for ch in jd.get("data", {}).get("children", []):
            d = ch.get("data", {})
            existing = d.get("title", "")
            sim = _title_similarity(existing, candidate_title)
            if sim >= sim_threshold and (d.get("score") or 0) >= min_score:
                return {
                    "title": existing,
                    "score": d.get("score", 0),
                    "url": "https://www.reddit.com" + d.get("permalink", ""),
                    "similarity": round(sim, 3),
                }
    except Exception as e:
        print(f"[LIVE-DUP] search error r/{sname} '{candidate_title[:40]}': {e}", flush=True)
    return None


@app.route("/api/brands/<int:bid>/live-subreddits")
def api_brand_live_subreddits(bid):
    """Return the brand's saved Live Search subreddit list (the
    search_subreddits JSON column, already populated by the LS Save-to-brand
    button or the Edit Brand modal).

    Also returns `counts`: a {subreddit_name: {deployed, reported}} map
    so the Live Subs Generate-tab dropdown can label each option with
    its deployed + reported post counts at a glance. Counts are scoped
    to live posts for THIS brand (matches the brand-id filter the rest
    of the lsubs flow uses).
    """
    db = get_db()
    try:
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "Brand not found"}), 404
        subs = _brand_search_subs(brand)
        # `deployed` here means posts.status='published' — that's the
        # actual on-Reddit live state for Live Subs posts. We
        # additionally surface 'paid' under deployed (it's a post-
        # publish admin state, still live on Reddit).
        # `reported` covers posts.status='report' so the dropdown
        # can hint how many posts for this brand × sub have been
        # pushed into a monthly client report.
        rows = db.conn.execute(
            """SELECT LOWER(s.name) AS sub_lc,
                      SUM(CASE WHEN p.status IN ('published','paid') THEN 1 ELSE 0 END) AS deployed,
                      SUM(CASE WHEN p.status = 'report' THEN 1 ELSE 0 END) AS reported
                 FROM posts p
                 JOIN subreddits s ON p.subreddit_id = s.id
                 LEFT JOIN post_brands pb ON pb.post_id = p.id
                WHERE COALESCE(s.is_live, 0) = 1
                  AND (p.brand_id = ? OR pb.brand_id = ?)
                GROUP BY LOWER(s.name)""",
            (bid, bid)
        ).fetchall()
        counts = {}
        for r in rows:
            counts[r["sub_lc"]] = {
                "deployed": r["deployed"] or 0,
                "reported": r["reported"] or 0,
            }
        return jsonify({"brand_id": bid, "subreddits": subs, "counts": counts})
    finally:
        db.close()


@app.route("/api/brands/<int:bid>/live-subreddits", methods=["POST"])
def api_brand_live_subreddits_add(bid):
    """Append a subreddit to the brand's saved live-subs list.
    Body: {subreddit_name: str}. Idempotent — re-adding a name that's
    already present is a no-op. The name is normalized (lowercased,
    r/ prefix stripped). Also auto-provisions a `subreddits` row via
    `ensure_live_subreddit` so the post pipeline can FK to it.
    """
    db = get_db()
    try:
        data = request.json or {}
        name = _normalize_sub_name(data.get("subreddit_name", ""))
        if not name:
            return jsonify({"error": "subreddit_name required"}), 400
        brand = db.get_brand(bid)
        if not brand:
            return jsonify({"error": "Brand not found"}), 404
        existing = _brand_search_subs(brand)
        if name in existing:
            return jsonify({"ok": True, "noop": True, "subreddits": existing})
        # Auto-provision the row so post-generator FKs resolve.
        db.ensure_live_subreddit(name)
        new_list = existing + [name]
        db.conn.execute(
            "UPDATE brands SET search_subreddits = ? WHERE id = ?",
            (json.dumps(new_list), bid)
        )
        db.conn.commit()
        return jsonify({"ok": True, "subreddits": new_list})
    finally:
        db.close()


def _brand_needs_enrichment(brand):
    """True when a brand has no enrichment yet — no `enriched_at` AND no GEO fields.
    Brands the user partly filled by hand (any GEO field present) are left alone, and
    the manual `context` is never touched by enrichment."""
    if not brand:
        return False
    if (brand.get("enriched_at") or "").strip():
        return False
    def _has(v):
        return bool(v) and str(v).strip() not in ("", "[]", "null", "{}")
    return not any(_has(brand.get(k)) for k in
                   ("category", "use_cases", "pain_points", "competitors"))


@app.route("/api/live-posts/generate", methods=["POST"])
def api_live_posts_generate():
    """Generate AI-focused posts for a brand, grounded in brand context.

    Body: {
      brand_id,
      subreddit_name?,                  # optional — omit to generate into the
                                        #   'unassigned' pool and assign later
      intent_counts?: {commercial, comparison, informational},  # flexible sizing
      count?: 3|6|9,                    # legacy 1:1:1 sizing (if no intent_counts)
      force?: bool                      # skip the subreddit-fit guardrail
    }
    - With a subreddit: auto-provisions its row, runs the fit guardrail
      (skip with force), and dedups against live Reddit.
    - Without a subreddit: generates purely from the brand's context
      (covering all offerings) into the 'unassigned' pool; the operator
      assigns a real subreddit per post afterward.
    """
    from config import POST_BATCH_SIZES, INTENT_TYPES
    data = request.json or {}
    bid = data.get("brand_id")
    sub_name = _normalize_sub_name(data.get("subreddit_name", "")) if data.get("subreddit_name") else ""
    force = bool(data.get("force", False))
    # Optional seed: expand generation AROUND an existing prompt / several /
    # a keyword/platform. None when blank → normal brand-context generation.
    seed = (data.get("seed") or "").strip() or None
    # AI-Search semantic-coverage mode (separate option; default off).
    ai_search = bool(data.get("ai_search", False))
    general = bool(data.get("general", False))  # opt-in natural-human style (title + body)
    entropy = bool(data.get("entropy", False))  # FU101: opt-in anti-fingerprint texture overlay
    # FU286: opt-in BRAND MENTION — the one mode where a post BODY names the target brand. Works
    # across every intent, and bans all OTHER company names while it is on (comparison included).
    brand_mention = bool(data.get("brand_mention", False))
    # Optional pasted REAL fan-out queries (captured from ChatGPT/Perplexity/Gemini)
    # — folded into the cluster with region-dedup before generation.
    observed_queries = [str(q).strip() for q in (data.get("observed_queries") or []) if str(q).strip()]
    # Explicit rewrite selection from the Clusters view — generate only for these.
    target_rewrites = [str(q).strip() for q in (data.get("target_rewrites") or []) if str(q).strip()]
    if not bid:
        return jsonify({"error": "brand_id required"}), 400

    # Sizing: explicit per-intent counts take priority over legacy `count`.
    raw_ic = data.get("intent_counts") or None
    intent_counts = None
    count = None
    if raw_ic:
        if not isinstance(raw_ic, dict):
            return jsonify({"error": "intent_counts must be an object"}), 400
        intent_counts = {}
        total = 0
        for it in INTENT_TYPES:
            try:
                n = int(raw_ic.get(it, 0) or 0)
            except (TypeError, ValueError):
                n = 0
            if n < 0:
                n = 0
            if n > 10:
                return jsonify({"error": f"max 10 posts per intent (got {n} for {it})"}), 400
            intent_counts[it] = n
            total += n
        if total < 1:
            return jsonify({"error": "request at least one post across the intents"}), 400
    else:
        count = int(data.get("count", 3))
        if count not in POST_BATCH_SIZES:
            return jsonify({"error": f"count must be one of {list(POST_BATCH_SIZES)}"}), 400

    context_only = not sub_name

    db_check = get_db()
    try:
        brand = db_check.get_brand(bid)
        if not brand:
            return jsonify({"error": "Brand not found"}), 404
        if sub_name and sub_name not in _brand_search_subs(brand):
            return jsonify({
                "error": f"r/{sub_name} is not in this brand's saved subreddits. "
                         "Add it via Live Search → Save to brand or the Edit Brand modal."
            }), 400
    finally:
        db_check.close()

    # Subreddit-fit guardrail (uses the proxy + Claude, cached 24h).
    # Only relevant when a specific subreddit was chosen.
    if sub_name and not force:
        fit = _check_subreddit_fit(brand, sub_name)
        if not fit.get("fits"):
            return jsonify({
                "error": "subreddit_unfit",
                "reason": fit.get("reason") or "This subreddit doesn't fit this brand.",
                "sample_titles": fit.get("sample_titles") or [],
            }), 409

    def task():
        db, claude, _, post_gen, _ = make_generators()
        try:
            if sub_name:
                sub = db.ensure_live_subreddit(sub_name)
                if not sub:
                    raise ValueError(f"Could not provision r/{sub_name}")
            else:
                sub = db.ensure_unassigned_subreddit()
                if not sub:
                    raise ValueError("Could not provision the unassigned pool")
            brand_full = db.get_brand(bid)
            if not brand_full:
                raise ValueError("Brand vanished")

            # Self-heal: a brand added with only a MANUAL context (not enriched) has no
            # use_cases/pain_points/competitors, so first-time coverage + the AI fan-out
            # have nothing to work with. Enrich the GEO fields now — but NEVER overwrite
            # the user's manual `context` (we discard the draft's context_summary).
            if _brand_needs_enrichment(brand_full):
                try:
                    from generators.brand_enrichment import enrich_brand
                    from datetime import datetime as _dt_now
                    draft = enrich_brand(claude, brand_full.get("name") or "",
                                         brand_full.get("domain_url") or "")
                    if draft:
                        db.update_brand(
                            bid,
                            category=(draft.get("category") or None),
                            audience=(draft.get("audience") or None),
                            use_cases=json.dumps(draft.get("use_cases") or []),
                            pain_points=json.dumps(draft.get("pain_points") or []),
                            features=json.dumps(draft.get("features") or []),
                            competitors=json.dumps(draft.get("competitors") or []),
                            enriched_at=_dt_now.now().strftime("%Y-%m-%d %H:%M:%S"),
                        )  # context intentionally omitted → manual context preserved
                        brand_full = db.get_brand(bid)
                        print(f"[live-posts] auto-enriched brand {bid} on generate (manual context kept)")
                except Exception as e:
                    print(f"[live-posts] auto-enrich skipped for brand {bid}: {e}")

            # Generate the batch (per-intent counts or legacy 1:1:1).
            posts = post_gen.generate_posts(
                sub, [brand_full], count=count,
                intent_counts=intent_counts, context_only=context_only,
                seed=seed, ai_search=ai_search, observed_queries=observed_queries,
                target_rewrites=target_rewrites,
                follow_persona=bool(data.get("follow_persona")),
                persona=data.get("persona"), general=general, entropy=entropy,
                brand_mention=brand_mention)

            # Live-Reddit dedup pass is now informational only — we no
            # longer split into kept/skipped because duplicate titles
            # across (and even within) subreddits are explicitly
            # allowed. Every generated post is kept; if a live-Reddit
            # match exists we still attach `matched_existing` so the UI
            # can surface a soft hint, but nothing gets dropped.
            skipped = []
            kept = []
            for p in posts:
                # Live-Reddit dedup only makes sense once a subreddit is
                # chosen; pool/context-only batches skip it.
                hit = None
                if sub_name:
                    try:
                        hit = _live_reddit_dup(sub_name, p["title"])
                    except Exception:
                        hit = None
                if hit:
                    kept.append({**p, "matched_existing": hit})
                else:
                    kept.append(p)
            return {
                "subreddit_id": sub["id"],
                "subreddit_name": sub["name"],
                "kept": [
                    {"id": p["id"], "title": p["title"], "intent": p.get("intent"),
                     "storyline": p.get("storyline"),
                     # Optional soft-warning payload — populated only
                     # when the live-Reddit dedup pass found a match.
                     # UI may show a small hint but should NOT skip.
                     **({"matched_existing": p["matched_existing"]}
                        if p.get("matched_existing") else {})}
                    for p in kept
                ],
                # Always empty now (duplicates are no longer skipped);
                # kept in the response shape for backward compat with
                # the UI's render code.
                "skipped": [],
                # AI-Search cluster-completion summary (None unless gap-filling
                # against a persisted cluster for a seeded AI-Search run).
                "coverage": getattr(post_gen, "last_coverage", None),
            }
        finally:
            db.close()

    tid = start_task("live-posts", task)
    return jsonify({"task_id": tid})


@app.route("/api/live-posts/clusters")
def api_live_posts_clusters():
    """Cluster coverage view: each persisted AI-Search cluster (root prompt) →
    its fanned rewrites (covered/gap) → the posts under each. Read-only."""
    bid = request.args.get("brand_id", type=int)
    db = get_db()
    try:
        clusters = db.get_ai_search_clusters_for_brand(bid)
        # Per-brand learned_context (anchor grounding), keyed by seed_norm — cached so
        # we parse each brand's JSON once even when it has many clusters.
        _lc_cache = {}
        def _grounding_for(brand_id, seed_norm):
            if brand_id not in _lc_cache:
                br = db.get_brand(brand_id) if brand_id else None
                try:
                    _lc_cache[brand_id] = json.loads((br or {}).get("learned_context") or "{}")
                except (json.JSONDecodeError, TypeError):
                    _lc_cache[brand_id] = {}
                if not isinstance(_lc_cache[brand_id], dict):
                    _lc_cache[brand_id] = {}
            entry = _lc_cache[brand_id].get(seed_norm)
            if isinstance(entry, dict) and (entry.get("summary") or "").strip():
                return {"summary": entry.get("summary", "").strip(),
                        "covers": bool(entry.get("covers"))}
            return None
        out = []
        for cl in clusters:
            rewrites = db.normalize_rewrites(cl.get("rewrites_json"))
            seed_norm = cl.get("seed_norm")
            posts = db.get_ai_search_posts_for_seed(cl.get("brand_id"), seed_norm)
            # Credit each post to its rewrite by STABLE IDENTITY, not by re-matching text.
            # Posts generated for a region carry ai_search_meta.region (set at production
            # time) → join on the region label (exact, unique within a cluster). Fall back
            # to an exact query match, then to the tolerant matcher ONLY for legacy posts
            # that predate the region stamp. This is why a post never drifts onto a
            # textually-similar sibling region (the "concrete tools" problem).
            rewrite_queries = [r["query"] for r in rewrites]
            region_to_q = {}
            for r in rewrites:
                reg = (r.get("region") or "").strip().lower()
                if reg and reg not in ("(unsorted)", "(from posts)") and reg not in region_to_q:
                    region_to_q[reg] = r["query"].strip().lower()
            q_set = {q.strip().lower() for q in rewrite_queries}
            by_rw = {}
            for p in posts:
                key = None
                p_region = (p.get("region") or "").strip().lower()
                p_tq = (p.get("target_query") or "").strip().lower()
                if p_region and p_region in region_to_q:           # 1) stable region id
                    key = region_to_q[p_region]
                elif p_tq and p_tq in q_set:                       # 2) exact query
                    key = p_tq
                else:                                              # 3) legacy fallback
                    canon = db.match_query_to_rewrites(p.get("target_query"), rewrite_queries)
                    key = canon.strip().lower() if canon else None
                if key is None:
                    continue
                by_rw.setdefault(key, []).append(p)
            rw_rows, covered = [], 0
            for r in rewrites:
                q = r["query"]
                ps = by_rw.get(q.strip().lower(), [])
                if ps:
                    covered += 1
                rw_rows.append({"rewrite": q, "region": r.get("region") or "(unsorted)",
                                "source": r.get("source") or "generated",
                                "variants": r.get("variants") or [],
                                "persona": r.get("persona") or "",
                                "covered": bool(ps), "posts": ps})
            n = len(rewrites)
            out.append({
                "brand_id": cl.get("brand_id"),
                "seed": cl.get("seed") or cl.get("seed_norm"),
                "anchor": cl.get("anchor"),
                "cluster_size": n,
                "covered_count": covered,
                "gap_count": n - covered,
                "complete": n > 0 and covered >= n,
                "backfilled": bool(cl.get("backfilled")),
                "created_at": cl.get("created_at"),
                "grounding": _grounding_for(cl.get("brand_id"), seed_norm),
                "rewrites": rw_rows,
            })
        return jsonify(out)
    finally:
        db.close()


@app.route("/api/live-posts/clusters/backfill", methods=["POST"])
def api_live_posts_clusters_backfill():
    """Reconstruct cluster rows from previously-generated AI-Search posts so they
    appear in the Clusters view. Body: {brand_id?}. Returns {backfilled: N}."""
    data = request.get_json(silent=True) or {}
    raw = data.get("brand_id")
    try:
        bid = int(raw) if raw not in (None, "", 0) else None
    except (TypeError, ValueError):
        bid = None
    db = get_db()
    try:
        n = db.backfill_clusters_from_posts(bid)
        return jsonify({"backfilled": n})
    finally:
        db.close()


@app.route("/api/live-posts/clusters/create", methods=["POST"])
def api_cluster_create():
    """Create an AI-Search cluster for {brand_id, seed} WITHOUT generating posts
    (fan-out + grounding + personas, persisted). Reuse-only: returns the existing
    cluster unchanged if one already exists for the seed."""
    data = request.get_json(silent=True) or {}
    try:
        brand_id = int(data.get("brand_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "brand_id required"}), 400
    seed = (data.get("seed") or "").strip()
    if not seed:
        return jsonify({"error": "seed required"}), 400
    observed = [str(q).strip() for q in (data.get("observed_queries") or []) if str(q).strip()]
    db, claude, _, post_gen, _ = make_generators()
    try:
        brand = db.get_brand(brand_id)
        if not brand:
            return jsonify({"error": "brand not found"}), 404
        res = post_gen.create_cluster([brand], seed, observed_queries=observed)
        code = 200 if not res.get("error") else 502
        return jsonify(res), code
    finally:
        db.close()


@app.route("/api/live-posts/clusters/add-posts", methods=["POST"])
def api_cluster_add_posts():
    """Manually attach existing posts (by post number) to a cluster.
    Body: {brand_id, seed, post_numbers:[...], region?}. When `region` is given (the
    user ticked exactly one region row), attach ALL posts to THAT region directly —
    no LLM re-classification. Otherwise classify each title into a region."""
    data = request.get_json(silent=True) or {}
    try:
        brand_id = int(data.get("brand_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "brand_id required"}), 400
    seed = data.get("seed") or ""
    region = (data.get("region") or "").strip()
    nums = []
    for x in (data.get("post_numbers") or []):
        try:
            nums.append(int(x))
        except (TypeError, ValueError):
            continue
    if not nums:
        return jsonify({"error": "post_numbers required"}), 400
    db, claude, _, post_gen, _ = make_generators()
    try:
        sn = db.normalize_seed(seed)
        cluster = db.get_ai_search_cluster(brand_id, sn)
        if not cluster:
            return jsonify({"error": "no cluster for this seed — create it first"}), 404
        if region:
            # Deterministic: bind every listed post to the chosen region (no classify).
            region_by_num = {num: region for num in nums}
        else:
            # Classify each attached post's title into a region (reuse the existing region
            # labels) so it covers the right region or forms a new one.
            rewrites = db.normalize_rewrites(cluster.get("rewrites_json"))
            existing_regions = sorted({r["region"] for r in rewrites
                                       if r.get("region") and r["region"] not in ("(unsorted)", "(from posts)")})
            title_by_num = {}
            for num in nums:
                row = db.conn.execute(
                    "SELECT title FROM posts WHERE brand_id IS ? AND post_number = ?", (brand_id, num)
                ).fetchone()
                if row:
                    title_by_num[num] = (row["title"] or "").strip()
            numlist = [n for n in nums if title_by_num.get(n)]
            region_by_num = {}
            if numlist:
                classified = post_gen._classify_regions([title_by_num[n] for n in numlist], existing_regions)
                for i, n in enumerate(numlist):
                    if i < len(classified):
                        region_by_num[n] = classified[i].get("region") or ""
        res = db.attach_posts_to_cluster(brand_id, sn, nums, region_by_num=region_by_num)
        return jsonify(res)
    finally:
        db.close()


@app.route("/api/live-posts/clusters/add-fanout", methods=["POST"])
def api_cluster_add_fanout():
    """Manually add real fan-out queries to a cluster with REGION dedup: each query
    is region-classified; added only if its region isn't already present.
    Body: {brand_id, seed, queries:[...]}. Returns {added:[...], skipped:[...]}."""
    data = request.get_json(silent=True) or {}
    try:
        brand_id = int(data.get("brand_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "brand_id required"}), 400
    seed = data.get("seed") or ""
    queries = [str(q).strip() for q in (data.get("queries") or []) if str(q).strip()]
    if not queries:
        return jsonify({"error": "queries required"}), 400
    db, claude, _, post_gen, _ = make_generators()
    try:
        sn = db.normalize_seed(seed)
        cluster = db.get_ai_search_cluster(brand_id, sn)
        if not cluster:
            return jsonify({"error": "no cluster for this seed — generate it first"}), 404
        rewrites = db.normalize_rewrites(cluster.get("rewrites_json"))
        res = post_gen._merge_observed(rewrites, queries)
        db.upsert_ai_search_cluster(
            brand_id, sn, cluster.get("seed") or sn, cluster.get("anchor"),
            res["rewrites"], json.loads(cluster.get("checklist_json") or "[]"), backfilled=0)
        return jsonify({"added": res["added"], "enriched": res.get("enriched", []),
                        "skipped": res["skipped"], "cluster_size": len(res["rewrites"])})
    finally:
        db.close()


@app.route("/api/live-posts/clusters/delete", methods=["POST"])
def api_cluster_delete():
    """Delete a cluster row (posts are kept). Body: {brand_id, seed}."""
    data = request.get_json(silent=True) or {}
    try:
        brand_id = int(data.get("brand_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "brand_id required"}), 400
    seed = data.get("seed") or ""
    db = get_db()
    try:
        n = db.delete_ai_search_cluster(brand_id, db.normalize_seed(seed))
        return jsonify({"deleted": n})
    finally:
        db.close()


@app.route("/api/live-posts/custom", methods=["POST"])
def api_live_posts_custom():
    """Flesh out one full post from a user-supplied topic for brand × sub.

    Body: {brand_id, subreddit_name, topic, force?: bool}
    """
    data = request.json or {}
    bid = data.get("brand_id")
    sub_name = _normalize_sub_name(data.get("subreddit_name", ""))
    topic = (data.get("topic") or "").strip()
    force = bool(data.get("force", False))
    general = bool(data.get("general", False))  # opt-in natural-human style — BODY only (title stays verbatim, FU101)
    entropy = bool(data.get("entropy", False))  # FU101: opt-in anti-fingerprint overlay — body only
    # FU286: opt-in BRAND MENTION — names the target brand once in the BODY (never the title, which
    # is the user's own text and is enforced verbatim) and bans every other company name.
    brand_mention = bool(data.get("brand_mention", False))
    if not bid or not sub_name or not topic:
        return jsonify({"error": "brand_id, subreddit_name, and topic are required"}), 400

    db_check = get_db()
    try:
        brand = db_check.get_brand(bid)
        if not brand:
            return jsonify({"error": "Brand not found"}), 404
        if sub_name not in _brand_search_subs(brand):
            return jsonify({
                "error": f"r/{sub_name} is not in this brand's saved subreddits."
            }), 400
    finally:
        db_check.close()

    if not force:
        fit = _check_subreddit_fit(brand, sub_name)
        if not fit.get("fits"):
            return jsonify({
                "error": "subreddit_unfit",
                "reason": fit.get("reason") or "This subreddit doesn't fit this brand.",
                "sample_titles": fit.get("sample_titles") or [],
            }), 409

    def task():
        db, claude, _, post_gen, _ = make_generators()
        try:
            sub = db.ensure_live_subreddit(sub_name)
            if not sub:
                raise ValueError(f"Could not provision r/{sub_name}")
            brand_full = db.get_brand(bid)
            if not brand_full:
                raise ValueError("Brand vanished")
            # Scope dedup to THIS subreddit only so the same title
            # can be reused across different subs (valid strategy).
            existing = db.get_post_titles_for_brand_in_subreddit(
                brand_full["name"], sub["id"]
            )
            draft = post_gen.generate_post_from_topic(sub, brand_full, topic, existing,
                                                      general=general, entropy=entropy,
                                                      brand_mention=brand_mention)
            if not draft:
                # Bubble up the Claude client's last error so the
                # task result (and the UI toast) says WHY instead of
                # the opaque 'Topic generation failed' — common
                # causes: rate limit, missing API key, JSON parse on
                # the model's response, model returned no body.
                last_err = getattr(claude, "last_error", None)
                if last_err:
                    raise ValueError(f"Topic generation failed: {last_err}")
                raise ValueError("Topic generation failed: LLM returned no usable body — see server logs")

            # Live-Reddit dedup is now informational only — duplicate
            # titles across (and within) subreddits are explicitly
            # allowed, so we never block the save. We still attach the
            # match payload so the UI can show a soft hint if it wants.
            try:
                hit = _live_reddit_dup(sub_name, draft["title"])
            except Exception:
                hit = None

            # Save with is_custom=1
            from config import PROMPT_VERSION
            post_id = db.save_post(
                subreddit_id=sub["id"],
                brand_id=brand_full["id"],
                title=draft["title"],
                body=draft["body"],
                storyline=draft.get("storyline", "question"),
                image_prompt=None,
                image_url=None,
                ai_query_score=draft.get("ai_query_score", 0),
                is_custom=1,
                is_filler=0,
                status="complete",
                suggested_post_day=0,
                prompt_version=PROMPT_VERSION,
                brand_ids=[brand_full["id"]],
                intent=draft.get("intent"),
            )
            return {
                "subreddit_id": sub["id"],
                "subreddit_name": sub["name"],
                "post": {
                    "id": post_id,
                    "title": draft["title"],
                    "body": draft["body"],
                    "intent": draft.get("intent"),
                    "storyline": draft.get("storyline"),
                    # Soft hint only — not a blocker.
                    **({"matched_existing": hit} if hit else {}),
                },
            }
        finally:
            db.close()

    tid = start_task("live-posts-custom", task)
    return jsonify({"task_id": tid})

@app.route("/api/live-posts/import-thirdparty", methods=["POST"])
def api_live_posts_import_thirdparty():
    """Import an EXISTING (3rd-party) Reddit thread into Live Subreddits.

    Body: {brand_id, reddit_url}. Fetches the post's real title+body, saves a
    `posts` row tagged is_third_party=1 under the brand + the thread's
    subreddit, and links the thread URL (post_urls) so +HQ/+Cmts anchor to it.
    The post is NEVER deployed (it's already live on Reddit) — only its comments
    are. After import it behaves like any Live Subs post.

    FU287: the same thread may be imported any number of times — under different
    brands, or twice under one. Each import is its own post with its own comments,
    and each keeps its own anchor row in post_urls.
    """
    data = request.json or {}
    bid = data.get("brand_id")
    url = (data.get("reddit_url") or "").strip()
    if not bid:
        return jsonify({"error": "brand_id is required"}), 400
    if not re.search(r"/comments/[a-z0-9]+", url, re.IGNORECASE):
        return jsonify({"error": "Enter a valid Reddit post URL (must contain /comments/<id>/)."}), 400

    db_check = get_db()
    try:
        brand = db_check.get_brand(bid)
        if not brand:
            return jsonify({"error": "Brand not found"}), 404
        # FU287 (operator decision): importing the SAME thread again is allowed, with no
        # guard — one thread is a seeding target for several brands, and sometimes for a
        # second wave under one brand. The old dedupe returned the first import instead.
        # The count is carried through only so the UI can SAY it is a repeat.
        prior_imports = db_check.count_posts_for_url(url)
    finally:
        db_check.close()

    def task():
        db, claude, _sg, _pg, comment_gen = make_generators()
        try:
            sub = db.ensure_live_subreddit(comment_gen.extract_subreddit(url))
            if not sub:
                raise ValueError(f"Could not resolve a subreddit from {url}")
            brand_full = db.get_brand(bid)
            if not brand_full:
                raise ValueError("Brand not found")
            fetched = comment_gen.fetch_post(url)
            post_id = db.save_post(
                subreddit_id=sub["id"], brand_id=brand_full["id"],
                title=fetched["title"], body=fetched["body"],
                storyline="third-party", is_custom=0, is_filler=0,
                status="complete", suggested_post_day=0,
                prompt_version="third-party", brand_ids=[brand_full["id"]],
                is_third_party=1,
            )
            # Anchor the existing thread URL so HQ/comments deploy under it and
            # the post card links to the live thread.
            # allow_shared: never repoint an earlier import's anchor row onto this post
            # (that would leave the earlier post with no thread URL at all).
            db.link_url_to_post(post_id, url, sub["id"], allow_shared=True)
            saved = db.get_post(post_id) or {}
            return {
                "post_id": post_id, "post_number": saved.get("post_number"),
                "title": fetched["title"], "subreddit_id": sub["id"],
                "subreddit_name": sub["name"], "prior_imports": prior_imports,
            }
        finally:
            db.close()

    tid = start_task("live-posts-import-thirdparty", task)
    return jsonify({"task_id": tid})

@app.route("/api/generate/comments", methods=["POST"])
def api_gen_comments():
    data = request.json
    # ai_crawl=True (used by Live Subreddits) tells the generator to
    # produce AI-search-engine-retrievable comments: substantive, packed
    # with the brand's domain vocabulary, with long-tail query phrasings
    # woven in. Default False so the regular Posts page is unchanged.
    ai_crawl = _ai_crawl_arg(data, False)

    def task():
        db, claude, _, _, comment_gen = make_generators()
        try:
            post = db.get_post(data["post_id"])
            if not post:
                raise ValueError("Post not found")
            num_comments = data.get("count", 5)

            # Support multi-brand: brands_config OR single brand_id
            brands_config_raw = data.get("brands_config", [])
            if brands_config_raw:
                # Multi-brand mode: [{brand_id: 1, mention_count: 2}, ...]
                brands_config = []
                for bc in brands_config_raw:
                    brand = db.get_brand(bc["brand_id"])
                    if brand:
                        brands_config.append({"brand": brand, "mention_count": bc.get("mention_count", 1)})
                if not brands_config:
                    raise ValueError("No valid brands found in brands_config")
                comments = comment_gen.generate_comment_tree(
                    post, None, num_comments,
                    post_day_offset=post.get("suggested_post_day", 0),
                    brands_config=brands_config,
                    op_reply_count=data.get("op_reply_count", 0),
                    ai_crawl=ai_crawl,
                )
            else:
                # Single-brand backward compat
                brand = db.get_brand(data["brand_id"])
                if not brand:
                    raise ValueError("Brand not found")
                ratio = data.get("brand_mention_ratio", DEFAULT_BRAND_MENTION_RATIO)
                comments = comment_gen.generate_comment_tree(
                    post, brand, num_comments,
                    brand_mention_ratio=ratio,
                    post_day_offset=post.get("suggested_post_day", 0),
                    op_reply_count=data.get("op_reply_count", 0),
                    ai_crawl=ai_crawl,
                )
            return {
                "comments": [{"id": c["id"], "body": c["body"][:100]} for c in comments],
                # Reply-context pull outcome (only attempted for published
                # posts with replies). attempted+count==0 → pull failed.
                "existing_pull": getattr(comment_gen, "last_fetch",
                                         {"attempted": False, "count": 0}),
            }
        finally:
            db.close()

    tid = start_task("comments", task, dedup_key=f"comments:{data.get('post_id')}")
    return jsonify({"task_id": tid})

@app.route("/api/generate/hq-comment", methods=["POST"])
def api_gen_hq_comment():
    data = request.json
    # Default True to match the UI checkbox (`lsubs-hq-aicrawl`) which
    # is `checked` by default. The toggle gates both the per-comment
    # AI-CRAWL prompt block AND the HQ-MAIN OVERRIDE on the root —
    # OFF produces a Live-Search-style root comment.
    ai_crawl = _ai_crawl_arg(data, True)
    num_replies = int(data.get("num_replies", 5))

    def task():
        db, claude, _, _, comment_gen = make_generators()
        try:
            post = db.get_post(data["post_id"])
            brand = db.get_brand(data["brand_id"])
            if not post or not brand:
                raise ValueError("Post or brand not found")
            ratio = data.get("brand_mention_ratio", 0.15)
            comments = comment_gen.generate_hq_comment(
                post, brand, brand_mention_ratio=ratio,
                post_day_offset=post.get("suggested_post_day", 0),
                ai_crawl=ai_crawl,
                num_replies=num_replies,
                # AI-Search-mode posts carry a saved phrasing checklist so the
                # anchor covers the whole query cluster (None for normal posts).
                concept_checklist=post.get("concept_checklist"),
            )
            return [{"id": c["id"], "body": c["body"][:100]} for c in comments]
        finally:
            db.close()

    tid = start_task("hq-comment", task, dedup_key=f"hq-comment:{data.get('post_id')}:{data.get('brand_id')}")
    return jsonify({"task_id": tid})


# ---------------------------------------------------------------------------
# Add MORE replies to an existing HQ cluster (per-cluster +Replies button)
# ---------------------------------------------------------------------------
@app.route("/api/comments/<int:cid>/hq/add-replies", methods=["POST"])
def api_hq_add_replies(cid):
    """Append more replies to an existing HQ thread.

    The frontend's per-cluster '+ Replies' button hits this. Reads the
    existing cluster for context so the new replies don't rehash points
    the existing replies already covered.
    """
    data = request.json or {}
    num_replies = int(data.get("num_replies", 3))
    ai_crawl = _ai_crawl_arg(data, True)  # default on for HQ

    def task():
        db, claude, _, _, comment_gen = make_generators()
        try:
            saved = comment_gen.add_replies_to_hq_cluster(
                cid, num_replies=num_replies, ai_crawl=ai_crawl,
            )
            return [{"id": s["id"], "body": s["body"][:100]} for s in saved]
        finally:
            db.close()

    tid = start_task("hq-add-replies", task, dedup_key=f"hq-add-replies:{cid}")
    return jsonify({"task_id": tid})


# ---------------------------------------------------------------------------
# Add an OP-voice reply to an existing HQ cluster (per-cluster +OP Reply)
# ---------------------------------------------------------------------------
@app.route("/api/comments/<int:cid>/hq/op-reply", methods=["POST"])
def api_hq_op_reply(cid):
    """Generate an OP reply that engages with the existing HQ cluster.

    Reads the root + every existing reply (and the LIVE thread when deployed),
    then writes a single OP-voice reply parented to the root.

    Body: {ai_crawl?, affirm_brand?}
      - affirm_brand=False (default): neutral OP reply, never mentions brands.
      - affirm_brand=True: OP returns and endorses the brand as their own
        outcome (for refreshing a live thread).
    """
    data = request.json or {}
    ai_crawl = _ai_crawl_arg(data, True)
    affirm_brand = bool(data.get("affirm_brand", False))

    def task():
        db, claude, _, _, comment_gen = make_generators()
        try:
            saved = comment_gen.generate_op_reply_to_cluster(
                cid, ai_crawl=ai_crawl, affirm_brand=affirm_brand,
            )
            if saved is None:
                return []
            return [{"id": saved["id"], "body": saved["body"][:100]}]
        finally:
            db.close()

    tid = start_task("hq-op-reply", task)
    return jsonify({"task_id": tid})


@app.route("/api/generate/op-replies", methods=["POST"])
def api_gen_op_replies():
    data = request.json

    def task():
        db, claude, _, _, comment_gen = make_generators()
        try:
            post = db.get_post(data["post_id"])
            if not post:
                raise ValueError("Post not found")
            # Brand is optional — use first brand associated with the post
            brand = None
            if data.get("brand_id"):
                brand = db.get_brand(data["brand_id"])
            if not brand and post.get("brand_id"):
                # Reported/older posts often carry the brand on posts.brand_id
                # only (empty post_brands junction).
                brand = db.get_brand(post["brand_id"])
            if not brand:
                brands = db.get_brands_for_post(post["id"])
                brand = brands[0] if brands else None
            count = data.get("count", 3)
            comments = comment_gen.generate_op_replies(
                post, brand, num_replies=count,
                post_day_offset=post.get("suggested_post_day", 0),
            )
            return [{"id": c["id"], "body": c["body"][:100]} for c in comments]
        finally:
            db.close()

    tid = start_task("op-replies", task, dedup_key=f"op-replies:{data.get('post_id')}")
    return jsonify({"task_id": tid})

def _gen_one_reply_to_comment(db, comment_gen, comment, post, subreddit, brand,
                              ai_crawl=False, mention_brand=False, siblings=None):
    """Generate ONE reply to a specific comment and save it nested under that comment.
    Returns (new_comment_id, body) or (None, None) on failure. `siblings` is the list of
    bodies already generated in this batch, passed as in-thread siblings for dedup."""
    from config import PROMPT_VERSION
    mock_tone = {
        "formality": "casual to semi-formal", "humor_style": "occasional dry humor",
        "technical_level": "moderate", "common_phrases": [],
        "overall_vibe": "helpful community discussion",
        "sentence_structure": "mix of short and medium",
        "capitalization": "mostly lowercase with normal caps",
        "punctuation_style": "casual, minimal", "emotional_tone": "generally supportive",
    }
    mock_stats = {"avg_chars": 300, "avg_words": 60, "median_chars": 250, "min_chars": 50, "max_chars": 600}
    target = {
        "body": comment["body"], "score": 5,
        "author": comment.get("account_id") or "community_member",
        "id": "", "permalink": "",
    }
    result = comment_gen._generate_with_validation(
        post_title=post["title"], post_body=post.get("body", ""),
        subreddit=subreddit["name"], comments=[target],
        brand_name=brand["name"], brand_context=brand.get("context", ""),
        num_comments=1, tone_analysis=mock_tone, comment_stats=mock_stats,
        mention_brand_flags=[mention_brand], reply_targets={0: target},
        relevance={"best_angle": "replying to comment", "natural_fit": 2},
        brand_assignments=[brand if mention_brand else None],
        all_brand_names=[brand["name"]],
        post_intent=post.get("intent"),
        ai_crawl=bool(ai_crawl),
        in_thread_siblings=(siblings or False),
    )
    bodies = result.get("generated_comments", [])
    if not bodies:
        return None, None
    body = bodies[0]
    mentions = mention_brand and brand["name"].lower() in body.lower()
    r_personas = result.get("_personas", [])
    r_structures = result.get("_structures", [])
    parent_day = comment.get("suggested_post_day", 0) or 0
    new_id = db.save_comment(
        post_id=post["id"], brand_id=brand["id"], body=body,
        persona_id=r_personas[0] if r_personas else None,
        structure_id=r_structures[0] if r_structures else None,
        is_reply=1, parent_comment_id=comment["id"],
        mentions_brand=1 if mentions else 0,
        status="complete", suggested_post_day=parent_day + 1,
        suggested_order=0, prompt_version=PROMPT_VERSION,
        comment_type="reply",
    )
    return new_id, body


@app.route("/api/generate/reply-to-comment", methods=["POST"])
def api_gen_reply_to_comment():
    """Generate a single reply to a specific existing comment (synchronous)."""
    data = request.json
    comment_id = data.get("comment_id")
    brand_id = data.get("brand_id")
    mention_brand = data.get("mention_brand", False)

    if not comment_id:
        return jsonify({"error": "comment_id required"}), 400

    db = get_db()
    try:
        comment = db.get_comment(comment_id)
        if not comment:
            return jsonify({"error": "Comment not found"}), 404
        post = db.get_post(comment["post_id"])
        if not post:
            return jsonify({"error": "Post not found"}), 404
        brand = db.get_brand(brand_id) if brand_id else None
        if not brand:
            resolved = db._resolve_post_brand(comment_id, "comment")
            if resolved:
                brand = db.get_brand(resolved)
        if not brand:
            brands = db.get_brands_for_post(post["id"])
            brand = brands[0] if brands else None
        if not brand:
            return jsonify({"error": "No brand found for this post"}), 400
        subreddit = db.get_subreddit(post["subreddit_id"])

        from generators.comment_gen import CommentGenerator
        from generators.base import ClaudeClient
        from config import ANTHROPIC_API_KEY
        comment_gen = CommentGenerator(ClaudeClient(ANTHROPIC_API_KEY), db)
        new_id, body = _gen_one_reply_to_comment(
            db, comment_gen, comment, post, subreddit, brand,
            ai_crawl=_ai_crawl_arg(data, False), mention_brand=mention_brand)
        if not new_id:
            return jsonify({"error": "Failed to generate reply"})
        return jsonify({"ok": True, "comment_id": new_id, "body": body[:200],
                        "mentions_brand": bool(mention_brand and brand["name"].lower() in body.lower())})
    finally:
        db.close()


@app.route("/api/comments/<int:cid>/generate-reply", methods=["POST"])
def api_gen_nested_reply(cid):
    """Generate N AI replies NESTED under a specific comment/reply (background task).
    The Live Subs '↳ Reply' button hits this. Body: {num_replies(1-5), ai_crawl, mention_brand, brand_id?}."""
    data = request.json or {}
    num_replies = max(1, min(5, int(data.get("num_replies", 1) or 1)))
    ai_crawl = _ai_crawl_arg(data, True)
    mention_brand = bool(data.get("mention_brand", False))
    brand_id = data.get("brand_id")

    def task():
        db, _claude, _, _, comment_gen = make_generators()
        try:
            comment = db.get_comment(cid)
            if not comment:
                raise ValueError("Comment not found")
            post = db.get_post(comment["post_id"])
            if not post:
                raise ValueError("Post not found")
            brand = db.get_brand(brand_id) if brand_id else None
            if not brand:
                resolved = db._resolve_post_brand(cid, "comment")
                if resolved:
                    brand = db.get_brand(resolved)
            if not brand:
                brands = db.get_brands_for_post(post["id"])
                brand = brands[0] if brands else None
            if not brand:
                raise ValueError("No brand found for this comment")
            subreddit = db.get_subreddit(post["subreddit_id"])
            out, siblings = [], []
            for _ in range(num_replies):
                new_id, body = _gen_one_reply_to_comment(
                    db, comment_gen, comment, post, subreddit, brand,
                    ai_crawl=ai_crawl, mention_brand=mention_brand, siblings=siblings)
                if new_id:
                    out.append({"id": new_id, "body": body[:100]})
                    siblings.append(body)
            return out
        finally:
            db.close()

    tid = start_task("gen-nested-reply", task, dedup_key=f"gen-nested-reply:{cid}")
    return jsonify({"task_id": tid})


@app.route("/api/generate/live-comments", methods=["POST"])
def api_gen_live_comments():
    data = request.json

    def task():
        db, claude, _, _, comment_gen = make_generators()
        try:
            brand = db.get_brand(data["brand_id"])
            if not brand:
                raise ValueError("Brand not found")
            ratio = data.get("brand_mention_ratio", DEFAULT_BRAND_MENTION_RATIO)
            comments = comment_gen.generate_for_existing_post(
                data["reddit_url"],
                data["subreddit_id"],
                brand,
                data.get("count", 5),
                brand_mention_ratio=ratio,
            )
            return {
                "comments": [{"id": c["id"], "body": c["body"][:100]} for c in comments],
                # Whether we managed to pull the post's existing comments
                # for reply context. attempted+count==0 → pull failed.
                "existing_pull": getattr(comment_gen, "last_fetch",
                                         {"attempted": False, "count": 0}),
            }
        finally:
            db.close()

    tid = start_task("live-comments", task)
    return jsonify({"task_id": tid})

# ---------------------------------------------------------------------------
# API: Task polling
# ---------------------------------------------------------------------------

@app.route("/api/tasks/running")
def api_running_tasks():
    db = get_db()
    try:
        return jsonify(db.get_running_tasks())
    finally:
        db.close()

@app.route("/api/tasks/<task_id>")
def api_task_status(task_id):
    db = get_db()
    try:
        t = db.get_task(task_id)
        if not t:
            return jsonify({"error": "Task not found"}), 404
        return jsonify(t)
    finally:
        db.close()

@app.route("/api/tasks/<task_id>/cancel", methods=["POST"])
def api_cancel_task(task_id):
    """Cancel a running background task by marking it as error in DB.
    The thread itself is a daemon and will eventually die, but the client
    will see it as cancelled immediately on next poll."""
    db = get_db()
    try:
        t = db.get_task(task_id)
        if not t:
            return jsonify({"error": "Task not found"}), 404
        if t["status"] == "running":
            db.update_task(task_id, "error", error="Cancelled by user")
        _task_threads.pop(task_id, None)
        return jsonify({"ok": True})
    finally:
        db.close()

# ---------------------------------------------------------------------------
# API: Export
# ---------------------------------------------------------------------------

@app.route("/api/export/subreddit/<int:sid>")
def api_export_subreddit(sid):
    db = get_db()
    try:
        sub = db.get_subreddit(sid)
        if not sub:
            return jsonify({"error": "Not found"}), 404

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "type", "post_id", "post_title", "post_body", "storyline",
            "ai_query_score", "is_filler", "status", "day",
            "comment_id", "comment_body", "persona", "structure",
            "is_reply", "parent_comment_id", "mentions_brand",
            "comment_status", "comment_day", "image_prompt"
        ])

        posts = db.get_posts(sid, include_filler=True)
        for post in posts:
            writer.writerow([
                "POST", post["id"], post["title"], post["body"],
                post["storyline"], post["ai_query_score"],
                post["is_filler"], post["status"], post["suggested_post_day"],
                "", "", "", "", "", "", "", "", "", post.get("image_prompt", "")
            ])
            for c in db.get_comments(post["id"]):
                writer.writerow([
                    "COMMENT", post["id"], post["title"], "",
                    "", "", "", "", "",
                    c["id"], c["body"], c.get("persona_id", ""),
                    c.get("structure_id", ""), c["is_reply"],
                    c.get("parent_comment_id", ""), c["mentions_brand"],
                    c["status"], c["suggested_post_day"], ""
                ])

        output.seek(0)
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={sub['name']}_export.csv"},
        )
    finally:
        db.close()

@app.route("/api/export/schedule/<int:sid>")
def api_export_schedule(sid):
    db = get_db()
    try:
        sub = db.get_subreddit(sid)
        if not sub:
            return jsonify({"error": "Not found"}), 404

        schedule = db.get_schedule_status(sid)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "day", "type", "title_or_body", "status", "is_filler",
            "mentions_brand", "persona", "is_reply", "image_prompt"
        ])

        for day in sorted(schedule.keys()):
            entries = schedule[day]
            for p in entries["posts"]:
                writer.writerow([
                    day, "POST", p["title"], p["status"],
                    p.get("is_filler", 0), "N/A", "N/A", "N/A",
                    p.get("image_prompt", "")
                ])
            for c in entries["comments"]:
                writer.writerow([
                    day, "COMMENT", c["body"][:200], c["status"],
                    "", c.get("mentions_brand", 0),
                    c.get("persona_id", ""), c.get("is_reply", 0), ""
                ])

        output.seek(0)
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={sub['name']}_schedule.csv"},
        )
    finally:
        db.close()

@app.route("/api/export/comments/<int:sid>")
def api_export_comments(sid):
    db = get_db()
    try:
        sub = db.get_subreddit(sid)
        if not sub:
            return jsonify({"error": "Not found"}), 404

        status = request.args.get("status")
        mentions_brand = request.args.get("mentions_brand")
        account_id = request.args.get("account_id")
        mb = None
        if mentions_brand == "1":
            mb = True
        elif mentions_brand == "0":
            mb = False
        comments = db.get_filtered_comments(sid, status=status or None, mentions_brand=mb, account_id=account_id or None)

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "comment_id", "post_title", "post_link", "comment_body",
            "comment_link", "deployed_at", "status", "account_id",
            "mentions_brand", "matched_keywords", "persona_id",
            "is_reply", "day"
        ])

        for c in comments:
            kw = c.get("matched_keywords", "")
            try:
                kw_list = json.loads(kw) if kw else []
                kw = ", ".join(kw_list)
            except (json.JSONDecodeError, TypeError):
                pass
            writer.writerow([
                c["id"],
                c.get("post_title", ""),
                c.get("post_reddit_url", ""),
                c["body"],
                c.get("reddit_comment_url", ""),
                c.get("deployed_at", ""),
                c["status"],
                c.get("account_id", ""),
                "Yes" if c.get("mentions_brand") else "No",
                kw,
                c.get("persona_id", ""),
                "Reply" if c.get("is_reply") else "Top-level",
                c.get("suggested_post_day", ""),
            ])

        output.seek(0)
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={sub['name']}_comments.csv"},
        )
    finally:
        db.close()

# ---------------------------------------------------------------------------
# Brand Analytics
# ---------------------------------------------------------------------------

@app.route("/api/brands/unique")
def api_unique_brands():
    db = get_db()
    try:
        return jsonify(db.get_unique_brand_names())
    finally:
        db.close()

@app.route("/api/brands/<name>/full-analytics")
def api_brand_full_analytics(name):
    """Comprehensive brand analytics with date filtering."""
    db = get_db()
    try:
        date_from = request.args.get("date_from") or None
        date_to = request.args.get("date_to") or None

        overview = db.get_brand_overview_stats(name, date_from, date_to)
        subreddit_stats = db.get_brand_subreddit_stats(name, date_from, date_to)
        comments = db.get_brand_comments_with_details(name, date_from, date_to)

        return jsonify({
            "brand_name": name,
            "overview": overview,
            "subreddit_stats": subreddit_stats,
            "comments": comments,
        })
    finally:
        db.close()

@app.route("/api/brands/<name>/deployed-hierarchy")
def api_brand_deployed_hierarchy(name):
    """Get deployed posts and comments for a brand, grouped by subreddit."""
    db = get_db()
    try:
        return jsonify(db.get_brand_deployed_hierarchy(name))
    finally:
        db.close()

@app.route("/api/debug/brand/<name>/comments")
def api_debug_brand_comments(name):
    """Debug endpoint: show raw comment data for a brand to diagnose missing comments."""
    db = get_db()
    try:
        # All brand IDs for this name
        brand_ids = db.conn.execute(
            "SELECT id, name, subreddit_id FROM brands WHERE LOWER(name) = LOWER(?)", (name,)
        ).fetchall()
        brand_ids_list = [r["id"] for r in brand_ids]

        # Raw comment counts per brand_id
        raw_comments = []
        for bid in brand_ids_list:
            rows = db.conn.execute(
                "SELECT c.id, c.brand_id, c.post_id, c.status, c.account_id, c.is_ours, c.created_at FROM comments c WHERE c.brand_id = ?", (bid,)
            ).fetchall()
            for r in rows:
                d = dict(r)
                # Check if post exists
                post = db.conn.execute("SELECT id, title, subreddit_id FROM posts WHERE id = ?", (d["post_id"],)).fetchone()
                d["post_exists"] = post is not None
                d["post_title"] = dict(post)["title"] if post else None
                d["post_subreddit_id"] = dict(post)["subreddit_id"] if post else None
                raw_comments.append(d)

        # Raw search_comments
        raw_search = []
        for bid in brand_ids_list:
            rows = db.conn.execute(
                "SELECT sc.id, sc.brand_id, sc.search_post_id, sc.status, sc.account_id, sc.created_at FROM search_comments sc WHERE sc.brand_id = ?", (bid,)
            ).fetchall()
            raw_search.extend([dict(r) for r in rows])

        # What get_brand_comments_with_details returns
        unified = db.get_brand_comments_with_details(name)

        return jsonify({
            "brand_name": name,
            "brand_entries": [dict(r) for r in brand_ids],
            "brand_ids": brand_ids_list,
            "raw_comments": raw_comments,
            "raw_comments_count": len(raw_comments),
            "raw_search_comments": raw_search,
            "raw_search_count": len(raw_search),
            "unified_result": unified,
            "unified_count": len(unified),
        })
    finally:
        db.close()

@app.route("/api/export/brand/<name>")
def api_export_brand(name):
    """Export brand comments as CSV with optional date filtering."""
    db = get_db()
    try:
        date_from = request.args.get("date_from") or None
        date_to = request.args.get("date_to") or None
        status_filter = request.args.get("status") or None
        mentions_filter = request.args.get("mentions_brand")

        comments = db.get_brand_comments_with_details(name, date_from, date_to)

        # Apply additional filters
        if status_filter:
            comments = [c for c in comments if c["status"] == status_filter]
        if mentions_filter == "1":
            comments = [c for c in comments if c.get("mentions_brand")]
        elif mentions_filter == "0":
            comments = [c for c in comments if not c.get("mentions_brand")]

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "comment_id", "subreddit", "post_title", "post_link",
            "comment_body", "comment_link", "status", "deployed_at",
            "account_id", "is_ours", "mentions_brand", "matched_keywords",
            "persona_id", "is_reply", "created_at",
        ])

        for c in comments:
            kw = c.get("matched_keywords", "")
            try:
                kw_list = json.loads(kw) if kw else []
                kw = ", ".join(kw_list)
            except (json.JSONDecodeError, TypeError):
                pass
            writer.writerow([
                c["id"],
                c.get("subreddit_name", ""),
                c.get("post_title", ""),
                c.get("post_reddit_url", ""),
                c["body"],
                c.get("reddit_comment_url", ""),
                c["status"],
                c.get("deployed_at", ""),
                c.get("account_id", ""),
                "Yes" if c.get("is_ours") else "No",
                "Yes" if c.get("mentions_brand") else "No",
                kw,
                c.get("persona_id", ""),
                "Reply" if c.get("is_reply") else "Top-level",
                c.get("created_at", ""),
            ])

        output.seek(0)
        safe_name = name.replace(" ", "_").lower()
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={safe_name}_brand_comments.csv"},
        )
    finally:
        db.close()

# ---------------------------------------------------------------------------
# Live Search — Search, Save, Generate, Manage
# ---------------------------------------------------------------------------

def _resolve_brand_keywords(data, db=None):
    """Resolve a list of search keywords from brand info.

    Input dict fields (any subset):
      - brand_id:       int, if provided and brand has stored keywords + no
                        force_regenerate, returns cached keywords.
      - brand_name:     str, used for ad-hoc or regen.
      - brand_context:  str, used for ad-hoc or regen.
      - force_regenerate: bool, ignore cached keywords and call Claude fresh.

    Returns: (keywords: list[str], source: "cached" | "generated")
    Raises: ValueError on missing inputs or Claude failure.
    """
    brand_id = data.get("brand_id")
    brand_name = (data.get("brand_name") or "").strip()
    brand_context = (data.get("brand_context") or "").strip()
    force_regen = bool(data.get("force_regenerate"))

    own_db = False
    if brand_id and db is None:
        db = Database(DB_PATH)
        db.connect()
        own_db = True

    try:
        brand_row = None
        if brand_id:
            brand_row = db.get_brand(int(brand_id))
            if not brand_row:
                raise ValueError(f"brand_id {brand_id} not found")
            if not brand_name:
                brand_name = brand_row.get("name") or ""
            if not brand_context:
                brand_context = brand_row.get("context") or ""

            # Cached keywords path
            if not force_regen:
                try:
                    stored = json.loads(brand_row.get("keywords") or "[]")
                except Exception:
                    stored = []
                if isinstance(stored, list) and len(stored) >= 3 and all(isinstance(k, str) for k in stored):
                    return stored, "cached"

        if not brand_name and not brand_context:
            raise ValueError("brand_id or (brand_name + brand_context) required")

        # Generate via Claude
        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY not set")
        import anthropic
        import re
        client = anthropic.Anthropic(api_key=api_key)
        prompt = (
            "You are generating Reddit search queries for a brand. Given the brand "
            "name and context, return 6 diverse SHORT search queries (2-5 words each) "
            "that cover different user intents: pain-points people post about, "
            "competitor/alternative searches, 'looking for' / recommendation posts, "
            "comparison questions, and use-case descriptions. Prefer phrasing real "
            "Reddit users would write. Avoid the brand name itself.\n\n"
            f"Brand: {brand_name or '(unnamed)'}\n"
            f"Context: {brand_context or '(none)'}\n\n"
            "Return ONLY a JSON array of 6 lowercase strings. No other text."
        )
        resp = client.messages.create(
            model=DEFAULT_MODEL,   # FU103: was hardcoded "claude-sonnet-4-20250514" (404s → silent fail)
            max_tokens=400,
            messages=[{"role": "user", "content": prompt}]
        )
        text = resp.content[0].text.strip()
        match = re.search(r'\[.*\]', text, re.DOTALL)
        raw = json.loads(match.group() if match else text)
        keywords = [str(k).strip() for k in raw if str(k).strip()]
        if not keywords:
            raise ValueError("Claude returned no usable keywords")
        # Cap at 8 to bound API load
        keywords = keywords[:8]

        # Persist back onto the brand for free reuse
        if brand_id:
            try:
                db.update_brand(int(brand_id), keywords=json.dumps(keywords))
            except Exception as e:
                print(f"⚠ failed to cache keywords on brand {brand_id}: {e}")

        return keywords, "generated"
    finally:
        if own_db and db is not None:
            db.close()


@app.route("/api/search/generate-brand-keywords", methods=["POST"])
def api_generate_brand_keywords():
    """Generate (or return cached) Reddit search keywords for a brand."""
    data = request.json or {}
    try:
        keywords, source = _resolve_brand_keywords(data)
        return jsonify({"keywords": keywords, "source": source})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"generation failed: {e}"}), 500


@app.route("/api/search/suggest-subreddits", methods=["POST"])
def api_suggest_subreddits():
    """Suggest active subreddits for a keyword/brand using Claude."""
    data = request.json or {}
    keyword = data.get("keyword", "").strip()
    brand_name = data.get("brand_name", "").strip()
    if not keyword and not brand_name:
        return jsonify({"error": "keyword or brand_name required"}), 400

    def task():
        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY not set")
        # FU109 drive-by: this endpoint carried the SAME stale hardcoded model that broke
        # prompt expansion (FU103) — it silently 404'd. Use the app's proven ClaudeClient
        # (DEFAULT_MODEL) and ask for a JSON object it can parse.
        cl = ClaudeClient(api_key)
        prompt = f"Suggest 5 active Reddit subreddits where someone could find posts related to: {keyword or brand_name}."
        if brand_name:
            prompt += f" The brand is '{brand_name}'."
        prompt += ('\nReturn ONLY JSON: {"subreddits": [{"name": "without r/", "reason": "1 sentence why"}]}')
        res = cl.call(prompt, max_tokens=500, temperature=0.3)
        if isinstance(res, dict):
            suggestions = res.get("subreddits") or res.get("suggestions") or []
        elif isinstance(res, list):
            suggestions = res
        else:
            raise ValueError(f"suggestion call failed: {cl.last_error or 'no response'}")
        suggestions = [s for s in suggestions if isinstance(s, dict) and s.get("name")]
        # Check availability via Reddit
        proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
        for s in suggestions:
            try:
                r = _reddit_get(f"/r/{s['name']}/about.json")
                if r.status_code == 200:
                    data_r = r.json().get("data", {})
                    s["subscribers"] = data_r.get("subscribers", 0)
                    s["active"] = True
                else:
                    s["active"] = False
                    s["subscribers"] = 0
            except Exception:
                s["active"] = None
                s["subscribers"] = 0
        return suggestions

    tid = start_task("suggest-subreddits", task)
    return jsonify({"task_id": tid})


@app.route("/api/search/check-subreddit", methods=["GET"])
def api_check_subreddit():
    """Check if a subreddit exists and is active on Reddit."""
    name = request.args.get("name", "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    try:
        r = _reddit_get(f"/r/{name}/about.json")
        if r.status_code == 200:
            try:
                json_data = r.json()
            except Exception:
                return jsonify({"exists": None, "error": "Invalid JSON response"})

            # Reddit returns kind=t5 for real subreddits
            data = {}
            if json_data.get("kind") == "t5":
                data = json_data.get("data", {})
            elif isinstance(json_data.get("data"), dict):
                data = json_data["data"]

            if data.get("display_name"):
                # Verify the display_name matches what we asked for
                # (Reddit can redirect to a different subreddit)
                display = data.get("display_name", "")
                return jsonify({
                    "exists": True,
                    "name": display or name,
                    "subscribers": data.get("subscribers", 0),
                    "active_accounts": data.get("accounts_active", 0),
                    "description": (data.get("public_description", "") or "")[:200],
                    "exact_match": display.lower() == name.lower(),
                })
            # 200 but no subreddit data — check if it's a listing/search page
            kind = json_data.get("kind", "")
            if kind in ("Listing", "listing") or not data:
                return jsonify({"exists": False})
            return jsonify({"exists": False})
        elif r.status_code == 404:
            return jsonify({"exists": False})
        elif r.status_code == 403:
            # 403 can mean: (a) private/quarantined sub, or (b) Reddit blocking our request
            # Try to distinguish by checking if the response body has subreddit info
            try:
                body = r.json()
                reason = body.get("reason", "")
                # Reddit returns {"reason": "private"} or {"reason": "quarantined"} for real subs
                if reason in ("private", "quarantined", "banned"):
                    return jsonify({
                        "exists": True,
                        "name": name,
                        "subscribers": 0,
                        "active_accounts": 0,
                        "description": f"({reason.capitalize()} subreddit)",
                    })
            except Exception:
                pass
            # Generic 403 — likely Reddit blocking, can't determine status
            return jsonify({"exists": None, "error": "Reddit returned 403 — could not verify"})
        else:
            return jsonify({"exists": None, "error": f"Reddit returned status {r.status_code}"})
    except Exception as e:
        return jsonify({"exists": None, "error": str(e)})


@app.route("/api/check-live/debug-comment", methods=["GET"])
def api_check_live_debug_comment():
    """Trace exactly what the comment-liveness RSS check does for a
    given comment URL, through the configured proxy. Tries TWO RSS
    methods and reports raw status/kind/entries for each so we can see
    which works in production (the proxy routes to old.reddit.com,
    which may serve comment RSS differently than www.reddit.com).

    ?url=<full comment URL>   (required)
    """
    import requests as _rq
    import xml.etree.ElementTree as _ET
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify({"error": "?url=<comment url> required"}), 400
    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    share_trace = {}
    resolved = url
    if "/s/" in url:
        # Trace every /s/ resolution strategy through the worker so we
        # can see which one actually expands the share link.
        import requests as _rq2, re as _re2
        s_path = _re2.sub(r'^https?://[^/]+', '', url)
        base_w = proxy.rstrip("/") if proxy else ""
        def _r(label, fn):
            try:
                share_trace[label] = fn()
            except Exception as e:
                share_trace[label] = f"err: {type(e).__name__}: {e}"
        if base_w:
            def _via_resolve():
                r = _rq2.get(f"{base_w}/resolve{s_path}", timeout=20,
                             proxies={"http": None, "https": None})
                body = (r.text or "")[:120].replace("\n", " ")
                try:
                    j = r.json(); u2 = (j or {}).get("url", "")
                except Exception:
                    u2 = ""
                return {"status": r.status_code, "url_field": u2, "body": body}
            _r("worker_resolve", _via_resolve)
            def _via_redirect():
                r = _rq2.get(f"{base_w}{s_path}", timeout=20, allow_redirects=True,
                             proxies={"http": None, "https": None})
                return {"status": r.status_code, "final_url": (r.url or "")}
            _r("worker_redirect", _via_redirect)
            def _via_json():
                r = _rq2.get(f"{base_w}{s_path}.json", timeout=20,
                             proxies={"http": None, "https": None})
                kind = "json" if (r.text or "").lstrip()[:1] in "[{" else "non-json"
                return {"status": r.status_code, "kind": kind,
                        "body": (r.text or "")[:120].replace("\n", " ")}
            _r("worker_json", _via_json)
        try:
            rr = _resolve_reddit_share_url_proxy(url)
            if rr and "/comments/" in rr:
                resolved = rr
        except Exception as e:
            resolved = f"(resolve failed: {e}) {url}"
    m = re.search(r"/r/([^/]+)/comments/([a-z0-9]+)(?:/[^/]*)*?/([a-z0-9]{4,12})/?(?:\?|$)",
                  resolved, re.IGNORECASE)
    parsed = None
    if m:
        parsed = {"sub": m.group(1), "post_id": m.group(2), "comment_id": m.group(3).lower()}
    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    base = proxy.rstrip("/") if proxy else "https://www.reddit.com"
    headers = {"User-Agent": REDDIT_USER_AGENT,
               "Accept": "application/atom+xml, application/xml;q=0.9, */*;q=0.5"}
    NP = {"http": None, "https": None}

    def _redact(u):
        # Never echo embedded credentials (user:pass@host) in output.
        return re.sub(r"://[^/@]+@", "://***:***@", u or "")

    out = {"input": url, "resolved": resolved, "parsed": parsed,
           "proxy_base": _redact(base),
           "share_resolution": {k: ({**v, "url_field": _redact(v.get("url_field", "")),
                                      "final_url": _redact(v.get("final_url", ""))}
                                     if isinstance(v, dict) else v)
                                for k, v in share_trace.items()},
           "methods": {}}

    def classify(t):
        s = (t or "").lstrip()
        return "xml" if s[:5].lower().startswith("<?xml") else ("html" if s[:1] == "<" else ("empty" if not s else "other"))

    if parsed:
        sub, pid, cid = parsed["sub"], parsed["post_id"], parsed["comment_id"]
        for label, rss in [
            ("permalink_rss", f"{base}/r/{sub}/comments/{pid}/comment/{cid}/.rss"),
            ("postlevel_rss", f"{base}/r/{sub}/comments/{pid}/.rss"),
        ]:
            try:
                r = _rq.get(rss, headers=headers, timeout=15, proxies=NP)
                kind = classify(r.text)
                ids, present = [], False
                if kind == "xml":
                    try:
                        root = _ET.fromstring(r.text)
                        ns = {"atom": "http://www.w3.org/2005/Atom"}
                        for e in root.findall("atom:entry", ns):
                            eid = (e.find("atom:id", ns).text or "")
                            ids.append(eid.split(":")[-1][:14])
                            if cid in eid.lower():
                                present = True
                    except Exception as pe:
                        ids = [f"parse_err:{pe}"]
                out["methods"][label] = {
                    "url": _redact(rss), "status": r.status_code, "kind": kind,
                    "entries": len(ids), "comment_id_present": present,
                    "entry_ids": ids[:8],
                    "preview": (r.text[:100].replace("\n", " ") if kind != "xml" else ""),
                }
            except Exception as e:
                out["methods"][label] = {"url": _redact(rss), "error": f"{type(e).__name__}: {e}"}
    out["arctic_verdict"] = _comment_liveness_via_arctic(resolved)   # FU144: the working signal
    out["live_verdict"] = _comment_liveness_via_rss(resolved)
    return jsonify(out)


@app.route("/api/health/rss", methods=["GET"])
def api_health_rss():
    """Lightweight RSS health check. Probes the two RSS feeds the bot
    now depends on (post-listing RSS + comment-thread RSS), through the
    same proxy the bot uses, and reports whether each still returns
    Atom XML.

    Early-warning for the one real long-term risk: Reddit silently
    changing/removing RSS. The admin UI calls this on load (throttled)
    and warns if either feed degrades — so an RSS break surfaces within
    a day instead of silently zeroing out Live Search / Check Live.

    Returns {ok: bool, checks: {posts_rss, comment_rss}}.
    """
    import requests as _rq
    import re as _re
    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    base = proxy.rstrip("/") if proxy else "https://www.reddit.com"
    headers = {
        "User-Agent": REDDIT_USER_AGENT,
        "Accept": "application/atom+xml, application/xml;q=0.9, */*;q=0.5",
    }

    def is_xml(t):
        return bool(t) and t.lstrip()[:5].lower().startswith("<?xml")

    checks = {}
    # 1. Post-listing RSS (drives Live Search).
    try:
        r = _rq.get(f"{base}/r/AskReddit/new.rss", params={"limit": 3},
                    headers=headers, timeout=15)
        ok = r.status_code == 200 and is_xml(r.text)
        checks["posts_rss"] = {"ok": ok, "status": r.status_code,
                               "kind": "xml" if is_xml(r.text) else "non-xml"}
        # Derive a real post id for the comment-RSS probe.
        post_id = None
        if ok:
            m = _re.search(r"/comments/([a-z0-9]+)/", r.text)
            post_id = m.group(1) if m else None
    except Exception as e:
        checks["posts_rss"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        post_id = None

    # 2. Comment-thread RSS (drives Check Live + gen-comment context).
    try:
        # Use the derived post id, or a fallback path that still
        # exercises the comment-RSS route.
        cu = (f"{base}/r/AskReddit/comments/{post_id}/.rss" if post_id
              else f"{base}/r/AskReddit/new.rss")
        r2 = _rq.get(cu, params={"limit": 3}, headers=headers, timeout=15)
        ok2 = r2.status_code == 200 and is_xml(r2.text)
        checks["comment_rss"] = {"ok": ok2, "status": r2.status_code,
                                 "kind": "xml" if is_xml(r2.text) else "non-xml"}
    except Exception as e:
        checks["comment_rss"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

    overall = all(c.get("ok") for c in checks.values())
    return jsonify({"ok": overall, "proxy_configured": bool(proxy), "checks": checks})


@app.route("/api/search/reddit/test-http-proxy", methods=["GET"])
def api_search_reddit_test_http_proxy():
    """Verify the residential HTTP proxy (REDDIT_HTTP_PROXY) actually
    unblocks Reddit's JSON API. Hits 3 JSON endpoints through the
    proxy and reports status / body-kind / preview, plus the egress
    IP the proxy presents (via httpbin) so you can confirm it's
    residential and differs from Railway's own IP.

    Run this AFTER setting REDDIT_HTTP_PROXY on Railway. If the JSON
    probes come back body_kind=json, the proxy works and I can flip
    comment-fetching + the search leg back to JSON.

    ?sub=Mattress&q=mattress  (optional test targets)
    """
    import requests as _rq
    proxies = _reddit_http_proxies()
    if not proxies:
        return jsonify({"error": "REDDIT_HTTP_PROXY is not set on this server"}), 400
    sub = (request.args.get("sub") or "Mattress").strip()
    q = (request.args.get("q") or "mattress").strip()
    ua = REDDIT_USER_AGENT

    def classify(text):
        s = (text or "").lstrip()
        if not s:
            return "empty"
        if s[0] in "{[":
            return "json"
        if s[:6].lower().startswith("<?xml"):
            return "xml"
        if s[0] == "<":
            return "html"
        return "other"

    # A realistic desktop-Chrome header set. Reddit's anti-bot
    # challenge keys off UA + sec-fetch/sec-ch-ua headers, not just IP —
    # a bot UA gets the 403 challenge page even from a clean residential
    # IP. These mimic a real browser navigation.
    BROWSER_HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "sec-ch-ua": '"Chromium";v="122", "Not(A:Brand";v="24", "Google Chrome";v="122"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "Referer": f"https://www.reddit.com/r/{sub}/",
    }

    def probe(url, params=None, headers=None, retries=1):
        last = None
        for _ in range(retries):
            try:
                r = _rq.get(url, params=params, proxies=proxies, timeout=25,
                            headers=headers or {"User-Agent": ua, "Accept": "application/json"})
                body = r.text or ""
                last = {
                    "status": r.status_code,
                    "content_type": r.headers.get("Content-Type", ""),
                    "body_kind": classify(body),
                    "len": len(body),
                    "preview": body[:120].replace("\n", " "),
                }
                if last["body_kind"] in ("json", "xml"):
                    return last  # success — stop retrying
            except Exception as e:
                last = {"error": f"{type(e).__name__}: {e}"}
        return last

    out = {
        # Original bot-UA probe (baseline — expected to 403).
        "botUA_www_json": probe(f"https://www.reddit.com/r/{sub}.json", {"limit": 3}),
        # Browser-headers probes — the combo that usually clears the
        # anti-bot challenge on a residential IP.
        "browser_www_json_listing": probe(f"https://www.reddit.com/r/{sub}.json",
                                          {"limit": 3, "raw_json": 1}, headers=BROWSER_HEADERS),
        "browser_www_json_search": probe(f"https://www.reddit.com/r/{sub}/search.json",
                                         {"q": q, "restrict_sr": "on", "limit": 3, "raw_json": 1},
                                         headers=BROWSER_HEADERS),
        "browser_old_json_listing": probe(f"https://old.reddit.com/r/{sub}.json",
                                          {"limit": 3, "raw_json": 1}, headers=BROWSER_HEADERS),
        # Retry 4× to ride IPRoyal's IP rotation — a burned IP this
        # request may be a clean one next request.
        "browser_www_json_retry4": probe(f"https://www.reddit.com/r/{sub}.json",
                                         {"limit": 3, "raw_json": 1},
                                         headers=BROWSER_HEADERS, retries=4),
        # RSS through residential (parity check — should at least work).
        "rss_www_new": probe(f"https://www.reddit.com/r/{sub}/new.rss", {"limit": 3},
                             headers=BROWSER_HEADERS),
        "proxy_egress_ip": probe("https://httpbin.org/ip"),
    }
    return jsonify({
        "proxy_active": True,
        "note": ("Looking for ANY browser_* probe with body_kind=json. "
                 "If found, residential+browser-headers unblocks JSON and "
                 "I'll wire the bot to use that exact combo. botUA_* is the "
                 "baseline (bot UA, expected 403)."),
        "probes": out,
    })


@app.route("/api/search/reddit/raw-probe", methods=["GET"])
def api_search_reddit_raw_probe():
    """Ground-truth probe: hit every Reddit endpoint DIRECTLY from
    this server's egress IP (no bot cascade, no fallbacks) and report
    exactly what comes back — status code, content-type, whether the
    body is JSON / XML / HTML, and a short preview.

    Reddit's bot detection is IP-sensitive: an endpoint that 403s from
    one network may serve clean JSON from another. This tells us what
    the PRODUCTION IP actually gets, instead of guessing from a dev
    sandbox.

    Query params:
      ?sub=Mattress   (subreddit to test against; default Mattress)
      ?q=mattress     (search keyword; default mattress)
    """
    import requests as _rq
    sub = (request.args.get("sub") or "Mattress").strip()
    q = (request.args.get("q") or "mattress").strip()

    # UAs to try per endpoint — Reddit allow-lists vary by UA shape.
    uas = {
        "script": "python:reddit-strategy:v1 (by /u/strategy_bot_admin)",
        "browser": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "configured": REDDIT_USER_AGENT,
    }

    # (label, url, params) — covers JSON, RSS, and OAuth-less probes.
    targets = [
        ("www_json_search", f"https://www.reddit.com/r/{sub}/search.json",
         {"q": q, "restrict_sr": "on", "limit": 3}),
        ("old_json_search", f"https://old.reddit.com/r/{sub}/search.json",
         {"q": q, "restrict_sr": "on", "limit": 3}),
        ("www_json_listing", f"https://www.reddit.com/r/{sub}.json", {"limit": 3}),
        ("www_json_new", f"https://www.reddit.com/r/{sub}/new.json", {"limit": 3}),
        ("www_rss_search", f"https://www.reddit.com/r/{sub}/search.rss",
         {"q": q, "restrict_sr": "on", "limit": 3}),
        ("www_rss_new", f"https://www.reddit.com/r/{sub}/new.rss", {"limit": 3}),
        ("proxy_json_search", None, {"q": q, "restrict_sr": "on", "limit": 3}),
    ]

    def classify(text):
        s = (text or "").lstrip()
        if not s:
            return "empty"
        if s[0] in "{[":
            return "json"
        if s.startswith("<?xml") or s[:20].lower().startswith("<?xml"):
            return "xml"
        if s[0] == "<":
            return "html"
        return "other"

    results = {}
    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    for label, url, params in targets:
        if label == "proxy_json_search":
            if not proxy:
                results[label] = {"skipped": "no REDDIT_PROXY_URL configured"}
                continue
            url = f"{proxy.rstrip('/')}/r/{sub}/search.json"
        per_ua = {}
        for ua_label, ua in uas.items():
            try:
                r = _rq.get(url, params=params,
                            headers={"User-Agent": ua, "Accept": "*/*"},
                            timeout=12)
                body = r.text or ""
                per_ua[ua_label] = {
                    "status": r.status_code,
                    "content_type": r.headers.get("Content-Type", ""),
                    "body_kind": classify(body),
                    "len": len(body),
                    "preview": body[:120].replace("\n", " "),
                }
            except Exception as e:
                per_ua[ua_label] = {"error": f"{type(e).__name__}: {e}"}
        results[label] = per_ua

    return jsonify({
        "sub": sub, "q": q,
        "proxy_configured": bool(proxy),
        "egress_note": "These results reflect THIS server's IP, not a dev sandbox.",
        "targets": results,
    })


@app.route("/api/search/reddit/proxy-health", methods=["GET"])
def api_search_reddit_proxy_health():
    """Distinguish 'proxy IP is blocked by Reddit' from 'proxy logic is
    broken' from 'proxy egress IP is fine but my Railway IP is blocked'.

    Runs four probes and reports each:
      1. proxy → a NON-Reddit URL (httpbin /ip) — proves the proxy
         forwards at all AND reveals the proxy's egress IP.
      2. proxy → Reddit RSS new feed.
      3. proxy → Reddit JSON listing.
      4. direct (no proxy) → httpbin /ip — reveals THIS server's IP
         for comparison.

    Interpreting results:
      - If probe 1 succeeds (kind=json, shows an IP) but 2 & 3 return
        Reddit's block HTML → the proxy WORKS, but its egress IP is on
        Reddit's block list. A different proxy IP (residential) would
        fix it.
      - If probe 1 fails too → the proxy itself is misconfigured.
      - Compare the IP in probe 1 (proxy egress) vs probe 4 (Railway
        egress): if they differ, the proxy is routing through a
        different IP — useful to know which one Reddit is blocking.
    """
    import requests as _rq
    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    if not proxy:
        return jsonify({"error": "No REDDIT_PROXY_URL configured"}), 400
    base = proxy.rstrip("/")

    def classify(text):
        s = (text or "").lstrip()
        if not s:
            return "empty"
        if s[0] in "{[":
            return "json"
        if s[:6].lower().startswith("<?xml"):
            return "xml"
        if s[0] == "<":
            return "html"
        return "other"

    def probe(url, **kw):
        try:
            r = _rq.get(url, timeout=12,
                        headers={"User-Agent": "python:reddit-strategy:v1 (proxy-health)"},
                        **kw)
            body = r.text or ""
            return {
                "status": r.status_code,
                "content_type": r.headers.get("Content-Type", ""),
                "body_kind": classify(body),
                "preview": body[:160].replace("\n", " "),
            }
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"}

    out = {}
    # 1. Can the proxy reach a non-Reddit URL? Most proxies that just
    #    rewrite the path to reddit.com won't forward arbitrary hosts,
    #    so this may 404 — that's fine, it still tells us the worker
    #    is alive. We also try the worker root.
    out["proxy_root"] = probe(base + "/")
    # 2. proxy → Reddit RSS
    out["proxy_rss_new"] = probe(base + "/r/Mattress/new.rss", params={"limit": 3})
    # 3. proxy → Reddit JSON listing
    out["proxy_json_listing"] = probe(base + "/r/Mattress.json", params={"limit": 3})
    # 4. Direct from this server → httpbin to reveal Railway egress IP
    out["direct_httpbin_ip"] = probe("https://httpbin.org/ip")

    return jsonify({
        "proxy_url": base,
        "note": ("If proxy_rss_new / proxy_json_listing show body_kind=html "
                 "(Reddit block page) the proxy's egress IP is blocked by "
                 "Reddit. A residential-IP proxy would be needed. "
                 "direct_httpbin_ip shows this server's own egress IP."),
        "probes": out,
    })


@app.route("/api/search/reddit/diagnose", methods=["GET"])
def api_search_reddit_diagnose():
    """Diagnostic: run a single-keyword search through each API leg
    (reddit, pullpush, arctic) IN ISOLATION and report per-leg raw
    count + any exception. Strips every filter so the only signal is
    "did this leg return anything from upstream".

    Use this when the regular search returns 0 results to figure out
    which leg(s) are actually broken vs all-of-them-fine-but-filters-
    are-too-tight.

    Query params:
      ?keyword=mattress             (required)
      ?subreddit=Mattress           (optional)
      ?limit=10                     (default 10 — keep small)
    """
    from search.reddit_bot import RedditSearchBot
    keyword = (request.args.get("keyword") or "").strip()
    if not keyword:
        return jsonify({"error": "?keyword=... required"}), 400
    subreddit = (request.args.get("subreddit") or "").strip() or None
    limit = min(int(request.args.get("limit") or 10), 50)

    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    bot = RedditSearchBot(
        reddit_base=proxy.rstrip("/") if proxy else None,
        script_user_agent=REDDIT_USER_AGENT,
        retry_attempts=2,  # fail fast for diagnostics
    )

    legs = {}
    for leg in ("reddit", "pullpush", "arctic"):
        try:
            # Bypass scrutiny / subscriber filters — we want raw API
            # output, not filtered. Also drop the date window so a
            # leg that paginates time-based doesn't return empty
            # because of a too-narrow window.
            results = bot.search(
                keyword=keyword,
                subreddit=subreddit,
                sort_by="relevance",
                limit=limit,
                api=leg,
            )
            legs[leg] = {
                "ok": True,
                "count": len(results),
                "sample_titles": [r.get("title", "")[:80] for r in results[:3]],
            }
        except Exception as e:
            legs[leg] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

    return jsonify({
        "keyword": keyword,
        "subreddit": subreddit,
        "proxy_set": bool(proxy),
        "user_agent": REDDIT_USER_AGENT,
        "legs": legs,
    })


@app.route("/api/search/reddit/debug-search", methods=["GET"])
def api_search_reddit_debug_search():
    """Read-only: run the multi-keyword × multi-sub search and return the
    raw results (title + subreddit + which keyword matched) WITHOUT
    saving — so we can see whether the search is returning on-topic posts
    from the right subreddits, vs off-topic / wrong-sub noise.

    ?keywords=payroll,hris,hr & subs=Payroll,humanresources,Accounting
    & days=7 & limit=30
    """
    from search.reddit_bot import RedditSearchBot, balance_posts_by_subreddit
    keywords = [k.strip() for k in (request.args.get("keywords") or "").split(",") if k.strip()]
    subs = [s.strip() for s in (request.args.get("subs") or "").split(",") if s.strip()]
    days = int(request.args.get("days") or 7)
    limit = min(int(request.args.get("limit") or 30), 100)
    if not keywords:
        return jsonify({"error": "?keywords=a,b,c required"}), 400

    proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
    bot = RedditSearchBot(reddit_base=proxy.rstrip("/") if proxy else None,
                          script_user_agent=REDDIT_USER_AGENT)
    try:
        if len(keywords) > 1:
            results = bot.search_multiple_keywords(
                keywords, concurrent=True, subreddits=subs or None,
                sort_by="relevance", max_days_old=days, limit=limit, api="auto",
            )
        else:
            results = bot.search(
                keywords[0], subreddits=subs or None,
                sort_by="relevance", max_days_old=days, limit=limit, api="auto",
            )
        results = balance_posts_by_subreddit(results, limit, subs or None)
    except Exception as e:
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500

    # Which requested keyword does each result's title/body actually
    # contain (word-boundary)? Helps spot search returning posts that
    # don't match any keyword (= search relevance problem).
    import re as _re
    kw_pats = [(k, _re.compile(r"\b" + _re.escape(k.lower()) + r"\b")) for k in keywords]
    requested_subs_lc = {s.lower() for s in subs}
    rows = []
    off_sub = 0
    no_kw = 0
    for r in results:
        text = (r.get("title", "") + " " + (r.get("text", "") or "")).lower()
        hits = [k for k, p in kw_pats if p.search(text)]
        rsub = (r.get("subreddit") or "")
        in_requested = (not requested_subs_lc) or (rsub.lower() in requested_subs_lc)
        if not in_requested:
            off_sub += 1
        if not hits:
            no_kw += 1
        rows.append({
            "subreddit": rsub,
            "in_requested_subs": in_requested,
            "title": (r.get("title") or "")[:90],
            "keyword_hits": hits,
            "comments": r.get("comments"),
            "score": r.get("score"),
            "source_hint": r.get("_source", "json/pullpush/arctic"),
        })
    from collections import Counter
    return jsonify({
        "keywords": keywords, "subs": subs, "days": days,
        "total_results": len(rows),
        "results_from_wrong_subreddit": off_sub,
        "results_matching_no_keyword": no_kw,
        "by_subreddit": dict(Counter(r["subreddit"] for r in rows)),
        "results": rows,
    })


# Endpoint-level Live Search result cache. Keyed by the REQUEST (the brand for
# auto-brand — NOT the LLM-generated keywords — plus keyword(s) + subs + filters +
# limit), so an identical search returns the byte-identical result for the TTL.
# This is the determinism guarantee: it masks every run-to-run nondeterminism
# source (auto-brand keyword churn, concurrent merge order, RSS-cooldown leg
# toggling, jitter, filter-fetch flakiness) that the per-keyword bot cache can't.
_SEARCH_RESULT_CACHE = {}      # signature -> (timestamp, result dict)
_SEARCH_RESULT_TTL = 600       # 10 minutes
_search_result_cache_lock = threading.Lock()


def _search_request_signature(data):
    """Stable cache key from the request body — the search SUBJECT plus all
    result-affecting filters. Auto-brand keys on the brand id (so regenerated
    keywords don't change the key); explicit keyword(s) key on their text."""
    kw = (data.get("keyword") or "").strip().lower()
    kws = data.get("keywords") or []
    if (data.get("prompt") or "").strip():   # FU102: prompt search keys on the prompt text
        subject = "prompt:" + (data.get("prompt") or "").strip().lower()
        if data.get("brand_id"):   # FU104: brand-scored results must not be served from a brandless key
            subject += "|b:" + str(data.get("brand_id"))
    elif data.get("auto_brand"):
        subject = f"brand:{data.get('auto_brand')}"
    elif kws:
        subject = "kws:" + "|".join(sorted(str(k).strip().lower() for k in kws if str(k).strip()))
    else:
        subject = f"kw:{kw}"
    return json.dumps({
        "subject": subject,
        "subreddit": (data.get("subreddit") or "").strip().lower(),
        "subs": sorted((s or "").strip().lower() for s in (data.get("subreddits") or [])),
        "excl": sorted((s or "").strip().lower() for s in (data.get("excluded_subreddits") or [])),
        "minc": data.get("min_comments", 0), "mins": data.get("min_score", 0),
        "days": data.get("max_days_old"), "sort": data.get("sort_by", "relevance"),
        "order": data.get("sort_order", "desc"), "limit": min(data.get("limit", 50), 200),
        "nsfw": data.get("nsfw"), "ratio": data.get("min_upvote_ratio"),
        "maxsub": data.get("max_subscribers"), "minsub": data.get("min_subscribers"),
        "scrut": data.get("max_scrutiny"),
        "wide": bool(data.get("reddit_wide", True)),
    }, sort_keys=True, default=str)


_PROMPT_STOPWORDS = {"any", "the", "for", "and", "with", "get", "how", "does", "can",
                     "you", "your", "what", "where", "which", "who", "are", "that",
                     "this", "best", "good", "online", "source", "sources", "platform",
                     "app", "apps", "site", "sites", "tool", "tools", "recommendation",
                     "recommendations", "vendor", "vendors", "service", "services",
                     "provider", "providers", "reliable", "premium", "top",
                     # FU107: connectors/fillers that were leaking into fallback slices +
                     # fetch tokens ("distributor FROM china" -> junk slice "from china")
                     "from", "into", "about", "near", "want", "need", "needs",
                     "looking", "anyone", "there", "some", "these", "those"}


def _prompt_fetch_terms(kws, cap=10):
    """FU106 — the SEARCH-INDEX query terms for prompt mode: single unquoted TOKENS, not phrases.

    Root cause (verified live): build_query() quotes every multi-word term, and Reddit's search
    treats a quoted term as an EXACT-PHRASE match — LLM-phrased terms ("property data provider")
    virtually never appear verbatim, so at days>7 (where the query actually reaches search.rss)
    the whole OR matched nothing → 0 results. days≤7 worked only because the tight-window path
    matches client-side and never sends the query. Fix: fetch with a loose token-OR (probe:
    quoted-phrase OR → 0 entries; token-OR of the same concepts → 25); precision is restored
    downstream by the keyword-presence filter and/or the embedding re-rank (the FU102 design:
    legs FETCH broadly, ranking decides)."""
    import re as _re
    out, seen = [], set()
    for kw in kws or []:
        for w in _re.findall(r"[A-Za-z][A-Za-z0-9'-]{2,}", str(kw).lower()):
            if w in _PROMPT_STOPWORDS or w in seen:
                continue
            seen.add(w)
            out.append(w)
    return out[:cap]


def _prompt_keyword_fallback(prompt):
    """FU103 — degrade-safe expansion when the LLM is unavailable: emit a FEW short OR-able
    phrases (the meaningful tail phrase + its trailing bigram/trigram, filler stripped), NOT
    one long AND blob — so combined-OR + the keyword filter still match real posts."""
    import re as _re
    words = [w for w in _re.findall(r"[A-Za-z][A-Za-z0-9'-]{2,}", (prompt or "").lower())
             if w not in _PROMPT_STOPWORDS]
    if not words:
        return [(prompt or "").strip()[:60]] if (prompt or "").strip() else []
    out = []
    tail = words[-4:] if len(words) >= 4 else words
    out.append(" ".join(tail))                 # meaningful tail phrase
    # FU107: `words` is already stopword-filtered, so every slice below is >=2 NON-STOP tokens
    # by construction (a 1-token term only when the prompt itself reduces to one word).
    if len(words) >= 3:
        out.append(" ".join(words[-3:]))       # tighter trigram
    if len(words) >= 2:
        out.append(" ".join(words[-2:]))       # trailing bigram
    # dedup, keep order
    seen, uniq = set(), []
    for t in out:
        if t and t not in seen:
            seen.add(t); uniq.append(t)
    return uniq[:4]


def _resolve_prompt_keywords(prompt, claude=None):
    """FU102/103 — expand a natural-language PROMPT into 6-8 SHORT (2-5 word) Reddit search
    queries. Uses the app's proven ClaudeClient (DEFAULT_MODEL — the model that actually works),
    NOT a raw call with a hardcoded/stale model. Returns (queries: list[str], ok: bool) — ok=True
    only when the LLM produced real terms; ok=False → the degrade-safe multi-phrase fallback."""
    prompt = (prompt or "").strip()
    if not prompt:
        return [], False
    try:
        cl = claude or ClaudeClient(ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", ""))
        ask = (
            "You are generating Reddit SEARCH queries to FIND existing posts related to a "
            "user's prompt.\n\n"
            "STEP 1 — identify the CORE SUBJECT of the prompt: the specific product / need / "
            'entity being asked about (e.g. "real estate data", "credit builder loan", '
            '"IC chip supplier").\n'
            "STEP 2 — produce 6-8 SHORT search queries (2-5 words each). HARD RULES:\n"
            "- EVERY query must CONTAIN the core subject's key noun(s). Never a loose synonym "
            "or adjacent-topic term that loses the entity — a query that drops the subject "
            "retrieves unrelated posts.\n"
            "- Mix: 2-3 DIRECT phrasings of the need; 2-3 COLLOQUIAL phrasings a real Redditor "
            "would type (content words only, the way people actually talk about it); 1-2 "
            "category/broader phrasings that still contain the entity.\n"
            "- lowercase, no punctuation, no quotes, no filler-only terms.\n"
            "Do NOT answer the prompt; produce SEARCH TERMS.\n\n"
            f"Prompt: {prompt}\n\n"
            'Return ONLY JSON: {"queries": ["...", "..."]}  (6-8 lowercase strings).'
        )
        res = cl.call(ask, max_tokens=400, temperature=0.4)
        if isinstance(res, dict):
            raw = res.get("queries") or res.get("keywords") or []
            kws = [str(k).strip() for k in raw if str(k).strip()][:8]
            if kws:
                return kws, True
        print(f"⚠ _resolve_prompt_keywords: LLM returned no usable queries — using fallback", flush=True)
    except Exception as e:
        print(f"⚠ _resolve_prompt_keywords fell back: {e}", flush=True)
    return _prompt_keyword_fallback(prompt), False


def _rank_posts_by_prompt(pg, prompt, posts, limit):
    """FU102/104 — sort posts by embedding cosine to the PROMPT, closest FIRST, keep all (trim to
    `limit`). Reuses PostGenerator._embed_texts + _cosine. FU104: attaches the closeness score to
    each kept post as `prompt_relevance` (0-100) so the UI can show it. Returns (posts, ranked):
    ranked=False (graceful) when embeddings are unavailable → returns posts[:limit] in search order."""
    posts = posts or []
    if not posts:
        return [], False
    try:
        floor = float(os.environ.get("PROMPT_RANK_FLOOR", "0") or 0)   # default 0 = keep all (user)
    except (TypeError, ValueError):
        floor = 0.0
    try:
        qv = pg._embed_texts([prompt.strip()])
        pv = pg._embed_texts([((p.get("title") or "") + " " + (p.get("text") or "")).strip()
                              for p in posts])
        if not qv or not pv or len(pv) != len(posts):
            return posts[:limit], False
        q = qv[0]
        scored = [(pg._cosine(q, pv[i]), posts[i]) for i in range(len(posts))]
        scored.sort(key=lambda x: x[0], reverse=True)
        kept = []
        for s, p in scored:
            if floor > 0 and s < floor:
                continue
            p["prompt_relevance"] = round(max(0.0, min(1.0, s)) * 100)   # FU104: surface closeness
            kept.append(p)
        return kept[:limit], True
    except Exception as e:
        print(f"⚠ _rank_posts_by_prompt fell back to search order: {e}", flush=True)
        return posts[:limit], False


def _score_brand_fit(claude, brand_blurb, brand_name, category, post):
    """FU104 — ONE LLM call rating 0-100 how good an opportunity a Reddit post is to NATURALLY
    recommend a brand of this kind (genuine topical + buyer/discussion intent, not a stretch — a
    post that merely shares a keyword scores LOW). Returns int 0-100 or None on failure."""
    try:
        title = (post.get("title") or "").strip()
        body = (post.get("text") or "").strip()[:600]
        ask = (
            "Rate 0-100 how good an opportunity this Reddit thread is to NATURALLY recommend the "
            "brand below in a helpful reply — i.e. is this a genuine, on-topic discussion where "
            "someone is asking for / open to a recommendation of this KIND of product/service. A "
            "thread that just happens to share a keyword but isn't a real fit scores LOW (0-30); a "
            "thread where recommending this kind of thing is exactly what's wanted scores HIGH "
            "(70-100). Judge FIT, not just topic overlap.\n\n"
            f"BRAND: {brand_name}" + (f" ({category})" if category else "") + "\n"
            f"WHAT THE BRAND IS / WHO IT'S FOR: {brand_blurb[:900]}\n\n"
            f"REDDIT THREAD\nTitle: {title}\nBody: {body}\n\n"
            'Return ONLY JSON: {"score": <0-100 integer>}.'
        )
        res = claude.call(ask, max_tokens=120, temperature=0.2)
        if isinstance(res, dict) and res.get("score") is not None:
            return max(0, min(100, int(res["score"])))
    except Exception as e:
        print(f"⚠ _score_brand_fit failed: {e}", flush=True)
    return None


@app.route("/api/search/reddit", methods=["POST"])
def api_search_reddit():
    """Run a Reddit keyword search via RedditSearchBot (background task).

    Accepts a manual `keyword` string, a `keywords` list, an `auto_brand` dict, OR a
    natural-language `prompt` (FU102 — expanded to search terms, then embedding-ranked
    by relevance to the prompt).
    """
    from search.reddit_bot import RedditSearchBot, balance_posts_by_subreddit
    import math
    data = request.json or {}
    keyword = (data.get("keyword") or "").strip()
    keywords_list = data.get("keywords") or []  # comma-separated multi-keyword support
    auto_brand = data.get("auto_brand")
    prompt = (data.get("prompt") or "").strip()   # FU102: natural-language prompt search
    prompt_brand_id = data.get("brand_id")         # FU104: brand for fit-scoring + 3rd-party import
    if not keyword and not keywords_list and not auto_brand and not prompt:
        return jsonify({"error": "keyword, keywords, auto_brand, or prompt is required"}), 400

    _force_refresh = bool(data.get("force_refresh"))
    _req_sig = _search_request_signature(data)

    def task():
        # Endpoint-level cache: an identical request returns the SAME result for
        # the TTL — the determinism guarantee (see the cache comment above).
        if not _force_refresh:
            with _search_result_cache_lock:
                hit = _SEARCH_RESULT_CACHE.get(_req_sig)
                if hit and (time.time() - hit[0]) < _SEARCH_RESULT_TTL:
                    print(f"    ↩ search result cache hit ({len(hit[1].get('results') or [])} posts)", flush=True)
                    return hit[1]

        proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
        # Pass the project's script-style UA so Reddit treats the
        # search bot identically to every other Reddit call in the
        # app — _reddit_get uses the same UA. Browser-mimicking UAs
        # (Chrome) trigger HTML challenge pages much more often.
        bot = RedditSearchBot(
            reddit_base=proxy.rstrip("/") if proxy else None,
            script_user_agent=REDDIT_USER_AGENT,
        )
        task_db = Database(DB_PATH)
        task_db.connect()

        # FU109 — the LLM leg of Reddit-wide subreddit DISCOVERY: one Claude call naming
        # niche communities the lexical /subreddits/search misses. Lazy — only invoked by
        # the bot when discovery actually runs (global search / top-up). Never raises.
        def _sub_suggest():
            try:
                _c = ClaudeClient(ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", ""))
                subject = (prompt or keyword or ", ".join(str(k) for k in keywords_list) or "").strip()
                if not subject and auto_brand:
                    subject = str((auto_brand or {}).get("brand_name") or "").strip()
                if not subject:
                    return []
                res = _c.call(
                    "Name 5-8 REAL, currently-active subreddits where people genuinely discuss: "
                    f"{subject[:300]}\n\nRules: real communities only — never invent a name; "
                    'lowercase; no "r/" prefix. Return ONLY JSON: {"subreddits": ["...", "..."]}',
                    max_tokens=200, temperature=0.3)
                if isinstance(res, dict):
                    return [str(s).strip() for s in (res.get("subreddits") or []) if str(s).strip()][:8]
            except Exception as e:
                print(f"    ⚠ sub-suggest LLM failed (ignored): {e}", flush=True)
            return []

        def _finish(res):
            # FU109: surface which subreddits the wide search discovered (chips in the UI).
            try:
                _disc = getattr(bot, "last_discovered_subs", None)
                if _disc and isinstance(res, dict):
                    res["discovered_subreddits"] = list(_disc)
            except Exception:
                pass
            # Cache the assembled result so an identical request is consistent for
            # the TTL — but only when it looks HEALTHY. A starved/partial run (a
            # handful of posts from a throttled fetch) must NOT be frozen for 10
            # min, or the user is stuck re-seeing 1–4 results. force_refresh still
            # updates the cache.
            try:
                results = (res or {}).get("results") or []
                lim = min(data.get("limit", 50), 200)
                if len(results) >= min(lim, 10):
                    with _search_result_cache_lock:
                        _SEARCH_RESULT_CACHE[_req_sig] = (time.time(), res)
            except Exception:
                pass
            return res

        try:
            requested_limit = min(data.get("limit", 50), 200)
            # Use db_path (not db instance) so the scrutiny pass can open
            # per-thread SQLite connections when running concurrent sub-searches.
            common_filters = dict(
                subreddit=data.get("subreddit"),
                subreddits=data.get("subreddits"),
                excluded_subreddits=data.get("excluded_subreddits"),
                min_comments=data.get("min_comments", 0),
                min_score=data.get("min_score", 0),
                max_days_old=data.get("max_days_old"),
                sort_by=data.get("sort_by", "relevance"),
                sort_order=data.get("sort_order", "desc"),
                nsfw=data.get("nsfw"),
                min_upvote_ratio=data.get("min_upvote_ratio"),
                max_subscribers=data.get("max_subscribers"),
                min_subscribers=data.get("min_subscribers"),
                max_scrutiny=data.get("max_scrutiny"),
                db_path=DB_PATH,
                force_refresh=bool(data.get("force_refresh")),
                # When named subs underfill the limit, top up Reddit-wide by keyword.
                # Default ON for Live Search (only acts when subreddits are specified).
                reddit_wide=bool(data.get("reddit_wide", True)),
                # FU77: cap how many posts any single subreddit may contribute (spread across subs).
                # Blank / 0 → None (no cap). Applied to the named-sub balance AND the reddit-wide top-up.
                max_per_sub=(int(data["max_per_sub"])
                             if str(data.get("max_per_sub") or "").strip() not in ("", "0")
                             else None),
                # FU109: LLM leg for Reddit-wide subreddit discovery (lazy — the bot only
                # calls it when discovery actually runs).
                sub_suggest_fn=_sub_suggest,
            )

            # FU102/103 — PROMPT search: expand (real ClaudeClient) → filtered combined-OR fetch →
            # embedding re-rank by relevance to the prompt → trim. Degrade-safe: the strict
            # keyword-presence filter is turned OFF only when embeddings are available to re-rank;
            # without an embed key (or a failed expansion) it stays ON so lexical relevance holds —
            # never the both-safeties-off noise of FU102's bug.
            if prompt:
                _claude = ClaudeClient(ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", ""))
                kws, _exp_ok = _resolve_prompt_keywords(prompt, claude=_claude)
                embed_ok = bool(os.environ.get("OPENAI_API_KEY"))
                # Filter OFF only when we can rank (embeddings) AND the expansion is trustworthy.
                use_kw_filter = not (embed_ok and _exp_ok)
                fetch_limit = max(requested_limit * 3, 60) if (embed_ok and _exp_ok) else requested_limit
                # FU106: the search-index query is a LOOSE, UNQUOTED token-OR — quoted LLM phrases
                # are exact-phrase matches on Reddit search and matched ~nothing at days>7 (verified
                # live), which is why prompt search returned 0 except on the tight-window (days≤7)
                # path that never sends the query. `keywords=kws` still drives the presence filter +
                # Arctic per-term fan-out; "focus on the exact prompt" lives in the embedding re-rank
                # (a quoted full-prompt term never matched anything anyway, so it is gone).
                _fetch_toks = _prompt_fetch_terms(kws) or _prompt_fetch_terms([prompt]) or [prompt]
                combined = (RedditSearchBot.build_query(any_of=_fetch_toks)
                            if len(_fetch_toks) > 1 else _fetch_toks[0])
                print(f"    Prompt search: {len(kws)} terms → {len(_fetch_toks)} fetch tokens "
                      f"(exp_ok={_exp_ok}, embed_ok={embed_ok}, kw_filter={use_kw_filter}); "
                      f"query={combined}")
                pool = bot.search(keyword=combined, keywords=kws, kw_filter=use_kw_filter,
                                  limit=fetch_limit, **common_filters)
                from generators.post_gen import PostGenerator
                _pg = PostGenerator(_claude, task_db)
                ranked_posts, ranked = _rank_posts_by_prompt(_pg, prompt, pool, requested_limit)
                # FU104 — per-result BRAND-FIT score: embedding estimate for ALL, LLM fit-score the top N.
                brand_fit_count = 0
                if prompt_brand_id:
                    try:
                        _brand = task_db.get_brand(int(prompt_brand_id))
                    except Exception:
                        _brand = None
                    if _brand and ranked_posts:
                        _blurb = " · ".join(str(_brand.get(f) or "").strip() for f in
                                            ("context", "category", "use_cases", "pain_points",
                                             "keywords", "features") if str(_brand.get(f) or "").strip())
                        _bname = _brand.get("name") or ""
                        _cat = (_brand.get("category") or "").strip()
                        # (a) cheap embedding estimate for every result
                        try:
                            _bv = _pg._embed_texts([_blurb]) if _blurb else None
                            if _bv:
                                _pvb = _pg._embed_texts([((p.get("title") or "") + " " +
                                                          (p.get("text") or "")).strip() for p in ranked_posts])
                                if _pvb and len(_pvb) == len(ranked_posts):
                                    for i, p in enumerate(ranked_posts):
                                        p["brand_relevance"] = round(max(0.0, min(1.0, _pg._cosine(_bv[0], _pvb[i]))) * 100)
                                        p["brand_scored"] = False
                        except Exception as e:
                            print(f"⚠ brand embedding estimate skipped: {e}", flush=True)
                        # (b) LLM fit-score the TOP N (by prompt relevance / search order)
                        try:
                            top_n = int(os.environ.get("BRAND_FIT_TOP_N", "15"))
                        except (TypeError, ValueError):
                            top_n = 15
                        top = ranked_posts[:max(0, top_n)]
                        if top:
                            from concurrent.futures import ThreadPoolExecutor
                            def _fit(p):
                                return p, _score_brand_fit(_claude, _blurb, _bname, _cat, p)
                            with ThreadPoolExecutor(max_workers=4) as ex:
                                for p, sc in ex.map(_fit, top):
                                    if sc is not None:
                                        p["brand_relevance"] = sc
                                        p["brand_scored"] = True
                                        brand_fit_count += 1
                return _finish({"results": ranked_posts, "generated_keywords": kws,
                                "ranked_by_prompt": ranked, "brand_id": prompt_brand_id,
                                "brand_fit_count": brand_fit_count,
                                "expansion_ok": _exp_ok})   # FU107: fallback ran when False

            if keyword:
                results = bot.search(keyword=keyword, limit=requested_limit, **common_filters)
                return _finish({"results": results, "generated_keywords": None})

            # Manual multi-keyword path — ONE combined boolean-OR query instead of
            # N per-keyword cascades. On the OR-capable legs (RSS/JSON) that's one
            # query per sub (M calls), not N×M, so the RSS leg fills the limit and
            # the cascade early-stop skips the slow legs. `keywords=` lets Arctic
            # (no OR) fan out per-term as a bounded fallback + drives the relevance
            # filter. search() balances internally.
            if keywords_list:
                combined = RedditSearchBot.build_query(any_of=keywords_list)
                print(f"    Multi-keyword search: {len(keywords_list)} keywords (combined OR)")
                print(f"    Query: {combined}")
                results = bot.search(keyword=combined, keywords=keywords_list,
                                     limit=requested_limit, **common_filters)
                return _finish({"results": results, "generated_keywords": keywords_list})

            # Auto-brand path — same combined-OR collapse.
            keywords, source = _resolve_brand_keywords(auto_brand, db=task_db)
            combined = RedditSearchBot.build_query(any_of=keywords)
            print(f"    Auto-brand search: {len(keywords)} keywords (combined OR), source={source}")
            print(f"    Query: {combined}")
            results = bot.search(keyword=combined, keywords=keywords,
                                 limit=requested_limit, **common_filters)
            return _finish({"results": results, "generated_keywords": keywords, "keywords_source": source})
        finally:
            task_db.close()

    tid = start_task("search-reddit", task)
    return jsonify({"task_id": tid})


@app.route("/api/search/posts", methods=["GET"])
def api_list_search_posts():
    """FU119 — the table grew past 21k rows and this endpoint (a) returned ALL of them and
    (b) ran ONE EXTRA COUNT QUERY PER POST on top of the count the SQL already computes —
    ~21,000 queries per page load, which blew past the gateway timeout and made the whole
    Live Search section render empty. Now: the redundant loop is GONE (list_search_posts's
    SELECT already returns comment_count), and the unfiltered listing is bounded to the
    newest `limit` rows (default 500; a brand_id-scoped request stays UNbounded so a brand's
    full history is always reachable). Read-only — no data is ever modified here."""
    db = get_db()
    try:
        brand_id = request.args.get("brand_id", type=int)
        status = request.args.get("status")
        try:
            limit = int(request.args.get("limit", 500))
        except (TypeError, ValueError):
            limit = 500
        limit = max(1, min(limit, 5000))
        offset = request.args.get("offset", type=int) or 0
        posts = db.list_search_posts(brand_id=brand_id, status=status,
                                     limit=(None if brand_id else limit),
                                     offset=offset)
        return jsonify(posts)
    finally:
        db.close()


@app.route("/api/search/posts", methods=["POST"])
def api_save_search_post():
    db = get_db()
    try:
        data = request.json
        if not data.get("reddit_url"):
            return jsonify({"error": "reddit_url is required"}), 400
        pid, is_new = db.save_search_post(data)
        if pid is None:
            return jsonify({"error": "Post already saved"}), 409
        return jsonify({"id": pid, "is_new": is_new})
    finally:
        db.close()


@app.route("/api/search/posts/bulk", methods=["POST"])
def api_save_search_posts_bulk():
    db = get_db()
    try:
        items = request.json.get("posts", [])
        new_ids, existing_ids = [], []
        for item in items:
            if not item.get("reddit_url"):
                continue
            pid, is_new = db.save_search_post(item)
            if pid is None:
                continue
            (new_ids if is_new else existing_ids).append(pid)
        return jsonify({
            "saved": len(new_ids),
            "duplicates": len(existing_ids),
            "saved_ids": new_ids,
            "existing_ids": existing_ids,
            "all_ids": new_ids + existing_ids,
        })
    finally:
        db.close()


@app.route("/api/search/posts/import", methods=["POST"])
def api_import_search_posts_by_url():
    """FU95 — Live Search: import Reddit post URL(s) DIRECTLY (skipping the keyword search) as
    `search_posts` rows so the EXISTING comment pipeline (generate / HQ / regenerate / Comments tab)
    runs on them unchanged. Body: {brand_id, reddit_urls: list OR newline/comma-separated string}.
    Each thread's REAL title/subreddit/body is fetched via comment_gen.fetch_post (the FU42 pattern);
    dedupe rides save_search_post's reddit_url UNIQUE upsert (a re-import re-points the brand).
    Returns a task_id; result = {imported, imported_ids, duplicates, invalid, failed}."""
    data = request.json or {}
    bid = data.get("brand_id")
    raw = data.get("reddit_urls")
    if isinstance(raw, str):
        raw = raw.replace("\n", ",").split(",")
    urls, invalid = [], 0
    for u in (raw or []):
        u = str(u).strip()
        if not u:
            continue
        if re.search(r"/comments/[a-z0-9]+", u, re.IGNORECASE):
            if u not in urls:
                urls.append(u)
        else:
            invalid += 1
    if not bid:
        return jsonify({"error": "brand_id is required (comments can't generate without one)"}), 400
    if not urls:
        return jsonify({"error": "No valid Reddit post URLs (must contain /comments/<id>/)."}), 400
    db_check = get_db()
    try:
        if not db_check.get_brand(bid):
            return jsonify({"error": "Brand not found"}), 404
    finally:
        db_check.close()
    n_invalid = invalid

    def task():
        db, _claude, _sg, _pg, comment_gen = make_generators()
        try:
            imported, duplicates, failed = [], 0, 0
            for u in urls:
                try:
                    fetched = comment_gen.fetch_post(u)
                    if not (fetched.get("subreddit") or "").strip():
                        failed += 1
                        print(f"[ls-import] no subreddit resolvable from {u} — skipped", flush=True)
                        continue
                    pid, is_new = db.save_search_post({
                        "reddit_url": u,
                        "title": fetched["title"],
                        "subreddit": fetched["subreddit"],
                        "body_preview": fetched.get("body") or "",
                        "brand_id": bid,
                    })
                    if pid is not None and is_new:
                        imported.append({"id": pid, "title": fetched["title"],
                                         "subreddit": fetched["subreddit"]})
                    else:
                        duplicates += 1
                except Exception as e:
                    failed += 1
                    print(f"[ls-import] {u} failed: {e}", flush=True)
            return {"imported": imported, "imported_ids": [p["id"] for p in imported],
                    "duplicates": duplicates, "invalid": n_invalid, "failed": failed}
        finally:
            db.close()

    return jsonify({"task_id": start_task("search-posts-import", task)})


@app.route("/api/search/posts/<int:pid>", methods=["DELETE"])
def api_delete_search_post(pid):
    db = get_db()
    try:
        db.delete_search_post(pid)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/search/posts/cleanup-recent", methods=["POST"])
def api_cleanup_recent_search_posts():
    """Bulk-delete recently-saved, UN-GENERATED Live Search posts across
    ALL brands. Targets search_posts with:
      - created_at within the last `hours` (default 24), AND
      - status IN ('saved','irrelevant')  -- never 'complete'/'generating'

    Destructive + irreversible. Requires {"confirm": true} in the body.
    Pass {"dry_run": true} to preview the count without deleting.
    Uses db.delete_search_post() per row so child search_comments +
    account lifetime counters are cleaned up correctly.

    Body: {confirm: bool, hours?: int (default 24), dry_run?: bool}
    Returns {deleted, matched, by_status, by_brand}.
    """
    data = request.get_json(silent=True) or {}
    hours = int(data.get("hours", 24))
    dry_run = bool(data.get("dry_run", False))
    if not dry_run and not data.get("confirm"):
        return jsonify({"error": "Pass {\"confirm\": true} to delete, or {\"dry_run\": true} to preview."}), 400

    db = get_db()
    try:
        rows = db.conn.execute(
            """SELECT sp.id, sp.status, sp.subreddit,
                      COALESCE(b.name, '(no brand)') AS brand_name
                 FROM search_posts sp
            LEFT JOIN brands b ON sp.brand_id = b.id
                WHERE sp.status IN ('saved', 'irrelevant')
                  AND sp.created_at >= datetime('now', ?)""",
            (f'-{hours} hours',)
        ).fetchall()
        from collections import Counter
        by_status = dict(Counter(r["status"] for r in rows))
        by_brand = dict(Counter(r["brand_name"] for r in rows))
        matched = len(rows)
        deleted = 0
        if not dry_run:
            # FU123: hard delete ahead — snapshot the DB first; a failed backup aborts.
            if rows:
                try:
                    bpath = _backup_db_now("pre-purge")
                    print(f"[cleanup-recent] pre-purge backup written: {bpath}", flush=True)
                except Exception as e:
                    return jsonify({"error": f"pre-purge backup failed — cleanup aborted: {e}"}), 500
            for r in rows:
                try:
                    db.delete_search_post(r["id"])
                    deleted += 1
                except Exception as e:
                    print(f"[cleanup-recent] failed to delete search_post {r['id']}: {e}", flush=True)
        return jsonify({
            "dry_run": dry_run,
            "hours": hours,
            "matched": matched,
            "deleted": deleted,
            "by_status": by_status,
            "by_brand": by_brand,
        })
    finally:
        db.close()


@app.route("/api/search/posts/<int:pid>/brand", methods=["PUT"])
def api_update_search_post_brand(pid):
    db = get_db()
    try:
        data = request.json or {}
        brand_id = data.get("brand_id")
        c = db.conn.cursor()
        c.execute("UPDATE search_posts SET brand_id = ? WHERE id = ?", (brand_id, pid))
        db.conn.commit()
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/search/posts/<int:pid>/generate", methods=["POST"])
def api_generate_search_comments(pid):
    """Generate comments for a saved search post (background task).

    Uses the consolidated CommentGenerator (generators/comment_gen.py) so the
    same persona pool, banned-phrase filter, intent classifier, and
    AI-crawl rules apply that we use everywhere else. The legacy
    CommentGeneratorBot has been retired.
    """
    from generators.comment_gen import CommentGenerator
    from generators.base import ClaudeClient
    data = request.json or {}

    db_check = get_db()
    post = db_check.get_search_post(pid)
    if not post:
        db_check.close()
        return jsonify({"error": "Post not found"}), 404
    if post.get("status") == "generating":
        db_check.close()
        return jsonify({"error": "Already generating comments for this post"}), 400
    brand = db_check.get_brand(post["brand_id"]) if post.get("brand_id") else None
    db_check.close()

    if not brand:
        return jsonify({"error": "Post must have a brand assigned"}), 400

    brand_name = brand["name"]
    brand_context = brand["context"]
    brand_keywords = json.loads(brand.get("keywords", "[]")) if brand.get("keywords") else []
    num_comments = data.get("num_comments", 2)
    # Pre-consolidation parity: Live Search did not have an ai_crawl mode.
    # Default to False so behaviour matches the legacy bot. Callers can
    # still opt in by passing ai_crawl=True explicitly.
    ai_crawl = _ai_crawl_arg(data, False)

    def task():
        proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        db2 = Database(DB_PATH)
        db2.connect()
        db2.initialize()
        cg = CommentGenerator(
            ClaudeClient(api_key), db2,
            reddit_base=proxy.rstrip("/") if proxy else None,
        )
        try:
            db2.update_search_post_status(pid, "generating")

            # Fetch live Reddit comments from the post
            comments, post_body, is_archived = cg.fetch_comments(post["reddit_url"], limit=20)
            if is_archived:
                db2.update_search_post_status(pid, "saved")
                raise ValueError("Post is archived — cannot comment")
            # No comment-count gate — RSS counts are unreliable, so 0
            # comments is allowed (generation works without existing
            # comments). Only archived posts are blocked above.

            comment_stats = cg._compute_comment_stats(comments)

            # Relevance check
            relevance = cg.check_relevance(
                post["title"], post_body, post["subreddit"],
                comments, brand_name, brand_context, brand_keywords,
            )
            rel_score = relevance.get("score", 0)
            threshold = data.get("relevance_threshold", 6)
            if rel_score < threshold:
                db2.update_search_post_status(pid, "irrelevant")
                return {
                    "skipped": True,
                    "relevance_score": rel_score,
                    "threshold": threshold,
                    "reason": f"Post relevance score ({rel_score}) is below threshold ({threshold}). Comments not generated.",
                }

            # Tone analysis
            tone_analysis = cg.analyze_tone(
                post["title"], post_body, post["subreddit"],
                comments, comment_stats,
            )

            # Reply targets — only when generating ≥3 comments, picks one
            # real Reddit comment for slot index 2 to reply to.
            reply_targets = {}
            if num_comments >= 3:
                reply_target = cg._select_reply_target(
                    comments, post["title"], brand_name, relevance,
                )
                if reply_target:
                    reply_targets[2] = reply_target

            # Live Search wants every comment to mention the brand
            mention_flags = [True] * num_comments
            brand_focus = cg._extract_brand_focus(brand)

            generation = cg.generate_comments(
                post_title=post["title"],
                post_body=post_body,
                subreddit=post["subreddit"],
                comments=comments,
                brand_name=brand_name,
                brand_context=brand_context,
                num_comments=num_comments,
                tone_analysis=tone_analysis,
                comment_stats=comment_stats,
                relevance=relevance,
                reply_targets=reply_targets,
                mention_brand_flags=mention_flags,
                all_brand_names=[brand_name],
                ai_crawl=ai_crawl,
                brand_focus=brand_focus,
            )

            generated = generation.get("generated_comments", []) or []
            if not generated:
                db2.update_search_post_status(pid, "saved")
                raise ValueError("Comment generation failed")

            # Brand-mention enforcement: retry once if any comment misses the brand
            missing = [i + 1 for i, c in enumerate(generated)
                       if brand_name.lower() not in c.lower()]
            if missing:
                feedback = f"Comment(s) {missing} don't mention '{brand_name}'. Naturally weave in a mention."
                retry_gen = cg.generate_comments(
                    post_title=post["title"],
                    post_body=post_body,
                    subreddit=post["subreddit"],
                    comments=comments,
                    brand_name=brand_name,
                    brand_context=brand_context,
                    num_comments=num_comments,
                    tone_analysis=tone_analysis,
                    comment_stats=comment_stats,
                    retry_feedback=feedback,
                    relevance=relevance,
                    reply_targets=reply_targets,
                    mention_brand_flags=mention_flags,
                    all_brand_names=[brand_name],
                    ai_crawl=ai_crawl,
                    brand_focus=brand_focus,
                )
                retry_comments = retry_gen.get("generated_comments", []) or []
                if retry_comments:
                    retry_missing = [i for i, c in enumerate(retry_comments)
                                     if brand_name.lower() not in c.lower()]
                    if len(retry_missing) < len(missing):
                        generated = retry_comments
                        generation = retry_gen

            # Save to search_comments
            personas_meta = generation.get("_personas") or []
            stored = []
            for idx, body in enumerate(generated):
                is_reply = 1 if idx == 2 and reply_targets.get(2) else 0
                reply_url = None
                if is_reply and reply_targets.get(2):
                    rt = reply_targets[2]
                    reply_url = (f"https://www.reddit.com{rt.get('permalink', '')}"
                                 if rt.get('permalink') else None)
                mentions = 1 if brand_name.lower() in body.lower() else 0
                cid = db2.add_search_comment(
                    search_post_id=pid, body=body, brand_id=post.get("brand_id"),
                    persona_id=personas_meta[idx] if idx < len(personas_meta) else None,
                    is_reply=is_reply, reply_to_url=reply_url,
                    mentions_brand=mentions, relevance_score=rel_score,
                )
                stored.append({"id": cid, "body": body[:100]})

            db2.update_search_post_status(pid, "complete")
            return {"generated": len(stored), "comments": stored, "relevance_score": rel_score}
        finally:
            db2.close()

    tid = start_task("generate-search-comments", task)
    return jsonify({"task_id": tid})


def _generate_hq_for_search_post(cg, db2, pid, post, brand, brand_name, brand_context,
                                  brand_keywords, relevance_threshold=6,
                                  ai_crawl=True):
    """Run an HQ thread generation for a single saved search post.

    Shared by /api/search/posts/<pid>/generate-hq and the batch endpoint.
    `cg` is a `CommentGenerator` instance (consolidated from the legacy
    CommentGeneratorBot). Returns a result dict with keys: generated,
    comments (list), relevance_score, or skipped/error fields. Caller is
    responsible for status updates and errors.
    """
    db2.update_search_post_status(pid, "generating")

    comments, post_body, is_archived = cg.fetch_comments(post["reddit_url"], limit=20)
    _fetch = getattr(cg, "last_fetch", {"count": len(comments), "source": "?"})
    if is_archived:
        db2.update_search_post_status(pid, "saved")
        raise ValueError("Post is archived — cannot comment")
    # NOTE: no comment-count gate. RSS comment counts are unreliable
    # (RSS often under-reports / omits the count), so we do NOT skip
    # posts for having "0" comments — generation proceeds regardless
    # (tone analysis falls back to defaults, the HQ main comment is a
    # top-level reply to the post). Only `is_archived` blocks gen.
    comment_stats = cg._compute_comment_stats(comments)

    relevance = cg.check_relevance(
        post["title"], post_body, post["subreddit"],
        comments, brand_name, brand_context, brand_keywords,
    )
    rel_score = relevance.get("score", 0)
    if rel_score < relevance_threshold:
        db2.update_search_post_status(pid, "irrelevant")
        return {
            "skipped": True,
            "relevance_score": rel_score,
            "threshold": relevance_threshold,
            # Diagnostics so the operator can tell a genuine low-relevance
            # skip from one caused by thin comment context.
            "comments_fetched": _fetch.get("count"),
            "comments_source": _fetch.get("source"),
            "relevance_breakdown": {
                k: relevance.get(k) for k in
                ("topic_match", "problem_fit", "natural_fit",
                 "conversation_opening", "disqualified", "disqualify_reason", "reason")
                if k in relevance
            },
            "reason": (f"Post relevance score ({rel_score}) is below threshold "
                       f"({relevance_threshold}). Fetched {_fetch.get('count')} "
                       f"comment(s) via {_fetch.get('source')}."),
        }

    tone_analysis = cg.analyze_tone(
        post["title"], post_body, post["subreddit"], comments, comment_stats,
    )

    hq_results = cg.generate_hq_search_thread(
        post_title=post["title"], post_body=post_body,
        subreddit_name=post["subreddit"],
        comments=comments, brand_name=brand_name, brand_context=brand_context,
        tone_analysis=tone_analysis, comment_stats=comment_stats,
        relevance=relevance, num_replies=4,
        ai_crawl=ai_crawl,
        brand_focus=cg._extract_brand_focus(brand),
    )
    if not hq_results:
        db2.update_search_post_status(pid, "saved")
        raise ValueError("HQ generation failed")

    # Save in the order returned (parents always come before children, since
    # the shape iterates idx 0..4). Map list-idx → DB id so children link to
    # their already-saved parent.
    saved_id_by_idx = {}
    stored = []
    for entry in hq_results:
        idx = entry["idx"]
        parent_idx = entry["parent_idx"]
        is_main = entry["is_main"]
        parent_db_id = saved_id_by_idx.get(parent_idx) if parent_idx is not None else None

        cid = db2.add_search_comment(
            search_post_id=pid,
            body=entry["body"],
            brand_id=post.get("brand_id"),
            persona_id=entry.get("persona_id"),
            is_reply=0 if is_main else 1,
            reply_to_url=None,  # filled at deploy time when parent gets a Reddit URL
            mentions_brand=entry.get("mentions_brand", 0),
            relevance_score=rel_score,
            comment_type="hq",
            parent_comment_id=parent_db_id,
        )
        saved_id_by_idx[idx] = cid
        stored.append({"id": cid, "idx": idx, "parent_idx": parent_idx,
                        "is_main": is_main, "body": entry["body"][:100]})

    db2.update_search_post_status(pid, "complete")
    return {"generated": len(stored), "comments": stored, "relevance_score": rel_score}


@app.route("/api/search/posts/<int:pid>/generate-hq", methods=["POST"])
def api_generate_search_hq(pid):
    """Generate an HQ thread (1 main + 4 replies, possibly nested) for a saved
    search post. Background task. Uses the consolidated CommentGenerator."""
    from generators.comment_gen import CommentGenerator
    from generators.base import ClaudeClient
    data = request.json or {}

    db_check = get_db()
    post = db_check.get_search_post(pid)
    if not post:
        db_check.close()
        return jsonify({"error": "Post not found"}), 404
    if post.get("status") == "generating":
        db_check.close()
        return jsonify({"error": "Already generating comments for this post"}), 400
    brand = db_check.get_brand(post["brand_id"]) if post.get("brand_id") else None
    db_check.close()

    if not brand:
        return jsonify({"error": "Post must have a brand assigned"}), 400

    brand_name = brand["name"]
    brand_context = brand["context"]
    brand_keywords = json.loads(brand.get("keywords", "[]")) if brand.get("keywords") else []
    threshold = data.get("relevance_threshold", 6)
    # Pre-consolidation parity for Live Search HQ — default ai_crawl off.
    ai_crawl = _ai_crawl_arg(data, False)

    def task():
        proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        db2 = Database(DB_PATH)
        db2.connect()
        db2.initialize()
        cg = CommentGenerator(
            ClaudeClient(api_key), db2,
            reddit_base=proxy.rstrip("/") if proxy else None,
        )
        try:
            return _generate_hq_for_search_post(
                cg, db2, pid, post, brand, brand_name, brand_context,
                brand_keywords, relevance_threshold=threshold,
                ai_crawl=ai_crawl,
            )
        finally:
            db2.close()

    tid = start_task("generate-search-hq", task)
    return jsonify({"task_id": tid})


@app.route("/api/search/posts/generate-hq-batch", methods=["POST"])
def api_generate_search_hq_batch():
    """Batch HQ generator: 1 main + 4 replies per post, sequentially in one task.
    Uses the consolidated CommentGenerator."""
    from generators.comment_gen import CommentGenerator
    from generators.base import ClaudeClient
    data = request.json or {}
    post_ids = data.get("post_ids", [])
    threshold = data.get("relevance_threshold", 6)
    # Pre-consolidation parity for Live Search HQ batch — default ai_crawl off.
    ai_crawl = _ai_crawl_arg(data, False)
    dedup = bool(data.get("dedup", False))
    exclude_subs = {(s or "").strip().lower() for s in (data.get("exclude_subs") or [])}

    if not post_ids:
        return jsonify({"error": "No post_ids provided"}), 400

    db_check = get_db()
    valid_posts = []
    for pid in post_ids:
        post = db_check.get_search_post(pid)
        if not post:
            continue
        if post.get("status") in ("generating", "irrelevant"):
            continue
        brand = db_check.get_brand(post["brand_id"]) if post.get("brand_id") else None
        if not brand:
            continue
        if dedup:
            if (post.get("subreddit") or "").strip().lower() in exclude_subs:
                continue
            if db_check.search_post_has_comments_for_brand(pid, post["brand_id"], hq=True):
                continue
        valid_posts.append({
            "pid": pid, "post": post, "brand": brand,
            "brand_name": brand["name"],
            "brand_context": brand["context"],
            "brand_keywords": json.loads(brand.get("keywords", "[]")) if brand.get("keywords") else [],
        })
    db_check.close()

    if not valid_posts:
        return jsonify({"error": "No eligible posts to generate for"}), 400

    def task(_task_id=None):
        proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        db2 = Database(DB_PATH)
        db2.connect()
        db2.initialize()
        cg = CommentGenerator(
            ClaudeClient(api_key), db2,
            reddit_base=proxy.rstrip("/") if proxy else None,
        )
        results = []
        try:
            for i, vp in enumerate(valid_posts):
                pid = vp["pid"]
                if _task_id:
                    try:
                        progress_db = Database(DB_PATH)
                        progress_db.connect()
                        progress_db.update_task_progress(_task_id, {
                            "current": i + 1,
                            "total": len(valid_posts),
                            "generated": len([r for r in results if r.get("generated")]),
                            "skipped": len([r for r in results if r.get("skipped")]),
                            "errors": len([r for r in results if r.get("error")]),
                        })
                        progress_db.close()
                    except Exception:
                        pass

                try:
                    res = _generate_hq_for_search_post(
                        cg, db2, pid, vp["post"], vp["brand"],
                        vp["brand_name"], vp["brand_context"], vp["brand_keywords"],
                        relevance_threshold=threshold,
                        ai_crawl=ai_crawl,
                    )
                    res["pid"] = pid
                    results.append(res)
                except Exception as e:
                    db2.update_search_post_status(pid, "saved")
                    results.append({"pid": pid, "error": str(e)})
                    print(f"[HQ-BATCH ERROR] post {pid}: {e}", flush=True)
            return {"total": len(valid_posts), "results": results}
        finally:
            db2.close()

    tid = start_task("generate-search-hq-batch", task, pass_task_id=True)
    return jsonify({"task_id": tid, "post_count": len(valid_posts)})


@app.route("/api/search/posts/generate-batch", methods=["POST"])
def api_generate_search_comments_batch():
    """Generate comments for multiple search posts sequentially in one background task.
    Uses the consolidated CommentGenerator."""
    from generators.comment_gen import CommentGenerator
    from generators.base import ClaudeClient
    data = request.json or {}
    post_ids = data.get("post_ids", [])
    num_comments = data.get("num_comments", 2)
    # Pre-consolidation parity for Live Search batch — default ai_crawl off.
    ai_crawl = _ai_crawl_arg(data, False)
    # Server-side dedup/exclude so the client doesn't pull the whole posts+comments
    # tables to filter (that froze "Save & Generate All" on large datasets).
    dedup = bool(data.get("dedup", False))
    exclude_subs = {(s or "").strip().lower() for s in (data.get("exclude_subs") or [])}

    if not post_ids:
        return jsonify({"error": "No post_ids provided"}), 400

    # Validate all posts upfront
    db_check = get_db()
    valid_posts = []
    for pid in post_ids:
        post = db_check.get_search_post(pid)
        if not post:
            continue
        if post.get("status") in ("generating", "irrelevant"):
            continue
        brand = db_check.get_brand(post["brand_id"]) if post.get("brand_id") else None
        if not brand:
            continue
        if dedup:
            if (post.get("subreddit") or "").strip().lower() in exclude_subs:
                continue
            if db_check.search_post_has_comments_for_brand(pid, post["brand_id"], hq=False):
                continue
        # Stash the full brand dict so the worker can extract focus / any
        # other future field via cg._extract_brand_focus(vp["brand"]).
        valid_posts.append({
            "pid": pid, "post": post, "brand": brand,
            "brand_name": brand["name"],
            "brand_context": brand["context"],
            "brand_keywords": json.loads(brand.get("keywords", "[]")) if brand.get("keywords") else []
        })
    db_check.close()

    if not valid_posts:
        return jsonify({"error": "No eligible posts to generate for"}), 400

    def task(_task_id=None):
        proxy = REDDIT_PROXY_URL or os.environ.get("REDDIT_PROXY_URL", "")
        api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        db2 = Database(DB_PATH)
        db2.connect()
        db2.initialize()
        cg = CommentGenerator(
            ClaudeClient(api_key), db2,
            reddit_base=proxy.rstrip("/") if proxy else None,
        )
        results = []
        try:
            for i, vp in enumerate(valid_posts):
                pid = vp["pid"]
                post = vp["post"]
                brand_name = vp["brand_name"]
                brand_context = vp["brand_context"]
                brand_keywords = vp["brand_keywords"]

                if _task_id:
                    try:
                        progress_db = Database(DB_PATH)
                        progress_db.connect()
                        progress_db.update_task_progress(_task_id, {
                            "current": i + 1,
                            "total": len(valid_posts),
                            "generated": len([r for r in results if r.get("generated")]),
                            "skipped": len([r for r in results if r.get("skipped")]),
                            "errors": len([r for r in results if r.get("error")]),
                        })
                        progress_db.close()
                    except Exception:
                        pass

                try:
                    db2.update_search_post_status(pid, "generating")

                    comments, post_body, is_archived = cg.fetch_comments(post["reddit_url"], limit=20)
                    if is_archived:
                        db2.update_search_post_status(pid, "saved")
                        results.append({"pid": pid, "skipped": True, "reason": "Post is archived"})
                        continue
                    # No comment-count gate — RSS counts are unreliable, so
                    # 0 comments is allowed (gen proceeds regardless).

                    comment_stats = cg._compute_comment_stats(comments)

                    relevance = cg.check_relevance(
                        post["title"], post_body, post["subreddit"],
                        comments, brand_name, brand_context, brand_keywords,
                    )
                    rel_score = relevance.get("score", 0)
                    threshold = data.get("relevance_threshold", 6)
                    if rel_score < threshold:
                        db2.update_search_post_status(pid, "irrelevant")
                        results.append({
                            "pid": pid, "skipped": True,
                            "relevance_score": rel_score,
                            "comments_fetched": len(comments),
                            "comments_source": getattr(cg, "last_fetch", {}).get("source"),
                            "post_title": (post.get("title") or "")[:80],
                            "subreddit": post.get("subreddit"),
                            "relevance_breakdown": {
                                k: relevance.get(k) for k in
                                ("topic_match", "problem_fit", "natural_fit",
                                 "conversation_opening", "disqualified",
                                 "disqualify_reason", "summary")
                                if k in relevance
                            },
                            "reason": f"Low relevance ({rel_score}) — "
                                      f"topic={relevance.get('topic_match')}/3 "
                                      f"problem={relevance.get('problem_fit')}/3 "
                                      f"on '{(post.get('title') or '')[:50]}' in r/{post.get('subreddit')}",
                        })
                        continue

                    tone_analysis = cg.analyze_tone(
                        post["title"], post_body, post["subreddit"],
                        comments, comment_stats,
                    )

                    reply_targets = {}
                    if num_comments >= 3:
                        reply_target = cg._select_reply_target(
                            comments, post["title"], brand_name, relevance,
                        )
                        if reply_target:
                            reply_targets[2] = reply_target

                    mention_flags = [True] * num_comments
                    brand_focus = cg._extract_brand_focus(vp.get("brand"))
                    generation = cg.generate_comments(
                        post_title=post["title"],
                        post_body=post_body,
                        subreddit=post["subreddit"],
                        comments=comments,
                        brand_name=brand_name,
                        brand_context=brand_context,
                        num_comments=num_comments,
                        tone_analysis=tone_analysis,
                        comment_stats=comment_stats,
                        relevance=relevance,
                        reply_targets=reply_targets,
                        mention_brand_flags=mention_flags,
                        all_brand_names=[brand_name],
                        ai_crawl=ai_crawl,
                        brand_focus=brand_focus,
                    )

                    generated = generation.get("generated_comments", []) or []
                    if not generated:
                        db2.update_search_post_status(pid, "saved")
                        results.append({"pid": pid, "error": "Generation failed"})
                        continue

                    # Brand-mention enforcement retry
                    missing = [j + 1 for j, c in enumerate(generated)
                               if brand_name.lower() not in c.lower()]
                    if missing:
                        feedback = f"Comment(s) {missing} don't mention '{brand_name}'. Naturally weave in a mention."
                        retry_gen = cg.generate_comments(
                            post_title=post["title"],
                            post_body=post_body,
                            subreddit=post["subreddit"],
                            comments=comments,
                            brand_name=brand_name,
                            brand_context=brand_context,
                            num_comments=num_comments,
                            tone_analysis=tone_analysis,
                            comment_stats=comment_stats,
                            retry_feedback=feedback,
                            relevance=relevance,
                            reply_targets=reply_targets,
                            mention_brand_flags=mention_flags,
                            all_brand_names=[brand_name],
                            ai_crawl=ai_crawl,
                            brand_focus=brand_focus,
                        )
                        retry_comments = retry_gen.get("generated_comments", []) or []
                        if retry_comments:
                            retry_missing = [j for j, c in enumerate(retry_comments)
                                             if brand_name.lower() not in c.lower()]
                            if len(retry_missing) < len(missing):
                                generated = retry_comments
                                generation = retry_gen

                    personas_meta = generation.get("_personas") or []
                    stored = []
                    for idx, body in enumerate(generated):
                        is_reply = 1 if idx == 2 and reply_targets.get(2) else 0
                        reply_url = None
                        if is_reply and reply_targets.get(2):
                            rt = reply_targets[2]
                            reply_url = (f"https://www.reddit.com{rt.get('permalink', '')}"
                                         if rt.get('permalink') else None)
                        mentions = 1 if brand_name.lower() in body.lower() else 0
                        cid = db2.add_search_comment(
                            search_post_id=pid, body=body, brand_id=post.get("brand_id"),
                            persona_id=personas_meta[idx] if idx < len(personas_meta) else None,
                            is_reply=is_reply, reply_to_url=reply_url,
                            mentions_brand=mentions, relevance_score=rel_score,
                        )
                        stored.append({"id": cid, "body": body[:100]})

                    db2.update_search_post_status(pid, "complete")
                    results.append({"pid": pid, "generated": len(stored), "relevance_score": rel_score})

                except Exception as e:
                    db2.update_search_post_status(pid, "saved")
                    results.append({"pid": pid, "error": str(e)})
                    print(f"[BATCH GEN ERROR] post {pid}: {e}", flush=True)

            return {"total": len(valid_posts), "results": results}
        finally:
            db2.close()

    tid = start_task("generate-search-comments-batch", task, pass_task_id=True)
    return jsonify({"task_id": tid, "post_count": len(valid_posts)})


@app.route("/api/search/comments")
def api_list_search_comments():
    db = get_db()
    try:
        search_post_id = request.args.get("search_post_id", type=int)
        status = request.args.get("status")
        # FU123: the Comments-tab filters, server-side. When ANY of these is present the
        # response is the COMPLETE authoritative match (the FU121 helper — same logic
        # check-live and Mark Reported All use), not the newest-2000 page. This is what
        # lets the tab see the ~11k comments older than the FU119 bound: the client sends
        # its active filters and gets everything that matches (capped at 10k for safety).
        brand_name = (request.args.get("brand_name") or "").strip()
        report_month = (request.args.get("report_month") or "").strip()
        subs_raw = (request.args.get("subreddits") or "").strip()
        filtered = (request.args.get("filtered") or "").strip()  # status-only filter opts in via filtered=1
        if brand_name or report_month or subs_raw or (filtered and (status or search_post_id)):
            flt = {
                "status": status,
                "brand_name": brand_name,
                "report_month": report_month,
                "search_post_id": search_post_id,
                "subreddits": [s for s in subs_raw.split(",") if s] or None,
            }
            return jsonify(_ls_filtered_search_comments(db, flt)[:10000])
        try:
            limit = int(request.args.get("limit", 2000))
        except (TypeError, ValueError):
            limit = 2000
        limit = max(1, min(limit, 10000))
        # FU119: the ALL-comments listing (no post filter) is bounded to the newest `limit`
        # rows (default 2000) — 13k unpaginated rows was part of the Live Search collapse.
        # A per-post request stays unbounded (always small). Read-only.
        comments = db.list_search_comments(search_post_id=search_post_id, status=status,
                                           limit=(None if search_post_id else limit))
        return jsonify(comments)
    finally:
        db.close()


@app.route("/api/search/comments/<int:cid>/assign", methods=["POST"])
def api_assign_search_comment(cid):
    db = get_db()
    try:
        account_id = request.json.get("account_id")
        if not account_id:
            return jsonify({"error": "account_id required"}), 400
        db.assign_search_comment(cid, account_id)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/search/comments/<int:cid>/reassign", methods=["POST"])
def api_reassign_search_comment(cid):
    """Change account_id on an already-assigned/informed search comment without
    resetting status, assigned_at, informed_at, or prev_status."""
    db = get_db()
    try:
        data = request.json or {}
        new_account = (data.get("account_id") or "").strip()
        if not new_account:
            return jsonify({"error": "account_id is required"}), 400
        db.reassign_search_comment(cid, new_account)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/search/comments/<int:cid>/unassign", methods=["POST"])
def api_unassign_search_comment(cid):
    db = get_db()
    try:
        db.unassign_search_comment(cid)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/search/comments/<int:cid>/inform", methods=["POST"])
def api_inform_search_comment(cid):
    db = get_db()
    try:
        db.inform_search_comment(cid)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/search/comments/<int:cid>/deploy", methods=["POST"])
def api_deploy_search_comment(cid):
    db = get_db()
    try:
        url = request.json.get("reddit_comment_url", "")
        if not url:
            return jsonify({"error": "reddit_comment_url required"}), 400
        db.deploy_search_comment(cid, url)
        # If this comment is the parent of an HQ thread, back-fill its
        # children's reply_to_url so the user can deploy each reply
        # straight to the parent on Reddit without manual URL copy/paste.
        try:
            db.conn.execute(
                "UPDATE search_comments SET reply_to_url = ? "
                "WHERE parent_comment_id = ? "
                "  AND (reply_to_url IS NULL OR reply_to_url = '')",
                (url, cid)
            )
            db.conn.commit()
        except Exception as e:
            print(f"[HQ deploy backfill] cid={cid}: {e}", flush=True)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/search/comments/<int:cid>/body", methods=["PUT"])
def api_update_search_comment_body(cid):
    db = get_db()
    try:
        data = request.json
        body = data.get("body", "").strip()
        if not body:
            return jsonify({"error": "Body cannot be empty"}), 400
        db.update_search_comment_body(cid, body)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/search/comments/<int:cid>", methods=["DELETE"])
def api_delete_search_comment(cid):
    db = get_db()
    try:
        # FU120: route through the LOGGED bulk path so every deletion — single included —
        # writes an Activity Log entry (the Aug-27 mass deletion was completely invisible).
        db.bulk_delete_search_comments([cid])
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/search/comments/bulk-delete", methods=["POST"])
def api_bulk_delete_search_comments():
    """FU120 — mass deletion done right: ONE request, transactional, every row logged to
    the Activity Log. Replaces the UI's old one-HTTP-call-per-comment loop (13k silent
    calls over an hour in the Aug-27 incident)."""
    data = request.json or {}
    ids = data.get("comment_ids") or []
    if not ids:
        return jsonify({"error": "comment_ids required"}), 400
    db = get_db()
    try:
        deleted = db.bulk_delete_search_comments(ids)
        print(f"[bulk-delete] soft-deleted {deleted} search_comment(s) via UI bulk action", flush=True)
        return jsonify({"deleted": deleted})
    finally:
        db.close()


@app.route("/api/search/comments/<int:cid>/undeploy", methods=["POST"])
def api_undeploy_search_comment(cid):
    db = get_db()
    try:
        db.undeploy_search_comment(cid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/search/comments/<int:cid>/mark-paid", methods=["POST"])
def api_mark_search_comment_paid(cid):
    db = get_db()
    try:
        db.mark_search_comment_paid(cid)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/search/comments/bulk-mark-paid", methods=["POST"])
def api_bulk_mark_paid_search_comments():
    """Mark multiple search comments as paid in one query.

    Body: { comment_ids: [int, ...] }

    Only comments currently in 'deployed' status are updated — same gate
    as `mark_search_comment_paid` for a single comment. Filtering by
    other criteria (brand / subreddit / post / date) is the caller's job:
    the Live Search Comments tab applies its current filters client-side
    and passes only the matching IDs here.
    """
    data = request.json or {}
    ids = data.get("comment_ids") or []
    if not isinstance(ids, list) or not ids:
        return jsonify({"error": "comment_ids must be a non-empty list"}), 400
    db = get_db()
    try:
        # Defensive: cast to int + dedupe
        ids = list({int(i) for i in ids})
        placeholders = ",".join("?" * len(ids))
        cur = db.conn.execute(
            f"""UPDATE search_comments
                SET status = 'paid', paid_at = datetime('now'), prev_status = status
                WHERE id IN ({placeholders}) AND status = 'deployed'""",
            ids
        )
        updated = cur.rowcount
        db.conn.commit()
        return jsonify({"updated": updated, "requested": len(ids)})
    finally:
        db.close()


@app.route("/api/search/comments/<int:cid>/mark-removed", methods=["POST"])
def api_mark_search_comment_removed(cid):
    db = get_db()
    try:
        db.mark_search_comment_removed(cid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/search/comments/<int:cid>/unremove", methods=["POST"])
def api_unremove_search_comment(cid):
    db = get_db()
    try:
        restored = db.unremove_search_comment(cid)
        return jsonify({"ok": True, "status": restored or "deployed"})
    finally:
        db.close()

@app.route("/api/search/comments/<int:cid>/undo", methods=["POST"])
def api_undo_search_comment(cid):
    db = get_db()
    try:
        prev = db.undo_search_comment_status(cid)
        if prev is None:
            return jsonify({"error": "No previous status to undo"}), 400
        return jsonify({"ok": True, "new_status": prev})
    finally:
        db.close()


@app.route("/api/search/posts/<int:pid>/archive", methods=["POST"])
def api_archive_search_post(pid):
    db = get_db()
    try:
        db.archive_search_post(pid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/search/posts/<int:pid>/unarchive", methods=["POST"])
def api_unarchive_search_post(pid):
    db = get_db()
    try:
        db.unarchive_search_post(pid)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/accounts/search-assignment-status")
def api_accounts_search_assignment_status():
    db = get_db()
    try:
        return jsonify(db.get_accounts_with_search_assignment_counts())
    finally:
        db.close()


@app.route("/api/accounts/<username>/search-comments")
def api_account_search_comments(username):
    db = get_db()
    try:
        return jsonify(db.get_search_comments_for_account(username))
    finally:
        db.close()


@app.route("/api/due-payments")
def api_due_payments():
    db = get_db()
    try:
        return jsonify(db.get_due_payments())
    finally:
        db.close()


@app.route("/api/analytics/payments")
def api_analytics_payments():
    """Get deployed items with payment status, filterable."""
    db = get_db()
    try:
        return jsonify(db.get_payment_data(
            subreddit_id=request.args.get("subreddit_id", type=int),
            brand_id=request.args.get("brand_id", type=int),
            account_id=request.args.get("account_id") or None,
            paid_filter=request.args.get("paid_filter") or None,
            limit=request.args.get("limit", 100, type=int),
            offset=request.args.get("offset", 0, type=int),
        ))
    finally:
        db.close()


@app.route("/api/search/brands")
def api_search_brands():
    """List all brands (including standalone) for the search feature."""
    db = get_db()
    try:
        rows = db.conn.execute("""
            SELECT b.*, s.name as subreddit_name
            FROM brands b
            LEFT JOIN subreddits s ON b.subreddit_id = s.id
            ORDER BY b.name
        """).fetchall()
        return jsonify([dict(r) for r in rows])
    finally:
        db.close()


@app.route("/api/search/brands", methods=["POST"])
def api_create_standalone_brand():
    """Create a brand without requiring a subreddit."""
    db = get_db()
    try:
        data = request.json or {}
        name = data.get("name", "").strip()
        if not name:
            return jsonify({"error": "name is required"}), 400
        context = data.get("context", "").strip() or name
        domain_url = data.get("domain_url", "").strip()
        keywords = json.dumps(data.get("keywords", []))
        # search_subreddits accepts list or comma-separated string from the UI
        ss_raw = data.get("search_subreddits")
        if isinstance(ss_raw, list):
            ss_list = [str(s).strip() for s in ss_raw if str(s).strip()]
        elif isinstance(ss_raw, str):
            ss_list = [s.strip() for s in ss_raw.replace("\n", ",").split(",") if s.strip()]
        else:
            ss_list = []
        search_subreddits = json.dumps(ss_list) if ss_list else None
        cur = db.conn.execute(
            "INSERT INTO brands (subreddit_id, name, domain_url, context, keywords, search_subreddits) VALUES (NULL, ?, ?, ?, ?, ?)",
            (name, domain_url, context, keywords, search_subreddits)
        )
        db.conn.commit()
        return jsonify({"id": cur.lastrowid, "name": name})
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Debug: network diagnostic (remove after debugging)
# ---------------------------------------------------------------------------

@app.route("/api/debug/network")
def api_debug_network():
    """Test outbound HTTP from this server."""
    import requests as _requests
    results = {}

    # Test 1: Reddit direct (expected to 403 from cloud IPs)
    try:
        r = _requests.get(
            "https://www.reddit.com/user/spez/about.json",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=10,
        )
        results["reddit_direct"] = {"status": r.status_code, "body_preview": r.text[:200]}
    except Exception as e:
        results["reddit_direct"] = {"error": str(e)}

    # Test 1b: Reddit via proxy
    try:
        r = _reddit_get("/user/spez/about.json", timeout=10)
        results["reddit_proxy"] = {"status": r.status_code, "body_preview": r.text[:200]}
    except Exception as e:
        results["reddit_proxy"] = {"error": str(e)}

    # Test 2: Generic HTTPS
    try:
        r = _requests.get("https://httpbin.org/ip", timeout=10)
        results["httpbin"] = {"status": r.status_code, "body": r.text[:200]}
    except Exception as e:
        results["httpbin"] = {"error": str(e)}

    # Test 3: Website fetch
    try:
        r = _requests.get(
            "https://getpetermd.com/",
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
            timeout=10,
        )
        results["website"] = {"status": r.status_code, "body_len": len(r.text)}
    except Exception as e:
        results["website"] = {"error": str(e)}

    # Test 4: Anthropic API (just check connectivity, don't make a real call)
    try:
        r = _requests.get("https://api.anthropic.com/v1/models", timeout=10,
                          headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"})
        results["anthropic"] = {"status": r.status_code}
    except Exception as e:
        results["anthropic"] = {"error": str(e)}

    return jsonify(results)

# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

def _fetch_reddit_user_data(username):
    """Fetch karma and account age from Reddit user API. Returns dict or None on failure."""
    try:
        resp = _reddit_get(f"/user/{username}/about.json")
        print(f"[REDDIT] u/{username} → status {resp.status_code}", flush=True)
        if resp.status_code == 200:
            try:
                body = resp.json()
            except Exception as je:
                return {"_error": f"Invalid JSON from Reddit: {je}"}
            data = (body or {}).get("data") or {}
            # Reddit returns {} / partial data for suspended / gated / NSFW-hidden
            # accounts. Missing created_utc is a strong signal the payload is not
            # a real profile — treat it as a soft error so the refresh path can
            # record the failure instead of silently writing 0/0 karma.
            if not data or data.get("created_utc") is None:
                preview = json.dumps(body)[:200] if body else "<empty>"
                return {"_error": f"Empty/degraded profile payload: {preview}"}
            return {
                "link_karma": int(data.get("link_karma") or 0),
                "comment_karma": int(data.get("comment_karma") or 0),
                "created_utc": data.get("created_utc"),
                "is_suspended": bool(data.get("is_suspended")),
            }
        else:
            print(f"[REDDIT] u/{username} response: {resp.text[:300]}", flush=True)
            return {"_error": f"Reddit returned status {resp.status_code}"}
    except Exception as e:
        print(f"[REDDIT] u/{username} error: {e}", flush=True)
        return {"_error": f"Request failed: {e}"}

@app.route("/api/accounts")
def api_list_accounts():
    db = get_db()
    try:
        min_karma = request.args.get("min_karma", type=int)
        min_age_days = request.args.get("min_age_days", type=int)
        reference = request.args.get("reference")
        accounts = db.list_accounts(min_karma=min_karma, min_age_days=min_age_days, reference_search=reference)

        # Enrich with assignment counts
        counts = {}
        rows = db.conn.execute(
            """SELECT account_id, COUNT(*) as cnt FROM comments
               WHERE account_id IS NOT NULL AND account_id != ''
               GROUP BY account_id"""
        ).fetchall()
        for r in rows:
            counts[r["account_id"]] = r["cnt"]
        for a in accounts:
            a["assignment_count"] = counts.get(a["username"], 0)

        return jsonify(accounts)
    finally:
        db.close()

@app.route("/api/accounts", methods=["POST"])
def api_create_account():
    db = get_db()
    try:
        data = request.json
        username = (data.get("username") or "").strip().removeprefix("u/").removeprefix("/").strip()
        if not username:
            return jsonify({"error": "Username required"}), 400

        reference = data.get("reference", "").strip()

        # Check if already exists
        existing = db.get_account(username)
        if existing:
            return jsonify({"error": f"Account '{username}' already exists"}), 409

        # Create account
        db.create_account(username, reference=reference)

        # Fetch Reddit data synchronously (single call)
        reddit_data = _fetch_reddit_user_data(username)
        if reddit_data and "_error" not in reddit_data:
            db.update_account_reddit_data(
                username,
                reddit_data["link_karma"],
                reddit_data["comment_karma"],
                reddit_data["created_utc"],
            )

        account = db.get_account(username)
        return jsonify(account)
    finally:
        db.close()

@app.route("/api/accounts/<username>", methods=["PUT"])
def api_update_account(username):
    db = get_db()
    try:
        data = request.json
        db.update_account_reference(username, data.get("reference", ""))
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/accounts/<username>", methods=["DELETE"])
def api_delete_account(username):
    db = get_db()
    try:
        db.delete_account(username)
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/accounts/<username>/toggle-exclude", methods=["POST"])
def api_toggle_account_exclude(username):
    db = get_db()
    try:
        new_val = db.toggle_account_excluded(username)
        if new_val is None:
            return jsonify({"error": "Account not found"}), 404
        return jsonify({"ok": True, "excluded": new_val})
    finally:
        db.close()

@app.route("/api/accounts/<username>/refresh", methods=["POST"])
def api_refresh_account(username):
    def task():
        db2 = Database(DB_PATH)
        db2.connect()
        db2.initialize()
        try:
            reddit_data = _fetch_reddit_user_data(username)
            if not reddit_data or "_error" in reddit_data:
                err = reddit_data.get("_error", "Unknown") if reddit_data else "No response"
                # Persist the failure so the UI can surface it (instead of the
                # old silent-failure behavior that only advanced last_refreshed
                # on success).
                try:
                    db2.record_refresh_failure(username, err)
                except Exception:
                    pass
                raise Exception(f"Could not fetch data for u/{username}: {err}")
            db2.update_account_reddit_data(
                username,
                reddit_data["link_karma"],
                reddit_data["comment_karma"],
                reddit_data["created_utc"],
            )
            return {"ok": True, **reddit_data}
        finally:
            db2.close()

    tid = start_task("refresh-account", task)
    return jsonify({"task_id": tid})


@app.route("/api/accounts/refresh-stale", methods=["POST"])
def api_refresh_stale_accounts():
    """Bulk-refresh every account that looks stale or previously failed.
    Covers: never-refreshed, >7 days old, last_refresh_error set, or total
    karma < 10 (a strong signal of a prior silent failure)."""
    import time as _time

    def task():
        db2 = Database(DB_PATH)
        db2.connect()
        db2.initialize()
        try:
            usernames = db2.list_stale_accounts()
            refreshed = 0
            failed = 0
            errors = []
            for uname in usernames:
                data = _fetch_reddit_user_data(uname)
                if data and "_error" not in data:
                    db2.update_account_reddit_data(
                        uname, data["link_karma"], data["comment_karma"], data["created_utc"]
                    )
                    refreshed += 1
                else:
                    err = (data or {}).get("_error", "Unknown")
                    db2.record_refresh_failure(uname, err)
                    failed += 1
                    errors.append({"username": uname, "error": err})
                _time.sleep(1.5)  # gentle on the proxy / Reddit rate limits
            return {
                "ok": True,
                "total": len(usernames),
                "refreshed": refreshed,
                "failed": failed,
                "errors": errors[:50],
            }
        finally:
            db2.close()

    tid = start_task("refresh-stale-accounts", task)
    return jsonify({"task_id": tid})

def _parse_accounts_csv(content):
    """Parse CSV content and return (parsed_rows, error_msg). Deduplicates within batch."""
    reader = csv.DictReader(io.StringIO(content))
    fieldnames = reader.fieldnames or []
    header_map = {h.strip().lower(): h for h in fieldnames}
    username_col = header_map.get("username")
    ref_col = header_map.get("ref") or header_map.get("reference")

    if not username_col:
        return None, "CSV must have a 'Username' column"

    parsed_rows = []
    seen = set()
    for row in reader:
        uname = (row.get(username_col) or "").strip().removeprefix("u/").removeprefix("/").strip()
        ref = (row.get(ref_col) or "").strip() if ref_col else ""
        if uname and uname.lower() not in seen:
            seen.add(uname.lower())
            parsed_rows.append((uname, ref))

    if not parsed_rows:
        return None, "No valid rows found"

    return parsed_rows, None

def _run_accounts_import_task(parsed_rows):
    """Create and start a background task to import accounts with Reddit data fetching."""
    import time as _time

    def task():
        db2 = Database(DB_PATH)
        db2.connect()
        db2.initialize()
        try:
            imported = 0
            skipped = 0
            errors = 0
            error_usernames = []
            for username, ref in parsed_rows:
                existing = db2.get_account(username)
                if existing:
                    # Update reference if provided and currently empty
                    if ref and not existing.get("reference"):
                        db2.update_account_reference(username, ref)
                    skipped += 1
                    continue
                db2.create_account(username, reference=ref)
                reddit_data = _fetch_reddit_user_data(username)
                if reddit_data and "_error" not in reddit_data:
                    db2.update_account_reddit_data(
                        username,
                        reddit_data["link_karma"],
                        reddit_data["comment_karma"],
                        reddit_data["created_utc"],
                    )
                    imported += 1
                else:
                    errors += 1
                    error_usernames.append(username)
                _time.sleep(2)
            return {"imported": imported, "skipped": skipped, "errors": errors, "error_usernames": error_usernames}
        finally:
            db2.close()

    return start_task("import-accounts", task)

@app.route("/api/accounts/import-csv", methods=["POST"])
def api_import_accounts_csv():
    """Mass import accounts from CSV file or Google Sheets URL."""
    import requests as _requests

    # Check if this is a Google Sheets URL import (JSON body) or file upload
    if request.content_type and "json" in request.content_type:
        data = request.json
        url = (data.get("url") or "").strip()
        if not url:
            return jsonify({"error": "URL required"}), 400

        # Convert Google Sheets URL to CSV export
        import re
        sheet_match = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]+)", url)
        if not sheet_match:
            return jsonify({"error": "Invalid Google Sheets URL. Expected: https://docs.google.com/spreadsheets/d/..."}), 400

        sheet_id = sheet_match.group(1)
        # Extract gid (sheet tab) if present
        gid_match = re.search(r"[#&?]gid=(\d+)", url)
        gid = gid_match.group(1) if gid_match else "0"
        csv_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"

        try:
            resp = _requests.get(csv_url, timeout=30)
            resp.raise_for_status()
            content = resp.text
        except Exception as e:
            return jsonify({"error": f"Could not fetch Google Sheet. Make sure it's publicly accessible. ({str(e)})"}), 400
    else:
        f = request.files.get("file")
        if not f:
            return jsonify({"error": "No file uploaded"}), 400
        content = f.read().decode("utf-8")

    parsed_rows, error = _parse_accounts_csv(content)
    if error:
        return jsonify({"error": error}), 400

    tid = _run_accounts_import_task(parsed_rows)
    return jsonify({"task_id": tid})

@app.route("/api/accounts/assignment-status")
def api_accounts_assignment_status():
    db = get_db()
    try:
        return jsonify(db.get_accounts_with_assignment_counts())
    finally:
        db.close()

@app.route("/api/accounts/<username>/comments")
def api_account_comments(username):
    db = get_db()
    try:
        return jsonify(db.get_comments_for_account(username))
    finally:
        db.close()

@app.route("/api/posts/<int:pid>/owner", methods=["PUT"])
def api_set_post_owner(pid):
    db = get_db()
    try:
        data = request.json
        username = data.get("username", "")
        db.set_post_owner(pid, username)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/posts/<int:pid>/subreddit", methods=["PUT"])
def api_set_post_subreddit(pid):
    """Reassign a live-subs post to a different subreddit.
    Unconditional — works at any lifecycle stage (draft / complete /
    deployed / paid). The Reddit post itself doesn't move; this is
    an internal organization knob so the admin can re-classify which
    sub a post counts against on the dashboard / generator.

    Accepts either `subreddit_id` (an existing row in `subreddits`)
    or `subreddit_name` (a sub name — used when the picker comes
    from the brand's saved list, which carries names not ids).
    For `subreddit_name`, the existing `ensure_live_subreddit`
    helper finds or auto-provisions the row.
    """
    db = get_db()
    try:
        data = request.json or {}
        sub_id = data.get("subreddit_id")
        sub_name = (data.get("subreddit_name") or "").strip()
        try:
            sub_id_int = int(sub_id) if sub_id not in (None, '', 0) else None
        except (TypeError, ValueError):
            sub_id_int = None
        if not sub_id_int and not sub_name:
            return jsonify({"error": "subreddit_id or subreddit_name required"}), 400
        if not sub_id_int:
            # Resolve by name — auto-create as a live row if missing.
            row = db.ensure_live_subreddit(sub_name)
            if not row:
                return jsonify({"error": "could not resolve subreddit_name"}), 400
            sub_id_int = int(row["id"])
        else:
            # Verify the target id exists.
            row = db.conn.execute(
                "SELECT id FROM subreddits WHERE id = ?", (sub_id_int,)
            ).fetchone()
            if not row:
                return jsonify({"error": "subreddit_id not found"}), 404
        db.conn.execute(
            "UPDATE posts SET subreddit_id = ? WHERE id = ?",
            (sub_id_int, pid)
        )
        db.conn.commit()
        return jsonify({"ok": True, "subreddit_id": sub_id_int})
    finally:
        db.close()

@app.route("/api/accounts/filtered-usernames")
def api_filtered_usernames():
    db = get_db()
    try:
        subreddit_id = request.args.get("subreddit_id", type=int)
        brand_id = request.args.get("brand_id", type=int)
        post_id = request.args.get("post_id", type=int)
        usernames = db.get_accounts_for_filters(subreddit_id, brand_id, post_id)
        return jsonify(usernames)
    finally:
        db.close()

# ---------------------------------------------------------------------------
# Startup logging (runs under both Gunicorn and direct python)
# ---------------------------------------------------------------------------

print("=" * 50)
print("Reddit Strategy Bot — Starting up")
print(f"  Auth enabled: {_auth_enabled}")
print(f"  GOOGLE_CLIENT_ID set: {bool(GOOGLE_CLIENT_ID)}")
print(f"  GOOGLE_CLIENT_SECRET set: {bool(GOOGLE_CLIENT_SECRET)}")
print(f"  ALLOWED_EMAILS: {ALLOWED_EMAILS or '(none)'}")
print(f"  SECRET_KEY set: {bool(SECRET_KEY)}")
print(f"  REDDIT_PROXY_URL: {REDDIT_PROXY_URL or '(not set)'}")
print(f"  REDDIT_PROXY_URL (env): {os.environ.get('REDDIT_PROXY_URL', '(not in env)')}")
print("=" * 50)

# Ensure DB exists
db = get_db()
subs = db.list_subreddits()
total_posts = sum(s["post_count"] for s in subs)
total_comments = sum(s["comment_count"] for s in subs)
print(f"Database: {DB_PATH}")
print(f"  {len(subs)} subreddits | {total_posts} posts | {total_comments} comments")
db.cleanup_old_tasks(24)
print("  Cleaned up stale tasks")
db.close()

# ===========================================================================
# Client Reporting Module — admin CRUD + client-facing portal
# ===========================================================================
#
# Two surfaces live below:
#
# 1. Admin endpoints (gated by the existing Google OAuth in
#    `require_login`) — CRUD for clients, and per-row + bulk
#    actions to push deployed/paid comments into the new 'report'
#    state.
#
# 2. Client portal (separate password-based auth, lives under
#    /portal/*) — agency clients log in with one of their associated
#    emails and see only their own monthly report deliverables.
#    Reuses the existing `_check_live_batch` and the same CSV column
#    shape the admin sees in `lsExportCsv`.
#
# Admin "view as client": admins with a valid OAuth session can view
# any client's portal by appending `?as=<client_id>` to a /portal/*
# URL. A sticky banner identifies the admin view; no client password
# is required. Row-level access control still applies — the admin
# sees only that one client's brands.

from werkzeug.security import generate_password_hash, check_password_hash
from flask import render_template, abort, make_response
import io as _io
import csv as _csv
import re


def _admin_email():
    """Current admin's email from the OAuth session (or empty)."""
    return (session.get('user_email') or '').lower()


def _admin_authed():
    """True if the request has a valid admin OAuth session OR auth
    is disabled (dev mode)."""
    if not _auth_enabled:
        return True
    return bool(session.get('user_email'))


# ----- Admin endpoints: client CRUD -----------------------------------------

@app.route('/api/clients', methods=['GET'])
def api_list_clients():
    db = get_db()
    try:
        return jsonify(db.list_clients())
    finally:
        db.close()


@app.route('/api/clients', methods=['POST'])
def api_create_client():
    """Create a client.

    `password` is optional. When omitted, we generate a random
    placeholder password the client never sees and instead return an
    `invite_url` the admin can hand over (or auto-email if SMTP is
    set + `email_invite: true` is in the body). The client uses that
    invite link — same flow as a password reset — to set their own
    password on first sign-in.
    """
    import secrets as _secrets
    import hashlib as _hashlib
    from datetime import datetime, timedelta

    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    password = (data.get('password') or '').strip()
    emails = data.get('emails') or []
    brand_ids = data.get('brand_ids') or []
    monthly_target = data.get('monthly_target')
    notes = (data.get('notes') or '').strip() or None
    email_invite = bool(data.get('email_invite'))
    if not name or not emails:
        return jsonify({"error": "name and at least one email are required"}), 400
    # If password is blank, we still set a random one so the row is
    # always usable — but it's overwritten by the invite-link flow
    # before the client ever logs in.
    auto_password = False
    if not password:
        password = _secrets.token_urlsafe(32)
        auto_password = True
    db = get_db()
    try:
        # Reject if any email is already on another client.
        for e in emails:
            existing = db.conn.execute(
                "SELECT client_id FROM client_emails WHERE LOWER(email) = LOWER(?)",
                (e,)
            ).fetchone()
            if existing:
                return jsonify({"error": f"email already in use: {e}"}), 409
        cid = db.create_client(
            name=name,
            password_hash=generate_password_hash(password),
            monthly_target=monthly_target,
            notes=notes,
        )
        db.set_client_emails(cid, emails)
        db.set_client_brands(cid, brand_ids)
        # Always generate an invite link when no explicit password was
        # provided — that's how the client will set their own. Also
        # provide it when password WAS set, so admins have a backup
        # delivery method.
        ttl_days = int(os.environ.get('ADMIN_INVITE_TTL_DAYS', '7'))
        raw = _secrets.token_urlsafe(40)
        token_hash = _hashlib.sha256(raw.encode('utf-8')).hexdigest()
        expires_at = (datetime.utcnow() + timedelta(days=ttl_days)).strftime('%Y-%m-%d %H:%M:%S')
        db.create_password_reset_token(
            client_id=cid, token_hash=token_hash,
            expires_at=expires_at, requested_email='admin-generated',
            requested_ip=(request.headers.get('X-Forwarded-For', '') or request.remote_addr or ''),
        )
        invite_url = request.url_root.rstrip('/') + f"/portal/reset-password/{raw}"
        emailed = False
        if email_invite and emails:
            primary_email = emails[0].strip().lower()
            body = (
                f"Hi,\n\n"
                f"You've been invited to the {name} client portal.\n"
                f"Click the link below to set your password (valid for {ttl_days} days):\n\n"
                f"{invite_url}\n\n"
                f"If you didn't expect this email, ignore it.\n"
            )
            emailed = _send_email(
                to_addr=primary_email,
                subject=f"{name} portal — set your password",
                body_text=body,
            )
        return jsonify({
            "id": cid, "ok": True,
            "invite_url": invite_url,
            "invite_expires_at": expires_at,
            "auto_password": auto_password,
            "emailed": emailed,
        })
    finally:
        db.close()


@app.route('/api/clients/<int:cid>', methods=['GET'])
def api_get_client(cid):
    db = get_db()
    try:
        c = db.get_client(cid)
        if not c:
            return jsonify({"error": "not_found"}), 404
        # Don't ever leak the password hash.
        c.pop('password_hash', None)
        return jsonify(c)
    finally:
        db.close()


@app.route('/api/clients/<int:cid>', methods=['PUT'])
def api_update_client(cid):
    data = request.get_json() or {}
    db = get_db()
    try:
        existing = db.get_client(cid)
        if not existing:
            return jsonify({"error": "not_found"}), 404
        kwargs = {}
        for k in ('name', 'monthly_target', 'notes'):
            if k in data:
                kwargs[k] = data[k]
        # Password change is explicit + requires the new value
        new_pw = data.get('password')
        if new_pw:
            kwargs['password_hash'] = generate_password_hash(new_pw)
        if kwargs:
            db.update_client(cid, **kwargs)
        if 'emails' in data:
            # Same uniqueness check
            for e in data['emails'] or []:
                row = db.conn.execute(
                    "SELECT client_id FROM client_emails WHERE LOWER(email) = LOWER(?) AND client_id != ?",
                    (e, cid)
                ).fetchone()
                if row:
                    return jsonify({"error": f"email already in use: {e}"}), 409
            db.set_client_emails(cid, data['emails'])
        if 'brand_ids' in data:
            db.set_client_brands(cid, data['brand_ids'])
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route('/api/clients/<int:cid>', methods=['DELETE'])
def api_delete_client(cid):
    db = get_db()
    try:
        db.delete_client(cid)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route('/api/clients/<int:cid>/invite-link', methods=['POST'])
def api_client_invite_link(cid):
    """Generate a single-use password-reset link for a client.

    Use cases:
      - First-time onboarding: admin creates the client without a
        password and sends them this link to set their own.
      - Password forgotten + SMTP not configured: admin generates a
        fresh link and hand-delivers it.
      - Re-issue after a lost / leaked password.

    The returned link uses the same flow as `/portal/forgot-password`
    but with a longer TTL (7 days by default — configurable via
    ADMIN_INVITE_TTL_DAYS). Admin can also choose to email it
    automatically if SMTP is wired up.
    """
    import secrets as _secrets
    import hashlib as _hashlib
    from datetime import datetime, timedelta

    data = request.get_json() or {}
    send_email = bool(data.get('send_email'))
    ttl_days = int(os.environ.get('ADMIN_INVITE_TTL_DAYS', '7'))
    db = get_db()
    try:
        client = db.get_client(cid)
        if not client:
            return jsonify({"error": "not_found"}), 404
        raw = _secrets.token_urlsafe(40)
        token_hash = _hashlib.sha256(raw.encode('utf-8')).hexdigest()
        expires_at = (datetime.utcnow() + timedelta(days=ttl_days)).strftime('%Y-%m-%d %H:%M:%S')
        db.create_password_reset_token(
            client_id=cid,
            token_hash=token_hash,
            expires_at=expires_at,
            requested_email='admin-generated',
            requested_ip=(request.headers.get('X-Forwarded-For', '') or request.remote_addr or ''),
        )
        link = request.url_root.rstrip('/') + f"/portal/reset-password/{raw}"
        # Optional: email the link to the client's primary email.
        emailed = False
        if send_email and client.get('primary_email'):
            body = (
                f"Hi,\n\n"
                f"You've been invited to the {client['name']} client portal.\n"
                f"Click the link below to set your password (valid for {ttl_days} days):\n\n"
                f"{link}\n\n"
                f"If you didn't expect this email, ignore it.\n"
            )
            emailed = _send_email(
                to_addr=client['primary_email'],
                subject=f"{client['name']} portal — set your password",
                body_text=body,
            )
        return jsonify({
            "url": link,
            "expires_at": expires_at,
            "ttl_days": ttl_days,
            "emailed": emailed,
            "primary_email": client.get('primary_email'),
        })
    finally:
        db.close()


# ----- Admin endpoints: report lifecycle -----------------------------------

_REPORT_MONTH_RE = re.compile(r'^\d{4}-(0[1-9]|1[0-2])$')


def _valid_report_month(m):
    return bool(m and _REPORT_MONTH_RE.match(m))


def _fetch_report_items(db, ids):
    """Resolve a list of {id, source} to the full payload
    `_check_live_batch` expects: id, source, reddit_comment_url,
    status, account_id, brand_name, subreddit. Skips rows missing
    a URL — there's nothing to fetch in that case.
    """
    out = []
    for entry in ids:
        try:
            cid = int(entry.get("id"))
        except (TypeError, ValueError, AttributeError):
            continue
        src = entry.get("source") or "comment"
        if src == "comment":
            row = db.conn.execute(
                """SELECT c.id, c.reddit_comment_url, c.status, c.account_id,
                          b.name AS brand_name, s.name AS subreddit
                     FROM comments c
                     JOIN posts p ON c.post_id = p.id
                LEFT JOIN brands b ON c.brand_id = b.id
                LEFT JOIN subreddits s ON p.subreddit_id = s.id
                    WHERE c.id = ?""",
                (cid,)
            ).fetchone()
        else:
            row = db.conn.execute(
                """SELECT sc.id, sc.reddit_comment_url, sc.status, sc.account_id,
                          b.name AS brand_name, sp.subreddit AS subreddit
                     FROM search_comments sc
                     JOIN search_posts sp ON sc.search_post_id = sp.id
                LEFT JOIN brands b ON sc.brand_id = b.id
                    WHERE sc.id = ?""",
                (cid,)
            ).fetchone()
        if not row or not row["reddit_comment_url"]:
            continue
        out.append({
            "id": row["id"], "source": src,
            "reddit_comment_url": row["reddit_comment_url"],
            "status": row["status"], "account_id": row["account_id"],
            "brand_name": row["brand_name"], "subreddit": row["subreddit"],
        })
    return out


def _spawn_report_engagement_fetch(items):
    """Fire-and-forget background fetch of Reddit engagement (upvotes,
    num_replies) for newly-reported comments.

    FU136: STATS-ONLY — dead-detection is OFF here. It used to reuse the batch's
    dead-marking, which flipped freshly-reported comments to 'replace' seconds after the
    operator reported them (fresh comments lag out of their own permalink feeds, and the
    Reddit wall degrades reads). A report action must never undo itself; removals are
    detected by the real Check Live runs, with positive confirmation only.

    Empty `items` is a no-op. We start the task lazily so the parent
    request returns immediately.
    """
    if not items:
        return None

    def task():
        bg = Database(DB_PATH)
        bg.connect(); bg.initialize()
        try:
            return _check_live_batch(items, bg, log_prefix="REPORT-AUTO-STATS",
                                     detect_dead=False)   # FU136: stats only — never dead-mark
        finally:
            try: bg.close()
            except Exception: pass

    try:
        return start_task("report-auto-stats", task)
    except Exception as e:
        # Best-effort. The user can always trigger a manual refresh
        # from the portal if this fails for any reason.
        print(f"[REPORT-AUTO-STATS] spawn failed: {e}", flush=True)
        return None


# FU126: tiny TTL cache for post-feed scans so a liveness batch touching several comments
# under one post fetches that post's feed once, not per comment.
_POST_FEED_CACHE = {}
_POST_FEED_CACHE_TTL = 120


def _post_feed_scan_cached(post_url, timeout=15):
    import time as _t
    now = _t.time()
    hit = _POST_FEED_CACHE.get(post_url)
    if hit and now - hit[0] < _POST_FEED_CACHE_TTL:
        return hit[1], hit[2]
    present, post_removed = _post_feed_scan(post_url, timeout=timeout)
    _POST_FEED_CACHE[post_url] = (now, present, post_removed)
    if len(_POST_FEED_CACHE) > 300:
        for k in sorted(_POST_FEED_CACHE, key=lambda k: _POST_FEED_CACHE[k][0])[:150]:
            _POST_FEED_CACHE.pop(k, None)
    return present, post_removed


def _classify_url_liveness(url):
    """Shared single-URL liveness probe — the SAME RSS-first signal the Check Live flow
    uses (see the check-live task's `_probe`). Reddit's JSON API is auth-gated (403) for
    cloud IPs, so a JSON-only check returns 'missing' for EVERYTHING; the comment-permalink
    RSS feed is the reliable anonymous signal (present when live, absent when removed). When
    RSS can't be fetched we consult the PullPush archive, then the Reddit JSON API (for
    residential-proxy envs). Resolves /s/ share links first and retries transient 'missing'
    with backoff ("retry harder, then skip").

    Returns (liveness, detail) where liveness ∈ {'live','removed','missing','error'}.
    """
    from bulk_deploy import (classify_reddit_url, fetch_reddit_comment_meta,
                             classify_liveness)
    import time as _t
    url = (url or "").strip()
    if not url:
        return ("missing", "no URL")
    resolved = url
    try:
        if "/s/" in url:
            r = _resolve_reddit_share_url_proxy(url)
            if r and "/comments/" in r:
                resolved = r
    except Exception:
        resolved = url

    def _probe():
        classified = classify_reddit_url(resolved)
        if not classified:
            return ("missing", "URL did not match Reddit comment/post pattern")
        if classified.get("kind") == "comment":
            # FU148 — PRIMARY: OAuth /api/info current state (real-time; catches late removals).
            if _reddit_oauth_enabled():
                ov = _comment_current_via_oauth(resolved)
                if ov == "removed":
                    return ("removed", "OAuth /api/info — current state removed")
                if ov == "live":
                    return ("live", "OAuth /api/info — current state live")
                # absent/None → fall through
            # FU147 — cookie-authed old.reddit HTML (superseded by OAuth; IP-blocked in practice).
            if _reddit_cookie_configured():
                hv = _comment_liveness_via_old_html(resolved)
                if hv == "removed":
                    return ("removed", "old.reddit HTML (cookie) — current state removed")
                if hv == "live":
                    return ("live", "old.reddit HTML (cookie) — current state live")
                # absent/None (fetch failed / cookie expired) → degrade to Arctic below
            # FU144 — Arctic archive: 'removed' is a strong (early) removal; 'live' only means
            # "not removed AS OF the last snapshot" — a fallback for when the cookie leg is off.
            a_v = _comment_liveness_via_arctic(resolved)
            if a_v == "removed":
                return ("removed", "Arctic archive captured a [removed]/[deleted] shell")
            if a_v == "live":
                return ("live", "via Arctic archive (record intact at last retrieval)")
            rss_v = _comment_liveness_via_rss(resolved)
            if rss_v == "live":
                # FU126: a permalink-RSS "live" can be a SHADOW-REMOVED comment — visible at
                # its own permalink but gone from the thread everyone actually sees. Cross-check
                # the POST's comment feed when it's cleanly readable and NOT capped: absence
                # there downgrades to inconclusive (never reported), presence confirms.
                # A capped (~100-entry) or unreadable feed proves nothing — accept the
                # permalink verdict rather than compounding flakiness. (FU99: the parent
                # post's own liveness is deliberately NOT consulted for mentions.)
                try:
                    p_url, pcid = _parse_comment_url(resolved)
                    if p_url and pcid:
                        present, _post_removed = _post_feed_scan_cached(p_url)
                        if present is not None and len(present) < 90 and pcid not in present:
                            return ("missing",
                                    "live at its permalink but absent from the post's feed "
                                    "(possible shadow removal) — unverified")
                except Exception:
                    pass
                return ("live", "via comment-permalink RSS")
            if rss_v == "removed":
                return ("removed", "comment's own entry is a [removed]/[deleted] shell")
            # FU130: the RSS signal is effectively dead — Reddit 403s anonymous permalink
            # RSS even from residential IPs and 404-walls the worker/datacenter path. The
            # PRIMARY working signal is the comment's old.reddit HTML page fetched through
            # the residential proxy: parse the comment's own block out of the page.
            html_v = _comment_liveness_via_old_html(resolved)
            if html_v == "live":
                return ("live", "via old.reddit HTML (residential)")
            if html_v == "removed":
                return ("removed", "old.reddit HTML shows a [removed]/[deleted] body")
            # 'absent'/None → consult PullPush, which may only ever CONFIRM A REMOVAL.
            # FU126: its 'live' is a stale archive snapshot — a comment removed any time
            # AFTER archival still reads 'live' there forever, which was falsely confirming
            # dead comments into reports. Removed-at-archival is sound.
            pp = _comment_liveness_via_pullpush(resolved)
            if pp == "removed":
                return ("removed", "PullPush archive body is [removed]/[deleted]")
            # Still inconclusive → Reddit JSON (only works on residential IPs). Call it cheaply
            # (max_retries=1) so a guaranteed 403 on cloud doesn't burn ~30s of backoff.
            try:
                meta = fetch_reddit_comment_meta(
                    resolved, reddit_get=lambda p: _reddit_get_json(p, max_retries=1))
                return (classify_liveness(meta), None)
            except Exception as e:
                return ("error", str(e))
        # POST url: Arctic archive first (FU144), then post RSS, then post JSON.
        pa_v = _post_liveness_via_arctic(resolved)
        if pa_v in ("live", "removed"):
            return (pa_v, f"post via Arctic archive ({pa_v})")
        post_rss = _post_liveness_via_rss(resolved)
        if post_rss in ("live", "removed"):
            return (post_rss, f"post via RSS ({post_rss})")
        try:
            from urllib.parse import urlparse
            data = _reddit_get_json(urlparse(resolved).path.rstrip("/") + ".json")
            if not data or not isinstance(data, list) or len(data) < 1:
                return ("missing", "post JSON unavailable")
            children = (data[0] or {}).get("data", {}).get("children", [])
            if not children:
                return ("removed", "post listing empty")
            cd = (children[0] or {}).get("data", {}) or {}
            body = (cd.get("selftext") or "").strip().lower()
            if (cd.get("removed") is True or body in ("[removed]", "[deleted]")
                    or cd.get("author") in ("[deleted]", "[removed]")):
                return ("removed", "post removed/deleted")
            return ("live", None)
        except Exception as e:
            return ("error", str(e))

    liveness, detail = _probe()
    # Most 'missing' verdicts are transient (proxy hiccup / soft rate-limit). Retry harder
    # with backoff before giving up — RSS/PullPush usually recover on a second/third try.
    for _wait in (4, 8):
        if liveness != "missing":
            break
        _t.sleep(_wait)
        rlv, rdetail = _probe()
        if rlv != "missing":
            liveness, detail = rlv, rdetail
    return (liveness, detail)


def _ensure_posted_at(db, cid, source, url, log_prefix="posted_at"):
    """FU67: fetch + persist the REAL Reddit publish timestamp (created_utc) for a comment when its
    `posted_at` is missing, so the client 'Published' date reflects the true publish date (immutable)
    instead of falling back to the mutable `deployed_at`. NULL-safe + write-once (never overwrites an
    existing posted_at). `source` is 'comment' | 'search_comment'. Returns the stored posted_at (or None).
    FU69: sources the timestamp from the comment's .rss <published> (Reddit's .json comment API is now
    broadly 403'd) via `_fetch_comment_posted_at`, which routes through the worker/residential RSS path."""
    url = (url or "").strip()
    if not url or source not in ("comment", "search_comment"):
        return None
    table = "comments" if source == "comment" else "search_comments"
    try:
        row = db.conn.execute(f"SELECT posted_at FROM {table} WHERE id = ?", (cid,)).fetchone()
    except Exception:
        return None
    if row and row["posted_at"]:
        return row["posted_at"]   # already captured — never overwrite the real publish date
    try:
        posted_at, _reason = _fetch_comment_posted_at(url)
        if posted_at:
            db.update_posted_at(cid, source, posted_at)   # write-once (NULL-safe)
            print(f"[{log_prefix}] captured posted_at for #{cid} ({source}) = {posted_at}", flush=True)
            return posted_at
    except Exception as e:
        print(f"[{log_prefix}] posted_at fetch failed #{cid} ({source}): {e}", flush=True)
    return None


def _report_live_gate(db, items, task_id=None, allow_missing=False, fast=False):
    """NON-MUTATING liveness gate for the report flow. For each {id, source}, classify the
    comment's Reddit liveness — but NEVER change any row's status (unlike the regular
    live-checker, which moves dead ones to 'removed'/'replace').

    Two modes:
      - Default (bulk): only comments confirmed LIVE are reportable; everything else
        (removed / missing / no URL / fetch error) is left as-is.
      - `allow_missing=True` (interactive single report): report unless the comment is
        POSITIVELY confirmed dead. A 'missing'/'error' verdict — the cloud-IP proxy flaking
        — must NOT block the operator, who is looking at a live comment. Only a confirmed
        'removed'/'replace' is rejected.
      - `fast=True` (interactive single report): use ONE cheap post-feed fetch per item
        instead of the comment-permalink RSS → PullPush → JSON cascade with its 4s/8s
        retry-harder loop (that cascade is what froze the single-report popup for 20-30s).

    Two-phase, mirroring the normal live-checker so the gate doesn't fire one request per
    comment and rate-limit itself (the bug that left a lot of LIVE comments read as 'missing'):
      1. BULK PRE-PASS — group Live Subs `comment` items by parent post and confirm many at
         once from a single post-feed fetch (`_post_feed_present_comment_ids`).
      2. PER-ITEM — only the leftovers (search comments, singletons, /s/, stragglers, unreadable
         feeds) go through `_classify_url_liveness` (RSS → PullPush → JSON, retries), paced ~1s.

    Returns {"live": [{id, source}], "not_live": [{id, source, liveness}]}.
    Writes progress to the task when `task_id` is given.
    """
    import time as _t
    live, not_live = [], []
    # Resolve each item's URL once (needed for both the pre-pass grouping and per-item check).
    records = []
    for it in (items or []):
        try:
            cid = int(it.get("id"))
        except (TypeError, ValueError, AttributeError):
            continue
        src = it.get("source") or "comment"
        table = "comments" if src == "comment" else "search_comments"
        row = db.conn.execute(
            f"SELECT reddit_comment_url FROM {table} WHERE id = ?", (cid,)).fetchone()
        url = ((row["reddit_comment_url"] if row else "") or "").strip()
        records.append({"id": cid, "source": src, "url": url})
    total = len(records)
    done = 0
    handled = set()  # (id, source) confirmed live by the bulk pre-pass

    url_by_key = {(r["id"], r["source"]): r["url"] for r in records}

    def _capture_live_posted_at():
        # FU67: before these LIVE comments are reported, capture each one's real Reddit publish date
        # (created_utc) if it's missing, so the client 'Published' date shows the true, immutable date
        # instead of the mutable deployed_at. Only fetches for live rows that lack posted_at (converges).
        for it in live:
            try:
                _ensure_posted_at(db, it["id"], it["source"],
                                  url_by_key.get((it["id"], it["source"]), ""), log_prefix="report-gate")
            except Exception:
                pass

    def _emit():
        if task_id:
            try:
                db.update_task_progress(task_id, {
                    "checked": done, "total": total,
                    "live": len(live), "skipped": len(not_live)})
            except Exception:
                pass

    # Positively-confirmed dead states — the ONLY verdicts that ever block a report when
    # allow_missing is on (a 'missing'/'error' there means "couldn't verify", not "gone").
    _DEAD = {"removed", "replace", "replaced", "deleted", "gone"}

    def _decide(liveness, rec):
        if liveness == "live" or (allow_missing and liveness not in _DEAD):
            live.append({"id": rec["id"], "source": rec["source"]})
        else:
            not_live.append({"id": rec["id"], "source": rec["source"], "liveness": liveness})

    if fast:
        # Interactive single / small report: ONE cheap post-feed fetch per item. The
        # post-feed RSS form (/r/<sub>/comments/<postid>/.rss) is the reliable one AND
        # reports whether the PARENT POST is removed — no permalink-RSS+PullPush+JSON
        # cascade, no retry-harder sleeps, so the request returns in ~1-2s instead of
        # hanging 20-30s. Paired with allow_missing so a flaky fetch doesn't false-skip.
        for rec in records:
            liveness = "missing"
            if rec["url"]:
                try:
                    present, post_removed = _post_feed_scan(rec["url"], timeout=8)
                    pcid = (_parse_comment_url(rec["url"])[1] or "").lower()
                    if post_removed:
                        liveness = "removed"
                    elif present and pcid and pcid in present:
                        liveness = "live"
                    else:
                        # Feed unreadable, or the comment id isn't in the (capped/nested)
                        # top feed → inconclusive. allow_missing reports it anyway.
                        liveness = "missing"
                except Exception:
                    liveness = "missing"
            _decide(liveness, rec)
            done += 1
            _emit()
        _capture_live_posted_at()
        return {"live": live, "not_live": not_live}

    # --- Phase 1: bulk post-feed pre-pass (Live Subs comments only). One fetch per post
    #     confirms up to ~100 comments live; absent ids stay UNHANDLED for the definitive
    #     per-comment check (a post feed caps / nests, so absence != removed). ---
    post_groups = {}
    for rec in records:
        if rec["source"] != "comment" or not rec["url"]:
            continue
        post_url, comment_id = _parse_comment_url(rec["url"])
        if post_url and comment_id:
            post_groups.setdefault(post_url, []).append((rec, comment_id))
    for post_url, group in post_groups.items():
        if len(group) < 2:
            continue  # singleton — per-item path handles it (same network cost)
        present = _post_feed_present_comment_ids(post_url)
        if present is None:
            continue  # feed unreadable → leave the whole group to the per-item loop
        for rec, comment_id in group:
            if comment_id in present:
                live.append({"id": rec["id"], "source": rec["source"]})
                handled.add((rec["id"], rec["source"]))
                done += 1
                _emit()
        _t.sleep(0.5)

    # --- Phase 2: per-item for everything the pre-pass didn't resolve. ---
    remaining = [r for r in records if (r["id"], r["source"]) not in handled]
    n = len(remaining)
    for i, rec in enumerate(remaining):
        liveness = "missing"
        if rec["url"]:
            try:
                liveness, _detail = _classify_url_liveness(rec["url"])
            except Exception:
                liveness = "missing"
        _decide(liveness, rec)
        done += 1
        _emit()
        # Pace between comments (not after the last) to avoid rate-limit bursts.
        if i < n - 1:
            _t.sleep(1)
    _capture_live_posted_at()
    return {"live": live, "not_live": not_live}


@app.route('/api/comments/<int:cid>/to-report', methods=['POST'])
def api_comment_to_report(cid):
    data = request.get_json() or {}
    month = (data.get('report_month') or '').strip()
    source = (data.get('source') or 'comment').strip()
    # outcome: 'report' (deployed/paid → report) or 'replaced' (replace → replaced).
    # BOTH are live-gated — only a comment that's actually live on Reddit is accepted
    # (for 'replaced' this confirms the replacement at its link is up).
    outcome = (data.get('outcome') or 'report').strip()
    brand_id = data.get('brand_id')
    try:
        brand_id = int(brand_id) if brand_id not in (None, '', 0) else None
    except (TypeError, ValueError):
        brand_id = None
    if not _valid_report_month(month):
        return jsonify({"error": "report_month must be YYYY-MM"}), 400
    if source not in ('comment', 'search_comment'):
        return jsonify({"error": "source must be 'comment' or 'search_comment'"}), 400
    if outcome not in ('report', 'replaced'):
        return jsonify({"error": "outcome must be 'report' or 'replaced'"}), 400
    # Reported and Replaced are the same flow on live deployed/paid comments — only the
    # final status label differs. (A 'replaced' comment is a fresh replacement comment
    # the operator deployed, then categorizes as 'replaced' rather than 'report'.)
    target_status = 'replaced' if outcome == 'replaced' else 'report'
    allowed_from = ('deployed', 'paid')
    # FU127: the operator can EXPLICITLY skip the live gate when the checker can't reach
    # Reddit (proxy/worker down) — the UI offers this only after an 'unverified' verdict,
    # so it's an operator confirmation, never a silent bypass of FU43's confirmed-live rule.
    force_live = bool(data.get('force_live'))
    actor = _admin_email()

    # FU127: run as a background task — the thorough per-comment probe (RSS → PullPush →
    # JSON with retry backoff) can take 30-60s on a flaky proxy; blocking the request
    # thread froze the UI. The task-bar chip shows the check progress.
    def task(_task_id=None):
        db = get_db()
        try:
            if not force_live:
                # Live gate (both outcomes): only accept a comment that's actually live on
                # Reddit. A non-live one is left at its current status (never moved to
                # removed). For 'replaced' this verifies the replacement's link is up.
                gate = _report_live_gate(db, [{"id": cid, "source": source}],
                                         task_id=_task_id,
                                         allow_missing=False, fast=False)  # FU43: confirmed-live only
                if not gate["live"]:
                    nl = gate["not_live"][0] if gate["not_live"] else {"liveness": "missing"}
                    return {"ok": False, "skipped": True, "liveness": nl.get("liveness"),
                            "message": "left unchanged — not live on Reddit"}
            result = db.move_comment_to_report(
                cid, source, month,
                actor_email=actor, brand_id=brand_id,
                target_status=target_status, allowed_from=allowed_from,
            )
            if result is db.BRAND_REQUIRED:
                # Tell the UI which brands to offer. Empty list →
                # client falls back to /api/brands/all.
                candidates = db.report_brand_candidates(cid, source)
                return {"ok": False, "brand_required": True, "candidates": candidates,
                        "message": "We couldn't infer this comment's brand. Pick one to attribute it to a client."}
            if result is None:
                return {"ok": False, "error": "row not found or not in deployed/paid status"}
            # Kick off a background fetch so the client dashboard picks
            # up upvotes/replies without the admin needing to click
            # anything else. Fire-and-forget — the report move is already
            # committed.
            items = _fetch_report_items(db, [{"id": cid, "source": source}])
            _spawn_report_engagement_fetch(items)
            return {"ok": True, "prev_status": result, "forced": force_live,
                    "report_month": month, "brand_id": brand_id}
        finally:
            db.close()

    tid = start_task("comment-to-report", task, pass_task_id=True)
    return jsonify({"task_id": tid})


@app.route('/api/comments/<int:cid>/reclassify-report', methods=['POST'])
def api_comment_reclassify_report(cid):
    """Relabel an already-terminal report comment between the two parallel tags
    'report' <-> 'replaced' (e.g. mark a 'replaced' comment as a plain 'reported').

    Body: {to: 'report'|'replaced', source: 'comment'|'search_comment'}.

    Pure tag flip — report_month is preserved (not a new report). Still LIVE-GATED:
    because 'report' counts toward the client's TOTAL, we only promote a comment that's
    actually live on Reddit; a non-live one is left unchanged (never moved to removed).
    """
    data = request.get_json() or {}
    to_status = (data.get('to') or '').strip()
    source = (data.get('source') or 'comment').strip()
    if to_status not in ('report', 'replaced'):
        return jsonify({"error": "to must be 'report' or 'replaced'"}), 400
    if source not in ('comment', 'search_comment'):
        return jsonify({"error": "source must be 'comment' or 'search_comment'"}), 400
    db = get_db()
    try:
        # Live gate: only relabel a comment that's still live on Reddit.
        gate = _report_live_gate(db, [{"id": cid, "source": source}],
                                 allow_missing=False, fast=False)  # FU43: report ONLY on confirmed live
        if not gate["live"]:
            nl = gate["not_live"][0] if gate["not_live"] else {"liveness": "missing"}
            return jsonify({"ok": False, "skipped": True, "liveness": nl.get("liveness"),
                            "message": "left unchanged — not live on Reddit"}), 200
        result = db.reclassify_report_tag(
            cid, source, to_status, actor_email=_admin_email())
        if result is None:
            return jsonify({"error": "row not found or not in report/replaced status"}), 422
        return jsonify({"ok": True, "status": to_status, "prev_status": result})
    finally:
        db.close()


@app.route('/api/posts/<int:pid>/to-report', methods=['POST'])
def api_post_to_report(pid):
    """Flip a Live Subs post + its comments into status='report'.

    Body:
      {
        "report_month": "YYYY-MM",
        "brand_id": int | null,          # override for unbranded comments
        "comment_ids": [int, ...] | null # optional explicit subset.
                                          # null = all deployed/paid comments
                                          # under the post (plus HQ root).
      }

    Returns {ok, comments_updated, brand_required, post_flipped} or
    422 {error: 'report_month must be YYYY-MM'}.
    """
    data = request.get_json() or {}
    month = (data.get('report_month') or '').strip()
    if not _valid_report_month(month):
        return jsonify({"error": "report_month must be YYYY-MM"}), 400
    try:
        brand_id = int(data['brand_id']) if data.get('brand_id') not in (None, '', 0) else None
    except (TypeError, ValueError):
        brand_id = None
    comment_ids_raw = data.get('comment_ids')
    comment_ids = None
    if isinstance(comment_ids_raw, list):
        comment_ids = set()
        for c in comment_ids_raw:
            try:
                comment_ids.add(int(c))
            except (TypeError, ValueError):
                pass
    post_reddit_url = (data.get('post_reddit_url') or '').strip()
    hq_reddit_url = (data.get('hq_reddit_url') or '').strip()
    hq_body = (data.get('hq_body') or '').strip()
    db = get_db()
    try:
        post = db.conn.execute("SELECT id, subreddit_id FROM posts WHERE id = ?", (pid,)).fetchone()
        if not post:
            return jsonify({"error": "post_not_found"}), 404
        # Optionally (re)set the post link + HQ anchor link from the same modal, BEFORE the
        # report move — so move_post_to_report's anchor lookup (needs url + deployed/paid)
        # finds the now-deployed HQ root. Blank fields are ignored (never wipe an existing url).
        if post_reddit_url:
            db.link_url_to_post(pid, post_reddit_url, post["subreddit_id"])
        if hq_reddit_url:
            # Create the HQ anchor if the post has none (e.g. a 3rd-party imported thread with no
            # generated HQ comment) so pasting the deployed comment's link reports it as usual.
            eb = db.get_effective_post_brand(pid)
            anchor_brand = brand_id or (eb.get("id") if eb else None)
            db.ensure_hq_anchor_with_url(pid, hq_reddit_url, brand_id=anchor_brand, body=hq_body)
        result = db.move_post_to_report(
            pid, report_month=month,
            actor_email=_admin_email(),
            brand_id_override=brand_id,
            comment_ids=comment_ids,
        )
        # Fire-and-forget engagement fetch on the comments we flipped
        # (mirrors the existing comment-level auto-stats hook).
        try:
            ids = [{"id": c["id"], "source": "comment"}
                   for c in db.conn.execute(
                       """SELECT id FROM comments
                           WHERE post_id = ? AND status = 'report'
                             AND report_month = ?""",
                       (pid, month)
                   ).fetchall()]
            items = _fetch_report_items(db, ids)
            _spawn_report_engagement_fetch(items)
        except Exception as e:
            print(f"[posts/to-report] auto-stats spawn failed: {e}", flush=True)
        return jsonify({"ok": True, **result})
    finally:
        db.close()


@app.route('/api/posts/<int:pid>/undo-report', methods=['POST'])
def api_post_undo_report(pid):
    """Revert a 'report' post + all of its reported comments back
    to their previous status. Idempotent."""
    db = get_db()
    try:
        result = db.undo_post_report(pid, actor_email=_admin_email())
        if result.get("post_restored_to") is None:
            return jsonify({"error": "post_not_in_report_state"}), 422
        return jsonify({"ok": True, **result})
    finally:
        db.close()


@app.route('/api/posts/bulk-to-report-filtered', methods=['POST'])
def api_posts_bulk_to_report_filtered():
    """Iterate every Live Subs post matching the given filter set
    and flip each to status='report' (along with its comments).

    Body:
      {
        report_month: "YYYY-MM",
        brand_id?: int,
        subreddit_id?: int,
        status?: "published" | "paid" | null,  # default both
        intent?: "commercial" | "comparison" | "informational",
      }
    """
    data = request.get_json() or {}
    month = (data.get('report_month') or '').strip()
    if not _valid_report_month(month):
        return jsonify({"error": "report_month must be YYYY-MM"}), 400
    try:
        brand_id = int(data['brand_id']) if data.get('brand_id') not in (None, '', 0) else None
    except (TypeError, ValueError):
        brand_id = None
    try:
        sub_id = int(data['subreddit_id']) if data.get('subreddit_id') not in (None, '', 0) else None
    except (TypeError, ValueError):
        sub_id = None
    status_filter = data.get('status') or None
    intent_filter = data.get('intent') or None
    if status_filter not in (None, 'published', 'paid'):
        return jsonify({"error": "status must be 'published' or 'paid' or omitted"}), 400

    db = get_db()
    try:
        # Build a candidate-post query that mirrors the Live Subs
        # Posts tab's filters. status default = published OR paid
        # (the lifecycle states eligible for reporting).
        where = ["p.is_live = 1"]
        params = []
        if status_filter:
            where.append("p.status = ?"); params.append(status_filter)
        else:
            where.append("p.status IN ('published', 'paid')")
        if brand_id:
            where.append(
                "(p.brand_id = ? OR p.id IN (SELECT post_id FROM post_brands WHERE brand_id = ?))"
            )
            params += [brand_id, brand_id]
        if sub_id:
            where.append("p.subreddit_id = ?"); params.append(sub_id)
        if intent_filter:
            where.append("p.intent = ?"); params.append(intent_filter)
        rows = db.conn.execute(
            f"SELECT id FROM posts p WHERE {' AND '.join(where)}",
            params
        ).fetchall()
        post_ids = [r["id"] for r in rows]
        result = db.bulk_move_posts_to_report(
            post_ids=post_ids,
            report_month=month,
            actor_email=_admin_email(),
            brand_id_override=brand_id,
        )
        # Auto-stats for everything just flipped.
        try:
            cmt_ids = db.conn.execute(
                f"""SELECT id FROM comments
                     WHERE post_id IN ({','.join('?' * len(post_ids))})
                       AND status = 'report' AND report_month = ?""",
                post_ids + [month]
            ).fetchall() if post_ids else []
            items = _fetch_report_items(db, [{"id": r["id"], "source": "comment"} for r in cmt_ids])
            _spawn_report_engagement_fetch(items)
        except Exception as e:
            print(f"[posts/bulk-to-report-filtered] auto-stats spawn failed: {e}", flush=True)
        result["candidates_considered"] = len(post_ids)
        return jsonify(result)
    finally:
        db.close()


@app.route('/api/comments/<int:cid>/undo-report', methods=['POST'])
def api_comment_undo_report(cid):
    source = (request.get_json() or {}).get('source', 'comment')
    if source not in ('comment', 'search_comment'):
        return jsonify({"error": "bad source"}), 400
    db = get_db()
    try:
        restored = db.undo_report(cid, source, actor_email=_admin_email())
        if restored is None:
            return jsonify({"error": "row not in report state"}), 422
        return jsonify({"ok": True, "restored_to": restored})
    finally:
        db.close()


@app.route('/api/admin/undo-replaced-batch', methods=['POST'])
def api_undo_replaced_batch():
    """FU72: undo a mistaken bulk-'replaced' call on Live Search comments.

      {brand_id | brand_name, preview: true}  -> READ-ONLY preview: the brand's current 'replaced'
          search comments, bucketed by report_added_at (the mistaken bulk call clusters at one
          timestamp) + the full list. No mutation. (Also returned when no `ids` are supplied.)
      {brand_id | brand_name, ids: [...]}      -> revert exactly those ids to their prev_status
          (deployed->deployed, paid->paid). Guarded: only 'replaced' comments that resolve to this
          brand are touched; a stray id is skipped."""
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        bid = data.get("brand_id")
        try:
            bid = int(bid) if bid not in (None, "", 0) else None
        except (TypeError, ValueError):
            bid = None
        if bid is None:
            name = (data.get("brand_name") or "").strip()
            if name:
                r = db.conn.execute(
                    "SELECT id FROM brands WHERE lower(name) = lower(?) ORDER BY id LIMIT 1",
                    (name,)).fetchone()
                bid = r["id"] if r else None
        if bid is None:
            return jsonify({"error": "brand_id or a matching brand_name is required"}), 400

        rows = db.list_replaced_search_comments_for_brand(bid)

        # Default to preview when no ids are given (safety) or preview is requested.
        if data.get("preview") or not data.get("ids"):
            from collections import OrderedDict
            buckets = OrderedDict()
            for row in rows:
                key = (row.get("report_added_at") or "")[:16] or "(none)"  # YYYY-MM-DD HH:MM
                b = buckets.setdefault(key, {"report_added_at_minute": key, "count": 0, "ids": []})
                b["count"] += 1
                b["ids"].append(row["id"])
            return jsonify({"preview": True, "brand_id": bid, "total_replaced": len(rows),
                            "batches": list(buckets.values()), "comments": rows})

        result = db.bulk_undo_replaced(ids=data.get("ids") or [], brand_id=bid,
                                       actor_email=_admin_email())
        result["brand_id"] = bid
        return jsonify(result)
    finally:
        db.close()


@app.route('/api/comments/bulk-to-report', methods=['POST'])
def api_bulk_to_report():
    """Body: {ids: [{id, source}], report_month, brand_id?}

    `brand_id` (optional) is applied as an override to any row in
    the batch whose brand_id is currently NULL. Already-branded
    rows keep their brand untouched.
    """
    data = request.get_json() or {}
    ids = data.get('ids') or []
    month = (data.get('report_month') or '').strip()
    brand_id = data.get('brand_id')
    try:
        brand_id = int(brand_id) if brand_id not in (None, '', 0) else None
    except (TypeError, ValueError):
        brand_id = None
    if not _valid_report_month(month):
        return jsonify({"error": "report_month must be YYYY-MM"}), 400
    db = get_db()
    try:
        # Live gate: only report comments still live on Reddit; non-live ones are left
        # untouched (NOT moved to removed). This path is small (a post's checked comments)
        # so the check runs inline.
        gate = _report_live_gate(db, ids)
        live = gate["live"]
        out = db.bulk_move_to_report(
            ids=live, report_month=month, actor_email=_admin_email(),
            brand_id_override=brand_id,
        )
        out["skipped_not_live"] = len(gate["not_live"])
        out["not_live"] = gate["not_live"]
        # Background engagement fetch for the (live) rows we moved.
        try:
            items = _fetch_report_items(db, live)
            _spawn_report_engagement_fetch(items)
        except Exception as e:
            print(f"[bulk-to-report] auto-stats spawn failed: {e}", flush=True)
        return jsonify(out)
    finally:
        db.close()


@app.route('/api/comments/bulk-to-report-filtered', methods=['POST'])
def api_bulk_to_report_filtered():
    """Move every comment matching the given filter (mirror of
    /api/all-comments/mark-paid-all's shape) into report state.

    Body: {report_month, brand_id?, subreddit_id?,
           account_id?, source?, date?, status?, filter?}

    `filter` (FU121, Live Search only — source='search_comment'):
      {status?, brand_name?, search_post_id?, report_month?, subreddits?[]}
      — the SAME authoritative Comments-tab filter shape check-live uses.
      When present, candidates come from _ls_filtered_search_comments
      (so Mark Reported All honors every active filter: brand, post,
      month, subreddits, status); the deployed/paid eligibility gate
      still applies on top. In this mode `brand_id` is ONLY the
      unbranded-rows override (candidate brand scoping comes from
      filter.brand_name), matching what the modal has always said.

    Without `filter` (legacy / Live Subs): `brand_id` is treated as a
    filter on candidate rows AND as an override for any unbranded rows
    in the resulting batch, as before.
    """
    data = request.get_json() or {}
    month = (data.get('report_month') or '').strip()
    brand_id = data.get('brand_id')
    try:
        brand_id = int(brand_id) if brand_id not in (None, '', 0) else None
    except (TypeError, ValueError):
        brand_id = None
    if not _valid_report_month(month):
        return jsonify({"error": "report_month must be YYYY-MM"}), 400
    # outcome: 'report' or 'replaced' — SAME flow (deployed/paid → live-gated → target);
    # only the final status label differs. ('replaced' = a fresh replacement comment the
    # operator deployed, categorized as 'replaced' rather than 'report'.)
    outcome = (data.get('outcome') or 'report').strip()
    if outcome not in ('report', 'replaced'):
        return jsonify({"error": "outcome must be 'report' or 'replaced'"}), 400
    target_status = 'replaced' if outcome == 'replaced' else 'report'
    eligible = ('deployed', 'paid')
    status_filter = data.get('status')
    if status_filter not in (None, 'deployed', 'paid', ''):
        return jsonify({"error": "status must be deployed or paid or omitted"}), 400
    # Capture request-scoped values before the background task (no request context inside).
    actor = _admin_email()
    sub_id = int(data['subreddit_id']) if data.get('subreddit_id') else None
    account_id = data.get('account_id') or None
    source = data.get('source') or None
    date = data.get('date') or None
    # FU121: the Comments-tab filter (only meaningful for search_comment candidates).
    flt = data.get('filter') if isinstance(data.get('filter'), dict) else None
    if flt is not None and source != 'search_comment':
        flt = None
    # FU122: a Live Search report sweep MUST carry the Comments-tab filter. A request
    # without one comes from a stale cached page (pre-FU121 JS) — the exact shape that
    # once swept EVERY brand's deployed comments into a report month. Reject it before
    # any task starts. Live Subs (source='comment') keeps its legacy body untouched.
    if source == 'search_comment' and flt is None:
        return jsonify({"error": "This page is outdated — hard-refresh (Cmd+Shift+R) "
                                 "and run again."}), 400
    # FU129: explicit operator opt-out of the per-comment live gate (checker unreachable).
    # The UI double-confirms before sending this.
    force_live = bool(data.get('force_live'))

    # The candidate set can be large (up to 10k). For the REPORT outcome each row needs a
    # Reddit liveness fetch, so it runs as a background task; only LIVE comments are moved
    # (non-live left untouched). The REPLACED outcome skips the live gate (its source is
    # already-removed 'replace' comments) but stays a task for symmetry / large batches.
    def task(_task_id=None):
        db = get_db()
        try:
            if flt is not None:
                # FU121: authoritative Live Search filter path — the same helper
                # check-live uses, so Mark Reported All matches exactly what the
                # Comments tab shows (brand/post/month/subreddits/status).
                items = _ls_filtered_search_comments(db, flt)
                ids = [{"id": r['id'], "source": "search_comment"}
                       for r in items if r.get('status') in eligible]
            else:
                candidates = db.get_all_comments_global(
                    status=status_filter, brand_id=brand_id, subreddit_id=sub_id,
                    account_id=account_id, source=source, date=date,
                    limit=10000, offset=0, live=None,
                )
                items = (candidates.get('items') if isinstance(candidates, dict) else candidates) or []
                ids = [{"id": r['id'], "source": r.get('source', 'comment')}
                       for r in items if r.get('status') in eligible]
            # Live gate BOTH outcomes — only comments actually live on Reddit are moved;
            # non-live ones are left at their current status (never moved to removed).
            # FU129: force_live (explicit, double-confirmed in the UI) skips the gate and
            # moves every eligible candidate — for when the checker can't reach Reddit.
            if force_live:
                gate = {"live": ids, "not_live": []}
            else:
                gate = _report_live_gate(db, ids, task_id=_task_id)
            move_ids = gate["live"]; skipped_not_live = len(gate["not_live"])
            # Breakdown of WHY rows were skipped, so a "nothing happened" run is legible:
            # confirmed removed vs couldn't-verify (missing/error after RSS+PullPush+JSON).
            removed_cnt = sum(1 for x in gate["not_live"] if x.get("liveness") == "removed")
            unverified_cnt = skipped_not_live - removed_cnt
            try:
                print(f"[bulk-to-report-filtered] outcome={outcome} filtered={flt is not None} forced={force_live} "
                      f"considered={len(items)} "
                      f"eligible={len(ids)} live={len(move_ids)} skipped={skipped_not_live} "
                      f"(removed={removed_cnt} unverified={unverified_cnt}) | not_live="
                      + ", ".join(f"{x['id']}:{x.get('liveness')}" for x in gate["not_live"][:50]),
                      flush=True)
            except Exception:
                pass
            out = db.bulk_move_to_report(
                ids=move_ids, report_month=month, actor_email=actor, brand_id_override=brand_id,
                target_status=target_status, allowed_from=eligible)
            out["candidates_considered"] = len(items)
            out["forced"] = force_live
            out["skipped_not_live"] = skipped_not_live
            out["skipped_removed"] = removed_cnt
            out["skipped_unverified"] = unverified_cnt
            try:
                _spawn_report_engagement_fetch(_fetch_report_items(db, move_ids))
            except Exception as e:
                print(f"[bulk-to-report-filtered] auto-stats spawn failed: {e}", flush=True)
            return out
        finally:
            db.close()

    tid = start_task("bulk-to-report-filtered", task, pass_task_id=True)
    return jsonify({"task_id": tid})


# ===========================================================================
# Client portal — separate password-based auth + scoped views
# ===========================================================================

def _acting_client_id():
    """Resolve the client this request is acting on:
      1. Admin mode via `?as=<id>` (requires admin OAuth session) —
         the admin can view any client's portal without a password.
      2. Real client login via `session['client_id']`.
    Returns (client_id, is_admin_view) or (None, False) when neither.
    """
    as_param = request.args.get('as')
    if as_param and _admin_authed():
        try:
            cid = int(as_param)
            session['as_client_id'] = cid
            return cid, True
        except (TypeError, ValueError):
            return None, False
    # Sticky admin view from the session
    if 'as_client_id' in session and _admin_authed():
        try:
            return int(session['as_client_id']), True
        except (TypeError, ValueError):
            session.pop('as_client_id', None)
    # Real client
    return session.get('client_id'), False


def client_required(f):
    @wraps(f)
    def wrap(*a, **kw):
        cid, _admin = _acting_client_id()
        if not cid:
            if request.path.startswith('/portal/api'):
                return jsonify({"error": "auth_required"}), 401
            return redirect('/portal/login')
        return f(*a, **kw)
    return wrap


@app.route('/portal')
def portal_root():
    cid, _ = _acting_client_id()
    if not cid:
        return redirect('/portal/login')
    return redirect('/portal/dashboard')


@app.route('/portal/login', methods=['GET'])
def portal_login_form():
    return render_template('portal/login.html', error=None)


@app.route('/portal/login', methods=['POST'])
def portal_login_submit():
    email = (request.form.get('email') or '').strip().lower()
    password = request.form.get('password') or ''
    if not email or not password:
        return render_template('portal/login.html', error='Email and password are required.'), 400
    db = get_db()
    try:
        client = db.get_client_by_email(email)
        if not client or not check_password_hash(client['password_hash'], password):
            return render_template('portal/login.html', error='Invalid email or password.'), 401
        session['client_id'] = client['id']
        db.touch_client_last_login(client['id'])
        return redirect('/portal/dashboard')
    finally:
        db.close()


@app.route('/portal/logout')
def portal_logout():
    session.pop('client_id', None)
    session.pop('as_client_id', None)
    return redirect('/portal/login')


# ----- Password reset (email-driven, self-serve) ---------------------------
#
# Flow:
#   1. Client hits /portal/forgot-password, enters an email.
#   2. If the email matches a client_emails row, we generate a random
#      token (secrets.token_urlsafe), store its SHA-256 hash + expiry
#      in `password_reset_tokens`, and email the raw token to the user
#      as a one-click link. We always show the same "if your email is
#      on file, you'll receive a link" message — never disclose whether
#      a given email exists.
#   3. The client clicks the link → /portal/reset-password/<token>,
#      enters a new password, submits.
#   4. We verify the token (unconsumed, unexpired), update the client's
#      password_hash, and mark the token consumed.
#
# Email delivery: smtplib with SMTP_HOST / SMTP_PORT / SMTP_USER /
# SMTP_PASS / MAIL_FROM env vars. If SMTP_HOST isn't configured, the
# reset link is printed to the console (dev mode) so the admin can
# hand it over manually until SMTP is wired up.

import secrets as _secrets
import hashlib as _hashlib
from datetime import datetime, timedelta


_RESET_TOKEN_TTL_MINUTES = int(os.environ.get('RESET_TOKEN_TTL_MINUTES', '60'))


def _hash_reset_token(raw):
    """SHA-256 the raw token before storing. Even if the DB leaks, the
    raw tokens stay safe (attackers see hashes only).
    """
    return _hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _send_email(to_addr, subject, body_text):
    """Best-effort plain-text email send.

    Reads SMTP config from env. If SMTP_HOST is missing, prints the
    message to stdout instead — useful for dev / staging where no
    mail relay is wired. The reset flow falls back gracefully: the
    user still sees the success page, but the link is in the server
    log instead of their inbox.

    Returns True on a successful network send, False on print-fallback
    or any error (callers don't change behaviour based on this).
    """
    host = os.environ.get('SMTP_HOST', '').strip()
    if not host:
        print(f"[email/dev-fallback] To: {to_addr}\n"
              f"[email/dev-fallback] Subject: {subject}\n"
              f"[email/dev-fallback] ---\n{body_text}\n"
              f"[email/dev-fallback] ---", flush=True)
        return False
    try:
        import smtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        msg['From'] = os.environ.get('MAIL_FROM', 'no-reply@localhost')
        msg['To'] = to_addr
        msg['Subject'] = subject
        msg.set_content(body_text)
        port = int(os.environ.get('SMTP_PORT', '587'))
        user = os.environ.get('SMTP_USER', '').strip()
        pw = os.environ.get('SMTP_PASS', '').strip()
        use_ssl = os.environ.get('SMTP_SSL', 'false').lower() in ('1', 'true', 'yes')
        if use_ssl or port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=20) as s:
                if user and pw:
                    s.login(user, pw)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=20) as s:
                s.ehlo()
                try:
                    s.starttls()
                    s.ehlo()
                except Exception:
                    pass  # plain — uncommon but possible for internal relays
                if user and pw:
                    s.login(user, pw)
                s.send_message(msg)
        return True
    except Exception as e:
        print(f"[email] send failed to {to_addr}: {e}", flush=True)
        return False


@app.route('/portal/forgot-password', methods=['GET'])
def portal_forgot_form():
    return render_template('portal/forgot_password.html', sent=False, error=None)


@app.route('/portal/forgot-password', methods=['POST'])
def portal_forgot_submit():
    email = (request.form.get('email') or '').strip().lower()
    # Always render the same "check your inbox" page — never disclose
    # whether the email exists. The actual fork is hidden behind that
    # uniform response.
    db = get_db()
    try:
        client = db.get_client_by_email(email) if email else None
        if client:
            raw = _secrets.token_urlsafe(40)
            token_hash = _hash_reset_token(raw)
            expires_at = (datetime.utcnow() + timedelta(minutes=_RESET_TOKEN_TTL_MINUTES)).strftime('%Y-%m-%d %H:%M:%S')
            db.create_password_reset_token(
                client_id=client['id'],
                token_hash=token_hash,
                expires_at=expires_at,
                requested_email=email,
                requested_ip=(request.headers.get('X-Forwarded-For', '') or request.remote_addr or ''),
            )
            link = request.url_root.rstrip('/') + f"/portal/reset-password/{raw}"
            body = (
                f"Hi,\n\n"
                f"Someone requested a password reset for the {client['name']} client portal.\n"
                f"If this was you, follow the link below to set a new password "
                f"(valid for {_RESET_TOKEN_TTL_MINUTES} minutes):\n\n"
                f"{link}\n\n"
                f"If you didn't request this, ignore this email — your password will not change.\n"
            )
            _send_email(
                to_addr=email,
                subject=f"{client['name']} portal — password reset",
                body_text=body,
            )
    finally:
        db.close()
    return render_template('portal/forgot_password.html', sent=True, error=None)


@app.route('/portal/reset-password/<token>', methods=['GET'])
def portal_reset_form(token):
    db = get_db()
    try:
        row = db.get_password_reset_by_token_hash(_hash_reset_token(token))
        if not row:
            return render_template('portal/reset_password.html', token=None,
                                   error='This reset link is invalid or has expired. Request a new one.',
                                   success=False)
        return render_template('portal/reset_password.html', token=token,
                               error=None, success=False)
    finally:
        db.close()


@app.route('/portal/reset-password/<token>', methods=['POST'])
def portal_reset_submit(token):
    new = request.form.get('new_password') or ''
    confirm = request.form.get('confirm_password') or ''
    if len(new) < 8 or new != confirm:
        db = get_db()
        try:
            valid = bool(db.get_password_reset_by_token_hash(_hash_reset_token(token)))
        finally:
            db.close()
        return render_template('portal/reset_password.html',
                               token=token if valid else None,
                               error='Password must be at least 8 characters and match confirmation.',
                               success=False), 400
    db = get_db()
    try:
        token_hash = _hash_reset_token(token)
        row = db.get_password_reset_by_token_hash(token_hash)
        if not row:
            return render_template('portal/reset_password.html', token=None,
                                   error='This reset link is invalid or has expired. Request a new one.',
                                   success=False), 410
        db.update_client(row['client_id'], password_hash=generate_password_hash(new))
        db.consume_password_reset_token(token_hash)
        # Best-effort cleanup of stale tokens to keep the table tidy
        try: db.cleanup_expired_password_resets()
        except Exception: pass
        return render_template('portal/reset_password.html', token=None,
                               error=None, success=True)
    finally:
        db.close()


@app.route('/portal/exit-admin-view')
def portal_exit_admin_view():
    session.pop('as_client_id', None)
    return redirect('/')


@app.route('/portal/dashboard')
@client_required
def portal_dashboard():
    cid, is_admin = _acting_client_id()
    db = get_db()
    try:
        client = db.get_client(cid)
        if not client:
            return abort(404)
        months = db.get_report_months_for_client(cid)
        # Flat per-(brand, month, status) aggregate for the
        # "By Brand" tab. JSON-serialized into the template so
        # JS can slice/filter without another round-trip.
        brand_rows = db.get_report_aggregate_for_client(cid)
        # FU306 — elite mentions on the dashboard itself, not only behind a nav item: the
        # cards are dropped entirely when there is no elite programme for this client, and
        # the same rule picks them as on the landing page (FU308).
        elite_cards = _elite_visible_cards(db.elite_brand_cards(cid), is_admin)
        return render_template(
            'portal/dashboard.html',
            client=client, months=months,
            brand_rows=brand_rows,
            elite_cards=elite_cards,
            is_admin_view=is_admin,
        )
    finally:
        db.close()


@app.route('/portal/brand/<int:brand_id>')
@client_required
def portal_brand(brand_id):
    """Brand overview page. Lists every month that has at least one
    reported comment under this brand for the active client, as month
    tiles (same shape as the dashboard's By Month grid). Clicking a
    tile drills into /portal/month/<m>?brand=<brand_name> so the
    filter follows the user through.
    """
    cid, is_admin = _acting_client_id()
    db = get_db()
    try:
        client = db.get_client(cid)
        if not client:
            return abort(404)
        # Authorization: the client must actually have this brand on
        # their `client_brands` row. Otherwise admins could in theory
        # construct a URL referring to a brand the client doesn't
        # own — even in admin-view that's a confusing surface.
        client_brand_ids = set(db.client_brand_ids(cid))
        if brand_id not in client_brand_ids:
            return abort(404)
        # Resolve brand name; bail if the brand row doesn't exist.
        brand_row = db.conn.execute(
            "SELECT id, name FROM brands WHERE id = ?", (brand_id,)
        ).fetchone()
        if not brand_row:
            return abort(404)
        # Reuse the existing aggregate query — already scoped to the
        # client's brands — and filter to this one brand. The aggregate
        # returns a flat (brand, month) grid; collapse to per-month.
        # Keep the per-pipeline counts so the template can render
        # Mentions and HQ Mentions separately.
        agg = db.get_report_aggregate_for_client(cid)
        keys = ("mentions_total", "mentions_live", "mentions_removed", "mentions_replace", "mentions_replaced",
                "hq_total", "hq_live", "hq_removed", "hq_replace", "hq_replaced",
                "total", "live", "removed", "replace", "replaced")
        per_month = {}
        for r in agg:
            if r['brand_id'] != brand_id:
                continue
            m = r['month']
            slot = per_month.setdefault(m, {"month": m, **{k: 0 for k in keys}})
            for k in keys:
                slot[k] += r.get(k) or 0
        months = sorted(per_month.values(), key=lambda r: r["month"], reverse=True)
        return render_template(
            'portal/brand.html',
            client=client, brand=dict(brand_row),
            months=months, is_admin_view=is_admin,
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Elite mentions (FU303) — the hand-maintained posts + comments we keep alive
# over time, grouped under a brand's target prompts and their fan-out children.
#
# Deliberately self-contained: it reads and writes only `elite_prompts` /
# `elite_mentions` and touches nothing in the generated pipelines or the
# internal dashboard. Clients SEE it; only an admin in admin view (?as=<id>)
# can change it, so a client cannot edit a deliverable we maintain for them.
# ---------------------------------------------------------------------------

from urllib.parse import urlencode as _elite_urlencode


def _elite_guard(brand_id, need_admin):
    """Resolve (client_id, is_admin, db) for an elite route, or an abort.

    Every route goes through this: the brand must be on the acting client's own
    `client_brands` row, so an admin cannot reach another client's brand by editing the
    URL, and a write additionally requires admin view.
    """
    cid, is_admin = _acting_client_id()
    db = get_db()
    bad = None
    if not db.get_client(cid):
        bad = 404
    elif brand_id is not None and brand_id not in set(db.client_brand_ids(cid)):
        bad = 404
    elif need_admin and not is_admin:
        bad = 403
    if bad:
        db.close()          # close BEFORE aborting: abort raises, and a leaked
        abort(bad)          # connection here would hold the sqlite file open
    return cid, is_admin, db


def _elite_visible_cards(cards, is_admin):
    """FU308 — a brand with no elite mentions gets no card.

    The exception is deliberate: an admin keeps a card for a brand that has prompts but no
    mentions yet, because the card is the way in to the page where mentions are added. Hiding
    it would leave a half-built programme reachable only from the brand page, which is the
    sort of dead end that gets reported as a missing feature.

    The test is `links_total`, not the prompt count, even though FU310 made one prompt one
    mention: a prompt with nothing attached to it yet is a card of zeroes to a client, which
    is what this filter exists to remove.
    """
    return [c for c in cards
            if c['links_total'] or (is_admin and c['targets_total'])]


def _elite_startable_brands(cards, is_admin):
    """FU312 — the brands an admin can start an elite programme on: exactly the ones that
    FU308 gives no card to.

    Without this list the FIRST prompt for a brand is unreachable through the portal. The
    page that adds it is the brand's elite page, and every link to it was conditional on the
    brand already having something: this page drops a card with nothing on it, and the
    dashboard's By Brand grid is built from REPORTED COMMENTS, so a brand nobody has reported
    on yet has no card there either — which is where the "Elite mentions" button lives. A
    brand-new client is exactly that case, and the empty state used to point at a dashboard
    button that was not on the dashboard.

    Defined as the COMPLEMENT of the card filter rather than by its own rule about prompt
    counts, so the two cannot drift: an admin sees every brand either as a card or as a way
    to start one, never both and never neither. That also covers the odd states for free — a
    brand left holding only a fan-out whose parent was deleted gets no card, and so lands
    here, which is the one way back to it.

    Admins only, because only an admin can add a prompt; a client would get a list of brands
    whose only content is the fact that we have not started on them, which is what FU308 took
    off this page.
    """
    if not is_admin:
        return []
    carded = {c['id'] for c in _elite_visible_cards(cards, is_admin)}
    return [c for c in cards if c['id'] not in carded]


def _elite_back(brand_id, is_admin, cid, err=None, open_ids=()):
    """Back to the page, carrying any validation message in the query string — the portal
    has no flash-message machinery and this is not worth introducing one for.

    FU304: the cards are collapsed by default, so a write would otherwise bounce the operator
    back to a shut page with no sign of what they just added. `open_ids` rides along and the
    page re-opens those prompts.
    """
    params = []
    if is_admin:
        params.append(('as', cid))
    if err:
        params.append(('err', err))
    for pid in open_ids or ():
        if pid:
            params.append(('open', pid))
    qs = ('?' + _elite_urlencode(params)) if params else ''
    return redirect(f"/portal/brand/{brand_id}/elite{qs}")


@app.route('/portal/elite')
@client_required
def portal_elite_home():
    """FU306 — the elite mentions landing page: one card per brand, no month bucketing.

    The question this page answers is "what are we maintaining for each brand right now",
    which a month filter would actively get in the way of: the mentions that matter most are
    usually the oldest ones still live.
    """
    cid, is_admin, db = _elite_guard(None, need_admin=False)
    try:
        # One read, two readings of it: the cards worth showing, and (for an admin) the
        # brands with nothing to show yet, which are the ones still to be set up.
        cards = db.elite_brand_cards(cid)
        return render_template(
            'portal/elite_home.html',
            client=db.get_client(cid),
            cards=_elite_visible_cards(cards, is_admin),
            startable=_elite_startable_brands(cards, is_admin),
            is_admin_view=is_admin,
        )
    finally:
        db.close()


def _elite_csv_cell(value):
    """Guard against CSV injection: a cell beginning =, +, - or @ is run as a FORMULA by
    Excel and Sheets when the file is opened. The prompts and labels here are typed by hand
    and go to clients, so a leading character is prefixed with an apostrophe, which the
    spreadsheet strips on display. Applied to text only — the numeric columns pass through,
    so a negative score stays a number.
    """
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _elite_csv_response(rows, stem):
    """The rows as a CSV download, named <stem>-<today>.csv.

    Written with a BOM: without one, Excel on Windows reads the file as its local codepage
    and mangles every non-ASCII character in a prompt or a label.
    """
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(list(ELITE_EXPORT_COLUMNS))
    for row in rows:
        writer.writerow([_elite_csv_cell(row[c]) for c in ELITE_EXPORT_COLUMNS])
    safe = re.sub(r"[^a-z0-9]+", "-", (stem or "brand").lower()).strip("-") or "brand"
    name = f"elite-mentions-{safe}-{datetime.utcnow().strftime('%Y-%m-%d')}.csv"
    return Response(
        "\ufeff" + out.getvalue(),
        mimetype="text/csv",      # Flask appends charset=utf-8; naming it here duplicates it
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@app.route('/portal/brand/<int:brand_id>/elite.csv')
@client_required
def portal_brand_elite_csv(brand_id):
    """FU311 — one brand's elite mentions as a spreadsheet.

    Open to the client, not just the admin: everything in the file is already on the page
    they can read, and the export exists so they can keep their own copy of it.
    """
    cid, _is_admin, db = _elite_guard(brand_id, need_admin=False)
    try:
        brand = db.conn.execute(
            "SELECT id, name FROM brands WHERE id = ?", (brand_id,)).fetchone()
        if not brand:
            return abort(404)
        return _elite_csv_response(db.elite_export_rows([brand_id]), brand["name"])
    finally:
        db.close()


@app.route('/portal/elite.csv')
@client_required
def portal_elite_csv():
    """Every brand the acting client can see, in one file, brand by brand.

    Scoped through `client_brand_ids`, the same list the landing page is built from, so the
    export can never reach further than the page that offers it.
    """
    cid, _is_admin, db = _elite_guard(None, need_admin=False)
    try:
        client = db.get_client(cid)
        return _elite_csv_response(db.elite_export_rows(db.client_brand_ids(cid)),
                                   (client or {})["name"] if client else "brands")
    finally:
        db.close()


@app.route('/portal/elite/prompts/<int:prompt_id>/active', methods=['POST'])
@client_required
def portal_elite_set_active(prompt_id):
    """Pause or resume a prompt (admin only). Nothing is deleted: a paused prompt keeps its
    mentions and stays on the page, it just stops counting as active on the brand cards."""
    db0 = get_db()
    try:
        brand_id = db0.elite_prompt_brand(prompt_id)
    finally:
        db0.close()
    if brand_id is None:
        return abort(404)
    cid, is_admin, db = _elite_guard(brand_id, need_admin=True)
    try:
        db.elite_set_active(prompt_id, (request.form.get('active') or '').strip() == '1')
        return _elite_back(brand_id, is_admin, cid, None,
                           (db.elite_prompt_parent(prompt_id), prompt_id))
    finally:
        db.close()


@app.route('/portal/brand/<int:brand_id>/elite')
@client_required
def portal_brand_elite(brand_id):
    """The brand's elite mentions: target prompts, their fan-out children, and the
    posts/comments under each. Read-only unless the viewer is an admin."""
    cid, is_admin, db = _elite_guard(brand_id, need_admin=False)
    try:
        brand_row = db.conn.execute(
            "SELECT id, name FROM brands WHERE id = ?", (brand_id,)).fetchone()
        if not brand_row:
            return abort(404)
        tree = db.elite_tree(brand_id)
        n_mentions = sum(len(p["mentions"]) + sum(len(c["mentions"]) for c in p["children"])
                         for p in tree)
        open_ids = {int(v) for v in request.args.getlist('open') if v.isdigit()}
        return render_template(
            'portal/elite.html',
            client=db.get_client(cid), brand=dict(brand_row),
            tree=tree, n_mentions=n_mentions, is_admin_view=is_admin,
            open_ids=open_ids,
            err=request.args.get('err'),
        )
    finally:
        db.close()


@app.route('/portal/brand/<int:brand_id>/elite/prompts', methods=['POST'])
@client_required
def portal_elite_add_prompt(brand_id):
    cid, is_admin, db = _elite_guard(brand_id, need_admin=True)
    try:
        raw_parent = (request.form.get('parent_id') or '').strip()
        # A non-numeric parent is an error, not "no parent": silently filing a fan-out
        # prompt as a second target is the kind of wrong that looks like it worked.
        parent_id = int(raw_parent) if raw_parent.isdigit() else None
        err, new_id = None, None
        if raw_parent and parent_id is None:
            err = 'parent prompt not found'
        else:
            try:
                new_id = db.elite_add_prompt(brand_id, request.form.get('title'), parent_id)
            except ValueError as e:
                err = str(e)
        return _elite_back(brand_id, is_admin, cid, err, (parent_id, new_id))
    finally:
        db.close()


@app.route('/portal/elite/prompts/<int:prompt_id>/mentions', methods=['POST'])
@client_required
def portal_elite_add_mention(prompt_id):
    db0 = get_db()
    try:
        brand_id = db0.elite_prompt_brand(prompt_id)
    finally:
        db0.close()
    if brand_id is None:
        return abort(404)
    cid, is_admin, db = _elite_guard(brand_id, need_admin=True)
    try:
        err = None
        try:
            db.elite_add_mention(prompt_id, request.form.get('kind'),
                                 request.form.get('url'),
                                 request.form.get('label'),
                                 request.form.get('published_at'),
                                 request.form.get('month'),
                                 request.form.get('upvotes'))
        except ValueError as e:
            err = str(e)
        return _elite_back(brand_id, is_admin, cid, err,
                           (db.elite_prompt_parent(prompt_id), prompt_id))
    finally:
        db.close()


@app.route('/portal/elite/prompts/<int:prompt_id>/delete', methods=['POST'])
@client_required
def portal_elite_delete_prompt(prompt_id):
    db0 = get_db()
    try:
        brand_id = db0.elite_prompt_brand(prompt_id)
    finally:
        db0.close()
    if brand_id is None:
        return abort(404)
    cid, is_admin, db = _elite_guard(brand_id, need_admin=True)
    try:
        db.elite_delete_prompt(prompt_id)
        return _elite_back(brand_id, is_admin, cid)
    finally:
        db.close()


@app.route('/portal/elite/mentions/<int:mention_id>/delete', methods=['POST'])
@client_required
def portal_elite_delete_mention(mention_id):
    db0 = get_db()
    try:
        brand_id = db0.elite_mention_brand(mention_id)
    finally:
        db0.close()
    if brand_id is None:
        return abort(404)
    cid, is_admin, db = _elite_guard(brand_id, need_admin=True)
    try:
        prompt_id = db.elite_mention_prompt(mention_id)
        db.elite_delete_mention(mention_id)
        return _elite_back(brand_id, is_admin, cid, None,
                           (db.elite_prompt_parent(prompt_id), prompt_id))
    finally:
        db.close()


@app.route('/portal/month/<month>')
@client_required
def portal_month(month):
    if not _valid_report_month(month):
        return abort(404)
    cid, is_admin = _acting_client_id()
    db = get_db()
    try:
        client = db.get_client(cid)
        if not client:
            return abort(404)
        # Post-grouped view: Live Subs comments are clustered under
        # their parent post; Live Search comments are kept flat
        # (they have no post container). Total/live/removed KPIs are
        # derived from the union below in the template.
        grouped = db.get_posts_for_client_month(cid, month)
        # Keep the flat row list around for KPI math + the search
        # comments section (rendered as before).
        rows = db.get_comments_for_client_month(cid, month)
        return render_template(
            'portal/month.html',
            client=client, month=month, rows=rows,
            posts=grouped["posts"], search_comments=grouped["search_comments"],
            is_admin_view=is_admin,
        )
    finally:
        db.close()


@app.route('/portal/api/find-link')
@client_required
def portal_find_link():
    """Resolve a pasted Reddit post/comment link to its location in THIS
    client's monthly reports. Returns JSON:
      {found:true, month, brand, fid, kind}  — fid = the immutable post/comment
        id the month page highlights; kind = 'comment' | 'hq' | 'mention'.
      {found:false, reason}                  — unrecognized / not reported / not theirs.
    Strictly client-scoped (report_client_id, else the client's brand list) so a
    client can never resolve a link to records they don't own. Reuses the same
    URL parsing + matching as admin Bulk Deploy."""
    from bulk_deploy import classify_reddit_url
    cid, _is_admin = _acting_client_id()
    url = (request.args.get('url') or '').strip()
    if not url:
        return jsonify({"found": False, "reason": "Paste a Reddit post or comment link."})
    parsed = classify_reddit_url(url)
    if not parsed:
        return jsonify({"found": False, "reason": "That doesn't look like a Reddit post or comment link."})
    db = get_db()
    try:
        brand_ids = set(db.client_brand_ids(cid))

        def _owned(row, post_brand_id=None):
            rcid = row.get("report_client_id")
            if rcid is not None:
                return int(rcid) == int(cid)
            bid = row.get("brand_id") or post_brand_id
            return bid in brand_ids if bid is not None else False

        def _brand_name(bid):
            if not bid:
                return ""
            r = db.conn.execute("SELECT name FROM brands WHERE id = ?", (bid,)).fetchone()
            return (r["name"] if r else "") or ""

        # --- Comment link: match in legacy comments, then Live Search comments ---
        if parsed.get("comment_id"):
            comment_id = parsed["comment_id"]
            row = db.find_comment_by_url(url) or db.find_comment_by_reddit_comment_id(comment_id)
            src = "comment"
            if not row:
                row = db.find_search_comment_by_url(url) or db.find_search_comment_by_reddit_comment_id(comment_id)
                src = "search_comment"
            if row:
                post_brand_id = None
                if src == "comment" and row.get("post_id"):
                    pr = db.conn.execute("SELECT brand_id FROM posts WHERE id = ?", (row["post_id"],)).fetchone()
                    post_brand_id = pr["brand_id"] if pr else None
                elif src == "search_comment" and row.get("search_post_id"):
                    pr = db.conn.execute("SELECT brand_id FROM search_posts WHERE id = ?", (row["search_post_id"],)).fetchone()
                    post_brand_id = pr["brand_id"] if pr else None
                if not _owned(row, post_brand_id):
                    return jsonify({"found": False, "reason": "That link isn't in your reports."})
                if not row.get("report_month"):
                    return jsonify({"found": False, "reason": "That comment isn't in a monthly report yet."})
                return jsonify({"found": True, "month": row["report_month"],
                                "brand": _brand_name(row.get("brand_id") or post_brand_id),
                                "fid": comment_id, "kind": "comment"})
            # No comment row → fall through to post-level (the parent post may be a reported HQ).

        # --- Post link (or comment not matched): use the immutable post id ---
        post_id = parsed.get("post_id")
        for kind, post in db.find_posts_by_reddit_post_id(post_id):
            if kind == "post":
                r = db.conn.execute(
                    """SELECT report_month, COALESCE(report_client_id, -1) AS rcid
                         FROM comments
                        WHERE post_id = ? AND report_month IS NOT NULL
                          AND status IN ('report','removed','replace')
                        ORDER BY report_added_at DESC, id DESC LIMIT 1""",
                    (post["id"],)).fetchone()
                pbid = post.get("brand_id")
                if r and r["report_month"] and ((r["rcid"] != -1 and r["rcid"] == cid) or (r["rcid"] == -1 and pbid in brand_ids)):
                    return jsonify({"found": True, "month": r["report_month"],
                                    "brand": _brand_name(pbid), "fid": post_id, "kind": "hq"})
            else:  # search_post → its reported Mentions
                r = db.conn.execute(
                    """SELECT report_month, COALESCE(report_client_id, -1) AS rcid, brand_id
                         FROM search_comments
                        WHERE search_post_id = ? AND report_month IS NOT NULL
                          AND status IN ('report','removed','replace')
                        ORDER BY report_added_at DESC, id DESC LIMIT 1""",
                    (post["id"],)).fetchone()
                if r and r["report_month"]:
                    rbid = r["brand_id"] or post.get("brand_id")
                    if (r["rcid"] != -1 and r["rcid"] == cid) or (r["rcid"] == -1 and rbid in brand_ids):
                        return jsonify({"found": True, "month": r["report_month"],
                                        "brand": _brand_name(rbid), "fid": post_id, "kind": "mention"})
        return jsonify({"found": False, "reason": "That link isn't in your reports."})
    finally:
        db.close()


@app.route('/portal/month/<month>/export.csv')
@client_required
def portal_month_export(month):
    if not _valid_report_month(month):
        return abort(404)
    cid, _ = _acting_client_id()
    # Optional filters propagated from the in-page filter bar. The
    # frontend rebuilds the export URL on click to include whatever
    # is currently active, so the CSV mirrors what the user sees in
    # the table. All four params are case-insensitive and optional;
    # empty / missing = "all".
    #
    # `status` accepts 'report' (= Live, matches data-status on the
    # HQ row + search_comments.status='report'), 'removed', or
    # 'replace'. We normalise 'live' → 'report' for convenience so
    # external callers can use either label.
    brand_f = (request.args.get('brand') or '').strip()
    sub_f = (request.args.get('sub') or '').strip()
    status_f = (request.args.get('status') or '').strip().lower()
    if status_f == 'live':
        status_f = 'report'
    db = get_db()
    try:
        grouped = db.get_posts_for_client_month(cid, month)
    finally:
        db.close()

    # Apply the same filter predicates the in-page renderer uses
    # (templates/portal/month.html → applyFilters). Keeps the
    # exported rows in lockstep with what's visible on screen.
    def _post_passes(post):
        if brand_f and (post.get('brand_name') or '') != brand_f:
            return False
        if sub_f and (post.get('subreddit_name') or '') != sub_f:
            return False
        if status_f:
            derived = (post.get('derived_status') or 'live').lower()
            # data-status on HQ rows maps live→'report',
            # removed→'removed', replace→'replace'.
            row_status = 'report' if derived == 'live' else derived
            if row_status != status_f:
                return False
        return True

    def _mention_passes(c):
        if brand_f and (c.get('brand_name') or '') != brand_f:
            return False
        if sub_f and (c.get('subreddit_name') or '') != sub_f:
            return False
        if status_f and (c.get('status') or '') != status_f:
            return False
        return True

    grouped = {
        "posts": [p for p in (grouped.get("posts") or []) if _post_passes(p)],
        "search_comments": [c for c in (grouped.get("search_comments") or []) if _mention_passes(c)],
    }

    # Sectioned single-file CSV — mirrors the HTML layout:
    #   === HQ Mentions ===       (Live Subs posts, one row each)
    #     Subreddit | Published Date | Post Title | Post Link | Mention Link
    #   === Mentions ===          (Live Search comments, full column set)
    #     Subreddit | Published Date | Comment URL | Comment Content |
    #     Upvotes | Replies | Status
    # Sections with zero rows are omitted so the file is clean for
    # single-pipeline clients.
    def fmt_date(raw):
        if not raw:
            return ""
        m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', str(raw))
        return f"{m.group(2)}/{m.group(3)}/{m.group(1)}" if m else ""

    buf = _io.StringIO()
    w = _csv.writer(buf)

    posts_list = grouped.get("posts", []) or []
    search_list = grouped.get("search_comments", []) or []

    if posts_list:
        w.writerow(["=== HQ Mentions ==="])
        w.writerow([
            "Subreddit", "Published Date", "Post Title",
            "Post Link", "Mention Link", "Status",
        ])
        for post in posts_list:
            sub = f"r/{post.get('subreddit_name')}" if post.get('subreddit_name') else ''
            # posted_at = Reddit-side publish timestamp (preferred).
            # deployed_at / paid_at / created_at = internal stamps,
            # used only as fallback for legacy rows.
            published = fmt_date(
                post.get('posted_at')
                or post.get('deployed_at')
                or post.get('paid_at')
                or post.get('created_at')
            )
            derived = (post.get('derived_status') or 'live').lower()
            # 'replace' is the recent-removal sub-state — surface it
            # distinctly in the export so the client team can spot
            # rows that are eligible for redeploy.
            if derived == 'replace':
                status_label = 'Replace'
            elif derived == 'removed':
                status_label = 'Removed'
            else:
                status_label = 'Live'
            w.writerow([
                sub,
                published,
                post.get('title') or '',
                post.get('reddit_url') or '',
                post.get('mention_link') or '',
                status_label,
            ])

    if search_list:
        if posts_list:
            w.writerow([])  # blank separator row between sections
        w.writerow(["=== Mentions ==="])
        w.writerow([
            "Subreddit", "Published Date", "Comment URL",
            "Comment Content", "Upvotes", "Replies", "Status",
        ])
        for c in search_list:
            sub = f"r/{c.get('subreddit_name')}" if c.get('subreddit_name') else ''
            published = fmt_date(c.get('posted_at') or c.get('deployed_at'))
            _st = c.get('status') or ''
            if _st == 'report':
                status_label = 'Live'
            elif _st == 'replace':
                status_label = 'Replace'
            elif _st == 'removed':
                status_label = 'Removed'
            else:
                status_label = _st
            w.writerow([
                sub,
                published,
                c.get('reddit_comment_url') or '',
                c.get('body') or '',
                c.get('upvotes') if c.get('upvotes') is not None else '',
                c.get('num_replies') if c.get('num_replies') is not None else '',
                status_label,
            ])

    resp = make_response(buf.getvalue())
    resp.headers['Content-Type'] = 'text/csv; charset=utf-8'
    resp.headers['Content-Disposition'] = f'attachment; filename="report-{month}.csv"'
    return resp


def _build_check_live_items(rows, brand_filter=None, status_filter=None, sub_filter=None):
    """Map reported-comment rows into the shape `_check_live_batch`
    expects. Optional `brand_filter` (case-insensitive name) narrows
    to a single brand — used when the live-check is scoped from a
    brand context.

    FU75: `status_filter` (a single report status — report/removed/
    replace/replaced) and `sub_filter` (a subreddit name, with or
    without an 'r/' prefix) narrow the recheck to match the on-screen
    filter bar, so "Update status" while filtered to Replaced rechecks
    only replaced rows (not the whole month). None = no narrowing."""
    def _norm_sub(s):
        s = (s or "").strip().lower()
        return s[2:] if s.startswith("r/") else s
    items = []
    bf = (brand_filter or "").strip().lower() or None
    sf = (status_filter or "").strip().lower() or None
    subf = _norm_sub(sub_filter) or None
    for r in rows:
        if bf and (r.get("brand_name") or "").strip().lower() != bf:
            continue
        if sf and (r.get("status") or "").strip().lower() != sf:
            continue
        if subf and _norm_sub(r.get("subreddit_name")) != subf:
            continue
        items.append({
            "id": r["id"],
            "source": r.get("source", "comment"),
            "reddit_comment_url": r.get("reddit_comment_url"),
            "status": r.get("status"),
            "account_id": r.get("account_id"),
            "brand_name": r.get("brand_name"),
            "subreddit": r.get("subreddit_name"),
        })
    return items


@app.route('/portal/month/<month>/check-live', methods=['POST'])
@client_required
def portal_month_check_live(month):
    if not _valid_report_month(month):
        return abort(404)
    cid, _ = _acting_client_id()
    # Optional brand scope. When the user arrived at the month page
    # via a brand card, the URL carries ?brand=<name>; passing it
    # back here scopes the live-check to that brand's reports for
    # the month so we don't recheck every other brand's deliverables.
    brand_filter = (request.args.get('brand') or '').strip() or None
    if not brand_filter:
        try:
            body = request.get_json(silent=True) or {}
            brand_filter = (body.get('brand') or '').strip() or None
        except Exception:
            brand_filter = None
    # FU75: honor the on-screen status/sub filter so "Update status" while filtered to (e.g.) Replaced
    # rechecks ONLY replaced rows, not the whole month.
    status_filter = (request.args.get('status') or '').strip() or None
    sub_filter = (request.args.get('sub') or '').strip() or None

    def task(_task_id=None):
        bg = Database(DB_PATH)
        bg.connect(); bg.initialize()
        try:
            # Superset query: reported comments + every HQ root for
            # reported posts (even if the HQ root is still in
            # 'deployed' / 'paid' status). Without the HQ-root
            # extras, the dashboard would keep showing Live for
            # posts whose HQ comment is removed on Reddit but
            # never got refreshed because move_post_to_report
            # didn't flip its status.
            rows = bg.get_check_live_items_for_client_month(cid, month)
            items = _build_check_live_items(rows, brand_filter, status_filter, sub_filter)
            return _check_live_batch(
                items, bg,
                log_prefix=(f"PORTAL-CHECK-LIVE c={cid} m={month} brand={brand_filter or '*'} "
                            f"status={status_filter or '*'} sub={sub_filter or '*'}"),
                task_id=_task_id,
            )
        finally:
            try: bg.close()
            except Exception: pass

    tid = start_task('portal-check-live', task, pass_task_id=True)
    return jsonify({"task_id": tid})


@app.route('/portal/brand/<int:bid>/check-live', methods=['POST'])
@client_required
def portal_brand_check_live(bid):
    """Run live-check on every reported comment that resolves to
    this brand across ALL months — scoped to the active client.
    Used by the brand-overview page so the admin can refresh just
    one brand without recomputing every other brand's status."""
    cid, _ = _acting_client_id()
    db = get_db()
    try:
        # Authorization: client must have this brand on their
        # client_brands row.
        if bid not in set(db.client_brand_ids(cid)):
            return abort(404)
        brand_row = db.conn.execute(
            "SELECT name FROM brands WHERE id = ?", (bid,)
        ).fetchone()
        brand_name = brand_row["name"] if brand_row else None
    finally:
        db.close()
    if not brand_name:
        return abort(404)
    # FU75: honor an on-screen status/sub filter if the brand page passed one.
    status_filter = (request.args.get('status') or '').strip() or None
    sub_filter = (request.args.get('sub') or '').strip() or None

    def task(_task_id=None):
        bg = Database(DB_PATH)
        bg.connect(); bg.initialize()
        try:
            # Iterate every month the client has reports in, then
            # filter each month's rows to this brand. Reuses the
            # same per-month query so we get the same brand-
            # resolution chain — including the fallback to parent
            # post brand for unbranded comments.
            month_list = bg.get_report_months_for_client(cid)
            items = []
            for m in month_list:
                # Superset: reported comments + HQ roots tied to
                # reported posts. See note in
                # `portal_month_check_live` for why this is the
                # right scope.
                rows = bg.get_check_live_items_for_client_month(cid, m["month"])
                items.extend(_build_check_live_items(rows, brand_name, status_filter, sub_filter))
            return _check_live_batch(
                items, bg,
                log_prefix=f"PORTAL-CHECK-LIVE c={cid} brand={brand_name}",
                task_id=_task_id,
            )
        finally:
            try: bg.close()
            except Exception: pass

    tid = start_task('portal-check-live-brand', task, pass_task_id=True)
    return jsonify({"task_id": tid})


@app.route('/portal/brand/<int:bid>/revert-last-check-live', methods=['POST'])
@client_required
def portal_brand_revert_last_check_live(bid):
    """One-click undo of this brand's MOST RECENT status update
    (check-live run). Brand-scoped: it can only revert rows tagged
    with this brand, so a concurrent run on another brand is never
    touched. Dry-run by default — pass {confirm:true} to apply.

    Returns {run, report}; `report` has the same shape as
    revert_check_live_window (reverted[]/skipped[]/...)."""
    cid, _ = _acting_client_id()
    confirm = bool((request.get_json(silent=True) or {}).get("confirm"))
    db = get_db()
    try:
        # Authorization: client must own this brand.
        if bid not in set(db.client_brand_ids(cid)):
            return abort(404)
        brand_row = db.conn.execute(
            "SELECT name FROM brands WHERE id = ?", (bid,)
        ).fetchone()
        brand_name = brand_row["name"] if brand_row else None
        if not brand_name:
            return abort(404)

        # Most recent check-live run for this brand (last 7 days).
        runs = db.get_check_live_log_runs(hours=168, brand_name=brand_name)
        if not runs:
            return jsonify({
                "run": None, "report": None,
                "error": "no recent status update found for this brand"})
        run = runs[0]
        report = db.revert_check_live_window(
            since=run["started_at"], until=run["ended_at"],
            brand_name=brand_name, dry_run=not confirm)
        return jsonify({"run": run, "report": report})
    finally:
        db.close()


@app.route('/portal/check-live-all', methods=['POST'])
@client_required
def portal_check_live_all():
    """Run live-check across every reported comment for the client
    (all brands, all months). The dashboard's global 'Update status'
    button calls this."""
    cid, _ = _acting_client_id()
    # FU75: honor the dashboard's on-screen status/sub filter.
    status_filter = (request.args.get('status') or '').strip() or None
    sub_filter = (request.args.get('sub') or '').strip() or None

    def task(_task_id=None):
        bg = Database(DB_PATH)
        bg.connect(); bg.initialize()
        try:
            month_list = bg.get_report_months_for_client(cid)
            items = []
            for m in month_list:
                # Superset query — see `portal_month_check_live`.
                rows = bg.get_check_live_items_for_client_month(cid, m["month"])
                items.extend(_build_check_live_items(rows, None, status_filter, sub_filter))
            return _check_live_batch(
                items, bg,
                log_prefix=f"PORTAL-CHECK-LIVE-ALL c={cid} status={status_filter or '*'} sub={sub_filter or '*'}",
                task_id=_task_id,
            )
        finally:
            try: bg.close()
            except Exception: pass

    tid = start_task('portal-check-live-all', task, pass_task_id=True)
    return jsonify({"task_id": tid})


def _account_qs(is_admin, cid):
    """Build the ?as=... suffix used on every account-form action when
    the admin is viewing-as a client. Keeps the form posts on the
    correct client context."""
    return f"?as={cid}" if is_admin else ""


def _render_account(client, is_admin, error=None, success=None, section=None, status=200):
    """Single render path so every email/password endpoint can pass
    its own banner copy without duplicating the keyword set.
    `section` ('email' | 'password') tells the template which form's
    banner to highlight — handy when both forms live on the same page.
    """
    return render_template(
        'portal/account.html',
        client=client, is_admin_view=is_admin,
        error=error, success=success, section=section,
    ), status


@app.route('/portal/account', methods=['GET'])
@client_required
def portal_account():
    cid, is_admin = _acting_client_id()
    db = get_db()
    try:
        client = db.get_client(cid)
        resp, _ = _render_account(client, is_admin)
        return resp
    finally:
        db.close()


@app.route('/portal/account/password', methods=['POST'])
@client_required
def portal_change_password():
    cid, is_admin = _acting_client_id()
    current = request.form.get('current_password') or ''
    new = request.form.get('new_password') or ''
    confirm = request.form.get('confirm_password') or ''
    db = get_db()
    try:
        client = db.get_client(cid)
        # Admin in admin-view can change without knowing the current pw.
        if not is_admin:
            if not check_password_hash(client['password_hash'], current):
                resp, code = _render_account(client, is_admin,
                    error='Current password is incorrect.', section='password', status=401)
                return resp, code
        if not new or new != confirm or len(new) < 8:
            resp, code = _render_account(client, is_admin,
                error='New password must be at least 8 characters and match confirmation.',
                section='password', status=400)
            return resp, code
        db.update_client(cid, password_hash=generate_password_hash(new))
        client = db.get_client(cid)
        resp, _ = _render_account(client, is_admin,
            success='Password updated.', section='password')
        return resp
    finally:
        db.close()


# ----- Email management (add / remove / set-primary) -----------------------

@app.route('/portal/account/emails/add', methods=['POST'])
@client_required
def portal_account_email_add():
    cid, is_admin = _acting_client_id()
    email = (request.form.get('email') or '').strip()
    db = get_db()
    try:
        client = db.get_client(cid)
        ok, reason = db.add_client_email(cid, email)
        client = db.get_client(cid)
        if ok:
            resp, _ = _render_account(client, is_admin,
                success=f"Added {email}.", section='email')
            return resp
        copy = {
            'invalid':   "That doesn't look like a valid email address.",
            'taken':     "That email already belongs to another client account.",
            'duplicate': "That email is already on this account.",
        }.get(reason, 'Could not add email.')
        resp, code = _render_account(client, is_admin,
            error=copy, section='email', status=400)
        return resp, code
    finally:
        db.close()


@app.route('/portal/account/emails/remove', methods=['POST'])
@client_required
def portal_account_email_remove():
    cid, is_admin = _acting_client_id()
    email = (request.form.get('email') or '').strip()
    db = get_db()
    try:
        ok, reason = db.remove_client_email(cid, email)
        client = db.get_client(cid)
        if ok:
            resp, _ = _render_account(client, is_admin,
                success=f"Removed {email}.", section='email')
            return resp
        copy = {
            'not_found':  'That email is not on this account.',
            'last_email': "You can't remove the last email on the account — add a new one first.",
        }.get(reason, 'Could not remove email.')
        resp, code = _render_account(client, is_admin,
            error=copy, section='email', status=400)
        return resp, code
    finally:
        db.close()


@app.route('/portal/account/emails/primary', methods=['POST'])
@client_required
def portal_account_email_primary():
    cid, is_admin = _acting_client_id()
    email = (request.form.get('email') or '').strip()
    db = get_db()
    try:
        ok, reason = db.set_primary_email(cid, email)
        client = db.get_client(cid)
        if ok:
            resp, _ = _render_account(client, is_admin,
                success=f"{email} is now your primary contact.", section='email')
            return resp
        resp, code = _render_account(client, is_admin,
            error='That email is not on this account.', section='email', status=400)
        return resp, code
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5001))
    debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    print(f"\nStarting web dashboard at http://localhost:{port}")
    app.run(debug=debug, port=port)
