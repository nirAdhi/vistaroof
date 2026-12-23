"""Speed without a change of figure: the page cache follows the ledger, the preparation is memoised per document list,
the text pass reads the stored text, and the worker process takes the web's requests."""
from __future__ import annotations

import threading
import time

from app import analytics, cache, config, db, jobs, sync

from conftest import CANNED, wait_sync
from test_home import _invoice, _record

BILL = {**CANNED["default"], "counterparty_role": "supplier", "direction": "money_out", "doc_type": "supplier_invoice"}


def test_pages_are_cached_until_the_ledger_changes_and_the_figures_endpoint_lists_every_job(admin, fresh_db):
    _record("C270", "Oak Drive 1.01 (job 270)", "Harbour Homes", 2026, 200000, 30)
    _record("C238", "Elm Court (job 238)", "Harbour Homes", 2026, 100000, 25)
    inv = _invoice("inv1.pdf", "Membrane Supplies", 70000, "2026-02-10", "Oak Drive 1.01 (job 270)")
    cache.clear()
    admin.get("/api/clients")  # the first page of a fresh ledger stores the clients' display names: a settings change that drops the cache once
    before = dict(cache.stats)
    a = admin.get("/api/clients").json()
    b = admin.get("/api/clients").json()
    assert a == b and cache.stats["hits"] - before["hits"] >= 1  # the second answer came from the cache
    by_job = {pj["name"]: pj for c in a for pj in c["jobs"]}
    assert by_job["Oak Drive 1.01 (job 270)"]["paid_out_to_date"] == 70000 and by_job["Elm Court (job 238)"]["paid_out_to_date"] == 0
    # a hand edit moves the ledger's version: the next answer is built anew
    assert admin.patch(f"/api/documents/{inv}", json={"project": "Elm Court (job 238)"}).status_code == 200
    by_job = {pj["name"]: pj for c in admin.get("/api/clients").json() for pj in c["jobs"]}
    assert by_job["Elm Court (job 238)"]["paid_out_to_date"] == 70000 and by_job["Oak Drive 1.01 (job 270)"]["paid_out_to_date"] == 0
    # one document list per version, one preparation and one directory per list
    docs = db.cached_done_documents()
    assert docs is db.cached_done_documents()
    assert analytics.with_vat(docs, "excl") is analytics.with_vat(docs, "excl")
    assert jobs.directory(docs) is jobs.directory(docs)
    assert analytics._docs_by_job(docs) is analytics._docs_by_job(docs)
    fresh = db.all_done_documents()
    assert analytics.with_vat(fresh, "excl") == analytics.with_vat(docs, "excl")  # a new list builds anew, to the same result
    # the figures endpoint: every job's figures, the Home cards, for the before/after comparison on the server
    f = admin.get("/api/admin/figures").json()
    rows = {r["job"]: r for r in f["jobs"]}
    assert rows["Elm Court (job 238)"]["paid_out_to_date"] == 70000 and rows["Elm Court (job 238)"]["client"] == "Harbour Homes"
    assert any(c["full_name"] == "Elm Court (job 238)" and c["cost"] == 70000 for c in f["home"]["cards"])
    # a job page for a name the directory does not know is an answer, not a crash
    assert admin.get("/api/jobs", params={"name": jobs.NO_PROJECT}).status_code in (200, 404)
    with db.connect() as conn:
        names = {r[1] for r in conn.execute("PRAGMA index_list(documents)")}
    assert {"idx_documents_number", "idx_documents_project", "idx_documents_source_status"} <= names


def test_the_text_pass_reads_the_stored_text_not_the_file(admin, fresh_db, fake_claude, tmp_path, monkeypatch):
    folder = tmp_path / "Docs"; folder.mkdir()
    (folder / "felt.txt").write_text("INVOICE 9001\nYour ref: C274\nItem felt 10 rolls 300.00\nTotal 300.00")
    fake_claude.by_name["felt.txt"] = {**BILL, "counterparty": "Felt Co", "document_number": "9001", "category": "materials_roofing", "project": None, "subtotal": 300, "vat_amount": 0, "total": 300}
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    doc = next(d for d in admin.get("/api/documents?limit=50&from=2000-01-01").json() if d["name"] == "felt.txt")
    assert (db.get_text(doc["id"]) or "").startswith("INVOICE 9001")  # the text kept with the read
    db.set_text_refs(doc["id"], "", None, 0)  # as if judged under older rules: due the text pass again

    def no_fetch(*_a, **_k):
        raise AssertionError("the file was fetched although its text is stored")
    monkeypatch.setattr(sync.textract, "fetch_part", no_fetch)
    admin.post(f"/api/admin/sources/{src['id']}/refs"); wait_sync()
    assert db.documents_without_refs(src["id"], scan_version=sync.SCAN_VERSION) == []
    assert "274" in (db.get_document(doc["id"]) or {}).get("text_refs", "")  # the reference was searched in the stored text


def test_in_worker_mode_the_web_asks_and_the_worker_does(admin, fresh_db, fake_claude, tmp_path, monkeypatch):
    folder = tmp_path / "Docs"; folder.mkdir()
    (folder / "a.pdf").write_bytes(b"%PDF-1.4 a")
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    monkeypatch.setattr(config, "SYNC_WORKER", True)  # this process is the web process: it asks
    monkeypatch.setattr(sync, "IS_WORKER", False)
    sync._snap_cache = None
    assert admin.post(f"/api/admin/sources/{src['id']}/sync").json()["started"] is True
    assert db.pending_requests("sync") == 1
    st = admin.get("/api/sync/status").json()
    assert st["running"] is False and st["worker"]["alive"] is False and st["pending_requests"] == 1  # no worker has answered yet
    # the worker's side of the table
    monkeypatch.setattr(sync, "IS_WORKER", True)
    db.runtime_set(sync.HEARTBEAT_KEY, {"pid": 1})
    assert sync.handle_requests() == 1
    wait_sync()
    monkeypatch.setattr(sync, "IS_WORKER", False)
    sync._snap_cache = None
    st = admin.get("/api/sync/status").json()
    assert st["running"] is False and st["phase"] == "done" and st["processed"] == 1 and st["worker"]["alive"] is True and st["pending_requests"] == 0
    doc = admin.get("/api/documents?limit=50&from=2000-01-01").json()[0]
    assert doc["status"] == "done"
    # a re-read: the web waits for the worker's answer
    def serve() -> None:
        time.sleep(0.3)
        sync.IS_WORKER = True
        try:
            sync.handle_requests()
        finally:
            time.sleep(1.0)
            sync.IS_WORKER = False
    threading.Thread(target=serve, daemon=True).start()
    r = admin.post(f"/api/documents/{doc['id']}/reprocess")
    assert r.status_code == 200 and r.json()["status"] == "done", r.text
    # a stop with nothing running, and the shared revision the other process's caches follow
    monkeypatch.setattr(sync, "IS_WORKER", True)
    db.enqueue_request("stop")
    sync.handle_requests()
    assert db.pending_requests() == 0
    v = db.ledger_version()
    db._touch()
    assert db.flush_shared() is True and db.ledger_version() != v and db.flush_shared() is False
