"""FastAPI application: owner dashboard, admin area, JSON API, Google OAuth, uploads.

Route groups
------------
Pages          ``/`` (owner dashboard), ``/admin`` (admin area) — static HTML, data loaded by JS.
Auth           ``/api/auth/*`` dashboard login (email + password of a user account, or the built-in
               admin password with an empty email), own password change; ``/api/admin/setup|login|logout``.
Owner API      ``/api/config``, ``/api/summary``, ``/api/documents*``, ``/api/companies``, ``/api/ask``,
               ``/api/sync*``, ``/api/upload*``, ``/api/version`` — any logged-in role.
Admin API      ``/api/admin/*`` — admin role only; ``/api/admin/users*`` manages the user accounts.
Google OAuth   ``/admin/sources/{id}/connect`` → Google → ``/admin/oauth/callback``.
Microsoft      same Connect route → Microsoft sign-in → ``/admin/oauth/ms-callback`` (microsoft.py).
Ops            ``/healthz``.

Security model (see docs/SECURITY.md)
-------------------------------------
* Every data endpoint requires a session cookie (``rl_session``: HttpOnly, SameSite=Lax, Secure on
  HTTPS). Tokens are HMAC-signed with role, user id, token version and expiry (settings.py); user
  sessions are re-checked against the ``users`` table on every request.
* State-changing requests must carry an Origin/Referer matching the request host (CSRF defence in
  depth on top of SameSite).
* Login endpoints are rate limited per client IP (10 attempts / 15 min).
* Security headers (CSP, nosniff, frame-ancestors, HSTS on HTTPS) on every response.
* Error responses hide exception details unless ``APP_DEBUG=1``.

Debugging tips
--------------
* 401 = not logged in (or cookie not sent: on an https PUBLIC_BASE_URL the cookie is Secure and
  will not be sent over plain http). 403 = logged in as a plain user on an admin endpoint, or Origin mismatch.
* ``/healthz`` reports database + scheduler state without authentication.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware

from . import analytics, ask, backup, cache, config, db, dedupe, demo, extract, gemini, home, jobs, jobtable, llm, logsetup, microsoft, nightly, notify, ollama, overheads, pdfreport, previews, repair, settings, sources, sync, templates, textract
from .sources import FileMeta, open_source
from .errors import ApiUnavailable

log = logging.getLogger(__name__)
timing_log = logging.getLogger("app.timing")
STATIC = Path(__file__).parent / "static"
SESSION_COOKIE = "rl_session"
MAX_UPLOAD_FILES = 20


@asynccontextmanager
def _relink_at_start() -> None:
    """Every document's link to its job is judged again by the rules of this build (a rule withdrawn takes its links
    away on deploy, not at the end of the next sync) and the job-sheet twins are paired again."""
    try:
        dedupe.refresh(); jobs.refresh()
        overheads.persist()  # the overheads' sub-groups by this build's rules, on deploy
    except Exception:  # pragma: no cover - defensive: start-up must not fail on a relink
        log.exception("relink at start-up failed")


_worker: dict[str, Any] = {"proc": None, "stop": False}


def _spawn_worker() -> None:
    env = {**os.environ, "WORKER_PARENT_PID": str(os.getpid())}
    _worker["proc"] = subprocess.Popen([sys.executable, "-m", "app.worker"], env=env, cwd=str(Path(__file__).resolve().parent.parent))
    log.info("worker process started (pid %s)", _worker["proc"].pid)


def _watch_worker() -> None:
    """Restart the worker when it dies; it picks a sync up where it was (rows left 'processing' go back to pending)."""
    while not _worker["stop"]:
        time.sleep(5)
        proc = _worker["proc"]
        if proc is not None and proc.poll() is not None and not _worker["stop"]:
            log.error("worker process exited with %s: restarting it", proc.returncode)
            try:
                _spawn_worker()
            except Exception:  # pragma: no cover - defensive
                log.exception("worker could not be restarted")


def _stop_worker() -> None:
    _worker["stop"] = True
    proc = _worker["proc"]
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:  # pragma: no cover
        proc.kill()


async def _lifespan(_app: FastAPI):
    logsetup.setup()
    db.init_db()
    warning = settings.apply_env_admin()  # ADMIN_PASSWORD / ADMIN_EMAIL from .env, if given
    if warning:
        log.error("%s", warning)
    elif settings.admin_from_env():
        log.info("admin password taken from ADMIN_PASSWORD (sign-in name: %s)", config.ADMIN_EMAIL or "<empty email>")
    if config.IS_PRODUCTION:
        if not settings.public()["secrets_encrypted"]:
            log.warning("APP_SECRET_KEY is not set: secrets are stored unencrypted. Set it before going live.")
    else:
        log.info("PUBLIC_BASE_URL not set: running in local mode (cookies not marked Secure).")
    if sync.worker_mode():  # the sync, the reading and the start-up repairs run in the worker process
        _spawn_worker()
        threading.Thread(target=_watch_worker, daemon=True, name="worker-watch").start()
    else:
        stuck = db.reset_stuck_processing()  # a restart mid-sync leaves rows 'processing'; they are simply read again
        if stuck:
            log.info("%d document(s) were left 'processing' by the last shutdown; back to pending", stuck)
        orphans = db.close_open_runs("Interrupted: the app was restarted while this run was going; the next sync carries on from where it was")
        if orphans:
            log.warning("%d sync run(s) were still 'running' from before the restart; marked interrupted", orphans)
        requeued = db.requeue_temporary_errors()  # files once failed on a busy reader (5xx, rate limit) are due another try
        if requeued:
            log.info("%d document(s) in error from a busy reader are back to pending and due a retry", requeued)
        repair.run_in_background()  # dates a stricter parser once rejected are recovered from the stored answers
        threading.Thread(target=_relink_at_start, daemon=True, name="relink").start()  # links re-judged by the current rules at start-up
    sync.start_scheduler()  # in worker mode: only the reader badge
    llm.refresh_in_background()  # populate the "document reader" status without delaying start-up
    backup.start_scheduler()
    yield
    _stop_worker()


app = FastAPI(title="Roofing Ledger", version="3.0", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)
db.init_db()


# ====================================================================== middleware: headers + CSRF


def _request_is_https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"


class TimingMiddleware(BaseHTTPMiddleware):
    """Logs every API request's total time, database time, statement count, slowest statement and CPU time
    (``app.timing`` logger: INFO over 300 ms, DEBUG below), and sets ``Server-Timing`` so a browser shows it."""

    async def dispatch(self, request: Request, call_next):
        if not request.url.path.startswith("/api/"):
            return await call_next(request)
        stats: dict[str, Any] = {"queries": 0, "db_seconds": 0.0}
        token = db.request_stats.set(stats)
        t0, c0 = time.perf_counter(), time.process_time()
        try:
            response = await call_next(request)
        finally:
            db.request_stats.reset(token)
        total, cpu = time.perf_counter() - t0, time.process_time() - c0
        line = (f"{request.method} {request.url.path}{'?' + request.url.query if request.url.query else ''} {response.status_code} "
                f"total={total * 1000:.0f}ms db={stats['db_seconds'] * 1000:.0f}ms queries={stats['queries']} cpu={cpu * 1000:.0f}ms"
                + (f" lock_waits={stats['lock_waits']}" if stats.get("lock_waits") else "")
                + (f" slowest={stats['slowest_seconds'] * 1000:.0f}ms [{stats['slowest_sql']}]" if stats.get("slowest_sql") else "")
                + (" sync_running" if sync.is_running() else ""))
        timing_log.log(logging.INFO if total >= 0.3 else logging.DEBUG, line)
        if request.method != "GET":
            try:
                db.flush_shared()  # a hand edit here reaches the worker's caches (its own revision follows the shared one)
            except Exception:  # pragma: no cover
                log.debug("shared revision not flushed", exc_info=True)
        response.headers["Server-Timing"] = f"total;dur={total * 1000:.0f}, db;dur={stats['db_seconds'] * 1000:.0f}, cpu;dur={cpu * 1000:.0f}, queries;dur={stats['queries']}"
        return response


class SecurityMiddleware(BaseHTTPMiddleware):
    """Adds security headers and rejects cross-site state-changing requests."""

    async def dispatch(self, request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin") or request.headers.get("referer")
            if not origin:  # a browser sends an Origin with every state-changing request (and, same-origin, a Referer); a request with neither is not the app's own page
                return JSONResponse({"detail": "cross-site request blocked: no Origin or Referer header"}, status_code=403)
            host = urlparse(origin).netloc.lower()
            allowed = {request.headers.get("host", "").lower()}
            if config.PUBLIC_BASE_URL:
                allowed.add(urlparse(config.PUBLIC_BASE_URL).netloc.lower())
            if host not in allowed:
                return JSONResponse({"detail": "cross-site request blocked"}, status_code=403)
        response = await call_next(request)
        h = response.headers
        h["X-Content-Type-Options"] = "nosniff"
        h["X-Frame-Options"] = "SAMEORIGIN"
        h["Referrer-Policy"] = "same-origin"
        h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        h["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "frame-src 'self'; frame-ancestors 'self'; form-action 'self'; base-uri 'self'; object-src 'none'; connect-src 'self'"
        )
        if _request_is_https(request):
            h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if request.url.path.startswith("/api/"):
            h["Cache-Control"] = "no-store"
        elif request.url.path.startswith("/static/") or request.url.path in ("/", "/admin"):
            # Always revalidate pages and assets: after an upgrade a browser must never run an old
            # app.js against a new admin.html (that combination throws and leaves a blank page).
            # Assets are also linked with ?v=<content hash>, so a changed file gets a new URL.
            h["Cache-Control"] = "no-cache"
        return response


app.add_middleware(SecurityMiddleware)
app.add_middleware(TimingMiddleware)


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    """Log the traceback, return a generic message (details only with APP_DEBUG=1)."""
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    detail = f"{type(exc).__name__}: {exc}" if config.DEBUG else "Internal error. Check the server log."
    return JSONResponse({"detail": detail}, status_code=500)


# ====================================================================== auth helpers

_attempts: dict[str, deque] = defaultdict(deque)
RATE_LIMIT, RATE_WINDOW = 10, 15 * 60
_failures: dict[str, deque] = defaultdict(deque)  # wrong passwords per account (an email, or the built-in admin)
LOCK_LIMIT, LOCK_WINDOW = 5, 15 * 60  # five wrong passwords in 15 minutes lock the account for the rest of the window


def _client_ip(request: Request) -> str:
    """The caller's address: Cloudflare's own header when the request came through Cloudflare (it cannot be set by
    the browser on that path), else what the server (or uvicorn's proxy headers) saw."""
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")


def _actor(request: Request) -> str:
    """Who is signed in, for the audit log: the account's email, the built-in admin's name, else "anonymous"."""
    ident = current_identity(request)
    return (ident.email or ident.name or "admin") if ident else "anonymous"


def _account_key(email: str | None) -> str:
    return (email or "").strip().lower() or "<admin>"


def _lock_left(key: str, now: float | None = None) -> int:
    """Seconds the account stays locked (0 when it is not): LOCK_LIMIT failures within LOCK_WINDOW."""
    now = now or time.time()
    q = _failures[key]
    while q and q[0] < now - LOCK_WINDOW:
        q.popleft()
    return int(q[0] + LOCK_WINDOW - now) + 1 if len(q) >= LOCK_LIMIT else 0


def _rate_limited(request: Request) -> bool:
    """True if this client IP has made too many login attempts in the window."""
    ip = _client_ip(request)
    now = time.time()
    q = _attempts[ip]
    while q and q[0] < now - RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        return True
    q.append(now)
    return False


def _cookie_secure(request: Request) -> bool:
    if config.COOKIE_SECURE in ("true", "1", "yes"):
        return True
    if config.COOKIE_SECURE in ("false", "0", "no"):
        return False
    return _request_is_https(request) or config.PUBLIC_BASE_URL.startswith("https://")


def _set_session(response: Response, request: Request, ident: settings.Identity) -> None:
    response.set_cookie(
        SESSION_COOKIE, settings.make_session_token(ident), httponly=True, samesite="lax",
        secure=_cookie_secure(request), max_age=settings.SESSION_TTL_SECONDS, path="/",
    )


def current_identity(request: Request) -> settings.Identity | None:
    """Who is signed in (None when the cookie is missing, expired, forged or the account was disabled)."""
    cached = getattr(request.state, "identity", None)
    if cached is None:
        cached = settings.resolve_session(request.cookies.get(SESSION_COOKIE))
        request.state.identity = cached
    return cached


def current_role(request: Request) -> str | None:
    ident = current_identity(request)
    return ident.role if ident else None


def require_login(request: Request) -> str:
    role = current_role(request)
    if role is None:
        raise HTTPException(401, "login required")
    return role


def require_admin(request: Request) -> str:
    role = current_role(request)
    if role is None:
        raise HTTPException(401, "admin login required")
    if role != "admin":
        raise HTTPException(403, "admin rights required")
    return role


def _require_api_key() -> None:
    """Documents can only be read when a model backend is usable (Ollama configured, or a Claude key saved)."""
    if not settings.llm_ready():
        name = config.PROVIDER_LABELS[settings.llm_provider()]
        raise HTTPException(400, f"The document reader ({name}) has no API key. Add one under Admin → Document reader, or choose Ollama there.")


def _base_url(request: Request) -> str:
    """Public origin for redirects: pinned by PUBLIC_BASE_URL in production, else derived from the request."""
    return config.PUBLIC_BASE_URL or str(request.base_url).rstrip("/")


# ====================================================================== pages & health


def _asset_version() -> str:
    """Short hash of the static JS/CSS; substituted into the pages' asset links as ``?v=…`` so browsers
    fetch fresh copies after every upgrade (and keep caching when nothing changed)."""
    digest = hashlib.sha256()
    for name in ("styles.css", "app.js", "admin.js", "home.css", "home.js"):
        digest.update((STATIC / name).read_bytes())
    return digest.hexdigest()[:12]


ASSET_VERSION = _asset_version()


def _page(name: str) -> HTMLResponse:
    html = (STATIC / name).read_text(encoding="utf-8").replace("{{v}}", ASSET_VERSION)
    return HTMLResponse(html)


@app.get("/")
def index():
    """The client view (Home): the business owner's page. The full ledger (the dashboard with every tab) is at /ledger."""
    return _page("home.html")


@app.get("/jobs")
@app.get("/job/{ref}")
@app.get("/client/{name}")
@app.get("/overheads")
@app.get("/inbox")
@app.get("/invoices")
@app.get("/search")
def home_views(ref: str | None = None, name: str | None = None):
    """The client view's pages, one script: the path says which (home.js)."""
    return _page("home.html")


@app.get("/ledger")
def ledger_page():
    return _page("index.html")


@app.get("/admin")
def admin_page():
    return _page("admin.html")


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    """Unauthenticated liveness/readiness probe (no sensitive data)."""
    try:
        with db.connect() as conn:
            conn.execute("SELECT 1").fetchone()
        db_ok = True
    except Exception:
        db_ok = False
    return {"ok": db_ok, "version": app.version, "sync_running": sync.status()["running"]}


# ====================================================================== dashboard login (everyone)


class Password(BaseModel):
    password: str = Field(min_length=1, max_length=200)


class Login(BaseModel):
    """Email + password of a user account or of the built-in admin (empty email only when no ADMIN_EMAIL is set)."""

    email: str = Field("", max_length=200)
    password: str = Field(min_length=1, max_length=200)


def _login(body: Login, request: Request) -> settings.Identity:
    """Shared by both login boxes: the per-address rate limit, the per-account lockout, a slow-down, the check, a
    uniform 401. Every outcome goes to the audit log."""
    key = _account_key(body.email)
    ip = _client_ip(request)
    if _rate_limited(request):
        db.audit("login_rate_limited", key, details="too many attempts from this address", ip=ip)
        raise HTTPException(429, "too many attempts, try again in 15 minutes")
    left = _lock_left(key)
    if left:
        db.audit("login_locked", key, details=f"locked for another {left} s", ip=ip)
        raise HTTPException(429, f"too many wrong passwords for this account: try again in {max(1, (left + 59) // 60)} minute{'s' if left > 60 else ''}")
    time.sleep(0.3)  # blunt brute-force damper on top of the rate limit
    ident = settings.authenticate(body.email, body.password)
    if ident is None:
        _failures[key].append(time.time())
        db.audit("login_failed", key, ip=ip)
        if _lock_left(key):
            db.audit("lockout", key, details=f"{LOCK_LIMIT} wrong passwords in {LOCK_WINDOW // 60} minutes", ip=ip)
        raise HTTPException(401, "wrong email or password")
    _failures.pop(key, None)
    db.audit("login", ident.email or ident.name or "admin", details=f"role {ident.role}", ip=ip)
    return ident


@app.get("/api/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    ident = current_identity(request)
    return {"role": ident.role if ident else None, "user": ident.public() if ident else None,
            "needs_setup": not settings.get("admin_password_hash"), "email_required": bool(config.ADMIN_EMAIL)}


@app.post("/api/auth/login")
def auth_login(body: Login, request: Request, response: Response) -> dict[str, Any]:
    """Dashboard login: any active account, or the built-in admin (see settings.authenticate)."""
    ident = _login(body, request)
    _set_session(response, request, ident)
    return {"ok": True, "role": ident.role, "user": ident.public()}


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response) -> dict[str, Any]:
    db.audit("logout", _actor(request), ip=_client_ip(request))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


class PasswordChange(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)


@app.post("/api/auth/password", dependencies=[Depends(require_login)])
def auth_change_own_password(body: PasswordChange, request: Request, response: Response) -> dict[str, Any]:
    """A signed-in user changes their own password; every other browser of theirs is logged out.

    The login dependency runs before body validation, so an anonymous caller gets 401, never a 422
    that describes the expected body."""
    ident = current_identity(request)
    if ident is None:  # pragma: no cover - require_login already answered 401
        raise HTTPException(401, "login required")
    if ident.is_builtin_admin:
        raise HTTPException(400, "the admin password is changed under Admin → Security")
    user = db.get_user(ident.uid, with_hash=True)
    if user is None or not settings.verify_password(body.current, user.get("password_hash")):
        raise HTTPException(400, "current password is wrong")
    if len(body.new) < settings.MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"new password must be at least {settings.MIN_PASSWORD_LENGTH} characters")
    db.update_user(ident.uid, password_hash=settings.hash_password(body.new))
    db.bump_user_token(ident.uid)  # logs out the other browsers...
    db.audit("password_changed", _actor(request), target=ident.email, ip=_client_ip(request))
    _set_session(response, request, settings.identity_for_user(db.get_user(ident.uid, with_hash=True)))  # ...but keeps this one
    return {"ok": True}


# ====================================================================== owner API


def _code_updated() -> str:
    """When the running code was last changed: the newest file under app/, as a date-time string. Shown in the
    dashboard header so a deployment can be told from an older one at a glance."""
    import os
    from datetime import datetime, timezone
    root = os.path.dirname(os.path.abspath(__file__))
    newest = 0.0
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if f.endswith((".py", ".js", ".html", ".css")):
                try:
                    newest = max(newest, os.path.getmtime(os.path.join(dirpath, f)))
                except OSError:
                    pass
    return datetime.fromtimestamp(newest, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if newest else ""


CODE_UPDATED = _code_updated()


@app.get("/api/config", dependencies=[Depends(require_login)])
def get_config(request: Request) -> dict[str, Any]:
    srcs = db.list_sources(include_secrets=True)
    for s in srcs:
        s["can_upload"] = s["connected"] and sources.can_upload(s)
        s.pop("token_json", None)
    return {
        "company": settings.get("company_name"), "currency": settings.get("base_currency"), "model": settings.get("extract_model"),
        "has_api_key": settings.has_api_key(), "has_google_client": settings.google_client_config() is not None,
        **settings.llm_public(), "llm_status": llm.status(),
        "sources": srcs, "counts": db.status_counts(), "demo_loaded": demo.count() > 0,
        "watch_interval_seconds": settings.get_int("watch_interval_seconds", 120),
        "auto_sync_minutes": settings.get_int("auto_sync_minutes", 0), "role": current_role(request), "version": db.ledger_version(),
        "full_dashboard": settings.get("full_dashboard") == "1", "code_updated": CODE_UPDATED, "read_from_year": settings.get_int("read_from_year", 0),
        "llm_fallback": settings.llm_fallback_provider(), "gemini_key_count": len(settings.gemini_keys()),
        "status_thresholds": home.thresholds(),
        "user": current_identity(request).public(),  # type: ignore[union-attr]  (require_login guarantees a session)
    }


def _cached(name: str, key: tuple, build: Any, role: str) -> Any:
    """A page's result from the server-side cache (app/cache.py): built once per ledger version and role."""
    return cache.get(name, key, build, role=role)


@app.get("/api/home")
def home_data(request: Request, date_from: str | None = Query(None, alias="from"), date_to: str | None = Query(None, alias="to"),
              role: str = Depends(require_login)) -> dict[str, Any]:
    """The client view's Home: the four tiles, the live jobs with their status, the inbox preview and the period's overheads."""
    return _cached("home", (date_from, date_to, date.today().year), lambda: home.home(db.cached_done_documents(), db.unread_documents(), date_from or None, date_to or None,
                                                                   user_name=settings.get("owner_first_name") or None), role)


def _home_job(ref: str, role: str) -> dict[str, Any] | None:
    return _cached("home_job", (ref,), lambda: home.job_page(db.cached_done_documents(), ref, unread=db.unread_documents()), role)


@app.get("/api/home/job")
def home_job(ref: str = Query(..., min_length=1, max_length=300), role: str = Depends(require_login)) -> dict[str, Any]:
    """One job for the client view, by C-number ("C270") or name: the figures, the bars, the sentence, where the money went, the invoices."""
    out = _home_job(ref, role)
    if out is None:
        raise HTTPException(404, "no such job")
    return out


@app.get("/api/home/job/report")
def home_job_report(ref: str = Query(..., min_length=1, max_length=300), role: str = Depends(require_login)) -> Response:
    """The one-page PDF job report."""
    out = _home_job(ref, role)
    if out is None:
        raise HTTPException(404, "no such job")
    data = pdfreport.job_report(out, company=settings.get("company_name") or None)
    safe = "".join(ch if ch.isalnum() or ch in "._- " else "_" for ch in f"{out.get('code') or ''} {out['name']} report".strip())[:100]
    return Response(content=data, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{safe}.pdf"'})


@app.get("/api/home/invoices")
def home_invoices(request: Request, date_from: str | None = Query(None, alias="from", max_length=10), date_to: str | None = Query(None, alias="to", max_length=10),
                  job: str | None = Query(None, max_length=300), supplier: str | None = Query(None, max_length=200), group: str | None = Query(None, max_length=60),
                  overheads: bool = False, unplaced: bool = False, waiting: bool = False, bucket: bool = False, everything: bool = False, on_jobs: bool = False,
                  explain: bool = False, role: str = Depends(require_login)) -> dict[str, Any]:
    """The invoices behind a figure of the client view, by the one query the figures themselves use (home.invoices):
    the rows, their count and their total, which is the figure. ``explain`` (admin only) adds the documents a plain
    read of the stored rows would list that this query leaves out or counts differently, with the rule behind each."""
    key = (date_from, date_to, job, supplier, group, overheads, unplaced, waiting, bucket, everything, on_jobs, explain and role == "admin")
    def build() -> dict[str, Any]:
        docs = db.cached_done_documents()
        out = home.invoices(docs, date_from or None, date_to or None, job=job or None, supplier=supplier or None, group=group or None, overheads_only=overheads,
                            unplaced=unplaced, waiting=waiting, bucket=bucket, everything=everything, on_jobs=on_jobs)
        if explain and role == "admin" and not (job or supplier or group or overheads):
            out["left_out"] = home.invoices_explain(docs, date_from or None, date_to or None)
        return out
    return _cached("home_invoices", key, build, role)


@app.get("/api/home/months")
def home_months(year: int = Query(..., ge=2000, le=2100), role: str = Depends(require_login)) -> dict[str, Any]:
    """Home's "Spent each month" for one year: each month's costs on jobs, overheads and not on a job yet, from the one
    query behind "Spent", so the months add up to the year's figure; the single invoices over a fifth of a month's
    spending; the years with any cost, for the selector."""
    return _cached("home_months", (year,), lambda: home.months(db.cached_done_documents(), year), role)


@app.get("/api/home/inbox")
def home_inbox(date_from: str | None = Query(None, alias="from", max_length=10), date_to: str | None = Query(None, alias="to", max_length=10),
               role: str = Depends(require_login)) -> dict[str, Any]:
    """The "needs your decision" inbox: every invoice waiting for a job, with the jobs it may belong to; the ones with
    no job reference at all in their own group ("Waiting for <the owner>"), no job suggested. Every item is returned
    (the page puts the ones before the period behind "Show older invoices"); ``count`` is the period's invoices on no
    job, the menu badge, the same two queries as the Home tile."""
    def build() -> dict[str, Any]:
        docs = db.cached_done_documents()
        items = home.inbox(docs)
        live, finished = home._cards(docs, None, date.today(), home.thresholds())
        waiting = [i for i in items if i["kind"] == "waiting"]  # no job reference: their own group, with a count and a total, counted nowhere until a person sets the job
        counts = home.not_on_job_counts(docs, date_from or None, date_to or None)
        return {"items": items, "count": counts["count"] + counts["bucket_count"], "not_on_job": counts, "period": {"from": date_from or None, "to": date_to or None},
                "older": sum(1 for i in items if not home.in_period(i.get("date"), date_from or None, date_to or None)),
                "jobs": home.picker_jobs(live, finished, date.today()),
                "waiting": {"count": len(waiting), "total": round(sum(i["amount"] or 0 for i in waiting), 2)}}
    return _cached("home_inbox", (date.today().isoformat(), date_from, date_to), build, role)


@app.get("/api/home/search", dependencies=[Depends(require_login)])
def home_search(q: str = Query("", max_length=120)) -> dict[str, Any]:
    return home.search(db.all_done_documents(), q)


class UnitMapAdd(BaseModel):
    code: str = Field(..., min_length=1, max_length=60)
    job: str = Field(..., min_length=1, max_length=200)  # the job's full name or C-number


@app.post("/api/home/unit-map", dependencies=[Depends(require_admin)])
def home_unit_map_add(body: UnitMapAdd) -> dict[str, Any]:
    """"Use this for all invoices with 'ORDER 14'": one code added to the unit → job map, the rest of the map kept."""
    current = templates.unit_map()
    units = dict(current.get("units") or {})
    key = jobs.ref_from(body.job)
    units[body.code.strip().upper()] = f"C{key}" if key else body.job.strip()
    templates.save_unit_map(current.get("client") or "", units)
    using = [t["id"] for t in templates.load()[0] if t.get("unit_map")]
    return {"units": units, "rescan": db.mark_scan_stale(current.get("client") or None, using)}


@app.get("/api/version", dependencies=[Depends(require_login)])
def version() -> dict[str, Any]:
    """Polled by the dashboard: when this changes, new documents have arrived. Carries the reader status for the header badge."""
    return {"version": db.ledger_version(), "sync_running": sync.status()["running"], "llm": llm.status()}


@app.get("/api/meta", dependencies=[Depends(require_login)])
def meta() -> dict[str, Any]:
    return {
        "doc_types": extract.DOC_TYPES, "directions": extract.DIRECTIONS, "payment_statuses": extract.PAYMENT_STATUSES,
        "expense_categories": extract.EXPENSE_CATEGORIES, "income_categories": extract.INCOME_CATEGORIES,
        "treatments": extract.TREATMENT_LABELS, "models": [{"id": m, "label": l} for m, l in extract.MODELS],
        "overhead_groups": list(overheads.GROUPS),
    }


@app.get("/api/summary")
def summary(date_from: str | None = Query(None, alias="from"), date_to: str | None = Query(None, alias="to"),
            vat: str = Query("excl", pattern="^(excl|incl)$"), role: str = Depends(require_login)) -> dict[str, Any]:
    return _cached("summary", (date_from, date_to, vat), lambda: analytics.compute(db.cached_done_documents(), date_from or None, date_to or None, vat=vat), role)


@app.get("/api/years")
def years_on_offer(role: str = Depends(require_login)) -> dict[str, Any]:
    return _cached("years", (), lambda: {"years": analytics.years(db.cached_done_documents())}, role)


@app.get("/api/year")
def year_page(year: int = Query(..., ge=2000, le=2100), vat: str = Query("excl", pattern="^(excl|incl)$"), role: str = Depends(require_login)) -> dict[str, Any]:
    """One year's "Turnover and WIH" sheet as a table, every column of it (see analytics.year_table)."""
    return _cached("year", (year, vat), lambda: analytics.year_table(db.cached_done_documents(), year, vat=vat), role)


@app.get("/api/clients")
def client_pages(name: str | None = Query(None, min_length=1, max_length=300), date_from: str | None = Query(None, alias="from"),
                 date_to: str | None = Query(None, alias="to"), vat: str = Query("excl", pattern="^(excl|incl)$"), role: str = Depends(require_login)) -> Any:
    """The client tree: every client with their projects (no name), or one client's page with its documents (name=)."""
    def build() -> Any:
        docs = db.cached_done_documents()
        if name is None:
            return analytics.clients(docs, date_from or None, date_to or None, vat=vat, unread=db.unread_documents())
        return analytics.client_detail(docs, name, date_from or None, date_to or None, vat=vat, unread=db.unread_documents())
    out = _cached("clients", (name, date_from, date_to, vat), build, role)
    if out is None:
        raise HTTPException(404, "no such client")
    return out


@app.get("/api/folders")
def folder_pages(name: str | None = Query(None, min_length=1, max_length=600), vat: str = Query("excl", pattern="^(excl|incl)$"), role: str = Depends(require_login)) -> Any:
    """Every source folder with how many of its files are read and on a project (no name), or one folder's files (name=)."""
    def build() -> Any:
        docs, unread = db.cached_done_documents(), db.unread_documents()
        if name is None:
            return analytics.folders(docs, unread)
        return analytics.folder_documents(docs, unread, name, vat=vat)
    out = _cached("folders", (name, vat), build, role)
    if out is None:
        raise HTTPException(404, "no such folder")
    return out


@app.get("/api/jobs")
def job_page(name: str = Query(..., min_length=1, max_length=300), date_from: str | None = Query(None, alias="from"),
             date_to: str | None = Query(None, alias="to"), vat: str = Query("excl", pattern="^(excl|incl)$"), role: str = Depends(require_login)) -> dict[str, Any]:
    """One job: the workbook's figures for it and, for the period, its revenue, costs and every document behind them."""
    out = _cached("jobs", (name, date_from, date_to, vat), lambda: analytics.job_detail(db.cached_done_documents(), name, date_from or None, date_to or None, vat=vat, unread=db.unread_documents()), role)
    if out is None:
        raise HTTPException(404, "no such job")
    return out


@app.get("/api/companies")
def companies(vat: str = Query("excl", pattern="^(excl|incl)$"), role: str = Depends(require_login)) -> list[dict[str, Any]]:
    return _cached("companies", (vat,), lambda: analytics.companies(db.cached_done_documents(), vat=vat), role)


@app.get("/api/documents", dependencies=[Depends(require_login)])
def documents(
    date_from: str | None = Query(None, alias="from"), date_to: str | None = Query(None, alias="to"),
    doc_type: str | None = None, treatment: str | None = None, status: str | None = None,
    payment_status: str | None = None, counterparty: str | None = None, project: str | None = None,
    source_ref: int | None = None, q: str | None = Query(None, max_length=200), limit: int = Query(2000, ge=1, le=10000),
    flag: str | None = Query(None, max_length=40, pattern=r"^[a-z_]+$"),
    overhead_group: str | None = Query(None, max_length=40),
) -> list[dict[str, Any]]:
    return db.list_documents({
        "date_from": date_from, "date_to": date_to, "doc_type": doc_type, "treatment": treatment, "status": status,
        "payment_status": payment_status, "counterparty": counterparty, "project": project, "source_ref": source_ref,
        "q": q, "limit": limit, "flag": flag, "overhead_group": overhead_group,
    })


@app.get("/api/documents/review", dependencies=[Depends(require_login)])
def documents_to_check(date_from: str | None = Query(None, alias="from"), date_to: str | None = Query(None, alias="to")) -> list[dict[str, Any]]:
    """Every document a rule marked for a look, the marks judged at view time included (the Documents tab's "To check")."""
    return analytics.review_list(db.all_done_documents(), date_from or None, date_to or None)


@app.get("/api/documents/{doc_id}", dependencies=[Depends(require_login)])
def document(doc_id: int) -> dict[str, Any]:
    row = db.get_document(doc_id)
    if row is None:
        raise HTTPException(404, "document not found")
    return row


@app.get("/api/documents/{doc_id}/text", dependencies=[Depends(require_login)])
def document_text(doc_id: int) -> dict[str, Any]:
    """The document's own text as the text pass reads it (the lines the split by job and the figure checks look at),
    so a "Split?" or a "Figure?" can be checked against what the app saw. "" for a scan with no text layer."""
    row = db.get_document(doc_id)
    if row is None:
        raise HTTPException(404, "document not found")
    src = db.get_source(row["source_ref"]) if row.get("source_ref") else None
    if src is None:
        raise HTTPException(404, "This document has no file behind it.")
    try:
        meta = FileMeta(source=row["source"], source_ref=row["source_ref"], source_id=row["source_id"], name=row["name"], mime=row["mime"],
                        folder=row["folder"], web_link=row["web_link"], size=row["size"], modified_at=row["modified_at"])
        text = extract.plain_text(meta, textract.fetch_part(open_source(src), meta))
    except Exception as exc:
        log.warning("text of document %s failed: %s", doc_id, exc)
        raise HTTPException(502, "Could not fetch the file from its source." + (f" ({exc})" if config.DEBUG else ""))
    return {"id": doc_id, "name": row["name"], "text": text, "split_note": row.get("split_note"), "site_split": row.get("site_split")}


@app.get("/api/documents/{doc_id}/preview", dependencies=[Depends(require_login)])
def document_preview(doc_id: int, embed: bool = False):
    """The actual file (PDF / image / text). ``embed=1`` wraps images in a page that fits the frame width."""
    row = db.get_document(doc_id)
    if row is None:
        raise HTTPException(404, "document not found")
    try:
        data, mime = previews.get(row)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except Exception as exc:
        log.warning("preview of document %s failed: %s", doc_id, exc)
        raise HTTPException(502, "Could not fetch the file from its source." + (f" ({exc})" if config.DEBUG else ""))
    if embed and mime.startswith("image/"):
        return HTMLResponse(
            '<!doctype html><html><head><meta name="viewport" content="width=device-width"></head>'
            '<body style="margin:0;padding:12px;background:#ecebe6;display:flex;justify-content:center;align-items:flex-start">'
            f'<img src="/api/documents/{doc_id}/preview" alt="" style="max-width:100%;height:auto;display:block;box-shadow:0 2px 14px rgba(0,0,0,.18)"></body></html>'
        )
    if mime in ("text/plain", "text/html"):
        mime = f"{mime}; charset=utf-8"
    safe = "".join(ch if ch.isalnum() or ch in "._- " else "_" for ch in (row["name"] or "document"))[:120]
    return Response(content=data, media_type=mime, headers={"Content-Disposition": f'inline; filename="{safe}"'})


class DocumentPatch(BaseModel):
    doc_type: str | None = Field(None, max_length=40)
    direction: str | None = Field(None, max_length=20)
    counterparty: str | None = Field(None, max_length=200)
    counterparty_role: str | None = Field(None, max_length=20)
    document_number: str | None = Field(None, max_length=100)
    issue_date: str | None = Field(None, max_length=10)
    due_date: str | None = Field(None, max_length=10)
    currency: str | None = Field(None, max_length=3)
    subtotal: float | None = None
    vat_amount: float | None = None
    total: float | None = None
    amount_paid: float | None = None
    payment_status: str | None = Field(None, max_length=20)
    category: str | None = Field(None, max_length=40)
    project: str | None = Field(None, max_length=200)
    summary: str | None = Field(None, max_length=1000)
    client: str | None = Field(None, max_length=200)  # the client when the job is not known: the client's "not yet on a job" bucket
    duplicate_of: int | None = None  # by hand: the id of the document this one doubles (counted once); null: its own invoice, whatever the rule says
    overhead_group: str | None = Field(None, max_length=40)  # an overhead's sub-group, set by hand: kept whatever the rules say later
    not_trading: bool | None = None  # by hand: not a trading cost (a property bought at auction, a personal item), counted in no total; false: counts again


class BulkPatch(BaseModel):
    ids: list[int] = Field(..., min_length=1, max_length=2000)
    client: str | None = Field(None, max_length=200)
    project: str | None = Field(None, max_length=200)


class ToBucket(BaseModel):
    project: str = Field(..., min_length=1, max_length=200)  # the job the invoices sit on now
    suppliers: str = Field(..., min_length=1, max_length=500)  # a pattern the supplier's name must match (case-insensitive regular expression, "|" for several)
    client: str | None = Field(None, max_length=200)  # the client whose bucket takes them; the job's client when left out
    dry_run: bool = True


def _patch_one(row: dict[str, Any], changes: dict[str, Any]) -> None:
    derived = extract.derive({**row, **changes})
    db.update_document(row["id"], changes, {k: derived[k] for k in ("treatment", "sign", "net_amount")})


@app.patch("/api/documents/bulk", dependencies=[Depends(require_login)])
def patch_documents(patch: BulkPatch, request: Request) -> dict[str, Any]:
    """Several read documents moved at once: onto a job (``project``), into a client's bucket (``client`` with
    ``project`` null), or out of a job (``project`` null). Each is stored with overridden=1, as a single edit is."""
    changes = patch.model_dump(exclude_unset=True)
    ids = changes.pop("ids")
    if not changes:
        raise HTTPException(400, "nothing to change: give client and/or project")
    done = 0
    for doc_id in ids:
        row = db.get_document(doc_id)
        if row is None or row["status"] != "done":
            continue
        _patch_one(row, changes)
        done += 1
    dedupe.refresh(); jobs.refresh()
    db.audit("documents_linked", _actor(request), target=",".join(str(i) for i in ids[:50]), details=json.dumps({"changed": done, **changes}), ip=_client_ip(request))
    return {"changed": done}


@app.post("/api/documents/to-bucket", dependencies=[Depends(require_admin)])
def move_to_bucket(req: ToBucket, request: Request) -> dict[str, Any]:
    """The invoices parked on a catch-all job by hand, moved into their client's "not yet on a job" bucket: those on
    ``project`` whose supplier matches ``suppliers``. ``dry_run`` (the default) only lists them. Other hand-edited links
    are not touched; the moved rows stay hand-edited."""
    try:
        rx = re.compile(req.suppliers, re.I)
    except re.error as exc:
        raise HTTPException(400, f"suppliers is not a valid pattern: {exc}") from exc
    rows = [r for r in db.list_documents({"project": req.project, "status": "done", "limit": 10000}) if rx.search(r.get("counterparty") or "")]
    client = req.client or jobs.client_of_job(req.project, db.all_done_documents())
    if not client:
        raise HTTPException(400, "the job names no client: give client")
    if not req.dry_run:
        for r in rows:
            _patch_one(r, {"client": client, "project": None})
        dedupe.refresh(); jobs.refresh()
        db.audit("documents_linked", _actor(request), target=",".join(str(r["id"]) for r in rows[:50]), details=json.dumps({"to_bucket": client, "from": req.project, "moved": len(rows)}), ip=_client_ip(request))
    return {"client": client, "moved" if not req.dry_run else "would_move": len(rows), "net": round(sum(float(r.get("net_amount") or 0) for r in rows), 2),
            "documents": [{"id": r["id"], "name": r["name"], "counterparty": r.get("counterparty"), "net_amount": r.get("net_amount")} for r in rows]}


@app.patch("/api/documents/{doc_id}", dependencies=[Depends(require_login)])
def patch_document(doc_id: int, patch: DocumentPatch, request: Request) -> dict[str, Any]:
    """Hand correction of a read document, or the figures of a skipped / failed file entered by hand
    (handwritten receipt, unreadable scan). Stored with overridden=1 so syncs never overwrite it."""
    row = db.get_document(doc_id)
    if row is None:
        raise HTTPException(404, "document not found")
    changes = patch.model_dump(exclude_unset=True)
    group_change = "overhead_group" in changes and changes.pop("overhead_group") != row.get("overhead_group")
    if group_change:
        group = patch.overhead_group
        if group is not None and not overheads.valid(group):
            raise HTTPException(400, "unknown overhead group")
        db.set_overhead_group(doc_id, group, "hand")  # the group alone: not a hand edit of the figures, the row stays the reader's
    if not changes:
        return db.get_document(doc_id) or {}
    if row["status"] != "done":  # entering by hand: the type decides how the figures are counted, so it is required
        if not changes.get("doc_type"):
            raise HTTPException(400, "choose the document type (what this file is) before saving")
        if not changes.get("direction"):
            changes["direction"] = extract.default_direction(changes["doc_type"])
        if not changes.get("currency"):
            changes["currency"] = "EUR"
        if not changes.get("payment_status"):
            changes["payment_status"] = "unknown"
    if "doc_type" in changes and changes["doc_type"] not in extract.DOC_TYPES:
        raise HTTPException(400, "unknown document type")
    if "direction" in changes and changes["direction"] not in extract.DIRECTIONS:
        raise HTTPException(400, "unknown direction")
    if "payment_status" in changes and changes["payment_status"] not in extract.PAYMENT_STATUSES:
        raise HTTPException(400, "unknown payment status")
    derived = extract.derive({**row, **changes})
    if row["status"] != "done":  # hand entry: keep the worked-out net / total so the row is complete
        for k in ("subtotal", "total"):
            if changes.get(k) is None and derived.get(k) is not None:
                changes[k] = derived[k]
    db.update_document(doc_id, changes, {k: derived[k] for k in ("treatment", "sign", "net_amount")})
    after = db.get_document(doc_id) or {}
    if after.get("category") == "overhead" and after.get("overhead_group_by") != "hand":  # made an overhead by hand: its group by the rules, now, not at the end of the next sync
        was = row.get("category") if row.get("category") != "overhead" else None
        group, _why = overheads.group_for(after.get("counterparty"), overheads.reader_category(after.get("raw")) or was, overheads.words(), after.get("name"), after.get("summary"))
        db.set_overhead_group(doc_id, group, "rules")
    dedupe.refresh(); jobs.refresh()  # a corrected amount or date may make or break a match with a job-sheet invoice
    moved = {k: changes[k] for k in ("project", "client", "category") if k in changes and changes[k] != row.get(k)}
    if moved:  # a hand link of an invoice to a job (or into a client's bucket, or filed as an overhead)
        db.audit("document_linked", _actor(request), target=str(doc_id), details=json.dumps({"from": {k: row.get(k) for k in moved}, "to": moved}), ip=_client_ip(request))
    return db.get_document(doc_id) or {}


@app.post("/api/documents/{doc_id}/reprocess", dependencies=[Depends(require_login)])
def reprocess_document(doc_id: int, provider: str | None = Query(None, max_length=10)) -> dict[str, Any]:
    """Re-read one document; ``provider`` picks a specific reader for this file (e.g. Gemini for a photo Ollama skipped)."""
    if provider:
        provider = provider.strip().lower()
        if provider not in config.PROVIDERS:
            raise HTTPException(400, f"reader must be one of {', '.join(config.PROVIDERS)}")
        if not settings.provider_ready(provider):
            raise HTTPException(400, f"{config.PROVIDER_LABELS[provider]} has no API key saved (Admin → Document reader)")
    else:
        _require_api_key()
    try:
        doc = sync.reprocess(doc_id, provider)
    except KeyError:
        raise HTTPException(404, "document not found")
    except ValueError as exc:  # unreadable for this reader (photo to a text-only model, unsupported type): tell the user why
        raise HTTPException(400, str(exc)[:300])
    except Exception as exc:
        log.warning("reprocess of %s failed: %s", doc_id, exc)
        raise HTTPException(500, f"Could not re-read the document." + (f" ({exc})" if config.DEBUG else ""))
    if doc.get("status") == "skipped":  # the reader could not take this file; the row keeps the reason
        raise HTTPException(400, (doc.get("error") or "the reader skipped this file")[:300])
    if doc.get("status") == "error":
        raise HTTPException(502, f"The reader could not read this file: {doc.get('error') or 'unknown error'}"[:300])
    return doc


@app.post("/api/sync", dependencies=[Depends(require_login)])
def start_sync(force: bool = False) -> dict[str, Any]:
    _require_api_key()
    return {"started": sync.start(force=force, trigger="manual"), "status": sync.status()}


@app.get("/api/sync/status", dependencies=[Depends(require_login)])
def sync_status() -> dict[str, Any]:
    return sync.status()


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    date_from: str | None = Field(None, max_length=10)
    date_to: str | None = Field(None, max_length=10)


@app.post("/api/ask", dependencies=[Depends(require_login)])
def ask_question(q: Question) -> dict[str, Any]:
    _require_api_key()
    docs = db.all_done_documents()
    summ = analytics.compute(docs, q.date_from or None, q.date_to or None)
    in_period = [d for d in docs if analytics._eff_date(d) and (not q.date_from or analytics._eff_date(d) >= q.date_from)
                 and (not q.date_to or analytics._eff_date(d) <= q.date_to)]
    provider = settings.llm_provider()
    busy = provider == "ollama" and sync.status().get("running")
    started = time.monotonic()
    try:
        text = ask.answer(q.question.strip(), summ, in_period)
    except ollama.TooSlow as exc:  # the Ollama PC is alive but did not answer in time (busy with a sync, small GPU)
        raise HTTPException(504, str(exc) + (" A sync is running at the same time: the Ollama PC was reading documents while it thought; "
                                              "try again when the sync is idle." if busy else ""))
    except ApiUnavailable as exc:  # unreachable / no key / no credit: say which, the generic message hid it
        raise HTTPException(503, str(exc)[:400])
    except Exception as exc:
        log.warning("ask failed: %s", exc)
        raise HTTPException(500, "The question could not be answered." + (f" ({exc})" if config.DEBUG else ""))
    out: dict[str, Any] = {"answer": text, "seconds": round(time.monotonic() - started, 1), "reader": provider,
                           "model": settings.provider_model(provider), "documents": len(in_period)}
    if busy:
        out["note"] = "A sync was running while this was answered: the Ollama PC reads documents and answers questions one at a time, so answers take longer until it finishes."
    return out


# ---------------------------------------------------------------------- uploads (app -> Drive / folder)


@app.get("/api/upload/targets", dependencies=[Depends(require_login)])
def upload_targets() -> list[dict[str, Any]]:
    """Sources that can receive uploads right now."""
    out = []
    for s in db.list_sources(include_secrets=True):
        if not s["enabled"] or not s["connected"]:
            continue
        if s["kind"] == "m365":
            folder = microsoft.location_of(s).get("label") or "OneDrive / Ledger Uploads"
        else:
            folder = s.get("drive_folder_id") or s.get("local_folder") or "Ledger Uploads"
        out.append({"id": s["id"], "name": s["name"], "kind": s["kind"], "can_upload": sources.can_upload(s), "folder": folder,
                    "reason": None if sources.can_upload(s) else sources.upload_block_reason(s)})
    return out


@app.post("/api/upload", dependencies=[Depends(require_login)])
async def upload(source_id: int = Form(...), files: list[UploadFile] = File(...)) -> dict[str, Any]:
    """Upload invoices/receipts: they are stored in the chosen Drive or folder and read immediately."""
    src = db.get_source(source_id)
    if src is None or not src["enabled"]:
        raise HTTPException(404, "source not found or disabled")
    if not (src["kind"] == "local" or src.get("token_json")):
        raise HTTPException(400, "this source is not connected")
    if not sources.can_upload(src):
        raise HTTPException(400, sources.upload_block_reason(src))
    if len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(400, f"upload at most {MAX_UPLOAD_FILES} files at a time")
    max_bytes = settings.get_float("max_file_mb", 25) * 1024 * 1024
    payload: list[tuple[str, bytes, str]] = []
    rejected: list[dict[str, Any]] = []
    for f in files:
        name = Path(f.filename or "upload").name
        mime = f.content_type if f.content_type in sources.UPLOADABLE_MIMES else sources.guess_mime(name)
        if mime not in sources.UPLOADABLE_MIMES:
            rejected.append({"name": name, "ok": False, "error": "unsupported file type"})
            continue
        data = await f.read()
        if len(data) > max_bytes:
            rejected.append({"name": name, "ok": False, "error": f"larger than {settings.get('max_file_mb')} MB"})
            continue
        if not data:
            rejected.append({"name": name, "ok": False, "error": "empty file"})
            continue
        payload.append((name, data, mime))
    results = sync.process_uploaded(src, payload) if payload else []
    return {"results": results + rejected, "version": db.ledger_version()}


# ====================================================================== admin: auth


@app.get("/api/admin/me")
def admin_me(request: Request) -> dict[str, Any]:
    ident = current_identity(request)
    return {"authenticated": bool(ident and ident.role == "admin"), "role": ident.role if ident else None,
            "user": ident.public() if ident else None, "needs_setup": not settings.get("admin_password_hash"),
            "email_required": bool(config.ADMIN_EMAIL)}


@app.post("/api/admin/setup")
def admin_setup(body: Password, request: Request, response: Response) -> dict[str, Any]:
    """First run only: create the admin password."""
    if settings.get("admin_password_hash"):
        raise HTTPException(400, "an admin password is already set")
    if len(body.password) < settings.MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"password must be at least {settings.MIN_PASSWORD_LENGTH} characters")
    settings.set_password(body.password, "admin")
    _set_session(response, request, settings.Identity.builtin_admin())
    db.audit("admin_setup", "admin", details="the admin password was created", ip=_client_ip(request))
    return {"ok": True}


@app.post("/api/admin/login")
def admin_login(body: Login, request: Request, response: Response) -> dict[str, Any]:
    """Admin login: the admin password (empty email) or a user account with the admin role."""
    ident = _login(body, request)
    if ident.role != "admin":
        raise HTTPException(403, "this account can use the dashboard but not the admin area")
    _set_session(response, request, ident)
    return {"ok": True, "user": ident.public()}


@app.post("/api/admin/logout")
def admin_logout(request: Request, response: Response) -> dict[str, Any]:
    db.audit("logout", _actor(request), ip=_client_ip(request))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.post("/api/admin/password", dependencies=[Depends(require_admin)])
def admin_change_password(body: PasswordChange, request: Request, response: Response) -> dict[str, Any]:
    """Change the built-in admin password. Rotating the signing secret logs every browser out."""
    if settings.admin_from_env():
        raise HTTPException(400, "the admin password is set by ADMIN_PASSWORD in the server environment; change it there and restart")
    if not settings.check_password(body.current, "admin"):
        raise HTTPException(400, "current password is wrong")
    if len(body.new) < settings.MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"new password must be at least {settings.MIN_PASSWORD_LENGTH} characters")
    settings.set_password(body.new, "admin")
    settings.rotate_session_secret()  # log every other browser out
    _set_session(response, request, current_identity(request))  # type: ignore[arg-type]
    db.audit("admin_password_changed", _actor(request), details="every other browser signed out", ip=_client_ip(request))
    return {"ok": True}


# ====================================================================== admin: user accounts

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class UserCreate(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    name: str = Field("", max_length=100)
    role: str = Field("user", max_length=10)
    password: str = Field(min_length=1, max_length=200)


class UserPatch(BaseModel):
    name: str | None = Field(None, max_length=100)
    role: str | None = Field(None, max_length=10)
    active: bool | None = None


def _check_user_fields(email: str | None = None, role: str | None = None, password: str | None = None) -> None:
    if email is not None and not _EMAIL_RE.match(email.strip()):
        raise HTTPException(400, "enter a valid email address")
    if role is not None and role not in db.USER_ROLES:
        raise HTTPException(400, "role must be 'user' or 'admin'")
    if password is not None and len(password) < settings.MIN_PASSWORD_LENGTH:
        raise HTTPException(400, f"password must be at least {settings.MIN_PASSWORD_LENGTH} characters")


def _get_user_or_404(user_id: int) -> dict[str, Any]:
    user = db.get_user(user_id)
    if user is None:
        raise HTTPException(404, "user not found")
    return user


@app.get("/api/admin/users", dependencies=[Depends(require_admin)])
def admin_list_users() -> dict[str, Any]:
    return {"users": db.list_users()}


@app.post("/api/admin/users", dependencies=[Depends(require_admin)])
def admin_create_user(body: UserCreate, request: Request) -> dict[str, Any]:
    """Create an account. The admin tells the person their email and the initial password; they can
    change the password themselves from the dashboard afterwards."""
    _check_user_fields(email=body.email, role=body.role, password=body.password)
    try:
        uid = db.create_user(body.email, body.name or body.email.split("@")[0], body.role, settings.hash_password(body.password))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    log.info("user account created: %s (%s)", body.email.strip().lower(), body.role)
    db.audit("user_created", _actor(request), target=body.email.strip().lower(), details=f"role {body.role}", ip=_client_ip(request))
    return {"ok": True, "user": db.get_user(uid)}


@app.patch("/api/admin/users/{user_id}", dependencies=[Depends(require_admin)])
def admin_update_user(user_id: int, body: UserPatch, request: Request) -> dict[str, Any]:
    """Rename, change role, enable/disable. An admin cannot lock themselves out."""
    _get_user_or_404(user_id)
    _check_user_fields(role=body.role)
    me = current_identity(request)
    fields: dict[str, Any] = {}
    if body.name is not None:
        fields["name"] = body.name.strip()
    if body.role is not None:
        fields["role"] = body.role
    if body.active is not None:
        fields["active"] = body.active
    if me and me.uid == user_id and (fields.get("role") == "user" or fields.get("active") is False):
        raise HTTPException(400, "you cannot remove your own admin access; ask another admin")
    db.update_user(user_id, **fields)
    if fields.get("active") is False or fields.get("role"):
        db.bump_user_token(user_id)  # take effect in every browser immediately
    after = db.get_user(user_id)
    db.audit("user_updated", _actor(request), target=(after or {}).get("email") or str(user_id), details=json.dumps(fields), ip=_client_ip(request))
    return {"ok": True, "user": after}


@app.post("/api/admin/users/{user_id}/password", dependencies=[Depends(require_admin)])
def admin_reset_user_password(user_id: int, body: Password, request: Request) -> dict[str, Any]:
    """Set a new password for someone who forgot theirs; logs them out everywhere."""
    user = _get_user_or_404(user_id)
    _check_user_fields(password=body.password)
    db.update_user(user_id, password_hash=settings.hash_password(body.password))
    db.bump_user_token(user_id)
    db.audit("user_password_reset", _actor(request), target=(user or {}).get("email") or str(user_id), ip=_client_ip(request))
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}", dependencies=[Depends(require_admin)])
def admin_delete_user(user_id: int, request: Request) -> dict[str, Any]:
    _get_user_or_404(user_id)
    me = current_identity(request)
    if me and me.uid == user_id:
        raise HTTPException(400, "you cannot delete the account you are signed in with")
    gone = db.get_user(user_id)
    db.delete_user(user_id)
    db.audit("user_deleted", _actor(request), target=(gone or {}).get("email") or str(user_id), ip=_client_ip(request))
    return {"ok": True}


# ====================================================================== admin: overview & settings


@app.get("/api/admin/overview", dependencies=[Depends(require_admin)])
def admin_overview() -> dict[str, Any]:
    srcs = db.list_sources(include_secrets=True)
    for s in srcs:
        s["can_upload"] = s["connected"] and sources.can_upload(s)
        s.pop("token_json", None)
    pub = settings.public()
    pub["watch_interval_seconds"] = settings.get_int("watch_interval_seconds", 120)
    return {"settings": pub, "sources": srcs, "sync": sync.status(), "counts": db.status_counts(),
            "demo_loaded": demo.count() > 0, "models": [{"id": m, "label": l} for m, l in extract.MODELS],
            "gemini_models": [{"id": m, "label": l} for m, l in gemini.SUGGESTED_MODELS],
            "production": config.IS_PRODUCTION, "users": db.list_users(), "previews": previews.stats(), "alerts": notify.status()}


@app.post("/api/admin/previews/clear", dependencies=[Depends(require_admin)])
def admin_clear_previews() -> dict[str, Any]:
    """Delete every stored copy of a document file (they are re-fetched from the source when viewed)."""
    return {"ok": True, "removed": previews.clear(), "previews": previews.stats()}


@app.post("/api/admin/repair-dates", dependencies=[Depends(require_admin)])
def admin_repair_dates() -> dict[str, Any]:
    """Fill missing issue / due dates from the stored model answers (no model call, nothing re-read)."""
    return {"ok": True, **repair.repair_dates()}


class SettingsPatch(BaseModel):
    company_name: str | None = Field(None, max_length=200)
    owner_first_name: str | None = Field(None, max_length=60)
    company_address: str | None = Field(None, max_length=500)
    company_vat: str | None = Field(None, max_length=40)
    base_currency: str | None = Field(None, max_length=3)
    country: str | None = Field(None, max_length=60)
    extract_model: str | None = Field(None, max_length=60)
    extract_effort: str | None = Field(None, max_length=10)
    ask_model: str | None = Field(None, max_length=60)
    concurrency: int | None = Field(None, ge=1, le=10)
    max_file_mb: float | None = Field(None, ge=1, le=100)
    skip_folder_words: str | None = Field(None, max_length=300)  # files in a folder whose path carries one of these words are left unread
    auto_sync_minutes: int | None = Field(None, ge=0, le=10080)
    watch_interval_seconds: int | None = Field(None, ge=0, le=86400)
    anthropic_api_key: str | None = Field(None, max_length=300)
    gemini_api_key: str | None = Field(None, max_length=300)
    gemini_api_keys_extra: str | None = Field(None, max_length=6000)  # more keys, one per line: the next takes over when one runs out of quota
    gemini_model: str | None = Field(None, max_length=80)
    cache_previews: bool | None = None  # keep viewable copies of files on the server (default off)
    full_dashboard: bool | None = None  # off (default): the project tracker only — Jobs, Costs, Overview, Documents
    read_from_year: int | None = Field(None, ge=0, le=2100)  # 0 = every file; else files from earlier years are left unread
    smtp_host: str | None = Field(None, max_length=200)
    smtp_port: int | None = Field(None, ge=1, le=65535)
    smtp_security: str | None = Field(None, max_length=10)  # starttls | ssl | none
    smtp_user: str | None = Field(None, max_length=200)
    smtp_password: str | None = Field(None, max_length=300)
    smtp_from: str | None = Field(None, max_length=200)
    alert_to: str | None = Field(None, max_length=500)  # comma-separated
    alerts_enabled: bool | None = None
    backup_dir: str | None = Field(None, max_length=500)  # folder for backups ("" = <DATA_DIR>/backups)
    status_gap_amber: int | None = Field(None, ge=0, le=100)  # the client view's traffic light: budget spent % minus work done %, in points
    status_gap_red: int | None = Field(None, ge=0, le=100)
    status_margin_amber: int | None = Field(None, ge=-100, le=100)  # forecast margin below this: amber
    status_margin_red: int | None = Field(None, ge=-100, le=100)  # below this: red
    status_name_only: int | None = Field(None, ge=0, le=100)  # above this share of a job's cost on the job by a site's name alone: "Check costs"
    finished_short_eur: int | None = Field(None, ge=0, le=1000000)  # short of the contract by less than this: billed out ("Finished", off the check list)
    backup_every_hours: int | None = Field(None, ge=0, le=720)  # no longer used
    backup_keep: int | None = Field(None, ge=1, le=100)  # the full folders the buttons make
    backup_db_time: str | None = Field(None, pattern=r"^\d{2}:\d{2}$")  # the nightly database copy, local time
    backup_files_time: str | None = Field(None, pattern=r"^\d{2}:\d{2}$")  # the nightly files run
    backup_keep_days: int | None = Field(None, ge=1, le=365)  # daily backups kept
    backup_keep_monthly: int | None = Field(None, ge=1, le=36)  # full files backups kept
    backup_min_free_gb: int | None = Field(None, ge=0, le=10000)  # a run never leaves less free
    llm_provider: str | None = Field(None, max_length=10)  # ollama | claude | gemini (default from .env)
    llm_fallback: str | bool | None = None  # second reader: "" | claude | gemini | ollama (True = claude); validated below


class UnitMap(BaseModel):
    client: str = Field("", max_length=200)
    units: dict[str, str] = Field(default_factory=dict)  # {"ORDER 14": "C261", "6914 SYD": "C250"}


@app.get("/api/admin/templates", dependencies=[Depends(require_admin)])
def admin_templates() -> dict[str, Any]:
    """The supplier templates loaded from templates/suppliers.yaml (and the errors in it), how many documents each
    read, and the unit → job map."""
    loaded, errors = templates.load()
    counts = db.template_counts()
    return {"path": str(templates.PATH), "errors": errors,
            "templates": [{"id": t["id"], "supplier": t.get("supplier"), "documents": counts.get(t["id"], 0), "unit_map": bool(t.get("unit_map")),
                           "rules": [k for k in ("job_ref", "amounts", "credit", "category", "overhead", "own_invoice", "purchase_order_if", "needs_review_if") if t.get(k)]} for t in loaded],
            "unit_map": templates.unit_map(), "place_map": jobs.place_map(), "alias_map": jobs.alias_map(), "client_names": jobs.client_names()}


class PlaceMap(BaseModel):
    places: dict[str, str] = Field(default_factory=dict)  # {"C260": "Navan"}


@app.put("/api/admin/place-words", dependencies=[Depends(require_admin)])
def admin_place_map(body: PlaceMap) -> dict[str, Any]:
    """Extra place words per job (a town a job's site is in that the sheet does not mention): a word of one job's
    name that is another job's place names neither on its own. Saving sends every money document through the text
    pass again at the next sync; a hand-edited row is left."""
    places = jobs.save_place_map(body.places)
    return {"places": places, "rescan": db.mark_all_scan_stale()}


class AliasMap(BaseModel):
    aliases: dict[str, str] = Field(default_factory=dict)  # {"C321": "St Fintas Lodge; Fintas Lodge"}


@app.put("/api/admin/site-aliases", dependencies=[Depends(require_admin)])
def admin_alias_map(body: AliasMap) -> dict[str, Any]:
    """Approved aliases per job: other spellings of the site, each a whole phrase (apart by semicolons) that names
    the job when every word of it is on a line. Documents read from now on use them; the stored splits are judged
    by the split review (nothing changes until it is applied)."""
    return {"aliases": jobs.save_alias_map(body.aliases)}


@app.get("/api/admin/split-review", dependencies=[Depends(require_admin)])
def admin_split_review() -> dict[str, Any]:
    """Every stored split the rules now would make differently, with the job costs before and after. Read-only."""
    return sync.split_review()


@app.post("/api/admin/split-review/apply", dependencies=[Depends(require_admin)])
def admin_split_apply(request: Request) -> dict[str, Any]:
    """Write the splits the review lists, as approved by a person. Hand-edited documents are never touched."""
    out = sync.split_apply()
    db.audit("splits_applied", _actor(request), details=json.dumps(out), ip=_client_ip(request))
    return out


class ClientNames(BaseModel):
    names: dict[str, str] = Field(default_factory=dict)  # {"Alphaserv Ltd": "Alphaserve"}


class JobState(BaseModel):
    ref: str = Field(..., min_length=1, max_length=300)  # the C-number ("C270") or the job's full name
    state: str = Field(..., pattern="^(automatic|live|finished)$")


@app.put("/api/admin/job-state", dependencies=[Depends(require_admin)])
def admin_job_state(body: JobState, request: Request) -> dict[str, Any]:
    """A job's state set by hand: Live, Finished, or Automatic (the rule decides). A hand-set state always wins, is kept
    in the settings so every sync keeps it, and is written to the audit log with who set it and when."""
    try:
        states = home.set_job_state(body.ref, body.state)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.audit("job_state", _actor(request), target=body.ref, details=body.state, ip=_client_ip(request))
    return {"ref": body.ref, "state": body.state, "states": states}


@app.put("/api/admin/client-names", dependencies=[Depends(require_admin)])
def admin_client_names(body: ClientNames) -> dict[str, Any]:
    """The display name per client (Home, Jobs, the ledger): the stored map replaced by the form's lines, any
    spelling of the client on the left, the name to show on the right. Names only: no figure changes."""
    return {"names": jobs.save_client_names(body.names)}


@app.put("/api/admin/unit-map", dependencies=[Depends(require_admin)])
def admin_unit_map(body: UnitMap) -> dict[str, Any]:
    """The unit / order code → job map (a client's unit bills name the unit, not the job). Saving it sends the
    client's documents, and those read with a template that uses the map, through the text pass again at the next
    sync; a hand-edited row is left."""
    units = {k.strip().upper(): v.strip() for k, v in body.units.items() if k.strip() and v.strip()}
    templates.save_unit_map(body.client, units)
    using = [t["id"] for t in templates.load()[0] if t.get("unit_map")]
    stale = db.mark_scan_stale(body.client.strip() or None, using)
    return {"client": body.client.strip(), "units": units, "rescan": stale}


@app.put("/api/admin/settings", dependencies=[Depends(require_admin)])
def admin_update_settings(body: SettingsPatch) -> dict[str, Any]:
    changes = body.model_dump(exclude_unset=True)
    if "full_dashboard" in changes:
        changes["full_dashboard"] = "1" if changes["full_dashboard"] else "0"
    if "read_from_year" in changes:
        changes["read_from_year"] = str(int(changes["read_from_year"] or 0))
    if "cache_previews" in changes:
        changes["cache_previews"] = "1" if changes["cache_previews"] else "0"
        if changes["cache_previews"] == "0":
            previews.clear()  # turning it off also removes what was stored so far
    if "anthropic_api_key" in changes:
        key = (changes["anthropic_api_key"] or "").strip()
        if key and not settings.looks_like_key(key):
            raise HTTPException(400, "that does not look like a Claude API key")
        changes["anthropic_api_key"] = key
    if "smtp_security" in changes and changes["smtp_security"] not in ("starttls", "ssl", "none"):
        raise HTTPException(400, "security must be starttls, ssl or none")
    for k in ("smtp_host", "smtp_user", "smtp_from", "alert_to"):
        if k in changes:
            changes[k] = (changes[k] or "").strip()
    if "smtp_from" in changes and changes["smtp_from"] and not _EMAIL_RE.match(changes["smtp_from"]):
        raise HTTPException(400, "the sender must be an email address")
    if "alert_to" in changes and changes["alert_to"]:
        addrs = [a.strip() for a in changes["alert_to"].replace(";", ",").split(",") if a.strip()]
        if not addrs or not all(_EMAIL_RE.match(a) for a in addrs):
            raise HTTPException(400, "recipients: one or more email addresses separated by commas")
        changes["alert_to"] = ", ".join(addrs)
    if "smtp_password" in changes:
        changes["smtp_password"] = changes["smtp_password"] or ""
    if "alerts_enabled" in changes:
        changes["alerts_enabled"] = "1" if changes["alerts_enabled"] else "0"
    if "backup_dir" in changes:
        folder = (changes["backup_dir"] or "").strip()
        if folder:
            try:
                folder = str(backup.check_dir(folder))
            except ValueError as exc:
                raise HTTPException(400, str(exc))
        changes["backup_dir"] = folder
    for k in home.THRESHOLDS:
        if k in changes:
            changes[k] = str(int(changes[k] if changes[k] is not None else home.THRESHOLDS[k]))
    if "gemini_api_keys_extra" in changes:
        changes["gemini_api_keys_extra"] = "\n".join(k.strip() for k in re.split(r"[\s,;]+", changes["gemini_api_keys_extra"] or "") if k.strip())
    if "gemini_api_key" in changes:
        key = (changes["gemini_api_key"] or "").strip()
        if key and not settings.looks_like_key(key):
            raise HTTPException(400, "that does not look like a Gemini API key")
        changes["gemini_api_key"] = key
    if "gemini_model" in changes:
        m = (changes["gemini_model"] or "").strip()
        if not _MODEL_NAME_RE.match(m):
            raise HTTPException(400, "model name: letters, digits, dots, dashes only (e.g. gemini-3.8-flash), or auto")
        changes["gemini_model"] = m
    if "llm_provider" in changes:
        changes["llm_provider"] = (changes["llm_provider"] or "").strip().lower()
        if changes["llm_provider"] not in config.PROVIDERS:
            raise HTTPException(400, f"the document reader must be one of {', '.join(config.PROVIDERS)}")
    if "llm_fallback" in changes:
        fb = changes["llm_fallback"]
        fb = "claude" if fb is True else "" if fb in (False, None) else str(fb).strip().lower()[:20]
        if fb in ("none", "off", "0"):
            fb = ""
        if fb and fb not in config.PROVIDERS:
            raise HTTPException(400, f"the fallback reader must be empty or one of {', '.join(config.PROVIDERS)}")
        changes["llm_fallback"] = fb
    if "extract_effort" in changes and changes["extract_effort"] not in ("low", "medium", "high"):
        raise HTTPException(400, "effort must be low, medium or high")
    if "extract_model" in changes and changes["extract_model"] not in {m for m, _ in extract.MODELS}:
        raise HTTPException(400, "unknown model")
    if "ask_model" in changes and changes["ask_model"] and changes["ask_model"] not in {m for m, _ in extract.MODELS}:
        raise HTTPException(400, "unknown model")
    if "base_currency" in changes and changes["base_currency"]:
        changes["base_currency"] = changes["base_currency"].strip().upper()[:3]
    if "watch_interval_seconds" in changes and 0 < changes["watch_interval_seconds"] < sync.MIN_WATCH_SECONDS:
        changes["watch_interval_seconds"] = sync.MIN_WATCH_SECONDS  # one change-feed call per source per interval; Microsoft / Google throttle faster polling
    settings.set_many(changes)
    if {"llm_provider", "llm_fallback", "anthropic_api_key", "gemini_api_key", "gemini_api_keys_extra", "gemini_model"} & changes.keys():
        llm.refresh_in_background()  # the badge should reflect the new reader within seconds
    pub = settings.public()
    pub["watch_interval_seconds"] = settings.get_int("watch_interval_seconds", 120)
    return pub


class KeyTest(BaseModel):
    key: str | None = Field(None, max_length=300)
    model: str | None = Field(None, max_length=80)
    provider: str | None = Field(None, max_length=10)  # claude (default) | gemini


_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{1,78}$")


@app.post("/api/admin/test-key", dependencies=[Depends(require_admin)])
def admin_test_key(body: KeyTest) -> dict[str, Any]:
    """Test a pasted key (or the saved one) for Claude or Gemini without saving it."""
    prov = (body.provider or "claude").strip().lower()
    if prov == "gemini":
        key = (body.key or "").strip() or settings.get("gemini_api_key").strip()
        if not settings.looks_like_key(key):
            return {"ok": False, "message": "No key to test."}
        model = (body.model or "").strip() or settings.provider_model("gemini")
        if not _MODEL_NAME_RE.match(model):
            return {"ok": False, "message": "model name: letters, digits, dots, dashes only"}
        return gemini.test_api_key(key, model)
    key = (body.key or "").strip() or settings.get("anthropic_api_key").strip()
    if not settings.looks_like_key(key):
        return {"ok": False, "message": "No key to test."}
    return extract.test_api_key(key, body.model or None)


@app.post("/api/admin/alerts/test", dependencies=[Depends(require_admin)])
def admin_alert_test() -> dict[str, Any]:
    """Send a test email with the saved SMTP settings (synchronous, so the error text comes back)."""
    try:
        notify.send_test()
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(400, f"could not send: {type(exc).__name__}: {str(exc)[:300]}")
    return {"ok": True, "message": f"Test email sent to {', '.join(notify.recipients())}", "alerts": notify.status()}


@app.post("/api/admin/llm-check", dependencies=[Depends(require_admin)])
def admin_llm_check() -> dict[str, Any]:
    """Live check of the configured document reader (Ollama: version, models, probe; Claude: key test)."""
    return llm.health()


class GoogleClient(BaseModel):
    json_text: str = Field(max_length=50_000)


@app.post("/api/admin/google-client", dependencies=[Depends(require_admin)])
def admin_set_google_client(body: GoogleClient) -> dict[str, Any]:
    try:
        cfg = json.loads(body.json_text)
    except ValueError:
        raise HTTPException(400, "that is not valid JSON")
    inner = cfg.get("installed") or cfg.get("web") if isinstance(cfg, dict) else None
    if not inner or not inner.get("client_id") or not inner.get("client_secret"):
        raise HTTPException(400, "expected a Google OAuth client JSON with 'installed' or 'web' containing client_id and client_secret")
    settings.set_value("google_client_config", json.dumps(cfg))
    return settings.public()


@app.delete("/api/admin/google-client", dependencies=[Depends(require_admin)])
def admin_remove_google_client(request: Request) -> dict[str, Any]:
    settings.set_value("google_client_config", "")
    db.audit("google_client_removed", _actor(request), ip=_client_ip(request))
    return settings.public()


class MicrosoftClient(BaseModel):
    """Microsoft Entra app registration (Admin → Microsoft setup)."""
    client_id: str = Field(min_length=8, max_length=200)
    client_secret: str | None = Field(None, max_length=500)  # blank keeps the saved one; "-" clears it
    tenant: str | None = Field(None, max_length=200)  # "common", a domain (vistaroofing.ie) or a tenant id


@app.post("/api/admin/ms-client", dependencies=[Depends(require_admin)])
def admin_set_ms_client(body: MicrosoftClient) -> dict[str, Any]:
    cid = body.client_id.strip()
    if not all(ch.isalnum() or ch in "-_." for ch in cid):
        raise HTTPException(400, "that does not look like an application (client) id")
    tenant = (body.tenant or "common").strip() or "common"
    if not all(ch.isalnum() or ch in "-_." for ch in tenant):
        raise HTTPException(400, "tenant must be 'common', a domain name or a tenant id")
    current = microsoft.client_config() or {}
    secret = current.get("client_secret", "")
    if body.client_secret is not None and body.client_secret.strip():
        secret = "" if body.client_secret.strip() == "-" else body.client_secret.strip()
    settings.set_value("ms_client_config", json.dumps({"client_id": cid, "client_secret": secret, "tenant": tenant}))
    return settings.public()


@app.delete("/api/admin/ms-client", dependencies=[Depends(require_admin)])
def admin_remove_ms_client(request: Request) -> dict[str, Any]:
    settings.set_value("ms_client_config", "")
    db.audit("ms_client_removed", _actor(request), ip=_client_ip(request))
    return settings.public()


# ====================================================================== admin: sources


class SourceCreate(BaseModel):
    kind: str = Field(max_length=10)
    name: str = Field(min_length=1, max_length=100)
    drive_folder_id: str | None = Field(None, max_length=300)
    local_folder: str | None = Field(None, max_length=500)
    # Microsoft 365: a SharePoint/OneDrive folder link ("shared" = everything shared with the account), tenant override, uploads on/off
    ms_link: str | None = Field(None, max_length=2000)
    ms_tenant: str | None = Field(None, max_length=200)
    ms_upload: bool = False  # read-only unless the admin ticks uploads: the app never changes the client's files


class SourcePatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    enabled: bool | None = None
    drive_folder_id: str | None = Field(None, max_length=300)
    local_folder: str | None = Field(None, max_length=500)
    ms_link: str | None = Field(None, max_length=2000)
    ms_tenant: str | None = Field(None, max_length=200)
    ms_upload: bool | None = None
    workbook_layout: str | None = Field(None, max_length=20)  # auto / jobsheets / jobtable (app/jobtable.py LAYOUTS)


def _check_ms_link(value: str | None) -> str | None:
    v = (value or "").strip()
    if not v:
        return None
    if v.lower() == microsoft.SHARED_KEYWORD:
        return microsoft.SHARED_KEYWORD
    if v.startswith("https://") or (":" in v and "://" not in v and " " not in v):
        return v
    raise HTTPException(400, "paste an https:// link to a SharePoint or OneDrive folder, the word 'shared', or leave it blank")


def _check_tenant(value: str | None) -> str | None:
    v = (value or "").strip()
    if not v:
        return None
    if not all(ch.isalnum() or ch in "-_." for ch in v):
        raise HTTPException(400, "tenant must be a domain name (e.g. vistaroofing.ie) or a tenant id")
    return v


def _folder_id_from(value: str | None) -> str | None:
    """Accept a folder id or a Drive folder URL."""
    v = (value or "").strip()
    if not v:
        return None
    if "/folders/" in v:
        v = v.split("/folders/", 1)[1].split("?", 1)[0].split("/", 1)[0]
    if not all(ch.isalnum() or ch in "-_" for ch in v):
        raise HTTPException(400, "that does not look like a Drive folder id or link")
    return v


def _public_source(source_id: int) -> dict[str, Any]:
    src = db.get_source(source_id) or {}
    src["can_upload"] = bool(src.get("token_json") or src.get("kind") == "local") and sources.can_upload(src)
    src.pop("token_json", None)
    return src


@app.get("/api/admin/sources", dependencies=[Depends(require_admin)])
def admin_sources() -> list[dict[str, Any]]:
    srcs = db.list_sources(include_secrets=True)
    for s in srcs:
        s["can_upload"] = s["connected"] and sources.can_upload(s)
        s.pop("token_json", None)
    return srcs


@app.post("/api/admin/sources", dependencies=[Depends(require_admin)])
def admin_create_source(body: SourceCreate) -> dict[str, Any]:
    if body.kind not in ("drive", "local", "m365"):
        raise HTTPException(400, "kind must be 'drive', 'm365' or 'local'")
    name = body.name.strip()
    if body.kind == "local":
        try:
            folder = sources.check_local_folder(body.local_folder or "")
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        sid = db.create_source("local", name, local_folder=str(folder))
    elif body.kind == "m365":
        if microsoft.client_config() is None:
            raise HTTPException(400, "fill in the Microsoft app registration first (Admin → Microsoft setup)")
        sid = db.create_source("m365", name, ms_link=_check_ms_link(body.ms_link), ms_tenant=_check_tenant(body.ms_tenant), ms_upload=body.ms_upload)
    else:
        if settings.google_client_config() is None:
            raise HTTPException(400, "upload the Google OAuth client JSON first (Admin → Google)")
        sid = db.create_source("drive", name, drive_folder_id=_folder_id_from(body.drive_folder_id))
    return _public_source(sid)


@app.patch("/api/admin/sources/{source_id}", dependencies=[Depends(require_admin)])
def admin_patch_source(source_id: int, body: SourcePatch) -> dict[str, Any]:
    src = db.get_source(source_id)
    if src is None:
        raise HTTPException(404, "source not found")
    changes = body.model_dump(exclude_unset=True)
    if "enabled" in changes:
        changes["enabled"] = 1 if changes["enabled"] else 0
    if "drive_folder_id" in changes:
        changes["drive_folder_id"] = _folder_id_from(changes["drive_folder_id"])
        changes["drive_page_token"] = None  # scope changed: restart the change feed
    if "local_folder" in changes and changes["local_folder"] is not None:
        try:
            changes["local_folder"] = str(sources.check_local_folder(changes["local_folder"]))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    if "ms_tenant" in changes:
        changes["ms_tenant"] = _check_tenant(changes["ms_tenant"])
    if "ms_upload" in changes:
        changes["ms_upload"] = 1 if changes["ms_upload"] else 0  # takes effect at the next Connect (scopes are granted at sign-in)
    if "ms_link" in changes:
        changes["ms_link"] = _check_ms_link(changes["ms_link"])
        changes["drive_page_token"] = None
        changes["ms_location"] = None
        if src.get("token_json") and src["kind"] == "m365":
            # Already signed in: resolve the new link right away so the next sync uses it.
            try:
                loc = microsoft.resolve_link(microsoft.Graph(src), changes["ms_link"]) if changes["ms_link"] else {"mode": "onedrive", "label": "OneDrive"}
                changes["ms_location"] = json.dumps(loc)
                changes["last_error"] = None
            except Exception as exc:
                raise HTTPException(400, f"could not open that link with the connected account: {exc}")
    relayout = False
    if "workbook_layout" in changes:
        layout = (changes["workbook_layout"] or "auto").strip().lower()
        if layout not in jobtable.LAYOUTS:
            raise HTTPException(400, f"workbook layout must be one of {', '.join(jobtable.LAYOUTS)}")
        changes["workbook_layout"] = layout
        relayout = layout != (src.get("workbook_layout") or "auto")
    db.update_source(source_id, **changes)
    if relayout:
        # the workbooks are walked again under the new rule: sheet rows back to pending, then a sync of this source
        n = db.reset_workbook_rows(source_id)
        log.info("source %s: workbook layout now %s, %d workbook/sheet rows queued for re-reading", source_id, changes["workbook_layout"], n)
        if n and src.get("enabled") and not sync.status()["running"]:
            sync.start([source_id], trigger="manual")
    return _public_source(source_id)


@app.delete("/api/admin/sources/{source_id}", dependencies=[Depends(require_admin)])
def admin_delete_source(source_id: int, request: Request) -> dict[str, Any]:
    src = db.get_source(source_id)
    if src is None:
        raise HTTPException(404, "source not found")
    if sync.status()["running"]:
        raise HTTPException(409, "a sync is running: press Stop (or wait for it to finish) before removing a source")
    removed = db.delete_source(source_id)
    db.audit("source_deleted", _actor(request), target=src.get("name") or str(source_id), details=f"{removed} documents removed", ip=_client_ip(request))
    return {"ok": True, "documents_removed": removed}


@app.get("/api/admin/figures", dependencies=[Depends(require_admin)])
def admin_figures() -> dict[str, Any]:
    """Every job's cost, budget and margin figures in one list, all time and this year, plus the Home cards: saved before
    a deploy and compared after it, the two must be the same to the cent (a speed change must not move a figure)."""
    docs = db.all_done_documents()
    unread = db.unread_documents()
    keys = ("contract", "contract_full", "quoted_margin", "paid_out_to_date", "budget_cost", "budget_left", "budget_used_pct", "margin_so_far",
            "margin_so_far_pct", "pct_complete", "forecast_cost", "forecast_margin_pct", "over_budget", "billed_to_client", "costs_look_incomplete",
            "revenue", "expenses", "docs", "suppliers")
    out: dict[str, Any] = {"version": db.ledger_version(), "jobs": [], "home": []}
    year = date.today().year
    for c in analytics.clients(docs, None, None, vat="excl", unread=unread):
        this_year = {pj["name"]: pj for pj in next((x for x in analytics.clients(docs, f"{year}-01-01", f"{year}-12-31", vat="excl", unread=unread) if x["name"] == c["name"]), {"jobs": []})["jobs"]}
        for pj in c["jobs"]:
            row = {"client": c["name"], "job": pj["name"], **{k: pj.get(k) for k in keys if k in pj}}
            ty = this_year.get(pj["name"]) or {}
            row["this_year"] = {k: ty.get(k) for k in ("revenue", "expenses", "docs") if k in ty}
            out["jobs"].append(row)
    out["jobs"].sort(key=lambda r: (r["client"] or "", r["job"] or ""))
    h = home.home(docs, unread, None, None)
    out["home"] = {"tiles": h.get("tiles"), "cards": [{k: j.get(k) for k in ("full_name", "code", "client", "status", "cost", "budget", "billed", "wih", "spent_pct",
                                                                               "done_pct", "margin", "overrun", "quoted_margin", "contract")} for j in h.get("jobs", []) + h.get("finished", [])]}
    return out


@app.get("/api/admin/rule-changes", dependencies=[Depends(require_admin)])
def admin_rule_changes() -> dict[str, Any]:
    """The before/after of the rules changed on 2026-12-24: every document whose counted status the duplicate rule now
    decides differently (a reliable document number decides; date, amount and file size only when a number is missing),
    and every job whose live/finished state or status label the live rule and the statuses now give differently.
    Read-only: nothing is changed by looking."""
    docs = db.all_done_documents()
    unread = db.unread_documents()
    return {"version": db.ledger_version(), "duplicates": analytics.duplicate_rule_changes(docs), "jobs": home.live_rule_changes(docs, unread),
            "check_costs": home.check_costs_changes(docs, unread)}


@app.post("/api/admin/sources/{source_id}/refs", dependencies=[Depends(require_admin)])
def admin_refs_source(source_id: int) -> dict[str, Any]:
    """Search the source's read files for their job references (no reader involved); see sync.start_refs."""
    try:
        started = sync.start_refs(source_id)
    except KeyError:
        raise HTTPException(404, "source not found")
    return {"started": started, "status": sync.status()}


@app.post("/api/admin/retry-now", dependencies=[Depends(require_admin)])
def admin_retry_now() -> dict[str, Any]:
    """Files waiting for another try (the reader was busy or over its limit) are made due now, and a sync of their sources starts."""
    _require_api_key()
    n = db.retry_now()
    due = db.sources_with_due_retries()
    started = bool(due) and sync.start(due, trigger="retry")
    return {"due": n, "sources": due, "started": started}


@app.post("/api/admin/sources/{source_id}/sync", dependencies=[Depends(require_admin)])
def admin_sync_source(source_id: int, force: bool = False) -> dict[str, Any]:
    _require_api_key()
    src = db.get_source(source_id)
    if src is None:
        raise HTTPException(404, "source not found")
    if src["kind"] in sources.CLOUD_KINDS and not src.get("token_json"):
        raise HTTPException(400, f"connect this {sources.KIND_LABELS[src['kind']]} source first")
    return {"started": sync.start([source_id], force=force, trigger="manual"), "status": sync.status()}


@app.post("/api/admin/sync-all", dependencies=[Depends(require_admin)])
def admin_sync_all(force: bool = False) -> dict[str, Any]:
    _require_api_key()
    return {"started": sync.start(force=force, trigger="manual"), "status": sync.status()}


@app.post("/api/admin/sync-stop", dependencies=[Depends(require_admin)])
def admin_sync_stop() -> dict[str, Any]:
    """Stop the running sync after the files being read now. Nothing already stored is lost."""
    return {"stopped": sync.stop(), "status": sync.status()}


@app.post("/api/admin/watch-now", dependencies=[Depends(require_admin)])
def admin_watch_now() -> dict[str, Any]:
    """Run one watcher pass immediately (useful for testing the change feed)."""
    _require_api_key()
    changed = sync.check_for_changes()
    started = sync.start(changed, trigger="watch") if changed else False
    return {"changed_sources": changed, "started": started}


@app.post("/api/admin/sources/{source_id}/move", dependencies=[Depends(require_admin)])
def admin_move_source(source_id: int, direction: str = Query(..., pattern="^(up|down)$")) -> dict[str, Any]:
    """Move a card one place up or down. The card order is the order "Sync all sources" (and the auto-sync) work through."""
    if db.get_source(source_id) is None:
        raise HTTPException(404, "source not found")
    moved = db.move_source(source_id, -1 if direction == "up" else 1)
    return {"moved": moved, "order": [s["id"] for s in db.list_sources()]}


@app.post("/api/admin/sources/{source_id}/disconnect", dependencies=[Depends(require_admin)])
def admin_disconnect_source(source_id: int) -> dict[str, Any]:
    if db.get_source(source_id) is None:
        raise HTTPException(404, "source not found")
    sources.save_token(source_id, None)  # token_json is shared by Google and Microsoft sources
    db.update_source(source_id, account_email=None, last_status="not_connected", drive_page_token=None)
    return {"ok": True}


# ---------------------------------------------------------------------- Google OAuth

_oauth_states: dict[str, tuple[int, float]] = {}


def _redirect_uri(request: Request) -> str:
    return _base_url(request) + "/admin/oauth/callback"


@app.get("/admin/sources/{source_id}/connect")
def oauth_connect(source_id: int, request: Request):
    """Send the admin to Google's or Microsoft's sign-in screen for this source."""
    if current_role(request) != "admin":
        return RedirectResponse("/admin", status_code=303)
    src = db.get_source(source_id)
    if src is None or src["kind"] not in sources.CLOUD_KINDS:
        raise HTTPException(404, "cloud source not found")
    now = time.time()
    for k in [k for k, (_, ts) in _oauth_states.items() if now - ts > 600]:
        _oauth_states.pop(k, None)
    for k in [k for k, (_, ts, _v) in _ms_states.items() if now - ts > 600]:
        _ms_states.pop(k, None)
    state = secrets.token_urlsafe(24)
    try:
        if src["kind"] == "m365":
            verifier, challenge = microsoft.pkce_pair()
            _ms_states[state] = (source_id, now, verifier)
            url = microsoft.authorization_url(src, _ms_redirect_uri(request), state, challenge)
        else:
            _oauth_states[state] = (source_id, now)
            url = sources.authorization_url(_redirect_uri(request), state)
    except Exception as exc:
        return RedirectResponse(f"/admin?error={quote(str(exc))}#sources", status_code=303)
    return RedirectResponse(url, status_code=303)


# ---------------------------------------------------------------------- Microsoft OAuth

_ms_states: dict[str, tuple[int, float, str]] = {}  # state -> (source id, created, PKCE verifier)


def _ms_redirect_uri(request: Request) -> str:
    return _base_url(request) + "/admin/oauth/ms-callback"


@app.get("/admin/oauth/ms-callback", name="ms_oauth_callback")
def ms_oauth_callback(request: Request, state: str = "", code: str = "", error: str = "", error_description: str = ""):
    """Microsoft sends the admin back here: exchange the code, resolve the folder link, store the token, start syncing."""
    entry = _ms_states.pop(state, None)
    if entry is None:
        return RedirectResponse("/admin?error=" + quote("Sign-in session expired or invalid. Press Connect again.") + "#sources", status_code=303)
    source_id, _, verifier = entry
    src = db.get_source(source_id)
    if src is None:
        return RedirectResponse("/admin?error=" + quote("That source no longer exists.") + "#sources", status_code=303)
    if error or not code:
        why = error_description or error or "no code returned"
        db.update_source(source_id, last_status="not_connected", last_error=f"Microsoft sign-in cancelled: {why[:200]}")
        return RedirectResponse("/admin?error=" + quote(f"Microsoft sign-in was cancelled ({why[:200]}).") + "#sources", status_code=303)
    try:
        token, email = microsoft.exchange_code(src, _ms_redirect_uri(request), code, verifier)
    except Exception as exc:
        log.warning("microsoft oauth exchange failed for source %s: %s", source_id, exc)
        db.update_source(source_id, last_status="not_connected", last_error=f"{type(exc).__name__}: {str(exc)[:300]}")
        return RedirectResponse("/admin?error=" + quote(f"Microsoft sign-in failed: {str(exc)[:300]}") + "#sources", status_code=303)
    microsoft.save_token(source_id, token)
    # Resolve the pasted link with the account that just signed in (it decides what the account can see).
    location_err = None
    try:
        link = (src.get("ms_link") or "").strip()
        loc = microsoft.resolve_link(microsoft.Graph(src, token), link) if link else {"mode": "onedrive", "label": "OneDrive"}
        db.update_source(source_id, ms_location=json.dumps(loc))
    except Exception as exc:
        location_err = str(exc)[:300]
        log.warning("could not resolve link for source %s: %s", source_id, exc)
    db.update_source(source_id, account_email=email, last_status="connected" if not location_err else "failed",
                     last_error=location_err, enabled=1, drive_page_token=None)
    if location_err:
        return RedirectResponse("/admin?error=" + quote(f"Connected {email}, but the folder link could not be opened: {location_err}") + "#sources", status_code=303)
    started = settings.llm_ready() and sync.start([source_id], trigger="oauth")
    msg = f"Connected {email or 'Microsoft 365'}." + (" Sync started." if started else " Add a Claude API key to start syncing.")
    return RedirectResponse("/admin?connected=" + quote(msg) + "#sources", status_code=303)


@app.get("/admin/oauth/callback", name="oauth_callback")
def oauth_callback(request: Request, state: str = "", code: str = "", error: str = ""):
    """Google sends the admin back here; exchange the code, store the token, start the first sync."""
    entry = _oauth_states.pop(state, None)
    if entry is None:
        return RedirectResponse("/admin?error=" + quote("Sign-in session expired or invalid. Press Connect again.") + "#sources", status_code=303)
    source_id, _ = entry
    if error or not code:
        db.update_source(source_id, last_status="not_connected", last_error=f"Google sign-in cancelled: {error or 'no code'}")
        return RedirectResponse("/admin?error=" + quote(f"Google sign-in was cancelled ({error or 'no code returned'}).") + "#sources", status_code=303)
    try:
        token_json, email = sources.exchange_code(_redirect_uri(request), code)
    except Exception as exc:
        log.warning("oauth exchange failed for source %s: %s", source_id, exc)
        db.update_source(source_id, last_status="not_connected", last_error=f"{type(exc).__name__}: {exc}")
        return RedirectResponse("/admin?error=" + quote(f"Google sign-in failed: {exc}") + "#sources", status_code=303)
    sources.save_token(source_id, token_json)
    db.update_source(source_id, account_email=email, last_status="connected", last_error=None, enabled=1, drive_page_token=None)
    started = settings.llm_ready() and sync.start([source_id], trigger="oauth")
    msg = f"Connected {email or 'Google Drive'}." + (" Sync started." if started else " Add a Claude API key to start syncing.")
    return RedirectResponse("/admin?connected=" + quote(msg) + "#sources", status_code=303)


# ====================================================================== admin: data


@app.get("/api/admin/runs", dependencies=[Depends(require_admin)])
def admin_runs(limit: int = Query(50, ge=1, le=500)) -> list[dict[str, Any]]:
    return db.last_runs(limit)


@app.get("/api/admin/audit", dependencies=[Depends(require_admin)])
def admin_audit(limit: int = Query(200, ge=1, le=2000), action: str | None = Query(None, max_length=60, pattern=r"^[a-z_]+$")) -> list[dict[str, Any]]:
    """The audit log, newest first: sign-ins (and failed ones, lockouts), account changes, deletions, hand links of invoices to jobs."""
    return db.audit_rows(limit, action)


@app.get("/api/admin/backup", dependencies=[Depends(require_admin)])
def admin_backup():
    """Download a consistent copy of the database (secrets inside stay encrypted when APP_SECRET_KEY is set)."""
    tmp = tempfile.NamedTemporaryFile(prefix="ledger-backup-", suffix=".db", dir=config.DATA_DIR, delete=False)
    tmp.close()
    db.backup_to(tmp.name)
    stamp = time.strftime("%Y%m%d-%H%M")
    return FileResponse(tmp.name, media_type="application/octet-stream", filename=f"ledger-{stamp}.db", background=BackgroundTask(_unlink_quietly, tmp.name))


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


@app.get("/api/admin/backups", dependencies=[Depends(require_admin)])
def admin_backups() -> dict[str, Any]:
    """Backup folder, what is in it, the running job and the schedule (Admin → Data → Backups)."""
    return {"dir": backup.dir_info(), "items": backup.list_backups(), "job": backup.status(), "last": backup.last_good(), "nightly": nightly.overview(),
            "startup_problem": backup.startup_problem(), "schedule": {"keep": settings.get_int("backup_keep", 10)}}


@app.post("/api/admin/backups/files/{kind}", dependencies=[Depends(require_admin)])
def admin_backup_files(kind: str, request: Request) -> dict[str, Any]:
    """"Run incremental now" / "Run full now": the files backup in the background, refused while another backup runs
    or when it would leave under the free space kept. A running sync is paused between files for it."""
    if kind not in ("inc", "full"):
        raise HTTPException(404, "inc or full")
    why = nightly.busy()
    if why:
        raise HTTPException(409, f"not started: {why}")
    info = backup.dir_info()
    if not info["writable"]:
        raise HTTPException(400, f"backup folder {info['path']}: {info.get('problem', 'not writable')}")
    p = nightly.plan(kind)
    if not p["allowed"]:
        raise HTTPException(400, f"not started: about {p['bytes'] / 1024 ** 3:.1f} GB to write would leave {(p['free_after'] or 0) / 1024 ** 3:.1f} GB free, under the {nightly.setting('backup_min_free_gb')} GB kept free")
    db.audit("backup_files", _actor(request), target=kind, details=f"{p['to_fetch']} of {p['files']} files, about {p['bytes'] / 1048576:.0f} MB", ip=_client_ip(request))
    nightly.start(kind, "manual")
    return {"ok": True, "plan": p}


@app.post("/api/admin/backups/app", dependencies=[Depends(require_admin)])
def admin_backup_app() -> dict[str, Any]:
    """Application backup now: database + documents.csv + summary.json in one zip in the backup folder."""
    try:
        return {"ok": True, "item": backup.app_backup()}
    except (ValueError, OSError) as exc:
        raise HTTPException(400, f"backup could not be written: {exc}")


@app.post("/api/admin/backups/full", dependencies=[Depends(require_admin)])
def admin_backup_full() -> dict[str, Any]:
    """Full backup in the background: application zip + every document file fetched from its source."""
    if sync.status()["running"]:
        raise HTTPException(409, "a sync is running: wait for it (or press Stop) before a full backup, so the sources are not read twice at once")
    info = backup.dir_info()
    if not info["writable"]:
        raise HTTPException(400, f"backup folder {info['path']}: {info.get('problem', 'not writable')}")
    if not backup.start_full():
        raise HTTPException(409, "a backup is already running")
    return {"ok": True, "job": backup.status()}


@app.post("/api/admin/backups/stop", dependencies=[Depends(require_admin)])
def admin_backup_stop() -> dict[str, Any]:
    return {"stopped": backup.stop(), "job": backup.status()}


@app.get("/api/admin/backups/download", dependencies=[Depends(require_admin)])
def admin_backup_download(name: str = Query(..., max_length=80)):
    """Download one backup as a zip (a full backup folder is zipped on the fly)."""
    try:
        path, filename, temporary = backup.download_path(name)
    except ValueError:
        raise HTTPException(400, "not a backup name")
    except FileNotFoundError:
        raise HTTPException(404, "backup not found")
    bg = BackgroundTask(_unlink_quietly, str(path)) if temporary else None
    return FileResponse(str(path), media_type="application/zip", filename=filename, background=bg)


@app.delete("/api/admin/backups/{name}", dependencies=[Depends(require_admin)])
def admin_backup_delete(name: str, request: Request) -> dict[str, Any]:
    try:
        backup.delete(name)
    except ValueError:
        raise HTTPException(400, "not a backup name")
    except FileNotFoundError:
        raise HTTPException(404, "backup not found")
    db.audit("backup_deleted", _actor(request), target=name, ip=_client_ip(request))
    return {"ok": True, "items": backup.list_backups()}


@app.post("/api/admin/clear-documents", dependencies=[Depends(require_admin)])
def admin_clear_documents(request: Request) -> dict[str, Any]:
    if sync.status()["running"]:
        raise HTTPException(409, "wait for the current sync to finish")
    db.clear_all_documents()
    db.audit("documents_cleared", _actor(request), details="every document row removed (Admin → Data)", ip=_client_ip(request))
    return {"ok": True}


@app.post("/api/admin/demo/load", dependencies=[Depends(require_admin)])
def admin_demo_load() -> dict[str, Any]:
    return {"loaded": demo.load()}


@app.post("/api/admin/demo/clear", dependencies=[Depends(require_admin)])
def admin_demo_clear() -> dict[str, Any]:
    demo.clear()
    return {"ok": True}


app.mount("/static", StaticFiles(directory=STATIC), name="static")
