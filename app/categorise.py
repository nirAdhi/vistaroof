"""A cost type for a supplier invoice the reader left uncategorised.

Cormac's split of money out is materials / labour / other (``jobs.cost_group``), and the small local reader often
returns no cost category at all, which put every invoice of a job under "Other". Two fallbacks, in this order:

* **the supplier's own history** — the category the same supplier's other invoices carry (a hand-corrected one
  first, then the commonest the reader gave): set the category on one invoice of a subcontractor and all of
  their invoices follow (``by_supplier``);
* **words in the invoice** — the supplier's name, the file name, the summary and the line items: "membrane",
  "slate", "battens" say materials; "labour", "day rate", "subcontract" say labour; "scaffold", "hire", "diesel",
  "skip" say what they say (``guess``).

What neither settles stays "other" and is shown as not categorised, so it can be set by hand once.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any

# word → category; the first group that matches wins, so the more telling words come first
_RULES: list[tuple[str, str]] = [
    (r"\b(scaffold\w*|access tower|mobile tower|cherry ?picker|mewp|hoist)\b", "scaffolding_access"),
    (r"\b(skip|waste|disposal|recycl\w*)\b", "waste_disposal"),
    (r"\b(diesel|petrol|fuel|adblue|circle k|applegreen|maxol|dci|fuel card)\b", "vehicle_fuel"),
    (r"\b(insurance|indemnity|underwrit\w*)\b", "insurance"),
    (r"\b(hire|rental|rented|hired)\b", "equipment_hire"),
    (r"\b(sub-?contract\w*|labour|labor|day ?rate|days? worked|day ?work|roofers?|roofing works?|fixing of|installation of|fitting of|man ?days?|per day|work(s)? done|works carried out|skilled (felters?|roofers?|men)|\d+\s*men\b)\b", "subcontractor"),
    (r"\b(membrane|felt|slate\w*|tiles?|battens?|insulation|underlay|flashing|lead\b|leadwork|ridge|gutter\w*|fascia|soffit|sealant|primer|bitumen|torch[- ]on|fixings?|screws?|nails|timber|plywood|osb|ply\b|roofing (materials?|supplies)|iko\b|bauder|sika|kingspan|cembrit|marley|velux|rooflight\w*)\b", "materials_roofing"),
    (r"\b(ppe|hi-?vis|harness|helmet|gloves|safety boots)\b", "safety_ppe"),
    (r"\b(parking|toll|m50)\b", "travel"),
    (r"\b(phone|mobile|broadband|eir\b|vodafone|three\b|software|subscription|licen[cs]e)\b", "software_phone"),
    (r"\b(accountan\w*|solicitor|legal|consult\w*|engineer\w*|survey\w*)\b", "professional_fees"),
    (r"\b(tools?|drill|saw|grinder|nail gun)\b", "tools"),
    (r"\b(cement|concrete|sand|gravel|blocks?|bricks?|steel|rebar|paint|building (materials?|supplies)|hardware)\b", "materials_general"),
]
_COMPILED = [(re.compile(p, re.I), c) for p, c in _RULES]


_HEADER_ONLY = {"software_phone", "professional_fees", "travel", "insurance"}  # told by who the supplier is, never by words inside an invoice: every invoice carries a phone number, an address, a payment term
_REVERSE_CHARGE = re.compile(r"vat\s+(?:to\s+be\s+)?(?:applied|accounted\s+for|paid|payable|chargeable)\s+by\s+(?:the\s+)?(?:princip(?:al|le)|main)\s+contractor|reverse\s+charge|\brct\b", re.I)


def guess(counterparty: str | None = None, name: str | None = None, summary: str | None = None, text: str | None = None) -> str | None:
    """The cost category the words point at, or None. The supplier's name, the file name and the summary speak for
    every category; the invoice's own text only for the kinds of work and goods (a subcontractor's invoice carries
    a mobile number and describes roof work: that makes it neither a phone bill nor materials). "VAT to be applied
    by the principal contractor", "reverse charge" or RCT in the text is a subcontractor billing the company: labour,
    whatever the work is called."""
    header = " ".join(t for t in (counterparty, name, summary) if t)
    if text and _REVERSE_CHARGE.search(text):
        return "subcontractor"
    for rx, cat in _COMPILED:
        if rx.search(header):
            return cat
    if text:
        for rx, cat in _COMPILED:
            if cat not in _HEADER_ONLY and rx.search(text):
                return cat
    return None


def by_supplier(docs: list[dict[str, Any]]) -> dict[str, str]:
    """{supplier: category} from the supplier's invoices that carry one: a hand-corrected category outranks the
    reader's, among the reader's the commonest wins; "other" never speaks for a supplier."""
    corrected: dict[str, Counter] = defaultdict(Counter)
    read: dict[str, Counter] = defaultdict(Counter)
    for d in docs:
        cat, who = d.get("category"), (d.get("counterparty") or "").strip().lower()
        if not who or not valid_cost_category(cat) or d.get("treatment") != "expense" or ({"category_from_text", "category_from_rules"} & set(d.get("flags") or [])):
            continue  # a category guessed from the text does not vote: the reader's and the hand-set ones speak for the supplier
        (corrected if d.get("overridden") else read)[who][cat] += 1
    out: dict[str, str] = {}
    for who in set(corrected) | set(read):
        c = corrected.get(who) or read.get(who)
        out[who] = c.most_common(1)[0][0]
    return out


def words_say(cat: str | None, text: str) -> bool:
    """Whether the words of the invoice (name, summary, lines) carry the category's own rule words ("skip", "waste"
    for waste disposal): the label is the invoice's own, not the supplier's usual trade."""
    return bool(cat) and any(c == cat and rx.search(text or "") for rx, c in _COMPILED)


def usual_category(docs: list[dict[str, Any]]) -> dict[str, str]:
    """{supplier: category} for the suppliers with five invoices or more of which half or more carry one category: the
    supplier's trade. An invoice labelled otherwise (a membrane maker's "waste disposal", from the recycling note in
    its terms) is theirs too — unless its own words (summary, lines) say what the label says (``fill``)."""
    counts: dict[str, Counter] = defaultdict(Counter)
    for d in docs:
        who, cat = (d.get("counterparty") or "").strip().lower(), d.get("category")
        if who and d.get("treatment") == "expense" and valid_cost_category(cat):
            counts[who][cat] += 1
    out: dict[str, str] = {}
    for who, c in counts.items():
        n = sum(c.values())
        cat, k = c.most_common(1)[0]
        if n >= 5 and k / n >= 0.5:
            out[who] = cat
    return out


def persist() -> int:
    """Write the categories the rules give (the supplier's history, the words, the name, a person billing for
    materials) into the documents, flagged ``category_from_rules``, so the detail panel and the tables show one
    category per document. A hand-set category is never touched. Returns how many changed."""
    from . import db

    docs = db.all_done_documents()
    n = 0
    for before, after in zip(docs, fill(docs)):
        if after.get("category_from") and after.get("category") != before.get("category") and not before.get("overridden"):
            if db.set_category(before["id"], after["category"], "category_from_rules"):
                n += 1
    return n


def _line_text(d: dict[str, Any]) -> str:
    items = d.get("line_items")
    if isinstance(items, str):
        return items[:2000]
    if isinstance(items, list):
        return " ".join(str(i.get("description") or i.get("name") or "") if isinstance(i, dict) else str(i) for i in items)[:2000]
    return ""


EXPENSE_CATEGORIES = {
    "materials_roofing", "materials_general", "equipment_purchase", "equipment_hire", "tools", "subcontractor",
    "labour_wages", "vehicle_fuel", "vehicle_other", "insurance", "scaffolding_access", "waste_disposal",
    "safety_ppe", "office_admin", "software_phone", "professional_fees", "marketing", "rent_utilities",
    "tax_levies", "travel", "overhead", "other",
}  # app/extract.py's list; an income category ("roof_installation") on a cost is the reader's mistake, not a type


_COMPANY_WORDS = re.compile(r"\b(ltd|limited|plc|llc|inc|co|company|group|supplies|supply|merchants?|hire|services?|roofing|contractors?|construction|"
                            r"builders?|building|systems?|solutions|trading|industries|international|ireland|uk|europe|direct|centre|center|store|"
                            r"shop|motors?|garage|fuels?|oil|gas|energy|insurance|bank|council|revenue|scaffold\w*|skips?|waste|tools?|"
                            r"electric\w*|plumbing|steel|timber|glass|paint\w*|cement|concrete|products?|equipment|rentals?|leasing|logistics|"
                            r"transport|couriers?|express|telecom\w*|mobile|broadband|media|design|print\w*|clean\w*|security|safety)\b", re.I)


def looks_like_person(name: str | None) -> bool:
    """A supplier that is a person, not a company: two or three capitalised words, no company word, no digits, no
    "&" ("Tomas Reed", "P. Bloggs"; not "IKO Limited", "Reed Bros Roofing", "J & B Supplies")."""
    n = (name or "").strip()
    if not n or _COMPANY_WORDS.search(n) or re.search(r"[\d&@/]", n):
        return False
    words = [w for w in re.split(r"\s+", n) if w]
    return 2 <= len(words) <= 3 and all(re.fullmatch(r"[A-Z][A-Za-z'\-]*\.?", w) or re.fullmatch(r"[A-Z]\.", w) for w in words)


_NAME_RULES: list[tuple[str, str]] = [
    (r"\bscaffold\w*\b", "scaffolding_access"), (r"\b(skips?|waste|recycl\w*)\b", "waste_disposal"),
    (r"\b(hire|rentals?)\b", "equipment_hire"), (r"\binsurance\b", "insurance"),
    (r"\b(accountants?|solicitors?|auditors?)\b", "professional_fees"), (r"\b(fuels?|oils?|petroleum|diesel)\b", "vehicle_fuel"),
    (r"\b(construction|contractors?|contracting|roofing|roofers?|builders?|civils?|cladding|plastering|carpentry|joinery)\b", "subcontractor"),
    (r"\b(sedum|nophadrain|drainage|insulation|membranes?|slates?|tiles?|roofing supplies|building supplies|merchants?)\b", "materials_roofing"),
    (r"\b(trucks?|vans?|motors|commercials|car sales)\b", "vehicle_other"),
]
_NAME_COMPILED = [(re.compile(p, re.I), c) for p, c in _NAME_RULES]


def name_category(counterparty: str | None) -> str | None:
    """A cost category the supplier's own name settles ("Acme Scaffolding", "Beta Construction Ltd", "City Skips"), or
    None. Stronger than the small reader's label, weaker than a category set by hand."""
    for rx, cat in _NAME_COMPILED:
        if rx.search(counterparty or ""):
            return cat
    return None


def valid_cost_category(cat: str | None) -> bool:
    return bool(cat) and cat in EXPENSE_CATEGORIES and cat != "other"


def fill(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The documents with every uncategorised cost given a category where one can be told: ``category_from``
    says how ("supplier" = the supplier's other invoices, "words" = words in the invoice); the rest keep None."""
    known = by_supplier(docs)
    known_hand = by_supplier([x for x in docs if x.get("overridden")])  # the categories set by hand, per supplier
    usual = usual_category(docs)
    out = []
    for d in docs:
        if d.get("category") == "overhead" and d.get("treatment") == "expense":
            out.append(d)  # an overhead is the supplier template's (or the hand's) say: a truck, waste or insurance word in the name does not make a job cost of it again
            continue
        guessed = bool({"category_from_text", "category_from_rules"} & set(d.get("flags") or []))
        who_l = (d.get("counterparty") or "").strip().lower()
        by_name = name_category(d.get("counterparty")) if d.get("treatment") == "expense" and not d.get("overridden") else None
        if d.get("treatment") == "expense" and not d.get("overridden") and known_hand.get(who_l) and known_hand[who_l] != d.get("category"):
            d = {**d, "category": known_hand[who_l], "category_from": "supplier"}  # a category set by hand on one of the supplier's invoices settles all of them
        elif (d.get("treatment") == "expense" and not d.get("overridden") and usual.get(who_l) and usual[who_l] != d.get("category") and not by_name
              and not words_say(d.get("category"), " ".join(t for t in (d.get("name"), d.get("summary"), _line_text(d)) if t))):
            d = {**d, "category": usual[who_l], "category_from": "supplier"}  # the odd one out among a supplier's invoices follows the rest (waste disposal from a membrane maker), unless its own words say skip / waste
        elif by_name and by_name != d.get("category") and known_hand.get(who_l) is None and not words_say(d.get("category"), " ".join(t for t in (d.get("name"), d.get("summary"), _line_text(d)) if t)):
            d = {**d, "category": by_name, "category_from": "name"}  # the supplier's name settles it: a construction company is not "vehicle fuel"
        elif d.get("treatment") == "expense" and (not valid_cost_category(d.get("category")) or guessed) and not d.get("overridden"):
            who = (d.get("counterparty") or "").strip().lower()
            cat = known.get(who)  # the supplier's own history outranks a guess from the text
            how = "supplier" if cat else None
            if not cat and not guessed:
                cat = guess(d.get("counterparty"), d.get("name"), d.get("summary"), _line_text(d))
                how = "words" if cat else None
            if cat:
                d = {**d, "category": cat, "category_from": how}
        elif (d.get("treatment") == "expense" and not d.get("overridden") and str(d.get("category") or "").startswith("materials_")
              and looks_like_person(d.get("counterparty")) and known_hand.get((d.get("counterparty") or "").strip().lower()) is None):
            # A person, not a company, billing for "materials": a subcontractor describing roof work in roofing words.
            # Labour, starred as a guess; a hand-set category for the supplier (known_hand) overrides it.
            d = {**d, "category": "subcontractor", "category_from": "person"}
        out.append(d)
    return out
