"""The client view: what the business owner reads at a glance (Home, Jobs, a job's page, Overheads, the "needs your
decision" inbox and the search box), in plain words and from the figures the app already has.

Everything here is built from ``analytics.clients`` / ``analytics.job_detail`` (the budget columns, the progress and the
forecast) and the stored documents; nothing new is read. A job's **status** is a traffic light from the gap between
the share of the cost budget spent and the share of the work done (billed to the client against the contract), and
the forecast margin; the thresholds live in the settings (Admin → Dashboard) so they can be tuned:

* green ("On track"): gap no more than ``status_gap_amber`` points and forecast margin at least ``status_margin_amber`` %
* amber ("Watch"): gap above that but no more than ``status_gap_red``, or margin between ``status_margin_red`` and ``status_margin_amber``
* red ("Over budget"): gap above ``status_gap_red``, or margin below ``status_margin_red``, or cost to date above the cost budget
* no cost budget known (the sheet gives no quoted margin): "No budget set", grey
* "Costs incomplete" (the ledger's ``costs_look_incomplete``: far more billed than spent, over 30 points) in place of
  "On track": the supplier invoices are probably missing or not matched, so the job cannot be called on track
* "Not started": nothing billed to the client and no supplier invoice yet

A job is **live** when it sits on the latest year's turnover sheet with billing still to come (what has been billed,
the sheet's months before this one, is short of the contract; the cells from this month on are projections), or had a
supplier invoice in the last three months. A job that has not started billing is therefore live, never "finished". The **inbox** lists the invoices that wait for a decision: those in a client's "not yet on a job"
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

THRESHOLDS = {"status_gap_amber": 5, "status_gap_red": 15, "status_margin_amber": 10, "status_margin_red": 0, "status_name_only": 10,
              "finished_short_eur": 100}  # short of the contract by less than this: billed out ("Finished", off the check list)
LABELS = {"green": "On track", "amber": "Watch", "red": "Over budget", "incomplete": "Costs incomplete", "check": "Check costs", "not_started": "Not started", "none": "No budget set"}
ORDER = {"red": 0, "amber": 1, "incomplete": 2, "check": 3, "green": 4, "not_started": 5, "none": 6}
CHECK_SENTENCE = "Some invoices may belong to another job."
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


def status_of(job: dict[str, Any], th: dict[str, int] | None = None, before: bool = False) -> dict[str, Any]:
    """The traffic light for one job row (``analytics.clients`` or ``job_detail`` with ``paid_out_to_date``): status,
    label, the two bars (budget spent %, work done %), the gap between them, the forecast margin, the projected overrun
    (cost to date ÷ work done − cost budget, when above zero) and one plain sentence built from the numbers."""
    th = th or thresholds()
    budget = job.get("budget_cost")
    cost = float(job.get("paid_out_to_date") or 0)
    done = job.get("pct_complete")
    margin = job.get("forecast_margin_pct")
    billed = float(job.get("billed_to_client") or 0)
    name_only = float(job.get("name_only_cost") or 0)
    share = _r(name_only / cost * 100) if cost > 0 and name_only > 0 else 0.0
    out: dict[str, Any] = {"status": "none", "label": LABELS["none"], "spent_pct": None, "done_pct": _r(done), "gap": None, "margin": _r(margin), "overrun": None, "sentence": "",
                           "name_only_share": share}
    if cost == 0 and billed == 0 and not done and not before:  # nothing billed, nothing spent: the job has not started
        out.update({"status": "not_started", "label": LABELS["not_started"], "spent_pct": 0.0 if budget else None,
                    "sentence": "Nothing has been billed to the client and no supplier invoice has come in yet."})
        return out
    if share > th.get("status_name_only", THRESHOLDS["status_name_only"]) and not before:  # too much of the cost rests on a site's name alone: no verdict until a person has looked
        out.update({"status": "check", "label": LABELS["check"], "spent_pct": _r(cost / float(budget) * 100) if budget else None,
                    "gap": _r(cost / float(budget) * 100 - float(done)) if budget and done is not None else None, "margin": None, "sentence": CHECK_SENTENCE})
        return out
    if not budget:
        out["sentence"] = "No cost budget is set for this job (the sheet gives no quoted margin), so spending cannot be judged against one."
        return out
    budget = float(budget)
    spent = cost / budget * 100
    gap = spent - float(done) if done is not None else None
    if job.get("costs_look_incomplete") and not before:  # the ledger's rule: far more billed than spent, so "on track" would mislead
        out.update({"status": "incomplete", "label": LABELS["incomplete"], "spent_pct": _r(spent), "gap": _r(gap),
                    "sentence": f"{round(float(done))}% of the work is billed to the client but only {round(spent)}% of the cost budget is spent: "
                                "supplier invoices are probably missing or not yet matched to this job, so it cannot be called on track."})
        return out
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


def is_live(job: dict[str, Any], latest_year: int, since_month: str, before: bool = False) -> bool:
    """Live, so on Home and in the work in hand: on the latest year's sheet with what has been billed to the client
    (the sheet's months before this one, by more than one euro) short of the contract, or a supplier invoice in the
    last three months (a credit note is not one). The sheet's cells from this month on are projections and never
    count as billing: a job with nothing billed yet is live however full its projections, and a job absent from the
    latest sheet with no recent invoice is finished however short of the contract its billing stopped. ``before=True``
    is the rule up to 2026-12-23 (live when the sheet's cells, projections included, were short of the contract, or any
    cost row in the last three months), kept for the before/after report only."""
    on_latest = bool(latest_year) and job.get("sheet_year") == latest_year
    if before:
        wih = job.get("wih")
        recent = any(m["month"] >= since_month and (m.get("costs") or 0) > 0 for m in job.get("months") or [])
        return (on_latest and (wih is None or float(wih) > 0)) or recent
    contract = job.get("contract_full") or job.get("contract")
    unbilled = not contract or float(job.get("billed_to_client") or 0) < float(contract) - 1.0
    recent = (job.get("last_invoice_month") or "") >= since_month
    return (on_latest and unbilled) or recent


STATE_KEY = "job_states"  # settings: JSON {job key: "live" | "finished"}: a state set by hand, which always wins over the rule
STATES = ("automatic", "live", "finished")


def job_states() -> dict[str, str]:
    """The states set by hand: {job key: "live" | "finished"}. A job absent is automatic: the rule decides. Stored in
    the settings, not on a document, so every sync keeps them."""
    import json
    try:
        data = json.loads(settings.get(STATE_KEY, "") or "{}")
    except ValueError:
        data = {}
    return {k: v for k, v in data.items() if isinstance(k, str) and v in ("live", "finished")} if isinstance(data, dict) else {}


def set_job_state(ref: str, state: str) -> dict[str, str]:
    """Set a job's state by hand ("live", "finished") or back to "automatic", keyed as the directory keys jobs (the
    C-number when the job has one, else its name)."""
    import json
    if state not in STATES:
        raise ValueError("state must be automatic, live or finished")
    key = jobs.ref_from(ref) or ref.strip()
    if not key:
        raise ValueError("which job?")
    states = job_states()
    if state == "automatic":
        states.pop(key, None)
    else:
        states[key] = state
    settings.set_many({STATE_KEY: json.dumps(states)})
    return states


def job_key(pj: dict[str, Any]) -> str:
    return jobs.ref_from(pj["name"]) or pj["name"]


def live_now(pj: dict[str, Any], latest_year: int, since_month: str, states: dict[str, str]) -> bool:
    """Live or finished: the state set by hand when there is one, else the rule (``is_live``)."""
    hand = states.get(job_key(pj))
    return hand == "live" if hand else is_live(pj, latest_year, since_month)


def _billing(pj: dict[str, Any], short_eur: float) -> dict[str, Any]:
    """Whether the contract is billed out (short by less than the setting, €100 unless changed) and what is not billed."""
    contract = pj.get("contract_full") or pj.get("contract")
    billed = float(pj.get("billed_to_client") or 0)
    if not contract:
        return {"fully_billed": False, "unbilled": None}
    return {"fully_billed": billed > float(contract) - float(short_eur), "unbilled": _r(max(float(contract) - billed, 0.0))}


def job_card(pj: dict[str, Any], client: str | None, th: dict[str, int], live: bool = True, state: str | None = None) -> dict[str, Any]:
    s = status_of(pj, th)
    b = _billing(pj, th.get("finished_short_eur", THRESHOLDS["finished_short_eur"]))
    # a finished job reads "Finished" when set by hand or billed out, "Finished?" when the rule finished it with money still to bill
    finished_label = None if live else ("Finished" if state == "finished" or b["fully_billed"] else "Finished?")
    shown_as = finished_label or ("Costs being checked" if s["status"] in ("incomplete", "check") else s["label"])  # the pill on Home, the client page, the job page and the report
    return {"name": _short_name(pj["name"]), "full_name": pj["name"], "ref": jobs.ref_from(pj["name"]), "code": code_of(pj),
            "client": None if client == jobs.NO_CLIENT else client, "contract": pj.get("contract_full"), "cost": _r(pj.get("paid_out_to_date") or 0),
            "budget": pj.get("budget_cost"), "billed": pj.get("billed_to_client"), "wih": _wih(pj), "sheet_year": pj.get("sheet_year"),
            "quoted_margin": pj.get("quoted_margin"), "last_month": _last_month(pj), "name_only_cost": _r(pj.get("name_only_cost") or 0),
            "invoices": pj.get("docs_to_date", 0), "unread": pj.get("unread_count", 0), "last_invoice": pj.get("last_invoice_date"),
            "live": live, "state": state or "automatic", "finished_label": finished_label, "shown_as": shown_as, **b, **s}


def check_finished(live: list[dict[str, Any]], finished: list[dict[str, Any]]) -> dict[str, Any]:
    """"Check if finished", two lists. "Finished, but not fully billed": the jobs the rule finished short of the
    contract by the setting or more, the largest unbilled amount first, with the total. "Fully billed, but still live":
    the jobs billed out that are live only for a supplier invoice in the last three months, the newest invoice first,
    with its date. A state set by hand is the person's answer, so that job is in neither."""
    keys = ("name", "full_name", "ref", "code", "client", "live", "status", "label", "finished_label", "shown_as", "contract", "billed", "unbilled", "last_invoice")
    not_billed = sorted(({**{k: j.get(k) for k in keys}, "why": "Not fully billed"} for j in finished if j["state"] == "automatic" and not j["fully_billed"] and j.get("unbilled")),
                        key=lambda r: -(r["unbilled"] or 0))
    still_live = sorted(({**{k: j.get(k) for k in keys}, "why": "Recent supplier invoice"} for j in live if j["state"] == "automatic" and j["fully_billed"]),
                        key=lambda r: r["last_invoice"] or "", reverse=True)
    return {"not_billed": not_billed, "unbilled_total": _r(sum(r["unbilled"] or 0 for r in not_billed)), "still_live": still_live, "count": len(not_billed) + len(still_live)}


def _wih(pj: dict[str, Any]) -> float | None:
    """Work in hand for the tile: the contract less what has been billed to the client (the sheet's months before this
    one). The ledger's own ``wih`` counts this month's and later cells too, which are projections."""
    contract = pj.get("contract_full") or pj.get("contract")
    if not contract:
        return pj.get("wih")
    return _r(max(float(contract) - float(pj.get("billed_to_client") or 0), 0.0))


def _last_month(pj: dict[str, Any]) -> str | None:
    """The last month the job had a cost or a turnover figure, else its sheet's December: when it was last alive."""
    months = [m["month"] for m in pj.get("months") or [] if (m.get("costs") or 0) or (m.get("revenue") or 0)]
    if pj.get("sheet_year"):
        months.append(f"{pj['sheet_year']}-12")
    return max(months) if months else None


def _cards(docs: list[dict[str, Any]], unread: list[dict[str, Any]] | None, today: date, th: dict[str, int]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(live, finished) job cards: live ones red → amber → green then by cost, finished ones newest sheet first."""
    all_rows = analytics.clients(docs, None, None, unread=unread)
    latest_year = max((pj.get("sheet_year") or 0 for c in all_rows for pj in c["jobs"]), default=0)
    since = (today - timedelta(days=90)).isoformat()[:7]
    states = job_states()  # set by hand: always wins
    live, finished = [], []
    for c in all_rows:
        for pj in c["jobs"]:
            if pj["name"] == jobs.NO_PROJECT:
                continue
            on = live_now(pj, latest_year, since, states)
            (live if on else finished).append(job_card(pj, c["name"], th, live=on, state=states.get(job_key(pj))))
    live.sort(key=lambda j: (ORDER[j["status"]], -(j["cost"] or 0)))
    finished.sort(key=lambda j: (-(j["sheet_year"] or 0), -(j["cost"] or 0)))
    return live, finished


def check_costs_changes(docs: list[dict[str, Any]], unread: list[dict[str, Any]] | None, today: date | None = None) -> list[dict[str, Any]]:
    """Every live job that reads "Check costs" now, with the label it read before the rule (the same figures without
    the name-only share), the cost, the part of it on the job by a site's name alone and that share."""
    today = today or date.today()
    th = thresholds()
    all_rows = analytics.clients(docs, None, None, unread=unread)
    latest_year = max((pj.get("sheet_year") or 0 for c in all_rows for pj in c["jobs"]), default=0)
    since = (today - timedelta(days=90)).isoformat()[:7]
    out = []
    for c in all_rows:
        for pj in c["jobs"]:
            if pj["name"] == jobs.NO_PROJECT:
                continue
            now = status_of(pj, th)
            if now["status"] != "check":
                continue
            was = status_of({**pj, "name_only_cost": 0}, th)
            out.append({"job": pj["name"], "code": code_of(pj), "client": None if c["name"] == jobs.NO_CLIENT else c["name"], "live": is_live(pj, latest_year, since),
                        "cost": _r(pj.get("paid_out_to_date") or 0), "name_only_cost": _r(pj.get("name_only_cost") or 0), "name_only_share": now["name_only_share"],
                        "before": was["label"], "after": now["label"]})
    out.sort(key=lambda r: (not r["live"], r["client"] or "", r["job"]))
    return out


def live_rule_changes(docs: list[dict[str, Any]], unread: list[dict[str, Any]] | None, today: date | None = None) -> list[dict[str, Any]]:
    """Every job whose live/finished state or status label differs between the rules up to 2026-12-23 (live when the
    sheet's cells are short of the contract or an invoice came in the last three months; statuses On track, Watch,
    Over budget, No budget set) and the rules now (``is_live`` and ``status_of``), with the figures the rules read."""
    today = today or date.today()
    th = thresholds()
    all_rows = analytics.clients(docs, None, None, unread=unread)
    latest_year = max((pj.get("sheet_year") or 0 for c in all_rows for pj in c["jobs"]), default=0)
    since = (today - timedelta(days=90)).isoformat()[:7]
    out = []
    for c in all_rows:
        for pj in c["jobs"]:
            if pj["name"] == jobs.NO_PROJECT:
                continue
            was = {"live": is_live(pj, latest_year, since, before=True), "status": status_of(pj, th, before=True)["label"]}
            now = {"live": is_live(pj, latest_year, since), "status": status_of(pj, th)["label"]}
            if was == now:
                continue
            out.append({"job": pj["name"], "code": code_of(pj), "client": None if c["name"] == jobs.NO_CLIENT else c["name"], "sheet_year": pj.get("sheet_year"),
                        "contract": pj.get("contract_full") or pj.get("contract"), "billed": pj.get("billed_to_client"), "sheet_cells_short_of_contract": pj.get("wih"),
                        "cost": _r(pj.get("paid_out_to_date") or 0), "invoices": pj.get("docs_to_date", 0), "last_invoice_month": pj.get("last_invoice_month"),
                        "before": {"live": was["live"], "status": was["status"]}, "after": {"live": now["live"], "status": now["status"]}})
    out.sort(key=lambda r: (r["client"] or "", r["job"]))
    return out


def picker_jobs(live: list[dict[str, Any]], finished: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """The jobs the "Other job…" picker offers: the live ones first, then the finished ones alive within the last
    twelve months; the page puts the item's client's jobs ahead of the rest."""
    cutoff = (today - timedelta(days=365)).isoformat()[:7]
    keep = live + [j for j in finished if (j.get("last_month") or "") >= cutoff]
    return [{"full_name": j["full_name"], "name": j["name"], "code": j["code"], "client": j["client"], "live": j in live} for j in keep]


def home(docs: list[dict[str, Any]], unread: list[dict[str, Any]] | None, date_from: str | None, date_to: str | None,
         user_name: str | None = None, today: date | None = None) -> dict[str, Any]:
    """The Home page: the four tiles, the live jobs (red → amber → green, then by cost), the inbox preview and the
    overheads of the period by group. The period applies to the costs ("Spent", "Costs not on a job", the inbox, the
    overheads and the invoice lists); the jobs' figures ("Left to bill", "Jobs at risk", the status counts, the
    biggest amounts left to bill, the clients) are to date, as a status must be, whatever the period."""
    today = today or date.today()
    th = thresholds()
    live, finished = _cards(docs, unread, today, th)
    spent = invoices(docs, date_from, date_to, everything=True)  # the same query the tile's list runs: everything spent in the period, one figure, one list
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
    first = (user_name or "").strip().split(" ")[0] if user_name else None  # the owner's first name from Admin → Company, never a login name
    not_on_job = not_on_job_counts(docs, date_from, date_to)  # the period's costs on no job: the tile's figures are its lists'
    this_year = not_on_job_counts(docs, f"{today.year}-01-01", f"{today.year}-12-31")  # the menu badge: this year's invoices on no job, the same rows as Home's "Costs with no job yet" tile, whatever period a browser has saved
    recent = [i for i in items if in_period(i.get("date"), date_from, date_to)]
    part_billed = [j for j in live if (j.get("billed") or 0) > 0]
    not_started = [j for j in live if not (j.get("billed") or 0)]
    by_status = {s: sum(1 for j in live if j["status"] == s) for s in ORDER}  # every live job under one label: the counts add up to the live total
    return {
        "first_name": first or None, "today": today.isoformat(), "period": {"from": date_from, "to": date_to}, "thresholds": th,
        "start_year": settings.get_int("read_from_year", 0) or None,  # the costs begin at this year (Admin → Settings): "All time" is all time from it
        "tiles": {
            "work_in_hand": _r(sum(j["wih"] or 0 for j in live)), "live_jobs": len(live),
            "left_to_bill": {"total": _r(sum(j["wih"] or 0 for j in live)), "part_billed": _r(sum(j["wih"] or 0 for j in part_billed)), "part_billed_jobs": len(part_billed),
                             "not_started": _r(sum(j["wih"] or 0 for j in not_started)), "not_started_jobs": len(not_started)},
            "spent": spent["total"], "spent_jobs": spent["jobs"], "spent_overheads": spent["overheads"], "spent_not_on_job": spent["not_on_job"],  # the three parts add up to the tile: everything spent in the period
            "at_risk": by_status["red"], "watch": by_status["amber"],
            "check": by_status["check"],  # a confirmed problem is never one resting on a name alone
            "by_status": by_status, "labels": LABELS,
            "not_on_job": not_on_job,
            "decisions": not_on_job["count"] + not_on_job["bucket_count"],
        },
        "jobs": live, "finished": finished,
        "check_finished": check_finished(live, finished),  # two lists: finished but not fully billed (largest first, with the total), billed out but still live
        "top_left_to_bill": sorted([j for j in live if (j.get("wih") or 0) > 0], key=lambda j: -(j["wih"] or 0))[:5],
        "clients": client_rows(live),
        "all_jobs": picker_jobs(live, finished, today),
        "inbox": recent[:3], "inbox_count": not_on_job["count"] + not_on_job["bucket_count"],  # the period's invoices on no job (the inbox page's heading)
        "badge_count": this_year["count"] + this_year["bucket_count"],  # the menu badge: this year's, equal to months(today.year)["not_on_job_count"]
        "overheads": {"total": _r(sum(g["expenses"] for g in over_rows)), "docs": sum(g["docs"] for g in over_rows), "groups": over_rows},
        "last_sync": db.last_sync_at(),
        "billing_note": f"Billing counted up to the end of {(today.replace(day=1) - timedelta(days=1)).strftime('%B %Y')}.",
    }


def in_period(when: str | None, date_from: str | None, date_to: str | None) -> bool:
    """Whether a date falls within the period (an undated item counts as within it, as the ledger's lists do)."""
    if not when:
        return True
    return (not date_from or when >= date_from) and (not date_to or when <= date_to)


def not_on_job_counts(docs: list[dict[str, Any]], date_from: str | None, date_to: str | None) -> dict[str, Any]:
    """The "Costs not on a job" tile within the period: the costs with no job and no client (``invoices(waiting=True)``,
    the full ledger's "costs not on a job" row without its overheads) and, apart, the costs whose client is known and
    job is not (``invoices(bucket=True)``). Each figure is its list's count and total; the menu badge is the two counts
    together."""
    waiting = invoices(docs, date_from, date_to, waiting=True)
    bucket = invoices(docs, date_from, date_to, bucket=True)
    return {"count": waiting["count"], "total": waiting["total"], "bucket_count": bucket["count"], "bucket_total": bucket["total"]}


def client_rows(live: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per client with a live job: how many, their contracts, what is left to bill and the cost so far, the
    sums of the cards; the biggest left to bill first."""
    rows: dict[str, dict[str, Any]] = {}
    for j in live:
        c = j.get("client") or "No client"
        r = rows.setdefault(c, {"client": c, "live_jobs": 0, "contract": 0.0, "left_to_bill": 0.0, "cost": 0.0, "worst": len(ORDER)})
        r["live_jobs"] += 1
        r["contract"] += j.get("contract") or 0
        r["left_to_bill"] += j.get("wih") or 0
        r["cost"] += j.get("cost") or 0
        r["worst"] = min(r["worst"], ORDER.get(j["status"], len(ORDER)))
    out = [{**r, "contract": _r(r["contract"]), "left_to_bill": _r(r["left_to_bill"]), "cost": _r(r["cost"])} for r in rows.values()]
    out.sort(key=lambda r: (-(r["left_to_bill"] or 0), r["client"]))
    return out


PLAIN_CATEGORY = {
    "materials_roofing": "Roofing materials", "materials_general": "General materials", "equipment_purchase": "Equipment",
    "equipment_hire": "Equipment hire", "tools": "Tools", "subcontractor": "Subcontract labour", "labour_wages": "Wages",
    "vehicle_fuel": "Fuel", "vehicle_other": "Vehicle costs", "insurance": "Insurance", "scaffolding_access": "Scaffolding & access",
    "waste_disposal": "Waste disposal", "safety_ppe": "Safety & PPE", "office_admin": "Office & admin", "software_phone": "Software & phone",
    "professional_fees": "Professional fees", "marketing": "Marketing", "rent_utilities": "Rent & utilities", "tax_levies": "Tax & levies",
    "travel": "Travel", "overhead": "Overhead", "other": "Other costs",
}  # the reader's category names in plain words
_ITEM_WORD = re.compile(r"[A-Za-z]{3,}")
_NOT_AN_ITEM = re.compile(r"^(?:delivery|carriage|freight|discount|vat|total|sub-?total|description|goods|balance|amount)\b", re.I)


def _first_line(lines: list[Any] | None) -> str | None:
    """The first line item that says something: a description with a word in it, not the delivery or discount line."""
    for li in lines or []:
        desc = str(li.get("description") or "") if isinstance(li, dict) else str(li or "")
        desc = re.sub(r"\s+", " ", desc).strip()
        if desc and _ITEM_WORD.search(desc) and not _NOT_AN_ITEM.match(desc):
            return desc[:60].rstrip(" .,;:-") + ("…" if len(desc) > 60 else "")
    return None


def what_for(d: dict[str, Any], lines: list[Any] | None = None) -> str:
    """"What it was for" in plain words, never the reader's summary: the first line item, else the job or site
    reference the invoice carries, else the category in plain words. A credit note says so."""
    text = _first_line(lines if lines is not None else d.get("line_items"))
    if not text:
        ref = re.sub(r"\s+", " ", (d.get("text_refs") or d.get("project_read") or "")).strip()
        text = (ref[:60].rstrip(" .,;") + ("…" if len(ref) > 60 else "")) if ref else None
    if not text:
        text = PLAIN_CATEGORY.get(d.get("category") or "", "")
    if d.get("doc_type") == "credit_note":
        return f"Credit note · {text}" if text else "Credit note"
    return text or "—"


def _day(when: str | None) -> str | None:
    try:
        dt = date.fromisoformat((when or "")[:10])
    except ValueError:
        return None
    return f"{dt.day} {dt:%b %Y}"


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
    th = thresholds()
    live_cards, finished_cards = _cards(docs, unread, date.today(), th)  # the one computation behind Home and the client pages: the same live state and label here and on the report
    card = next((c for c in live_cards + finished_cards if c["full_name"] == j["name"]), None)
    if card is None:  # a job the directory knows but the clients' rows do not list
        row = {**detail, "paid_out_to_date": detail["all_time"]["expenses"], "name_only_cost": detail["all_time"].get("name_only") or 0, "job_no": j.get("job_no"), "name": j["name"]}
        card = job_card(row, j.get("client"), th)
    s = {k: card[k] for k in status_of({}, th)}
    by_id = {d["id"]: d for d in docs}
    cost_rows = [r for r in detail["documents"] if r.get("group") in analytics.COST_GROUPS]
    buckets = {label: 0.0 for label, _ in BUCKETS}
    for r in cost_rows:
        label = next((lab for lab, cats in BUCKETS if r.get("category") in cats), "Other")
        buckets[label] += r.get("net_amount") or 0
    total = sum(buckets.values()) or 0
    lines = db.line_items_for([r["id"] for r in cost_rows])
    invoices = [{"id": r["id"], "date": r.get("date"), "supplier": r.get("counterparty") or "(supplier not read)", "what": what_for(by_id.get(r["id"], {}), lines.get(r["id"], [])),
                 "amount": r.get("net_amount"), "web_link": r.get("web_link"), "number": r.get("document_number")}
                for r in sorted(cost_rows, key=lambda r: (r.get("date") or "", r["id"]), reverse=True)]
    return {
        "name": _short_name(j["name"]), "full_name": j["name"], "ref": key or jobs.ref_from(j["name"]), "code": code_of({"job_no": j.get("job_no"), "name": j["name"]}),
        "client": jobs.canon_client(j.get("client")), "contract": detail.get("contract_full"), "cost": _r(detail["all_time"]["expenses"]),
        "budget": detail.get("budget_cost"), "billed": detail.get("billed_to_client"), "quoted_margin": detail.get("quoted_margin"),
        "name_only_cost": _r(detail["all_time"].get("name_only") or 0), **s, "unread": detail.get("unread", 0),
        **{k: card[k] for k in ("live", "state", "fully_billed", "unbilled", "finished_label", "shown_as", "last_invoice", "wih")},  # as the card has them (wih: the contract less what is billed before this month, as Home counts it)
        "where": [{"label": lab, "amount": _r(v), "share": _r(v / total * 100) if total else 0} for lab, v in buckets.items()],
        "suppliers": [{"supplier": x["supplier"], "invoices": x["docs"], "amount": x["expenses"]} for x in detail.get("by_supplier") or []],
        "invoices": invoices, "invoice_count": len(invoices),
    }


def invoices(docs: list[dict[str, Any]], date_from: str | None, date_to: str | None, job: str | None = None, supplier: str | None = None,
             group: str | None = None, overheads_only: bool = False, waiting: bool = False, unplaced: bool = False, bucket: bool = False,
             everything: bool = False, on_jobs: bool = False) -> dict[str, Any]:
    """Every supplier invoice that counts as a cost within the dates, by the ledger's own rules (``analytics._money``:
    a duplicate by number dropped, a statement or a flagged figure counting nothing, a credit note the other way, an
    invoice over several sites as its parts, the net as the ledger takes it), across every job, every client's "not yet
    on a job" bucket and the costs on no job. The one list behind the "Spent this month" tile, the figures on Home and
    a job's page, and the /invoices page: a total shown anywhere is the sum of the rows listed for it. Narrowed by the
    job's full name, the supplier, an overhead group, or to overheads only. An invoice that names no job and no client
    (the costs on no job) waits for a person to set the job and counts nowhere until then: left out unless ``waiting``
    asks for those alone (the "Costs not on a job" tile's main figure, the full ledger's "costs not on a job" row
    without its overheads). ``bucket`` asks for the costs whose client is known and job is not (every client's "not
    yet on a job" bucket, the tile's second line); ``unplaced`` for both together; ``everything`` for all of it at once, the
    costs on no job included (the "Spent this month" tile: everything spent). Each row carries its ``kind`` (job,
    overhead, bucket, waiting) and the result the part ``not_on_job`` (the buckets and the costs on no job, overheads
    apart) beside ``overheads`` and ``jobs``, the three adding up to ``total``. ``on_jobs`` keeps the rows on a real job
    alone (the "On jobs" part's own list)."""
    prepared = analytics.with_vat(docs, "excl")
    job_dir, per_job = analytics._docs_by_job(prepared)
    names = {j["name"] for j in job_dir.values()}
    want_supplier = jobs.canon_supplier(supplier) if supplier else None
    picked: list[tuple[str, dict[str, Any]]] = []
    for name, mine in per_job.items():
        if job is not None and name != job:
            continue
        if waiting and name != jobs.NO_PROJECT:
            continue
        if unplaced and name != jobs.NO_PROJECT and not jobs.bucket_client(name):
            continue
        if bucket and not jobs.bucket_client(name):
            continue
        if on_jobs and name not in names:
            continue
        _totals, _months, rows = analytics._money(mine, date_from, date_to)
        for r in rows:
            if r["group"] not in analytics.COST_GROUPS:
                continue
            if name == jobs.NO_PROJECT and not everything and (r.get("category") != "overhead") != (waiting or unplaced):
                continue  # on no job: an overhead is filed and counts; anything else waits for a person and counts nowhere
            if overheads_only and r.get("category") != "overhead":
                continue
            if group is not None and r.get("overhead_group") != group:
                continue
            if want_supplier and jobs.canon_supplier(r.get("counterparty") or "") != want_supplier:
                continue
            picked.append((name, r))
    by_id = {d["id"]: d for d in prepared}
    lines = db.line_items_for(sorted({r["id"] for _n, r in picked}))
    out = []
    for name, r in sorted(picked, key=lambda nr: (nr[1].get("date") or "", nr[1]["id"], nr[1].get("part") or 0), reverse=True):
        on_job = name in names
        out.append({"id": r["id"], "date": r.get("date"), "supplier": r.get("counterparty") or "(supplier not read)",
                    "what": what_for(by_id.get(r["id"], {}), lines.get(r["id"], [])), "amount": r.get("net_amount"), "web_link": r.get("web_link"),
                    "number": r.get("document_number"), "job": _short_name(name) if on_job else None, "job_ref": jobs.ref_from(name) if on_job else None,
                    "client": jobs.bucket_client(name), "part": r.get("part"), "kind": _row_kind(name, r, on_job)})
    total = sum(r["amount"] or 0 for r in out)
    over = sum(r.get("net_amount") or 0 for _n, r in picked if r.get("category") == "overhead")
    not_on = sum(r.get("net_amount") or 0 for n, r in picked if r.get("category") != "overhead" and (n == jobs.NO_PROJECT or jobs.bucket_client(n)))
    return {"rows": out, "count": len(out), "total": _r(total), "overheads": _r(over), "not_on_job": _r(not_on), "jobs": _r(total - over - not_on)}


NOTABLE_SHARE = 0.2  # a single invoice over this share of its month's spending is named under the month, instead of a note typed by hand


def cost_years(docs: list[dict[str, Any]]) -> list[int]:
    """The years with any cost on file, oldest first: the chart's year selector offers these and no other."""
    return sorted({int(r["date"][:4]) for r in invoices(docs, None, None, everything=True)["rows"] if r.get("date")})


def months(docs: list[dict[str, Any]], year: int) -> dict[str, Any]:
    """"Spent each month" for one year on Home: each month's costs on jobs, overheads and not on a job yet, from the
    kinds of the rows of the one query behind "Spent" (``invoices(everything=True)`` over the year), so the twelve
    months add up to the year's Spent figure and each month's three parts to its total; under each month, the single
    invoices over a fifth of its spending (``NOTABLE_SHARE``), the biggest first, three at most. With them the year's
    total, its three parts, its invoice count, the count of its invoices not on a job yet, and the years with costs."""
    spent = invoices(docs, f"{year}-01-01", f"{year}-12-31", everything=True)
    out: list[dict[str, Any]] = [{"month": f"{year}-{m:02d}", "jobs": 0.0, "overheads": 0.0, "not_on_job": 0.0, "total": 0.0, "count": 0, "rows": []} for m in range(1, 13)]
    for r in spent["rows"]:
        m = out[int(r["date"][5:7]) - 1]
        part = "overheads" if r["kind"] == "overhead" else "jobs" if r["kind"] == "job" else "not_on_job"
        m[part] += r["amount"] or 0
        m["total"] += r["amount"] or 0
        m["count"] += 1
        m["rows"].append(r)
    for m in out:
        total = m["total"]
        rows = sorted(m.pop("rows"), key=lambda r: -abs(r["amount"] or 0))
        m["notable"] = [{"id": r["id"], "supplier": r["supplier"], "amount": r["amount"], "job": r.get("job"), "kind": r["kind"], "share": _r(abs(r["amount"]) / abs(total) * 100)}
                        for r in rows if total and abs(r["amount"] or 0) > NOTABLE_SHARE * abs(total)][:3]
        for k in ("jobs", "overheads", "not_on_job", "total"):
            m[k] = _r(m[k])
    return {"year": year, "years": cost_years(docs), "months": out, "total": spent["total"], "jobs": spent["jobs"], "overheads": spent["overheads"],
            "not_on_job": spent["not_on_job"], "count": spent["count"], "not_on_job_count": sum(1 for r in spent["rows"] if r["kind"] in ("bucket", "waiting"))}


def _row_kind(name: str, r: dict[str, Any], on_job: bool) -> str:
    """What an invoice row is on: a job, an overhead, a client's bucket (client known, job not) or waiting (no job, no client)."""
    if on_job:
        return "job"
    if r.get("category") == "overhead":
        return "overhead"
    return "bucket" if jobs.bucket_client(name) else "waiting"


def invoices_explain(docs: list[dict[str, Any]], date_from: str | None, date_to: str | None) -> list[dict[str, Any]]:
    """For the admin: the documents a plain read of the stored rows (every read expense document dated in the period)
    would list, that ``invoices`` leaves out or counts with another amount, each with the rule behind it. The proof
    behind a tile that once disagreed with its list."""
    prepared = analytics.with_vat(docs, "excl")
    counted: dict[int, float] = defaultdict(float)
    for r in invoices(docs, date_from, date_to)["rows"]:
        counted[r["id"]] += r["amount"] or 0
    waiting_ids = {r["id"] for r in invoices(docs, date_from, date_to, waiting=True)["rows"]}
    by_id = {d["id"]: d for d in prepared}
    marked = {d["id"]: d for d in analytics._drop_same_numbers(prepared) if d.get("duplicate_of")}
    old_rows = jobs.superseded(prepared)
    raw = db.list_documents({"date_from": date_from, "date_to": date_to, "treatment": "expense", "status": "done", "limit": 10000})
    out = []
    for d in raw:
        if d.get("duplicate_of") or ({"statement_not_invoice", "figure_outlier", "figure_huge"} & set(d.get("flags") or [])):
            continue  # left out by the old list too
        old_amount = round(float(d.get("net_amount") or 0) * (d.get("sign") or 1), 2)
        new_amount = round(counted[d["id"]], 2) if d["id"] in counted else None
        if new_amount is not None and abs(new_amount - old_amount) <= 0.005:
            continue
        p = by_id.get(d["id"]) or {}
        flags = set(p.get("flags") or [])
        if p.get("not_trading"):
            why = "marked by hand as not a trading cost: counts nowhere"
        elif d["id"] in waiting_ids:
            why = "names no job and no client: waiting for a person to set the job, counted nowhere until then"
        elif d["id"] in marked:
            why = f"the same {'number' if 'duplicate_number' in (marked[d['id']].get('flags') or []) else 'file'} as document #{marked[d['id']]['duplicate_of']}: counted once"
        elif d["id"] in old_rows:
            why = "a row of an older copy of the workbook"
        elif "statement_not_invoice" in flags:
            why = "a statement, not an invoice: counts nothing"
        elif "figure_huge" in flags:
            why = "a figure over a million: waits to be looked at, counted nowhere"
        elif "figure_outlier" in flags:
            why = "a figure ten times the supplier's usual: waits to be looked at, counted nowhere"
        elif not p:
            why = "dated before the start year (Admin → Settings): counts nowhere"
        elif p.get("treatment") != "expense":
            why = "not a cost by the current rules"
        elif new_amount is None:
            why = "not within the period by the ledger's date"
        elif "net_from_supplier_rate" in flags:
            why = f"the reader's figure was the gross: the net at the supplier's usual VAT rate is {new_amount:,.2f}"
        elif (p.get("sign") or 0) < 0 or p.get("doc_type") == "credit_note":
            why = "a credit note: counted the other way"
        else:
            why = "the ledger counts another amount for it"
        out.append({"id": d["id"], "name": d.get("name"), "supplier": d.get("counterparty"), "number": d.get("document_number"), "date": d.get("issue_date") or (d.get("modified_at") or "")[:10],
                    "old_amount": old_amount, "new_amount": new_amount, "why": why})
    return out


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
    words name first, then the supplier's usual jobs with this client, then the client's live jobs; four at most).
    Built once per document list (``analytics._memo``): Home and the inbox page share it. Read, never changed."""
    return analytics._memo("inbox", docs, (settings.get(jobs.PLACE_KEY, ""), settings.get("unit_jobs", ""), settings.get(jobs.ALIAS_KEY, "")), lambda: _inbox_build(docs))


def waiting_amounts(docs: list[dict[str, Any]]) -> dict[int, float]:
    """{document id: the amount the ledger would count} for the invoices that name no job and no client: the costs on
    no job, which wait for a person to set the job and count nowhere until then. Overheads are filed, not waiting."""
    out: dict[int, float] = defaultdict(float)
    for r in invoices(docs, None, None, waiting=True)["rows"]:
        out[r["id"]] += r["amount"] or 0
    return dict(out)


def _inbox_build(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    job_dir = jobs.directory(docs)
    by_name = {j["name"]: j for j in job_dir.values()}
    waiting = waiting_amounts(docs)
    years_of = {k: max((int(y) for y in (j.get("sheets") or {})), default=0) for k, j in job_dir.items()}
    pool_order: dict[int, list[dict[str, Any]]] = {}  # a client's jobs sorted newest sheet first, once per pool
    lines = db.line_items_for([d["id"] for d in docs if d.get("treatment") == "expense" and (d.get("client") or "job_ambiguous" in (d.get("flags") or []) or d.get("split_note"))])
    names = {j["name"] for j in job_dir.values()}
    latest_year = max((int(y) for j in job_dir.values() for y in (j.get("sheets") or {})), default=0)
    by_client: dict[str | None, dict[str, dict[str, Any]]] = defaultdict(dict)
    for k, j in job_dir.items():
        by_client[jobs.canon_client(j.get("client"))][k] = j
    placed: dict[tuple[str, str | None], dict[str, int]] = defaultdict(lambda: defaultdict(int))  # (supplier, client) → {job: invoices}
    for d in docs:
        if d.get("treatment") == "expense" and d.get("project") in names and d.get("counterparty"):
            cj = by_name.get(d["project"])
            placed[(jobs.canon_supplier(d["counterparty"]), jobs.canon_client((cj or {}).get("client")))][d["project"]] += 1
    items: list[dict[str, Any]] = []
    for d in docs:
        if d.get("model") in jobs.SHEET_MODELS or d.get("treatment") != "expense" or d.get("duplicate_of") or d.get("category") == "overhead" or d.get("not_trading"):
            continue  # a document marked by hand as not a trading cost is decided: nothing to ask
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
        elif d["id"] in waiting:
            kind = "waiting"  # no job reference at all: no job is suggested or guessed; a person sets it
        if kind is None:
            continue
        supplier = d.get("counterparty") or "A supplier"
        amount = d.get("net_amount")
        when = d.get("issue_date") or (d.get("modified_at") or "")[:10] or None
        pool = by_client.get(client, {}) if kind == "bucket" and client else job_dir
        named = _candidates(d, job_dir, pool) if kind != "waiting" else []
        usual = sorted(placed.get((jobs.canon_supplier(supplier), client), {}).items(), key=lambda kv: -kv[1]) if kind == "bucket" else []
        options = list(named)
        for job, _n in usual:
            if job not in options:
                options.append(job)
        if kind == "bucket":
            ordered = pool_order.get(id(pool))
            if ordered is None:
                ordered = pool_order[id(pool)] = [j for k, j in sorted(pool.items(), key=lambda kj: (-years_of.get(kj[0], 0), kj[1]["name"]))
                                                  if latest_year == 0 or latest_year in {int(y) for y in (j.get("sheets") or {})}]
            for j in ordered:
                if j["name"] not in options:
                    options.append(j["name"])
        if kind == "split" and d.get("project") in names and d["project"] not in options:
            options.append(d["project"])
        options = options[:4]
        refs = re.sub(r"\s+", " ", d.get("text_refs") or d.get("project_read") or "").strip()
        number = re.sub(r"\s+", " ", str(d.get("document_number") or "")).strip()
        head = f"{supplier} {'credit note' if d.get('doc_type') == 'credit_note' else 'invoice'}" + (f" {number}" if number else "") + (f", {_day(when)}" if _day(when) else "") + "."
        if kind == "bucket":
            question = f"{head} Which of {client}'s jobs is it for?"
        elif kind == "waiting":
            question = f"{head} It names no job. Which job is it for?"
            amount = _r(waiting[d["id"]])
        elif kind == "ambiguous":
            question = f"{head} Its reference fits more than one job. Which is it?"
        else:
            sites = ", ".join(_short_name(n) for n in named[:3]) or "several sites"
            question = f"{head} It names {sites}, but the amounts could not be split by job. Which job should carry the whole of it?"
        code = None
        if kind == "bucket":
            m = _CODE.search(" ".join(t for t in (d.get("name"), d.get("summary"), refs, d.get("project_read")) if t))
            code = m.group(1).upper() if m else None
        items.append({"id": d["id"], "kind": kind, "supplier": supplier, "amount": amount, "date": when, "client": client,
                      "question": question, "ref": refs or None, "what": what_for(d, lines.get(d["id"], [])), "options": [{"job": n, "name": _short_name(n), "code": code_of(by_name.get(n, {"name": n}))} for n in options],
                      "suggested": options[0] if named else None, "reusable_code": code, "web_link": d.get("web_link"),
                      "previous": {"project": d.get("project"), "client": d.get("client"), "category": d.get("category")}})
    order = {"bucket": 0, "ambiguous": 1, "split": 2, "waiting": 3}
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
                 "job_ref": jobs.ref_from(r["project"]) if r.get("project") else None, "what": what_for(r)} for r in rows if r.get("status") == "done"]
    return {"jobs": jl[:12], "suppliers": suppliers, "invoices": invoices}
