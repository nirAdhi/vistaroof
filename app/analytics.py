"""Aggregate the extracted documents into the numbers the dashboard shows.

``compute(docs, from, to)`` is the single source of every figure on the owner dashboard: totals,
monthly series, breakdowns, open invoices, projects, attention list. ``companies(docs)`` feeds the
Companies tab. Both are pure functions over the rows from ``db.all_done_documents()`` (status
``done`` only) so they are easy to unit-test and never touch the database themselves.

Conventions
-----------
* Amounts are net of VAT (``net_amount``) unless a key says ``gross``; sign comes from
  ``extract.TREATMENTS`` (credit notes are -1).
* A document without an issue date is placed by its file date and counted in ``undated_docs``.
* Open (unpaid) = payment_status in ``OPEN_STATUSES``; outstanding = total - amount_paid.
"""
from __future__ import annotations

import json
import re
import threading
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Callable

from . import categorise, db, extract, jobs, overheads, settings

OPEN_STATUSES = {"unpaid", "partial", "overdue", "unknown"}
VAT_MODES = ("excl", "incl")  # the one switch in the header: every figure before VAT (Cormac's default) or with VAT


def with_vat(docs: list[dict[str, Any]], vat: str) -> list[dict[str, Any]]:
    """The documents as the analytics should sum them: before VAT as stored (``net_amount``), or with VAT — the gross
    total where the document has one — when the header switch says so. ``net_excl`` keeps the before-VAT figure."""
    if vat not in VAT_MODES:
        raise ValueError("vat must be excl or incl")
    docs = _memo("prepared", docs, settings.get("read_from_year", ""), lambda: _flag_figure_outliers(_flag_vat_outliers(categorise.fill(start_year_floor(docs)))))  # documents before the start year count nowhere; an uncategorised supplier invoice takes its supplier's category, else the words in it
    if vat == "excl":
        return docs
    return [{**d, "net_excl": d.get("net_amount"), "net_amount": d["total"] if d.get("total") is not None else d.get("net_amount")} for d in docs]
OUTLIER_FLOOR = 50_000.0   # below this an amount is never called an outlier (a roofing job can cost that)
OUTLIER_FACTOR = 10.0      # ... above it, when it is also 10× the period's median document amount


def _eff_date(d: dict[str, Any]) -> str | None:
    return d.get("issue_date") or (d.get("modified_at") or "")[:10] or None


def _year_of(d: dict[str, Any]) -> int | None:
    """The year a document belongs to: its own date when the reader found one, else the year its folder or file
    date says (the same rule the sync uses to leave old files unread)."""
    y = (d.get("issue_date") or "")[:4]
    if y.isdigit():
        return int(y)
    from .sync import file_year  # lazy: sync imports the readers, not the analytics

    return file_year(d.get("folder"), d.get("modified_at"))


def start_year_floor(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Admin → Settings → "Read documents from … onwards" is a floor for the figures too: a document dated before
    that year counts nowhere — not in a job's paid out to date, not against its budget, not in the month table —
    even when it was read before the year was set. The workbook's own rows always stay, so the jobs do."""
    floor = settings.get_int("read_from_year", 0)
    if not floor:
        return docs
    out = []
    for d in docs:
        if d.get("model") in jobs.SHEET_MODELS:
            out.append(d)
            continue
        y = _year_of(d)
        if y is None or y >= floor:
            out.append(d)
    return out


def _month_range(start: str, end: str) -> list[str]:
    y, m = int(start[:4]), int(start[5:7])
    ey, em = int(end[:4]), int(end[5:7])
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def _r(x: float) -> float:
    return round(x + 0.0, 2)


def _outstanding(d: dict[str, Any]) -> float:
    total = d.get("total") or d.get("net_amount") or 0.0
    paid = d.get("amount_paid") or 0.0
    if d.get("payment_status") == "paid":
        return 0.0
    return max(total - paid, 0.0)


def companies(docs: list[dict[str, Any]], vat: str = "excl") -> list[dict[str, Any]]:
    """Every customer / supplier / employee with totals across all time."""
    docs = with_vat(docs, vat)
    agg: dict[str, dict[str, Any]] = {}
    for d in docs:
        name = (d.get("counterparty") or "").strip()
        if not name or d.get("duplicate_of"):
            continue
        c = agg.setdefault(name, {"name": name, "roles": {}, "docs": 0, "revenue": 0.0, "expenses": 0.0, "pipeline": 0.0,
                                  "outstanding": 0.0, "first_date": None, "last_date": None, "types": {}})
        c["docs"] += 1
        role = d.get("counterparty_role") or "other"
        c["roles"][role] = c["roles"].get(role, 0) + 1
        c["types"][d.get("doc_type") or "other"] = c["types"].get(d.get("doc_type") or "other", 0) + 1
        amt = (d.get("net_amount") or 0) * (d.get("sign") or 0)
        if d.get("treatment") == "revenue":
            c["revenue"] += amt
        elif d.get("treatment") == "expense":
            c["expenses"] += amt
        elif d.get("treatment") in ("pipeline", "commitment"):
            c["pipeline"] += amt
        if d.get("doc_type") in ("sales_invoice", "supplier_invoice") and d.get("payment_status") in OPEN_STATUSES:
            c["outstanding"] += _outstanding(d)
        ed = _eff_date(d)
        if ed:
            c["first_date"] = min(c["first_date"] or ed, ed)
            c["last_date"] = max(c["last_date"] or ed, ed)
    out = []
    for c in agg.values():
        c["role"] = max(c["roles"], key=c["roles"].get)
        for k in ("revenue", "expenses", "pipeline", "outstanding"):
            c[k] = _r(c[k])
        c["total"] = _r(c["revenue"] + c["expenses"])
        out.append(c)
    out.sort(key=lambda c: -c["total"])
    return out


MONEY_TREATMENTS = ("revenue", "expense", "pipeline", "commitment")


def _money_build(mine: list[dict[str, Any]], date_from: str | None, date_to: str | None) -> tuple[dict[str, float], list[dict[str, Any]], list[dict[str, Any]]]:
    """(totals, months, document rows) for the money documents of one job within the period: revenue, costs split
    materials / labour / other, quotes; revenue and costs by month; one row per document, newest first."""
    rows, months = [], {}
    totals = {"revenue": 0.0, "expenses": 0.0, "materials": 0.0, "labour": 0.0, "other_costs": 0.0, "overheads": 0.0, "pipeline": 0.0, "name_only": 0.0}
    for d in mine:
        if d.get("model") in jobs.SHEET_MODELS and not d.get("project"):
            continue  # the workbook's own sheets (the Retention sheet itself) are not documents of a job
        if (d.get("not_trading") or ({"statement_not_invoice", "figure_outlier", "figure_huge"} & set(d.get("flags") or []))) and d.get("treatment") in MONEY_TREATMENTS:
            # marked by hand as not a trading cost (a property bought at auction): on file, in the lists, in no total
            d = {**d, "treatment": "none", "sign": 0}  # a statement adds nothing, positive or negative, whatever else was written on its row; a figure ten times the supplier's usual, or over a million, waits to be looked at
        record = d.get("model") in jobs.SHEET_MODELS and d.get("treatment") not in MONEY_TREATMENTS and bool(d.get("project"))  # a job's workbook row that counts nothing
        paper = d.get("treatment") not in MONEY_TREATMENTS and not record  # a document with no money in it: a delivery note, a certificate, a note
        ed = _eff_date(d)
        if not record and ((date_from and (ed or "") < date_from) or (date_to and ed and ed > date_to)):
            continue
        sign = d.get("sign") or 0
        if not sign and d.get("treatment") in MONEY_TREATMENTS:
            sign = -1 if d.get("doc_type") == "credit_note" else 1  # a row written without its sign still counts, a credit note the other way
        amt = round((d.get("net_amount") or 0) * sign, 2)  # the cent the row shows is the cent the totals add
        if record:
            group = "record"  # listed so the row's story (contract, retention, why nothing counted) can be read
        elif paper:
            group = "document"  # listed with its link, counts nothing
        elif d["treatment"] == "revenue" and (d.get("model") not in jobs.SHEET_MODELS or d.get("invoice_only")):
            group = "invoice"  # an invoice to the client (a document, or a job summary sheet's column): evidence, listed with the job; the turnover workbook carries the turnover
        elif d["treatment"] == "revenue":
            totals["revenue"] += amt; group = "revenue"
        elif d["treatment"] == "expense":
            totals["expenses"] += amt; group = jobs.cost_group(d.get("category")); totals[group] += amt
            if d.get("_how") == "name":
                totals["name_only"] += amt  # on the job by its site's name alone: no C-number, no approved alias, no hand link
            if d.get("category") == "overhead":
                totals["overheads"] += amt  # the company's running costs (a supplier template's "overhead"): within other costs, shown apart
        else:
            totals["pipeline"] += amt; group = "quotes"
        if ed and group in ("revenue", "materials", "labour", "other_costs"):
            m = months.setdefault(ed[:7], {"month": ed[:7], "revenue": 0.0, "costs": 0.0})
            m["revenue" if group == "revenue" else "costs"] += amt
        rows.append({"id": d["id"], "name": d["name"], "date": ed, "undated": not d.get("issue_date"), "doc_type": d.get("doc_type"), "treatment": d["treatment"],
                     "group": group, "counterparty": d.get("counterparty"), "document_number": d.get("document_number"), "category": d.get("category"),
                     "net_amount": None if record or paper else (_r((d.get("net_amount") or 0) * sign) if d.get("net_amount") is not None else None),  # signed: a credit note reads −106
                     "total": None if record or paper else (_r((d.get("total") or 0) * sign) if d.get("total") is not None else None), "payment_status": d.get("payment_status"),
                     "web_link": d.get("web_link"), "flags": _flags(d), "confidence": d.get("confidence"), "summary": d.get("summary") if record or paper or d.get("part") else None,
                     "category_from": d.get("category_from"), "part": d.get("part"), "how": d.get("_how"),
                     "overhead_group": (d.get("overhead_group") or overheads.OTHER) if d.get("category") == "overhead" and group in ("materials", "labour", "other_costs") else None})
    rows.sort(key=lambda r: (r["group"] != "record", r["date"] or "", r["id"]), reverse=True)  # workbook rows first, then newest first
    totals = {k: _r(v) for k, v in totals.items()}
    month_rows = [{**m, "revenue": _r(m["revenue"]), "costs": _r(m["costs"])} for m in sorted(months.values(), key=lambda m: m["month"])]
    return totals, month_rows, rows


def _by_overhead_group(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per overhead sub-group with money in it: {group, docs, expenses}, in the groups' fixed order."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.get("overhead_group"):
            g = out.setdefault(r["overhead_group"], {"group": r["overhead_group"], "docs": 0, "expenses": 0.0})
            g["docs"] += 1
            g["expenses"] += r.get("net_amount") or 0
    order = {g: i for i, g in enumerate(overheads.GROUPS)}
    return [{**g, "expenses": _r(g["expenses"])} for g in sorted(out.values(), key=lambda g: order.get(g["group"], 99))]


def _by_category(rows: list[dict[str, Any]]) -> dict[str, float]:
    """{category: net amount} of the cost rows, largest first (fuel, insurance, hire … for the costs on no job)."""
    out: dict[str, float] = defaultdict(float)
    for r in rows:
        if r["group"] in ("materials", "labour", "other_costs"):
            out[r.get("category") or "not categorised"] += r.get("net_amount") or 0
    return {k: _r(v) for k, v in sorted(out.items(), key=lambda kv: -kv[1])}


IRISH_VAT_RATES = (0.0, 0.09, 0.135, 0.23)


def _flag_figure_outliers(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A supplier invoice more than ten times the supplier's largest other invoice (five or more of theirs, the
    figure above 1,000) is a lost decimal or a misread until someone has looked: flagged ``figure_outlier`` and
    counted nowhere (``_money``), listed with the mark. One over a million (``extract.HUGE_FIGURE``) is a number
    read as an amount whatever the supplier's others: ``figure_huge`` + ``needs_review``, counted nowhere. One under 5 from a supplier whose other invoices (three or
    more) are all 50 or above is a misread the other way: flagged ``total_tiny``, counted as it stands (it is
    pennies). A hand-corrected row has been looked at."""
    by_sup: dict[str, list[float]] = defaultdict(list)
    for d in docs:
        if d.get("treatment") == "expense" and d.get("model") not in jobs.SHEET_MODELS and d.get("net_amount") and d.get("counterparty"):
            by_sup[jobs.canon_supplier(d["counterparty"])].append(abs(float(d["net_amount"])))
    out = []
    for d in docs:
        if (d.get("treatment") == "expense" and d.get("model") not in jobs.SHEET_MODELS and not d.get("overridden") and "figure_huge" not in (d.get("flags") or [])
                and abs(float(d.get("net_amount") or 0)) > extract.HUGE_FIGURE):
            d = {**d, "flags": [f for f in (d.get("flags") or []) if f != "needs_review"] + ["figure_huge", "needs_review"]}  # a number read as an amount: counted nowhere until looked at
        if (d.get("treatment") == "expense" and d.get("model") not in jobs.SHEET_MODELS and d.get("net_amount") and d.get("counterparty") and not d.get("overridden")
                and not ({"figure_outlier", "figure_huge"} & set(d.get("flags") or []))):
            amounts = sorted(by_sup[jobs.canon_supplier(d["counterparty"])])
            mine = abs(float(d["net_amount"]))
            if len(amounts) >= 5 and mine > 1000 and mine == amounts[-1] and mine > 10 * amounts[-2]:
                d = {**d, "flags": list(d.get("flags") or []) + ["figure_outlier"]}
            elif 0 < mine < 5 and len(amounts) >= 4 and amounts[1] >= 50 and "total_tiny" not in (d.get("flags") or []):
                d = {**d, "flags": list(d.get("flags") or []) + ["total_tiny"]}  # a 1.00 among the supplier's hundreds: a misread, marked
        out.append(d)
    return out


def _flag_vat_outliers(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A supplier who charges VAT on nearly every invoice (three or more, 70 % with VAT) and an invoice of theirs with
    no VAT at all, net = total, under no reverse charge: the reader read the gross as the net, or missed the VAT
    line. Flagged ``vat_missing_for_supplier`` so it is looked at. When the supplier's invoices all carry one rate
    (23 % on nine in ten of them), the figure is taken as the gross and the net is what that rate implies
    (615.00 at 23 % → 500.00 net, 115.00 VAT), flagged ``net_from_supplier_rate``; a hand-corrected row is left."""
    charged: dict[str, list[bool]] = defaultdict(list)
    rates: dict[str, list[float]] = defaultdict(list)
    for d in docs:
        if d.get("treatment") == "expense" and d.get("model") not in jobs.SHEET_MODELS and d.get("total") and d.get("counterparty"):
            sup = jobs.canon_supplier(d["counterparty"])
            charged[sup].append(bool(d.get("vat_amount")))
            if d.get("vat_amount") and d.get("net_amount"):
                rates[sup].append(round(float(d["vat_amount"]) / float(d["net_amount"]), 3))
    usual = {k: v for k, v in charged.items() if len(v) >= 3 and sum(v) / len(v) >= 0.7}
    usual_rate: dict[str, float] = {}
    for sup in usual:
        for r in IRISH_VAT_RATES:
            if r and rates[sup] and sum(abs(x - r) <= 0.006 for x in rates[sup]) / len(rates[sup]) >= 0.9:
                usual_rate[sup] = r
    out = []
    for d in docs:
        sup = jobs.canon_supplier(d["counterparty"]) if d.get("counterparty") else None
        if (d.get("treatment") == "expense" and sup in usual and not d.get("vat_amount") and d.get("total") and "reverse_charge" not in (d.get("flags") or [])):
            flags = [f for f in (d.get("flags") or []) if f not in ("vat_missing_for_supplier", "net_from_supplier_rate")] + ["vat_missing_for_supplier"]
            d = {**d, "flags": flags}
            if sup in usual_rate and not d.get("overridden") and d.get("net_amount") is not None and abs(float(d["net_amount"]) - float(d["total"])) <= 0.01:
                net = round(float(d["total"]) / (1 + usual_rate[sup]), 2)
                d = {**d, "net_amount": net, "subtotal": net, "vat_amount": round(float(d["total"]) - net, 2), "flags": flags + ["net_from_supplier_rate"]}
        out.append(d)
    return out


REVIEW_FLAGS = ("needs_review", "job_ambiguous", "total_tiny", "figure_outlier", "figure_huge", "duplicate_file", "duplicate_number", "supplier_unknown", "total_not_in_text",
                "reread_rejected", "net_missing", "vat_missing_for_supplier", "net_from_supplier_rate", "decimal_restored", "vat_odd", "total_mismatch")


def review_list(docs: list[dict[str, Any]], date_from: str | None = None, date_to: str | None = None) -> list[dict[str, Any]]:
    """Every document a rule marked for a look (``REVIEW_FLAGS``: needs review, a tiny total, an outlier, a duplicate, an
    unknown supplier, a figure not in the text, a VAT doubt...), the marks the tables show included (the ones judged
    at view time too), for the period when one is given: the Documents tab's "To check" list, the marks first."""
    out = []
    for d in _drop_same_numbers(with_vat(docs, "excl")):
        if d.get("model") in jobs.SHEET_MODELS:
            continue
        day = _eff_date(d)
        if (date_from and (not day or day < date_from)) or (date_to and (not day or day > date_to)):
            continue
        flags = _flags(d)
        marks = [f for f in REVIEW_FLAGS if f in flags]
        if marks:
            out.append({**d, "status": "done", "flags": flags, "marks": marks})
    return sorted(out, key=lambda d: (REVIEW_FLAGS.index(d["marks"][0]), d.get("counterparty") or "", _eff_date(d) or ""))


def _flags(d: dict[str, Any]) -> list[str]:
    """The document's flags, plus ``vat_odd`` when its net and total imply a VAT rate that is not an Irish one
    (net 250, total 375 = 50%: the reader misread one of the two)."""
    flags = list(d.get("flags") or [])
    if d.get("not_trading") and "not_trading" not in flags:
        flags.append("not_trading")  # marked by hand as not a trading cost: the row shows it, the totals leave it out
    if "reverse_charge" in flags:
        return [f for f in flags if f not in ("vat_unknown", "vat_odd")]  # no VAT on it by law: nothing to doubt
    net, total = d.get("net_excl") if d.get("net_excl") is not None else d.get("net_amount"), d.get("total")
    if net and total and d.get("treatment") in ("expense", "revenue") and d.get("model") not in jobs.SHEET_MODELS:
        rate = (float(total) - float(net)) / float(net)
        if rate < -0.005 or all(abs(rate - r) > 0.006 for r in IRISH_VAT_RATES):
            flags.append("vat_odd")
    return flags


def _with_margin(p: dict[str, Any]) -> dict[str, Any]:
    p["profit"] = _r(p["revenue"] - p["expenses"])
    p["margin"] = _r(p["profit"] / p["revenue"] * 100) if p["revenue"] else None
    return p


_memos: dict[str, list[tuple[Any, Any, Any]]] = {}
_memo_lock = threading.Lock()
MEMO_ENTRIES = 6  # per name: the cached list, the summary's filtered list, a test's lists... each keeps its own


def _memo(name: str, obj: Any, extra: Any, build: Callable[[], Any]) -> Any:
    """``build()`` once per (the very list object ``obj``, ``extra``): the prepared documents, the documents by job,
    the inbox are pure functions of the document list and a setting or two, and a request (Home asks for the clients
    three times over) or a run of requests on the same ``db.cached_done_documents()`` list rebuilds none of them.
    The last ``MEMO_ENTRIES`` lists per name are kept, so two pages working on two lists do not evict each other."""
    with _memo_lock:
        for hit in _memos.get(name, ()):
            if hit[0] is obj and hit[1] == extra:
                return hit[2]
    value = build()
    with _memo_lock:
        entries = [h for h in _memos.get(name, []) if not (h[0] is obj and h[1] == extra)]
        entries.append((obj, extra, value))
        _memos[name] = entries[-MEMO_ENTRIES:]
    return value


_money_memo: dict[tuple[int, str | None, str | None], tuple[Any, Any]] = {}
MONEY_ENTRIES = 6000


def _money(mine: list[dict[str, Any]], date_from: str | None, date_to: str | None) -> tuple[dict[str, float], list[dict[str, Any]], list[dict[str, Any]]]:
    """``_money_build`` once per (the very list ``mine``, the period): a job's documents are one list object per
    document list (``_docs_by_job``), and its all-time and billed-to-date figures are asked for by every page."""
    key = (id(mine), date_from, date_to)
    hit = _money_memo.get(key)
    if hit is not None and hit[0] is mine:
        return hit[1]
    value = _money_build(mine, date_from, date_to)
    if len(_money_memo) >= MONEY_ENTRIES:
        _money_memo.clear()
    _money_memo[key] = (mine, value)
    return value


def _docs_by_job(docs: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """(job directory, {job name: its documents}) with every cost put on its job and duplicates dropped. Memoised per
    document list (see ``_memo``); callers read the result, never change it."""
    return _memo("by_job", docs, (settings.get(jobs.PLACE_KEY, ""), settings.get("unit_jobs", ""), settings.get(jobs.ALIAS_KEY, "")), lambda: _docs_by_job_build(docs))


def _docs_by_job_build(docs: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    job_dir = jobs.directory(docs)
    how_of = jobs.link_how(docs, job_dir)
    linked = {i: name for i, (name, _how, changed) in how_of.items() if changed}
    old = jobs.superseded(docs)
    docs = _drop_same_numbers(docs)
    per_job: dict[str, list[dict[str, Any]]] = defaultdict(list)
    names = {j["name"] for j in job_dir.values()}
    for d in docs:
        if d.get("duplicate_of") or d["id"] in old:
            continue
        own = linked.get(d["id"]) or d.get("project")
        how = how_of.get(d["id"], (None, None, False))[1] if own in names else None  # how the invoice reached its job: a name alone is the way to look at
        if own not in names:
            own = jobs.bucket_key(d.get("client")) or jobs.NO_PROJECT  # client set by hand, job not known: the client's bucket; else "not on a job" with the reader's text on the row
        parts = _site_parts(d, job_dir)
        if parts:
            for p in parts:  # one invoice, several sites: each site's job gets its part, the rest stays with the invoice's own job
                per_job[p.get("_job") or own].append(p if p.get("_job") else {**p, "_how": how})
            continue
        per_job[own].append({**d, "_how": how})
    only = invoice_only_ids(per_job)
    for name, mine in per_job.items():
        if any(d["id"] in only for d in mine):
            per_job[name] = [{**d, "invoice_only": True} if d["id"] in only else d for d in mine]
    return job_dir, per_job


_NUMBER_NOISE = re.compile(r"^(?:tax\s+)?(?:invoice|inv|credit\s+note|no|number|nr|num|#|[\s.:#/-])+", re.I)


def _dup_number(number: Any) -> str:
    """An invoice number as a key: "INVOICE No.01/2026", "Inv 01/2026" and "01/2026" are one number."""
    n = _NUMBER_NOISE.sub("", str(number or "").strip().lower())
    return re.sub(r"\s+", "", n)


_DATE_LIKE = re.compile(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}$")


def _reliable_number(d: dict[str, Any]) -> str | None:
    """The document number as a key when the reader read one worth trusting: three or more characters once "INVOICE
    No." and the like are stripped, with a digit in it, not a date and not the invoice's own amount (a reader that put
    the date or the total in the number box read no number at all)."""
    n = _dup_number(d.get("document_number"))
    if len(n) < 3 or not any(ch.isdigit() for ch in n) or _DATE_LIKE.match(n):
        return None
    digits = re.sub(r"\D", "", n)
    for amount in (d.get("net_amount"), d.get("total")):
        if amount and digits and digits == re.sub(r"\D", "", f"{abs(float(amount)):.2f}"):
            return None
    return n


def _drop_same_numbers(docs: list[dict[str, Any]], trust_numbers: bool = True) -> list[dict[str, Any]]:
    """One supplier, one invoice, one cost, whatever the folder. A second document from the same supplier (name
    variants being one) with the same reliably read number is the same invoice filed twice: it is marked a duplicate of
    the one kept and counts nowhere, flagged ``duplicate_number``. Two documents with different reliable numbers are
    never duplicates, whatever their date, amount or file size: a supplier issues two credits on one day for the same
    amount against two invoices. Only when a number is missing or unreliable (see ``_reliable_number``) on either side
    does the same file name, date or file size with the same amount make a duplicate, flagged ``duplicate_file``. The
    one kept is the hand-edited one, else the one read first (the lowest id). A hand-edited row is never marked (looked
    at), and one whose ``duplicate_of`` was set or cleared by hand stands as set. ``trust_numbers=False`` is the rule
    before 2026-12-24 (any matching key, a number or not), kept for the before/after report only."""
    by_number: dict[tuple[str, str], int] = {}
    by_file: dict[tuple[str, ...], tuple[int, bool]] = {}  # key -> (id kept, that document had a reliable number)
    marked: dict[int, dict[str, Any]] = {}
    for d in sorted(docs, key=lambda d: (not d.get("overridden"), d["id"])):  # the hand-edited first, then the oldest: they are kept
        if d.get("model") in jobs.SHEET_MODELS or d.get("treatment") not in ("expense", "revenue") or d.get("duplicate_of"):
            continue
        sup = jobs.canon_supplier(d.get("counterparty"))
        if not sup:
            continue
        number = _reliable_number(d) if trust_numbers else (_dup_number(d.get("document_number")) or None)
        if number is not None and len(number) < 3:
            number = None
        net = round(abs(float(d.get("net_amount") or 0)), 2)
        name = str(d.get("name") or "").strip().lower()
        file_keys: list[tuple[str, ...]] = []
        if net:
            if name:
                file_keys.append(("file", sup, name, str(net)))
            if d.get("issue_date"):
                file_keys.append(("date", sup, str(d["issue_date"]), str(net)))
            if d.get("size"):
                file_keys.append(("size", sup, str(d["size"]), str(net)))
        hit: tuple[int, str] | None = None
        if number is not None and (sup, number) in by_number:
            hit = (by_number[(sup, number)], "duplicate_number")
        else:
            for k in file_keys:
                if k in by_file and (not trust_numbers or number is None or not by_file[k][1]):  # a file match counts only when a number is missing on one side
                    hit = (by_file[k][0], "duplicate_file")
                    break
        if hit is not None and not d.get("overridden"):
            marked[d["id"]] = {**d, "duplicate_of": hit[0], "flags": list(d.get("flags") or []) + [hit[1]]}
            continue
        if number is not None:
            by_number.setdefault((sup, number), d["id"])
        for k in file_keys:
            by_file.setdefault(k, (d["id"], number is not None))
    return [marked.get(d["id"], d) for d in docs]


def duplicate_rule_changes(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every document whose counted status differs between the duplicate rule before 2026-12-24 (any matching key)
    and the rule now (a reliable number decides): id, file, supplier, number, date, amount, job, before and after."""
    prepared = with_vat(docs, "excl")
    before = {d["id"]: d for d in _drop_same_numbers(prepared, trust_numbers=False)}
    after = {d["id"]: d for d in _drop_same_numbers(prepared, trust_numbers=True)}

    def word(d: dict[str, Any]) -> str:
        if not d.get("duplicate_of"):
            return "counted"
        how = "same number" if "duplicate_number" in (d.get("flags") or []) else "same file name, date or size and amount"
        return f"not counted: duplicate of #{d['duplicate_of']} ({how})"

    out = []
    for i, d in after.items():
        b = before[i]
        if (b.get("duplicate_of") or None) == (d.get("duplicate_of") or None):
            continue
        out.append({"id": i, "name": d.get("name"), "supplier": d.get("counterparty"), "number": d.get("document_number"), "date": d.get("issue_date"),
                    "amount": d.get("net_amount"), "doc_type": d.get("doc_type"), "job": d.get("project"), "before": word(b), "after": word(d)})
    out.sort(key=lambda r: (r["supplier"] or "", r["date"] or "", r["id"]))
    return out


def _site_parts(d: dict[str, Any], job_dir: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """An invoice that covers several sites (``site_split``, from the invoice's own "Site:" lines) as one document
    per site with that site's amount — the whole figure counted once, each job charged its share. The site names
    the job by its description or site code; a part naming no job stays with the invoice's own job."""
    raw = d.get("site_split")
    if not raw or d.get("treatment") not in ("revenue", "expense") or (d.get("overridden") and d.get("project")):
        return []  # a job set by hand is never changed by the app: the whole invoice stays on it, split or not
    try:
        split = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    if not isinstance(split, list) or len(split) < 2 or not d.get("net_amount"):
        return []
    whole = sum(float(s.get("amount") or 0) for s in split) or 1.0
    scale = float(d["net_amount"]) / whole  # the net as stored (before or with VAT) spread in the sites' proportions
    by_code = {j["code"]: k for k, j in job_dir.items() if j.get("code")}
    out = []
    for n, s in enumerate(split, 1):
        site = str(s.get("site") or "")
        key = (s.get("job") if s.get("job") in job_dir else None) or jobs.by_site_name(site, job_dir) or next((by_code[c] for c in jobs.site_codes(site) if c in by_code), None) or jobs.ref_from(site)
        job = job_dir[key]["name"] if key and key in job_dir else None
        how = (s.get("how") if s.get("how") in jobs.HOW_RANK else None) or jobs.part_how(site, job_dir, key if job else None)
        amount = _r(float(s.get("amount") or 0) * scale)
        out.append({**d, "part": n, "name": f"{d['name']} › {site}", "net_amount": amount, "net_excl": _r(float(d.get("net_excl") or d["net_amount"]) * float(s.get("amount") or 0) / whole) if d.get("net_excl") is not None else None,
                    "total": _r(float(d["total"]) * float(s.get("amount") or 0) / whole) if d.get("total") is not None else None,
                    "summary": f"{site}: this site's part of an invoice covering {len(split)} sites.", "_job": job, "_how": how})
    return out


def invoice_only_ids(per_job: dict[str, list[dict[str, Any]]]) -> set[int]:
    """The turnover workbook carries the turnover. A job that has month figures from it keeps every other revenue
    record of it (the old job-costing workbook's JOB SUMMARY invoice columns, the invoice copies in the Invoices
    folder) as evidence only: listed with the job, never on top of the turnover, in the tree and in the summary
    alike. Returns the ids of such records."""
    out: set[int] = set()
    for mine in per_job.values():
        if any(d.get("model") == jobs.jobtable.MODEL and jobs.jobtable.COL_SEP in (d.get("source_id") or "") for d in mine):
            out.update(d["id"] for d in mine if d.get("treatment") == "revenue" and d.get("model") != jobs.jobtable.MODEL)  # a job sheet's column or an invoice copy
    return out


def clients(docs: list[dict[str, Any]], date_from: str | None, date_to: str | None, vat: str = "excl", documents: bool = False,
            unread: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """The tree Cormac reads the workbook by: every client, under it their projects (contract, variations, total,
    quoted margin and the latest year sheet's figures; revenue, costs and margin for the period; turnover by month;
    work in hand = contract less everything turned over so far), and with ``documents`` every document behind each
    project. A project is listed for a period when it has documents in it or sits on that year's "Turnover and WIH"
    sheet — a 2025-only project does not show for 2026; within one calendar year the list is exactly that year's
    sheet (as many projects per client as the sheet has) plus the catch-all. Turnover is the workbook's figures;
    a sales invoice document on a job is listed with the job but adds nothing to its turnover. Costs with no job
    go under "(no project stated)" for "(no client)"."""
    docs = with_vat(docs, vat)
    job_dir, per_job = _docs_by_job(docs)
    by_name = {j["name"]: j for j in job_dir.values()}
    unread_by_job: dict[str, int] = defaultdict(int)  # files the reader has not read whose name or folder names the job
    for _did, jname in jobs.unread_on_job(unread or [], job_dir).items():
        unread_by_job[jname] += 1
    years = range(int(date_from[:4]) if date_from else 0, int(date_to[:4]) + 1 if date_to else 9999)  # the period's years
    out: dict[str, dict[str, Any]] = {}

    def shell(client: str) -> dict[str, Any]:
        return out.setdefault(client, {"name": client, "jobs": [], "contract": 0.0, "variations": 0.0, "wih": 0.0, "turnover_to_date": 0.0, "revenue": 0.0,
                                       "expenses": 0.0, "materials": 0.0, "labour": 0.0, "other_costs": 0.0, "pipeline": 0.0, "docs": 0, "_months": {}, "_suppliers": set(),
                                       "bucket": {"docs": 0, "expenses": 0.0, "materials": 0.0, "labour": 0.0, "other_costs": 0.0, "documents": []}})
    for name in set(per_job) | set(by_name):
        bucket_of = jobs.bucket_client(name)
        if bucket_of:  # the client's invoices whose job is not known yet: the client's cost, no job's cost, margin, progress or forecast
            totals, months, rows = _money(per_job[name], date_from, date_to)
            c = shell(bucket_of)
            b = c["bucket"]
            b["docs"] = sum(1 for r in rows if r["group"] in COST_GROUPS)
            for k in ("expenses", "materials", "labour", "other_costs"):
                b[k] = _r(totals[k]); c[k] += totals[k]
            c["docs"] += b["docs"]
            c["_suppliers"].update(r["counterparty"] for r in rows if r["group"] in COST_GROUPS and r["counterparty"])
            if documents:
                b["documents"] = rows
            for m in months:
                cm = c["_months"].setdefault(m["month"], {"month": m["month"], "revenue": 0.0, "costs": 0.0})
                cm["costs"] += m["costs"]
            continue
        j = by_name.get(name) or {}
        client = jobs.canon_client(j.get("client")) or jobs.NO_CLIENT  # "Alphaserv" / "Alphaserve Ltd" / "Beta Construction" / "Beta": one client
        totals, months, rows = _money(per_job.get(name, []), date_from, date_to)
        sheet = j.get("sheet") or {}
        on_sheet = any(y in years for y in (j.get("sheets") or {}))  # on a "Turnover and WIH" sheet of one of the period's years
        single_year = bool(date_from and date_to and date_from[:4] == date_to[:4])
        money_rows = [r for r in rows if r["group"] not in ("record", "document")]
        if single_year:
            listed = on_sheet or (name == jobs.NO_PROJECT and bool(money_rows))  # exactly that year's sheet, as many projects as it has; plus the catch-all
        else:
            listed = bool(money_rows) or on_sheet or (not sheet.get("year") and bool(j) and not (date_from or date_to))
        if not listed:
            continue
        all_time, _, all_rows = _money(per_job.get(name, []), None, None)
        billed, _, _ = _money(per_job.get(name, []), None, _billed_until())  # the sheet's months before this month; this month's and later cells are projections
        year_sheet = (j.get("sheets") or {}).get(int(date_from[:4])) if single_year else None
        if year_sheet:  # the year's own row speaks for the year, not the latest sheet the job is on
            sheet = year_sheet
        contract = (sheet.get("contract_total") or sheet.get("contract_value")) if year_sheet else j.get("contract")
        quoted = sheet.get("budget_margin") if year_sheet and sheet.get("budget_margin") is not None else j.get("quoted_margin")
        sheet_value = sheet.get("turnover") if year_sheet else None  # the sheet's own Value column for the year
        job_row = _with_margin({"name": name, "job_no": j.get("job_no"), "client": client, "contract": contract, "quoted_margin": quoted,
                                "contract_value": sheet.get("contract_value") if year_sheet else (sheet.get("contract_value") or (j.get("retention") or {}).get("contract_value")),
                                "variations": sheet.get("variations"), "contract_total": sheet.get("contract_total"), "sheet_gross_profit": sheet.get("gross_profit"),
                                "carry_over": sheet.get("carry_over"), "sheet_year": sheet.get("year"), "retention": j.get("retention") or {},
                                "sheet_value": sheet_value, "sheet_mismatch": sheet_value is not None and abs(sheet_value - totals["revenue"]) > 1,
                                "turnover_to_date": all_time["revenue"],  # every year's figures for the job
                                "records": sum(1 for r in rows if r["group"] == "record"),
                                "wih": _r(max(contract - all_time["revenue"], 0.0)) if contract else None,  # work in hand: contract not yet turned over
                                **_budget_cost(j.get("contract_full") or contract, quoted, all_time["expenses"], billed["revenue"]), "paid_out_to_date": all_time["expenses"],
                                "name_only_cost": all_time["name_only"],  # the part of the cost on the job by its site's name alone
                                "contract_full": j.get("contract_full") or contract,  # the whole job's contract, the budget columns' basis
                                "docs_to_date": sum(1 for r in all_rows if r["group"] in COST_GROUPS),  # supplier invoices on the job whatever their year
                                "last_invoice_month": max((r["date"][:7] for r in all_rows if r["group"] in COST_GROUPS and r["date"] and r.get("doc_type") != "credit_note" and (r.get("net_amount") or 0) > 0), default=None),  # a real invoice, never a credit note
                                "last_invoice_date": max((r["date"] for r in all_rows if r["group"] in COST_GROUPS and r["date"] and r.get("doc_type") != "credit_note" and (r.get("net_amount") or 0) > 0), default=None),
                                "unread_count": unread_by_job.get(name, 0),  # files naming the job that the reader has not read
                                **totals, "months": months, "docs": sum(1 for r in rows if r["group"] in COST_GROUPS),  # supplier invoices
                                "sales_docs": sum(1 for r in rows if r["group"] in ("invoice", "quotes")),  # the invoices Cormac sent, and quotes: listed, not costs
                                "categories": _by_category(rows), "by_supplier": _by_supplier(rows), "overhead_groups": _by_overhead_group(rows),
                                "suppliers": sorted({r["counterparty"] for r in rows if r["group"] in COST_GROUPS and r["counterparty"]})})
        if documents:
            job_row["documents"] = rows
        c = shell(client)
        c["jobs"].append(job_row)
        c["_suppliers"].update(job_row["suppliers"])
        c["contract"] += contract or 0
        c["variations"] += job_row["variations"] or 0
        c["wih"] += job_row["wih"] or 0
        c["docs_to_date"] = c.get("docs_to_date", 0) + job_row["docs_to_date"]
        c["unread_count"] = c.get("unread_count", 0) + job_row["unread_count"]
        for k in ("turnover_to_date", "revenue", "expenses", "materials", "labour", "other_costs", "pipeline", "docs"):
            c[k] += job_row[k]
        for m in months:
            cm = c["_months"].setdefault(m["month"], {"month": m["month"], "revenue": 0.0, "costs": 0.0})
            cm["revenue"] += m["revenue"]; cm["costs"] += m["costs"]
    rows = []
    for c in out.values():
        c["jobs"].sort(key=lambda p: (p["job_no"] or "", p["name"]), reverse=True)
        for k in ("contract", "variations", "wih", "turnover_to_date", "revenue", "expenses", "materials", "labour", "other_costs", "pipeline"):
            c[k] = _r(c[k])
        c["months"] = [{**m, "revenue": _r(m["revenue"]), "costs": _r(m["costs"])} for m in sorted(c.pop("_months").values(), key=lambda m: m["month"])]
        c["suppliers"] = len(c.pop("_suppliers"))
        rows.append(_with_margin(c))
    rows.sort(key=lambda c: (c["name"] == jobs.NO_CLIENT, -(c["revenue"] + c["expenses"]), c["name"]))
    return rows


INVOICE_GROUPS = ("invoice", "materials", "labour", "other_costs", "quotes")  # the documents behind a project, not the workbook's own rows
COST_GROUPS = ("materials", "labour", "other_costs")  # the supplier invoices: what Cormac pays out on a job


def _billed_until() -> str:
    """The last day of last month: the turnover sheet's month cells from this month on are projections (coloured on
    the sheet), not what has been billed."""
    first = date.today().replace(day=1)
    return (first - timedelta(days=1)).isoformat()


def _budget_cost(contract: float | None, margin: float | None, paid_out: float, turnover_to_date: float | None = None) -> dict[str, Any]:
    """The sheet's only cost figure, planned not spent: Total × (1 − Budget Margin), for the whole contract — the largest
    contract any year's sheet gave the job, never a later year's carry-over. Beside it what the supplier invoices add up
    to so far (all time), what is left of the budgeted cost, and — because "contract less costs so far" is only the
    share not spent yet — the job's progress: % complete from what has been billed to the client against the contract
    (the sheet's valuations), the cost forecast at completion (costs so far / % complete), the forecast margin, and
    "over budget" meaning costs so far above the budget's share for the work done, not above the whole budget."""
    base = {"budget_cost": None, "budget_left": None, "budget_used_pct": None, "margin_so_far": None, "margin_so_far_pct": None,
            "pct_complete": None, "forecast_cost": None, "forecast_margin_pct": None, "over_budget": False, "billed_to_client": None, "costs_look_incomplete": False}
    if not contract:
        return base
    c = float(contract)
    base["margin_so_far"], base["margin_so_far_pct"] = _r(c - paid_out), _r((c - paid_out) / c * 100)
    pct = min(float(turnover_to_date) / c, 1.0) if turnover_to_date and turnover_to_date > 0 else None
    base["pct_complete"] = _r(pct * 100) if pct is not None else None
    base["billed_to_client"] = _r(float(turnover_to_date)) if turnover_to_date else 0.0
    budget = _r(c * (1 - float(margin) / 100)) if margin is not None else None
    used = paid_out / budget * 100 if budget else None
    base["costs_look_incomplete"] = bool(pct is not None and used is not None and pct * 100 - used > 30)  # far more billed than spent: invoices missing or unmatched
    if pct is not None and pct >= 0.05 and paid_out > 0 and not base["costs_look_incomplete"]:
        forecast = paid_out / pct
        base["forecast_cost"] = _r(forecast)
        base["forecast_margin_pct"] = _r((c - forecast) / c * 100)
    if margin is None:
        return base
    base.update({"budget_cost": budget, "budget_left": _r(budget - paid_out), "budget_used_pct": _r(paid_out / budget * 100) if budget else None,
                 "over_budget": bool(budget) and (paid_out > budget * pct if pct is not None and pct >= 0.05 else paid_out > budget)})
    return base


def _by_supplier(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per supplier, the spend on the job: invoices, materials, labour, other and the total, largest first."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r["group"] not in COST_GROUPS:
            continue
        key = jobs.canon_supplier(r.get("counterparty")) or "(supplier not read)"  # one line for a supplier's name variants
        s = out.setdefault(key, {"supplier": r.get("counterparty") or "(supplier not read)", "docs": 0, "materials": 0.0, "labour": 0.0, "other_costs": 0.0, "expenses": 0.0})
        s["docs"] += 1
        s[r["group"]] += r.get("net_amount") or 0
        s["expenses"] += r.get("net_amount") or 0
    rows_ = [{**s, **{k: _r(s[k]) for k in ("materials", "labour", "other_costs", "expenses")}} for s in out.values()]
    rows_.sort(key=lambda s: (-s["expenses"], s["supplier"]))
    return rows_


def _suggest_job(placed: list[tuple[str, str]], when: str | None) -> str | None:
    """The job this supplier's other invoices went to around the same time (within 60 days), the commonest; else
    None. A suggestion only: the row says so and one click assigns it."""
    if not placed:
        return None
    near: dict[str, int] = defaultdict(int)
    for d, job in placed:
        if when and d and abs((date.fromisoformat(d[:10]) - date.fromisoformat(when[:10])).days) <= 60:
            near[job] += 1
    pool = near or defaultdict(int)
    if not near:
        for _d, job in placed:
            pool[job] += 1
    return max(pool.items(), key=lambda kv: kv[1])[0]


def _unread_row(d: dict[str, Any]) -> dict[str, Any]:
    return {"id": d["id"], "name": d["name"], "date": (d.get("modified_at") or "")[:10] or None, "undated": True, "doc_type": None, "treatment": None,
            "group": "unread", "counterparty": None, "document_number": None, "category": None, "net_amount": None, "total": None,
            "payment_status": None, "web_link": d.get("web_link"), "flags": [], "confidence": None,
            "summary": f"{d['status']}: {d['error']}" if d.get("error") else d["status"], "status": d["status"]}


def folders(docs: list[dict[str, Any]], unread: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per source folder, the answer to "are these folders considered?": how many files it holds, how many were read,
    how many of those sit on a project and how many on none, and how many are not read yet (error, skipped,
    waiting). Workbook rows are not files and are left out."""
    docs = start_year_floor(docs)
    job_dir, per_job = _docs_by_job(docs)
    names = {j["name"] for j in job_dir.values()}
    on_job = {d["id"] for name, ds in per_job.items() if name in names for d in ds}
    out: dict[str, dict[str, Any]] = {}

    def row(folder: str) -> dict[str, Any]:
        folder = folder or "(no folder)"
        return out.setdefault(folder, {"folder": folder, "files": 0, "read": 0, "on_project": 0, "no_project": 0, "unread": 0})
    for d in docs:
        if db.SHEET_SEP in (d.get("source_id") or ""):
            continue
        f = row(d.get("folder") or "")
        f["files"] += 1
        f["read"] += 1
        f["on_project" if d["id"] in on_job else "no_project"] += 1
    for d in unread:
        f = row(d.get("folder") or "")
        f["files"] += 1
        f["unread"] += 1
    return sorted(out.values(), key=lambda f: f["folder"].lower())


def folder_documents(docs: list[dict[str, Any]], unread: list[dict[str, Any]], folder: str, vat: str = "excl") -> dict[str, Any] | None:
    """One folder's files: each with the project it sits on (or none), its figures and its link; the ones on no
    project first, then the ones not read yet, then the rest, newest first within each."""
    docs = with_vat(docs, vat)
    job_dir, per_job = _docs_by_job(docs)
    names = {j["name"] for j in job_dir.values()}
    job_of = {d["id"]: name for name, ds in per_job.items() if name in names for d in ds}
    mine = [d for d in docs if (d.get("folder") or "(no folder)") == folder and db.SHEET_SEP not in (d.get("source_id") or "")]
    unread_mine = [d for d in unread if (d.get("folder") or "(no folder)") == folder]
    if not mine and not unread_mine:
        return None
    _, _, rows = _money(mine, None, None)
    by_supplier_jobs: dict[str, list[tuple[str, str]]] = defaultdict(list)  # supplier → [(date, job)] over every placed document
    for name, ds in per_job.items():
        if name in names:
            for d in ds:
                if d.get("treatment") == "expense" and d.get("counterparty"):
                    by_supplier_jobs[jobs.canon_supplier(d.get("counterparty"))].append((_eff_date(d) or "", name))
    for r in rows:
        r["job"] = job_of.get(r["id"], "")
        if not r["job"] and r["group"] in COST_GROUPS and r.get("counterparty"):
            r["suggested_job"] = _suggest_job(by_supplier_jobs.get(jobs.canon_supplier(r["counterparty"]), []), r.get("date"))
    placed = jobs.unread_on_job(unread_mine, job_dir)  # a file not read yet still lands on the job its name or folder carries
    for d in unread_mine:
        rows.append({**_unread_row(d), "job": placed.get(d["id"], "")})
    rows.sort(key=lambda r: (r["date"] or "", r["id"]), reverse=True)  # newest first ...
    rows.sort(key=lambda r: 2 if r["job"] else (1 if r["group"] == "unread" else 0))  # ... within: on no project, not read yet, on a project
    return {"folder": folder, "files": len(rows), "on_project": sum(1 for r in rows if r["job"]), "unread": len(unread_mine),
            "no_project": sum(1 for r in rows if not r["job"] and r["group"] != "unread"), "documents": rows, "vat": vat}


def years(docs: list[dict[str, Any]]) -> list[int]:
    """The years the turnover workbook has a "Turnover and WIH" sheet for, newest first (never a year from a mistyped
    date on a document)."""
    job_dir = jobs.directory(docs)
    return sorted({y for j in job_dir.values() for y in j.get("sheets", {}) if 2000 <= y <= 2099}, reverse=True)


def year_table(docs: list[dict[str, Any]], year: int, vat: str = "excl") -> dict[str, Any]:
    """One "Turnover and WIH <year>" sheet as a table, every column of it: per project the job, description, client,
    budget margin, contract, variations, total, the twelve months, the year's value, the sheet's gross profit and
    carry over, any column the app does not know (kept under its own header), work in hand, and the year's costs
    and real margin from the documents; with the sheet's bottom lines (actual / projected turnover by month, secured
    value, work in hand, GP and margin for the year)."""
    docs = with_vat(docs, vat)
    job_dir, per_job = _docs_by_job(docs)
    months = [f"{year}-{m:02d}" for m in range(1, 13)]
    rows: list[dict[str, Any]] = []
    sheet_name = None
    for j in job_dir.values():
        sheet = (j.get("sheets") or {}).get(year)
        totals, by_month, docrows = _money(per_job.get(j["name"], []), f"{year}-01-01", f"{year}-12-31")
        if not sheet and not totals["revenue"]:
            continue  # not on that year's sheet and nothing turned over that year
        sheet = sheet or {}
        sheet_name = sheet_name or sheet.get("sheet")
        all_time, _, _ = _money(per_job.get(j["name"], []), None, None)
        contract = sheet.get("contract_total") or sheet.get("contract_value") or j.get("contract")
        rows.append(_with_margin({"name": j["name"], "job_no": j.get("job_no"), "client": j.get("client"), "budget_margin": sheet.get("budget_margin"),
                                  "contract_value": sheet.get("contract_value"), "variations": sheet.get("variations"), "contract": contract,
                                  "months": {m["month"]: m["revenue"] for m in by_month if m["revenue"]}, "value": totals["revenue"],
                                  "sheet_value": sheet.get("turnover"), "gross_profit": sheet.get("gross_profit"), "carry_over": sheet.get("carry_over"),
                                  "other": sheet.get("other") or {}, "wih": _r(max(contract - all_time["revenue"], 0.0)) if contract else None,
                                  "on_sheet": bool(sheet), **totals, "docs": len(docrows)}))
    rows.sort(key=lambda r: (r["job_no"] or "", r["name"]))
    other_columns = sorted({k for r in rows for k in r["other"]})
    t: dict[str, Any] = {"by_month": {m: _r(sum(r["months"].get(m, 0.0) for r in rows)) for m in months}}
    for k in ("contract_value", "variations", "contract", "value", "gross_profit", "carry_over", "wih", "expenses", "materials", "labour", "other_costs"):
        t[k] = _r(sum(r[k] or 0 for r in rows))
    t["sheet_margin"] = _r(t["gross_profit"] / t["value"] * 100) if t["value"] else None  # the sheet's GP over its value, like its bottom line
    t["profit"] = _r(t["value"] - t["expenses"])
    t["margin"] = _r(t["profit"] / t["value"] * 100) if t["value"] else None
    return {"year": year, "sheet": sheet_name, "months": months, "other_columns": other_columns, "rows": rows, "totals": t, "vat": vat}


def unread_rows(unread: list[dict[str, Any]], job_dir: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """{job name: rows} for the documents the reader has not read whose file name or folder names a job."""
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in unread:
        pass
    for did, job in jobs.unread_on_job(unread, job_dir).items():
        d = next(x for x in unread if x["id"] == did)
        out[job].append(_unread_row(d))
    return out


def client_detail(docs: list[dict[str, Any]], name: str, date_from: str | None, date_to: str | None, vat: str = "excl",
                  unread: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """One client's page: the tree above for that client, plus the documents that name the client but sit on none of
    its projects (an invoice to the client with no job number, say)."""
    c = next((x for x in clients(docs, date_from, date_to, vat, documents=True, unread=unread) if x["name"] == name), None)
    if c is None:
        return None
    on_jobs = {d["id"] for p in c["jobs"] for d in p["documents"]}
    others = [d for d in with_vat(docs, vat) if (d.get("counterparty") or "") == name and d["id"] not in on_jobs and not d.get("duplicate_of")]
    _, _, c["other_documents"] = _money(others, date_from, date_to)
    if c["bucket"]["documents"]:
        job_dir = jobs.directory(docs)
        mine = {k: j for k, j in job_dir.items() if jobs.canon_client(j.get("client")) == name}  # this client's jobs only: a suggestion never crosses clients
        by_id = {d["id"]: d for d in docs}
        placed: dict[str, list[tuple[str, str]]] = defaultdict(list)  # supplier → [(date, job)] over the client's placed invoices
        for pj in c["jobs"]:
            for d in pj["documents"]:
                if d.get("group") in COST_GROUPS and d.get("counterparty"):
                    placed[jobs.canon_supplier(d["counterparty"])].append((d.get("date") or "", pj["name"]))
        for r in c["bucket"]["documents"]:
            d = by_id.get(r["id"], {})
            key = next((k for k in (jobs.job_of_line(t, mine) for t in (d.get("project_read"), d.get("name"), d.get("folder"), d.get("text_refs"), d.get("summary")) if t) if k), None)
            r["suggested_job"] = (mine[key]["name"] if key else None) or (_suggest_job(placed.get(jobs.canon_supplier(r["counterparty"]), []), r.get("date")) if r.get("counterparty") else None)
            r["suggested_how"] = "text" if key else ("supplier" if r["suggested_job"] else None)
    if unread:
        by_job = unread_rows(unread, jobs.directory(docs))
        for pj in c["jobs"]:
            pj["documents"] = pj.get("documents", []) + by_job.get(pj["name"], [])
            pj["unread"] = len(by_job.get(pj["name"], []))
    c["vat"] = vat
    return c


def job_detail(docs: list[dict[str, Any]], name: str, date_from: str | None, date_to: str | None, vat: str = "excl",
               unread: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """One job's page: what the turnover workbook says about it (client, contract, quoted margin, valued / paid / due /
    retention from the Retention sheet) and, for the period, its revenue, its costs split materials / labour / other,
    the real margin, the month-by-month figures and every document behind them. None when nothing is known."""
    docs = with_vat(docs, vat)
    job_dir, per_job = _docs_by_job(docs)
    j = next((x for x in job_dir.values() if x["name"] == name), None)
    mine = per_job.get(name, [])
    if not mine and not j:
        return None
    record: dict[str, Any] | None = None
    for d in mine:  # the Retention sheet's row (no year) first, else any job record
        raw = d.get("raw") if isinstance(d.get("raw"), dict) else {}
        if d.get("model") in jobs.SHEET_MODELS and d.get("doc_type") == "other" and (record is None or not raw.get("year")):
            record = {"id": d["id"], "sheet": raw.get("sheet"), "note": raw.get("note"),
                      **{k: raw.get(k) for k in ("valuations_to_date", "paid_to_date", "current_due", "overdue", "retention_due", "contract_value", "contract_total")}}
    single_year = bool(date_from and date_to and date_from[:4] == date_to[:4])
    year_sheet = ((j or {}).get("sheets") or {}).get(int(date_from[:4])) if single_year else None
    sheet = year_sheet or (j or {}).get("sheet") or {}
    out: dict[str, Any] = {"name": name, "client": (j or {}).get("client"),
                           "contract": (sheet.get("contract_total") or sheet.get("contract_value")) if year_sheet else (j or {}).get("contract"),
                           "quoted_margin": sheet.get("budget_margin") if year_sheet and sheet.get("budget_margin") is not None else (j or {}).get("quoted_margin"),
                           "sheet": sheet, "sheet_value": sheet.get("turnover") if year_sheet else None, "record": record, "vat": vat}
    all_time, _, _ = _money(mine, None, None)
    billed, _, _ = _money(mine, None, _billed_until())  # before this month: this month's and later cells on the sheet are projections, the carry-over is still to bill
    out["all_time"] = {"revenue": all_time["revenue"], "expenses": all_time["expenses"], "name_only": all_time["name_only"]}
    out["wih"] = _r(max(out["contract"] - all_time["revenue"], 0.0)) if out["contract"] else None
    out["contract_full"] = (j or {}).get("contract_full") or out["contract"]
    out.update(_budget_cost(out["contract_full"], out.get("quoted_margin"), all_time["expenses"], billed["revenue"]))  # the whole job's contract against everything paid out on it
    totals, months, rows = _money(mine, date_from, date_to)
    out.update(totals)
    _with_margin(out)
    out["months"], out["documents"], out["docs"] = months, rows, sum(1 for r in rows if r["group"] in COST_GROUPS)  # supplier invoices
    out["sales_docs"] = sum(1 for r in rows if r["group"] in ("invoice", "quotes"))
    out["suppliers"] = sorted({r["counterparty"] for r in rows if r["group"] in COST_GROUPS and r["counterparty"]})
    out["by_supplier"] = _by_supplier(rows)
    if date_from:  # the supplier invoices dated before the period: what "paid out to date" holds beyond the period's own
        _, _, all_rows = _money(mine, None, None)
        out["documents_before"] = [r for r in all_rows if r["group"] in COST_GROUPS and r.get("date") and r["date"] < date_from]
    else:
        out["documents_before"] = []
    out["categories"] = _by_category(rows)
    out["overhead_groups"] = _by_overhead_group(rows)
    out["sheet_mismatch"] = out["sheet_value"] is not None and abs(out["sheet_value"] - out["revenue"]) > 1
    by_file: dict[str, dict[str, Any]] = {}  # "Book.xlsx › Turnover and WIH 2026" → its subtotal: how the figure is made up, file by file
    for r in rows:
        if r["group"] == "revenue":
            src = " › ".join(r["name"].split(" › ")[:2])
            f = by_file.setdefault(src, {"file": src, "revenue": 0.0, "rows": 0})
            f["revenue"] += r["net_amount"] or 0
            f["rows"] += 1
    out["revenue_by_file"] = [{**f, "revenue": _r(f["revenue"])} for f in sorted(by_file.values(), key=lambda f: -f["revenue"])]
    if unread:
        extra = unread_rows(unread, job_dir).get(name, [])
        out["documents"] = out["documents"] + extra
        out["unread"] = len(extra)
    return out


def _summary_docs(docs: list[dict[str, Any]], vat: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """The summary's documents (older workbook copies out, a job sheet's doubled invoice columns made to count nothing,
    a multi-site invoice split into its parts) and the job directory, once per document list."""
    old = jobs.superseded(docs)
    docs = with_vat([d for d in docs if d["id"] not in old], vat)  # an older copy of a workbook counts nowhere
    only = invoice_only_ids(_docs_by_job(docs)[1])  # a job sheet's invoice columns on a job the turnover workbook already covers
    docs = [{**d, "treatment": "none"} if d["id"] in only else d for d in docs]
    job_dir = jobs.directory(docs)
    docs = [{**p, "project": p.get("_job") or d.get("project")} for d in docs for p in (_site_parts(d, job_dir) or [d])]  # one invoice over several sites: each job its part
    return docs, job_dir


def compute(docs: list[dict[str, Any]], date_from: str | None, date_to: str | None, today: date | None = None, vat: str = "excl") -> dict[str, Any]:
    docs, job_dir = _memo("summary_docs", docs, (vat, settings.get(jobs.PLACE_KEY, ""), settings.get("unit_jobs", ""), settings.get(jobs.ALIAS_KEY, ""), settings.get("read_from_year", "")), lambda: _summary_docs(docs, vat))
    today = today or date.today()
    today_s = today.isoformat()

    dated = []
    undated = 0
    duplicates = sum(1 for d in docs if d.get("duplicate_of"))
    docs = [d for d in docs if not d.get("duplicate_of")]  # a job-sheet invoice that doubles an invoice document counts once
    for d in docs:
        ed = _eff_date(d)
        if ed is None:
            undated += 1
            continue
        if date_from and ed < date_from:
            continue
        if date_to and ed > date_to:
            continue
        dated.append({**d, "_date": ed, "_undated": not d.get("issue_date")})

    rev_docs = [d for d in dated if d["treatment"] == "revenue"]
    exp_docs = [d for d in dated if d["treatment"] == "expense"]
    pipe_docs = [d for d in dated if d["treatment"] == "pipeline"]
    commit_docs = [d for d in dated if d["treatment"] == "commitment"]
    pay_docs = [d for d in dated if d["treatment"] == "payment"]

    def s(ds, key="net_amount"):
        return _r(sum((d.get(key) or 0.0) * (d.get("sign") or 0) for d in ds))

    revenue = s(rev_docs)
    expenses = s(exp_docs)
    revenue_gross = s(rev_docs, "total")
    expenses_gross = s(exp_docs, "total")
    net_key = "net_excl" if vat == "incl" else "net_amount"
    revenue_net, expenses_net = s(rev_docs, net_key), s(exp_docs, net_key)  # the before-VAT figures whatever the switch says
    vat_out = s(rev_docs, "vat_amount")  # VAT charged on sales
    vat_in = s(exp_docs, "vat_amount")   # VAT paid on purchases

    # Receivables / payables
    receivable_docs = [d for d in rev_docs if d["doc_type"] == "sales_invoice" and d.get("payment_status") in OPEN_STATUSES]
    payable_docs = [d for d in exp_docs if d["doc_type"] in ("supplier_invoice",) and d.get("payment_status") in OPEN_STATUSES]
    receivables = _r(sum(_outstanding(d) for d in receivable_docs))
    payables = _r(sum(_outstanding(d) for d in payable_docs))
    overdue_recv = [d for d in receivable_docs if d.get("due_date") and d["due_date"] < today_s]
    overdue_pay = [d for d in payable_docs if d.get("due_date") and d["due_date"] < today_s]

    # Monthly series
    if dated:
        start = date_from or min(d["_date"] for d in dated)
        end = date_to or max(d["_date"] for d in dated)
    else:
        start = date_from or (today - timedelta(days=365)).isoformat()
        end = date_to or today_s
    months = _month_range(start[:7] + "-01", end[:7] + "-01")
    mrev: dict[str, float] = defaultdict(float)
    mexp: dict[str, float] = defaultdict(float)
    mpipe: dict[str, float] = defaultdict(float)
    for d in rev_docs:
        mrev[d["_date"][:7]] += (d.get("net_amount") or 0) * d["sign"]
    for d in exp_docs:
        mexp[d["_date"][:7]] += (d.get("net_amount") or 0) * d["sign"]
    for d in pipe_docs:
        mpipe[d["_date"][:7]] += (d.get("net_amount") or 0) * d["sign"]
    cumulative = 0.0
    monthly = []
    for m in months:
        r, e = _r(mrev.get(m, 0)), _r(mexp.get(m, 0))
        cumulative += r - e
        monthly.append({"month": m, "revenue": r, "expenses": e, "profit": _r(r - e), "cumulative_profit": _r(cumulative), "pipeline": _r(mpipe.get(m, 0))})

    def group(ds, key, amount_key="net_amount"):
        agg: dict[str, dict[str, Any]] = {}
        for d in ds:
            k = d.get(key) or "(not stated)"
            g = agg.setdefault(k, {"name": k, "amount": 0.0, "count": 0})
            g["amount"] += (d.get(amount_key) or 0) * d["sign"]
            g["count"] += 1
        out = sorted(agg.values(), key=lambda g: -g["amount"])
        for g in out:
            g["amount"] = _r(g["amount"])
        return out

    # Projects: revenue, costs (materials / labour / other) and the real margin per job, next to the quoted one.
    # A cost document that names a known job number is on that job (app/jobs.py), whatever the reader called the site.
    linked = jobs.link(dated, job_dir)
    projects: dict[str, dict[str, Any]] = {}
    for d in rev_docs + exp_docs + pipe_docs:
        k = (linked.get(d["id"]) if not d.get("part") else None) or d.get("project") or jobs.NO_PROJECT  # a part of a multi-site invoice keeps its site's job; the whole document's link is not its
        p = projects.setdefault(k, {"name": k, "revenue": 0.0, "expenses": 0.0, "materials": 0.0, "labour": 0.0, "other_costs": 0.0,
                                    "pipeline": 0.0, "docs": 0})
        amt = (d.get("net_amount") or 0) * d["sign"]
        if d["treatment"] == "revenue":
            p["revenue"] += amt
        elif d["treatment"] == "expense":
            p["expenses"] += amt
            p[jobs.cost_group(d.get("category"))] += amt
        else:
            p["pipeline"] += amt
        p["docs"] += 1
    by_name = {j["name"]: j for j in job_dir.values()}
    all_linked = jobs.link(docs, job_dir)
    turned_over: dict[str, float] = defaultdict(float)  # every year's revenue per job, for work in hand
    for d in docs:
        if d.get("treatment") == "revenue" and not d.get("duplicate_of"):
            turned_over[all_linked.get(d["id"]) or d.get("project") or jobs.NO_PROJECT] += (d.get("net_amount") or 0) * (d.get("sign") or 0)
    project_rows = []
    for p in projects.values():
        for k in ("revenue", "expenses", "materials", "labour", "other_costs", "pipeline"):
            p[k] = _r(p[k])
        p["profit"] = _r(p["revenue"] - p["expenses"])
        p["margin"] = _r(p["profit"] / p["revenue"] * 100) if p["revenue"] else None
        j = by_name.get(p["name"]) or {}
        p["client"], p["contract"], p["quoted_margin"] = j.get("client"), j.get("contract"), j.get("quoted_margin")
        p["variations"] = (j.get("sheet") or {}).get("variations")
        p["wih"] = _r(max(p["contract"] - turned_over.get(p["name"], 0.0), 0.0)) if p["contract"] else None
        project_rows.append(p)
    project_rows.sort(key=lambda p: -(p["revenue"] + p["expenses"]))

    by_type: dict[str, dict[str, Any]] = {}
    for d in dated:
        t = by_type.setdefault(d["doc_type"] or "other", {"doc_type": d["doc_type"] or "other", "count": 0, "total": 0.0})
        t["count"] += 1
        t["total"] += (d.get("total") or 0)
    for t in by_type.values():
        t["total"] = _r(t["total"])

    currencies = sorted({d.get("currency") for d in dated if d.get("currency")} - {settings.get("base_currency"), None})
    low_conf = [d for d in dated if (d.get("confidence") or 1) < 0.6]
    flagged = [d for d in dated if d.get("flags")]
    # Outliers: a reference number or a statement balance read as a total can swamp every figure on the
    # dashboard. Anything far above the period's typical amount is listed so the owner can check it.
    money_docs = [d for d in rev_docs + exp_docs if (d.get("net_amount") or 0) > 0]
    amounts = sorted(abs(d["net_amount"]) for d in money_docs)
    median = amounts[len(amounts) // 2] if amounts else 0.0
    outlier_threshold = max(OUTLIER_FLOOR, median * OUTLIER_FACTOR)
    outliers = sorted((d for d in money_docs if abs(d["net_amount"]) >= outlier_threshold and len(amounts) >= 3), key=lambda d: -abs(d["net_amount"]))

    def brief(d):
        return {
            "id": d["id"], "name": d["name"], "doc_type": d["doc_type"], "counterparty": d.get("counterparty"),
            "document_number": d.get("document_number"), "issue_date": d.get("issue_date"), "due_date": d.get("due_date"),
            "total": d.get("total"), "outstanding": _r(_outstanding(d)), "payment_status": d.get("payment_status"),
            "project": d.get("project"), "web_link": d.get("web_link"), "confidence": d.get("confidence"),
            "flags": d.get("flags") or [],
        }

    return {
        "period": {"from": date_from, "to": date_to, "today": today_s},
        "currency": settings.get("base_currency"),
        "totals": {
            "revenue": revenue, "expenses": expenses, "profit": _r(revenue - expenses),
            "margin_pct": _r((revenue - expenses) / revenue * 100) if revenue else None,
            "revenue_gross": revenue_gross, "expenses_gross": expenses_gross, "revenue_net": revenue_net, "expenses_net": expenses_net, "vat": vat,
            "vat_on_sales": vat_out, "vat_on_purchases": vat_in, "vat_position": _r(vat_out - vat_in),
            "receivables": receivables, "receivables_count": len(receivable_docs),
            "overdue_receivables": _r(sum(_outstanding(d) for d in overdue_recv)), "overdue_receivables_count": len(overdue_recv),
            "payables": payables, "payables_count": len(payable_docs),
            "overdue_payables": _r(sum(_outstanding(d) for d in overdue_pay)), "overdue_payables_count": len(overdue_pay),
            "pipeline": s(pipe_docs), "pipeline_count": len(pipe_docs),
            "commitments": s(commit_docs), "commitments_count": len(commit_docs),
            "payments_recorded": s(pay_docs), "payments_count": len(pay_docs),
            "documents": len(dated), "revenue_docs": len(rev_docs), "expense_docs": len(exp_docs),
            "undated_docs": undated + sum(1 for d in dated if d["_undated"]),
            "duplicates_counted_once": duplicates,
        },
        "monthly": monthly,
        "expenses_by_category": group(exp_docs, "category"),
        "revenue_by_category": group(rev_docs, "category"),
        "top_customers": group(rev_docs, "counterparty")[:12],
        "top_suppliers": group(exp_docs, "counterparty")[:12],
        "projects": project_rows[:50],
        "by_doc_type": sorted(by_type.values(), key=lambda t: -t["count"]),
        "open_receivables": sorted((brief(d) for d in receivable_docs), key=lambda b: (b["due_date"] or "9999", b["issue_date"] or "")),
        "open_payables": sorted((brief(d) for d in payable_docs), key=lambda b: (b["due_date"] or "9999", b["issue_date"] or "")),
        "pipeline_docs": [brief(d) for d in sorted(pipe_docs, key=lambda d: d["_date"], reverse=True)][:50],
        "attention": {
            "other_currencies": currencies,
            "low_confidence": [brief(d) for d in low_conf][:50],
            "flagged": [brief(d) for d in flagged][:100],
            "outliers": [brief(d) for d in outliers][:10],
            "outlier_threshold": _r(outlier_threshold),
        },
    }

