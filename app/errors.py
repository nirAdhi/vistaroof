"""Exceptions shared by the LLM providers and the sync pipeline (kept apart to avoid import cycles)."""
from __future__ import annotations


class ApiUnavailable(RuntimeError):
    """The model backend refuses or cannot take any request for a reason no retry fixes: invalid or
    unfunded Claude key, Ollama server switched off or unreachable, model not pulled.

    ``sync`` stops the whole run on the first one (one clear message, the touched files go back to
    pending) instead of recording the same error on every file."""


class Temporary(RuntimeError):
    """The reader could not take the request right now (a 5xx or a rate limit that outlasted the retries) and will
    be able to later. The file is not in error and no attempt is counted: it waits as pending, with a growing
    pause (1, 5, 15, then 60 minutes) before the sync tries it again."""
