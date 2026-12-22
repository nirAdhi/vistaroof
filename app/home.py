"""The client view: what the business owner reads at a glance (Home, Jobs, a job's page, Overheads, the "needs your
decision" inbox and the search box), in plain words and from the figures the app already has.

Everything here is built from ``analytics.clients`` / ``analytics.job_detail`` (the budget columns, the progress and the
forecast) and the stored documents; nothing new is read. A job's **status** is a traffic light from the gap between
the share of the cost budget spent and the share of the work done (billed to the client against the contract), and
the forecast margin; the thresholds live in the settings (Admin → Dashboard) so they can be tuned:

* green ("On track"): gap no more than ``status_gap_amber`` points and forecast margin at least ``status_margin_amber`` %
* amber ("Watch"): gap above that but no more than ``status_gap_red``, or margin between ``status_margin_red`` and ``status_margin_amber``
* red ("Over budget"): gap above ``status_gap_red``, or margin below ``status_margin_red``, or cost to date above the cost budget
* no cost budget known (the sheet gives no budget margin): "No budget set", grey

A job is **live** when it sits on the latest year's turnover sheet and is not fully billed, or had a supplier invoice in
the last three months. The **inbox** lists the invoices that wait for a decision: those in a client's "not yet on a job"
bucket, those whose job reference fits more than one job ("Job?") and those naming several sites that could not be split
("Split?"), each with the jobs it may belong to. Answering is a hand edit of the document (``PATCH /api/documents``),
which survives every sync.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from . import analytics, db, jobs, overheads, settings

THRESHOLDS = {"status_gap_amber": 5, "status_gap_red": 15, "status_margin_amber": 10, "status_margin_red": 0}
LABELS = {"green": "On track", "amber": "Watch", "red": "Over budget", "none": "No budget set"}
ORDER = {"red": 0, "amber": 1, "green": 2, "none": 3}
# "Where the money went": the cost categories in four plain buckets
BUCKETS = (("Materials", ("materials_roofing", "materials_general")), ("Subcontract labour", ("subcontractor", "labour_wages")),
           ("Plant & hire", ("equipment_hire", "equipment_purchase", "scaffolding_access", "tools")), ("Other", ()))
_CODE = re.compile(r"\b(order\s*(?:no\.?\s*)?\d{1,5}|[A-Z]{2,4}\s?\d{3,4})\b", re.I)  # "ORDER 14", "NRT080": a code the unit → job map can learn


def thresholds() -> dict[str, int]:
    return {k: settings.get_int(k, v) for k, v in THRESHOLDS.items()}


def _r(v: float | None) -> float | None:
    return None if v is None else round(float(v), 2)


def _eur(v: float) -> str:
    return f"€{v:,.0f}"


def status_of(job: dict[str, Any], th: dict[str, int] | None = None) -> dict[str, Any]:
    """The traffic light for one job row (``analytics.clients`` or ``job_detail`` with ``paid_out_to_date``): status,
    label, the two bars (budget spent %, work done %), the gap between them, the forecast margin, the projected overrun
    (cost to date ÷ work done − cost budget, when above zero) and one plain sentence built from the numbers."""
    th = th or thresholds()
    budget = job.get("budget_cost")
    cost = float(job.get("paid_out_to_date") or 0)
    done = job.get("pct_complete")
    margin = job.get("forecast_margin_pct")
    out: dict[str, Any] = {"status": "none", "label": LABELS["none"], "spent_pct": None, "done_pct": _r(done), "gap": None, "margin": _r(margin), "overrun": None, "sentence": ""}
    if not budget:
        out["sentence"] = "No cost budget is set for this job (the sheet gives no budget margin), so spending cannot be judged against one."
        return out
    budget = float(budget)
    spent = cost / budget * 100
    gap = spent - float(done) if done is not None else None
    overrun = cost / float(done) * 100 - budget if done and float(done) > 0 else None
    red = (gap is not None and gap > th["status_gap_red"]) or (margin is not None and float(margin) < th["status_margin_red"]) or cost > budget
    amber = (gap is not None and gap > th["status_gap_amber"]) or (margin is not None and float(margin) < th["status_margin_amber"])
    status = "red" if red else "amber" if amber else "green"
    out.update({"status": status, "label": LABELS[status], "spent_pct": _r(spent), "gap": _r(gap), "overrun": _r(overrun) if overrun and overrun > 0 else None})
    if done is None:
        out["sentence"] = f"Nothing has been billed to the client yet, so progress cannot be measured. Spending stands at {round(spent)}% of the cost budget."
    elif cost > budget:
        out["sentence"] = f"Costs have passed the cost budget by {_eur(cost - budget)}, with {round(float(done))}% of the work billed."
    elif gap is not None and gap > th["status_gap_amber"]:
        out["sentence"] = f"Spending is {round(gap)} points ahead of the work done." + (f" At this rate the job finishes about {_eur(overrun)} over its cost budget." if out["overrun"] else "")
    elif gap is not None and gap < -th["status_gap_amber"]:
        out["sentence"] = f"Spending is {round(-gap)} points behind the work done: the costs may not all be in yet."
    else:
        out["sentence"] = "Spending is in line with progress."
    if margin is not None and float(margin) < th["status_margin_amber"] and status != "green":
        out["sentence"] += f" The forecast margin is {round(float(margin))}%."
    return out


def code_of(job: dict[str, Any]) -> str | None:
    """The C-number the owner knows the job by ("C270"), from the sheet's job number or the job's key."""
    no = str(job.get("job_no") or "").strip()
    if no:
        return no if no[:1].upper() == "C" else f"C{no}"
    key = jobs.ref_from(job.get("name") or "")
    return f"C{key}" if key else None


def _short_name(name: str) -> str:
    return name.split(" (job ")[0]


def is_live(job: dict[str, Any], latest_year: int, since_month: str) -> bool:
    """On the latest year's sheet and not fully billed, or a supplier invoice in the last three months."""
    on_latest = bool(latest_year) and job.get("sheet_year") == latest_year
    unbilled = job.get("wih") is None or float(job["wih"]) > 0
    recent = any(m["month"] >= since_month and (m.get("costs") or 0) > 0 for m in job.get("months") or [])
    return (on_latest and unbilled) or recent


def job_card(pj: dict[str, Any], client: str | None, th: dict[str, int]) -> dict[str, Any]:
    s = status_of(pj, th)
    return {"name": _short_name(pj["name"]), "full_name": pj["name"], "ref": jobs.ref_from(pj["name"]), "code": code_of(pj),
            "client": None if client == jobs.NO_CLIENT else client, "contract": pj.get("contract_full"), "cost": _r(pj.get("paid_out_to_date") or 0),
            "budget": pj.get("budget_cost"), "billed": pj.get("billed_to_client"), "wih": pj.get("wih"), "sheet_year": pj.get("sheet_year"),
            "invoices": pj.get("docs_to_date", 0), "unread": pj.get("unread_count", 0), **s}


def home(docs: list[dict[str, Any]], unread: list[dict[str, Any]] | None, date_from: str | None, date_to: str | None,
         user_name: str | None = None, today: date | None = None) -> dict[str, Any]:
    """The Home page: the four tiles, the live jobs (red → amber → green, then by cost), the inbox preview and the
    overheads of the period by group. The period applies to the overheads and the invoice lists; the jobs' figures
    are to date, as a status must be."""
    today = today or date.today()
    th = thresholds()
    all_rows = analytics.clients(docs, None, None, unread=unread)
    latest_year = max((pj.get("sheet_year") or 0 for c in all_rows for pj in c["jobs"]), default=0)
    since = (today - timedelta(days=90)).isoformat()[:7]
    live, finished = [], []
    for c in all_rows:
        for pj in c["jobs"]:
            if pj["name"] == jobs.NO_PROJECT:
                continue
            (live if is_live(pj, latest_year, since) else finished).append(job_card(pj, c["name"], th))
    live.sort(key=lambda j: (ORDER[j["status"]], -(j["cost"] or 0)))
    finished.sort(key=lambda j: (-(j["sheet_year"] or 0), -(j["cost"] or 0)))
    month_from = today.replace(day=1).isoformat()
    month_rows = analytics.clients(docs, month_from, today.isoformat())
    spent = sum(c["expenses"] for c in month_rows)
    spent_over = sum(g["expenses"] for c in month_rows for pj in c["jobs"] for g in pj.get("overhead_groups") or [])
    period_rows = analytics.clients(docs, date_from, date_to)
    groups: dict[str, dict[str, Any]] = {}
    for c in period_rows:
        for pj in c["jobs"]:
            for g in pj.get("overhead_groups") or []:
                row = groups.setdefault(g["group"], {"group": g["group"], "docs": 0, "expenses": 0.0})
                row["docs"] += g["docs"]; row["expenses"] += g["expenses"]
    order = {g: i for i, g in enumerate(overheads.GROUPS)}
    over_rows = [{**g, "expenses": _r(g["expenses"])} for g in sorted(groups.values(), key=lambda g: order.get(g["group"], 99))]
    items = inbox(docs)
    first = (user_name or "").strip().split(" ")[0] if user_name else None
    return {
        "first_name": first or None, "today": today.isoformat(), "period": {"from": date_from, "to": date_to}, "thresholds": th,
        "tiles": {
            "work_in_hand": _r(sum(j["wih"] or 0 for j in live)), "live_jobs": len(live),
            "spent_month": _r(spent), "spent_month_jobs": _r(spent - spent_over), "spent_month_overheads": _r(spent_over), "month_from": month_from,
            "at_risk": sum(1 for j in live if j["status"] == "red"), "watch": sum(1 for j in live if j["status"] == "amber"),
            "decisions": len(items),
        },
        "jobs": live, "finished": finished,
        "all_jobs": sorted(({"full_name": j["full_name"], "name": j["name"], "code": j["code"], "client": j["client"]} for j in live + finished), key=lambda j: j["name"].lower()),
        "inbox": items[:3], "inbox_count": len(items),
        "overheads": {"total": _r(sum(g["expenses"] for g in over_rows)), "docs": sum(g["docs"] for g in over_rows), "groups": over_rows},
    }


def _what(d: dict[str, Any]) -> str:
    """"What it was for" in a few words: the reader's summary cut at its first sentence, else the category."""
    s = (d.get("summary") or "").strip()
    if s:
        s = re.split(r"(?<=[.;])\s", s, 1)[0]
        s = re.sub(r"^(?:invoice|tax invoice|credit note|receipt)\s+(?:from|by)\s+[^,:]+?(?:\s+for|[,:])\s*", "", s, flags=re.I)  # "Invoice from X for …" → "…"
        return s[:110].rstrip(" .,") + ("…" if len(s) > 110 else "")
    return (d.get("category") or "").replace("_", " ") or "—"


def job_page(docs: list[dict[str, Any]], ref: str, unread: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """One job's page: the four figures, the two bars and the sentence, where the money went (four buckets), the
    suppliers and the invoices (newest first). ``ref`` is the C-number ("C270", "270") or the job's full name."""
    job_dir = jobs.directory(docs)
    key = jobs.ref_from(ref) if ref else None
    j = job_dir.get(key) if key else None
    if j is None:
        j = next((x for x in job_dir.values() if x["name"] == ref or _short_name(x["name"]).lower() == ref.lower()), None)
    if j is None:
        return None
    detail = analytics.job_detail(docs, j["name"], None, None, unread=unread)
    if detail is None:
        return None
    row = {**detail, "paid_out_to_date": detail["all_time"]["expenses"], "job_no": j.get("job_no"), "name": j["name"]}
    s = status_of(row)
    by_id = {d["id"]: d for d in docs}
    cost_rows = [r for r in detail["documents"] if r.get("group") in analytics.COST_GROUPS]
    buckets = {label: 0.0 for label, _ in BUCKETS}
    for r in cost_rows:
        label = next((lab for lab, cats in BUCKETS if r.get("category") in cats), "Other")
        buckets[label] += r.get("net_amount") or 0
    total = sum(buckets.values()) or 0
    invoices = [{"id": r["id"], "date": r.get("date"), "supplier": r.get("counterparty") or "(supplier not read)", "what": _what(by_id.get(r["id"], {})),
                 "amount": r.get("net_amount"), "web_link": r.get("web_link"), "number": r.get("document_number")}
                for r in sorted(cost_rows, key=lambda r: (r.get("date") or "", r["id"]), reverse=True)]
    return {
        "name": _short_name(j["name"]), "full_name": j["name"], "ref": key or jobs.ref_from(j["name"]), "code": code_of({"job_no": j.get("job_no"), "name": j["name"]}),
        "client": jobs.canon_client(j.get("client")), "contract": detail.get("contract_full"), "cost": _r(detail["all_time"]["expenses"]),
        "budget": detail.get("budget_cost"), "billed": detail.get("billed_to_client"), "wih": detail.get("wih"), "quoted_margin": detail.get("quoted_margin"),
        **s, "unread": detail.get("unread", 0),
        "where": [{"label": lab, "amount": _r(v), "share": _r(v / total * 100) if total else 0} for lab, v in buckets.items()],
        "suppliers": [{"supplier": x["supplier"], "invoices": x["docs"], "amount": x["expenses"]} for x in detail.get("by_supplier") or []],
        "invoices": invoices, "invoice_count": len(invoices),
    }


def _candidates(d: dict[str, Any], job_dir: dict[str, dict[str, Any]], pool: dict[str, dict[str, Any]]) -> list[str]:
    """The jobs the document's own words name (site names in its file name, folder, the reader's site, the references
    found in its text, its summary), among ``pool``: job names in the order found, no repeats."""
    out: list[str] = []
    for t in (d.get("project_read"), d.get("name"), d.get("folder"), d.get("text_refs"), d.get("summary")):
        if not t:
            continue
        for k in jobs.site_hits(t, pool):
            if pool[k]["name"] not in out:
                out.append(pool[k]["name"])
        for m in jobs.JOB_REF.finditer(t):  # "C270" written out
            k = jobs.ref_from(m.group(0))
            if k and k in pool and pool[k]["name"] not in out:
                out.append(pool[k]["name"])
    return out


def inbox(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The invoices waiting for a decision, each with one plain question and the jobs it may belong to (the ones its
    words name first, then the supplier's usual jobs with this client, then the client's live jobs; four at most)."""
    job_dir = jobs.directory(docs)
    names = {j["name"] for j in job_dir.values()}
    latest_year = max((int(y) for j in job_dir.values() for y in (j.get("sheets") or {})), default=0)
    by_client: dict[str | None, dict[str, dict[str, Any]]] = defaultdict(dict)
    for k, j in job_dir.items():
        by_client[jobs.canon_client(j.get("client"))][k] = j
    placed: dict[tuple[str, str | None], dict[str, int]] = defaultdict(lambda: defaultdict(int))  # (supplier, client) → {job: invoices}
    for d in docs:
        if d.get("treatment") == "expense" and d.get("project") in names and d.get("counterparty"):
            cj = next((j for j in job_dir.values() if j["name"] == d["project"]), None)
            placed[(jobs.canon_supplier(d["counterparty"]), jobs.canon_client((cj or {}).get("client")))][d["project"]] += 1
    items: list[dict[str, Any]] = []
    for d in docs:
        if d.get("model") in jobs.SHEET_MODELS or d.get("treatment") != "expense" or d.get("duplicate_of") or d.get("category") == "overhead":
            continue
        flags = d.get("flags") or []
        linked = d.get("project") in names
        client = jobs.canon_client(d.get("client")) if d.get("client") else None
        kind = None
        if client and not linked:
            kind = "bucket"
        elif "job_ambiguous" in flags and not d.get("overridden"):
            kind = "ambiguous"
        elif d.get("split_note") and str(d["split_note"]).startswith("the parts (") and not d.get("site_split") and not d.get("overridden"):
            kind = "split"
        if kind is None:
            continue
        supplier = d.get("counterparty") or "A supplier"
        amount = d.get("net_amount")
        when = d.get("issue_date") or (d.get("modified_at") or "")[:10] or None
        pool = by_client.get(client, {}) if kind == "bucket" and client else job_dir
        named = _candidates(d, job_dir, pool)
        usual = sorted(placed.get((jobs.canon_supplier(supplier), client), {}).items(), key=lambda kv: -kv[1]) if kind == "bucket" else []
        options = list(named)
        for job, _n in usual:
            if job not in options:
                options.append(job)
        if kind == "bucket":
            for j in sorted(pool.values(), key=lambda j: (-(max((int(y) for y in (j.get("sheets") or {})), default=0)), j["name"])):
                if j["name"] not in options and (latest_year == 0 or latest_year in {int(y) for y in (j.get("sheets") or {})}):
                    options.append(j["name"])
        if kind == "split" and d.get("project") in names and d["project"] not in options:
            options.append(d["project"])
        options = options[:4]
        refs = d.get("text_refs") or ""
        if kind == "bucket":
            question = f"Which of {client}'s jobs is this for?" + (f" The invoice mentions \u201c{refs}\u201d." if refs else "")
        elif kind == "ambiguous":
            question = "Its job reference fits more than one job. Which is it?" + (f" The invoice mentions \u201c{refs}\u201d." if refs else "")
        else:
            sites = ", ".join(_short_name(n) for n in named[:3]) or "several sites"
            question = f"It names {sites}, but the amounts could not be split by job. Which job should carry the whole invoice?"
        code = None
        if kind == "bucket":
            m = _CODE.search(" ".join(t for t in (d.get("name"), d.get("summary"), refs, d.get("project_read")) if t))
            code = m.group(1).upper() if m else None
        items.append({"id": d["id"], "kind": kind, "supplier": supplier, "amount": amount, "date": when, "client": client,
                      "question": question, "what": _what(d), "options": [{"job": n, "name": _short_name(n), "code": code_of(next((j for j in job_dir.values() if j["name"] == n), {"name": n}))} for n in options],
                      "suggested": options[0] if named else None, "reusable_code": code, "web_link": d.get("web_link"),
                      "previous": {"project": d.get("project"), "client": d.get("client"), "category": d.get("category")}})
    order = {"bucket": 0, "ambiguous": 1, "split": 2}
    items.sort(key=lambda i: (order[i["kind"]], -(i["amount"] or 0)))
    return items


def search(docs: list[dict[str, Any]], q: str) -> dict[str, Any]:
    """Jobs, suppliers and invoices matching the words typed: the job's name, C-number or client; the supplier's name;
    the invoice's supplier, number or summary."""
    ql = q.strip().lower()
    if not ql:
        return {"jobs": [], "suppliers": [], "invoices": []}
    job_dir = jobs.directory(docs)
    jl = []
    for j in job_dir.values():
        code = code_of({"job_no": j.get("job_no"), "name": j["name"]}) or ""
        hay = " ".join(x for x in (j["name"], code, j.get("client")) if x).lower()
        if ql in hay or ql.replace(" ", "") in hay.replace(" ", ""):
            jl.append({"name": _short_name(j["name"]), "full_name": j["name"], "ref": jobs.ref_from(j["name"]), "code": code or None, "client": jobs.canon_client(j.get("client"))})
    jl.sort(key=lambda j: j["name"].lower())
    sup: dict[str, dict[str, Any]] = {}
    for d in docs:
        if d.get("treatment") == "expense" and d.get("counterparty") and ql in d["counterparty"].lower() and d.get("model") not in jobs.SHEET_MODELS and not d.get("duplicate_of"):
            s = sup.setdefault(jobs.canon_supplier(d["counterparty"]), {"name": d["counterparty"], "invoices": 0, "amount": 0.0})
            s["invoices"] += 1; s["amount"] += (d.get("net_amount") or 0) * (d.get("sign") or 1)
    suppliers = sorted(({**s, "amount": _r(s["amount"])} for s in sup.values()), key=lambda s: -s["amount"])[:10]
    rows = db.list_documents({"q": q.strip(), "treatment": "expense", "limit": 20})
    invoices = [{"id": r["id"], "date": r.get("issue_date") or (r.get("modified_at") or "")[:10], "supplier": r.get("counterparty") or "(supplier not read)",
                 "number": r.get("document_number"), "amount": r.get("net_amount"), "job": _short_name(r["project"]) if r.get("project") else None,
                 "job_ref": jobs.ref_from(r["project"]) if r.get("project") else None, "what": _what(r)} for r in rows if r.get("status") == "done"]
    return {"jobs": jl[:12], "suppliers": suppliers, "invoices": invoices}
