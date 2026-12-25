"""SQLite storage: settings, sources, documents and sync runs.

Tables
------
settings    key/value rows edited from the Admin screen (see settings.py).
sources     one row per Google Drive connection or local folder. ``token_json`` holds the (encrypted)
            Google OAuth token; ``drive_page_token`` is the cursor of Google's change feed used by
            the watcher for near-real-time sync.
documents   one row per file seen in a source. Lifecycle of ``status``:
              pending -> processing -> done | skipped | error, and ``removed`` once the file is no
              longer in the source. Only ``done`` rows take part in the dashboard numbers.
            ``overridden=1`` marks hand edits that must never be overwritten by a re-read.
sync_runs   one row per sync of one source, for the Sync log.
users       named sign-in accounts for the dashboard (and, with ``role='admin'``, the admin area).
            ``token_version`` is embedded in every session token; bumping it logs that person out of
            every browser (used when an admin resets their password or disables the account).

Concurrency
-----------
SQLite in WAL mode with a 30 s busy timeout. Every function opens its own short-lived connection
(``connect()``), which is what makes the thread pool in sync.py safe. Keep transactions short.

Debugging tips
--------------
* ``sqlite3 data/ledger.db "SELECT status, COUNT(*) FROM documents GROUP BY status"``
* A document stuck in ``processing`` means the process died mid-sync; the next sync picks it up again
  because ``needs_processing()`` only skips ``done``/``skipped`` rows.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,              -- drive | local
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    drive_folder_id TEXT,            -- limit a Drive source to one folder (and its sub-folders)
    local_folder TEXT,
    token_json TEXT,                 -- Google OAuth token (encrypted when APP_SECRET_KEY is set)
    account_email TEXT,
    created_at TEXT,
    last_sync_at TEXT,
    last_status TEXT,
    last_error TEXT,
    drive_page_token TEXT,           -- Google Drive changes.list cursor (watcher)
    last_change_check TEXT
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,            -- drive | local | demo
    source_ref INTEGER,              -- sources.id (NULL for demo)
    source_id TEXT NOT NULL,         -- Drive file id or local path
    name TEXT,
    mime TEXT,
    folder TEXT,
    web_link TEXT,
    size INTEGER,
    modified_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    processed_at TEXT,
    processed_modified_at TEXT,      -- modified_at at the time of the last read; differs => re-read
    model TEXT,
    doc_type TEXT,
    direction TEXT,
    treatment TEXT,
    sign INTEGER DEFAULT 0,
    counterparty TEXT,
    counterparty_role TEXT,
    document_number TEXT,
    issue_date TEXT,
    due_date TEXT,
    currency TEXT,
    subtotal REAL,
    vat_amount REAL,
    total REAL,
    net_amount REAL,
    amount_paid REAL,
    payment_status TEXT,
    category TEXT,
    project TEXT,
    summary TEXT,
    confidence REAL,
    flags TEXT,                      -- JSON list
    line_items TEXT,                 -- JSON list
    raw TEXT,                        -- JSON: the model's full answer
    overridden INTEGER NOT NULL DEFAULT 0,
    uploaded_by TEXT,                -- 'app' when the file was uploaded through the dashboard
    UNIQUE (source_ref, source_id)
);
CREATE INDEX IF NOT EXISTS idx_documents_issue_date ON documents(issue_date);
CREATE INDEX IF NOT EXISTS idx_documents_treatment ON documents(treatment);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);
CREATE INDEX IF NOT EXISTS idx_documents_source_ref ON documents(source_ref);
CREATE INDEX IF NOT EXISTS idx_documents_counterparty ON documents(counterparty);
CREATE INDEX IF NOT EXISTS idx_documents_number ON documents(document_number COLLATE NOCASE);  -- job_of_invoice, run once per file read
CREATE INDEX IF NOT EXISTS idx_documents_project ON documents(project);                         -- a job's document list
CREATE INDEX IF NOT EXISTS idx_documents_source_status ON documents(source_ref, status);       -- the source cards' counts, the text pass's to-do
CREATE TABLE IF NOT EXISTS document_text (          -- the text of a read file, kept so the text pass never fetches a file twice
    doc_id INTEGER PRIMARY KEY,
    text TEXT,
    saved_at TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (              -- who did what: sign-ins, account changes, deletions, hand links of invoices to jobs
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT,                                     -- the signed-in name or email, "admin" for the built-in password, "anonymous" before sign-in
    action TEXT NOT NULL,                           -- login, login_failed, lockout, logout, user_created, user_updated, user_password_reset, user_deleted, document_linked, source_deleted, ...
    target TEXT,                                    -- what it was done to (an email, a document id, a source name)
    details TEXT,                                   -- a short plain note or JSON
    ip TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log (at);
CREATE TABLE IF NOT EXISTS runtime (                -- what one process tells another: the sync's progress, the worker's heartbeat
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS worker_requests (        -- the web process's asks of the worker: sync, stop, references, re-read
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload TEXT,
    created_at TEXT NOT NULL,
    taken_at TEXT,
    done_at TEXT,
    result TEXT
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT,
    finished_at TEXT,
    source TEXT,
    source_ref INTEGER,
    source_name TEXT,
    force INTEGER DEFAULT 0,
    total INTEGER DEFAULT 0,
    processed INTEGER DEFAULT 0,
    skipped INTEGER DEFAULT 0,
    errors INTEGER DEFAULT 0,
    removed INTEGER DEFAULT 0,
    status TEXT,
    message TEXT,
    trigger TEXT                     -- manual | watch | schedule | upload | oauth
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,      -- lower-cased sign-in name
    name TEXT,
    role TEXT NOT NULL DEFAULT 'user',   -- user (dashboard) | admin (dashboard + admin area)
    password_hash TEXT NOT NULL,     -- <salt>$<pbkdf2>, see settings.hash_password()
    active INTEGER NOT NULL DEFAULT 1,
    token_version INTEGER NOT NULL DEFAULT 1,  -- bump to invalidate this user's sessions
    created_at TEXT,
    last_login_at TEXT
);
"""

DOC_COLUMNS = [
    "id", "source", "source_ref", "source_id", "name", "mime", "folder", "web_link", "size", "modified_at", "status",
    "error", "processed_at", "processed_modified_at", "model", "doc_type", "direction", "treatment", "sign",
    "counterparty", "counterparty_role", "document_number", "issue_date", "due_date", "currency", "subtotal",
    "vat_amount", "total", "net_amount", "amount_paid", "payment_status", "category", "project", "summary",
    "confidence", "flags", "line_items", "raw", "overridden", "uploaded_by", "text_refs",
]

# Columns added after the first release; init_db() adds any that are missing (SQLite has no ADD COLUMN IF NOT EXISTS).
_MIGRATIONS = {
    "sources": [("drive_page_token", "TEXT"), ("last_change_check", "TEXT"),
                # Microsoft 365 sources: the pasted link, its resolved location (JSON), tenant override, upload flag
                ("ms_link", "TEXT"), ("ms_location", "TEXT"), ("ms_tenant", "TEXT"), ("ms_upload", "INTEGER DEFAULT 0"),
                ("position", "INTEGER"),  # card / sync order (Admin ▲ ▼); NULL = after the positioned ones, by id
                ("last_change_found", "TEXT"),  # when the watcher last saw a change in this source (and started its sync)
                ("workbook_layout", "TEXT")],  # which workbook layout carries the revenue: auto / jobsheets / jobtable (app/jobtable.py)
    "documents": [("uploaded_by", "TEXT"), ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                  ("duplicate_of", "INTEGER"),  # a job-sheet invoice row that doubles an invoice document: counted once (app/dedupe.py)
                  ("text_refs", "TEXT"),  # job numbers / site codes found in the document's own text when it was read (app/jobs.py)
                  ("site_split", "TEXT"),  # JSON [{site, amount}] when one invoice covers several sites (textract.site_sections); "[]" = looked, one site
                  ("scan_version", "INTEGER"),  # which pass of the text scan (sync._scan_refs, SCAN_VERSION) last looked at the file
                  ("project_read", "TEXT"),  # the site the reader itself named, kept when app/jobs.py writes the job's name into project
                  ("client", "TEXT"),
                  ("split_note", "TEXT"),
                  ("not_trading", "INTEGER NOT NULL DEFAULT 0"),  # set by hand: not a trading cost (a property bought at auction, a personal item): on file, counted in no total
                  # a file the reader could not take for the moment (5xx, rate limit): when it is due another try, and how many pauses so far
                  ("retry_after", "TEXT"), ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                  ("template", "TEXT"),  # the supplier template that read the document (templates/suppliers.yaml)
                  ("overhead_group", "TEXT"), ("overhead_group_by", "TEXT"),  # an overhead's sub-group (app/overheads.py) and who set it: 'rules' or 'hand' (never overwritten)
                  ("template_from", "TEXT")],  # JSON {field: where the template took it from}, shown in the document panel  # why the text pass made no split by job of this invoice (jobs.line_split_why), shown as "Split?"  # the client set by hand when the job is not known: the client's "not yet on a job" bucket (app/analytics.py)
    "sync_runs": [("source_ref", "INTEGER"), ("source_name", "TEXT"), ("force", "INTEGER DEFAULT 0"), ("message", "TEXT"),
                  ("removed", "INTEGER DEFAULT 0"), ("trigger", "TEXT"), ("files", "TEXT")],
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Per-request statistics (set by the web layer's timing middleware, read by it afterwards): how many statements the
# request ran, how long the database took in all, and the slowest statement. Empty outside a request.
request_stats: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("db_request_stats", default=None)
_lock_waits: dict[str, float] = {"count": 0, "seconds": 0.0}  # statements that waited on another writer (busy), process-wide


class _TimedConnection(sqlite3.Connection):
    """sqlite3.Connection that counts and times every statement into ``request_stats`` when a request is being
    measured. A statement over 50 ms on a write (an UPDATE waiting for the sync's transaction) counts as a lock wait."""

    def _timed(self, method, sql, *args):
        stats = request_stats.get()
        t0 = time.perf_counter()
        try:
            return method(sql, *args)
        finally:
            dt = time.perf_counter() - t0
            if stats is not None:
                stats["queries"] = stats.get("queries", 0) + 1
                stats["db_seconds"] = stats.get("db_seconds", 0.0) + dt
                if dt > stats.get("slowest_seconds", 0.0):
                    stats["slowest_seconds"], stats["slowest_sql"] = dt, " ".join(str(sql).split())[:160]
            if dt > 0.05 and str(sql).lstrip()[:6].upper() in ("UPDATE", "INSERT", "DELETE", "COMMIT"):
                _lock_waits["count"] += 1; _lock_waits["seconds"] += dt
                if stats is not None:
                    stats["lock_waits"] = stats.get("lock_waits", 0) + 1

    def execute(self, sql, *args):  # type: ignore[override]
        return self._timed(super().execute, sql, *args)

    def executemany(self, sql, *args):  # type: ignore[override]
        return self._timed(super().executemany, sql, *args)


def lock_waits() -> dict[str, float]:
    """How many write statements waited on another writer since start-up, and for how long in all."""
    return dict(_lock_waits)


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """Short-lived connection with WAL + busy timeout; commits on success, rolls back on error."""
    conn = sqlite3.connect(config.DB_PATH, timeout=30, check_same_thread=False, factory=_TimedConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_TABLES = {"settings", "sources", "documents", "sync_runs", "documents_v1"}
# Columns that may be written through the **fields helpers. Anything else raises, so a bug can never
# turn a dict key into SQL.
_SOURCE_COLUMNS = {"name", "enabled", "drive_folder_id", "local_folder", "token_json", "account_email", "last_sync_at",
                   "last_status", "last_error", "drive_page_token", "last_change_check",
                   "ms_link", "ms_location", "ms_tenant", "ms_upload", "position", "last_change_found", "workbook_layout"}
_RUN_COLUMNS = {"finished_at", "total", "processed", "skipped", "errors", "removed", "status", "message", "files"}
_USER_COLUMNS = {"name", "role", "active", "password_hash"}
USER_ROLES = ("user", "admin")


def _assert_columns(fields: dict[str, Any], allowed: set[str]) -> None:
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"refusing to write unknown column(s): {sorted(bad)}")


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    if table not in _TABLES:
        raise ValueError(f"unknown table {table}")
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]  # nosec B608 - table whitelisted above


def init_db() -> None:
    """Create tables and apply in-place migrations. Safe to run at every start."""
    with connect() as conn:
        # v1 (single source, UNIQUE(source_id)) -> multi-source layout: rebuild the documents table.
        if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='documents'").fetchone():
            cols = _columns(conn, "documents")
            if "source_ref" not in cols:
                conn.execute("ALTER TABLE documents RENAME TO documents_v1")
                conn.executescript(SCHEMA)
                keep = [c for c in DOC_COLUMNS if c in cols]  # intersection of two code-defined lists
                conn.execute(f"INSERT INTO documents ({', '.join(keep)}) SELECT {', '.join(keep)} FROM documents_v1")  # nosec B608
                conn.execute("DROP TABLE documents_v1")
        conn.executescript(SCHEMA)
        for table, additions in _MIGRATIONS.items():  # table/column names are literals in _MIGRATIONS
            existing = _columns(conn, table)
            for col, decl in additions:
                if col not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")  # nosec B608
    reconcile_invoice_types()
    requeue_quota_failures()


def requeue_quota_failures() -> int:
    """A file left in error because a reader's quota was used up is not a failed file: it goes back to waiting, so
    the next sync reads it (the keys rest and take turns). Run at start-up. Returns the count."""
    with connect() as conn:
        n = conn.execute(
            "UPDATE documents SET status='pending', attempts=0, error='waiting: the reader''s quota was used up; the next sync tries again' "
            "WHERE status='error' AND (error LIKE '%quota%' OR error LIKE '%QuotaExhausted%' OR error LIKE '%RESOURCE_EXHAUSTED%')"
        ).rowcount
    if n:
        _touch()
    return n


def reconcile_invoice_types() -> int:
    """Stored invoices whose type contradicts the money's direction (a "sales invoice" the reader said is money out:
    a supplier's bill) get the type the money says, with a summary that reads right; hand-corrected rows and the
    workbook's own rows are left. Run at start-up so a deploy puts the pages right without a re-read. Returns the count."""
    with connect() as conn:
        n = conn.execute(
            "UPDATE documents SET doc_type='supplier_invoice', counterparty_role='supplier', "
            "summary='Invoice from ' || COALESCE(counterparty, 'the supplier') || ' to the company (the reader called it a sales invoice; the money goes out, so it is a cost).' "
            "WHERE doc_type='sales_invoice' AND direction='money_out' AND overridden=0 AND COALESCE(model, '') NOT IN ('jobsheet', 'jobtable', 'manual')"
        ).rowcount
        n += conn.execute(
            "UPDATE documents SET doc_type='sales_invoice', counterparty_role='customer', "
            "summary='Invoice issued by the company to ' || COALESCE(counterparty, 'the customer') || ' (the reader called it a supplier invoice; the money comes in).' "
            "WHERE doc_type='supplier_invoice' AND direction='money_in' AND overridden=0 AND COALESCE(model, '') NOT IN ('jobsheet', 'jobtable', 'manual')"
        ).rowcount
    if n:
        _touch()
    return n


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """sqlite3.Row -> dict, decoding the JSON columns."""
    if row is None:
        return None
    d = dict(row)
    for key in ("flags", "line_items", "raw", "template_from"):
        if d.get(key):
            try:
                d[key] = json.loads(d[key])
            except (TypeError, ValueError):
                pass
    return d


# ---------------------------------------------------------------- sources


def create_source(kind: str, name: str, drive_folder_id: str | None = None, local_folder: str | None = None,
                  ms_link: str | None = None, ms_tenant: str | None = None, ms_upload: bool = False) -> int:
    """Insert a source row. Cloud kinds (drive, m365) start as ``not_connected`` until OAuth completes."""
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO sources (kind, name, enabled, drive_folder_id, local_folder, ms_link, ms_tenant, ms_upload, created_at, last_status)
               VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?)""",
            (kind, name, drive_folder_id or None, local_folder or None, ms_link or None, ms_tenant or None, 1 if ms_upload else 0,
             now_iso(), "ready" if kind == "local" else "not_connected"),
        )
        return int(cur.lastrowid)


def update_source(source_id: int, **fields: Any) -> None:
    """Update whitelisted columns; callers pass already-encrypted token_json."""
    if not fields:
        return
    _assert_columns(fields, _SOURCE_COLUMNS)
    sets = ", ".join(f"{k}=?" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE sources SET {sets} WHERE id=?", (*fields.values(), source_id))  # nosec B608 - names whitelisted, values bound


def move_source(source_id: int, direction: int) -> bool:
    """Move a source one place up (-1) or down (+1) in the card / sync order. False when it is already at that end."""
    with connect() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM sources ORDER BY position IS NULL, position, id").fetchall()]
        if source_id not in ids:
            return False
        i = ids.index(source_id)
        j = i + direction
        if j < 0 or j >= len(ids):
            return False
        ids[i], ids[j] = ids[j], ids[i]
        for pos, sid in enumerate(ids):  # positions are rewritten for every row, so the order is total from now on
            conn.execute("UPDATE sources SET position=? WHERE id=?", (pos, sid))
    return True


def get_source(source_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
    return dict(row) if row else None


def list_sources(include_secrets: bool = False) -> list[dict[str, Any]]:
    """Sources with document counts. ``connected`` = local, or a Drive with a stored token."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT s.*,
                      (SELECT COUNT(*) FROM documents d WHERE d.source_ref = s.id AND d.status != 'removed') AS doc_count,
                      (SELECT COUNT(*) FROM documents d WHERE d.source_ref = s.id AND d.status='done') AS done_count,
                      (SELECT COUNT(*) FROM documents d WHERE d.source_ref = s.id AND d.status='error') AS error_count,
                      (SELECT COUNT(*) FROM documents d WHERE d.source_ref = s.id AND d.status='skipped') AS skipped_count,
                      (SELECT COUNT(*) FROM documents d WHERE d.source_ref = s.id AND d.status IN ('pending', 'processing')) AS waiting_count,
                      (SELECT COUNT(*) FROM documents d WHERE d.source_ref = s.id AND d.status = 'pending' AND d.retry_after IS NOT NULL) AS retry_waiting_count,
                      (SELECT MIN(d.retry_after) FROM documents d WHERE d.source_ref = s.id AND d.status = 'pending' AND d.retry_after IS NOT NULL) AS retry_next,
                      (SELECT COUNT(*) FROM documents d WHERE d.source_ref = s.id AND d.status = 'done' AND (d.text_refs IS NULL OR d.site_split IS NULL OR COALESCE(d.scan_version, 0) < __SCAN__) AND d.model != 'manual' AND d.source_id NOT LIKE '%#sheet:%') AS refs_pending_count
               FROM sources s ORDER BY s.position IS NULL, s.position, s.id""".replace("__SCAN__", str(SCAN_VERSION))  # the card order is the sync order (sync.start)
        ).fetchall()
        # the last run of each source, for the card's "100% complete · N read · finished at" line
        last = {r["source_ref"]: dict(r) for r in conn.execute(
            "SELECT * FROM sync_runs WHERE id IN (SELECT MAX(id) FROM sync_runs WHERE source_ref IS NOT NULL GROUP BY source_ref)"
        ).fetchall()}
    out = []
    for r in rows:
        d = dict(r)
        d["connected"] = d["kind"] == "local" or bool(d.get("token_json"))
        if not include_secrets:
            d.pop("token_json", None)
        run = last.get(d["id"])
        if run:
            try:
                files = json.loads(run.get("files") or "[]")
            except ValueError:
                files = []
            d["last_run"] = {k: run.get(k) for k in ("started_at", "finished_at", "status", "trigger", "total", "processed", "skipped", "errors", "removed", "message")}
            d["last_run"]["files"] = files
        else:
            d["last_run"] = None
        d["error_reasons"] = error_reasons(d["id"]) if (d.get("error_count") or d.get("skipped_count")) else []
        out.append(d)
    return out


def delete_source(source_id: int) -> int:
    """Remove a source and all of its documents; returns the number of documents deleted."""
    with connect() as conn:
        n = conn.execute("DELETE FROM documents WHERE source_ref=?", (source_id,)).rowcount
        conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
    _touch()
    return n


# ---------------------------------------------------------------- users


def _user_public(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """Row -> dict without the password hash (what the API returns)."""
    if row is None:
        return None
    d = dict(row)
    d.pop("password_hash", None)
    d["active"] = bool(d.get("active"))
    return d


def create_user(email: str, name: str, role: str, password_hash: str) -> int:
    """Insert an account. Raises ValueError when the email is already taken or the role is unknown."""
    if role not in USER_ROLES:
        raise ValueError(f"unknown role {role!r}")
    try:
        with connect() as conn:
            cur = conn.execute(
                "INSERT INTO users (email, name, role, password_hash, active, token_version, created_at) VALUES (?, ?, ?, ?, 1, 1, ?)",
                (email.strip().lower(), name.strip(), role, password_hash, now_iso()),
            )
            return int(cur.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise ValueError("an account with this email already exists") from exc


def get_user(user_id: int, with_hash: bool = False) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return (dict(row) if row else None) if with_hash else _user_public(row)


def get_user_by_email(email: str) -> dict[str, Any] | None:
    """Full row (including ``password_hash``) for the login check."""
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
    return dict(row) if row else None


def list_users() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY role DESC, lower(name), email").fetchall()
    return [_user_public(r) for r in rows]  # type: ignore[misc]


def update_user(user_id: int, **fields: Any) -> None:
    """Update whitelisted columns (name, role, active, password_hash)."""
    if not fields:
        return
    _assert_columns(fields, _USER_COLUMNS)
    if "role" in fields and fields["role"] not in USER_ROLES:
        raise ValueError(f"unknown role {fields['role']!r}")
    if "active" in fields:
        fields["active"] = 1 if fields["active"] else 0
    sets = ", ".join(f"{k}=?" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE users SET {sets} WHERE id=?", (*fields.values(), user_id))  # nosec B608 - names whitelisted


def bump_user_token(user_id: int) -> None:
    """Invalidate every session of this user (password reset, disable)."""
    with connect() as conn:
        conn.execute("UPDATE users SET token_version = token_version + 1 WHERE id=?", (user_id,))


def touch_user_login(user_id: int) -> None:
    with connect() as conn:
        conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (now_iso(), user_id))


def delete_user(user_id: int) -> bool:
    with connect() as conn:
        return conn.execute("DELETE FROM users WHERE id=?", (user_id,)).rowcount > 0


def count_users() -> int:
    with connect() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


# ---------------------------------------------------------------- documents


def upsert_file_metadata(meta: dict[str, Any]) -> int:
    """Insert a new file row or refresh name/size/modified_at of a known one. Returns the document id.
    A file that re-appears after being marked ``removed`` goes back to ``pending``."""
    with connect() as conn:
        row = conn.execute(
            "SELECT id, status FROM documents WHERE source_id = ? AND source_ref IS ?", (meta["source_id"], meta.get("source_ref")),
        ).fetchone()
        if row is None:
            cur = conn.execute(
                """INSERT INTO documents (source, source_ref, source_id, name, mime, folder, web_link, size, modified_at, status, uploaded_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (
                    meta["source"], meta.get("source_ref"), meta["source_id"], meta["name"], meta["mime"],
                    meta.get("folder"), meta.get("web_link"), meta.get("size"), meta.get("modified_at"), meta.get("uploaded_by"),
                ),
            )
            return int(cur.lastrowid)
        conn.execute(
            # a type found from the file's own bytes (set_mime) outlives a listing that still serves the generic type
            "UPDATE documents SET name=?, mime=CASE WHEN ? LIKE '%octet%' OR ?='' THEN COALESCE(mime, ?) ELSE ? END, folder=?, web_link=?, size=?, modified_at=?, "
            "status=CASE WHEN status='removed' THEN 'pending' ELSE status END WHERE id=?",
            (meta["name"], meta["mime"], meta["mime"], meta["mime"], meta["mime"], meta.get("folder"), meta.get("web_link"), meta.get("size"), meta.get("modified_at"), row["id"]),
        )
        return int(row["id"])


def mark_missing(source_ref: int, present_source_ids: set[str]) -> int:
    """After a full listing: flag documents of this source that are no longer in it. Returns the count."""
    with connect() as conn:
        rows = conn.execute("SELECT id, source_id FROM documents WHERE source_ref=? AND status != 'removed'", (source_ref,)).fetchall()
        # a sheet document ("<file>#sheet:<name>") lives as long as its workbook is listed
        gone = [r["id"] for r in rows if r["source_id"].partition(SHEET_SEP)[0] not in present_source_ids]
        for doc_id in gone:
            conn.execute("UPDATE documents SET status='removed', error='file no longer in source' WHERE id=?", (doc_id,))
    if gone:
        _touch()
    return len(gone)


def remove_missing_sheets(source_ref: int, file_source_id: str, present_sheet_ids: set[str]) -> int:
    """Sheet documents of a workbook whose sheet is no longer in it are marked removed. Returns the count."""
    with connect() as conn:
        rows = conn.execute("SELECT id, source_id FROM documents WHERE source_ref=? AND source_id LIKE ? AND status != 'removed'",
                            (source_ref, file_source_id + SHEET_SEP + "%")).fetchall()
        gone = [r["id"] for r in rows if r["source_id"] not in present_sheet_ids]
        for doc_id in gone:
            conn.execute("UPDATE documents SET status='removed', error='sheet no longer in the workbook' WHERE id=?", (doc_id,))
    if gone:
        _touch()
    return len(gone)


def source_has_job_sheets(source_ref: int | None) -> bool:
    """Whether the source holds any JOB SUMMARY sheet read as such (the other workbook layout)."""
    with connect() as conn:
        row = conn.execute("SELECT 1 FROM documents WHERE source_ref=? AND model='jobsheet' AND status != 'removed' LIMIT 1", (source_ref,)).fetchone()
    return row is not None


def reset_workbooks_read_by_old_parser(version: int) -> int:
    """A workbook whose turnover tables were written by an older parser goes back to pending, so the next sync walks
    it again and rewrites every row with the current parser (hand-corrected rows stay). Returns how many workbooks."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT source_ref, source_id, raw FROM documents WHERE model='jobtable' AND status='done' AND source_id LIKE ? AND source_id NOT LIKE ?",
            ("%" + SHEET_SEP + "%", "%#row:%"),
        ).fetchall()
        stale: set[tuple[int, str]] = set()
        for r in rows:
            try:
                raw = json.loads(r["raw"] or "{}")
            except ValueError:
                raw = {}
            if raw.get("from") == "turnover table" and raw.get("parser") != version:
                stale.add((r["source_ref"], r["source_id"].split(SHEET_SEP, 1)[0]))
        n = 0
        for src, sid in stale:
            n += conn.execute("UPDATE documents SET status='pending', error=NULL, attempts=0 WHERE source_ref=? AND source_id=? AND status='split'", (src, sid)).rowcount
    return n


def reset_workbook_rows(source_ref: int) -> int:
    """After the owner changes a source's workbook layout: every workbook row and sheet document of the source goes
    back to pending so the next sync walks the workbooks again under the new rule (hand-corrected rows stay)."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE documents SET status='pending', error=NULL, attempts=0 WHERE source_ref=? AND overridden=0 AND status NOT IN ('removed', 'pending')"
            " AND (status='split' OR source_id LIKE ?)",
            (source_ref, "%" + SHEET_SEP + "%"),
        )
        n = cur.rowcount
    if n:
        _touch()
    return n


def mark_split(doc_id: int, sheets: int, detail: str = "") -> None:
    """The workbook row of a file read sheet by sheet: holds no figures itself, points at its sheet documents.
    ``detail`` says what the sheets were (job summaries, invoices found) so the owner can check nothing was missed."""
    with connect() as conn:
        conn.execute(
            "UPDATE documents SET status='split', error=?, attempts=0, processed_at=?, processed_modified_at=modified_at WHERE id=?",
            (f"workbook read as {sheets} separate sheets (one document each, listed under this file's name)" + (f": {detail}" if detail else ""),
             now_iso(), doc_id),
        )
    _touch()


def needs_processing(doc_id: int, force: bool = False, retry_prefix: str | tuple[str, ...] | None = None,
                     retry_errors: tuple[str, ...] | None = None) -> bool:
    """Decide whether a file must be (re-)read. Hand-edited documents are never re-read automatically.

    ``retry_prefix``: a skipped file whose reason starts with one of these is read again (photos / scans
    skipped by a text-only reader once vision is available; types the app has since learnt to read).
    ``retry_errors``: a file in error whose error starts with one of these is read again even after the sync gave up
    on it (the small reader's own failures, once a fallback reader that can take the file is usable)."""
    if isinstance(retry_prefix, str):
        retry_prefix = (retry_prefix,)
    with connect() as conn:
        row = conn.execute(
            "SELECT status, error, modified_at, processed_modified_at, overridden, attempts, retry_after FROM documents WHERE id=?", (doc_id,)
        ).fetchone()
    if row is None:
        return False
    if row["overridden"]:
        return False
    if force:
        return True
    if row["status"] == "pending" and row["retry_after"] and row["retry_after"] > now_iso():
        return False  # waiting to retry: the pause after a busy reader has not passed yet
    if row["status"] == "skipped" and retry_prefix and (row["error"] or "").startswith(tuple(retry_prefix)):
        return True
    if row["status"] == "error" and retry_errors and (row["error"] or "").startswith(tuple(retry_errors)):
        return True  # the small reader failed on it; a fallback reader can take it now
    if row["status"] == "skipped" and (row["error"] or "").startswith(TOO_SLOW_PREFIX) and (row["attempts"] or 0) < MAX_ATTEMPTS:
        return True  # the model ran out of time on it: worth another go (less queue, no model swap), up to MAX_ATTEMPTS
    if row["status"] == "split" and ": " not in (row["error"] or ""):
        return True  # split before the job-sheet parser existed (no detail in the note): walk its sheets again once
    if row["status"] in ("done", "skipped", "split") and row["processed_modified_at"] == row["modified_at"]:
        return False
    if row["status"] == "error" and (row["attempts"] or 0) >= MAX_ATTEMPTS and row["processed_modified_at"] == row["modified_at"]:
        return False  # tried enough: rests as an error until the file changes, a Full re-read, Re-read or a hand entry
    return True


MAX_ATTEMPTS = 3  # automatic reads of a failing file before the sync leaves it alone


def documents_without_refs(source_ref: int, limit: int = 100000, scan_version: int = 1) -> list[dict[str, Any]]:
    """The read documents of a source whose own text was never searched for a job reference (read before the search
    existed): what the scan needs to fetch the file again. Sheet rows and hand-entered figures are not files."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, source, source_ref, source_id, name, mime, folder, web_link, size, modified_at, treatment, total, subtotal, vat_amount, net_amount, flags, overridden, "
            "category, counterparty, summary, doc_type, direction, counterparty_role, document_number, sign, raw, issue_date, due_date FROM documents "
            "WHERE source_ref=? AND status='done' AND (text_refs IS NULL OR site_split IS NULL OR COALESCE(scan_version, 0) < ?) AND model != ? AND source != 'demo' AND source_id NOT LIKE ? "
            "ORDER BY modified_at DESC LIMIT ?",
            (source_ref, scan_version, MANUAL_MODEL, "%" + SHEET_SEP + "%", limit),
        ).fetchall()
        return [dict(r) for r in rows]


def stale_scan_count(source_ref: int, scan_version: int) -> int:
    """How many read documents of a source were last judged by an older text pass (the rules changed since): the
    backfill that must run before the reader reads anything new."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM documents WHERE source_ref=? AND status='done' AND text_refs IS NOT NULL AND COALESCE(scan_version, 0) < ? "
            "AND model != ? AND source != 'demo' AND source_id NOT LIKE ?",
            (source_ref, scan_version, MANUAL_MODEL, "%" + SHEET_SEP + "%"),
        ).fetchone()
        return int(row[0] or 0)


def set_text_refs(doc_id: int, refs: str, site_split: list[dict[str, Any]] | None = None, scan_version: int = 1, split_note: str | None = None) -> None:
    """The job references found in the document's own text ("" when none), the sites it covers, and when no split
    was made, why: scanned, whatever was found. A hand-corrected row keeps its project but gets the references too."""
    with connect() as conn:
        conn.execute("UPDATE documents SET text_refs=?, site_split=?, scan_version=?, split_note=? WHERE id=?",
                     (refs, json.dumps(site_split or []), scan_version, split_note if not site_split else None, doc_id))
    _touch()  # the pages poll the ledger's version: a pass that places invoices must show


def apply_template(doc_id: int, fields: dict[str, Any]) -> bool:
    """A stored document read again with its supplier's template (templates.apply over the stored row): type,
    supplier, number, date, figures, category, job reference, client and the template's trail written; a
    hand-corrected row is left. Returns whether written."""
    with connect() as conn:
        row = conn.execute("SELECT overridden, client FROM documents WHERE id=?", (doc_id,)).fetchone()
        if row is None or row["overridden"]:
            return False
        conn.execute(
            """UPDATE documents SET doc_type=?, direction=?, treatment=?, sign=?, counterparty=?, counterparty_role=?, document_number=?,
                      issue_date=COALESCE(?, issue_date), subtotal=?, vat_amount=?, total=?, net_amount=?, category=?, project=?, project_read=?,
                      client=COALESCE(client, ?), flags=?, template=?, template_from=?, site_split=CASE WHEN ? IS NULL THEN site_split ELSE ? END,
                      overhead_group=CASE WHEN overhead_group_by='hand' THEN overhead_group ELSE ? END,
                      overhead_group_by=CASE WHEN overhead_group_by='hand' THEN 'hand' WHEN ? IS NULL THEN NULL ELSE 'rules' END
               WHERE id=?""",
            (fields.get("doc_type"), fields.get("direction"), fields.get("treatment"), fields.get("sign", 0), fields.get("counterparty"), fields.get("counterparty_role"),
             fields.get("document_number"), fields.get("issue_date"), fields.get("subtotal"), fields.get("vat_amount"), fields.get("total"),
             fields.get("net_amount") if fields.get("net_amount") is not None else fields.get("subtotal"), fields.get("category"), fields.get("project"), fields.get("project"),
             fields.get("client"), json.dumps(fields.get("flags") or []), fields.get("template"), json.dumps(fields.get("template_from") or {}),
             json.dumps(fields["site_split"]) if fields.get("site_split") else None, json.dumps(fields["site_split"]) if fields.get("site_split") else None,
             fields.get("overhead_group"), fields.get("overhead_group"), doc_id))
    _touch()
    return True


def set_overhead_group(doc_id: int, group: str | None, by: str) -> bool:
    """An overhead's sub-group: by ``'hand'`` always written (and kept from then on); by ``'rules'`` only where no hand
    set one. Returns whether written."""
    with connect() as conn:
        row = conn.execute("SELECT overhead_group_by FROM documents WHERE id=?", (doc_id,)).fetchone()
        if row is None or (by != "hand" and row["overhead_group_by"] == "hand"):
            return False
        conn.execute("UPDATE documents SET overhead_group=?, overhead_group_by=? WHERE id=?", (group, by, doc_id))  # a hand that cleared the group is a hand too: the rules stay away
    _touch()
    return True


def overhead_documents() -> list[dict[str, Any]]:
    """The read overhead documents with what app/overheads.py needs to give each its group."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, name, counterparty, summary, raw, overhead_group, overhead_group_by FROM documents WHERE status='done' AND category='overhead'"
        ).fetchall()
        return [dict(r) for r in rows]


def template_counts() -> dict[str, int]:
    """{template id: documents read with it}."""
    with connect() as conn:
        return {r["template"]: r["n"] for r in conn.execute("SELECT template, COUNT(*) AS n FROM documents WHERE template IS NOT NULL GROUP BY template").fetchall()}


def job_of_invoice(supplier: str, number: str) -> str | None:
    """The job of a stored invoice by its number, from the same supplier: the job a credit memo credits."""
    from . import jobs  # lazy: jobs imports db

    with connect() as conn:
        rows = conn.execute("SELECT project, counterparty FROM documents WHERE status='done' AND document_number=? COLLATE NOCASE AND project IS NOT NULL", (number,)).fetchall()
    want = jobs.canon_supplier(supplier)
    for r in rows:
        if not want or jobs.canon_supplier(r["counterparty"]) == want:
            return r["project"]
    return None


def mark_all_scan_stale() -> int:
    """The next text pass reads every money document again (the place words changed: the split of every sheet may
    change). Hand-corrected rows are left. Returns how many."""
    with connect() as conn:
        cur = conn.execute("UPDATE documents SET scan_version=0 WHERE status='done' AND overridden=0 AND treatment IN ('expense', 'revenue')")
        n = cur.rowcount
    _touch()
    return n


def mark_scan_stale(client: str | None, template_ids: list[str]) -> int:
    """The next text pass reads these documents again (scan_version 0): a client's documents and those read with the
    templates named — after the unit → job map changed. Hand-corrected rows are left. Returns how many."""
    with connect() as conn:
        marks = ["template IN (" + ",".join("?" * len(template_ids)) + ")"] if template_ids else []
        vals: list[Any] = list(template_ids)
        if client:
            marks.append("client=?")
            vals.append(client)
        if not marks:
            return 0
        cur = conn.execute("UPDATE documents SET scan_version=0 WHERE status='done' AND overridden=0 AND (" + " OR ".join(marks) + ")", vals)  # nosec B608 - placeholders only
        n = cur.rowcount
    _touch()
    return n


def set_type(doc_id: int, fields: dict[str, Any], flag: str) -> bool:
    """A stored document's type, direction, treatment, sign, role, summary and figures as a text guard decided
    (quote → invoice); a hand-corrected row is left. Returns whether written."""
    with connect() as conn:
        row = conn.execute("SELECT overridden, flags FROM documents WHERE id=?", (doc_id,)).fetchone()
        if row is None or row["overridden"]:
            return False
        try:
            flags = json.loads(row["flags"] or "[]")
        except ValueError:
            flags = []
        new_flags = [f for f in flags if f != flag and f not in ("supplier_unknown", "needs_review", "statement_not_invoice")] + [flag] + [f for f in (fields.get("flags") or []) if f in ("supplier_unknown", "needs_review", "statement_not_invoice", "supplier_from_text", "figure_huge")]
        conn.execute(
            "UPDATE documents SET doc_type=?, direction=?, treatment=?, sign=?, counterparty=?, counterparty_role=?, document_number=?, summary=?, subtotal=?, vat_amount=?, total=?, net_amount=?, flags=? WHERE id=?",
            (fields.get("doc_type"), fields.get("direction"), fields.get("treatment"), fields.get("sign", 0), fields.get("counterparty"), fields.get("counterparty_role"), fields.get("document_number"), fields.get("summary"),
             fields.get("subtotal"), fields.get("vat_amount"), fields.get("total"), fields.get("net_amount"), json.dumps(new_flags), doc_id),
        )
    _touch()
    return True


def set_category(doc_id: int, category: str, flag: str) -> bool:
    """A cost's category told by its text (sync's scan over files read before); a hand-corrected row is left."""
    with connect() as conn:
        row = conn.execute("SELECT overridden, flags FROM documents WHERE id=?", (doc_id,)).fetchone()
        if row is None or row["overridden"]:
            return False
        try:
            flags = json.loads(row["flags"] or "[]")
        except ValueError:
            flags = []
        conn.execute("UPDATE documents SET category=?, flags=? WHERE id=?", (category, json.dumps([f for f in flags if f != flag] + [flag]), doc_id))
    _touch()
    return True


def apply_text_total(doc_id: int, fields: dict[str, Any]) -> bool:
    """A stored invoice whose figures the invoice's own total line corrects (extract.apply_text_total on the stored
    row): the new net, VAT, total and flags are written; a hand-corrected row is left. Returns whether written."""
    with connect() as conn:
        row = conn.execute("SELECT overridden FROM documents WHERE id=?", (doc_id,)).fetchone()
        if row is None or row["overridden"]:
            return False
        conn.execute("UPDATE documents SET subtotal=?, vat_amount=?, total=?, net_amount=?, flags=? WHERE id=?",
                     (fields.get("subtotal"), fields.get("vat_amount"), fields.get("total"), fields.get("net_amount") if fields.get("net_amount") is not None else fields.get("subtotal"),
                      json.dumps(fields.get("flags") or []), doc_id))
    _touch()
    return True


def error_reasons(source_ref: int, limit: int = 6) -> list[dict[str, Any]]:
    """Why the files of a source could not be read, grouped: [{reason, count}], the commonest first. The reason is the
    start of the error text (the part before any file-specific detail)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT substr(COALESCE(error, '(no reason recorded)'), 1, 90) AS reason, COUNT(*) AS count FROM documents "
            "WHERE source_ref=? AND status IN ('error', 'skipped') GROUP BY reason ORDER BY count DESC, reason LIMIT ?",
            (source_ref, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def set_status(doc_id: int, status: str, error: str | None = None) -> None:
    with connect() as conn:
        conn.execute("UPDATE documents SET status=?, error=? WHERE id=?", (status, error, doc_id))


def mark_error(doc_id: int, message: str) -> int:
    """Record a failed read and count the attempt. From MAX_ATTEMPTS on the message says the sync has given up on
    it (until the file changes or someone acts on it) so the same file cannot cost every run minutes. Returns attempts."""
    with connect() as conn:
        attempts = (conn.execute("SELECT attempts FROM documents WHERE id=?", (doc_id,)).fetchone() or {"attempts": 0})["attempts"] or 0
        attempts += 1
        if attempts >= MAX_ATTEMPTS:
            message = f"{message[:380]} — gave up after {attempts} attempts; enter the figures by hand or use Re-read"
        conn.execute(
            "UPDATE documents SET status='error', error=?, attempts=?, retry_after=NULL, retry_count=0, processed_at=?, processed_modified_at=modified_at WHERE id=?",
            (message[:500], attempts, now_iso(), doc_id),
        )
    return attempts


def reset_stuck_processing() -> int:
    """At start-up: rows left 'processing' by a restart mid-sync go back to pending (the next sync reads them)."""
    with connect() as conn:
        n = conn.execute("UPDATE documents SET status='pending' WHERE status='processing'").rowcount
    return n


TOO_SLOW_PREFIX = "reader too slow"  # ollama.TooSlow reasons start with this; such skips are retried up to MAX_ATTEMPTS


RETRY_MINUTES = (1, 5, 15, 60)  # the pauses before a file a busy reader could not take is tried again; the last one repeats
WAITING_PREFIX = "waiting to retry:"


def set_waiting(doc_id: int, message: str) -> str:
    """The reader was busy or over its limit (a 5xx, a rate limit): the file goes back to pending with the next pause of
    ``RETRY_MINUTES`` before the sync looks at it again. Not an error, no attempt counted. Returns the note stored."""
    from datetime import timedelta

    with connect() as conn:
        row = conn.execute("SELECT retry_count FROM documents WHERE id=?", (doc_id,)).fetchone()
        n = (row["retry_count"] if row else 0) or 0
        minutes = RETRY_MINUTES[min(n, len(RETRY_MINUTES) - 1)]
        due = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(timespec="seconds")
        note = f"{WAITING_PREFIX} {message[:300]} — next try in {minutes} min"
        conn.execute("UPDATE documents SET status='pending', error=?, retry_after=?, retry_count=? WHERE id=?", (note[:500], due, n + 1, doc_id))
    return note


_TEMPORARY_ERROR_SQL = ("(error LIKE '%Gemini API 5__:%' OR error LIKE '%UNAVAILABLE%' OR error LIKE '%Gemini API 429%' "
                        "OR error LIKE '%QuotaExhausted%' OR error LIKE '%RESOURCE_EXHAUSTED%' OR error LIKE '%quota%')")


def requeue_temporary_errors() -> int:
    """Files an older build put in error because the reader was busy or over its limit are not failed files: back to
    pending and due another try now. Run at start-up. Returns the count."""
    with connect() as conn:
        cur = conn.execute(
            f"UPDATE documents SET status='pending', error=? || ' ' || substr(error, 1, 300), retry_after=?, retry_count=0, attempts=0 "  # nosec B608 - constant fragment
            f"WHERE status='error' AND overridden=0 AND {_TEMPORARY_ERROR_SQL}",
            (WAITING_PREFIX, now_iso()),
        )
        return cur.rowcount


def retry_now(source_ref: int | None = None) -> int:
    """Every file waiting for another try is made due now (Admin → "retry now"). Returns the count."""
    with connect() as conn:
        sql, vals = "UPDATE documents SET retry_after=? WHERE status='pending' AND retry_after IS NOT NULL", [now_iso()]
        if source_ref is not None:
            sql += " AND source_ref=?"; vals.append(source_ref)
        return conn.execute(sql, vals).rowcount


def sources_with_due_retries() -> list[int]:
    """The enabled sources with a file whose pause has passed: the scheduler syncs them (trigger "retry")."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT d.source_ref FROM documents d JOIN sources s ON s.id = d.source_ref "
            "WHERE s.enabled = 1 AND d.status='pending' AND d.retry_after IS NOT NULL AND d.retry_after <= ?", (now_iso(),)
        ).fetchall()
        return [r["source_ref"] for r in rows]


def set_mime(doc_id: int, mime: str) -> None:
    """The type found from the file's own bytes, kept so previews and re-reads know what the file is."""
    with connect() as conn:
        conn.execute("UPDATE documents SET mime=? WHERE id=?", (mime, doc_id))


def mark_skipped(doc_id: int, reason: str, count: bool = False) -> int:
    """Skip a file with the reason. ``count`` (a model that did not finish in time) counts the attempt like an
    error, so the next syncs try it again a couple of times — the queue or a model swap may have been the cause —
    and then leave it alone. Returns the attempts."""
    with connect() as conn:
        attempts = 0
        if count:
            attempts = ((conn.execute("SELECT attempts FROM documents WHERE id=?", (doc_id,)).fetchone() or {"attempts": 0})["attempts"] or 0) + 1
            if attempts >= MAX_ATTEMPTS:
                reason = f"{reason[:380]} — gave up after {attempts} attempts; enter the figures by hand or use Re-read"
        conn.execute(
            "UPDATE documents SET status='skipped', error=?, attempts=?, retry_after=NULL, retry_count=0, processed_at=?, processed_modified_at=modified_at WHERE id=?",
            (reason[:500], attempts, now_iso(), doc_id),
        )
    return attempts


def save_extraction(doc_id: int, fields: dict[str, Any], model: str) -> None:
    """Persist the model's answer (already passed through extract.derive)."""
    with connect() as conn:
        conn.execute(
            """UPDATE documents SET
                status='done', error=NULL, attempts=0, retry_after=NULL, retry_count=0, processed_at=?, processed_modified_at=modified_at, model=?,
                doc_type=?, direction=?, treatment=?, sign=?, counterparty=?, counterparty_role=?,
                document_number=?, issue_date=?, due_date=?, currency=?, subtotal=?, vat_amount=?, total=?,
                net_amount=?, amount_paid=?, payment_status=?, category=?, project=?, summary=?, confidence=?,
                flags=?, line_items=?, raw=?, text_refs=?, site_split=?, template=?, template_from=?,
                overhead_group=CASE WHEN overhead_group_by='hand' THEN overhead_group ELSE ? END,
                overhead_group_by=CASE WHEN overhead_group_by='hand' THEN 'hand' WHEN ? IS NULL THEN NULL ELSE 'rules' END
               WHERE id=?""",
            (
                now_iso(), model,
                fields.get("doc_type"), fields.get("direction"), fields.get("treatment"), fields.get("sign", 0),
                fields.get("counterparty"), fields.get("counterparty_role"), fields.get("document_number"),
                fields.get("issue_date"), fields.get("due_date"), fields.get("currency"), fields.get("subtotal"),
                fields.get("vat_amount"), fields.get("total"), fields.get("net_amount"), fields.get("amount_paid"),
                fields.get("payment_status"), fields.get("category"), fields.get("project"), fields.get("summary"),
                fields.get("confidence"), json.dumps(fields.get("flags") or []),
                json.dumps(fields.get("line_items") or []), json.dumps(fields.get("raw") or {}), fields.get("text_refs") if "text_refs" in fields else None,
                json.dumps(fields.get("site_split") or []) if "site_split" in fields else None,
                fields.get("template"), json.dumps(fields.get("template_from")) if fields.get("template_from") else None,
                fields.get("overhead_group"), fields.get("overhead_group"),
                doc_id,
            ),
        )


EDITABLE_FIELDS = {
    "doc_type", "direction", "counterparty", "counterparty_role", "document_number", "issue_date", "due_date",
    "currency", "subtotal", "vat_amount", "total", "amount_paid", "payment_status", "category", "project", "summary", "client",
    "duplicate_of",  # set by hand: this document doubles another (counted once); null by hand: it is its own invoice, whatever the rule says
    "not_trading",  # set by hand: not a trading cost, counted in no total; cleared by hand: counts again
}


MANUAL_MODEL = "manual"  # ``documents.model`` for figures typed in by a person (a file no reader could read)
SCAN_VERSION = 21  # the text pass the source cards count stale rows against: kept equal to sync.SCAN_VERSION (a test checks)
SHEET_SEP = "#sheet:"  # source_id of a sheet document = "<file id>#sheet:<sheet name>" (textract.sheet_ref / split_ref)


def update_document(doc_id: int, patch: dict[str, Any], derived: dict[str, Any]) -> None:
    """Apply a hand edit. Only EDITABLE_FIELDS are accepted; treatment/sign/net are recomputed by the caller.

    Works on a read document (a correction) and on a skipped / failed / pending one (the figures are
    entered by hand, e.g. a handwritten receipt no model can read). Either way the row ends up
    ``done`` with ``overridden=1`` so no sync re-reads it; a row that was never read gets
    ``model='manual'`` and loses its error text, so it leaves the Skipped list and counts in the
    dashboard immediately."""
    sets, vals = [], []
    for k, v in patch.items():
        if k in EDITABLE_FIELDS:  # whitelist: unknown keys are silently ignored
            sets.append(f"{k}=?")
            vals.append(v)
    for k in ("treatment", "sign", "net_amount"):
        if k in derived:
            sets.append(f"{k}=?")
            vals.append(derived[k])
    sets += ["overridden=1", "status='done'", "error=NULL", "processed_modified_at=modified_at",
             "processed_at=COALESCE(processed_at, ?)", "model=COALESCE(model, ?)",
             "confidence=CASE WHEN model IS NULL THEN 1.0 ELSE confidence END",
             "flags=CASE WHEN model IS NULL THEN '[]' ELSE flags END"]
    vals += [now_iso(), MANUAL_MODEL, doc_id]
    with connect() as conn:
        conn.execute(f"UPDATE documents SET {', '.join(sets)} WHERE id=?", vals)  # nosec B608 - names whitelisted, values bound
    _touch()


def clear_override(doc_id: int) -> None:
    """Forget the hand edit (and the attempts) before a re-read, keeping the last read's figures until the new read lands."""
    with connect() as conn:
        conn.execute("UPDATE documents SET overridden=0, attempts=0 WHERE id=?", (doc_id,))


def reset_document(doc_id: int) -> None:
    """Forget the hand edit and the last read so the next sync / re-read processes the file again."""
    with connect() as conn:
        conn.execute("UPDATE documents SET status='pending', overridden=0, attempts=0, processed_modified_at=NULL WHERE id=?", (doc_id,))


def undated_documents_with_raw() -> list[dict[str, Any]]:
    """Read documents missing a date whose stored model answer might still hold one (see app/repair.py)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, issue_date, due_date, raw FROM documents WHERE status='done' AND overridden=0 AND source!='demo' "
            "AND raw IS NOT NULL AND (issue_date IS NULL OR due_date IS NULL)"
        ).fetchall()
    return [dict(r) for r in rows]


def set_dates(doc_id: int, issue_date: str | None, due_date: str | None) -> None:
    with connect() as conn:
        conn.execute("UPDATE documents SET issue_date=?, due_date=? WHERE id=?", (issue_date, due_date, doc_id))
    _touch()


_SOURCE_NAME_SQL = "COALESCE(s.name, CASE WHEN d.source='demo' THEN 'Demo data' END) AS source_name"
_DOC_LIST_COLUMNS = ", ".join(
    "d." + c for c in (
        "id", "source", "source_ref", "source_id", "name", "mime", "folder", "web_link", "size", "modified_at", "status", "error",
        "processed_at", "doc_type", "direction", "treatment", "sign", "counterparty", "counterparty_role", "document_number",
        "issue_date", "due_date", "currency", "subtotal", "vat_amount", "total", "net_amount", "amount_paid", "payment_status",
        "category", "project", "summary", "confidence", "flags", "overridden", "uploaded_by", "model", "duplicate_of", "text_refs", "client",
        "overhead_group", "overhead_group_by",
    )
) + ", (SELECT x.name FROM documents x WHERE x.id = d.duplicate_of) AS duplicate_name"  # nosec B608 - constant fragment, no user input


def line_items_for(ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """{document id: its line items} for the ids given (the reader's list, stored as JSON), in batches."""
    out: dict[int, list[dict[str, Any]]] = {}
    ids = [int(i) for i in ids]
    with connect() as conn:
        for n in range(0, len(ids), 500):
            chunk = ids[n:n + 500]
            rows = conn.execute(f"SELECT id, line_items FROM documents WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall()  # nosec B608 - placeholders only
            for r in rows:
                try:
                    items = json.loads(r["line_items"]) if r["line_items"] else []
                except ValueError:
                    items = []
                out[r["id"]] = [li for li in items if isinstance(li, dict)]
    return out


def get_document(doc_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT d.*, " + _SOURCE_NAME_SQL + " FROM documents d LEFT JOIN sources s ON s.id = d.source_ref WHERE d.id=?", (doc_id,)  # nosec B608 - constant fragment
        ).fetchone()
    return row_to_dict(row)


def list_documents(filters: dict[str, Any]) -> list[dict[str, Any]]:
    """Filtered document list for the dashboard. ``removed`` rows are hidden unless asked for explicitly."""
    where, vals = ["1=1"], []
    # Same rule as analytics._eff_date: an undated document is placed by its file date, so the list
    # and the dashboard figures agree on what "in this period" means.
    if filters.get("date_from"):
        where.append("COALESCE(d.issue_date, substr(d.modified_at, 1, 10)) >= ?"); vals.append(filters["date_from"])
    if filters.get("date_to"):
        where.append("COALESCE(d.issue_date, substr(d.modified_at, 1, 10)) <= ?"); vals.append(filters["date_to"])
    for key in ("doc_type", "treatment", "status", "payment_status", "counterparty", "project", "client"):  # fixed column names
        if filters.get(key):
            where.append(f"d.{key} = ?"); vals.append(filters[key])  # nosec B608 - value is a bound parameter
    if filters.get("overhead_group"):  # an overhead with no group yet (read by an older build, not yet passed) is "Other overheads", as the card counts it
        where.append("(d.overhead_group = ? OR (d.overhead_group IS NULL AND d.category = 'overhead' AND ? = ?))")
        vals.extend([filters["overhead_group"], filters["overhead_group"], "Other overheads"])
    if not filters.get("status"):
        where.append("d.status != 'removed'")
    if filters.get("source_ref"):
        where.append("d.source_ref = ?"); vals.append(int(filters["source_ref"]))
    if filters.get("flag"):
        where.append("d.flags LIKE ?"); vals.append('%"' + re.sub(r"[^a-z_]", "", str(filters["flag"])) + '"%')  # rows carrying the mark (decimal_restored, figure_outlier...)
    if filters.get("q"):
        q = f"%{filters['q']}%"
        where.append("(d.name LIKE ? OR d.counterparty LIKE ? OR d.document_number LIKE ? OR d.summary LIKE ? OR d.project LIKE ? OR d.folder LIKE ?)")
        vals.extend([q] * 6)
    sql = "SELECT " + _DOC_LIST_COLUMNS + ", " + _SOURCE_NAME_SQL + " FROM documents d LEFT JOIN sources s ON s.id = d.source_ref WHERE " + " AND ".join(where) + " ORDER BY COALESCE(d.issue_date, d.modified_at) DESC, d.id DESC LIMIT ?"  # nosec B608 - fixed fragments, bound values
    vals.append(min(int(filters.get("limit", 2000)), 10000))
    with connect() as conn:
        return [row_to_dict(r) for r in conn.execute(sql, vals).fetchall()]  # nosec B608 - WHERE built from fixed fragments + bound values


def unread_documents() -> list[dict[str, Any]]:
    """Documents the reader has not read (error, skipped, waiting), with what the tree needs to place them on a job."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, source_ref, name, folder, web_link, status, error, modified_at FROM documents "
            "WHERE status IN ('error', 'skipped', 'pending', 'processing') AND source != 'demo' AND source_id NOT LIKE ? "
            "AND NOT (status = 'skipped' AND error LIKE 'before the start year%')",  # left unread on purpose: not missing
            ("%" + SHEET_SEP + "%",),
        ).fetchall()
        return [dict(r) for r in rows]


def all_done_documents() -> list[dict[str, Any]]:
    """Everything the analytics need, for successfully read documents only."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT id, source_ref, source_id, name, folder, web_link, doc_type, direction, treatment, sign, counterparty,
                      counterparty_role, document_number, issue_date, due_date, currency, subtotal, vat_amount, total,
                      net_amount, amount_paid, payment_status, category, project, summary, confidence, flags, modified_at,
                      model, duplicate_of, overridden, text_refs, site_split, project_read, client, size, overhead_group, split_note, not_trading,
                      CASE WHEN model IN ('jobtable', 'jobsheet') THEN raw END AS raw
               FROM documents WHERE status='done'"""
        ).fetchall()  # raw only for the workbook rows (small: the parsed row), where the job's contract and margin live
        return [row_to_dict(r) for r in rows]


def set_projects(changes: dict[int, str | None], read_text: dict[int, str | None] | None = None) -> None:
    """documents.project for the ids given (app/jobs.py puts costs on their job, None takes one off); the site the
    reader itself named is kept in project_read the first time it is overwritten, so it stays evidence for the next
    linking. Hand-corrected rows are left."""
    if not changes:
        return
    read_text = read_text or {}
    with connect() as conn:
        conn.executemany("UPDATE documents SET project=?, project_read=COALESCE(project_read, ?) WHERE id=? AND overridden=0",
                         [(name, read_text.get(did), did) for did, name in changes.items()])
    _touch()  # a link moved: the pages' caches follow the version


def sales_invoices_for_dedupe() -> list[dict[str, Any]]:
    """The done sales invoices with what dedupe.find_duplicates compares (amount, date, site words, model)."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, model, doc_type, net_amount, issue_date, counterparty, project, name, summary, duplicate_of "
            "FROM documents WHERE status='done' AND doc_type='sales_invoice'"
        ).fetchall()
        return [dict(r) for r in rows]


def set_duplicates(mapping: dict[int, int], candidate_ids: list[int]) -> int:
    """Write the duplicate marks for the candidates: ``mapping`` rows get their match, every other candidate is
    cleared. Returns how many rows changed."""
    changed = 0
    with connect() as conn:
        for doc_id in candidate_ids:
            target = mapping.get(doc_id)
            cur = conn.execute("SELECT duplicate_of, overridden FROM documents WHERE id=?", (doc_id,)).fetchone()
            if cur is None or cur["duplicate_of"] == target or cur["overridden"]:
                continue  # a hand-set mark (or a hand-cleared one) stands
            conn.execute("UPDATE documents SET duplicate_of=? WHERE id=?", (target, doc_id))
            changed += 1
    if changed:
        _touch()
    return changed


def status_counts() -> dict[str, int]:
    with connect() as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS n FROM documents GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


def model_counts() -> dict[str, int]:
    """How many real documents each model has read (``ollama/qwen2.5:3b``: 12, ``claude-opus-5-5``: 300)."""
    with connect() as conn:
        rows = conn.execute("SELECT model, COUNT(*) AS n FROM documents WHERE status='done' AND source!='demo' AND model IS NOT NULL "
                            "GROUP BY model ORDER BY n DESC").fetchall()
    return {r["model"]: r["n"] for r in rows}


_rev = 0  # bumped on every write that changes what the dashboard shows, in this process
_shared_dirty = False  # a write of this process's that another process (web or worker) should see: flushed by flush_shared()


def _touch() -> None:
    global _rev, _shared_dirty
    _rev += 1
    _shared_dirty = True


def flush_shared() -> bool:
    """Bump the shared revision (settings key ``ledger_rev``) when this process wrote something that changes the
    pages: the other process's caches follow ``ledger_version()``, which reads it. Its own short transaction, so
    it is called between transactions, never inside one. Returns whether it wrote."""
    global _shared_dirty
    if not _shared_dirty:
        return False
    _shared_dirty = False
    with connect() as conn:
        conn.execute("INSERT INTO settings (key, value) VALUES ('ledger_rev', '1') ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")
    return True


def ledger_version() -> str:
    """Cheap change marker the dashboard polls to know when to refresh. Combines an in-memory
    revision (hand edits, removals) with database facts (survives restarts)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, SUM(status='done') AS d, SUM(status='removed') AS r, MAX(processed_at) AS p, MAX(id) AS m, "
            "(SELECT value FROM settings WHERE key='ledger_rev') AS s FROM documents"
        ).fetchone()
    return f"{_rev}:{row['s'] or 0}:{row['n']}:{row['d'] or 0}:{row['r'] or 0}:{row['p']}:{row['m']}"


_done_cache: tuple[str, list[dict[str, Any]]] | None = None


def cached_done_documents() -> list[dict[str, Any]]:
    """``all_done_documents()`` kept until the ledger changes (``ledger_version``): every request in between gets the
    same list object, so the analytics' memoised preparation (categories, outlier marks, the job directory, the
    documents by job) is reused instead of rebuilt. The rows are shared: callers never change them in place."""
    global _done_cache
    v = ledger_version()
    c = _done_cache
    if c is None or c[0] != v:
        c = (v, all_done_documents())
        _done_cache = c
    return c[1]


# ---------------------------------------------------------------- the text of a read file (for the text pass)


def save_text(doc_id: int, text: str | None) -> None:
    """Keep the file's own text (the PDF's text layer, the sheet as text) so a later pass over the stored rows
    reads it from here instead of fetching and parsing the file again."""
    if text is None:
        return
    with connect() as conn:
        conn.execute("INSERT INTO document_text (doc_id, text, saved_at) VALUES (?, ?, ?) ON CONFLICT(doc_id) DO UPDATE SET text=excluded.text, saved_at=excluded.saved_at",
                     (doc_id, text, now_iso()))


def get_text(doc_id: int) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT text FROM document_text WHERE doc_id=?", (doc_id,)).fetchone()
    return row["text"] if row else None


def text_count() -> int:
    with connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM document_text").fetchone()[0]


# ---------------------------------------------------------------- between the web process and the worker


def runtime_set(key: str, value: Any) -> None:
    with connect() as conn:
        conn.execute("INSERT INTO runtime (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                     (key, json.dumps(value, default=str), now_iso()))


def runtime_get(key: str) -> tuple[Any, str | None]:
    """(value, updated_at) or (None, None)."""
    with connect() as conn:
        row = conn.execute("SELECT value, updated_at FROM runtime WHERE key=?", (key,)).fetchone()
    if row is None:
        return None, None
    try:
        return json.loads(row["value"]), row["updated_at"]
    except ValueError:
        return None, row["updated_at"]


def enqueue_request(kind: str, payload: dict[str, Any] | None = None) -> int:
    with connect() as conn:
        cur = conn.execute("INSERT INTO worker_requests (kind, payload, created_at) VALUES (?, ?, ?)", (kind, json.dumps(payload or {}), now_iso()))
        return int(cur.lastrowid)


def take_requests() -> list[dict[str, Any]]:
    """The requests nobody has taken, oldest first, marked taken."""
    with connect() as conn:
        rows = conn.execute("SELECT id, kind, payload, created_at FROM worker_requests WHERE taken_at IS NULL ORDER BY id").fetchall()
        out = []
        for r in rows:
            conn.execute("UPDATE worker_requests SET taken_at=? WHERE id=?", (now_iso(), r["id"]))
            try:
                payload = json.loads(r["payload"] or "{}")
            except ValueError:
                payload = {}
            out.append({"id": r["id"], "kind": r["kind"], "payload": payload, "created_at": r["created_at"]})
        return out


def finish_request(req_id: int, result: Any) -> None:
    with connect() as conn:
        conn.execute("UPDATE worker_requests SET done_at=?, result=? WHERE id=?", (now_iso(), json.dumps(result, default=str), req_id))
        conn.execute("DELETE FROM worker_requests WHERE done_at IS NOT NULL AND id < ?", (req_id - 200,))  # a short history is enough


def get_request(req_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT id, kind, taken_at, done_at, result FROM worker_requests WHERE id=?", (req_id,)).fetchone()
    if row is None:
        return None
    try:
        result = json.loads(row["result"]) if row["result"] else None
    except ValueError:
        result = None
    return {"id": row["id"], "kind": row["kind"], "taken_at": row["taken_at"], "done_at": row["done_at"], "result": result}


def pending_requests(kind: str | None = None) -> int:
    with connect() as conn:
        if kind:
            return conn.execute("SELECT COUNT(*) FROM worker_requests WHERE done_at IS NULL AND kind=?", (kind,)).fetchone()[0]
        return conn.execute("SELECT COUNT(*) FROM worker_requests WHERE done_at IS NULL").fetchone()[0]


def clear_all_documents() -> None:
    with connect() as conn:
        conn.execute("DELETE FROM documents")
        conn.execute("DELETE FROM sync_runs")
    _touch()


# ---------------------------------------------------------------- sync runs


def start_run(source: str, source_ref: int | None, source_name: str, force: bool, trigger: str = "manual") -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO sync_runs (started_at, source, source_ref, source_name, force, status, trigger) VALUES (?, ?, ?, ?, ?, 'running', ?)",
            (now_iso(), source, source_ref, source_name, 1 if force else 0, trigger),
        )
        return int(cur.lastrowid)


def update_run(run_id: int, **fields: Any) -> None:
    if not fields:
        return
    _assert_columns(fields, _RUN_COLUMNS)
    sets = ", ".join(f"{k}=?" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE sync_runs SET {sets} WHERE id=?", (*fields.values(), run_id))  # nosec B608 - names whitelisted, values bound


def close_open_runs(message: str) -> int:
    """At start-up (and when the worker is told to stop): a run row still 'running' was never finished by the process
    that started it, which has gone (a deploy, a crash, the host restarting). Marked 'interrupted' with the reason,
    so the Sync log never shows an old run as running. Returns the count."""
    with connect() as conn:
        return conn.execute("UPDATE sync_runs SET status='interrupted', finished_at=?, message=? WHERE status='running'", (now_iso(), message[:300])).rowcount


def audit(action: str, actor: str | None, target: str | None = None, details: str | None = None, ip: str | None = None) -> None:
    """One line in the audit log. Never raises: a failure to log must not fail the request."""
    try:
        with connect() as conn:
            conn.execute("INSERT INTO audit_log (at, actor, action, target, details, ip) VALUES (?, ?, ?, ?, ?, ?)",
                         (now_iso(), (actor or "anonymous")[:200], action[:60], (target or None) and str(target)[:300], (details or None) and str(details)[:500], (ip or None) and str(ip)[:80]))
    except Exception:  # pragma: no cover - defensive
        logging.getLogger(__name__).exception("audit line not written")


def audit_rows(limit: int = 200, action: str | None = None) -> list[dict[str, Any]]:
    with connect() as conn:
        if action:
            rows = conn.execute("SELECT * FROM audit_log WHERE action=? ORDER BY id DESC LIMIT ?", (action, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def last_sync_at() -> str | None:
    """When the latest sync run ended (done, failed or interrupted), None before the first: the Home page's footer."""
    with connect() as conn:
        row = conn.execute("SELECT MAX(finished_at) AS t FROM sync_runs").fetchone()
    return row["t"] if row else None


def last_runs(limit: int = 10) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def file_rows() -> list[dict[str, Any]]:
    """Every file the ledger knows on a real source (not removed, not demo): what the file backups list."""
    with connect() as conn:
        rows = conn.execute("SELECT id, source, source_ref, source_id, name, mime, folder, web_link, size, modified_at, status FROM documents "
                            "WHERE source_ref IS NOT NULL AND source != 'demo' AND status != 'removed' ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def backup_to(path: str) -> None:
    """Consistent online copy of the database (SQLite backup API), used by Admin → Download backup."""
    src = sqlite3.connect(config.DB_PATH, timeout=30)
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
