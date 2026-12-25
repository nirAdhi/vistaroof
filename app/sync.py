"""Sync pipeline: list a source, read every new/changed file with Claude, store the result.

Three ways a sync starts
------------------------
1. Manual: the Sync buttons (owner dashboard / Admin) call ``start()``.
2. Watcher (near real time): ``start_scheduler()`` runs a background thread that, every
   ``watch_interval_seconds``, asks each connected Drive whether anything changed (Drive changes feed)
   and re-scans local folders; when something changed it starts a sync for that source only.
   Every ``auto_sync_minutes`` a full sync of everything runs as a safety net.
3. Upload: ``process_uploaded()`` reads files the owner just uploaded, synchronously, so the result
   can be shown immediately.

Only one sync runs at a time (``_state["running"]``). Requests that arrive meanwhile are queued in
``_rerun`` and run when the current one finishes. Progress is in ``_state`` and served by
``status()`` for the UI. ``stop()`` (Admin → Stop) ends the run after the files in flight: the run
and the source are marked ``stopped``, nothing stored is lost, unread files wait for the next sync.
The same path is taken automatically (``_abort``) when the Claude API is unusable — invalid key, no
credit (``extract.ApiUnavailable``) — so one clear message replaces thousands of identical error rows;
the files touched go back to ``pending``.

Per file: ``_process_one()`` → metadata upsert → skip if unchanged / hand-edited → download →
``extract.extract()`` → ``db.save_extraction()``. Any exception is recorded on the document
(status ``error``) and never aborts the run.

Debugging tips
--------------
* ``status()["recent_errors"]`` lists the last failures of the current run; the Sync log keeps runs.
* Set ``APP_DEBUG=1`` to see per-file log lines.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from . import cache, categorise, config, db, dedupe, extract, jobs, jobsheet, jobtable, llm, notify, ollama, overheads, settings, templates, textract
from dataclasses import replace as dc_replace

from .sources import SUPPORTED_MIMES, FileContent, FileMeta, is_generic_mime, open_source, retyped, sniff_mime

log = logging.getLogger(__name__)

_lock = threading.Lock()
_state: dict[str, Any] = {
    "running": False, "phase": "idle", "message": "", "trigger": None, "current_source": None, "current_file": None,
    "queue": [], "total": 0, "processed": 0, "skipped": 0, "errors": 0, "waiting": 0, "removed": 0, "recent_errors": [],
    "last_finished_at": None, "last_watch_at": None, "stop_requested": False, "stop_reason": None,
    "current_source_id": None, "sources": {},  # per-source progress of the current run, see _src()
    "paused": False, "in_flight": 0,  # standing between files for a pause request (the files backup); files being read right now
}
RECENT_FILES = 8  # names of the last files read per source (card: "recently read: …")

# ------------------------------------------------------------------ the worker process
# With SYNC_WORKER=1 (the Docker image) the sync, the file reading and the readers run in app/worker.py, a separate
# low-priority process the web process starts. The web's sync functions then only ask: a request row in the
# worker_requests table, which the worker takes within a second. Progress travels the other way through the runtime
# table: the worker writes a snapshot of ``_state`` (``_publish``) and a heartbeat; ``status()`` reads them.
IS_WORKER = False  # set by app/worker.py in the worker process
STATE_KEY = "sync_state"
HEARTBEAT_KEY = "worker_heartbeat"
HEARTBEAT_EVERY = 5.0  # seconds between the worker's heartbeats
WORKER_DEAD_AFTER = 30.0  # no heartbeat for this long: the worker is not running
REPROCESS_WAIT = 240.0  # the web waits this long for the worker's re-read of one document
_published_at = 0.0
_flushed_at = 0.0
_published_lock = threading.Lock()
SHARED_FLUSH_EVERY = 5.0  # seconds between bumps of the shared revision during a run: the web's page caches live that long while files are read
_snap_cache: tuple[float, dict[str, Any]] | None = None


def worker_mode() -> bool:
    """This process asks a worker instead of doing the work itself: the web process when SYNC_WORKER is set."""
    return config.SYNC_WORKER and not IS_WORKER


def _snapshot() -> dict[str, Any]:
    with _lock:
        snap = dict(_state)
        snap["recent_errors"] = list(_state["recent_errors"])[-10:]
        snap["queue"] = list(_state["queue"])
        snap["sources"] = {sid: {**e, "reading": list(e["reading"]), "recent": list(e["recent"])} for sid, e in _state["sources"].items()}
    return snap


def _publish(force: bool = False) -> None:
    """The worker writes its progress for the web process: at most twice a second, at once when ``force`` (a run
    starts or ends). Also bumps the shared revision when this process wrote figures since the last time."""
    global _published_at
    if not IS_WORKER:
        return
    now = time.monotonic()
    with _published_lock:
        if not force and now - _published_at < 0.5:
            return
        _published_at = now
    try:
        db.runtime_set(STATE_KEY, _snapshot())
        flush_shared(force)
    except Exception:  # pragma: no cover - the snapshot is best effort; the next one follows within a second
        log.debug("sync state not published", exc_info=True)


def flush_shared(force: bool = False) -> None:
    """The worker's writes reach the web process's caches through the shared revision: at once when a run starts or
    ends or a request was served (``force``), else at most every ``SHARED_FLUSH_EVERY`` seconds, so the pages are
    not rebuilt for every file a sync reads."""
    global _flushed_at
    now = time.monotonic()
    with _published_lock:
        if not force and now - _flushed_at < SHARED_FLUSH_EVERY:
            return
        _flushed_at = now
    db.flush_shared()


def _fresh(stamp: str | None, within: float) -> bool:
    if not stamp:
        return False
    try:
        from datetime import datetime
        then = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    return (datetime.now(then.tzinfo) - then).total_seconds() < within


def _remote_snapshot() -> dict[str, Any]:
    """The worker's last snapshot, read at most every two seconds (the Admin page polls, every request logs it)."""
    global _snap_cache
    now = time.monotonic()
    c = _snap_cache
    if c is not None and now - c[0] < 2.0:
        return c[1]
    snap, _at = db.runtime_get(STATE_KEY)
    _hb, hb_at = db.runtime_get(HEARTBEAT_KEY)
    alive = _fresh(hb_at, WORKER_DEAD_AFTER)
    snap = dict(snap) if isinstance(snap, dict) else {**_idle_state()}
    if snap.get("running") and not alive:
        snap.update({"running": False, "phase": "failed", "message": "The worker process stopped; the app restarts it and the sync is picked up where it was"})
    snap["worker"] = {"alive": alive, "seen_at": hb_at}
    snap["pending_requests"] = db.pending_requests()
    _snap_cache = (now, snap)
    return snap


def _idle_state() -> dict[str, Any]:
    return {"running": False, "phase": "idle", "message": "", "trigger": None, "current_source": None, "current_file": None,
            "queue": [], "total": 0, "processed": 0, "skipped": 0, "errors": 0, "waiting": 0, "removed": 0, "recent_errors": [],
            "last_finished_at": None, "last_watch_at": None, "stop_requested": False, "stop_reason": None, "current_source_id": None, "sources": {},
            "paused": False, "in_flight": 0}


def is_running() -> bool:
    if worker_mode():
        return bool(_remote_snapshot().get("running"))
    return bool(_state["running"])


def handle_requests() -> int:
    """The worker takes the web process's requests: a sync, a stop, a reference search, a re-read, a read of uploaded
    files. Returns how many were taken."""
    n = 0
    for req in db.take_requests():
        kind, p = req["kind"], req["payload"]
        n += 1
        if kind in ("reprocess", "read"):  # long: in a thread, the request finished when it is done
            threading.Thread(target=_serve_long, args=(req["id"], kind, p), daemon=True, name=f"req-{kind}").start()
            continue
        try:
            if kind == "sync":
                result = {"ok": True, "started": start(p.get("source_ids"), force=bool(p.get("force")), trigger=p.get("trigger") or "manual")}
            elif kind == "stop":
                result = {"ok": True, "stopped": stop()}
            elif kind == "refs":
                result = {"ok": True, "started": start_refs(int(p["source_id"]))}
            else:
                result = {"ok": False, "error": f"unknown request {kind}", "kind": "ValueError"}
        except Exception as exc:
            result = {"ok": False, "error": str(exc)[:400], "kind": type(exc).__name__}
        db.finish_request(req["id"], result)
    if n:
        _publish(force=True)
    return n


def _serve_long(req_id: int, kind: str, p: dict[str, Any]) -> None:
    try:
        if kind == "reprocess":
            doc = reprocess(int(p["doc_id"]), p.get("provider"))
            result = {"ok": True, "doc": doc}
        else:
            result = {"ok": True, "read": read_pending(int(p["source_id"]), [int(i) for i in p.get("doc_ids") or []])}
    except Exception as exc:
        result = {"ok": False, "error": str(exc)[:400], "kind": type(exc).__name__}
    db.finish_request(req_id, result)
    _publish(force=True)


def read_pending(source_id: int, doc_ids: list[int]) -> int:
    """Read the given pending documents of a source now (uploaded files): the worker's side of ``process_uploaded``."""
    src = db.get_source(source_id)
    if src is None:
        raise KeyError(source_id)
    source = open_source(src)
    n = 0
    for did in doc_ids:
        row = db.get_document(did)
        if row is None or row.get("status") != "pending":
            continue
        meta = FileMeta(source=row["source"], source_ref=row["source_ref"], source_id=row["source_id"], name=row["name"], mime=row["mime"],
                        folder=row["folder"], web_link=row["web_link"], size=row["size"], modified_at=row["modified_at"])
        _process_one(source, meta, force=False)
        n += 1
    if n:
        dedupe.refresh(); jobs.refresh()
    return n


def _src(source_id: int | None) -> dict[str, Any] | None:
    """The live progress entry of a source in the current run: how many files were checked, how many were new or
    changed and read, which are being read right now, the last few read. Shown on that source's card."""
    return _state["sources"].get(source_id) if source_id is not None else None


def _src_update(source_id: int | None, **kw: Any) -> None:
    with _lock:
        entry = _state["sources"].get(source_id)
        if entry is not None:
            entry.update(kw)
    _publish()


def _src_bump(source_id: int | None, key: str) -> None:
    with _lock:
        entry = _state["sources"].get(source_id)
        if entry is not None:
            entry[key] += 1
    _publish()


def _src_reading(source_id: int | None, name: str, start: bool, result: str | None = None) -> None:
    """Track the files in flight (start=True) and the last few finished ones, per source."""
    with _lock:
        entry = _state["sources"].get(source_id)
        if entry is None:
            return
        if start:
            entry["reading"] = [*entry["reading"], name][-10:]
        else:
            entry["reading"] = [n for n in entry["reading"] if n != name]
            entry["recent"] = [*entry["recent"], {"file": name, "result": result}][-RECENT_FILES:]
    _publish()
ADMIN_STOP = "stopped by the admin"
_rerun: dict[int | None, bool] = {}  # source id -> force; None = all enabled sources
# Why a run started, for the status line: a sync that starts "by itself" is the watcher reacting to a change
# in SharePoint / Drive, a request queued behind the previous run, the auto-sync timer, or a fresh sign-in.
TRIGGER_WHY = {
    "watch": "SharePoint / Drive reported a change", "queued": "requested while the previous sync was running",
    "schedule": "automatic sync timer", "oauth": "just connected",
    "retry": "files the reader could not take earlier are due another try",
}
EXCLUDED_PREFIX = "folder excluded: its name contains"  # Admin → Settings → "Skip folders whose name contains"
UNKNOWN_BYTES_PREFIX = "unknown file type"  # served under a generic type, and the bytes are nothing the app reads
DEFAULT_SKIP_FOLDER_WORDS = "supersed, superced, superceed"  # stems: "Superseded", "Superceded" and "Superceeded Copies" alike
WORKBOOK_EXTENSIONS = (".xlsx", ".xlsm", ".xls", ".ods")


def excluded_folder_word(folder: str) -> str | None:
    """The first word of Admin → Settings → "Skip folders whose name contains" that the file's folder path carries
    (blank = the default, superseded copies; "none" = nothing excluded)."""
    raw = (settings.get("skip_folder_words", "") or "").strip() or DEFAULT_SKIP_FOLDER_WORDS
    if raw.lower() == "none":
        return None
    low = (folder or "").lower()
    for w in raw.split(","):
        w = w.strip().lower()
        if w and w in low:
            return w
    return None


def status() -> dict[str, Any]:
    """Snapshot for the UI (adds document counts and the last runs). In worker mode: the worker's last published one."""
    snap = _remote_snapshot() if worker_mode() else _snapshot()
    snap["counts"] = db.status_counts()
    snap["runs"] = db.last_runs(8)
    snap["version"] = db.ledger_version()
    snap["llm"] = llm.status()          # is the document reader (Ollama / Claude) usable right now?
    snap["read_by"] = db.model_counts()  # which model produced the figures
    return snap


def _set(**kw: Any) -> None:
    with _lock:
        _state.update(kw)
    _publish(force="running" in kw or "phase" in kw)


def _bump(key: str, n: int = 1) -> None:
    with _lock:
        _state[key] += n
    _publish()


def _note_error(name: str, err: str) -> None:
    with _lock:
        _state["errors"] += 1
        _state["recent_errors"].append({"file": name, "error": err})
        _state["recent_errors"] = _state["recent_errors"][-50:]
    _publish()


# ------------------------------------------------------------------ starting syncs


def start(source_ids: list[int] | None = None, force: bool = False, wait: bool = False, trigger: str = "manual") -> bool:
    """Sync the given sources (default: all enabled). Returns False (and queues the request) if busy.
    In worker mode the request goes to the worker, which starts or queues it; True means it was handed over."""
    if worker_mode():
        db.enqueue_request("sync", {"source_ids": source_ids, "force": force, "trigger": trigger})
        return True
    sources = db.list_sources(include_secrets=True)
    if source_ids is None:
        sources = [s for s in sources if s["enabled"]]
    else:
        sources = [s for s in sources if s["id"] in source_ids]
    with _lock:
        if _state["running"] or pause_request() is not None:  # busy, or held for the files backup: queued, started when the run ends / the hold is released
            for s in (sources or [None]):
                key = s["id"] if s else None
                _rerun[key] = _rerun.get(key, False) or force
            if not _state["running"]:
                log.info("sync held until the files backup releases it: %s", ", ".join(s["name"] for s in sources) or "all sources")
            return False
        _state.update({
            "running": True, "phase": "starting", "message": "Starting…", "trigger": trigger, "current_source": None,
            "current_file": None, "queue": [s["name"] for s in sources], "total": 0, "processed": 0, "skipped": 0, "errors": 0, "waiting": 0,
            "removed": 0, "recent_errors": [], "stop_requested": False, "stop_reason": None, "current_source_id": None, "refs_outcome": None, "paused": False, "in_flight": 0,
            "sources": {s["id"]: {"name": s["name"], "phase": "queued", "trigger": trigger, "total": 0, "checked": 0, "read": 0,
                                  "unchanged": 0, "skipped": 0, "errors": 0, "waiting": 0, "to_read": 0, "reading": [], "recent": [], "started_at": None}
                        for s in sources},
        })
    _publish(force=True)
    if not sources:
        _set(running=False, phase="done", message="Nothing to sync: no enabled sources", last_finished_at=db.now_iso())
        return True
    t = threading.Thread(target=_run_all, args=(sources, force, trigger), daemon=True, name="sync")
    t.start()
    if wait:
        t.join()
    return True


PAUSE_KEY = "sync_pause"  # the runtime row another process writes to hold the sync between files (the files backup)
PAUSE_GRACE = 180.0  # seconds a pause request stays good without being renewed: a process that asked and died releases the sync by itself
_pause_cache: tuple[float, dict[str, Any] | None] = (0.0, None)


def pause_request(fresh: bool = False) -> dict[str, Any] | None:
    """The standing request to hold the sync between files (``request_pause``), or None when there is none or it has run
    out: a request is good only until its ``until``, so the sync is never left paused by a process that is gone.
    Read at most once a second unless ``fresh``: the check sits before every file of a run."""
    global _pause_cache
    now = time.monotonic()
    if not fresh and now - _pause_cache[0] < 1.0:
        return _pause_cache[1]
    req, _at = db.runtime_get(PAUSE_KEY)
    out = None
    if isinstance(req, dict) and req.get("until"):
        try:
            if datetime.fromisoformat(req["until"]) > datetime.now(timezone.utc):
                out = req
        except ValueError:
            out = None
    _pause_cache = (now, out)
    return out


def request_pause(reason: str, seconds: float = PAUSE_GRACE) -> None:
    """Ask the sync, in whichever process it runs, to stand still between files and to hold new runs, for ``seconds``:
    the files backup must not fetch beside the reader. Renew with the same call before the time is up;
    ``release_pause`` when done. A sync that is not running is only held."""
    global _pause_cache
    prev, _at = db.runtime_get(PAUSE_KEY)
    since = prev.get("since") if isinstance(prev, dict) and prev.get("since") else db.now_iso()
    until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
    db.runtime_set(PAUSE_KEY, {"reason": reason, "since": since, "until": until})
    _pause_cache = (0.0, None)


def release_pause() -> None:
    """The sync may go on from the next file, and held runs may start."""
    global _pause_cache
    db.runtime_set(PAUSE_KEY, None)
    _pause_cache = (0.0, None)


def is_paused() -> bool:
    """Whether a running sync stands between files for a pause request: nothing is being fetched or read."""
    snap = _remote_snapshot() if worker_mode() else _state
    return bool(snap.get("running")) and bool(snap.get("paused"))


def _in_flight(delta: int) -> None:
    with _lock:
        _state["in_flight"] = max(0, _state["in_flight"] + delta)


def _pause_point() -> None:
    """Between two files: when a pause is requested, wait here until it is released or runs out, or the sync is
    stopped. The sync reports ``paused`` once no file is in flight, and carries on from the next file after."""
    if pause_request() is None:
        return
    was = _state["message"]
    while True:
        req = pause_request(fresh=True)
        if req is None or _state["stop_requested"]:
            break
        changed = False
        with _lock:
            if _state["in_flight"] == 0 and not _state["paused"]:
                _state["paused"] = True
                _state["message"] = f"Paused between files for {req.get('reason') or 'another process'}; the sync carries on from the next file after"
                changed = True
        if changed:
            log.info("sync paused between files: %s", req.get("reason"))
            _publish(force=True)
        time.sleep(1.0)
    with _lock:
        resumed = _state["paused"]
        if resumed:
            _state["paused"] = False
            _state["message"] = was
    if resumed:
        log.info("sync carries on from the next file")
        _publish(force=True)


def resume_held() -> bool:
    """Start the runs that were held for a pause once it is released (the scheduler calls this). Returns whether one started."""
    if _state["running"] or not _rerun or pause_request() is not None:
        return False
    _drain_rerun()
    return bool(_state["running"])


def stop() -> bool:
    """Ask the running sync to stop once the files being read right now are finished.

    Everything stored so far stays; files not reached are read by the next sync. Requests queued
    behind the run are dropped too (the admin pressed Stop for a reason). Returns False when idle."""
    if worker_mode():
        running = is_running()
        db.enqueue_request("stop")
        return running
    with _lock:
        if not _state["running"]:
            return False
        _state["stop_requested"] = True
        _state["stop_reason"] = ADMIN_STOP
        _state["message"] = "Stopping after the files being read now…"
        _rerun.clear()
    log.info("sync stop requested")
    _publish(force=True)
    return True


def _abort(reason: str) -> None:
    """Stop the run because the API is unusable (bad key, no credit): same path as Stop, reason kept."""
    first = False
    with _lock:
        if not _state["stop_requested"]:
            _state["stop_requested"] = True
            _state["stop_reason"] = reason
            _state["message"] = f"Stopping: {reason}"
            log.error("sync aborted: %s", reason)
            first = True
        _rerun.clear()
    if first:
        notify.sync_aborted(reason)  # email the admin (once per hour at most)


def _run_all(sources: list[dict[str, Any]], force: bool, trigger: str) -> None:
    try:
        n = db.reset_workbooks_read_by_old_parser(jobtable.PARSER_VERSION)
        if n:
            log.info("%d workbook(s) were read by an older turnover-table parser: read again", n)
        for src in sources:  # the rules changed since these rows were judged: they are put right first, before the reader reads anything new
            if _state["stop_requested"]:
                break
            stale = db.stale_scan_count(src["id"], SCAN_VERSION)
            if stale:
                log.info("%s: %d document(s) read under older rules: the text pass runs first", src["name"], stale)
                _scan_refs(src)
                dedupe.refresh(); jobs.refresh()  # the pages show the corrected figures while the reader works
        for src in sources:
            if _state["stop_requested"]:
                break
            with _lock:
                _state["queue"] = [n for n in _state["queue"] if n != src["name"]]
            _run_source(src, force, trigger)
        for src in sources:
            if _state["stop_requested"] and _state["stop_reason"] == ADMIN_STOP:
                break
            _scan_refs(src)
        reason = _state["stop_reason"]
        message = "Sync complete" if not _state["stop_requested"] else "Sync stopped" if reason == ADMIN_STOP else f"Sync stopped: {reason}"
        if _state.get("waiting"):
            message += f" · {_state['waiting']} file(s) wait for another try: the reader was busy or over its limit (1, 5, 15, then 60 min between tries)"
        if _state.get("refs_outcome"):
            message += " · " + _state["refs_outcome"]
        dedupe.refresh(); jobs.refresh()  # job-sheet invoices that double an invoice document are counted once
        categorise.persist()  # one category per document, the rules' written back
        overheads.persist()  # every overhead its sub-group (a hand-set one kept)
        _set(phase="done", message=message, current_source=None, current_file=None)
    except Exception as exc:  # pragma: no cover - defensive
        _set(phase="failed", message=f"Sync failed: {exc}")
        log.exception("sync failed")
    finally:
        _set(running=False, last_finished_at=db.now_iso(), stop_requested=False)  # uploads reuse _process_one: never leave the flag set
        _drain_rerun()


def _drain_rerun() -> None:
    """Start any sync that was requested while we were busy."""
    with _lock:
        pending = dict(_rerun)
        _rerun.clear()
    if not pending:
        return
    if None in pending:
        start(None, force=pending[None], trigger="queued")
    else:
        start([k for k in pending], force=any(pending.values()), trigger="queued")


def split_of(row: dict[str, Any], text: str | None, jd: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]] | None, str | None]:
    """The sites one invoice covers, by the rules now: its "Site:" sections fitting the net (else the total), else its
    lines (jobs.line_split_why: a C-number, a site code, the full site name or an approved alias on the line; the
    supplier's name and the company's own address never; a materials invoice never; an invoice whose reference carries
    a job number never), with the reason when none is made."""
    split = textract.site_sections(text or "", row.get("net_amount") or row.get("total"))
    if split:
        return split, None
    return jobs.line_split_why(text, row.get("total"), row.get("net_amount"), jd, exclude=jobs.excluded_words(row.get("counterparty")), category=row.get("category"))


def _same_split(a: Any, b: Any) -> bool:
    def norm(x: Any) -> list[tuple[str, float]]:
        return sorted((str(p.get("site") or ""), round(float(p.get("amount") or 0), 2)) for p in (x or []))
    return norm(a) == norm(b)


def split_review(docs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Every stored split the rules now would make differently, with the job costs before and after: read-only, for
    a person to approve before ``split_apply`` writes them. A hand-edited document keeps its split and is not listed.
    A document whose text is not stored cannot be judged here and is listed with a note, never applied."""
    from . import analytics
    docs = db.all_done_documents() if docs is None else docs
    jd = jobs.directory(docs)
    names = {j["name"] for j in jd.values()}
    linked = jobs.link(docs, jd)
    changes: list[dict[str, Any]] = []
    delta: dict[str, float] = {}
    for row in docs:
        if row.get("model") in jobs.SHEET_MODELS or row.get("treatment") not in ("expense", "revenue") or row.get("overridden") or row.get("duplicate_of"):
            continue
        raw = row.get("site_split")
        try:
            old = json.loads(raw) if isinstance(raw, str) and raw else (raw or [])
        except ValueError:
            old = []
        text = db.get_text(row["id"])
        own = linked.get(row["id"]) or row.get("project") or jobs.NO_PROJECT
        if own not in names:
            own = jobs.bucket_key(row.get("client")) or jobs.NO_PROJECT
        sign = row.get("sign") or 1
        net = round(float(row.get("net_amount") or 0) * sign, 2)
        if text is None:
            if old:
                changes.append({"id": row["id"], "name": row.get("name"), "supplier": row.get("counterparty"), "net": net, "own_job": own, "before": old, "after": None,
                                "why": "the file's text is not stored: it is judged again at the next sync", "jobs_before": {}, "jobs_after": {}, "applicable": False})
            continue
        new, why = split_of(row, text, jd)
        new = new or []
        if _same_split(old, new):
            continue

        def by_job(split: list[dict[str, Any]]) -> dict[str, float]:
            parts = analytics._site_parts({**row, "overridden": 0, "site_split": split}, jd)
            out: dict[str, float] = {}
            if not parts:
                out[own] = net
            for p in parts:
                k = p.get("_job") or own
                out[k] = round(out.get(k, 0.0) + float(p.get("net_amount") or 0) * sign, 2)
            return out

        before, after = by_job(old), by_job(new)
        for k in set(before) | set(after):
            delta[k] = round(delta.get(k, 0.0) + after.get(k, 0.0) - before.get(k, 0.0), 2)
        changes.append({"id": row["id"], "name": row.get("name"), "supplier": row.get("counterparty"), "net": net, "own_job": own, "before": old, "after": new or None,
                        "why": why, "jobs_before": before, "jobs_after": after, "applicable": True})
    cost = {pj["name"]: float(pj.get("paid_out_to_date") or 0) for c in analytics.clients(docs, None, None) for pj in c["jobs"]}
    job_rows = [{"job": k, "cost_before": round(cost.get(k, 0.0), 2), "cost_after": round(cost.get(k, 0.0) + v, 2), "delta": v}
                for k, v in sorted(delta.items(), key=lambda kv: -abs(kv[1])) if abs(v) >= 0.005]
    changes.sort(key=lambda c: (-abs(c["net"]), c["id"]))
    return {"count": len(changes), "changes": changes, "jobs": job_rows}


def split_apply() -> dict[str, Any]:
    """Write the splits ``split_review`` lists (the ones with a stored text), as approved: the document's references
    stay, the split and its reason change. Hand-edited documents are never touched."""
    review = split_review()
    by_id = {d["id"]: d for d in db.all_done_documents()}
    done = 0
    for c in review["changes"]:
        row = by_id.get(c["id"])
        if not c.get("applicable") or row is None or row.get("overridden"):
            continue
        db.set_text_refs(c["id"], row.get("text_refs") or "", c["after"] or None, SCAN_VERSION, c.get("why"))
        done += 1
    dedupe.refresh(); jobs.refresh()
    return {"applied": done, "listed": review["count"]}


SCAN_VERSION = 21  # bump when the text scan learns something new, so files scanned before get the new pass (11: a lost decimal, a net of 0, a tiny total, credit notes by file name on any money document, a totals box dumped column by column; 15: a figure over a million; 16: the split over the repaired net, with its reason; 17: supplier templates)


def _doubtful(row: dict[str, Any], text: str) -> bool:
    """Whether a read invoice's figures are the reader's own rather than the document's: the total is written nowhere
    in the text, or net and total imply a VAT rate that is not an Irish one. Such a file is worth the better reader."""
    if row.get("treatment") not in ("expense", "revenue"):
        return False
    fresh = db.get_document(row["id"]) or {}
    total, net = fresh.get("total"), fresh.get("subtotal") if fresh.get("subtotal") is not None else fresh.get("net_amount")
    flags = fresh.get("flags") if isinstance(fresh.get("flags"), list) else []
    if "total_not_in_text" in flags:
        return True
    if total is not None and text and not textract.amount_in_text(text, total):
        return True
    if net and total and net > 0:
        rate = (float(total) - float(net)) / float(net)
        if rate < -0.005 or all(abs(rate - r) > 0.006 for r in (0.0, 0.09, 0.135, 0.23)):
            return True
    return False


def _scan_refs(src: dict[str, Any]) -> int:
    """Files of the source read before the app searched a document's own text for its job ("Your ref: C242") get
    that search now, without the reader: the file is fetched again, its text searched, the references kept
    (documents.text_refs, "" when none) and the linking refreshed. Cheap per file, so it runs at the end of every
    sync until nothing is left. Returns how many files were scanned."""
    todo = db.documents_without_refs(src["id"], scan_version=SCAN_VERSION)
    if not todo:
        return 0
    jd = jobs.directory(db.all_done_documents())  # the sites' names, so "Deliver to: Alpha Barracks" names the job too (empty until a workbook is read: the figures are still checked)
    source = None  # opened the first time a file's text is not stored (files read before the text was kept)

    def text_of(row: dict[str, Any], meta: FileMeta) -> str:
        nonlocal source
        stored = db.get_text(row["id"])
        if stored is not None:
            return stored
        if source is None:
            source = open_source(src)
        text = extract.plain_text(meta, textract.fetch_part(source, meta))
        db.save_text(row["id"], text)  # the next pass reads it from here
        return text
    _set(phase="references", current_source=src["name"], current_source_id=src["id"],
         message=f"Finding job references in {len(todo)} files of {src['name']} read before…")
    _src_update(src["id"], phase="references")
    done = found = failed = reread = templated = 0
    first_failure: str | None = None
    fb = settings.llm_fallback_provider()
    fb_reader = fb if fb and fb != settings.llm_provider() and settings.provider_ready(fb) else None  # Gemini / Claude, when set and keyed
    for i, row in enumerate(todo, 1):
        if _state["stop_requested"] and _state["stop_reason"] == ADMIN_STOP:  # a reader that went away does not stop this: no reader is used
            break
        _pause_point()  # this pass fetches files and re-reads some: it stands still for the files backup too
        meta = FileMeta(source=row["source"], source_ref=row["source_ref"], source_id=row["source_id"], name=row["name"], mime=row["mime"],
                        folder=row["folder"], web_link=row["web_link"], size=row["size"], modified_at=row["modified_at"])
        _set(current_file=row["name"], message=f"Finding job references in files of {src['name']} read before: {i} of {len(todo)}")
        try:
            text = text_of(row, meta)
            refs = jobs.refs_in_text(text, jobs=jd)
            if not row.get("overridden"):
                stored_fields = {"doc_type": row.get("doc_type"), "direction": row.get("direction"), "treatment": row.get("treatment"), "counterparty": row.get("counterparty"), "sign": row.get("sign"),
                                 "counterparty_role": row.get("counterparty_role"), "document_number": row.get("document_number"), "subtotal": row.get("subtotal"),
                                 "vat_amount": row.get("vat_amount"), "total": row.get("total"), "net_amount": row.get("net_amount"), "flags": [], "summary": row.get("summary")}
                judged = extract.sanity_figures(extract.supplier_guard(extract.statement_guard(row["name"], extract.credit_guard(extract.fill_missing_figures(extract.quote_guard(extract.statement_guard(row["name"], extract.tidy_number({**stored_fields, "name": row["name"]}), text), text), text), text), text), text, job_dir=jd), text)
                try:
                    had_flags = json.loads(row.get("flags") or "[]")
                except ValueError:
                    had_flags = []
                if (any(judged.get(k) != stored_fields.get(k) for k in ("doc_type", "treatment", "counterparty", "document_number", "total", "subtotal", "sign"))
                        or ("figure_huge" in (judged.get("flags") or []) and "figure_huge" not in had_flags)):
                    db.set_type(row["id"], judged, "type_from_text")  # the document says what it is: invoice, credit note, statement; who sent it
                    row = {**row, "treatment": judged.get("treatment"), "total": judged.get("total"), "subtotal": judged.get("subtotal"), "vat_amount": judged.get("vat_amount"), "net_amount": judged.get("net_amount")}
            if not row.get("overridden") and row.get("treatment") in ("revenue", "expense"):
                try:
                    flags = json.loads(row.get("flags") or "[]")
                except ValueError:
                    flags = []
                stored = {"treatment": row["treatment"], "total": row.get("total"), "subtotal": row.get("subtotal"), "vat_amount": row.get("vat_amount"), "net_amount": row.get("net_amount"), "flags": flags}
                stored = extract.undo_text_fixes(stored, row.get("raw"))  # a figure shrunk a hundredfold, or a net taken from one section's subtotal, by an older pass: judged again from the reader's own answer
                fixed = extract.apply_text_total(stored, text)
                if fixed is stored and ({"decimal_restored", "net_from_text"} & set(flags)):
                    fixed = dict(stored)  # the rule no longer applies: the reader's figures come back
                if fixed is not stored:
                    fixed = extract.keep_good_figures(stored, fixed, text)  # never a worse figure for a good one
                if fixed is not stored and (fixed.get("total") != stored.get("total") or fixed.get("subtotal") != stored.get("subtotal") or fixed.get("flags") != stored.get("flags")):
                    db.apply_text_total(row["id"], fixed)  # the invoice's own total line over the reader's misread figure
                    row = {**row, "total": fixed["total"], "subtotal": fixed.get("subtotal"), "net_amount": fixed.get("net_amount") if fixed.get("net_amount") is not None else fixed.get("subtotal")}  # the split below stands its lines over the repaired net
            if not row.get("overridden") and (row.get("issue_date") or row.get("due_date")):
                dated = extract.day_first_dates({"issue_date": row.get("issue_date"), "due_date": row.get("due_date"), "flags": []}, text)
                if "date_day_first" in dated.get("flags", []):
                    db.set_dates(row["id"], dated.get("issue_date"), dated.get("due_date"))  # "01/04/26" is 1 April
            if not row.get("overridden"):
                try:
                    tflags = json.loads(row.get("flags") or "[]")
                except ValueError:
                    tflags = []
                base = {k: row.get(k) for k in ("doc_type", "direction", "treatment", "sign", "counterparty", "counterparty_role", "document_number", "issue_date", "due_date",
                                                "currency", "subtotal", "vat_amount", "total", "net_amount", "category", "project", "summary", "client")}
                base["reader_category"] = overheads.reader_category(row.get("raw"))  # the category before a template made an overhead of it: its overhead group
                tpl = templates.apply({**base, "flags": tflags}, text, row["name"], jd, invoice_job=db.job_of_invoice, is_company=extract.is_company, derive=extract.derive)
                if tpl.get("template") and db.apply_template(row["id"], tpl):  # the supplier's own rules over the reader and the guards
                    row = {**row, **{k: tpl.get(k) for k in ("doc_type", "treatment", "counterparty", "document_number", "subtotal", "vat_amount", "total", "net_amount", "category", "project")}}
                    templated += 1
            split, split_note = None, None
            if row.get("treatment") in ("revenue", "expense"):
                split, split_note = split_of(row, text, jd)  # why no split was made is kept with the document ("Split?")
            if row.get("treatment") == "expense" and not row.get("overridden"):
                guessed = extract.category_from_text({"treatment": "expense", "category": row.get("category"), "counterparty": row.get("counterparty"), "summary": row.get("summary"), "flags": flags}, text)
                if "category_from_text" in (guessed.get("flags") or []):
                    db.set_category(row["id"], guessed["category"], "category_from_text")
        except Exception as exc:  # the file could not be fetched right now: left unsearched for the next run
            failed += 1
            first_failure = first_failure or f"{row['name']}: {str(exc)[:200]}"
            if failed == 1:
                log.warning("%s: job references not searched (%s)", row["name"], exc)
            continue
        db.set_text_refs(row["id"], refs, split, SCAN_VERSION, split_note)
        if fb_reader and _doubtful(row, text) and not row.get("overridden"):
            try:  # the figure is the reader's own, unconfirmed by the document: the better reader has a go at the file
                reprocess(row["id"], provider=fb_reader)
                reread += 1
            except Exception as exc:
                log.warning("%s: re-read by %s failed (%s)", row["name"], fb_reader, exc)
        done += 1
        found += 1 if refs else 0
    outcome = f"job references searched in {done} files of {src['name']} read before, found in {found}"
    if templated:
        outcome += f"; {templated} read with their supplier's template"
    if reread:
        outcome += f"; {reread} invoices whose figures the document did not confirm were read again by {fb_reader}"
    if failed:
        outcome += f"; {failed} could not be fetched ({first_failure})"
    log.info(outcome)
    _src_update(src["id"], refs_outcome=outcome, phase="done")  # the source's own card phase: the pass is part of its run
    with _lock:
        _state["refs_outcome"] = outcome if (found or reread or failed) else None  # nothing found, nothing re-read, nothing failed: the pass stays quiet
    return done


_auto_refs_done: set[tuple[int, str]] = set()


def auto_refs() -> int | None:
    """Start the job-reference search by itself, once per source after a start of the app, when the app is idle and
    a source has read files whose text was never searched (a deploy that brought the search; a sync that was
    stopped): nobody has to press the button. Returns the source id started, else None."""
    if _state["running"]:
        return None
    for s in db.list_sources():
        key = (s["id"], s.get("created_at") or "")
        if s.get("enabled") and s.get("connected") and (s.get("refs_pending_count") or 0) and key not in _auto_refs_done:
            _auto_refs_done.add(key)
            if start_refs(s["id"]):
                log.info("%s: searching %d read files for job references by itself", s["name"], s["refs_pending_count"])
                return s["id"]
    return None


def start_refs(source_id: int) -> bool:
    """Only the job-reference search for one source (Admin → source card → "Find job references"): the files read
    before are fetched and searched, no reader involved. Returns False when a sync is running."""
    src = db.get_source(source_id)
    if src is None:
        raise KeyError(source_id)
    if worker_mode():
        db.enqueue_request("refs", {"source_id": source_id})
        return True
    with _lock:
        if _state["running"]:
            return False
        _state.update({"running": True, "phase": "references", "message": f"Finding job references in {src['name']}…", "trigger": "manual", "refs_outcome": None,
                       "current_source": src["name"], "current_source_id": src["id"], "current_file": None, "queue": [],
                       "stop_requested": False, "stop_reason": None, "recent_errors": [], "sources": {}})

    def run() -> None:
        try:
            _scan_refs(src)
            dedupe.refresh(); jobs.refresh()
            _set(phase="done", message=(_state.get("refs_outcome") or f"Nothing to search in {src['name']}").capitalize(), current_source=None, current_file=None)
        except Exception as exc:  # pragma: no cover - defensive
            _set(phase="failed", message=f"Reference search failed: {exc}")
            log.exception("reference search failed")
        finally:
            _set(running=False, last_finished_at=db.now_iso(), stop_requested=False)
            _drain_rerun()
    threading.Thread(target=run, daemon=True, name="refs").start()
    return True


def _run_source(src: dict[str, Any], force: bool, trigger: str) -> None:
    """Full listing + processing of one source, recorded as one sync_runs row."""
    _pause_point()
    run_id = db.start_run(src["kind"], src["id"], src["name"], force, trigger)
    why = TRIGGER_WHY.get(trigger)
    _set(phase="listing", current_source=src["name"], current_source_id=src["id"],
         message=f"Listing files in {src['name']}…" + (f" ({why})" if why else ""))
    _src_update(src["id"], phase="listing", started_at=db.now_iso())
    db.update_source(src["id"], last_status="syncing", last_error=None)
    try:
        source = open_source(src)
        files = list(source.list_files())
        # Photos last: on a small GPU the text model and the vision model cannot both stay loaded, and alternating
        # between them swaps models on every file (seconds each, and the swap counts against the file's timeout).
        files.sort(key=lambda m: (not m.name.lower().endswith(WORKBOOK_EXTENSIONS), m.mime.startswith("image/")))  # workbooks first: the jobs they name are then known when the invoices are read
        _bump("total", len(files))
        _set(phase="processing", message=f"{len(files)} files in {src['name']}")
        _src_update(src["id"], phase="processing", total=len(files))
        db.update_run(run_id, total=len(files))
        base = dict(processed=_state["processed"], skipped=_state["skipped"], errors=_state["errors"])
        # Skipped files worth another look: photos / scans once a vision reader exists, and file types the app has
        # since learnt to read (a still-unsupported type is skipped again in a millisecond, no download involved).
        retry = ("unsupported file type", "text file too large", BEFORE_START_PREFIX, EXCLUDED_PREFIX) + ((extract.NEEDS_VISION_PREFIX,) if extract.vision_available() else ())
        # (BEFORE_START_PREFIX: a file left unread for its year is looked at again every sync, cheaply, so lowering the start year reads it)
        # ("text file too large": the wording before spreadsheet rows were trimmed; such files may fit now)
        fb = settings.llm_fallback_provider()
        retry_errors = extract.OLLAMA_ERROR_PREFIXES if settings.llm_provider() == "ollama" and fb and fb != "ollama" and settings.provider_ready(fb) else None
        if retry_errors:
            log.info("%s: files the small reader failed on get another go: %s is the fallback reader", src["name"], fb)
        # The workbooks first, on their own, before the pool: the jobs they name must be known before any invoice
        # is read beside them (with several workers an invoice could otherwise be read while the sheets are
        # half written and be searched against a half-built job list).
        books = [m for m in files if m.name.lower().endswith(WORKBOOK_EXTENSIONS)]
        for meta in books:
            if _state["stop_requested"]:
                break
            try:
                _process_one(source, meta, force, retry, retry_errors)
            except Exception as exc:  # pragma: no cover - _process_one already catches
                _note_error(meta.name, str(exc))
        with ThreadPoolExecutor(max_workers=workers()) as pool:
            futures = {pool.submit(_process_one, source, meta, force, retry, retry_errors): meta for meta in files if meta not in books}
            for fut in as_completed(futures):
                if fut.cancelled():
                    continue
                meta = futures[fut]
                try:
                    fut.result()
                except Exception as exc:  # pragma: no cover - _process_one already catches
                    _note_error(meta.name, str(exc))
                db.update_run(
                    run_id, processed=_state["processed"] - base["processed"], skipped=_state["skipped"] - base["skipped"],
                    errors=_state["errors"] - base["errors"],
                )
                if _state["stop_requested"]:
                    for f in futures:
                        f.cancel()  # files not started yet; the ones in flight finish normally
                    break
        prog = _src(src["id"]) or {}
        files_json = json.dumps([r["file"] for r in prog.get("recent", [])])  # the card's "recently read" after the run
        if _state["stop_requested"]:  # the pool has drained: count the files that were in flight too
            reason = _state["stop_reason"] or ADMIN_STOP
            by_admin = reason == ADMIN_STOP
            db.update_run(run_id, finished_at=db.now_iso(), status="stopped", message=reason, files=files_json,
                          processed=_state["processed"] - base["processed"], skipped=_state["skipped"] - base["skipped"],
                          errors=_state["errors"] - base["errors"])
            db.update_source(src["id"], last_sync_at=db.now_iso(), last_status="stopped" if by_admin else "failed",
                             last_error=None if by_admin else reason)
            _src_update(src["id"], phase="stopped")
            log.info("%s: sync stopped (%s) after %d file(s)", src["name"], reason, _state["processed"] - base["processed"])
            return
        removed = db.mark_missing(src["id"], {m.source_id for m in files})
        if removed:
            _bump("removed", removed)
            log.info("%s: %d file(s) no longer in source, hidden from the ledger", src["name"], removed)
        n_err = _state["errors"] - base["errors"]
        db.update_run(run_id, finished_at=db.now_iso(), status="done", removed=removed, files=files_json)
        db.update_source(src["id"], last_sync_at=db.now_iso(), last_status="ok" if not n_err else "errors",
                         last_error=None if not n_err else f"{n_err} file(s) failed")
        _src_update(src["id"], phase="done")
    except Exception as exc:
        msg = f"{type(exc).__name__}: {str(exc)[:400]}"
        db.update_run(run_id, finished_at=db.now_iso(), status="failed", message=msg)
        db.update_source(src["id"], last_sync_at=db.now_iso(), last_status="failed", last_error=msg)
        _src_update(src["id"], phase="failed")
        _note_error(src["name"], msg)
        log.exception("sync of %s failed", src["name"])


def workers() -> int:
    """Files read at the same time. With Ollama it is one: the Ollama PC serves one request at a time, so parallel
    requests only queue there and spend their timeout waiting — three files sent together meant the third waited for
    two whole reads before its own clock even mattered, and was reported "too slow". Cloud readers take the setting."""
    if settings.llm_provider() == "ollama":
        return 1
    return max(1, settings.get_int("concurrency", 3))


BEFORE_START_PREFIX = "before the start year"
_YEAR_IN_PATH = re.compile(r"(?<!\d)(20[0-9]{2})(?!\d)")


def file_year(folder: str | None, modified_at: str | None) -> int | None:
    """The year a file belongs to: the last year written in its folder path ("Invoices/2023/Invoice Jan-Feb 2023",
    "Invoice Jan - Feb 2026"), else the year of its last change. None when neither says."""
    years = _YEAR_IN_PATH.findall(folder or "")
    if years:
        return int(years[-1])
    if modified_at and len(modified_at) >= 4 and modified_at[:4].isdigit():
        return int(modified_at[:4])
    return None


def _process_one(source, meta: FileMeta, force: bool, retry_prefix: str | tuple[str, ...] | None = None, retry_errors: tuple[str, ...] | None = None) -> str:
    """Read one file if needed. Returns the resulting status."""
    if _state["stop_requested"]:
        return "stopped"  # not even recorded: the next sync sees it as a new file
    _pause_point()  # the files backup asks for a gap between files: this is one
    if _state["stop_requested"]:
        return "stopped"
    doc_id = db.upsert_file_metadata(meta.as_dict())
    sid = meta.source_ref
    if not db.needs_processing(doc_id, force=force, retry_prefix=retry_prefix, retry_errors=retry_errors):
        _bump("skipped")
        _src_bump(sid, "checked"); _src_bump(sid, "unchanged")
        return "unchanged"
    _set(current_file=meta.name)
    _src_bump(sid, "to_read"); _src_reading(sid, meta.name, True)
    _in_flight(1)
    result = "error"
    try:
        if meta.mime not in SUPPORTED_MIMES and not is_generic_mime(meta.mime):
            db.mark_skipped(doc_id, f"unsupported file type ({meta.mime})")
            _bump("skipped")
            return (result := "skipped")
        word = excluded_folder_word(meta.folder)
        if word:  # a superseded copy of a workbook read beside the current one would count its jobs twice
            db.mark_skipped(doc_id, f"{EXCLUDED_PREFIX} '{word}' (Admin → Settings)")
            _bump("skipped")
            return (result := "skipped")
        floor = settings.get_int("read_from_year", 0)
        year = file_year(meta.folder, meta.modified_at) if floor else None
        if floor and year and year < floor:  # Admin → Settings → "Read documents from": older years are left unread, no download
            db.mark_skipped(doc_id, f"{BEFORE_START_PREFIX} {floor} (the file is from {year}; Admin → Settings)")
            _bump("skipped")
            return (result := "skipped")
        max_mb = settings.get_float("max_file_mb", 25)
        if meta.size and meta.size > max_mb * 1024 * 1024:
            db.mark_skipped(doc_id, f"file larger than {max_mb:g} MB")
            _bump("skipped")
            return (result := "skipped")
        db.set_status(doc_id, "processing")
        content = textract.fetch_part(source, meta)
        if meta.mime not in SUPPORTED_MIMES:  # served under a generic type: the file's own first bytes say what it is
            real = "text/plain" if content.text is not None else sniff_mime(content.data or b"")
            if real not in SUPPORTED_MIMES:
                db.mark_skipped(doc_id, f"{UNKNOWN_BYTES_PREFIX} ({meta.mime}{f'; the bytes are {real}' if real else ''})")
                _bump("skipped")
                return (result := "skipped")
            log.info("%s: served as %s, read as %s (from its first bytes)", meta.name, meta.mime, real)
            meta = dc_replace(meta, mime=real)
            content = retyped(content, real)
            db.set_mime(doc_id, real)
        if textract.is_spreadsheet(content.mime):
            sheets = textract.workbook_sheets(content)
            if textract.should_split(sheets):
                return (result := _process_workbook(source, meta, doc_id, sheets, force))
            db.remove_missing_sheets(meta.source_ref, meta.source_id, set())  # a workbook that no longer splits: drop its old sheet rows
        text = extract.plain_text(meta, content)
        fields, model = extract.extract(meta, content, text=text)
        db.save_extraction(doc_id, fields, model)
        db.save_text(doc_id, text)  # for the text passes to come: no second fetch of the file
        _bump("processed")
        log.debug("read %s -> %s %s", meta.name, fields.get("doc_type"), fields.get("total"))
        return (result := "done")
    except ValueError as exc:  # unsupported / too large / unreadable; too slow for the model = counted, retried a couple of times
        db.mark_skipped(doc_id, str(exc), count=isinstance(exc, ollama.TooSlow))
        _bump("skipped")
        return (result := "skipped")
    except extract.ApiUnavailable as exc:  # bad key / no credit: not this file's fault, stop the whole run
        db.set_status(doc_id, "pending")  # read on the next sync, no error row
        _note_error(meta.name, str(exc))
        _abort(str(exc))
        return "error"
    except extract.Temporary as exc:  # the reader was busy for the moment (5xx): the file waits, pending, with a growing pause
        note = db.set_waiting(doc_id, str(exc))
        _bump("waiting")
        log.info("%s: %s", meta.name, note)
        return (result := "waiting")
    except Exception as exc:
        msg = f"{type(exc).__name__}: {str(exc)[:400]}"
        if "quota" in msg.lower() or "resource_exhausted" in msg.lower():
            db.set_waiting(doc_id, "the reader's quota is used up")  # not the file's fault, not counted: tried again after the pause
            _bump("waiting")
            return (result := "waiting")
        attempts = db.mark_error(doc_id, msg)  # counted: after MAX_ATTEMPTS the sync stops retrying this file
        _note_error(meta.name, msg)
        log.warning("failed to read %s (attempt %d): %s", meta.name, attempts, msg)
        return "error"
    finally:
        _in_flight(-1)
        _src_bump(sid, "checked")
        _src_bump(sid, {"done": "read", "split": "read", "skipped": "skipped", "stopped": "skipped", "waiting": "waiting"}.get(result, "errors"))
        _src_reading(sid, meta.name, False, result)


def sheet_meta(meta: FileMeta, sheet: str) -> FileMeta:
    """The document row for one sheet of a workbook: same file, its own source_id and a name that says which sheet."""
    return FileMeta(source=meta.source, source_ref=meta.source_ref, source_id=textract.sheet_ref(meta.source_id, sheet),
                    name=f"{meta.name} › {sheet}", mime=meta.mime, folder=meta.folder, web_link=meta.web_link, size=None,
                    modified_at=meta.modified_at, uploaded_by=meta.uploaded_by)


def _process_workbook(source, meta: FileMeta, doc_id: int, sheets: list[tuple[str, str]], force: bool) -> str:
    """A workbook whose sheets are separate records (one job summary per sheet): one document per sheet, each read on
    its own; the workbook's own row becomes ``split`` and points at them. Sheets that vanished are marked removed."""
    present: set[str] = set()
    stats = {"jobs": 0, "invoices": 0, "empty": 0, "tables": 0, "rows": 0, "figures": 0, "model": 0, "other": 0}
    layout = workbook_layout(meta.source_ref)  # which layout carries the revenue (Admin → source card → Workbook layout)
    invoices_on, revenue_on = layout in ("auto", "jobsheets"), layout in ("auto", "jobtable")
    if not revenue_on and not any(jobsheet.is_job_summary(text) for _n, text in sheets) and not db.source_has_job_sheets(meta.source_ref):
        revenue_on = True  # nothing to double count: a source with no JOB SUMMARY sheet anywhere has its turnover tables counted whatever the setting
    for name, text in sheets:
        if _state["stop_requested"]:
            db.set_status(doc_id, "pending")
            return "stopped"
        child = sheet_meta(meta, name)
        present.add(child.source_id)
        cid = db.upsert_file_metadata(child.as_dict())
        job = jobsheet.is_job_summary(text)
        table = None if job else jobtable.parse(name, text)
        if job:
            stats["jobs"] += 1
        if table:
            stats["tables"] += 1
        reparse = False  # the sheet is unchanged but the parser is newer than the one that read it: every row again
        if not db.needs_processing(cid, force=force):
            # A job sheet / turnover table that a *model* read before the parsers existed is read again by the parser
            # (exact figures, one document per invoice column or job row); a hand-corrected sheet is left alone.
            row = db.get_document(cid) or {}
            raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
            if (job or table) and row.get("model") not in (jobsheet.MODEL, jobtable.MODEL) and not row.get("overridden"):
                log.info("%s: %s read by %s before, now parsed", child.name, "job sheet" if job else "turnover table", row.get("model"))
            elif table and raw.get("parser") != jobtable.PARSER_VERSION and not row.get("overridden"):
                log.info("%s: turnover table read by parser %s, now %s: read again", child.name, raw.get("parser"), jobtable.PARSER_VERSION)
                reparse = True
            else:
                if job:
                    ids = _sheet_invoice_ids(child, text) if invoices_on else set()
                    present.update(ids)
                    stats["invoices"] += len(ids)
                    stats["empty"] += 1 if not ids else 0
                if table:
                    ids = _table_row_ids(child, table, revenue_on)
                    present.update(ids)
                    stats["rows"] += len(table["jobs"])
                    stats["figures"] += sum(1 for i in ids if jobtable.COL_SEP in i)
                _bump("skipped")
                continue
        _set(current_file=child.name)
        db.set_status(cid, "processing")
        try:
            if job:  # Cormac's job sheets: figures taken straight from the cells, no model
                ids = _read_job_sheet(child, cid, text, force, invoices=invoices_on)
                present.update(ids)
                stats["invoices"] += len(ids)
                stats["empty"] += 1 if not ids else 0
                _bump("processed")
                continue
            if table:  # the turnover workbook: one row per job, figures by column name
                ids = _read_job_table(child, cid, table, force or reparse, revenue=revenue_on)
                present.update(ids)
                stats["rows"] += len(table["jobs"])
                stats["figures"] += sum(1 for i in ids if jobtable.COL_SEP in i)
                _bump("processed")
                continue
            stats["model"] += 1
            fields, model = extract.extract(child, FileContent(mime="text/plain", text=text), text=text)
            db.save_extraction(cid, fields, model)
            db.save_text(cid, text)
            _bump("processed")
        except ValueError as exc:
            db.mark_skipped(cid, str(exc), count=isinstance(exc, ollama.TooSlow))
            _bump("skipped")
        except extract.ApiUnavailable as exc:
            db.set_status(cid, "pending")
            db.set_status(doc_id, "pending")
            _note_error(child.name, str(exc))
            _abort(str(exc))
            return "error"
        except Exception as exc:
            msg = f"{type(exc).__name__}: {str(exc)[:400]}"
            db.mark_error(cid, msg)
            _note_error(child.name, msg)
    gone = db.remove_missing_sheets(meta.source_ref, meta.source_id, present)
    parts = []
    if stats["jobs"]:
        parts.append(f"{stats['jobs']} job summary sheets with {stats['invoices']} invoices"
                     + (f", {stats['empty']} of them with nothing invoiced yet" if stats["empty"] else "")
                     + ("" if invoices_on else " (not counted: the Turnover tables layout is selected)"))
    if stats["tables"]:
        parts.append(f"{stats['tables']} turnover tables with {stats['rows']} job rows"
                     + (f" and {stats['figures']} turnover figures" if stats["figures"] else "")
                     + ("" if revenue_on else " (figures not counted: the Job summary sheets layout is selected)"))
    rest = len(sheets) - stats["jobs"] - stats["tables"]
    if parts and rest:
        parts.append(f"{rest} other sheets read by the document reader")
    detail = "; ".join(parts) if parts else "read by the document reader"
    db.mark_split(doc_id, len(sheets), detail)
    _bump("skipped")  # the workbook row itself holds no figures
    log.info("%s: read as %d sheets (%s; %d no longer present)", meta.name, len(sheets), detail or "no job sheets", gone)
    return "split"


def _sheet_invoice_ids(child: FileMeta, text: str) -> set[str]:
    """The source_ids of the invoice documents a job sheet carries (to keep them when the sheet is unchanged)."""
    parsed = jobsheet.parse(text) or {}
    return {f"{child.source_id}{jobsheet.INV_SEP}{inv['key']}" for inv in parsed.get("invoices", [])}


def workbook_layout(source_ref: int | None) -> str:
    """Which workbook layout carries the company's revenue for this source: 'auto' (both), 'jobsheets' (one JOB
    SUMMARY sheet per job, each invoice column counted) or 'jobtable' (turnover tables, one row per job)."""
    src = db.get_source(source_ref) if source_ref else None
    layout = (src or {}).get("workbook_layout") or "auto"
    return layout if layout in jobtable.LAYOUTS else "auto"


def _child_meta(child: FileMeta, suffix: str, name: str) -> FileMeta:
    return FileMeta(source=child.source, source_ref=child.source_ref, source_id=f"{child.source_id}{suffix}", name=name, mime=child.mime,
                    folder=child.folder, web_link=child.web_link, size=None, modified_at=child.modified_at, uploaded_by=child.uploaded_by)


def _table_row_ids(child: FileMeta, parsed: dict, revenue: bool) -> set[str]:
    """The source_ids of the documents a turnover table carries (to keep them when the sheet is unchanged)."""
    ids: set[str] = set()
    for job in parsed["jobs"]:
        rows = jobtable.turnover_rows(parsed, job) if revenue and parsed["has_turnover"] else []
        ids.update(f"{child.source_id}{jobtable.ROW_SEP}{job['job_no']}{jobtable.COL_SEP}{r['key']}" for r in rows)
        if not rows:
            ids.add(f"{child.source_id}{jobtable.ROW_SEP}{job['job_no']}")
    return ids


def _read_job_table(child: FileMeta, cid: int, parsed: dict, force: bool, revenue: bool = True) -> set[str]:
    """A turnover table: the sheet document summarises it; a job row of a year sheet becomes one sales invoice per
    turnover figure ("Book.xlsx › Turnover and WIH 2026 › 101 Bakers Yard › Turnover 2026"), any other row the
    job's record ("Book.xlsx › Retention › 101 Bakers Yard"). ``revenue`` False = job records only (the owner
    chose the job summary sheets as the source of revenue). Returns the ids present."""
    db.save_extraction(cid, extract.derive(jobtable.sheet_fields(parsed, revenue)), jobtable.MODEL)
    present: set[str] = set()
    for job in parsed["jobs"]:
        base = f"{child.source_id}{jobtable.ROW_SEP}{job['job_no']}"
        label = f"{job['job_no']} {job['project']}".strip() if job.get("project") else f"job {job['job_no']}"
        rows = jobtable.turnover_rows(parsed, job) if revenue and parsed["has_turnover"] else []
        for rev in rows:
            meta = _child_meta(child, f"{jobtable.ROW_SEP}{job['job_no']}{jobtable.COL_SEP}{rev['key']}", f"{child.name} › {label} › {rev['label']}")
            present.add(meta.source_id)
            rid = db.upsert_file_metadata(meta.as_dict())
            if db.needs_processing(rid, force=force):  # a hand-corrected figure stays as corrected
                db.save_extraction(rid, extract.derive(jobtable.revenue_fields(parsed, job, rev)), jobtable.MODEL)
        if not rows:
            meta = _child_meta(child, f"{jobtable.ROW_SEP}{job['job_no']}", f"{child.name} › {label}")
            present.add(meta.source_id)
            rid = db.upsert_file_metadata(meta.as_dict())
            if db.needs_processing(rid, force=force):
                fields = jobtable.job_fields(parsed, job)
                if parsed["has_turnover"] and not revenue:
                    fields["summary"] += " Its turnover figures are not counted: the Job summary sheets layout is selected for this source (Admin → source card → Workbook layout)."
                elif parsed["has_turnover"]:
                    fields["summary"] += " No turnover figure on this row for the year."
                db.save_extraction(rid, extract.derive(fields), jobtable.MODEL)
    return present


def _read_job_sheet(child: FileMeta, cid: int, text: str, force: bool, invoices: bool = True) -> set[str]:
    """A JOB SUMMARY sheet: the sheet document becomes the job record and every invoice column its own sales
    invoice document ("Book.xlsx › 101 › Invoice 4", source_id "<sheet>#inv:<column>"). ``invoices`` False = the
    job record only (the owner chose the turnover tables as the source of revenue). Returns the ids present."""
    parsed = jobsheet.parse(text) or {}
    db.save_extraction(cid, extract.derive(jobsheet.job_fields(parsed)), jobsheet.MODEL)
    present: set[str] = set()
    for inv in parsed.get("invoices", []) if invoices else []:
        inv_meta = FileMeta(source=child.source, source_ref=child.source_ref, source_id=f"{child.source_id}{jobsheet.INV_SEP}{inv['key']}",
                            name=f"{child.name} › {inv['label']}", mime=child.mime, folder=child.folder, web_link=child.web_link,
                            size=None, modified_at=child.modified_at, uploaded_by=child.uploaded_by)
        present.add(inv_meta.source_id)
        iid = db.upsert_file_metadata(inv_meta.as_dict())
        if db.needs_processing(iid, force=force):  # a hand-corrected invoice row stays as corrected
            db.save_extraction(iid, extract.derive(jobsheet.invoice_fields(parsed, inv)), jobsheet.MODEL)
    return present


def reprocess(doc_id: int, provider: str | None = None) -> dict[str, Any]:
    """Re-run extraction for a single stored document (synchronously), discarding hand edits.
    ``provider`` forces a particular reader for this file (e.g. Gemini for a photo Ollama skipped).
    In worker mode the worker does it and this waits for its answer (``REPROCESS_WAIT`` at most)."""
    row = db.get_document(doc_id)
    if row is None:
        raise KeyError(doc_id)
    if worker_mode():
        return _ask_reprocess(doc_id, provider)
    if row["source"] == "demo" or not row.get("source_ref"):
        raise RuntimeError("demo documents have no file behind them")
    src = db.get_source(row["source_ref"])
    if src is None:
        raise RuntimeError("the source for this document has been removed")
    source = open_source(src)
    meta = FileMeta(
        source=row["source"], source_ref=row["source_ref"], source_id=row["source_id"], name=row["name"], mime=row["mime"],
        folder=row["folder"], web_link=row["web_link"], size=row["size"], modified_at=row["modified_at"],
    )
    was_done = row.get("status") == "done"
    db.clear_override(doc_id)  # a re-read discards the hand edit; the last read stays until the new one has succeeded
    db.set_status(doc_id, "processing")
    try:
        content = textract.fetch_part(source, meta)
        if content.text is not None and jobsheet.is_job_summary(content.text):  # a job sheet or one of its invoice rows: no model
            parsed = jobsheet.parse(content.text) or {}
            _, part = textract.split_ref(meta.source_id)
            key = part.split(jobsheet.INV_SEP, 1)[1] if part and jobsheet.INV_SEP in part else None
            if key is None:
                db.save_extraction(doc_id, extract.derive(jobsheet.job_fields(parsed)), jobsheet.MODEL)
            else:
                inv = next((i for i in parsed.get("invoices", []) if i["key"] == key), None)
                if inv is None:
                    raise ValueError(f"invoice column {key} is no longer on the sheet")
                db.save_extraction(doc_id, extract.derive(jobsheet.invoice_fields(parsed, inv)), jobsheet.MODEL)
            dedupe.refresh(); jobs.refresh()
            return db.get_document(doc_id) or {}
        sheet, keys = textract.part_ref(textract.split_ref(meta.source_id)[1])
        table = jobtable.parse(sheet, content.text) if sheet and content.text is not None else None
        if table:  # a turnover table, one of its job rows or one of its turnover figures: no model
            revenue = workbook_layout(meta.source_ref) in ("auto", "jobtable")
            if "row" not in keys:
                db.save_extraction(doc_id, extract.derive(jobtable.sheet_fields(table, revenue)), jobtable.MODEL)
            else:
                job = next((j for j in table["jobs"] if j["job_no"] == keys["row"]), None)
                if job is None:
                    raise ValueError(f"job {keys['row']} is no longer on the sheet")
                if "col" in keys:
                    rev = next((x for x in jobtable.turnover_rows(table, job) if x["key"] == keys["col"]), None)
                    if rev is None:
                        raise ValueError(f"the {keys['col']} figure for job {keys['row']} is no longer on the sheet")
                    db.save_extraction(doc_id, extract.derive(jobtable.revenue_fields(table, job, rev)), jobtable.MODEL)
                else:
                    db.save_extraction(doc_id, extract.derive(jobtable.job_fields(table, job)), jobtable.MODEL)
            dedupe.refresh(); jobs.refresh()
            return db.get_document(doc_id) or {}
        if textract.is_spreadsheet(content.mime):
            sheets = textract.workbook_sheets(content)
            if textract.should_split(sheets):  # Re-read on the workbook row re-reads every sheet document (hand entries on sheets stay: needs_processing)
                _process_workbook(source, meta, doc_id, sheets, force=False)
                dedupe.refresh(); jobs.refresh()
                return db.get_document(doc_id) or {}
        text = extract.plain_text(meta, content)
        fields, model = extract.extract_with(provider, meta, content) if provider else extract.extract(meta, content, text=text)
        fields = extract.keep_good_figures(row, fields, text) if was_done else fields
        db.save_extraction(doc_id, fields, model)
        db.save_text(doc_id, text)
    except ValueError as exc:
        if was_done:
            db.set_status(doc_id, "done")  # the old read stands; the reader's trouble is reported, not stored as the document's state
            raise RuntimeError(f"not read again ({exc}); the earlier read is kept") from exc
        db.mark_skipped(doc_id, str(exc))
    except Exception as exc:
        if was_done:
            db.set_status(doc_id, "done")
            raise RuntimeError(f"not read again ({str(exc)[:200]}); the earlier read is kept") from exc
        db.mark_error(doc_id, f"{type(exc).__name__}: {str(exc)[:400]}")
        raise
    dedupe.refresh(); jobs.refresh()
    return db.get_document(doc_id) or {}


def _ask_reprocess(doc_id: int, provider: str | None) -> dict[str, Any]:
    rid = db.enqueue_request("reprocess", {"doc_id": doc_id, "provider": provider})
    deadline = time.monotonic() + REPROCESS_WAIT
    while time.monotonic() < deadline:
        time.sleep(0.5)
        req = db.get_request(rid)
        if req is None:
            break
        if req["done_at"]:
            result = req["result"] or {}
            if result.get("ok"):
                return result.get("doc") or db.get_document(doc_id) or {}
            kind, err = result.get("kind"), result.get("error") or "the re-read failed"
            if kind == "KeyError":
                raise KeyError(doc_id)
            if kind == "ValueError":
                raise ValueError(err)
            raise RuntimeError(err)
    raise RuntimeError("the worker has not finished reading the file yet; its row updates when it has")


# ------------------------------------------------------------------ uploads


def process_uploaded(src: dict[str, Any], files: list[tuple[str, bytes, str]]) -> list[dict[str, Any]]:
    """Store uploaded files in the source (Drive or folder) and read them right away.
    ``files`` = [(filename, bytes, mime)]. Returns one result dict per file. In worker mode the files are stored
    here and the worker reads them right after: their rows say pending until it has."""
    source = open_source(src)
    results = []
    queued: list[int] = []
    for filename, data, mime in files:
        try:
            meta = source.upload(filename, data, mime)
            if worker_mode():
                queued.append(db.upsert_file_metadata(meta.as_dict()))
                status = "pending"
            else:
                status = _process_one(source, meta, force=False) if settings.llm_ready() else "pending"
            doc = db.get_document(db.upsert_file_metadata(meta.as_dict())) or {}
            results.append({"name": filename, "ok": True, "doc_id": doc.get("id"), "status": doc.get("status", status),
                            "doc_type": doc.get("doc_type"), "total": doc.get("total"), "counterparty": doc.get("counterparty"),
                            "error": doc.get("error"), "web_link": doc.get("web_link")})
        except Exception as exc:
            log.exception("upload of %s failed", filename)
            results.append({"name": filename, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
    if queued and settings.llm_ready():
        db.enqueue_request("read", {"source_id": src["id"], "doc_ids": queued})
    return results


# ------------------------------------------------------------------ watcher / scheduler

_scheduler_started = False
LLM_STATUS_EVERY = 60  # seconds between checks of the document reader (Ollama reachability)
RETRY_RUN_GAP = 60.0  # at least this long between two syncs started for files due another try
MIN_WATCH_SECONDS = 10  # floor for watch_interval_seconds: one delta call per source per interval is cheap for us, not for Graph if faster


def check_for_changes() -> list[int]:
    """One watcher pass: returns the ids of sources that have something new. Drive sources are asked
    through the changes feed; local folders are always re-scanned (cheap, incremental)."""
    changed: list[int] = []
    for src in db.list_sources(include_secrets=True):
        if not src["enabled"]:
            continue
        if src["kind"] == "local":
            changed.append(src["id"])
            continue
        if not src.get("token_json"):
            continue
        try:
            # Google Drive and Microsoft 365 both expose changes_since(cursor) -> (changed, new_cursor)
            cloud = open_source(src)
            has_changes, token = cloud.changes_since(src.get("drive_page_token"))
            now = db.now_iso()
            db.update_source(src["id"], drive_page_token=token, last_change_check=now, **({"last_change_found": now} if has_changes else {}))
            if has_changes:
                changed.append(src["id"])
        except Exception as exc:
            log.warning("change check for %s failed: %s", src["name"], exc)
            db.update_source(src["id"], last_error=f"watch: {type(exc).__name__}: {str(exc)[:200]}")
    _set(last_watch_at=db.now_iso())
    return changed


def start_scheduler() -> None:
    """Background thread: watcher every ``watch_interval_seconds`` (0 = off) and a full sync every
    ``auto_sync_minutes`` (0 = off). Both need a Claude key."""
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    def loop() -> None:
        last_watch = last_full = time.monotonic()
        last_retry = -RETRY_RUN_GAP
        last_llm = -LLM_STATUS_EVERY  # first check right away
        while True:
            time.sleep(15)
            try:
                if time.monotonic() - last_llm >= LLM_STATUS_EVERY:
                    last_llm = time.monotonic()
                    llm.refresh_status()  # keeps the "Ollama connected / unreachable" badge current
                if not IS_WORKER:
                    cache.warm_if_changed()  # the pages' groundwork after a change, before a page asks for it
                if worker_mode():
                    continue  # the worker runs the watcher, the retries and the scheduled syncs
                resume_held()  # runs held while the files backup went
                if config.AUTO_REFS:
                    auto_refs()  # no reader needed: files read before the text search existed get searched by themselves
                if not settings.llm_ready() or not llm.status().get("ok", True):
                    continue  # nothing to read with; the watcher would only produce failed runs
                watch_every = settings.get_int("watch_interval_seconds", 120)
                if watch_every > 0 and time.monotonic() - last_watch >= watch_every and not _state["running"]:
                    last_watch = time.monotonic()
                    changed = check_for_changes()
                    if changed:
                        start(changed, trigger="watch")
                if not _state["running"] and time.monotonic() - last_retry >= RETRY_RUN_GAP:
                    due = db.sources_with_due_retries()  # files a busy reader could not take, whose pause has passed
                    if due:
                        last_retry = time.monotonic()
                        start(due, trigger="retry")
                full_every = settings.get_int("auto_sync_minutes", 0)
                if full_every > 0 and time.monotonic() - last_full >= full_every * 60:
                    last_full = time.monotonic()
                    start(trigger="schedule")
            except Exception:  # pragma: no cover - keep the thread alive
                log.exception("scheduler error")

    threading.Thread(target=loop, daemon=True, name="watcher").start()
