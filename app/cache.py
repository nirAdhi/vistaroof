"""A server-side cache for the read-only pages (Home, a job's page, the clients, the summary, the folders...).

Every result is keyed by what it depends on: the ledger's version (``db.ledger_version``: every write that changes a
figure moves it, in this process or in the worker), the settings that shape the figures, the user's role, and the
request's own arguments. When the version moves the whole store is dropped, so nothing stale outlives an edit: a
hand-set project, a re-read figure or a new budget is on the next page load. One process, one store; the figures are
the same for every signed-in user, the role is in the key all the same."""
from __future__ import annotations

import threading
from typing import Any, Callable

from . import db, settings

SETTINGS_KEYS = ("read_from_year", "job_places", "job_aliases", "job_states", "client_names", "unit_jobs", "status_gap_amber", "status_gap_red", "status_margin_amber",
                 "status_margin_red", "status_name_only", "finished_short_eur", "owner_first_name", "skip_folder_words", "company_name")
_lock = threading.Lock()
_store: dict[tuple, Any] = {}
_held = [""]  # the stamp the store was filled under
_MISSING = object()
stats = {"hits": 0, "misses": 0}


def stamp() -> str:
    """What every cached page depends on: the ledger's version and the settings that shape the figures."""
    return db.ledger_version() + "|" + (db.last_sync_at() or "") + "|" + "|".join(str(settings.get(k, "")) for k in SETTINGS_KEYS)  # the last sync's time is on Home


def get(name: str, key: tuple, build: Callable[[], Any], role: str | None = None) -> Any:
    """The cached result for ``name`` + ``key`` under the current stamp, else ``build()`` stored under it."""
    s = stamp()
    full = (name, role, *key)
    with _lock:
        if _held[0] != s:
            _store.clear()
            _held[0] = s
        hit = _store.get(full, _MISSING)
    if hit is not _MISSING:
        stats["hits"] += 1
        return hit
    stats["misses"] += 1
    value = build()
    with _lock:
        if _held[0] == s:
            _store[full] = value
    return value


def clear() -> None:
    with _lock:
        _store.clear()
        _held[0] = ""


_warmed = [""]
_warm_lock = threading.Lock()


def warm_if_changed() -> bool:
    """After the ledger moved (a file read by the worker, a hand edit), the costly groundwork every page shares is
    done here, in the background, rather than by the next page: the document list, its preparation, the documents by
    job and the inbox. Returns whether there was anything to do."""
    from . import analytics, home
    v = db.ledger_version()
    if v == _warmed[0]:
        return False
    with _warm_lock:
        if v == _warmed[0]:
            return False
        _warmed[0] = v
        docs = db.cached_done_documents()
        prepared = analytics.with_vat(docs, "excl")
        analytics._docs_by_job(prepared)
        home.inbox(docs)
    return True
