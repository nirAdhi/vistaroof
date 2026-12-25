"""Scheduled backups: the database every night, the invoice files every night (incremental) and in full on the
first Sunday of the month, under ``backup_dir`` beside the backups the Admin buttons make.

Layout under the backup folder::

    ledger-app-<stamp>.zip              the database copy (``backup.app_backup``: integrity-checked; kept 14 days)
    files/store/<aa>/<sha256>           every distinct file once, named by its SHA-256
    files/manifests/<stamp>-<inc|full>.json   one manifest per run: every file the ledger knew, with its hash

A manifest lists the whole set of files as of its run, so any date restores by itself: no chain of incrementals is
replayed. An incremental run fetches only files that are new or changed (size or modified time) since the last good
manifest and copies the rest of the entries across; a full run fetches every file again, hashes it and checks the
stored copy. A file that vanished from a source is simply absent from the new manifest and stays in the older ones.

Retention keeps the newest ``backup_keep_days`` daily manifests (one per day) and the newest ``backup_keep_monthly``
full manifests, then removes the stored files no kept manifest names. A run that failed or was stopped is written
with ``ok: false``: it is never a base, never counts as good and never removes anything.

Before a run the bytes to write are estimated from the ledger's file sizes; the run does not start when that would
leave under ``backup_min_free_gb`` free. A run never starts while a sync or another backup is going. Nothing is ever
written to a source.

``restore(date, dest)`` writes the files of the newest good manifest on or before that date, and the database copy of
that date, into a new folder (``python -m app.restore_backup``). Live data is never touched.
"""
from __future__ import annotations

import hashlib
import json
import logging
import shutil
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import backup, config, db, notify, settings
from .sources import FileMeta, open_source

log = logging.getLogger(__name__)

DEFAULTS = {"backup_db_time": "01:00", "backup_files_time": "02:00", "backup_keep_days": 14, "backup_keep_monthly": 3, "backup_min_free_gb": 10}
STALE_HOURS = 36  # no backup of any kind succeeded for this long: an alert
RETRY_SECONDS = 900  # a run that could not start (waiting, failed) is tried again after this, not the next night
PAUSE_WAIT_SECONDS = 900.0  # how long a files run waits for a running sync to reach a gap between files (a file in the reader can take minutes)
_lock = threading.Lock()


# ------------------------------------------------------------------ settings and paths


def setting(key: str) -> Any:
    v = settings.get(key, "") or ""
    if isinstance(DEFAULTS[key], int):
        try:
            return int(v)
        except ValueError:
            return DEFAULTS[key]
    return v.strip() or DEFAULTS[key]


def files_root() -> Path:
    return backup.backup_dir() / "files"


def store_dir() -> Path:
    return files_root() / "store"


def manifests_dir() -> Path:
    return files_root() / "manifests"


def _object_path(sha: str) -> Path:
    return store_dir() / sha[:2] / sha


# ------------------------------------------------------------------ manifests


def manifests(ok_only: bool = True) -> list[dict[str, Any]]:
    """Every manifest's header (no file list), newest first."""
    d = manifests_dir()
    if not d.is_dir():
        return []
    out = []
    for p in d.glob("*.json"):
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if ok_only and not m.get("ok"):
            continue
        out.append({**{k: m.get(k) for k in ("name", "kind", "started", "finished", "ok", "count", "bytes", "new_bytes", "fetched", "unchanged", "failed", "error")}, "path": str(p)})
    out.sort(key=lambda m: m["name"] or "", reverse=True)
    return out


def load_manifest(name: str) -> dict[str, Any] | None:
    p = manifests_dir() / f"{name}.json"
    if not p.is_file() or p.parent.resolve() != manifests_dir().resolve():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def latest_good(kind: str | None = None) -> dict[str, Any] | None:
    for m in manifests():
        if kind is None or m["kind"] == kind:
            return m
    return None


def _key(row: dict[str, Any]) -> str:
    return f"{row.get('source_ref')}:{row.get('source_id')}"


# ------------------------------------------------------------------ estimates and guards


def _current_rows() -> list[dict[str, Any]]:
    return db.file_rows()


def plan(kind: str, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """What a run of ``kind`` would do: the files, those to fetch, the bytes to write, the free space after."""
    rows = _current_rows() if rows is None else rows
    base = latest_good()
    entries = {e["key"]: e for e in (load_manifest(base["name"]) or {}).get("files", [])} if base else {}
    to_fetch = []
    for r in rows:
        prev = entries.get(_key(r))
        same = prev and prev.get("size") == r.get("size") and prev.get("modified_at") == (r.get("modified_at") or "") and prev.get("sha256") and _object_path(prev["sha256"]).is_file()
        if kind == "full" or not same:
            to_fetch.append(r)
    new_bytes = sum(int(r.get("size") or 0) for r in to_fetch)  # the most the run writes: a file already in the store costs nothing more
    try:
        free = shutil.disk_usage(backup.backup_dir()).free if backup.backup_dir().is_dir() else None
    except OSError:
        free = None
    min_free = setting("backup_min_free_gb") * 1024 ** 3
    return {"kind": kind, "files": len(rows), "to_fetch": len(to_fetch), "bytes": new_bytes, "total_bytes": sum(int(r.get("size") or 0) for r in rows),
            "free_bytes": free, "free_after": None if free is None else free - new_bytes, "min_free_bytes": min_free,
            "allowed": free is not None and free - new_bytes >= min_free, "first": base is None}


class Waiting(RuntimeError):
    """The run could not start yet and is tried again in RETRY_SECONDS: not a failure."""


def busy(claimed: bool = False) -> str | None:
    """Why a run cannot start now: another backup is going. A sync is no reason: the database is copied beside it
    (SQLite's online backup is safe while the app writes) and a files run pauses it between files (``hold_sync``).
    ``claimed``: the backup slot was taken by ``start()`` for this very run."""
    if not claimed and backup.status()["running"]:
        return "another backup is running"
    return None


def _waiting(what: str, why: str, now: datetime | None = None) -> str:
    """Record what a run waits for, for the Backups card ("waiting for…"), and say it."""
    since = (now or datetime.now()).strftime("%H:%M")
    text = f"{what}: waiting for {why} (since {since}; tried again every {RETRY_SECONDS // 60} minutes)"
    settings.set_value("backup_waiting", text)
    return text


def hold_sync(what: str, wait: float | None = None) -> None:
    """Ask the sync to stand still between files and to hold new runs while the files backup fetches, and wait until it
    does. A sync that is not running is only held. Raises ``Waiting`` when a running sync has not reached a gap
    within ``wait`` seconds (a file in the reader can take minutes): the request stands, so the sync pauses at its
    next gap and the run tried again in RETRY_SECONDS finds it paused. ``release_sync`` always follows a run."""
    from . import sync
    sync.request_pause(what)
    deadline = time.monotonic() + (PAUSE_WAIT_SECONDS if wait is None else wait)
    renewed = time.monotonic()
    while sync.is_running() and not sync.is_paused():
        if backup._state["stop"]:
            sync.release_pause()
            raise InterruptedError("stopped by the admin")
        if time.monotonic() >= deadline:
            sync.request_pause(what, seconds=RETRY_SECONDS + sync.PAUSE_GRACE)  # stands until the next try
            raise Waiting("the sync to pause between files")
        if time.monotonic() - renewed > 30:
            sync.request_pause(what)
            renewed = time.monotonic()
        backup._set(message="Waiting for the sync to pause between files…")
        time.sleep(1.0)


def release_sync() -> None:
    from . import sync
    sync.release_pause()


# ------------------------------------------------------------------ the runs


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _store(data: bytes, sha: str) -> bool:
    """Put the content in the store if it is not there yet. Returns True when written."""
    p = _object_path(sha)
    if p.is_file() and p.stat().st_size == len(data):
        return False
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(p)
    return True


def _verify(sha: str) -> bool:
    p = _object_path(sha)
    try:
        return p.is_file() and _sha(p.read_bytes()) == sha
    except OSError:
        return False


def run(kind: str, trigger: str = "scheduled", now: datetime | None = None, claimed: bool = False) -> dict[str, Any]:
    """An incremental or full files backup, synchronously. Writes the manifest (``ok`` true or false) and, after a
    good run, applies retention. Raises nothing for one file's failure; raises for a run that could not start."""
    if kind not in ("inc", "full"):
        raise ValueError("kind must be inc or full")
    why = busy(claimed)
    if why:
        raise RuntimeError(f"not started: {why}")
    info = backup.dir_info()
    if not info["writable"]:
        raise RuntimeError(f"backup folder {info['path']}: {info.get('problem', 'not writable')}")
    rows = _current_rows()
    p = plan(kind, rows)
    if not p["allowed"]:
        free_gb = (p["free_bytes"] or 0) / 1024 ** 3
        after = (p["free_after"] or 0) / 1024 ** 3
        raise RuntimeError(f"not started: a {kind} backup of about {p['bytes'] / 1024 ** 3:.1f} GB would leave {after:.1f} GB free "
                           f"({free_gb:.1f} GB free now, under the {setting('backup_min_free_gb')} GB kept free)")
    base = latest_good()
    base_entries = {e["key"]: e for e in (load_manifest(base["name"]) or {}).get("files", [])} if base else {}
    name = f"{(now or datetime.now()).strftime('%Y%m%d-%H%M%S')}-{kind}"
    started = (now.astimezone(timezone.utc) if now and now.tzinfo else now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    backup._set(running=True, kind=f"files-{kind}", phase="waiting", message="Waiting for the sync to pause between files…", total=len(rows), done=0, bytes=0, errors=[],
                started_at=started, finished_at=None, last_name=name, **({} if claimed else {"stop": False}))
    try:
        hold_sync(f"the {'full' if kind == 'full' else 'incremental'} files backup")  # a running sync stands still between files; new runs wait
    except BaseException as exc:
        if isinstance(exc, Waiting):
            backup._set(running=False, phase="waiting", message=f"Files backup waiting for {exc}", finished_at=None)
        else:
            release_sync()
            backup._set(running=False, phase="stopped" if isinstance(exc, InterruptedError) else "failed", message=f"Files backup not started: {exc}",
                        finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        raise
    settings.set_value("backup_waiting", "")
    manifests_dir().mkdir(parents=True, exist_ok=True)
    store_dir().mkdir(parents=True, exist_ok=True)
    renewed = time.monotonic()
    backup._set(running=True, kind=f"files-{kind}", phase="files", message=f"{'Full' if kind == 'full' else 'Incremental'} files backup: {p['to_fetch']} of {len(rows)} files to fetch…")
    files: list[dict[str, Any]] = []
    fetched = unchanged = failed = 0
    new_bytes = 0
    ok = False
    error: str | None = None
    try:
        by_source: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            by_source.setdefault(int(r["source_ref"]), []).append(r)
        for sid, items in by_source.items():
            src_row = db.get_source(sid)
            source = None
            src_err = None
            if src_row is None:
                src_err = "source no longer exists"
            else:
                try:
                    source = open_source(src_row)
                except Exception as exc:
                    src_err = f"source cannot be opened: {str(exc)[:160]}"
            for r in items:
                if backup._state["stop"]:
                    raise InterruptedError("stopped by the admin")
                if time.monotonic() - renewed > 30:  # the hold on the sync is renewed while the run goes, and runs out by itself if this process dies
                    from . import sync
                    sync.request_pause(f"the {'full' if kind == 'full' else 'incremental'} files backup")
                    renewed = time.monotonic()
                key = _key(r)
                prev = base_entries.get(key)
                entry = {"key": key, "id": r["id"], "source": (src_row or {}).get("name") or r.get("source"), "source_ref": r.get("source_ref"), "source_id": r.get("source_id"),
                         "name": r["name"], "folder": r.get("folder") or "", "mime": r.get("mime"), "size": r.get("size"), "modified_at": r.get("modified_at") or ""}
                same = prev and prev.get("size") == r.get("size") and prev.get("modified_at") == entry["modified_at"] and prev.get("sha256")
                if kind == "inc" and same and _object_path(prev["sha256"]).is_file():
                    files.append({**entry, "sha256": prev["sha256"], "status": "unchanged"})
                    unchanged += 1
                    backup._set(done=backup._state["done"] + 1)
                    continue
                if source is None:
                    failed += 1
                    files.append({**entry, "sha256": prev.get("sha256") if prev else None, "status": "failed", "error": src_err})
                    backup._set(errors=backup._state["errors"] + [f"{r['name']}: {src_err}"], done=backup._state["done"] + 1)
                    continue
                backup._set(message=f"{src_row['name']}: {r['name']}")
                try:
                    meta = FileMeta(source=r["source"], source_ref=r["source_ref"], source_id=r["source_id"], name=r["name"], mime=r.get("mime") or "",
                                    folder=r.get("folder") or "", web_link=r.get("web_link") or "", size=r.get("size"), modified_at=r.get("modified_at") or "")
                    content = source.fetch(meta)
                    data = content.data if content.data is not None else (content.text or "").encode("utf-8")
                    sha = _sha(data)
                    if kind == "full" and prev and prev.get("sha256") == sha and not _verify(sha):
                        log.warning("stored copy of %s did not match its hash: written again", r["name"])
                        _object_path(sha).unlink(missing_ok=True)
                    if _store(data, sha):
                        new_bytes += len(data)
                    files.append({**entry, "sha256": sha, "size": len(data), "status": "unchanged" if prev and prev.get("sha256") == sha else "fetched"})
                    fetched += 1
                    backup._set(bytes=backup._state["bytes"] + len(data))
                except Exception as exc:
                    failed += 1
                    files.append({**entry, "sha256": prev.get("sha256") if prev else None, "status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
                    backup._set(errors=backup._state["errors"] + [f"{r['name']}: {type(exc).__name__}: {str(exc)[:120]}"])
                finally:
                    backup._set(done=backup._state["done"] + 1)
        ok = True
        if rows and failed == len(rows):
            ok, error = False, f"no file could be fetched ({failed} failed): the sources are not reachable"
        elif kind == "full" and rows and fetched == 0:
            ok, error = False, f"nothing fetched ({failed} failed)"
    except InterruptedError as exc:
        error = str(exc)
    except Exception as exc:
        error = f"{type(exc).__name__}: {str(exc)[:200]}"
        log.exception("files backup failed")
    finally:
        release_sync()  # whatever happened: the sync carries on from the next file, held runs start
    finished = datetime.now(timezone.utc).isoformat(timespec="seconds")
    total_bytes = sum(int(f.get("size") or 0) for f in files if f.get("sha256"))
    if error and "stopped" not in error and not ok and fetched == 0:
        log.error("files backup %s not good: %s", name, error)
    manifest = {"name": name, "kind": kind, "trigger": trigger, "started": started, "finished": finished, "ok": ok, "error": error, "base": base["name"] if base else None,
                "count": sum(1 for f in files if f.get("sha256")), "bytes": total_bytes, "new_bytes": new_bytes, "fetched": fetched, "unchanged": unchanged, "failed": failed, "files": files}
    (manifests_dir() / f"{name}.json").write_text(json.dumps(manifest, indent=1, default=str), encoding="utf-8")
    removed = {"manifests": 0, "objects": 0}
    if ok:
        removed = retain()
        settings.set_many({f"backup_{kind}_last_ok": finished, f"backup_{kind}_last_name": name, "backup_files_last_error": ""})
        msg = f"{'Full' if kind == 'full' else 'Incremental'} files backup done: {fetched} fetched, {unchanged} unchanged, {failed} failed, {new_bytes / 1048576:.1f} MB new"
        backup._set(phase="done", message=msg)
        log.info("%s (%s); retention removed %d manifest(s), %d stored file(s)", msg, name, removed["manifests"], removed["objects"])
    else:
        settings.set_many({"backup_files_last_error": f"{finished}: {kind} backup {name}: {error}"[:300]})
        backup._set(phase="stopped" if "stopped" in (error or "") else "failed", message=f"Files backup not good: {error}")
    backup._set(running=False, finished_at=finished)
    return {**{k: manifest[k] for k in ("name", "kind", "ok", "error", "count", "bytes", "new_bytes", "fetched", "unchanged", "failed")}, "removed": removed}


def start(kind: str, trigger: str = "manual") -> None:
    """Run in a background thread (the Admin buttons); ``busy()`` is checked first by the caller."""
    backup._set(running=True, kind=f"files-{kind}", phase="starting", message="Starting…", stop=False)
    threading.Thread(target=lambda: _quiet(kind, trigger), daemon=True, name=f"files-backup-{kind}").start()


def _quiet(kind: str, trigger: str) -> None:
    try:
        run(kind, trigger, claimed=True)
    except Waiting as exc:
        log.info("files backup (%s) waits for %s", kind, exc)
        _waiting(f"{'Full' if kind == 'full' else 'Incremental'} files backup", str(exc))
    except Exception as exc:
        log.error("files backup (%s) did not run: %s", kind, exc)
        settings.set_many({"backup_files_last_error": f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}: {kind} backup: {exc}"[:300]})
        backup._set(running=False, phase="failed", message=f"Files backup not run: {exc}", finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))


# ------------------------------------------------------------------ retention


def kept_manifests() -> list[dict[str, Any]]:
    """The manifests retention keeps: the newest ``backup_keep_days`` good ones with distinct days, the newest
    ``backup_keep_monthly`` good full ones, and always the newest good one."""
    good = manifests()
    keep: dict[str, dict[str, Any]] = {}
    days: set[str] = set()
    for m in good:  # newest first
        day = (m["name"] or "")[:8]
        if len(days) < setting("backup_keep_days") or day in days:
            days.add(day)
            keep[m["name"]] = m
    for m in [m for m in good if m["kind"] == "full"][: setting("backup_keep_monthly")]:
        keep[m["name"]] = m
    if good:
        keep[good[0]["name"]] = good[0]
    return list(keep.values())


def retain() -> dict[str, int]:
    """Remove the manifests retention does not keep (failed ones older than the oldest kept too) and every stored
    file no kept manifest names. Only called after a good run."""
    keep = {m["name"] for m in kept_manifests()}
    if not keep:
        return {"manifests": 0, "objects": 0}
    oldest_kept = min(keep)
    removed_m = 0
    for m in manifests(ok_only=False):
        if m["name"] in keep:
            continue
        if not m["ok"] and m["name"] > oldest_kept:
            continue  # a recent failed run stays readable for a while
        try:
            Path(m["path"]).unlink()
            removed_m += 1
        except OSError:
            pass
    needed: set[str] = set()
    for name in keep:
        for f in (load_manifest(name) or {}).get("files", []):
            if f.get("sha256"):
                needed.add(f["sha256"])
    removed_o = 0
    if store_dir().is_dir():
        for sub in store_dir().iterdir():
            if not sub.is_dir():
                continue
            for obj in sub.iterdir():
                if obj.suffix == ".part" or obj.name not in needed:
                    try:
                        obj.unlink()
                        removed_o += 1
                    except OSError:
                        pass
    return {"manifests": removed_m, "objects": removed_o}


# ------------------------------------------------------------------ the schedule


def _hhmm(key: str) -> tuple[int, int]:
    v = setting(key)
    try:
        h, m = v.split(":")
        return max(0, min(23, int(h))), max(0, min(59, int(m)))
    except ValueError:
        h, m = DEFAULTS[key].split(":")
        return int(h), int(m)


def first_sunday(d: date) -> bool:
    return d.weekday() == 6 and d.day <= 7


def kind_for(d: date) -> str:
    """The files run due on a day: full when none has ever succeeded or on the first Sunday of the month, else incremental."""
    if latest_good() is None or first_sunday(d):
        return "full"
    return "inc"


def next_runs(now: datetime | None = None) -> dict[str, str]:
    now = now or datetime.now()
    out = {}
    for what, key, done_key in (("db", "backup_db_time", "backup_db_last_date"), ("files", "backup_files_time", "backup_files_last_date")):
        h, m = _hhmm(key)
        at = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if settings.get(done_key, "") == now.date().isoformat():
            at += timedelta(days=1)  # done today: tomorrow
        elif at <= now:
            at = now  # missed today: at the next tick
        out[what] = at.isoformat(timespec="minutes")
    out["files_kind"] = kind_for(datetime.fromisoformat(out["files"]).date())
    return out


def _tried_recently(key: str, now: float) -> bool:
    try:
        return now - float(settings.get(key, "") or 0) < RETRY_SECONDS
    except ValueError:
        return False


def tick(now: datetime | None = None) -> dict[str, Any]:
    """Called every minute by the backup scheduler: the database copy at its time (beside a sync: the online copy is
    safe), the files run at its time (a running sync is paused between files for it), once a day each, caught up
    later in the day if missed and tried again every RETRY_SECONDS while one waits, and the alert when nothing has
    succeeded for 36 hours."""
    now = now or datetime.now()
    today = now.date().isoformat()
    did: dict[str, Any] = {}
    stamp = now.timestamp()  # the clock the schedule reads, so a retry waits an hour of that clock
    h, m = _hhmm("backup_db_time")
    if now >= now.replace(hour=h, minute=m, second=0, microsecond=0) and settings.get("backup_db_last_date", "") != today and not _tried_recently("backup_db_last_try", stamp):
        settings.set_value("backup_db_last_try", str(stamp))
        if busy():  # another backup: a sync is no reason, the online copy is safe beside it
            did["db"] = "waiting: " + _waiting("Database copy", busy(), now)
        else:
            p = plan("inc")  # the database copy is small: the free-space rule on the file plan guards the disk
            if p["free_bytes"] is not None and p["free_bytes"] - config.DB_PATH.stat().st_size < p["min_free_bytes"]:
                settings.set_many({"backup_last_error": f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}: database backup not run: under {setting('backup_min_free_gb')} GB would stay free"})
                did["db"] = "not run: disk"
            else:
                try:
                    item = backup.app_backup()
                    settings.set_many({"backup_db_last_date": today, "backup_waiting": ""})
                    did["db"] = item["name"]
                except Exception as exc:
                    log.error("nightly database backup failed: %s", exc)
                    settings.set_many({"backup_last_error": f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}: {exc}"[:300]})
                    did["db"] = f"failed: {exc}"
    h, m = _hhmm("backup_files_time")
    if now >= now.replace(hour=h, minute=m, second=0, microsecond=0) and settings.get("backup_files_last_date", "") != today and not _tried_recently("backup_files_last_try", stamp):
        settings.set_value("backup_files_last_try", str(stamp))
        kind = kind_for(now.date())
        label = f"{'Full' if kind == 'full' else 'Incremental'} files backup"
        if busy():
            did["files"] = "waiting: " + _waiting(label, busy(), now)
        else:
            try:
                out = run(kind, "scheduled", now=now)
                if out["ok"]:
                    settings.set_value("backup_files_last_date", today)
                did["files"] = out
            except Waiting as exc:
                did["files"] = "waiting: " + _waiting(label, str(exc), now)
            except Exception as exc:
                log.error("nightly files backup (%s) did not run: %s", kind, exc)
                settings.set_many({"backup_files_last_error": f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}: {kind} backup: {exc}"[:300]})
                did["files"] = f"not run: {exc}"
    stale = stale_for()
    if stale is not None and stale >= STALE_HOURS * 3600:
        if notify.send("Backups: none has succeeded for 36 hours", f"No backup of any kind has succeeded for {stale / 3600:.0f} hours. Open Admin → Data → Backups to see the last failure.", key="backup-stale"):
            did["alert"] = True
    return did


def stale_for() -> float | None:
    """Seconds since the last good backup of any kind; None when none was ever written."""
    times = [settings.get(k, "") for k in ("backup_last_ok", "backup_inc_last_ok", "backup_full_last_ok")]
    stamps = []
    for t in times:
        if t:
            try:
                stamps.append(datetime.fromisoformat(t).timestamp())
            except ValueError:
                pass
    return time.time() - max(stamps) if stamps else None


# ------------------------------------------------------------------ Admin


def overview() -> dict[str, Any]:
    """What Admin → Data → Backups shows: the last good database, incremental and full backup with size, file count,
    the next runs, the failures, the plan for the next run and the store's size."""
    def last(kind: str) -> dict[str, Any] | None:
        m = latest_good(kind)
        return None if m is None else {k: m.get(k) for k in ("name", "finished", "count", "bytes", "new_bytes", "fetched", "unchanged", "failed")}
    store_bytes = sum(f.stat().st_size for f in store_dir().rglob("*") if f.is_file()) if store_dir().is_dir() else 0
    nxt = next_runs()
    p = plan(nxt["files_kind"]) if backup.backup_dir().is_dir() else None
    return {"db": backup.last_good(), "inc": last("inc"), "full": last("full"), "files_error": settings.get("backup_files_last_error") or None,
            "next": nxt, "plan": p, "store_bytes": store_bytes, "waiting": settings.get("backup_waiting") or None, "manifests": len(manifests()), "stale_hours": None if stale_for() is None else round(stale_for() / 3600, 1),
            "settings": {k: setting(k) for k in DEFAULTS}}


# ------------------------------------------------------------------ restore


def restore(day: str, dest: Path, which: str = "both") -> dict[str, Any]:
    """Write the files of the newest good manifest on or before ``day`` (YYYY-MM-DD) and the database copy of that
    date into ``dest``, a new or empty folder. Live data is never touched."""
    dest = Path(dest)
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise ValueError(f"{dest} exists and is not empty: restore only into a new folder")
    stamp = day.replace("-", "")
    if len(stamp) != 8 or not stamp.isdigit():
        raise ValueError("date must read YYYY-MM-DD")
    out: dict[str, Any] = {"date": day, "dest": str(dest), "files": 0, "bytes": 0, "missing": [], "manifest": None, "database": None}
    dest.mkdir(parents=True, exist_ok=True)
    if which in ("both", "files"):
        m = next((m for m in manifests() if (m["name"] or "")[:8] <= stamp), None)
        if m is None:
            raise ValueError(f"no good files backup on or before {day}")
        full = load_manifest(m["name"]) or {}
        out["manifest"] = m["name"]
        root = dest / "files"
        for f in full.get("files", []):
            if not f.get("sha256"):
                out["missing"].append(f["name"])
                continue
            obj = _object_path(f["sha256"])
            if not obj.is_file():
                out["missing"].append(f["name"])
                continue
            target = backup._file_path(root, {"folder": f.get("folder"), "source_name": f.get("source"), "name": f["name"], "id": f.get("id")})
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(obj, target)
            out["files"] += 1
            out["bytes"] += target.stat().st_size
        (dest / "restored-manifest.json").write_text(json.dumps({**full, "restored_to": str(dest), "restored_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, indent=1, default=str), encoding="utf-8")
    if which in ("both", "db"):
        zips = sorted((z for z in backup.backup_dir().glob("ledger-app-*.zip") if z.name[11:19] <= stamp), key=lambda z: z.name)
        if zips:
            (dest / "db").mkdir(exist_ok=True)
            shutil.copyfile(zips[-1], dest / "db" / zips[-1].name)
            out["database"] = zips[-1].name
    return out
