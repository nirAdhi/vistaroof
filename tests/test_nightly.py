"""Scheduled backups: full then incremental file backups into a content store with a manifest per run, restore of
either date into a new folder, retention that never removes what a kept backup needs, the free-space and overlap
guards, a failed run counting for nothing, the nightly schedule and the 36-hour alert, and both backups beside a
running sync: the database copied beside it, the files run pausing it between files and releasing it whatever happens."""
from __future__ import annotations

import hashlib
import os
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import backup, db, extract, nightly, notify, settings, sync

from conftest import wait_sync


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ledger(admin, tmp_path):
    folder = tmp_path / "Docs"
    (folder / "2026").mkdir(parents=True)
    (folder / "INV-1.pdf").write_bytes(b"%PDF-1.4 invoice one")
    (folder / "INV-2.pdf").write_bytes(b"%PDF-1.4 invoice two")
    (folder / "2026" / "receipt.txt").write_text("Chadwicks receipt total 12.50", encoding="utf-8")
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    dest = tmp_path / "usb"
    dest.mkdir()
    settings.set_value("backup_dir", str(dest))
    return folder, dest, src["id"]


def _restored(dest: Path) -> dict[str, str]:
    return {p.relative_to(dest / "files").as_posix(): _sha(p.read_bytes()) for p in (dest / "files").rglob("*") if p.is_file()}


def test_full_then_incremental_then_restore_both_dates(admin, fresh_db, fake_claude, tmp_path):
    folder, dest, sid = _ledger(admin, tmp_path)
    day1 = datetime(2026, 12, 20, 2, 0)
    backup.app_backup()  # the database copy of the first day
    first = nightly.run("full", now=day1)
    assert first["ok"] and first["kind"] == "full" and (first["fetched"], first["unchanged"], first["failed"], first["count"]) == (3, 0, 0, 3)
    objects = sorted(p.name for p in nightly.store_dir().rglob("*") if p.is_file())
    assert objects == sorted({_sha(b"%PDF-1.4 invoice one"), _sha(b"%PDF-1.4 invoice two"), _sha(b"Chadwicks receipt total 12.50")})  # every distinct file once, by its hash
    assert nightly.plan("inc")["to_fetch"] == 0 and nightly.plan("full")["to_fetch"] == 3
    # add, change and delete, then the ledger learns of it
    (folder / "INV-3.pdf").write_bytes(b"%PDF-1.4 invoice three")
    (folder / "INV-2.pdf").write_bytes(b"%PDF-1.4 invoice two, revised")
    later = time.time() + 120
    os.utime(folder / "INV-2.pdf", (later, later))
    (folder / "2026" / "receipt.txt").unlink()
    admin.post(f"/api/admin/sources/{sid}/sync"); wait_sync()
    day2 = datetime(2026, 12, 21, 2, 0)
    p = nightly.plan("inc")
    assert (p["files"], p["to_fetch"], p["bytes"]) == (3, 2, len(b"%PDF-1.4 invoice three") + len(b"%PDF-1.4 invoice two, revised"))
    second = nightly.run("inc", now=day2)
    assert second["ok"] and (second["fetched"], second["unchanged"], second["count"]) == (2, 1, 3)  # only the new and the changed file were fetched
    assert len([p for p in nightly.store_dir().rglob("*") if p.is_file()]) == 5  # the old content stays for the first day's backup
    # the source is untouched
    assert sorted(p.name for p in folder.rglob("*") if p.is_file()) == ["INV-1.pdf", "INV-2.pdf", "INV-3.pdf"]
    # restore each date into a new folder and compare every hash
    r1 = nightly.restore("2026-12-20", tmp_path / "restore-1")
    assert r1["manifest"] == first["name"] and r1["files"] == 3 and r1["missing"] == [] and r1["database"] is None  # the database copy is dated today: none that old
    assert _restored(tmp_path / "restore-1") == {"Docs/INV-1.pdf": _sha(b"%PDF-1.4 invoice one"), "Docs/INV-2.pdf": _sha(b"%PDF-1.4 invoice two"), "Docs/2026/receipt.txt": _sha(b"Chadwicks receipt total 12.50")}
    r2 = nightly.restore("2026-12-21", tmp_path / "restore-2")
    assert r2["manifest"] == second["name"] and r2["files"] == 3
    assert _restored(tmp_path / "restore-2") == {"Docs/INV-1.pdf": _sha(b"%PDF-1.4 invoice one"), "Docs/INV-2.pdf": _sha(b"%PDF-1.4 invoice two, revised"), "Docs/INV-3.pdf": _sha(b"%PDF-1.4 invoice three")}
    r3 = nightly.restore(datetime.now().strftime("%Y-%m-%d"), tmp_path / "restore-3")  # today: the newest files backup before it, and today's database copy
    assert r3["manifest"] == second["name"] and r3["database"].startswith("ledger-app-") and (tmp_path / "restore-3" / "db" / r3["database"]).stat().st_size > 100
    with pytest.raises(ValueError):
        nightly.restore("2026-12-21", tmp_path / "restore-2")  # never into a folder with anything in it
    with pytest.raises(ValueError):
        nightly.restore("2026-12-19", tmp_path / "restore-4")  # nothing that old
    from app.restore_backup import main
    assert main(["--date", "2026-12-21", "--to", str(tmp_path / "restore-5"), "--only", "files"]) == 0 and (tmp_path / "restore-5" / "restored-manifest.json").exists()
    assert main(["--date", "2026-12-21", "--to", str(tmp_path / "restore-5")]) == 2
    # Admin's view
    o = admin.get("/api/admin/backups").json()["nightly"]
    assert o["full"]["name"] == first["name"] and o["inc"]["name"] == second["name"] and o["inc"]["count"] == 3 and o["files_error"] is None and o["manifests"] == 2
    assert o["next"]["files_kind"] in ("inc", "full") and o["plan"]["to_fetch"] == 0 and o["store_bytes"] > 0


def test_retention_keeps_daily_and_monthly_backups_and_every_file_they_need(admin, fresh_db, fake_claude, tmp_path):
    folder, dest, sid = _ledger(admin, tmp_path)
    settings.set_many({"backup_keep_days": "2", "backup_keep_monthly": "1"})
    full1 = nightly.run("full", now=datetime(2026, 12, 6, 2, 0))  # the first Sunday
    (folder / "INV-1.pdf").write_bytes(b"%PDF-1.4 invoice one, v2"); os.utime(folder / "INV-1.pdf", (time.time() + 60,) * 2)
    admin.post(f"/api/admin/sources/{sid}/sync"); wait_sync()
    inc1 = nightly.run("inc", now=datetime(2026, 12, 7, 2, 0))
    (folder / "INV-1.pdf").write_bytes(b"%PDF-1.4 invoice one, v3"); os.utime(folder / "INV-1.pdf", (time.time() + 120,) * 2)
    admin.post(f"/api/admin/sources/{sid}/sync"); wait_sync()
    inc2 = nightly.run("inc", now=datetime(2026, 12, 8, 2, 0))
    kept = {m["name"] for m in nightly.manifests()}
    assert kept == {full1["name"], inc1["name"], inc2["name"]}  # two daily plus the monthly full
    (folder / "INV-1.pdf").write_bytes(b"%PDF-1.4 invoice one, v4"); os.utime(folder / "INV-1.pdf", (time.time() + 180,) * 2)
    admin.post(f"/api/admin/sources/{sid}/sync"); wait_sync()
    inc3 = nightly.run("inc", now=datetime(2026, 12, 9, 2, 0))
    assert inc3["removed"] == {"manifests": 1, "objects": 1}  # the first incremental went, with the one file only it needed (v2)
    kept = {m["name"] for m in nightly.manifests()}
    assert kept == {full1["name"], inc2["name"], inc3["name"]}
    objects = {p.name for p in nightly.store_dir().rglob("*") if p.is_file()}
    assert _sha(b"%PDF-1.4 invoice one, v2") not in objects
    assert {_sha(b"%PDF-1.4 invoice one"), _sha(b"%PDF-1.4 invoice one, v3"), _sha(b"%PDF-1.4 invoice one, v4"), _sha(b"%PDF-1.4 invoice two")} <= objects  # what the kept backups need stays
    assert nightly.restore("2026-12-06", tmp_path / "r")["files"] == 3  # the monthly full still restores whole


def test_a_run_that_cannot_start_or_fails_counts_for_nothing(admin, fresh_db, fake_claude, tmp_path, monkeypatch):
    folder, dest, sid = _ledger(admin, tmp_path)
    first = nightly.run("full", now=datetime(2026, 12, 20, 2, 0))
    objects_before = {p.name for p in nightly.store_dir().rglob("*") if p.is_file()}
    # under the free space kept: not started, the warning recorded
    real = shutil.disk_usage
    monkeypatch.setattr(shutil, "disk_usage", lambda p: real(p)._replace(free=5 * 1024 ** 3) if hasattr(real(p), "_replace") else real(p))
    p = nightly.plan("inc")
    assert p["allowed"] is False and p["free_after"] < p["min_free_bytes"]
    with pytest.raises(RuntimeError, match="would leave"):
        nightly.run("inc", now=datetime(2026, 12, 21, 2, 0))
    r = admin.post("/api/admin/backups/files/inc")
    assert r.status_code == 400 and "under the 10 GB" in r.json()["detail"]
    monkeypatch.setattr(shutil, "disk_usage", real)
    # a sync that never reaches a gap between files: the run waits, says so on the card, and is tried again every 15 minutes
    real_running, real_paused = sync.is_running, sync.is_paused
    monkeypatch.setattr(sync, "is_running", lambda: True)
    monkeypatch.setattr(sync, "is_paused", lambda: False)
    monkeypatch.setattr(nightly, "PAUSE_WAIT_SECONDS", 0.3)
    with pytest.raises(nightly.Waiting, match="the sync to pause"):
        nightly.run("inc")
    assert sync.pause_request() is not None  # the request stands: the sync pauses at its next gap, the next try finds it paused
    settings.set_many({"backup_files_last_date": "", "backup_files_last_try": "", "backup_db_last_date": "2026-12-21"})
    did = nightly.tick(datetime(2026, 12, 21, 2, 0))
    assert did["files"].startswith("waiting: Incremental files backup: waiting for the sync to pause") and "every 15 minutes" in did["files"]
    assert "the sync to pause" in admin.get("/api/admin/backups").json()["nightly"]["waiting"]
    assert nightly.tick(datetime(2026, 12, 21, 2, 10)) == {}  # not yet
    assert nightly.tick(datetime(2026, 12, 21, 2, 15))["files"].startswith("waiting")  # tried again after 15 minutes, not the next night
    assert backup.status()["running"] is False and settings.get("backup_files_last_error") == ""  # waiting is not a failure
    r = admin.post("/api/admin/backups/files/inc")  # the button: the run waits in the background, not refused
    assert r.status_code == 200
    for _ in range(100):
        if not backup.status()["running"]:
            break
        time.sleep(0.05)
    assert backup.status()["phase"] == "waiting"
    monkeypatch.setattr(sync, "is_running", real_running)
    monkeypatch.setattr(sync, "is_paused", real_paused)
    monkeypatch.setattr(nightly, "PAUSE_WAIT_SECONDS", 900.0)
    sync.release_pause()
    settings.set_value("backup_files_last_try", "")
    did = nightly.tick(datetime(2026, 12, 21, 2, 30))  # the sync idle again: the run goes, the waiting line clears
    assert did["files"]["ok"] and admin.get("/api/admin/backups").json()["nightly"]["waiting"] is None
    held, held_ok = did["files"], settings.get("backup_inc_last_ok")
    settings.set_value("backup_db_last_date", "")
    # a run stopped half way: written as not ok, never a base, never counted, nothing removed
    (folder / "INV-1.pdf").write_bytes(b"%PDF-1.4 invoice one, v2"); os.utime(folder / "INV-1.pdf", (time.time() + 60,) * 2)
    (folder / "INV-2.pdf").write_bytes(b"%PDF-1.4 invoice two, v2"); os.utime(folder / "INV-2.pdf", (time.time() + 60,) * 2)
    admin.post(f"/api/admin/sources/{sid}/sync"); wait_sync()
    real_open = nightly.open_source

    def stopping(src_row):  # the admin presses Stop while the first file is being fetched
        source = real_open(src_row)
        real_fetch = source.fetch

        def fetch(meta):
            out = real_fetch(meta)
            backup.stop()
            return out
        source.fetch = fetch
        return source
    monkeypatch.setattr(nightly, "open_source", stopping)
    out = nightly.run("inc", now=datetime(2026, 12, 21, 2, 0))
    monkeypatch.setattr(nightly, "open_source", real_open)
    assert out["ok"] is False and "stopped" in out["error"], out
    assert nightly.latest_good()["name"] == held["name"] and settings.get("backup_inc_last_ok") == held_ok
    assert settings.get("backup_files_last_error") and objects_before <= {p.name for p in nightly.store_dir().rglob("*") if p.is_file()}
    assert len(nightly.manifests(ok_only=False)) == 3 and len(nightly.manifests()) == 2
    assert admin.get("/api/admin/backups").json()["nightly"]["files_error"]
    good = nightly.run("inc", now=datetime(2026, 12, 22, 2, 0))  # the next good run is based on the full, not the failed one
    assert good["ok"] and good["fetched"] == 2 and settings.get("backup_files_last_error") == ""
    # the sources unreachable: every file fails, the run is not good
    monkeypatch.setattr(nightly, "open_source", lambda src_row: (_ for _ in ()).throw(RuntimeError("no network")))
    bad = nightly.run("full", now=datetime(2026, 12, 23, 2, 0))
    assert bad["ok"] is False and "not reachable" in bad["error"] and bad["failed"] == 3 and nightly.latest_good()["name"] == good["name"]
    assert sync.pause_request() is None  # a run that failed has released the sync all the same


def test_the_nightly_schedule_and_the_alert(admin, fresh_db, fake_claude, tmp_path, monkeypatch):
    folder, dest, sid = _ledger(admin, tmp_path)
    sent = []
    monkeypatch.setattr(notify, "send", lambda subject, body, **kw: sent.append(subject) or True)
    day = datetime(2026, 12, 23, 0, 30)  # a Wednesday
    assert nightly.tick(day) == {}
    assert nightly.kind_for(day.date()) == "full"  # the first ever run is a full
    did = nightly.tick(day.replace(hour=2, minute=0))
    assert did["db"].startswith("ledger-app-") and did["files"]["kind"] == "full" and did["files"]["ok"]  # both caught up at 02:00
    assert nightly.tick(day.replace(hour=2, minute=1)) == {}  # once a day
    assert nightly.kind_for(datetime(2026, 12, 24).date()) == "inc" and nightly.kind_for(datetime(2027, 1, 3).date()) == "full"  # the first Sunday of January
    assert nightly.first_sunday(datetime(2027, 1, 10).date()) is False
    nxt = nightly.next_runs(day.replace(hour=2, minute=1))
    assert nxt == {"db": "2026-12-24T01:00", "files": "2026-12-24T02:00", "files_kind": "inc"}
    did = nightly.tick(datetime(2026, 12, 24, 2, 0))
    assert did["files"]["kind"] == "inc" and did["db"].startswith("ledger-app-")
    did = nightly.tick(datetime(2027, 1, 3, 2, 0))
    assert did["files"]["kind"] == "full"
    # the alert: nothing has succeeded for 36 hours
    STALE = "Backups: none has succeeded for 36 hours"
    assert STALE not in sent  # (the reader's own alerts may pass through the same door)
    old = (datetime.now().astimezone() - timedelta(hours=37)).isoformat(timespec="seconds")
    settings.set_many({"backup_last_ok": old, "backup_inc_last_ok": old, "backup_full_last_ok": old, "backup_db_last_date": "2027-01-03", "backup_files_last_date": "2027-01-03"})
    assert nightly.stale_for() >= 36 * 3600
    assert nightly.tick(datetime(2027, 1, 3, 3, 0)).get("alert") is True and sent.count(STALE) == 1
    assert admin.get("/api/admin/backups").json()["nightly"]["stale_hours"] >= 36
    # the buttons run in the background
    settings.set_many({"backup_last_ok": "", "backup_inc_last_ok": "", "backup_full_last_ok": ""})
    r = admin.post("/api/admin/backups/files/inc")
    assert r.status_code == 200 and r.json()["plan"]["files"] == 3
    for _ in range(200):
        if not backup.status()["running"]:
            break
        time.sleep(0.05)
    assert backup.status()["phase"] == "done" and settings.get("backup_inc_last_ok")


def test_the_database_copy_is_integrity_checked_and_a_bad_folder_is_reported_at_startup(admin, fresh_db, tmp_path):
    good = tmp_path / "ok.db"
    import sqlite3
    sqlite3.connect(good).execute("CREATE TABLE t (x)").connection.close()
    backup._integrity(str(good))
    (tmp_path / "bad.db").write_bytes(b"not a database at all")
    with pytest.raises(Exception):
        backup._integrity(str(tmp_path / "bad.db"))
    settings.set_value("backup_dir", str(tmp_path / "missing"))
    problem = backup.check_at_startup()
    assert problem and "chown -R 1000:1000" in problem and backup.startup_problem() == problem
    assert admin.get("/api/admin/backups").json()["startup_problem"] == problem
    (tmp_path / "missing").mkdir()
    assert backup.check_at_startup() is None and backup.startup_problem() is None


def test_both_backups_run_beside_a_sync_which_pauses_between_files_and_reads_each_file_once(admin, fresh_db, fake_claude, tmp_path, monkeypatch):
    folder, dest, sid = _ledger(admin, tmp_path)
    names = [f"note-{i}.txt" for i in range(10)]
    for n in names:
        (folder / n).write_text(f"Supplier invoice {n} total 10.00", encoding="utf-8")
    seen: list[str] = []
    real_call = extract._call_model

    def slow(blocks):  # every file takes a moment in the reader, so the sync is going while the backups run
        seen.append(blocks[-1]["text"].split("File name: ", 1)[1].split("\n", 1)[0])
        time.sleep(0.5)
        return real_call(blocks)
    monkeypatch.setattr(extract, "_call_model", slow)
    paused_seen: list[bool] = []
    known: list[int] = []  # the files the ledger knew when the backup fetched: a paused sync records no new file meanwhile
    real_open = nightly.open_source

    def watching(src_row):  # what the backup sees while it fetches: the sync stands between files, nothing in flight
        source = real_open(src_row)
        real_fetch = source.fetch

        def fetch(meta):
            paused_seen.append(sync.is_paused() and sync._state["in_flight"] == 0 and sync.status()["running"])
            known.append(len(db.file_rows()))
            return real_fetch(meta)
        source.fetch = fetch
        return source
    monkeypatch.setattr(nightly, "open_source", watching)
    admin.post(f"/api/admin/sources/{sid}/sync")
    for _ in range(200):
        if sync.status()["processed"] >= 1:
            break
        time.sleep(0.05)
    assert sync.status()["running"]
    # 01:00: the database copy runs beside the sync
    day = datetime(2026, 12, 23, 1, 0)
    did = nightly.tick(day)
    assert did["db"].startswith("ledger-app-") and "files" not in did
    assert sync.status()["running"] and sync.is_paused() is False  # the sync was not touched
    # 02:00: the files run pauses the sync between files, fetches every file, then lets it go on
    did = nightly.tick(day.replace(hour=2))
    assert did["files"]["ok"] and did["files"]["kind"] == "full" and did["files"]["failed"] == 0
    assert paused_seen and all(paused_seen)
    assert 3 < did["files"]["count"] <= 13 and did["files"]["count"] == known[0] == known[-1]  # every file the ledger knew, none recorded while it stood still
    assert sync.pause_request() is None  # released
    wait_sync()
    st = sync.status()
    assert st["paused"] is False and st["in_flight"] == 0 and st["processed"] == 10 and st["errors"] == 0
    assert sorted(seen) == sorted(names)  # every file read once, none twice
    run = db.last_runs(1)[0]
    assert run["status"] == "done" and run["processed"] == 10
    assert admin.get("/api/admin/backups").json()["nightly"]["waiting"] is None
    # a sync asked for while the files backup holds the sync waits, and starts when the hold is released
    (folder / names[0]).write_text("Supplier invoice note-0 total 11.00", encoding="utf-8"); os.utime(folder / names[0], (time.time() + 60,) * 2)
    sync.request_pause("a test")
    admin.post(f"/api/admin/sources/{sid}/sync")
    time.sleep(0.3)
    assert sync.status()["running"] is False and sync._rerun
    assert sync.resume_held() is False  # still held
    sync.release_pause()
    assert sync.resume_held() is True
    wait_sync()
    assert seen.count(names[0]) == 2 and len(seen) == 11  # the changed file read again, nothing else
    # a files run that is stopped (or fails) while the sync is paused releases it all the same
    for n in names[1:3]:
        (folder / n).write_text(f"Supplier invoice {n} total 12.00", encoding="utf-8"); os.utime(folder / n, (time.time() + 120,) * 2)

    def stopping(src_row):  # the admin presses Stop during the first fetch
        source = real_open(src_row)
        real_fetch = source.fetch

        def fetch(meta):
            out = real_fetch(meta)
            backup.stop()
            return out
        source.fetch = fetch
        return source
    monkeypatch.setattr(nightly, "open_source", stopping)
    admin.post(f"/api/admin/sources/{sid}/sync")
    for _ in range(200):
        if sync.status()["running"] and sync.status()["phase"] == "processing":
            break
        time.sleep(0.05)
    settings.set_many({"backup_files_last_date": "", "backup_files_last_try": ""})
    did = nightly.tick(datetime(2026, 12, 24, 2, 0))
    assert did["files"]["ok"] is False and "stopped" in did["files"]["error"]
    assert sync.pause_request() is None
    wait_sync()
    assert db.last_runs(1)[0]["status"] == "done" and seen.count(names[1]) == 2 and seen.count(names[2]) == 2 and len(seen) == 13
