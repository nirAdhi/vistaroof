"""Costs land on the job they belong to.

Cormac keeps money in (contract value, valuations, turnover) in the turnover workbook (``app/jobtable.py``),
so the ledger's job directory comes from there: every job row names its job ("Dutch Embassy (job 266)").
What he is missing is money *out* per job, split into materials and labour, against the margin the job was
quoted at. Supplier and subcontractor documents mostly quote the job reference somewhere — "C266" in the
invoice text, in the file name ("C266 Fixfast inv 4471.pdf") or in the folder — and that is how a cost is
put on its job: the reader's project text, the file name and the folder are searched for a job number, and
when the turnover workbook knows that job the document's project becomes the job's own name. Failing a job
number, the site code the sheet's own description uses ("XYZ051", "QRS060": letters then digits, unique to
one job) does the same; both are also looked for in the document's own text, where a supplier writes "Your
ref: C242" or "Site: XYZ051" (``refs_in_text``, stored as documents.text_refs when the file is read); failing that, the site the reader named (or the file name or folder) is matched
against the sheets' descriptions word by word, and only when exactly one job fits. A document with none of
these stays under "(no project stated)".

``refresh()`` runs after every sync, re-read and hand edit (like ``dedupe.refresh``) and rewrites the project
of documents that carry a known job number, never touching hand-corrected rows. ``directory(docs)`` and
``link(docs)`` do the same in memory for the analytics, so the Projects tab is right even before a refresh.
"""
from __future__ import annotations

import logging
import re
import threading
from typing import Any

from . import config, db, jobsheet, jobtable  # noqa: F401  (jobtable.MODEL, db.SHEET_SEP)

log = logging.getLogger(__name__)

SHEET_MODELS = (jobtable.MODEL, jobsheet.MODEL)
# "C266", "C 266", "C102.A", "Job 266", "job no. 266", "Job No: C266", "(job 118-2)": a three-digit job number with an
# optional ".A" / "-2" part. Never inside a longer number or word (invoice numbers, phone numbers, "Sec 274").
JOB_REF = re.compile(r"(?<![A-Za-z0-9])(?:C\s?|job\s*(?:n[or]\.?|number|#)?\s*:?\s*[A-Z]?)(\d{3})(?:[.\-]([A-Za-z0-9]{1,3})(?![A-Za-z0-9]))?(?![0-9])", re.I)
NO_PROJECT = "(no project stated)"
LABOUR = {"subcontractor", "labour_wages"}
SHEET_FIGURES = ("contract_value", "variations", "contract_total", "budget_margin", "turnover", "gross_profit", "carry_over", "wih", "cells")
RETENTION_FIGURES = ("contract_value", "valuations_to_date", "paid_to_date", "current_due", "overdue", "retention_due")
NO_CLIENT = "(no client)"
BUCKET_PREFIX = "(not yet on a job) "  # per_job key of a client's invoices whose client is set by hand and whose job is not known: BUCKET_PREFIX + client


def bucket_key(client: str | None) -> str | None:
    """The per_job key of a client's "not yet on a job" bucket, None when no client is set."""
    c = canon_client(client) if client else None
    return BUCKET_PREFIX + c if c else None


def bucket_client(name: str) -> str | None:
    """The client a bucket key names, None for a job's name."""
    return name[len(BUCKET_PREFIX):] if name.startswith(BUCKET_PREFIX) else None
MATERIALS = {"materials_roofing", "materials_general"}


def normalise(job_no: str | None) -> str | None:
    """"C102.A" / "102.a" / "118-2" → "102.A" / "118.2": one spelling for the same job on every sheet."""
    if not job_no:
        return None
    s = re.sub(r"^[A-Za-z]{1,2}(?=\d)", "", job_no.strip()).replace("-", ".").upper()
    return s or None


def ref_from(*texts: str | None) -> str | None:
    """The first job number found in the texts given (a document's project, file name, folder), normalised."""
    for t in texts:
        m = JOB_REF.search(t or "")
        if m:
            return normalise(m.group(1) + (f".{m.group(2)}" if m.group(2) else ""))
    return None


SITE_CODE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{2,4})[ \-]?(\d{2,4})(?![A-Za-z0-9])")


_STOP = {"the", "and", "for", "site", "job", "phase", "road", "street", "house", "houses", "apartments", "apts", "unit", "units",
         "nr", "new", "old", "roof", "roofs", "roofing", "works", "project", "building", "block", "centre", "center", "ltd", "limited"}


def site_words(text: str | None) -> set[str]:
    """The words of a site description that can tell it apart: letters and digits, 3+ characters, not a filler word
    ("Alpha Barracks Town" → {devoy, barracks, naas}; "ARN x 100nr" → {arn})."""
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) >= 3 and w not in _STOP and not w[0].isdigit()}


def joined_words(text: str | None) -> set[str]:
    """The site words of the text plus each pair of neighbouring words run together: "Park west" names "Parkwest"
    too, "Castle knock" "Castleknock"."""
    toks = [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _STOP]
    pairs = {a + b for a, b in zip(toks, toks[1:]) if len(a + b) >= 5 and not (a + b)[0].isdigit()}
    return site_words(text) | pairs


def close_word(word: str, words: set[str], ratio: float = 0.8) -> bool:
    """Whether the word, or a spelling at least 80 % like it ("Mochas" for "Mochta", "Castelknock" for
    "Castleknock"), is among the words. Short words (under five letters) must match exactly: "park" is not "park"
    misspelt, it is another word."""
    if word in words:
        return True
    if len(word) < 5:
        return False
    from difflib import SequenceMatcher
    return any(len(w) >= 5 and abs(len(w) - len(word)) <= 2 and SequenceMatcher(None, word, w).ratio() >= ratio for w in words)


def _by_site_name(text: str | None, jobs: dict[str, dict[str, Any]], fuzzy: bool = False) -> str | None:
    """The one job whose description the text names: every telling word of the description is in the text (or the
    text's own words are all in the description, two or more of them). None unless exactly one job fits. With
    ``fuzzy`` the text's words may be run together ("Park west" for "Parkwest") or spelt a little wrong (at least
    80 % alike), still for exactly one job."""
    words = joined_words(text) if fuzzy else site_words(text)
    if not words:
        return None
    hits = []
    for key, j in jobs.items():
        jw = j.get("words") or set()
        if not jw:
            continue
        if jw <= words or (len(words) >= 2 and words <= jw) or (fuzzy and all(close_word(w, words) for w in jw)):
            hits.append(key)
    if len(hits) != 1:
        return None
    key = hits[0]
    elsewhere = place_words(jobs, key)
    if all(w in elsewhere for w in jobs[key].get("words") or set()):
        return None  # "Navan" alone, when another job's address is in Navan too: the word names neither job
    return key


def place_words(jobs: dict[str, dict[str, Any]], key: str) -> set[str]:
    """The words of every other job's name, address and client's name: a word among them is no way to tell this
    job apart ("Navan" when one job is named for the town and another job's site is in it)."""
    out: set[str] = set()
    for k, j in jobs.items():
        if k != key:
            out |= (j.get("words") or set()) | (j.get("place") or set())
    return out


def other_clients_client(line: str | None, job_dir: dict[str, dict[str, Any]], key: str) -> bool:
    """Whether the line also spells out the name of another job's client ("Park West … Silent Aire 2 men" when the
    job the site named is another client's): the site word then names the other client's place of that name, or
    nothing — never the job found."""
    words = site_words(line)
    mine = canon_client(job_dir.get(key, {}).get("client"))
    for k, j in job_dir.items():
        if k == key or not j.get("client") or canon_client(j["client"]) == mine:
            continue
        cw = site_words(j["client"])
        if cw and cw <= words:
            return True
    return False


def site_codes(text: str | None) -> list[str]:
    """Every site code in the text, one spelling each ("XYZ051"), in order; job numbers ("C274") left out."""
    out: list[str] = []
    for m in SITE_CODE.finditer((text or "").upper()):
        code = m.group(1) + m.group(2)
        if not JOB_REF.fullmatch(m.group(0)) and code not in out and m.group(1).lower() not in _NOT_CODES:
            out.append(code)
    return out


_NOT_CODES = {"note", "no", "nr", "ref", "vat", "tel", "fax", "page", "qty", "unit", "eur", "inv", "po", "acc", "iban", "bic", "tax", "net", "due", "sum", "date", "item", "code", "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec"}


_REF_LINE = re.compile("(ref|order|site|job|project|quot|deliver|contract|purchase|address|location|account)", re.I)


def site_hits(text: str | None, jobs: dict[str, dict[str, Any]] | None) -> list[str]:
    """The jobs whose site description the text spells out: every telling word of the description present, and at
    least two of them (a one-word description like a town name would match any supplier from that town). The
    description's words must be the job's alone — two jobs on one site name nothing."""
    if not jobs or not text:
        return []
    words = site_words(text)
    if len(words) < 2:
        return []
    full, partial = [], []
    for key, j in jobs.items():
        jw = j.get("words") or set()
        if len(jw) < 2:
            continue
        if jw <= words:
            full.append(key)
        elif len(jw) >= 3 and len(jw & words) >= 2:
            partial.append(key)  # "Alpha Barracks" for a job described as "Alpha Barracks Town": two of three telling words
    if full:
        shared = {k for k in full for o in full if o != k and (jobs[o].get("words") or set()) == (jobs[k].get("words") or set())}
        return [k for k in full if k not in shared]
    return partial if len(partial) == 1 else []  # a partial match names a job only when it can name no other


def unique_words(job_dir: dict[str, dict[str, Any]]) -> dict[str, str]:
    """{word: job key} for the words (five letters or more) that belong to one job's description alone: "riverside"
    names its job on its own; "barracks", on two jobs, names neither, nor does a word of one job's name that is in
    another job's address or client's name ("Navan" when another job's site is in Navan)."""
    owners: dict[str, set[str]] = {}
    for key, j in job_dir.items():
        for w in (j.get("words") or set()) | (j.get("place") or set()):
            if len(w) >= 5 and w.isalpha():
                owners.setdefault(w, set()).add(key)
    return {w: next(iter(ks)) for w, ks in owners.items() if len(ks) == 1 and w in (job_dir[next(iter(ks))].get("words") or set())}


def job_of_line(line: str, job_dir: dict[str, dict[str, Any]], uniq: dict[str, str] | None = None) -> str | None:
    """The job one line of an invoice names: its job number, its site code, its site's name as the sheet spells it,
    or a word that is one job's alone. None when it names none or more than one."""
    if not line or not job_dir:
        return None
    ref = ref_from(line)
    if ref and ref in job_dir:
        return ref
    by_code = {j["code"]: k for k, j in job_dir.items() if j.get("code")}
    for c in site_codes(line):
        if c in by_code:
            return by_code[c]
    key = by_site_name(line, job_dir, fuzzy=True)
    if key:
        return None if other_clients_client(line, job_dir, key) else key
    uniq = uniq if uniq is not None else unique_words(job_dir)
    words = joined_words(line)
    hits = {k for w, k in uniq.items() if close_word(w, words)}  # "Park west" for "Parkwest", "Mochas" for "Mochta"
    if len(hits) != 1:
        return None
    key = next(iter(hits))
    return None if other_clients_client(line, job_dir, key) else key


def line_split(text: str | None, total: float | None, net: float | None, job_dir: dict[str, dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """``line_split_why`` without the reason."""
    return line_split_why(text, total, net, job_dir)[0]


def _eur(v: float) -> str:
    return f"{v:,.2f}"


def line_split_why(text: str | None, total: float | None, net: float | None, job_dir: dict[str, dict[str, Any]] | None) -> tuple[list[dict[str, Any]] | None, str | None]:
    """``line_split`` and, when no split is made, why in one sentence (stored as the document's ``split_note``, shown
    as "Split?"): no text, no jobs on the sheet yet, no figure, no line naming a job, one job only (named, with its
    sum), or the jobs' parts not fitting the net or the total. A subcontractor's invoice whose lines name several jobs split by job. A line naming a job and ending with an
    amount ("Day work Riverside 2 men ... 2,600.00") is that job's; a line naming a job with no amount opens that
    job's section, and the amount lines below it, up to the next such line, are its ("Riverside" / "Day work 2 men
    2,600.00" / "Travel 120.00"). An amount is a figure with cents or a whole number of 100 or more ("Invoice 14",
    "8 hrs" are none). Only when two jobs or more are named and their parts come to at least half of the
    invoice's net or total and no more than it; what is left goes to the invoice's own job as a remainder part.
    [{"site", "amount", "job"}], else None. The "Site:" sections of ``textract.site_sections`` come first."""
    from . import textract  # lazy: textract is the lower layer
    figures = [float(x) for x in (net, total) if x is not None and float(x) > 0]
    if not text:
        return None, "no text in the file (a scan): the lines cannot be read"
    if not job_dir:
        return None, "no jobs on the sheet yet to match the lines against"
    if not figures:
        return None, "no net or total on the document to fit the parts to"
    uniq = unique_words(job_dir)
    skipped_amounts = 0
    unnamed = 0.0
    sums: dict[str, float] = {}
    order: list[str] = []
    section: str | None = None
    for line in [ln for ln in _paired_lines(text.splitlines(), job_dir, uniq) if not _not_a_job_line(ln)]:
        v = textract.line_amount(line)
        if v is not None and (abs(v) < 1 or (not re.search(r"[.,]\d{1,2}\s*(?:€|£|eur)?\s*\|*\s*$|\d[.,]\d{3}", line.rstrip(" |"), re.I) and abs(v) < 100)):
            v = None
        key = job_of_line(line, job_dir, uniq)
        if v is None:
            if key is not None and len(site_words(line)) <= 6:
                section = key  # a site's name on its own line: the amounts below are its
            continue
        key = key or section
        if key is None:
            skipped_amounts += 1  # an amount on a line naming no job, under no job's section
            unnamed += v
            continue
        if key not in sums:
            sums[key] = 0.0
            order.append(key)
        sums[key] += v
    found = "; ".join(f"{job_dir[k]['name']} {_eur(sums[k])}" for k in order)
    if not order:
        return None, f"no line names a job the sheet knows ({skipped_amounts} amount line(s), none under a job)"
    if len(order) < 2:
        return None, f"one job named only: {found} ({skipped_amounts} amount line(s) under no job)"
    if any(sums[k] <= 0 for k in order):
        return None, f"a job's lines add to nothing: {found}"
    named = round(sum(sums.values()), 2)
    figure = next((f for f in figures if 0.5 * f <= named <= f + 1), None)  # the net when the lines are net amounts, the total when the reader gave only that
    if figure is None and unnamed > 0:
        figure = next((f for f in figures if abs(named + unnamed - f) <= 1), None)  # the named parts and the lines naming no job make the figure together: split, the rest as "other lines"
    if figure is None:
        return None, f"the parts ({found}) come to {_eur(named)}, which fits neither net nor total ({', '.join(_eur(f) for f in figures)}): half to all of the figure" + (f"; with the {_eur(unnamed)} of lines naming no job, {_eur(round(named + unnamed, 2))}" if unnamed else "")
    out = [{"site": job_dir[k]["name"], "amount": round(sums[k], 2), "job": k} for k in order]
    rest = round(figure - named, 2)
    if rest > 1:
        out.append({"site": "other lines", "amount": rest})
    return out, None


_SKIP_LINE = re.compile(r"\s*(?:sub\s*-?\s*)?total\b|\s*(?:invoice|inv|page|date|tel|ref|order|account|iban|bic|to|from|bill)\b", re.I)
_BANK_LINE = re.compile(r"\b(?:iban|bic|swift|sort\s*code|acc(?:ount)?\.?\s*(?:no|nr|number)|a/c|tel|phone|mobile|mob|fax|vat\s*(?:no|nr|number|reg\w*)|pps|tax\s*(?:ref|reg\w*)|e-?mail)\b|\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b", re.I)  # the last: an IBAN written bare ("IE29AIBK93115212345678")


def _not_a_job_line(line: str) -> bool:
    """The invoice's own total, subtotal and VAT lines, its headings, parties, references, bank details and phone
    numbers: never a job's amounts (an IBAN or an account number ends in digits like an amount does)."""
    from . import textract
    return bool(textract._TOTAL_LABEL.search(line) or textract._NET_LABEL.search(line) or re.search(r"\bvat\b", line, re.I) or _SKIP_LINE.match(line) or _BANK_LINE.search(line) or _FOOT_LINE.search(line))


_FOOT_LINE = re.compile(r"\b(?:gross\s+pay|total\s+payable|amount\s+payable|balance|invoice\s+total)\b", re.I)  # a subcontractor sheet's own total line


_ONLY_FIGURES = re.compile(r"[\d.,\-€£$%x×*|:/\s]|\b(?:eur|euro|gbp|nr|no|qty|hrs?|hours?|each|pcs?|units?)\b", re.I)
_QTY = re.compile(r"(?:\bx\s*(\d+)\b|\b(\d+)\s*(?:nr|no|x|pcs?|units?|each)\b)", re.I)
_DATE_LINE = re.compile(r"^\s*\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\s*$")
_HEADER_WORDS = {"invoice", "description", "descriptions", "qty", "quantity", "unit", "price", "subtotal", "total", "amount", "date", "item", "items",
                 "details", "rate", "hours", "hrs", "days", "net", "vat", "gross", "pay", "ref", "reference", "number", "code", "company", "address", "name"}
_FOOT_TEXT = re.compile(r"\b(?:thank|thanks|regards|payment|payments|due|terms|please|signed|signature|yours|sincerely|bank|cheque|transfer|paid|within|days|contact|queries|query|question|questions|e&oe|errors|omissions)\b", re.I)


def _paired_lines(lines: list[str], job_dir: dict[str, dict[str, Any]], uniq: dict[str, str]) -> list[str]:
    """A PDF whose text comes out column by column — the amounts first ("8.986,00€ 8.986,00€", "650,00€ 2.600,00€"),
    the descriptions after ("… x 4nr dormers", "… High Roof PVC"), even past the sheet's own Gross Pay line and its
    closing words — read as rows again: each amount-only line is paired with a description that follows, by the
    quantity when the line's unit price and total give one and a description carries it ("x 4nr"), else in order.
    A date, the sheet's own total line and lines such as "Thank you for your business" are neither amount nor
    description. Lines read as rows already are returned as they are."""
    from . import textract
    amount_only = [i for i, ln in enumerate(lines) if ln.strip() and _ONLY_FIGURES.sub("", ln) == "" and re.search(r"\d", ln)
                   and not _DATE_LINE.match(ln) and not _not_a_job_line(ln) and textract.line_amount(ln) is not None]
    if len(amount_only) < 2:
        return lines
    first = amount_only[0]
    descs = [i for i, ln in enumerate(lines) if i > first and i not in amount_only and textract.line_amount(ln) is None
             and any(w.isalpha() and w not in _HEADER_WORDS for w in site_words(ln))  # a plain word of its own: "Description", "Invoice", a bare IBAN are none
             and not _not_a_job_line(ln) and not _FOOT_TEXT.search(ln)]  # anywhere after the first amount; the sheet's own total and its closing words are no description
    if len(descs) < 2:
        return lines
    # the quantity each amount line implies (total / unit price, a whole number) and each description carries
    def qty_of_amounts(ln: str) -> int | None:
        vals = [textract._amount(m.group(1)) for m in re.finditer(textract._AMT, ln)]
        vals = [v for v in vals if v]
        if len(vals) >= 2 and vals[0] and vals[-1] / vals[0] >= 2 and abs(vals[-1] / vals[0] - round(vals[-1] / vals[0])) < 0.01:
            return int(round(vals[-1] / vals[0]))
        return 1 if len(vals) >= 2 and abs(vals[-1] - vals[0]) < 0.01 else None

    def qty_of_desc(ln: str) -> int | None:
        m = _QTY.search(ln)
        return int(m.group(1) or m.group(2)) if m else None

    pairing: dict[int, int] = {}
    aq = {i: qty_of_amounts(lines[i]) for i in amount_only}
    dq = {i: qty_of_desc(lines[i]) for i in descs}
    for i in amount_only:  # by quantity first: "x 4nr" belongs to the line whose total is four times its unit price
        q = aq[i]
        if q and q >= 2:
            match = [j for j in descs if dq[j] == q and j not in pairing.values()]
            if len(match) == 1:
                pairing[i] = match[0]
    for i in amount_only:  # the rest in order: the first descriptions still free, as many as there are amounts
        if i not in pairing:
            left = [j for j in descs if j not in pairing.values()]
            free = sum(1 for a in amount_only if a not in pairing)
            if len(left) > free:  # more descriptions than amounts: the ones naming a job over stray lines
                named = [j for j in left if job_of_line(lines[j], job_dir, uniq)]
                left = named or left
            if left:
                pairing[i] = left[0]
    if len(pairing) < 2:
        return lines
    used = set(pairing.values())
    out = []
    for i, ln in enumerate(lines):
        if i in pairing:
            out.append(f"{lines[pairing[i]].strip()} {ln.strip()}")
        elif i not in used:
            out.append(ln)
    return out


PLACE_KEY = "job_places"  # settings: JSON {"260": "Navan", ...} — words that are a job's place too, set by hand on the Admin page


def place_map() -> dict[str, str]:
    """The extra place words the admin gave jobs: {job key: "Navan, Meath"}. A job named for a town, when another
    job's site is in that town the sheet does not mention, gets the town here; the town then names neither job on
    its own."""
    import json
    from . import settings
    try:
        data = json.loads(settings.get(PLACE_KEY, "") or "{}")
    except ValueError:
        data = {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) else {}


def save_place_map(places: dict[str, str]) -> dict[str, str]:
    """Store the map, the jobs keyed as the directory keys them ("C260", "job 260" and "260" alike)."""
    import json
    from . import settings
    out: dict[str, str] = {}
    for k, v in places.items():
        key = ref_from(k) or k.strip()
        if key and v.strip():
            out[key] = " ".join(v.split())
    settings.set_many({PLACE_KEY: json.dumps(out)})
    return out


_directory_cache: tuple[float, str, dict[str, dict[str, Any]]] | None = None


def cached_directory() -> dict[str, dict[str, Any]]:
    """The job directory for the readers: rebuilt only when the ledger changed (one cheap query per call; a sync reads
    thousands of files and the workbook's jobs do not change between two of them)."""
    global _directory_cache
    import time
    from . import settings
    stamp = f"{config.DB_PATH}|{db.ledger_version()}|{settings.get(PLACE_KEY, '')}"
    if _directory_cache is None or _directory_cache[1] != stamp:
        _directory_cache = (time.monotonic(), stamp, directory(db.all_done_documents()))
    return _directory_cache[2]


def refs_in_text(text: str | None, limit: int = 12, jobs: dict[str, dict[str, Any]] | None = None) -> str:
    """The job references a document's own text carries, for linking an invoice when neither the reader's project
    field nor the file name names the job: "Your ref: C242", "Job No 118-2", "Site: XYZ051", or the site's name as
    the sheet spells it ("Alpha Barracks Town", with ``jobs`` the directory). A bare "C242" counts only on a line
    that reads like a reference (ref, order, site, job, project, quote, delivery, contract, address); a product
    code "C120" in a line of goods does not. Returns "job 242; job 118.2; XYZ051" (at most ``limit`` each)."""
    numbers: list[str] = []
    codes: list[str] = []
    for key in site_hits(text, jobs):
        if key not in numbers:
            numbers.append(key)
    for line in (text or "").splitlines():
        reffy = bool(_REF_LINE.search(line))
        for m in JOB_REF.finditer(line):
            if not reffy and not m.group(0).lower().startswith("job"):
                continue
            key = normalise(m.group(1) + (f".{m.group(2)}" if m.group(2) else ""))
            if key and key not in numbers:
                numbers.append(key)
        if reffy:
            for code in site_codes(JOB_REF.sub(" ", line)):
                if code not in codes:
                    codes.append(code)
    return "; ".join([f"job {n}" for n in numbers[:limit]] + codes[:limit])


_LEGAL = re.compile(r"\b(?:limited|ltd\.?|plc|llc|inc\.?|gmbh|b\.?v\.?|s\.?a\.?|co\.?|company)\b\.?", re.I)


def _client_key(name: str | None) -> str | None:
    """One key for a client's spellings on the sheets: "Alphaserve" / "Alphaserv Ltd", "Beta" / "Beta
    Construction", "Gamma Bros" / "Gammas" — legal suffixes, "Construction", "Group", punctuation and case
    dropped, a trailing s forgiven."""
    n = (name or "").strip()
    if not n:
        return None
    key = _LEGAL.sub(" ", n.lower())
    key = re.sub(r"\b(?:construction|contractors?|contracting|group|holdings?|developments?|homes|properties|property|builders?|bros|brothers)\b", " ", key)
    words = re.sub(r"[^a-z0-9]+", " ", key).split()
    if not words:
        return n
    base = words[-1] if len(words) >= 2 and len(words[0]) <= 2 else words[0]  # "J Smith" / "Jackie Smith": the surname; else the first word
    return re.sub(r"[es]+$", "", base) if len(base) > 5 else base  # "Alphaserve" / "Alphaserv", "Gammas" / "Gamma"


_TAIL = re.compile(r"\s+[-–—]\s+.*$|\s*\([^)]*\)\s*$")  # "Westpark - windows", "Westpark (phase 2)": a note after the name


def client_display(variants) -> str:
    """The one name to show for a client from its spellings: a note after a dash or in brackets dropped, then the
    longest spelling (the fuller "Delta Bros" over "Deltas", "Alphaserve Ltd" over "Alphaserv"), ties alphabetical."""
    names = [v.strip() for v in variants if v and v.strip()]
    cands = [_TAIL.sub("", v).strip() or v for v in names]
    return sorted(cands, key=lambda c: (-len(c), c.lower()))[0] if cands else ""


def canon_client(name: str | None) -> str | None:
    """One display name for a client's spellings. The name is fixed per client: stored the first time the job
    directory sees the client (``client_display`` of the spellings on its sheets) and never changed by a sync or a
    restart after that; Admin → Data → "Client → display name" changes it by hand."""
    base = _client_key(name)
    if base is None:
        return None
    if _client_names_text is None:  # first use in this process: the stored names
        from . import settings
        _load_client_names(settings.get(CLIENT_NAMES_KEY, ""))
    return _CLIENT_NAMES.setdefault(base, client_display([name]))


CLIENT_NAMES_KEY = "client_names"  # settings: JSON {client key: display name}
_CLIENT_NAMES: dict[str, str] = {}  # client key → display name: the stored names, plus any seen only in this process
_client_names_text: str | None = None  # the settings text the dict was loaded from
_names_lock = threading.Lock()


def _parse_names(text: str) -> dict[str, str]:
    import json
    try:
        data = json.loads(text or "{}")
    except ValueError:
        data = {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and v} if isinstance(data, dict) else {}


def _load_client_names(text: str) -> None:
    """Take the stored names when the setting changed (a hand edit, a client stored, another process)."""
    global _client_names_text
    if text == _client_names_text:
        return
    with _names_lock:
        _CLIENT_NAMES.clear()
        _CLIENT_NAMES.update(_parse_names(text))
        _client_names_text = text


def client_names() -> dict[str, str]:
    """The stored display names {client key: name}."""
    from . import settings
    return _parse_names(settings.get(CLIENT_NAMES_KEY, ""))


def _store_client_names(names: dict[str, str]) -> None:
    import json
    from . import settings
    global _client_names_text
    text = json.dumps(names, sort_keys=True, ensure_ascii=False)
    settings.set_many({CLIENT_NAMES_KEY: text})
    with _names_lock:
        _CLIENT_NAMES.clear()
        _CLIENT_NAMES.update(names)
        _client_names_text = text


def remember_client_names(job_dir: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Fix the display name of every client the directory knows that has none stored yet, from the spellings its
    jobs carry; a stored name is never changed here. Returns the names stored this time."""
    spellings: dict[str, set[str]] = {}
    for j in job_dir.values():
        key = _client_key(j.get("client"))
        if key:
            spellings.setdefault(key, set()).add(j["client"].strip())
    stored = client_names()
    new = {k: client_display(v) for k, v in spellings.items() if k not in stored}
    if new:
        _store_client_names({**stored, **new})
    return new


def save_client_names(names: dict[str, str]) -> dict[str, str]:
    """Admin → Data: {a spelling of the client: the name to show}, replacing the stored map (a client left out
    gets the rule's name again at the next directory build)."""
    out: dict[str, str] = {}
    for k, v in names.items():
        key = _client_key(k)
        shown = " ".join(v.split())
        if key and shown:
            out[key] = shown
    _store_client_names(out)
    return out


def canon_supplier(name: str | None) -> str:
    """One key for a supplier's name variants: "ACME CONSTRUCTION LTD" / "Acme Construction Limited" /
    "Guard Rail Safety Systems LTD" / "Guard Rail Safety Systems" / "Membrane Co Ltd - Ireland" / "Membrane Co LTD" are one
    supplier. Legal suffixes, a trailing "- Ireland" / "(Dublin)" and punctuation are dropped, case ignored."""
    n = (name or "").lower()
    ta = re.search(r"\b(?:trading\s+as|t/a|t\.a\.)\s+(.+)$", n)
    if ta:
        n = ta.group(1)  # "Acme Ltd trading as Steel Pressings" and "Steel Pressings" are one supplier
    n = re.sub(r"\s*[-–(]\s*(?:ireland|uk|dublin|cork|galway|limerick|[a-z ]*division|ballymount)\)?\s*$", "", n)
    n = _LEGAL.sub(" ", n)
    n = re.sub(r"[^a-z0-9]+", " ", n)
    return " ".join(n.split())


def site_code(text: str | None) -> str | None:
    """The site code in a sheet description or a document ("XYZ 051", "QRS060 x 72nr", "LMN072"): letters then digits,
    one spelling ("XYZ051"). A job number ("C274") is not a site code."""
    for m in SITE_CODE.finditer((text or "").upper()):
        if not JOB_REF.fullmatch(m.group(0)):
            return m.group(1) + m.group(2)
    return None


def cost_group(category: str | None) -> str:
    """materials / labour / other_costs: Cormac's split of money out."""
    if category in LABOUR:
        return "labour"
    if category in MATERIALS:
        return "materials"
    return "other_costs"


def sheet_key(name: str) -> str:
    """One spelling for a sheet name: "Turnover & WIH 2026", "Turnover and WIH 2026 " and "TURNOVER AND WIH 2026" are
    the same sheet."""
    return " ".join(re.sub("[^a-z0-9]+", " ", (name or "").lower().replace("&", " and ")).split())


def superseded(docs: list[dict[str, Any]]) -> set[int]:
    """The ids of turnover-table rows that come from an older copy of a workbook: when two workbooks, in the same
    source or in two sources, carry a sheet of the same name (a "Superseded copies" folder, a saved-as copy, the
    same workbook connected twice), only the most recently modified workbook's rows count. Nothing is deleted; the
    rows are simply left out of every figure."""
    newest: dict[str, tuple[str, int, int | None, str]] = {}  # sheet → (modified_at, parser version, source, file)
    rows: list[tuple[int, str, tuple[str, int, int | None, str]]] = []
    for d in docs:
        sid = d.get("source_id") or ""
        if d.get("model") != jobtable.MODEL or db.SHEET_SEP not in sid:
            continue
        file, _, rest = sid.partition(db.SHEET_SEP)
        sheet = sheet_key(rest.split("#", 1)[0])
        raw = d.get("raw") if isinstance(d.get("raw"), dict) else {}
        copy = (d.get("modified_at") or "", raw.get("parser") or 0, d.get("source_ref"), file)
        rows.append((d["id"], sheet, copy))
        if sheet not in newest or copy > newest[sheet]:
            newest[sheet] = copy
    return {i for i, sheet, copy in rows if newest[sheet][2:] != copy[2:]}


_dir_memo: list[tuple[Any, tuple[str, str], dict[str, dict[str, Any]]]] = []
DIR_ENTRIES = 6


def directory(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """``_directory_build`` once per document list object (and the place words and client names set by hand):
    every page of one request, and every request on the same cached list, shares the one directory. The last few
    lists are kept. The first build that meets a client stores its display name (``remember_client_names``)."""
    global _dir_memo
    from . import settings
    places = settings.get(PLACE_KEY, "")
    names = settings.get(CLIENT_NAMES_KEY, "")
    _load_client_names(names)
    for m in _dir_memo:
        if m[0] is docs and m[1] == (places, names):
            return m[2]
    built = _directory_build(docs)
    if remember_client_names(built):  # a client seen for the first time: its display name is now stored
        names = settings.get(CLIENT_NAMES_KEY, "")
    _dir_memo = [m for m in _dir_memo if m[0] is not docs][-(DIR_ENTRIES - 1):] + [(docs, (places, names), built)]
    return built


_site_memo: list[tuple[Any, dict[tuple[str | None, bool], str | None]]] = []  # per directory object: {(text, fuzzy): the job}
SITE_MEMO_DIRS = 4
SITE_MEMO_TEXTS = 60000


def by_site_name(text: str | None, jobs: dict[str, dict[str, Any]], fuzzy: bool = False) -> str | None:
    """``_by_site_name`` once per (directory object, text): a directory is built once per document list and the
    same file names, folders and reader's sites are matched against it by every page."""
    global _site_memo
    for entry in _site_memo:
        if entry[0] is jobs:
            table = entry[1]
            break
    else:
        table = {}
        _site_memo = _site_memo[-(SITE_MEMO_DIRS - 1):] + [(jobs, table)]
    key = (text, fuzzy)
    try:
        return table[key]
    except KeyError:
        pass
    value = _by_site_name(text, jobs, fuzzy)
    if len(table) >= SITE_MEMO_TEXTS:
        table.clear()
    table[key] = value
    return value


def _directory_build(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """{job key: {key, name, client, contract, quoted_margin}} from the job records and turnover figures the
    workbooks gave (model jobtable / jobsheet). The contract is the latest year sheet's contract total (contract
    plus variations) when there is one, else the job record's total; the quoted margin the latest sheet's budget
    margin. The Retention sheet's wording names the job."""
    jobs: dict[str, dict[str, Any]] = {}
    old = superseded(docs)
    for d in docs:
        if d.get("model") not in SHEET_MODELS or not d.get("project") or d["id"] in old:
            continue
        key = ref_from(d["project"])
        if not key:
            continue
        raw = d.get("raw") if isinstance(d.get("raw"), dict) else {}
        year = raw.get("year") or 0
        j = jobs.setdefault(key, {"key": key, "job_no": None, "name": d["project"], "client": None, "contract": None, "quoted_margin": None,
                                  "sheet": {}, "sheets": {}, "retention": {}, "contract_full": None, "_named": 0, "_client_rank": 0, "_contract_year": -1, "_margin_year": -1, "_sheet_year": -1})
        if raw.get("job_no") and (j["job_no"] is None or year):  # the year sheet's spelling ("C274") over Retention's ("274")
            j["job_no"] = str(raw["job_no"])
        if year:  # each year sheet's row: contract, variations, total, gross profit, carry over, and any column the app does not know
            row = {"year": year, "sheet": raw.get("sheet"), **{k: raw.get(k) for k in SHEET_FIGURES if raw.get(k) is not None}}
            if raw.get("other"):
                row["other"] = raw["other"]
            j["sheets"][year] = row
            if year >= j["_sheet_year"]:  # the latest one speaks for the job
                j["sheet"], j["_sheet_year"] = row, year
        elif not year and d.get("doc_type") == "other" and raw:  # the Retention sheet's row
            j["retention"] = {"sheet": raw.get("sheet"), "note": raw.get("note"), **{k: raw.get(k) for k in RETENTION_FIGURES if raw.get(k) is not None}}
        if raw.get("address"):  # the job sheet's line under the site: the development or the town
            j["place"] = (j.get("place") or set()) | site_words(raw["address"])
        rank = 2 if d.get("model") == jobtable.MODEL else 1  # the Retention sheet's wording and Client column over a job sheet's (whose "customer" is the site)
        if d.get("doc_type") == "other" and not year and rank > j["_named"]:  # the Retention sheet (or, failing it, a job sheet) names the job
            j["name"], j["_named"] = d["project"], rank
        if d.get("counterparty_role") == "customer" and d.get("counterparty") and (not j["client"] or (not year and rank > j["_client_rank"])):
            j["client"], j["_client_rank"] = d["counterparty"], rank
        contract = raw.get("contract_total") or raw.get("contract_value") or (d.get("total") if d.get("doc_type") == "other" else None)
        if contract and year >= j["_contract_year"]:
            j["contract"], j["_contract_year"] = contract, year
        if contract and float(contract) > float(j.get("contract_full") or 0):
            j["contract_full"] = contract  # the whole job's contract: the largest figure any sheet gave it (a later year's row holds only the carry-over)
        if raw.get("budget_margin") is not None and year >= j["_margin_year"]:
            j["quoted_margin"], j["_margin_year"] = raw["budget_margin"], year
    seen: dict[str, str | None] = {}  # site code → job key, None when two jobs share a code
    for j in jobs.values():
        for k in ("_named", "_client_rank", "_contract_year", "_margin_year", "_sheet_year"):
            j.pop(k)
        description = j["name"].split(" (job ")[0]
        code = site_code(description)
        j["code"] = code
        words = site_words(description) - site_words(j.get("client"))  # the client's name is on every invoice to it: never a site word
        j["words"] = words if words and len(description) >= 6 else set()
        j["place"] = ((j.get("place") or set()) | site_words(j.get("client"))) - words  # where else the job's words may come from: its address, its client's name
        if code:
            seen[code] = None if code in seen and seen[code] != j["key"] else j["key"]
    for j in jobs.values():
        if j.get("code") and seen.get(j["code"]) != j["key"]:
            j["code"] = None  # shared by two jobs: not a way to tell them apart
    for key, words in place_map().items():  # the admin's place words: "Navan" for a job the sheet does not put in Navan
        if key in jobs:
            jobs[key]["place"] |= site_words(words) - jobs[key]["words"]
    return jobs


def link(docs: list[dict[str, Any]], jobs: dict[str, dict[str, Any]] | None = None) -> dict[int, str | None]:
    """{document id: job name} for the documents whose project, file name or folder carries a known job number
    and whose project is not that job's name yet. A workbook row of the job spelt another way on another sheet
    ("XYZ051" on a year sheet, "XYZ 051" on the Retention sheet) gets the one name too. Hand-corrected rows are left."""
    jobs = directory(docs) if jobs is None else jobs
    out: dict[int, str] = {}
    if not jobs:
        return out
    by_code = {j["code"]: k for k, j in jobs.items() if j.get("code")}
    names = {j["name"] for j in jobs.values()}
    # The invoice copy that a job sheet's invoice column doubles (app/dedupe.py: same net to the cent, dates close)
    # is that job's invoice: the sheet row names the job, the copy is linked through it.
    twin = {d["duplicate_of"]: ref_from(d.get("project")) for d in docs if d.get("model") == jobsheet.MODEL and d.get("duplicate_of") and d.get("project")}
    for d in docs:
        if d.get("overridden"):
            continue
        if d.get("model") in SHEET_MODELS:  # a workbook row: the job number in its project text names the job
            key = ref_from(d.get("project"))
            if key and key in jobs and d.get("project") != jobs[key]["name"]:
                out[d["id"]] = jobs[key]["name"]
            continue
        told = d.get("project_read") or (d.get("project") if d.get("project") not in names else None)  # the site the reader named; a project that is a job's name is this app's own writing, not evidence
        key = ref_from(told, d.get("name"), d.get("folder"), d.get("text_refs")) or twin.get(d["id"])  # text_refs: the document's own text
        if not key and by_code:  # no job number: the site code the sheet's description uses ("XYZ051") is as good
            for t in (told, d.get("name"), d.get("folder"), d.get("document_number"), d.get("summary"), d.get("text_refs")):
                code = next((c for c in site_codes(t) if c in by_code), None)
                if code:
                    key = by_code[code]
                    break
        if not key:  # failing both: the site the reader named, or the file name / folder, is one job's description
            for t in (told, d.get("name"), d.get("folder")):
                key = by_site_name(t, jobs)
                if key:
                    break
        if key and key in jobs and d.get("project") != jobs[key]["name"]:
            out[d["id"]] = jobs[key]["name"]
        elif not key and d.get("project") in names and d.get("project") != NO_PROJECT:
            out[d["id"]] = None  # placed on a job earlier by a rule since withdrawn (the client's name): the link goes, the invoice sits under "not on a job"
    return out


def client_of_job(job_name: str, docs: list[dict[str, Any]]) -> str | None:
    """The client of a job, by the job's name as the app spells it, from the workbook rows; None when unknown."""
    for j in directory(docs).values():
        if j.get("name") == job_name:
            return canon_client(j.get("client")) or None
    return None


def unread_on_job(unread: list[dict[str, Any]], jobs: dict[str, dict[str, Any]]) -> dict[int, str]:
    """{document id: job name} for documents the reader has not read (error, skipped, waiting) whose file name or
    folder names a job: they belong on the job's page too, with their link, even before they can be read."""
    out: dict[int, str] = {}
    by_code = {j["code"]: k for k, j in jobs.items() if j.get("code")}
    for d in unread:
        key = ref_from(d.get("name"), d.get("folder"))
        if not key:
            for t in (d.get("name"), d.get("folder")):
                code = site_code(t)
                if code and code in by_code:
                    key = by_code[code]
                    break
        if not key:
            for t in (d.get("name"), d.get("folder")):
                key = by_site_name(t, jobs)
                if key:
                    break
        if key and key in jobs:
            out[d["id"]] = jobs[key]["name"]
    return out


def refresh() -> int:
    """Put every document that names a known job on that job. Returns how many changed."""
    docs = db.all_done_documents()
    changes = link(docs)
    if changes:
        names = {j["name"] for j in directory(docs).values()}
        read_text = {d["id"]: d.get("project") for d in docs if d["id"] in changes and d.get("project") and d.get("project") not in names}
        db.set_projects(changes, read_text)
        dropped = sum(1 for v in changes.values() if v is None)
        log.info("%d documents put on their job, %d taken off a job no rule supports", len(changes) - dropped, dropped)
    return len(changes)
