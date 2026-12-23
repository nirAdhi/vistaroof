"""Authentication, roles, sessions, rate limiting, CSRF, headers, encryption at rest, backup."""
from __future__ import annotations

import os
import time

from fastapi.testclient import TestClient

from app import crypto, db, main, settings, sources

from conftest import ADMIN_PW, OWNER_PW, login_as, make_user


def test_everything_requires_login(client, fresh_db):
    client.cookies.clear()
    for path in ("/api/config", "/api/summary", "/api/documents", "/api/companies", "/api/version", "/api/meta", "/api/sync/status"):
        assert client.get(path).status_code == 401, path
    assert client.post("/api/sync").status_code == 401
    assert client.post("/api/ask", json={"question": "x"}).status_code == 401
    assert client.get("/api/admin/overview").status_code == 401
    # pages and health stay reachable (the JS shows the login box)
    assert client.get("/").status_code == 200 and client.get("/admin").status_code == 200
    h = client.get("/healthz").json()
    assert h["ok"] is True and "version" in h


def test_every_api_route_needs_a_session(client, fresh_db):
    """Walk the router: anything under /api must answer 401/403 without a cookie, except the login endpoints."""
    import re

    from app import main

    client.cookies.clear()
    open_paths = {"/api/auth/me", "/api/auth/login", "/api/auth/logout", "/api/admin/me", "/api/admin/login", "/api/admin/setup", "/api/admin/logout"}
    checked = 0
    for route in main.app.routes:
        path, methods = getattr(route, "path", ""), getattr(route, "methods", None)
        if not path.startswith("/api/") or path in open_paths or not methods:
            continue
        for m in methods - {"HEAD", "OPTIONS"}:
            r = client.request(m, re.sub(r"\{[^}]+\}", "1", path), json={})
            assert r.status_code in (401, 403), f"{m} {path} answered {r.status_code} without a session"
            checked += 1
    assert checked > 40


def test_admin_setup_login_and_password_rules(client, fresh_db):
    settings.set_many({"admin_password_hash": ""})
    client.cookies.clear()
    me = client.get("/api/admin/me").json()
    assert me["authenticated"] is False and me["needs_setup"] is True
    assert client.get("/api/auth/me").json()["needs_setup"] is True
    assert client.post("/api/admin/setup", json={"password": "short"}).status_code == 400
    assert client.post("/api/admin/setup", json={"password": ADMIN_PW}).status_code == 200
    assert client.get("/api/admin/me").json()["authenticated"] is True
    assert client.post("/api/admin/setup", json={"password": "another-pw-123"}).status_code == 400
    client.post("/api/admin/logout")
    assert client.get("/api/admin/me").json() == {"authenticated": False, "role": None, "user": None, "needs_setup": False, "email_required": False}
    assert client.post("/api/admin/login", json={"password": "wrong-password"}).status_code == 401
    assert client.post("/api/admin/login", json={"password": ADMIN_PW}).status_code == 200
    assert client.post("/api/admin/password", json={"current": "nope", "new": "new-password-1"}).status_code == 400
    assert client.post("/api/admin/password", json={"current": ADMIN_PW, "new": "short"}).status_code == 400
    assert client.post("/api/admin/password", json={"current": ADMIN_PW, "new": "new-password-1"}).status_code == 200
    assert client.get("/api/admin/me").json()["authenticated"] is True  # our own session was renewed
    client.post("/api/admin/logout")
    assert client.post("/api/admin/login", json={"password": "new-password-1"}).status_code == 200
    client.post("/api/admin/password", json={"current": "new-password-1", "new": ADMIN_PW})  # restore for other tests


def test_user_account_sees_dashboard_but_not_admin(admin, fresh_db):
    make_user(admin)
    user = TestClient(main.app)
    assert user.get("/api/summary").status_code == 401
    assert user.post("/api/auth/login", json={"email": "cormac@example.ie", "password": "wrong-password"}).status_code == 401
    r = user.post("/api/auth/login", json={"email": "Cormac@Example.ie", "password": OWNER_PW})  # email is case-insensitive
    assert r.status_code == 200 and r.json()["role"] == "user" and r.json()["user"]["name"] == "Cormac"
    assert user.get("/api/summary").status_code == 200
    cfg = user.get("/api/config").json()
    assert cfg["role"] == "user" and cfg["user"]["email"] == "cormac@example.ie"
    assert user.get("/api/admin/overview").status_code == 403
    assert user.put("/api/admin/settings", json={"company_name": "x"}).status_code == 403
    assert user.post("/api/admin/users", json={"email": "x@y.ie", "password": OWNER_PW}).status_code == 403
    assert user.get("/admin/sources/1/connect", follow_redirects=False).status_code == 303  # bounced to /admin
    # a plain user cannot log in to the admin area either
    assert user.post("/api/admin/login", json={"email": "cormac@example.ie", "password": OWNER_PW}).status_code == 403
    # the dashboard login box also accepts the admin password (empty email) and grants admin
    user.post("/api/auth/logout")
    me = user.post("/api/auth/login", json={"password": ADMIN_PW}).json()
    assert me["role"] == "admin" and me["user"]["uid"] == 0
    assert user.get("/api/admin/overview").status_code == 200


def test_session_tokens_expire_and_cannot_be_forged(admin, fresh_db):
    u = make_user(admin)
    tok = settings.make_session_token(settings.Identity("user", u["id"], 1, "Cormac", u["email"]))
    assert settings.session_role(tok) == "user"
    role, uid, ver, exp, nonce, sig = tok.split(".")
    assert settings.session_role(f"admin.{uid}.{ver}.{exp}.{nonce}.{sig}") is None  # role swap breaks the signature
    assert settings.session_role(f"{role}.0.{ver}.{exp}.{nonce}.{sig}") is None  # uid swap too
    assert settings.session_role(f"{role}.{uid}.{ver}.{int(time.time()) - 10}.{nonce}.{sig}") is None  # expired + re-signed needed
    assert settings.session_role("garbage") is None and settings.session_role(None) is None
    # a validly signed token for a deleted user is worthless
    db.delete_user(u["id"])
    assert settings.session_role(tok) is None
    # the built-in admin token never consults the users table
    assert settings.session_role(settings.make_session_token(settings.Identity("admin"))) == "admin"


def test_login_rate_limit(client, fresh_db):
    client.cookies.clear()
    codes = [client.post("/api/auth/login", json={"password": "bad-password"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]  # the account's own lock comes first: five wrong passwords
    main._failures.clear()
    codes = [client.post("/api/auth/login", json={"email": f"x{i}@example.ie", "password": "bad-password"}).status_code for i in range(6)]
    assert codes == [401] * 4 + [429, 429]  # then the address: ten attempts in all from this client, whatever the account
    main._attempts.clear()
    assert client.post("/api/auth/login", json={"password": "bad-password"}).status_code == 401


def test_cross_site_requests_are_blocked(admin, fresh_db):
    r = admin.post("/api/sync", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = admin.post("/api/admin/demo/load", headers={"Origin": "http://testserver"})
    assert r.status_code == 200
    r = admin.get("/api/config", headers={"Origin": "https://evil.example"})  # GETs are not state-changing
    assert r.status_code == 200


def test_state_changing_requests_need_an_origin_or_referer(fresh_db):
    """A request that says nothing about where it comes from is not the app's own page: 403, whatever the cookie."""
    c = TestClient(main.app)
    c.cookies.clear()
    r = c.post("/api/admin/setup", json={"password": ADMIN_PW}) if not settings.get("admin_password_hash") else c.post("/api/admin/login", json={"password": ADMIN_PW})
    assert r.status_code == 200, r.text
    del c.headers["origin"]
    r = c.post("/api/admin/demo/load")
    assert r.status_code == 403 and "Origin" in r.json()["detail"]
    assert c.patch("/api/documents/1", json={"project": "x"}).status_code == 403
    assert c.post("/api/admin/demo/load", headers={"Referer": "http://testserver/admin"}).status_code == 200  # same-origin pages send a Referer
    assert c.post("/api/admin/demo/load", headers={"Referer": "https://evil.example/"}).status_code == 403
    assert c.get("/api/config").status_code == 200  # a GET changes nothing


def test_plain_user_gets_403_on_every_admin_route(admin, fresh_db):
    """Walk the router: a signed-in user without the admin role is refused by every /api/admin route (and the two
    admin-only endpoints outside that prefix), never answered."""
    import re

    make_user(admin)
    user = login_as("cormac@example.ie")
    open_paths = {"/api/admin/me", "/api/admin/login", "/api/admin/setup", "/api/admin/logout"}
    checked = 0
    for route in main.app.routes:
        path, methods = getattr(route, "path", ""), getattr(route, "methods", None)
        if not path.startswith("/api/admin/") or path in open_paths or not methods:
            continue
        for m in methods - {"HEAD", "OPTIONS"}:
            r = user.request(m, re.sub(r"\{[^}]+\}", "1", path), json={})
            assert r.status_code == 403, f"{m} {path} answered {r.status_code} for a plain user"
            checked += 1
    assert checked > 40
    assert user.post("/api/documents/to-bucket", json={"project": "x", "suppliers": "y"}).status_code == 403
    assert user.post("/api/home/unit-map", json={"code": "A", "job": "B"}).status_code == 403
    assert user.get("/api/admin/audit").status_code == 403
    assert user.get("/api/home").status_code == 200  # the client view is theirs


def test_no_javascript_urls_or_inline_handlers_in_the_pages(client):
    """The pages run under a CSP of script-src 'self': a javascript: URL or an inline handler would be blocked
    (the /invoices Back button once was one). None may be added, and the CSP must stay as strict."""
    import re
    from pathlib import Path

    static = Path(main.STATIC)
    bad = []
    handler = re.compile(r"javascript:|\son(?:click|load|error|submit|change|input|keydown|keyup|keypress|mouse[a-z]+|focus|blur|dblclick|touch[a-z]+)\s*=\s*[\"'`]|<script(?![^>]*\ssrc=)[^>]*>", re.I)
    for p in sorted(list(static.glob("*.html")) + list(static.glob("*.js"))):
        for m in handler.finditer(p.read_text(encoding="utf-8")):
            bad.append(f"{p.name}: {m.group(0)}")
    assert not bad, bad
    csp = client.get("/").headers["Content-Security-Policy"]
    assert "script-src 'self';" in csp and "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    home_js = (static / "home.js").read_text(encoding="utf-8")
    assert "data-back" in home_js and "history.back()" in home_js and "backLink(" in home_js  # the real back links, wired by a listener


def test_account_lockout_after_wrong_passwords(admin, fresh_db):
    """Five wrong passwords lock the account for the rest of the window, whatever address they came from; other
    accounts and the built-in admin are not affected; every outcome is in the audit log."""
    make_user(admin)
    c = TestClient(main.app)
    for _ in range(5):
        assert c.post("/api/auth/login", json={"email": "cormac@example.ie", "password": "wrong-password"}).status_code == 401
    r = c.post("/api/auth/login", json={"email": "cormac@example.ie", "password": OWNER_PW})  # the right password, still locked
    assert r.status_code == 429 and "wrong passwords" in r.json()["detail"]
    assert c.post("/api/auth/login", json={"password": ADMIN_PW}).status_code == 200  # the admin's own counter
    assert main._lock_left("cormac@example.ie") > 0 and main._lock_left("<admin>") == 0
    main._failures.clear()  # the window has passed
    assert c.post("/api/auth/login", json={"email": "Cormac@Example.ie", "password": OWNER_PW}).status_code == 200
    actions = [a["action"] for a in admin.get("/api/admin/audit").json()]
    assert actions.count("login_failed") == 5 and "lockout" in actions and "login_locked" in actions and actions.count("login") >= 2  # the admin's own, then the user's (fresh_db cleared the fixture's)
    failed = [a for a in admin.get("/api/admin/audit?action=login_failed").json()]
    assert failed and all(a["actor"] == "cormac@example.ie" and a["ip"] for a in failed)


def test_audit_log_records_account_changes_deletions_and_hand_links(admin, fresh_db):
    from app.sources import FileMeta

    u = make_user(admin)
    assert admin.patch(f"/api/admin/users/{u['id']}", json={"name": "C", "role": "admin"}).status_code == 200
    assert admin.post(f"/api/admin/users/{u['id']}/password", json={"password": OWNER_PW + "x"}).status_code == 200
    assert admin.delete(f"/api/admin/users/{u['id']}").status_code == 200
    meta = FileMeta("local", 1, "x:inv.pdf", "inv.pdf", "application/pdf", "Docs", "", 10, "2026-05-01T00:00:00+00:00")
    doc = db.upsert_file_metadata(meta.as_dict())
    db.save_extraction(doc, {"doc_type": "supplier_invoice", "direction": "money_out", "treatment": "expense", "sign": 1, "counterparty": "Membrane Supplies",
                             "issue_date": "2026-05-01", "document_number": "M-1", "subtotal": 100, "total": 123, "net_amount": 100, "category": "materials_roofing",
                             "summary": "x", "flags": []}, "ollama/x")
    assert admin.patch(f"/api/documents/{doc}", json={"project": "Oak Drive (job 270)"}).status_code == 200
    assert admin.patch(f"/api/documents/{doc}", json={"summary": "a note"}).status_code == 200  # not a link: not logged
    assert admin.patch("/api/documents/bulk", json={"ids": [doc], "project": None, "client": "Harbour Homes"}).status_code == 200
    admin.post("/api/auth/logout")
    rows = admin.get("/api/admin/audit").json() if admin.get("/api/admin/me").json()["authenticated"] else []
    if not rows:  # signed out above: back in to read the log
        admin.post("/api/admin/login", json={"password": ADMIN_PW})
        rows = admin.get("/api/admin/audit").json()
    seq = [(r["action"], r["target"]) for r in reversed(rows)]
    want = [("user_created", "cormac@example.ie"), ("user_updated", "cormac@example.ie"), ("user_password_reset", "cormac@example.ie"), ("user_deleted", "cormac@example.ie"),
            ("document_linked", str(doc)), ("documents_linked", str(doc)), ("logout", None)]
    assert [s for s in seq if s in want] == want, seq
    link = next(r for r in rows if r["action"] == "document_linked")
    assert '"to": {"project": "Oak Drive (job 270)"}' in link["details"] and link["actor"] == "Admin" and link["at"]
    assert sum(1 for r in rows if r["action"] == "document_linked") == 1  # the summary edit was not a link


def test_security_headers_present(client):
    r = client.get("/")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "SAMEORIGIN"
    assert client.get("/healthz").headers["referrer-policy"] == "same-origin"
    assert client.get("/api/auth/me").headers["cache-control"] == "no-store"
    assert "strict-transport-security" not in r.headers  # only on https


def test_pages_and_assets_are_never_served_stale(client):
    """An upgraded server must not leave a browser running an old script against a new page."""
    for path in ("/", "/admin"):
        r = client.get(path)
        assert r.headers["cache-control"] == "no-cache"
        assert f"?v={main.ASSET_VERSION}" in r.text and "{{v}}" not in r.text
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"
    assert len(main.ASSET_VERSION) == 12


def test_api_docs_are_disabled(client):
    assert client.get("/docs").status_code == 404 and client.get("/openapi.json").status_code == 404


def test_secrets_encrypted_at_rest(admin, fresh_db, monkeypatch):
    monkeypatch.setenv("APP_SECRET_KEY", "a-long-random-operator-secret")
    crypto._reset_for_tests()
    try:
        assert crypto.is_enabled()
        admin.put("/api/admin/settings", json={"anthropic_api_key": "sk-ant-api03-" + "z" * 40})
        with db.connect() as conn:
            raw = conn.execute("SELECT value FROM settings WHERE key='anthropic_api_key'").fetchone()["value"]
        assert raw.startswith("enc:") and "zzzz" not in raw
        assert settings.get("anthropic_api_key") == "sk-ant-api03-" + "z" * 40
        assert admin.get("/api/admin/overview").json()["settings"]["secrets_encrypted"] is True
        admin.put("/api/admin/settings", json={"gemini_api_key": "AIzaSy" + "g" * 33})
        with db.connect() as conn:
            raw = conn.execute("SELECT value FROM settings WHERE key='gemini_api_key'").fetchone()["value"]
        assert raw.startswith("enc:") and "gggg" not in raw
        # Google tokens too
        sid = db.create_source("drive", "D")
        sources.save_token(sid, '{"token":"abc","scopes":[]}')
        assert db.get_source(sid)["token_json"].startswith("enc:")
        assert sources.token_info(db.get_source(sid))["token"] == "abc"
        # a different key cannot read it
        monkeypatch.setenv("APP_SECRET_KEY", "another-key")
        crypto._reset_for_tests()
        try:
            sources.token_info(db.get_source(sid))
        except RuntimeError as exc:
            assert "does not match" in str(exc)
        else:
            raise AssertionError("expected decrypt failure")
    finally:
        monkeypatch.delenv("APP_SECRET_KEY", raising=False)
        crypto._reset_for_tests()
        settings.set_many({"anthropic_api_key": "", "gemini_api_key": ""})


def test_backup_download(admin, fresh_db):
    r = admin.get("/api/admin/backup")
    assert r.status_code == 200 and r.content.startswith(b"SQLite format 3")
    assert "ledger-" in r.headers["content-disposition"]


def test_validation_limits(admin, fresh_db):
    assert admin.post("/api/ask", json={"question": "x" * 2001}).status_code == 422
    assert admin.post("/api/admin/sources", json={"kind": "drive", "name": "n" * 101}).status_code == 422
    assert admin.put("/api/admin/settings", json={"extract_model": "gpt-9"}).status_code == 400
    assert admin.put("/api/admin/settings", json={"concurrency": 99}).status_code == 422
    assert admin.patch("/api/documents/1", json={"doc_type": "nonsense"}).status_code in (400, 404)
    assert admin.get("/api/documents?limit=99999").status_code == 422


def test_local_roots_restriction(admin, fresh_db, tmp_path, monkeypatch):
    from app import config

    allowed = tmp_path / "allowed"; allowed.mkdir()
    outside = tmp_path / "outside"; outside.mkdir()
    monkeypatch.setattr(config, "LOCAL_ROOTS", [allowed.resolve()])
    assert admin.post("/api/admin/sources", json={"kind": "local", "name": "ok", "local_folder": str(allowed)}).status_code == 200
    r = admin.post("/api/admin/sources", json={"kind": "local", "name": "bad", "local_folder": str(outside)})
    assert r.status_code == 400 and "LOCAL_ROOTS" in r.json()["detail"]
