"""The company's overheads, read at a glance: one sub-group per overhead document.

An overhead (category ``overhead``: fuel cards, insurance, phones, waste, accountants, vehicles, hotels, the suppliers
``templates/suppliers.yaml`` marks ``overhead: true``) stays out of "costs not on a job" and out of every job's
costs. Within overheads, a sub-group (``documents.overhead_group``, one of ``GROUPS``) says what kind of running cost
it is, so the Overheads card can list vehicles, premises, tools, accommodation … one row each.

The group is defaulted, never guessed by a model:

* **the supplier's name** — the words listed per group under the overhead template's ``groups`` (a tyre centre,
  a fuel card, a hotel, an insurer, the invoice-finance house): the first group whose word sits in the name;
* **the reader's own cost category** otherwise — ``vehicle_fuel`` → Vehicles & fuel, ``office_admin`` → Premises &
  admin, ``tools`` → Small tools & bins … (``CATEGORY_GROUP``), the category the reader gave before the template
  made an overhead of the document (kept in the stored answer, ``raw``);
* **hotel words** in the name or the summary (hotel, B&B, guesthouse, accommodation) → Accommodation & safety;
* anything else → Other overheads.

A group set by hand (the document panel's "Overhead group") is marked ``overhead_group_by = 'hand'`` and never
overwritten: not by a re-read, not by the pass, not by ``persist``. ``persist`` fills or refreshes the rules' group
on every stored overhead document (a hand-set *category* of overhead included: only the group is filled in), so a
change to the rules file reaches the old documents at the end of the next sync and at start-up.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

log = logging.getLogger(__name__)

GROUPS: tuple[str, ...] = (
    "Vehicles & fuel", "Equipment", "Premises & admin", "Small tools & bins",
    "Accommodation & safety", "Insurance & professional", "Finance & bank", "Other overheads",
)
OTHER = "Other overheads"

# the reader's cost category → the overhead group it belongs to ("the old category" of a document a template made an overhead of)
CATEGORY_GROUP: dict[str, str] = {
    "vehicle_other": "Vehicles & fuel", "vehicle_fuel": "Vehicles & fuel", "travel": "Vehicles & fuel",
    "equipment_purchase": "Equipment", "equipment_hire": "Equipment",
    "office_admin": "Premises & admin", "software_phone": "Premises & admin", "rent_utilities": "Premises & admin",
    "tools": "Small tools & bins", "waste_disposal": "Small tools & bins",
    "safety_ppe": "Accommodation & safety",
    "insurance": "Insurance & professional", "professional_fees": "Insurance & professional",
}

_HOTEL = re.compile(r"\b(hotels?|b\s*&\s*b|b&b|guest\s*house|guesthouse|accommodation|lodge|inn|hostel|apartments?\s+(?:to\s+)?let)\b", re.I)


def valid(group: str | None) -> bool:
    return bool(group) and group in GROUPS


def check_words(groups: Any) -> str | None:
    """Why a template's ``groups`` block is wrong (an unknown group name, a group that is not a list of words), or None."""
    if groups is None:
        return None
    if not isinstance(groups, dict):
        return "groups: must map a group name to a list of supplier words"
    for g, words in groups.items():
        if g not in GROUPS:
            return f"groups: unknown group '{g}' (one of {', '.join(GROUPS)})"
        if not isinstance(words, list) or not all(isinstance(w, str) and w.strip() for w in words):
            return f"groups: '{g}' must list supplier words"
    return None


def supplier_group(counterparty: str | None, words: dict[str, list[str]] | None) -> tuple[str, str] | None:
    """(group, the word that settled it) when a group's supplier word sits in the supplier's name, else None. Groups
    are tried in their listed order, the words in theirs; the match ignores case."""
    name = (counterparty or "").lower()
    if not name or not words:
        return None
    for group in GROUPS:  # the fixed order, whatever order the file lists them in
        for w in words.get(group) or []:
            if str(w).lower() in name:
                return group, str(w)
    return None


def group_for(counterparty: str | None, category: str | None, words: dict[str, list[str]] | None = None,
              name: str | None = None, summary: str | None = None) -> tuple[str, str]:
    """(group, why) for an overhead document: the supplier's name first, then the reader's cost category, then hotel
    words, else Other overheads. ``category`` is the category the reader gave (not ``overhead``: that says nothing)."""
    hit = supplier_group(counterparty, words)
    if hit:
        return hit[0], f"supplier: {hit[1]}"
    if category and category in CATEGORY_GROUP:
        return CATEGORY_GROUP[category], f"the reader's category ({category.replace('_', ' ')})"
    if _HOTEL.search(" ".join(t for t in (counterparty, name, summary) if t)):
        return "Accommodation & safety", "hotel / accommodation words"
    return OTHER, "no supplier word, no telling category"


def words() -> dict[str, list[str]]:
    """The supplier words per group of every overhead template in the rules file, merged."""
    from . import templates

    out: dict[str, list[str]] = {}
    for t in templates.load()[0]:
        if t.get("overhead") and isinstance(t.get("groups"), dict):
            for g, ws in t["groups"].items():
                out.setdefault(g, []).extend(str(w) for w in ws or [])
    return out


def reader_category(raw: Any) -> str | None:
    """The cost category the reader itself gave, from the stored answer (``documents.raw``): the category before a
    template made an overhead of the document."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    for key in ("category", "cost_category", "expense_category"):
        v = raw.get(key)
        if isinstance(v, str) and v and v != "overhead":
            return v
    return None


def persist() -> int:
    """Write the rules' group onto every stored overhead document whose group was not set by hand: filled where
    empty, refreshed where the rules now say otherwise (a supplier word added to the file). Returns how many changed."""
    from . import db

    ws = words()
    n = 0
    for d in db.overhead_documents():
        if d.get("overhead_group_by") == "hand":
            continue
        group, _why = group_for(d.get("counterparty"), reader_category(d.get("raw")), ws, d.get("name"), d.get("summary"))
        if group != d.get("overhead_group") and db.set_overhead_group(d["id"], group, "rules"):
            n += 1
    if n:
        log.info("overheads: %d document(s) given their group by the rules", n)
    return n
