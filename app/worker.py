"""The worker process: the sync, the file reading and the readers, apart from the web process.

Started by the web process (app/main.py) when SYNC_WORKER=1, at a lower priority, so a sync never slows a page:
the web process serves pages from its cache and asks this one for every sync, stop, reference search or re-read
through the worker_requests table (sync.handle_requests); progress goes back through the runtime table
(sync._publish). Run by hand: ``python -m app.worker``."""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

from . import config, db, dedupe, jobs, llm, logsetup, overheads, repair, settings, sync

log = logging.getLogger(__name__)
PARENT_CHECK_EVERY = 5.0


def lower_priority() -> None:
    """Below the web process: a page is answered before a file is read."""
    try:
        if os.name == "nt":
            import ctypes
            BELOW_NORMAL = 0x4000
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), BELOW_NORMAL)  # type: ignore[attr-defined]
        else:
            os.nice(10)
    except Exception:  # pragma: no cover - a container without the right: the worker still works
        log.debug("priority not lowered", exc_info=True)


def _parent_alive(pid: int | None) -> bool:
    if not pid:
        return True
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return os.getppid() == pid


def _relink() -> None:
    try:
        dedupe.refresh(); jobs.refresh()
        overheads.persist()
    except Exception:  # pragma: no cover - defensive
        log.exception("relink at start-up failed")


def main() -> int:
    logsetup.setup()
    sync.IS_WORKER = True
    lower_priority()
    db.init_db()
    parent = int(os.getenv("WORKER_PARENT_PID") or 0) or None
    stuck = db.reset_stuck_processing()
    if stuck:
        log.info("%d document(s) were left 'processing' by the last shutdown; back to pending", stuck)
    requeued = db.requeue_temporary_errors()
    if requeued:
        log.info("%d document(s) in error from a busy reader are back to pending and due a retry", requeued)
    db.runtime_set(sync.HEARTBEAT_KEY, {"pid": os.getpid(), "started_at": db.now_iso()})
    sync._publish(force=True)  # idle, so the web shows idle rather than the last run's final state
    llm.refresh_in_background()
    repair.run_in_background()
    threading.Thread(target=_relink, daemon=True, name="relink").start()
    sync.start_scheduler()
    log.info("worker started (pid %d, parent %s)", os.getpid(), parent)
    last_beat = last_parent = 0.0
    while True:
        try:
            now = time.monotonic()
            settings.invalidate()  # the web process may have changed a setting
            sync.handle_requests()
            if now - last_beat >= sync.HEARTBEAT_EVERY:
                last_beat = now
                db.runtime_set(sync.HEARTBEAT_KEY, {"pid": os.getpid(), "running": bool(sync._state["running"])})
                sync._publish()
            sync.flush_shared()
            if now - last_parent >= PARENT_CHECK_EVERY:
                last_parent = now
                if not _parent_alive(parent):
                    log.info("the web process is gone: worker stops")
                    return 0
        except Exception:  # pragma: no cover - keep the worker alive
            log.exception("worker loop error")
        time.sleep(1.0)


if __name__ == "__main__":
    sys.exit(main())
