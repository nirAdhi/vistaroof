"""The client view: Home, a job's page, the inbox, search and the PDF report, from stored documents only."""
from __future__ import annotations

from datetime import date, timedelta

from app import analytics, db, home, jobs
from app.sources import FileMeta


def _file(name: str, folder: str = "Docs", modified: str = "2026-05-01T00:00:00+00:00") -> int:
    meta = FileMeta("local", 1, f"x:{name}", name, "application/pdf", folder, "", 10, modified)
    return db.upsert_file_metadata(meta.as_dict())


def _record(job_no: str, project: str, client: str, year: int, contract: float, margin: float) -> None:
    """A turnover sheet's row as the job's record (model jobtable)."""
    doc_id = _file(f"Turnover.xlsx#sheet:{year}#row:{job_no}")
    raw = {"from": "turnover table", "sheet": f"Turnover {year}", "year": year, "job_no": job_no, "project": project.split(" (job ")[0], "client": client,
           "contract_value": contract, "contract_total": contract, "budget_margin": margin}
    db.save_extraction(doc_id, {"doc_type": "other", "direction": "none", "treatment": "none", "sign": 0, "counterparty": client, "counterparty_role": "customer",
                                "document_number": f"Job {job_no}", "project": project, "total": contract, "summary": "job row", "flags": ["job_table"], "raw": raw}, "jobtable")


def _billed(project: str, month: str, amount: float) -> None:
    doc_id = _file(f"Turnover.xlsx#sheet:row#{project}#{month}")
    db.save_extraction(doc_id, {"doc_type": "other", "direction": "money_in", "treatment": "revenue", "sign": 1, "counterparty": None, "issue_date": f"{month}-01",
                                "project": project, "subtotal": amount, "total": amount, "net_amount": amount, "summary": "turnover", "flags": ["job_table"], "raw": {"from": "turnover table"}}, "jobtable")


def _invoice(name: str, supplier: str, net: float, when: str, project: str | None = None, category: str = "materials_roofing", **extra) -> int:
    doc_id = _file(name)
    f = {"doc_type": "supplier_invoice", "direction": "money_out", "treatment": "expense", "sign": 1, "counterparty": supplier, "issue_date": when,
         "document_number": name.split(".")[0], "subtotal": net, "total": round(net * 1.23, 2), "net_amount": net, "category": category, "project": project,
         "summary": f"Invoice from {supplier} for roofing goods delivered to site", "flags": extra.pop("flags", []), **extra}
    db.save_extraction(doc_id, f, "ollama/x")
    return doc_id


def test_the_status_rule_from_the_gap_and_the_forecast_margin():
    th = dict(home.THRESHOLDS)
    green = home.status_of({"budget_cost": 100000, "paid_out_to_date": 40000, "pct_complete": 42, "forecast_margin_pct": 25}, th)
    assert (green["status"], green["label"], green["spent_pct"], green["gap"]) == ("green", "On track", 40.0, -2.0) and green["sentence"] == "Spending is in line with progress."
    amber = home.status_of({"budget_cost": 100000, "paid_out_to_date": 52000, "pct_complete": 42, "forecast_margin_pct": 25}, th)
    assert amber["status"] == "amber" and amber["sentence"].startswith("Spending is 10 points ahead of the work done.") and amber["overrun"] == round(52000 / 42 * 100 - 100000, 2)
    assert home.status_of({"budget_cost": 100000, "paid_out_to_date": 40000, "pct_complete": 42, "forecast_margin_pct": 6}, th)["status"] == "amber"  # margin 0–10
    red = home.status_of({"budget_cost": 100000, "paid_out_to_date": 60000, "pct_complete": 42, "forecast_margin_pct": 25}, th)
    assert red["status"] == "red" and red["label"] == "Over budget" and "about €42,857 over its cost budget" in red["sentence"]
    assert home.status_of({"budget_cost": 100000, "paid_out_to_date": 40000, "pct_complete": 42, "forecast_margin_pct": -3}, th)["status"] == "red"
    over = home.status_of({"budget_cost": 100000, "paid_out_to_date": 101000, "pct_complete": 100, "forecast_margin_pct": 20}, th)
    assert over["status"] == "red" and over["sentence"].startswith("Costs have passed the cost budget by €1,000")
    none = home.status_of({"budget_cost": None, "paid_out_to_date": 40000, "pct_complete": 42, "forecast_margin_pct": None}, th)
    assert none["status"] == "none" and none["label"] == "No budget set" and none["spent_pct"] is None
    nothing_billed = home.status_of({"budget_cost": 100000, "paid_out_to_date": 40000, "pct_complete": None, "forecast_margin_pct": None}, th)
    assert nothing_billed["status"] == "green" and "cannot be measured" in nothing_billed["sentence"]
    # the thresholds are the settings': a wider amber gap makes the amber job green
    assert home.status_of({"budget_cost": 100000, "paid_out_to_date": 52000, "pct_complete": 42, "forecast_margin_pct": 25}, {**th, "status_gap_amber": 12})["status"] == "green"
    assert home.code_of({"job_no": "C270", "name": "X (job 270)"}) == "C270" and home.code_of({"job_no": "270", "name": "X (job 270)"}) == "C270" and home.code_of({"name": "Y (job 118.2)"}) == "C118.2"


def test_spent_this_month_counts_by_the_ledger_rules_and_explains_what_it_leaves_out(admin, fresh_db):
    """The tile and its list are one query: a second copy of an invoice (same supplier and number) counts once, a
    credit note counts the other way, a statement counts nothing; the admin can see what a plain read of the stored
    rows would have added, and why it is out."""
    this_month = date.today().strftime("%Y-%m")
    _record("C150", "Oak Drive (job 150)", "Riverside Developments", date.today().year, 100000, 20)
    kept = _invoice("C150 A-1.pdf", "Membrane Supplies", 1000, f"{this_month}-02", document_number="INV 7701")
    twin = _invoice("C150 A-1 copy.pdf", "Membrane Supplies Ltd", 1000, f"{this_month}-03", document_number="INV 7701")  # the same number: filed twice
    _invoice("C150 credit.pdf", "Membrane Supplies", 200, f"{this_month}-04", doc_type="credit_note", sign=-1)
    _invoice("C150 statement.pdf", "Membrane Supplies", 5000, f"{this_month}-05", flags=["statement_not_invoice"])
    nowhere = _invoice("delivery.pdf", "Membrane Supplies", 700, f"{this_month}-06")  # names no job: waits for a person, counts nowhere
    jobs.refresh()
    h = admin.get(f"/api/home?from={this_month}-01&to={date.today().isoformat()}").json()
    inv = admin.get(f"/api/home/invoices?from={this_month}-01&to={date.today().isoformat()}&explain=1").json()
    assert h["tiles"]["spent"] == 800 + 700 and h["tiles"]["spent_not_on_job"] == 700  # everything spent: the one waiting for a job is the tile's third part
    assert inv["total"] == 800 and inv["count"] == 2 and [r["amount"] for r in inv["rows"]] == [-200.0, 1000.0]
    left = {x["id"]: (x["old_amount"], x["new_amount"], x["why"]) for x in inv["left_out"]}
    assert set(left) == {twin, nowhere} and left[twin][:2] == (1000.0, None) and "same number as document" in left[twin][2]
    assert left[nowhere] == (700.0, None, "names no job and no client: waiting for a person to set the job, counted nowhere until then")
    raw = sum(float(d["net_amount"]) * (d["sign"] or 1) for d in admin.get(f"/api/documents?from={this_month}-01&treatment=expense").json() if "statement_not_invoice" not in d["flags"])
    assert raw == 2500  # what a plain read of the stored rows says: 1,700 too much


def test_a_job_not_yet_billed_is_live_and_not_started_and_a_billed_job_without_costs_is_costs_incomplete(admin, fresh_db):
    """Next year's sheet carries month cells for a job nothing has been billed on yet: those cells are projections,
    so the job is live and "Not started", never finished. A fully billed job with no supplier invoice is not "On
    track" but "Costs incomplete" (the ledger's rule), on the card, the job page and the report."""
    year = date.today().year
    _record("C282", "New Rise (job 282)", "Harbour Homes", year + 1, 150000, 25)
    _billed("New Rise (job 282)", f"{year + 1}-02", 50000)  # the sheet's projections for next year
    _billed("New Rise (job 282)", f"{year + 1}-03", 100000)
    _record("C160", "Mill Lane (job 160)", "Harbour Homes", year + 1, 80000, 20)
    _invoice("C160 inv.pdf", "Membrane Supplies", 1000, f"{year}-{date.today():%m}-01")  # nothing billed, one invoice in
    _record("C150", "Old Yard (job 150)", "Riverside Developments", year - 1, 50000, 20)
    _billed("Old Yard (job 150)", f"{year - 1}-03", 50000)  # fully billed, no supplier invoice on it
    jobs.refresh()
    h = admin.get("/api/home").json()
    live = {j["code"]: j for j in h["jobs"]}
    finished = {j["code"]: j for j in h["finished"]}
    assert set(live) == {"C282", "C160"} and set(finished) == {"C150"}
    assert (live["C282"]["status"], live["C282"]["label"], live["C282"]["billed"], live["C282"]["cost"], live["C282"]["wih"]) == ("not_started", "Not started", 0.0, 0, 150000)
    assert live["C282"]["sentence"] == "Nothing has been billed to the client and no supplier invoice has come in yet."
    assert live["C160"]["status"] == "green" and "cannot be measured" in live["C160"]["sentence"]
    assert h["tiles"]["work_in_hand"] == 150000 + 80000 and h["tiles"]["live_jobs"] == 2
    assert (finished["C150"]["status"], finished["C150"]["label"]) == ("incomplete", "Costs incomplete")
    page = admin.get("/api/home/job?ref=C150").json()
    assert page["status"] == "incomplete" and page["sentence"].startswith("100% of the work is billed to the client but only 0% of the cost budget is spent")
    assert finished["C150"]["shown_as"] == "Finished" and b"Finished" in admin.get("/api/home/job/report?ref=C150").content  # a finished job's report says so, as its pages do
    assert admin.get("/api/home/job?ref=C282").json()["label"] == "Not started"
    # the rule itself: incomplete beats green, never red or amber
    th = dict(home.THRESHOLDS)
    assert home.status_of({"budget_cost": 100000, "paid_out_to_date": 10000, "pct_complete": 60, "forecast_margin_pct": 25, "costs_look_incomplete": True}, th)["status"] == "incomplete"
    assert home.status_of({"budget_cost": 100000, "paid_out_to_date": 10000, "pct_complete": 60, "forecast_margin_pct": 25, "costs_look_incomplete": False}, th)["status"] == "green"
    assert home.status_of({"budget_cost": None, "paid_out_to_date": 0, "pct_complete": None, "forecast_margin_pct": None, "billed_to_client": 0}, th)["status"] == "not_started"
    assert home.ORDER["red"] < home.ORDER["amber"] < home.ORDER["incomplete"] < home.ORDER["green"] < home.ORDER["not_started"]


def test_home_tiles_job_cards_inbox_search_and_the_report(admin, fresh_db):
    year = date.today().year
    this_month = date.today().strftime("%Y-%m")
    last_month = (date.today().replace(day=1) - __import__("datetime").timedelta(days=1)).strftime("%Y-%m")
    _record("C270", "Oak Drive 1.01 (job 270)", "Harbour Homes", year, 200000, 30)  # budget cost 140,000
    _record("C238", "Elm Court (job 238)", "Harbour Homes", year, 100000, 25)  # no costs yet
    _record("C150", "Old Yard (job 150)", "Riverside Developments", year - 2, 50000, 20)  # finished long ago
    _billed("Oak Drive 1.01 (job 270)", f"{year - 1}-11", 60000)
    _billed("Oak Drive 1.01 (job 270)", f"{year - 1}-12", 60000)  # billed 120,000 of 200,000 → 60 % done
    _billed("Old Yard (job 150)", f"{year - 2}-03", 50000)  # fully billed
    inv1 = _invoice("C270 inv1.pdf", "Membrane Supplies", 70000, f"{year - 1}-12-10")  # the job number in the file name links it
    db.set_text_refs(inv1, "C270 ORDER 04")  # the reference found in its text
    _invoice("C270 inv2.pdf", "Roofers Co", 40000, f"{this_month}-02", None, "subcontractor", line_items=[{"description": "Delivery", "quantity": 1, "unit_price": 0, "amount": 0}, {"description": "Day work 2 men, Block 2", "quantity": 1, "unit_price": 40000, "amount": 40000}])
    _invoice("C270 credit.pdf", "Membrane Supplies", 500, f"{year - 1}-11-20", None, "materials_roofing", doc_type="credit_note", sign=-1)  # a credit note counts the other way
    split = _invoice("split.pdf", "Site Mix", 1000, f"{year - 1}-11-15", None, "subcontractor")  # one subcontractor sheet, two sites: each job gets its part
    db.set_text_refs(split, "", site_split=[{"site": "Oak Drive", "amount": 600, "how": "number"}, {"site": "Elm Court", "amount": 400, "how": "number"}])  # the lines carried the C-numbers
    _invoice("C270 inv3.pdf", "Scaffold Hire", 2000, f"{this_month}-03", None, "equipment_hire")  # 112,000 spent = 80 % of 140,000; done 60 % → gap 20 → red
    scaffold = _invoice("inv4.pdf", "Scaffold Hire", 1500, f"{this_month}-03", None, "equipment_hire", summary="Scaffolding to Oak Drive and Elm Court sites", flags=["job_ambiguous"])  # two sites
    _invoice("fuel.pdf", "Nowhere Fuels", 500, f"{this_month}-04", None, "overhead", overhead_group="Vehicles & fuel")
    _invoice("fuel2.pdf", "Nowhere Fuels", 300, f"{last_month}-04", None, "overhead", overhead_group="Vehicles & fuel")
    bucket = _invoice("delivery.pdf", "Membrane Supplies", 9000, f"{this_month}-05", None, "materials_roofing", summary="Delivery for ORDER 14 Harbour Homes")
    assert admin.patch(f"/api/documents/{bucket}", json={"client": "Harbour Homes"}).json()["overridden"] == 1  # the client known by hand, the job not
    jobs.refresh()
    assert admin.put("/api/admin/settings", json={"owner_first_name": "Pat"}).status_code == 200

    h = admin.get("/api/home").json()
    t = h["tiles"]
    assert t["live_jobs"] == 2 and t["work_in_hand"] == 80000 + 100000  # Oak Drive 80,000 still to bill, Elm Court 100,000; Old Yard is finished
    tm = admin.get(f"/api/home?from={this_month}-01&to={date.today().isoformat()}").json()["tiles"]  # "Spent" follows the period: this month
    assert tm["spent"] == 42000 + 500 + 9000 + 1500 and tm["spent_overheads"] == 500 and tm["spent_jobs"] == 42000 and tm["spent_not_on_job"] == 9000 + 1500  # the bucket and the ambiguous one: the third part, not on a job yet
    assert t["at_risk"] == 1 and t["decisions"] == 2 and h["inbox_count"] == 2
    # the tile's list is the tile's own query: the rows add up to the figure, overheads apart
    month = admin.get(f"/api/home/invoices?from={this_month}-01&to={date.today().isoformat()}").json()
    assert month["total"] == 42000 + 500 + 9000 and month["overheads"] == 500 and month["jobs"] == 42000 and month["not_on_job"] == 9000 and month["count"] == 4
    assert round(sum(r["amount"] for r in month["rows"]), 2) == month["total"] and [r["job"] for r in month["rows"]].count(None) == 2  # the bucket, the overhead
    every = admin.get(f"/api/home/invoices?from={this_month}-01&to={date.today().isoformat()}&everything=1").json()  # the tile's own list: everything spent
    assert (every["total"], every["jobs"], every["overheads"], every["not_on_job"], every["count"]) == (tm["spent"], tm["spent_jobs"], tm["spent_overheads"], tm["spent_not_on_job"], 5)
    assert {r["kind"] for r in every["rows"]} == {"job", "overhead", "bucket", "waiting"} and round(sum(r["amount"] for r in every["rows"]), 2) == tm["spent"]
    assert [(x["id"], x["old_amount"]) for x in admin.get(f"/api/home/invoices?from={this_month}-01&to={date.today().isoformat()}&explain=1").json()["left_out"]] == [(scaffold, 1500.0)]
    assert admin.get(f"/api/home/invoices?from={this_month}-01&overheads=1").json()["total"] == 500 and admin.get("/api/home/invoices?group=Vehicles%20%26%20fuel").json()["count"] == 2
    assert admin.get("/api/home/invoices?supplier=Scaffold%20Hire").json()["total"] == 2000  # the ambiguous 1,500 waits
    cards = {j["code"]: j for j in h["jobs"]}
    oak = cards["C270"]
    assert oak["status"] == "red" and oak["cost"] == 112100 and oak["budget"] == 140000 and oak["done_pct"] == 60.0 and oak["spent_pct"] == 80.07 and oak["client"] == "Harbour Homes"  # 112,000 − 500 credit + 600 part
    assert cards["C238"]["status"] == "green" and cards["C238"]["cost"] == 400 and h["jobs"][0]["code"] == "C270"  # red first; the split's other part
    assert cards["C238"]["margin"] is None and cards["C238"]["quoted_margin"] == 25  # no forecast: the page shows the budget margin
    assert [j["code"] for j in h["finished"]] == ["C150"]
    assert h["first_name"] == "Pat" and [(j["code"], j["live"]) for j in h["all_jobs"]] == [("C270", True), ("C238", True)]  # the picker: live jobs, not one finished years ago
    # the card, the job page and the ledger (all time) agree to the cent, credit note and split part included
    ledger = admin.get("/api/jobs?name=Oak%20Drive%201.01%20(job%20270)").json()
    assert ledger["all_time"]["expenses"] == 112100 == admin.get("/api/home/job?ref=C270").json()["cost"] == oak["cost"]
    by_job = admin.get("/api/home/invoices?job=Oak%20Drive%201.01%20(job%20270)").json()  # "Cost so far" opens this list: the same figure
    assert by_job["total"] == 112100 and by_job["count"] == 5 and [r["amount"] for r in by_job["rows"]][3:] == [-500.0, 600.0]
    assert {pj["name"]: pj["paid_out_to_date"] for c in admin.get("/api/clients").json() for pj in c["jobs"]}["Oak Drive 1.01 (job 270)"] == 112100
    assert h["overheads"]["total"] == 800 and h["overheads"]["groups"] == [{"group": "Vehicles & fuel", "docs": 2, "expenses": 800.0}]
    assert admin.get(f"/api/home?from={this_month}-01").json()["overheads"]["total"] == 500  # the period applies to the overheads
    # no technical words reach the client view
    import json as _json
    text = _json.dumps(h)
    assert "scan_version" not in text and "flags" not in text and "treatment" not in text and ".pdf" not in text

    # the job page: the same figures as the card, where the money went, the invoices
    j = admin.get("/api/home/job?ref=C270").json()
    assert (j["cost"], j["budget"], j["billed"], j["spent_pct"], j["done_pct"], j["status"]) == (112100, 140000, 120000, 80.07, 60.0, "red")
    assert j["sentence"].startswith("Spending is 20 points ahead of the work done. At this rate the job finishes about €46,833 over its cost budget.")
    assert {w["label"]: w["amount"] for w in j["where"]} == {"Materials": 69500.0, "Subcontract labour": 40600.0, "Plant & hire": 2000.0, "Other": 0.0}
    assert [i["supplier"] for i in j["invoices"]] == ["Scaffold Hire", "Roofers Co", "Membrane Supplies", "Membrane Supplies", "Site Mix"] and j["invoice_count"] == 5
    # "what for" in plain words, never the reader's summary: the first line item, else the reference, else the category
    assert [i["what"] for i in j["invoices"]] == ["Equipment hire", "Day work 2 men, Block 2", "C270 ORDER 04", "Credit note · Roofing materials", "Subcontract labour"]
    assert [i["amount"] for i in j["invoices"]][3:] == [-500.0, 600.0]
    assert admin.get("/api/home/job?ref=oak%20drive%201.01").json()["code"] == "C270" and admin.get("/api/home/job?ref=C999").status_code == 404
    pdf = admin.get("/api/home/job/report?ref=C270")
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf" and pdf.content.startswith(b"%PDF-1.4") and b"Oak Drive 1.01" in pdf.content and pdf.content.rstrip().endswith(b"%%EOF")

    # the inbox: the bucket invoice first with the client's jobs, the ambiguous one with the jobs its words fit
    inbox = admin.get("/api/home/inbox").json()
    assert inbox["count"] == 2
    first, second = inbox["items"]
    assert first["id"] == bucket and first["kind"] == "bucket" and first["question"] == f"Membrane Supplies invoice delivery, {int(this_month[-2:]) and 5} {date.today():%b %Y}. Which of Harbour Homes's jobs is it for?"
    assert first["ref"] is None and first["what"] == "Roofing materials" and "reader" not in first["question"]
    assert [o["code"] for o in first["options"]] == ["C270", "C238"] and first["reusable_code"] == "ORDER 14" and first["previous"] == {"project": None, "client": "Harbour Homes", "category": "materials_roofing"}
    assert second["kind"] == "ambiguous" and second["id"] == scaffold and {o["code"] for o in second["options"]} == {"C270", "C238"} and second["what"] == "Equipment hire"
    assert second["question"].endswith("Its reference fits more than one job. Which is it?") and [(x["code"], x["live"]) for x in inbox["jobs"]] == [("C270", True), ("C238", True)]
    # answering links the invoice by hand, the count drops, a re-link leaves it; undo puts it back
    r = admin.patch(f"/api/documents/{bucket}", json={"project": "Oak Drive 1.01 (job 270)"})
    assert r.status_code == 200 and r.json()["project"] == "Oak Drive 1.01 (job 270)" and r.json()["overridden"] == 1
    jobs.refresh()
    assert admin.get("/api/home/inbox").json()["count"] == 1 and db.get_document(bucket)["project"] == "Oak Drive 1.01 (job 270)"
    assert admin.get("/api/home/job?ref=C270").json()["cost"] == 121100
    admin.patch(f"/api/documents/{bucket}", json={"project": None, "client": "Harbour Homes", "category": "materials_roofing"})
    jobs.refresh()
    assert admin.get("/api/home/inbox").json()["count"] == 2
    # "use this for all invoices with ORDER 14": the unit → job map learns the code
    r = admin.post("/api/home/unit-map", json={"code": "ORDER 14", "job": "Oak Drive 1.01 (job 270)"})
    assert r.status_code == 200 and r.json()["units"]["ORDER 14"] == "C270"
    # "it's an overhead"
    r = admin.patch(f"/api/documents/{bucket}", json={"category": "overhead", "project": None, "client": None})
    assert r.json()["category"] == "overhead" and admin.get("/api/home/inbox").json()["count"] == 1

    # search: jobs by name, number or client; suppliers; invoices
    s = admin.get("/api/home/search?q=oak").json()
    assert [j["code"] for j in s["jobs"]] == ["C270"] and s["suppliers"] == [] and len(s["invoices"]) == 5  # the four on the job and the one whose words name the site
    assert [j["code"] for j in admin.get("/api/home/search?q=harbour").json()["jobs"]] == ["C238", "C270"]
    s = admin.get("/api/home/search?q=membrane").json()
    assert s["suppliers"][0]["name"] == "Membrane Supplies" and {i["number"] for i in s["invoices"]} >= {"C270 inv1"}
    assert admin.get("/api/home/search?q=").json() == {"jobs": [], "suppliers": [], "invoices": []}
    assert admin.put("/api/admin/settings", json={"owner_first_name": ""}).status_code == 200 and admin.get("/api/home").json()["first_name"] is None  # no owner name: a plain greeting, never the login name

    # the thresholds are settings
    r = admin.put("/api/admin/settings", json={"status_gap_amber": 25, "status_gap_red": 40})
    assert r.status_code == 200 and admin.get("/api/config").json()["status_thresholds"]["status_gap_amber"] == 25
    assert {j["code"]: j["status"] for j in admin.get("/api/home").json()["jobs"]}["C270"] == "amber"  # the gap no longer red; the forecast margin of 6.7 % still amber
    admin.put("/api/admin/settings", json={"status_gap_amber": 5, "status_gap_red": 15})

    # the pages: the client view at /, its paths, the full ledger at /ledger, Admin untouched
    for path in ("/", "/jobs", "/job/C270", "/overheads", "/inbox", "/invoices", "/search"):
        r = admin.get(path)
        assert r.status_code == 200 and "home.js" in r.text, path
    assert "app.js" in admin.get("/ledger").text and admin.get("/admin").status_code == 200 and "admin.js" in admin.get("/admin").text


def test_two_documents_with_different_numbers_are_never_duplicates_and_the_same_number_counts_once(admin, fresh_db):
    """A supplier's two credits on one day for the same amount, against two different invoices, are two credits: a
    reliably read document number decides, and the date, the amount or the file size only when a number is missing or
    unreliable. The same number filed twice counts once. The report lists every document the rule now counts
    differently."""
    y = date.today().year
    sup, job = "Membrane Supplies", "Oak Drive (job 150)"
    _record("C150", job, "Riverside Developments", y, 100000, 20)
    a = _invoice("C150 50001.pdf", sup, 14000, f"{y}-11-02", document_number="50001")
    b = _invoice("C150 50002.pdf", sup, 14000, f"{y}-11-03", document_number="50002")  # another invoice: the same amount and file size, another number
    c = _invoice("C150 60001.pdf", sup, 11000, f"{y}-12-16", document_number="60001", doc_type="credit_note", sign=-1)  # a credit against the first
    d = _invoice("C150 60002.pdf", sup, 11000, f"{y}-12-16", document_number="60002", doc_type="credit_note", sign=-1)  # a credit against the second: same day, same amount, same size
    a2 = _invoice("C150 50001 again.pdf", sup, 14000, f"{y}-11-02", document_number="50001")  # the first invoice filed in a second folder
    jobs.refresh()
    by = {x["id"]: x for x in analytics._drop_same_numbers(db.all_done_documents())}
    assert by[a2]["duplicate_of"] == a and "duplicate_number" in by[a2]["flags"]
    assert not any(by[i].get("duplicate_of") for i in (a, b, c, d))
    page = admin.get("/api/home/invoices", params={"from": f"{y}-11-01", "to": f"{y}-12-31"}).json()
    assert (page["count"], page["total"]) == (4, 6000.0)  # 2 × 14,000 less 2 × 11,000, the second copy counted once
    assert admin.get("/api/home/job?ref=C150").json()["cost"] == 6000.0 and all(r["job_ref"] == "150" for r in page["rows"])
    changes = admin.get("/api/admin/rule-changes").json()["duplicates"]
    assert [(r["id"], r["number"], r["amount"], r["job"], r["before"], r["after"]) for r in changes] == [
        (b, "50002", 14000.0, job, f"not counted: duplicate of #{a} (same file name, date or size and amount)", "counted"),
        (d, "60002", 11000.0, job, f"not counted: duplicate of #{c} (same file name, date or size and amount)", "counted")]
    # a number that is the amount, a date or too short is no number: the date and amount then decide
    e = _invoice("C150 stmt.pdf", sup, 900, f"{y}-12-01", document_number="900.00")
    e2 = _invoice("C150 stmt again.pdf", sup, 900, f"{y}-12-01", document_number=f"01/12/{y}")
    e3 = _invoice("C150 stmt third.pdf", sup, 900, f"{y}-12-01", document_number="77")
    by = {x["id"]: x for x in analytics._drop_same_numbers(db.all_done_documents())}
    assert by[e2]["duplicate_of"] == e and by[e3]["duplicate_of"] == e and "duplicate_file" in by[e2]["flags"]
    assert analytics._reliable_number({"document_number": "INVOICE No. 60001"}) == "60001"
    assert analytics._reliable_number({"document_number": "SPI-123456"}) == "spi-123456"
    for bad in ("77", f"16/12/{y}", f"{y}-12-16", "none", "n/a", ""):
        assert analytics._reliable_number({"document_number": bad}) is None, bad
    assert analytics._reliable_number({"document_number": "11000.00", "net_amount": 11000.0}) is None
    assert analytics._reliable_number({"document_number": "11000", "net_amount": 9000.0}) == "11000"


def test_live_or_finished_by_the_latest_sheet_and_the_recent_invoices_with_the_before_after_report(admin, fresh_db):
    """Live: on the latest year's sheet with nothing billed yet (still to start, or started on costs), or with the
    sheet's cells short of the contract, or a supplier invoice in the last three months. Finished: absent from the
    latest sheet, or billed out but for a few per cent that next year's cells cover, with no recent invoice. The report
    lists every job the rules now place or label differently."""
    y = date.today().year
    old = (date.today() - timedelta(days=200)).isoformat()  # an invoice older than three months
    _record("C282", "New Rise (job 282)", "Harbour Homes", y + 1, 150000, 25)  # nothing billed, no invoice: live, Not started
    _billed("New Rise (job 282)", f"{y + 1}-02", 150000)  # next year's cells are projections
    _record("C285", "Oak Drive (job 285)", "Harbour Homes", y + 1, 200000, 25)  # nothing billed, invoices older than three months: live, started
    _billed("Oak Drive (job 285)", f"{y + 1}-03", 200000)
    _invoice("C285 a.pdf", "Membrane Supplies", 9000, old, "Oak Drive (job 285)")
    _record("C214", "Mill Lane (job 214)", "Riverside Developments", y, 100000, 25)  # 98% billed, not carried to next year's sheet, no recent invoice: finished
    _billed("Mill Lane (job 214)", f"{y - 1}-06", 98000)
    _billed("Mill Lane (job 214)", f"{y + 1}-01", 2000)
    _invoice("C214 a.pdf", "Membrane Supplies", 60000, f"{y - 1}-05-10", "Mill Lane (job 214)")
    _record("C155", "Old Yard (job 155)", "Riverside Developments", y - 1, 50000, 20)  # an old sheet only, 90% billed, no recent invoice: finished
    _billed("Old Yard (job 155)", f"{y - 1}-04", 45000)
    _invoice("C155 a.pdf", "Membrane Supplies", 30000, f"{y - 1}-03-10", "Old Yard (job 155)")
    _record("C290", "Harbour View (job 290)", "Harbour Homes", y + 1, 120000, 25)  # a third billed, nothing projected for the rest: live as before
    _billed("Harbour View (job 290)", f"{y - 1}-09", 40000)
    _record("C259", "Quay Side (job 259)", "Harbour Homes", y + 1, 160000, 25)  # part billed, next year's cells fill the rest, no recent invoice: live
    _billed("Quay Side (job 259)", f"{y - 1}-10", 100000)
    _billed("Quay Side (job 259)", f"{y + 1}-02", 60000)
    _invoice("C259 a.pdf", "Membrane Supplies", 50000, old, "Quay Side (job 259)")
    _record("C223", "Pier Road (job 223)", "Riverside Developments", y - 1, 90000, 25)  # fully billed, only a credit note in the last three months: finished
    _billed("Pier Road (job 223)", f"{y - 1}-08", 90000)
    _invoice("C223 a.pdf", "Membrane Supplies", 40000, f"{y - 1}-07-10", "Pier Road (job 223)")
    _invoice("C223 cn.pdf", "Membrane Supplies", 300, date.today().isoformat(), "Pier Road (job 223)", doc_type="credit_note", sign=-1)
    jobs.refresh()
    h = admin.get("/api/home").json()
    live = {j["code"]: j for j in h["jobs"]}
    finished = {j["code"]: j for j in h["finished"]}
    assert set(live) == {"C282", "C285", "C290", "C259"} and set(finished) == {"C214", "C155", "C223"}
    assert live["C282"]["status"] == "not_started" and live["C285"]["status"] == "green" and live["C285"]["cost"] == 9000
    assert "cannot be measured" in live["C285"]["sentence"]
    assert (live["C282"]["wih"], live["C285"]["wih"], live["C290"]["wih"], live["C259"]["wih"]) == (150000, 200000, 80000, 60000)
    assert h["tiles"]["work_in_hand"] == 150000 + 200000 + 80000 + 60000 and h["tiles"]["live_jobs"] == 4  # the finished ones count nothing
    assert finished["C223"]["cost"] == 39700  # the credit note counts in the cost, not as a recent invoice
    changes = admin.get("/api/admin/rule-changes").json()["jobs"]
    by = {r["code"]: r for r in changes}
    assert set(by) == {"C282", "C285", "C290", "C259", "C223"}  # C214 and C155 are finished under both rules, with the same label
    assert (by["C259"]["before"]["live"], by["C259"]["after"]["live"]) == (False, True)  # projections filled the contract: finished before, live now
    assert (by["C223"]["before"], by["C223"]["after"]) == ({"live": False, "status": "On track"}, {"live": False, "status": "Costs incomplete"})  # finished both ways: only the label moves
    assert (by["C282"]["before"], by["C282"]["after"]) == ({"live": False, "status": "On track"}, {"live": True, "status": "Not started"})
    assert (by["C285"]["before"], by["C285"]["after"]) == ({"live": False, "status": "On track"}, {"live": True, "status": "On track"})
    assert (by["C285"]["billed"], by["C285"]["cost"], by["C285"]["invoices"], by["C285"]["last_invoice_month"]) == (0.0, 9000, 1, old[:7])
    assert (by["C290"]["before"], by["C290"]["after"]) == ({"live": True, "status": "On track"}, {"live": True, "status": "Costs incomplete"})
    assert by["C290"]["sheet_cells_short_of_contract"] == 80000
    assert home.is_live({"sheet_year": y + 1, "contract": 100000, "billed_to_client": 0.0}, y + 1, f"{y}-09")
    assert home.is_live({"sheet_year": y + 1, "contract": 100000, "billed_to_client": 98000.0}, y + 1, f"{y}-09")  # on the latest sheet, short by more than a euro
    assert not home.is_live({"sheet_year": y + 1, "contract": 100000, "billed_to_client": 99999.5}, y + 1, f"{y}-09")  # within a euro: billed out
    assert not home.is_live({"sheet_year": y - 1, "contract": 50000, "billed_to_client": 45000.0}, y + 1, f"{y}-09")  # off the latest sheet, no recent invoice
    assert home.is_live({"sheet_year": y - 1, "contract": 50000, "billed_to_client": 50000.0, "last_invoice_month": f"{y}-10"}, y + 1, f"{y}-09")


def test_invoices_with_no_job_reference_wait_for_a_person_and_count_nowhere(admin, fresh_db):
    """An invoice that names no job and no client is not guessed onto a job: it sits in its own group of the inbox
    ("Waiting for <the owner>", count and total), with no job suggested, and counts in no job's costs, no overhead and
    no tile but the month's "not on a job yet" part until a person sets the job. An overhead is filed, not waiting. A job set by hand is never changed by the
    app, not by a reference found later in the text and not by a split."""
    year, this_month = date.today().year, date.today().strftime("%Y-%m")
    _record("C270", "Oak Drive 1.01 (job 270)", "Harbour Homes", year, 100000, 25)
    _record("C238", "Elm Court (job 238)", "Harbour Homes", year, 100000, 25)
    on_job = _invoice("C270 a.pdf", "Membrane Supplies", 1000, f"{this_month}-02")
    w1 = _invoice("delivery a.pdf", "Membrane Supplies", 700, f"{this_month}-03")
    w2 = _invoice("delivery b.pdf", "Gutter Parts", 300, f"{this_month}-04", doc_type="credit_note", sign=-1)
    fuel = _invoice("fuel.pdf", "Nowhere Fuels", 50, f"{this_month}-05", None, "overhead", overhead_group="Vehicles & fuel")
    jobs.refresh()
    inbox = admin.get("/api/home/inbox").json()
    assert inbox["count"] == 2 and inbox["waiting"] == {"count": 2, "total": 400.0}
    items = {i["id"]: i for i in inbox["items"]}
    assert items[w1]["kind"] == "waiting" and items[w1]["options"] == [] and items[w1]["suggested"] is None and items[w1]["amount"] == 700
    assert items[w1]["question"] == f"Membrane Supplies invoice delivery a, 3 {date.today():%b %Y}. It names no job. Which job is it for?"
    assert items[w2]["kind"] == "waiting" and items[w2]["amount"] == -300 and items[w2]["question"].startswith("Gutter Parts credit note")
    h = admin.get("/api/home").json()
    assert (h["tiles"]["spent"], h["tiles"]["spent_overheads"], h["tiles"]["spent_not_on_job"], h["tiles"]["decisions"]) == (1050 + 400, 50, 400, 2)  # everything spent: the two waiting are the third part
    assert h["overheads"]["total"] == 50
    month = admin.get(f"/api/home/invoices?from={this_month}-01&to={date.today().isoformat()}&explain=1").json()
    assert {r["id"] for r in month["rows"]} == {on_job, fuel}
    assert {x["id"]: x["why"] for x in month["left_out"]} == {w1: "names no job and no client: waiting for a person to set the job, counted nowhere until then", w2: "names no job and no client: waiting for a person to set the job, counted nowhere until then"}
    assert admin.get("/api/home/job?ref=C270").json()["cost"] == 1000
    # set by hand: on the job, out of the group
    r = admin.patch(f"/api/documents/{w1}", json={"project": "Oak Drive 1.01 (job 270)"})
    assert r.status_code == 200 and r.json()["overridden"] == 1
    jobs.refresh()
    assert admin.get("/api/home/inbox").json()["waiting"] == {"count": 1, "total": -300.0}
    assert admin.get("/api/home/job?ref=C270").json()["cost"] == 1700
    # a reference to another job found later, and a split naming another site, never move it
    db.set_text_refs(w1, "C238 Elm Court", site_split=[{"site": "Elm Court", "amount": 500}, {"site": "Oak Drive", "amount": 200}])
    jobs.refresh()
    assert admin.get("/api/home/job?ref=C270").json()["cost"] == 1700 and admin.get("/api/home/job?ref=C238").json()["cost"] == 0
    assert db.get_document(w1)["project"] == "Oak Drive 1.01 (job 270)"


def test_a_job_whose_cost_rests_on_a_sites_name_alone_reads_check_costs_and_is_never_at_risk(admin, fresh_db):
    """More than a tenth of the cost on the job by its site's full name alone (no C-number, no approved alias, no hand
    link): "Check costs" in place of any verdict, no forecast margin, not counted at risk; the share and the threshold
    are the settings'; the rule-changes report lists the job with the label it read before."""
    from app import analytics, settings
    _record("C301", "Booth Row (job 301)", "Harbour Homes", 2026, 100000, 25)
    _record("C303", "St Fintan's Lodge (job 303)", "Harbour Homes", 2026, 100000, 25)
    _billed("Booth Row (job 301)", "2026-03", 20000); _billed("St Fintan's Lodge (job 303)", "2026-03", 20000)
    settings.set_many({jobs.ALIAS_KEY: '{"303": "St Fintas Lodge"}'})
    by_number = _invoice("C301 a.pdf", "Membrane Supplies", 5000, "2026-04-02")
    by_hand = _invoice("note b.pdf", "Membrane Supplies", 3000, "2026-04-03")
    db.update_document(by_hand, {"project": "Booth Row (job 301)"}, {})
    by_name = _invoice("delivery c.pdf", "Membrane Supplies", 2000, "2026-04-04", project="Booth Row")  # the reader's own words for the site
    by_alias = _invoice("delivery d.pdf", "Membrane Supplies", 4000, "2026-04-05", project="St Fintas Lodge")
    jobs.refresh()
    docs = db.all_done_documents()
    hows = {i: (name, how) for i, (name, how, _c) in jobs.link_how(docs).items()}
    assert hows[by_number] == ("Booth Row (job 301)", "number") and hows[by_hand] == ("Booth Row (job 301)", "hand")
    assert hows[by_name] == ("Booth Row (job 301)", "name") and hows[by_alias] == ("St Fintan's Lodge (job 303)", "alias")
    rows = {pj["name"]: pj for c in analytics.clients(docs, None, None) for pj in c["jobs"]}
    assert rows["Booth Row (job 301)"]["paid_out_to_date"] == 10000.0 and rows["Booth Row (job 301)"]["name_only_cost"] == 2000.0
    assert rows["St Fintan's Lodge (job 303)"]["name_only_cost"] == 0.0
    h = admin.get("/api/home").json()
    card = {j["full_name"]: j for j in h["jobs"]}
    booth, lodge = card["Booth Row (job 301)"], card["St Fintan's Lodge (job 303)"]
    assert (booth["status"], booth["label"], booth["name_only_share"], booth["margin"], booth["sentence"]) == ("check", "Check costs", 20.0, None, "Some invoices may belong to another job.")
    assert booth["spent_pct"] == round(10000 / 75000 * 100, 2) and booth["name_only_cost"] == 2000.0
    assert lodge["status"] != "check" and lodge["name_only_share"] == 0.0
    assert h["tiles"]["at_risk"] == 0 and h["tiles"]["check"] == 1
    page = admin.get("/api/home/job?ref=C301").json()
    assert page["status"] == "check" and page["name_only_cost"] == 2000.0 and page["margin"] is None
    report = admin.get("/api/admin/rule-changes").json()["check_costs"]
    assert [(r["job"], r["before"], r["after"], r["name_only_share"], r["live"]) for r in report] == [("Booth Row (job 301)", "On track", "Check costs", 20.0, True)]
    # the threshold is a setting: at a quarter the job reads as its figures say
    assert admin.put("/api/admin/settings", json={"status_name_only": 25}).status_code == 200
    h = admin.get("/api/home").json()
    assert {j["full_name"]: j["status"] for j in h["jobs"]}["Booth Row (job 301)"] == "green" and h["tiles"]["check"] == 0
    admin.put("/api/admin/settings", json={"status_name_only": 10})
    # a split's parts: a part that says how it names its job keeps it; a part from an earlier pass (no "how") is a name match unless its site carries the C-number
    jd = jobs.directory(docs)
    d = {"id": 999, "name": "sheet.pdf", "treatment": "expense", "net_amount": 3000.0, "site_split": [
        {"site": "Booth Row (job 301)", "amount": 1000.0, "job": "301", "how": "number"}, {"site": "Booth Row (job 301)", "amount": 1000.0, "job": "301"},
        {"site": "C303 Lodge", "amount": 1000.0, "job": "303"}]}
    assert [p["_how"] for p in analytics._site_parts(d, jd)] == ["number", "name", "number"]


def test_every_home_figure_matches_the_list_it_opens(admin, fresh_db):
    """The Home layout's figures and their lists: "Left to bill" (part billed and not started billing) is the live
    jobs' sum; the status counts add up to the live total; "Jobs at risk" counts the confirmed over-budget jobs only;
    "Costs not on a job" is the count and value of the unplaced list (a client's bucket and no client alike); the
    biggest amounts left to bill are the top five; the client rows are the cards' sums; the footer has the last sync
    and the billing note."""
    from app import analytics
    _record("C301", "Booth Row (job 301)", "Harbour Homes", 2026, 100000, 25)
    _record("C302", "Andrew Park (job 302)", "Harbour Homes", 2026, 80000, 25)
    _record("C303", "St Fintan's Lodge (job 303)", "Riverside Developments", 2026, 60000, 25)
    _billed("Booth Row (job 301)", "2026-03", 40000); _billed("St Fintan's Lodge (job 303)", "2026-03", 10000)
    _invoice("C301 a.pdf", "Membrane Supplies", 90000, "2026-04-02")  # over budget, confirmed
    _invoice("C302 b.pdf", "Membrane Supplies", 1000, "2026-04-03")  # nothing billed yet: on track by its figures, not started billing
    on_bucket = _invoice("c.pdf", "Membrane Supplies", 700, "2026-04-04")
    db.update_document(on_bucket, {"client": "Harbour Homes", "project": None}, {})
    _invoice("d.pdf", "Gutter Parts", 300, "2026-04-05")  # no job, no client: waiting
    _invoice("fuel.pdf", "Nowhere Fuels", 50, "2026-04-06", category="overhead", overhead_group="Vehicles & fuel")  # an overhead on no job is filed, not unplaced
    run = db.start_run("local", None, "Box", False, "manual")
    db.update_run(run, status="done", finished_at=db.now_iso(), total=0, processed=0, skipped=0, errors=0, removed=0)
    jobs.refresh()
    h = admin.get("/api/home").json()
    t = h["tiles"]
    live = h["jobs"]
    assert len(live) == 3 and sum(t["by_status"].values()) == len(live) and t["by_status"]["red"] == 1 and t["at_risk"] == 1
    assert t["left_to_bill"]["total"] == round(sum(j["wih"] for j in live), 2) == 60000 + 80000 + 50000
    assert (t["left_to_bill"]["part_billed"], t["left_to_bill"]["part_billed_jobs"]) == (110000.0, 2) and (t["left_to_bill"]["not_started"], t["left_to_bill"]["not_started_jobs"]) == (80000.0, 1)
    assert t["left_to_bill"]["part_billed"] + t["left_to_bill"]["not_started"] == t["left_to_bill"]["total"]
    unplaced = admin.get("/api/home/invoices?unplaced=1").json()
    assert (t["not_on_job"]["count"] + t["not_on_job"]["bucket_count"], round(t["not_on_job"]["total"] + t["not_on_job"]["bucket_total"], 2)) == (unplaced["count"], unplaced["total"]) == (2, 1000.0)
    assert {(r["supplier"], r["client"]) for r in unplaced["rows"]} == {("Membrane Supplies", "Harbour Homes"), ("Gutter Parts", None)}
    spent = admin.get("/api/home/invoices?everything=1").json()  # the tile's own period (none here: all time)
    assert t["spent"] == spent["total"] and round(t["spent_jobs"] + t["spent_overheads"] + t["spent_not_on_job"], 2) == spent["total"]
    top = h["top_left_to_bill"]
    assert [j["full_name"] for j in top] == [j["full_name"] for j in sorted(live, key=lambda j: -j["wih"])][:5] and top[0]["wih"] == 80000
    rows = {c["client"]: c for c in h["clients"]}
    assert rows["Harbour Homes"] == {"client": "Harbour Homes", "live_jobs": 2, "contract": 180000.0, "left_to_bill": 140000.0, "cost": 91000.0, "worst": 0}
    assert rows["Riverside Developments"]["live_jobs"] == 1 and rows["Riverside Developments"]["left_to_bill"] == 50000.0 and [c["client"] for c in h["clients"]] == ["Harbour Homes", "Riverside Developments"]
    assert h["last_sync"] == db.last_sync_at() and h["last_sync"] and h["billing_note"].startswith("Billing counted up to the end of ")
    assert h["tiles"]["labels"]["check"] == "Check costs"


def test_the_costs_not_on_a_job_tile_follows_the_period_and_agrees_with_the_ledger_row_the_badge_and_the_lists(admin, fresh_db):
    """"Costs not on a job" within the period: the main figure is the costs with no job and no client (the full
    ledger's "costs not on a job" row without its overheads), the second line the costs whose client is known and job
    is not; each opens exactly its invoices with the same total; the menu badge is the two counts together; the inbox
    returns every item with the period's count, the older ones kept."""
    from app import analytics
    today = date.today()
    frm, to = (today - timedelta(days=365)).isoformat(), today.isoformat()
    recent, old = (today - timedelta(days=30)).isoformat(), (today - timedelta(days=700)).isoformat()
    _record("C301", "Booth Row (job 301)", "Harbour Homes", today.year, 100000, 25)
    _invoice("C301 a.pdf", "Membrane Supplies", 5000, recent)
    _invoice("b.pdf", "Gutter Parts", 300, recent)  # no job, no client, within the period
    _invoice("c.pdf", "Gutter Parts", 400, old)  # the same, before it
    for name, net, when in (("d.pdf", 700, recent), ("e.pdf", 900, old)):  # the client known, the job not
        i = _invoice(name, "Membrane Supplies", net, when)
        db.update_document(i, {"client": "Harbour Homes", "project": None}, {})
    _invoice("fuel.pdf", "Nowhere Fuels", 50, recent, category="overhead", overhead_group="Vehicles & fuel")  # an overhead on no job: filed, never "not on a job"
    jobs.refresh()
    h = admin.get(f"/api/home?from={frm}&to={to}").json()
    t = h["tiles"]["not_on_job"]
    assert t == {"count": 1, "total": 300.0, "bucket_count": 1, "bucket_total": 700.0} and h["inbox_count"] == 2 and h["tiles"]["decisions"] == 2
    ledger = next(pj for c in analytics.clients(db.all_done_documents(), frm, to) for pj in c["jobs"] if pj["name"] == jobs.NO_PROJECT)
    assert round(ledger["expenses"] - ledger["overheads"], 2) == t["total"] == 300.0 and ledger["overheads"] == 50.0
    waiting = admin.get(f"/api/home/invoices?from={frm}&to={to}&waiting=1").json()
    bucket = admin.get(f"/api/home/invoices?from={frm}&to={to}&bucket=1").json()
    assert (waiting["count"], waiting["total"], [r["supplier"] for r in waiting["rows"]], waiting["rows"][0]["client"]) == (1, 300.0, ["Gutter Parts"], None)
    assert (bucket["count"], bucket["total"], bucket["rows"][0]["client"]) == (1, 700.0, "Harbour Homes")
    inbox = admin.get(f"/api/home/inbox?from={frm}&to={to}").json()
    assert inbox["count"] == 2 == t["count"] + t["bucket_count"] and inbox["older"] == 2 and len(inbox["items"]) == 4 and inbox["not_on_job"] == t
    assert {i["supplier"] for i in inbox["items"] if i["date"] < frm} == {"Gutter Parts", "Membrane Supplies"}  # the older ones are returned, the page puts them behind a link
    # all time, the two older ones count too; the ledger's row agrees again
    h = admin.get("/api/home").json()
    assert h["tiles"]["not_on_job"] == {"count": 2, "total": 700.0, "bucket_count": 2, "bucket_total": 1600.0} and h["inbox_count"] == 4
    ledger = next(pj for c in analytics.clients(db.all_done_documents(), None, None) for pj in c["jobs"] if pj["name"] == jobs.NO_PROJECT)
    assert round(ledger["expenses"] - ledger["overheads"], 2) == 700.0 and admin.get("/api/home/inbox").json()["count"] == 4


def test_a_document_marked_not_a_trading_cost_counts_nowhere_until_the_mark_is_cleared(admin, fresh_db):
    """A cost that is not the business trading (a property bought at auction) is marked by hand on any document: it
    stays on file with its figures and counts in no total, not the job's cost, not the month, not the ledger, and
    the admin's explain names it. The mark survives a sync (overridden). Cleared by hand, the document counts again."""
    year, this_month = date.today().year, date.today().strftime("%Y-%m")
    name = "Booth Row (job 301)"
    _record("C301", name, "Harbour Homes", year, 100000, 25)
    _invoice("C301 a.pdf", "Membrane Supplies", 1000, f"{this_month}-02")
    auction = _invoice("C301 auction.pdf", "Auction House", 250000, f"{this_month}-03")
    jobs.refresh()
    assert home.invoices(db.cached_done_documents(), None, None, job=name)["total"] == 251000
    r = admin.patch(f"/api/documents/{auction}", json={"not_trading": True})
    assert r.status_code == 200 and (r.json()["not_trading"], r.json()["overridden"]) == (1, 1)
    docs = db.cached_done_documents()
    assert home.invoices(docs, None, None, job=name)["total"] == 1000
    assert analytics.job_detail(docs, name, None, None)["all_time"]["expenses"] == 1000
    h = admin.get("/api/home").json()
    assert (h["tiles"]["spent"], h["tiles"]["spent_jobs"]) == (1000, 1000)
    assert next(j for j in h["jobs"] if j["full_name"] == name)["cost"] == 1000
    assert all(i["id"] != auction for i in admin.get("/api/home/inbox").json()["items"])  # decided by hand: nothing to ask
    left = {x["id"]: x["why"] for x in admin.get(f"/api/home/invoices?from={this_month}-01&to={date.today().isoformat()}&explain=1").json()["left_out"]}
    assert left[auction] == "marked by hand as not a trading cost: counts nowhere"
    row = db.get_document(auction)
    assert (row["not_trading"], row["net_amount"], row["treatment"]) == (1, 250000, "expense")  # on file with its figures, counted nowhere
    assert admin.patch(f"/api/documents/{auction}", json={"not_trading": False}).json()["not_trading"] == 0
    assert home.invoices(db.cached_done_documents(), None, None, job=name)["total"] == 251000


def test_every_period_moves_the_cost_tiles_the_lists_and_the_badge_together_and_leaves_today_alone(admin, fresh_db):
    """The Period selector changes the costs only: "Spent" (its three parts) equals the list it opens, "Costs not on
    a job" its lists, and the badge the inbox's count, for this month, the last 12 months, all time and chosen dates;
    "Left to bill", "Jobs at risk", the status counts, the biggest amounts left to bill and the clients are the same
    whatever the period. "All time" begins at the start year in Admin, which the page names."""
    today = date.today()
    year, this_month = today.year, today.strftime("%Y-%m")
    name = "Booth Row (job 301)"
    _record("C301", name, "Harbour Homes", year, 100000, 25)
    _billed(name, f"{year - 1}-11", 30000)
    ago = lambda days: (today - timedelta(days=days)).isoformat()  # noqa: E731
    _invoice("C301 a.pdf", "Membrane Supplies", 1000, f"{this_month}-01")  # this month
    _invoice("C301 b.pdf", "Membrane Supplies", 2000, ago(200))  # within the last 12 months
    _invoice("C301 c.pdf", "Membrane Supplies", 4000, ago(400))  # before them
    _invoice("C301 d.pdf", "Membrane Supplies", 1500, f"{year - 3}-06-01")  # years ago
    _invoice("delivery a.pdf", "Gutter Parts", 700, f"{this_month}-01")  # no job, no client: waiting
    _invoice("delivery b.pdf", "Gutter Parts", 300, ago(400))
    bucket = _invoice("delivery c.pdf", "Membrane Supplies", 500, ago(200))  # client known, job not
    assert admin.patch(f"/api/documents/{bucket}", json={"client": "Harbour Homes"}).status_code == 200
    jobs.refresh()
    periods = {"month": (f"{this_month}-01", today.isoformat()), "last12": (ago(365), today.isoformat()), "all": (None, None), "custom": (ago(401), today.isoformat())}
    expected = {"month": (1700, 1000, 0, 700), "last12": (4200, 3000, 0, 1200), "all": (10000, 8500, 0, 1500), "custom": (8500, 7000, 0, 1500)}
    todays = []
    this_year_unplaced = admin.get(f"/api/home/invoices?from={year}-01-01&to={year}-12-31&unplaced=1").json()
    this_years_badge = admin.get(f"/api/home/months?year={year}").json()["not_on_job_count"]  # the "Costs with no job yet" tile's count
    assert this_years_badge == this_year_unplaced["count"] == 1 + (1 if ago(200)[:4] == str(year) else 0)
    for key, (f, t) in periods.items():
        q = "&".join(p for p in (f"from={f}" if f else "", f"to={t}" if t else "") if p)
        h = admin.get(f"/api/home?{q}").json()
        tiles = h["tiles"]
        assert (tiles["spent"], tiles["spent_jobs"], tiles["spent_overheads"], tiles["spent_not_on_job"]) == expected[key], key
        every = admin.get(f"/api/home/invoices?{q}&everything=1").json()
        assert (every["total"], every["jobs"], every["overheads"], every["not_on_job"]) == expected[key] and round(sum(r["amount"] for r in every["rows"]), 2) == every["total"], key
        waiting = admin.get(f"/api/home/invoices?{q}&waiting=1").json()
        in_bucket = admin.get(f"/api/home/invoices?{q}&bucket=1").json()
        assert (tiles["not_on_job"]["total"], tiles["not_on_job"]["count"]) == (waiting["total"], waiting["count"]), key
        assert (tiles["not_on_job"]["bucket_total"], tiles["not_on_job"]["bucket_count"]) == (in_bucket["total"], in_bucket["count"]), key
        assert tiles["not_on_job"]["total"] + tiles["not_on_job"]["bucket_total"] == tiles["spent_not_on_job"], key
        inbox = admin.get(f"/api/home/inbox?{q}").json()
        assert h["inbox_count"] == tiles["decisions"] == inbox["count"] == waiting["count"] + in_bucket["count"] == len(h["inbox"]), key
        assert h["badge_count"] == this_years_badge, key  # the menu badge: this year's count whatever the period
        todays.append((tiles["left_to_bill"], tiles["at_risk"], tiles["watch"], tiles["check"], tiles["by_status"], h["top_left_to_bill"], h["clients"], [j["full_name"] for j in h["jobs"]]))
    assert all(t == todays[0] for t in todays) and todays[0][0]["total"] == 70000 and todays[0][5][0]["wih"] == 70000
    assert h["start_year"] is None
    try:  # the start year in Admin: the costs begin there, and the page names it for "All time"
        assert admin.put("/api/admin/settings", json={"read_from_year": year - 2}).status_code == 200
        h = admin.get("/api/home").json()
        assert h["start_year"] == year - 2 and h["tiles"]["spent"] == 10000 - 1500 == admin.get("/api/home/invoices?everything=1").json()["total"]
    finally:
        admin.put("/api/admin/settings", json={"read_from_year": 0})


def test_spent_each_month_adds_up_to_the_years_spent_figure_and_names_the_invoices_that_stand_out(admin, fresh_db):
    """Home's chart: the twelve months' totals add up to the year's "Spent" figure (the one query behind the tile and
    its list), each month's three parts to its total and to the lists they open, the costs not on a job yet to the
    unplaced list; a single invoice over a fifth of a month's spending is named under the month and a smaller one is
    not; the year selector offers the years with costs and no other."""
    year = date.today().year
    _record("C301", "Booth Row (job 301)", "Harbour Homes", year, 100000, 25)
    _billed("Booth Row (job 301)", f"{year}-02", 30000)
    _invoice("C301 a.pdf", "Membrane Supplies", 1000, f"{year}-01-05")
    _invoice("C301 b.pdf", "Membrane Supplies", 2000, f"{year}-01-20")
    _invoice("C301 c.pdf", "Membrane Supplies", 600, f"{year}-01-25")  # under a fifth of January: not named
    _invoice("fuel.pdf", "Nowhere Fuels", 400, f"{year}-01-28", category="overhead", overhead_group="Vehicles & fuel")
    _invoice("delivery a.pdf", "Gutter Parts", 700, f"{year}-03-02")  # no job, no client
    bucket = _invoice("delivery b.pdf", "Membrane Supplies", 500, f"{year}-03-09")  # client known, job not
    db.update_document(bucket, {"client": "Harbour Homes", "project": None}, {})
    _invoice("C301 credit.pdf", "Membrane Supplies", 300, f"{year}-03-15", doc_type="credit_note", sign=-1)
    _invoice("C301 old.pdf", "Membrane Supplies", 900, f"{year - 2}-06-01")  # another year
    jobs.refresh()
    m = admin.get(f"/api/home/months?year={year}").json()
    spent = admin.get(f"/api/home/invoices?from={year}-01-01&to={year}-12-31&everything=1").json()
    tile = admin.get(f"/api/home?from={year}-01-01&to={year}-12-31").json()["tiles"]
    assert m["total"] == spent["total"] == tile["spent"] == round(sum(x["total"] for x in m["months"]), 2) == 1000 + 2000 + 600 + 400 + 700 + 500 - 300
    assert (m["jobs"], m["overheads"], m["not_on_job"]) == (3300, 400, 1200) == (tile["spent_jobs"], tile["spent_overheads"], tile["spent_not_on_job"])
    assert (m["jobs"], m["overheads"], m["not_on_job"]) == tuple(round(sum(x[k] for x in m["months"]), 2) for k in ("jobs", "overheads", "not_on_job"))
    assert len(m["months"]) == 12 and all(round(x["jobs"] + x["overheads"] + x["not_on_job"], 2) == x["total"] for x in m["months"])
    jan, mar = m["months"][0], m["months"][2]
    assert (jan["total"], jan["jobs"], jan["overheads"], jan["count"]) == (4000, 3600, 400, 4) and (mar["total"], mar["jobs"], mar["not_on_job"], mar["count"]) == (900, -300, 1200, 3)
    for x, (f, t) in ((jan, (f"{year}-01-01", f"{year}-01-31")), (mar, (f"{year}-03-01", f"{year}-03-31"))):  # each figure opens exactly its invoices
        every = admin.get(f"/api/home/invoices?from={f}&to={t}&everything=1").json()
        assert (every["total"], every["count"]) == (x["total"], x["count"])
        assert admin.get(f"/api/home/invoices?from={f}&to={t}&on_jobs=1").json()["total"] == x["jobs"]
        assert admin.get(f"/api/home/invoices?from={f}&to={t}&overheads=1").json()["total"] == x["overheads"]
        assert admin.get(f"/api/home/invoices?from={f}&to={t}&unplaced=1").json()["total"] == x["not_on_job"]
    unplaced = admin.get(f"/api/home/invoices?from={year}-01-01&to={year}-12-31&unplaced=1").json()
    assert (unplaced["total"], unplaced["count"]) == (m["not_on_job"], m["not_on_job_count"]) == (1200, 2)
    assert [(n["supplier"], n["amount"], n["share"], n["job"]) for n in jan["notable"]] == [("Membrane Supplies", 2000.0, 50.0, "Booth Row"), ("Membrane Supplies", 1000.0, 25.0, "Booth Row")]
    assert len(mar["notable"]) == 3 and m["months"][5]["total"] == 0 and m["months"][5]["notable"] == []
    assert m["years"] == [year - 2, year]
    old = admin.get(f"/api/home/months?year={year - 2}").json()
    assert old["total"] == old["months"][5]["total"] == 900 and old["years"] == m["years"]
    assert admin.get("/api/home/months?year=1999").status_code == 422


def test_a_state_set_by_hand_wins_over_the_rule_and_the_check_if_finished_list(admin, fresh_db):
    """An admin sets a job Live, Finished or Automatic. A hand-set state always wins over the rule, is written to the
    audit log with who and when, and survives the directory being rebuilt. A job the rule finished with money still to
    bill reads "Finished?" with the unbilled amount and sits on the "Check if finished" list, as does a live job that is
    billed out; a job set by hand is not listed. Left to bill counts live jobs only, so setting a job Live adds its
    unbilled amount."""
    y = date.today().year
    _record("C155", "Old Yard (job 155)", "Riverside Developments", y - 1, 50000, 20)  # old sheet, 90% billed, no recent invoice: finished by the rule, "Finished?"
    _billed("Old Yard (job 155)", f"{y - 1}-04", 45000)
    _record("C214", "Mill Lane (job 214)", "Riverside Developments", y - 1, 100000, 25)  # billed out: "Finished"
    _billed("Mill Lane (job 214)", f"{y - 1}-06", 100000)
    _record("C290", "Harbour View (job 290)", "Harbour Homes", y + 1, 120000, 25)  # a third billed on the latest sheet: live by the rule
    _billed("Harbour View (job 290)", f"{y - 1}-09", 40000)
    _record("C223", "Pier Road (job 223)", "Harbour Homes", y - 1, 90000, 25)  # billed out, but an invoice today: live by the rule, on the check list
    _billed("Pier Road (job 223)", f"{y - 1}-08", 90000)
    _invoice("C223 a.pdf", "Membrane Supplies", 400, date.today().isoformat(), "Pier Road (job 223)")
    jobs.refresh()
    h = admin.get("/api/home").json()
    live, finished = {j["code"]: j for j in h["jobs"]}, {j["code"]: j for j in h["finished"]}
    assert set(live) == {"C290", "C223"} and set(finished) == {"C155", "C214"}
    assert (finished["C155"]["finished_label"], finished["C155"]["unbilled"], finished["C155"]["state"], finished["C155"]["live"]) == ("Finished?", 5000, "automatic", False)
    assert (finished["C214"]["finished_label"], finished["C214"]["unbilled"], finished["C214"]["fully_billed"]) == ("Finished", 0, True)
    assert (live["C290"]["live"], live["C290"]["state"], live["C290"]["finished_label"], live["C223"]["fully_billed"]) == (True, "automatic", None, True)
    check = h["check_finished"]
    assert [(c["code"], c["unbilled"], c["why"]) for c in check["not_billed"]] == [("C155", 5000, "Not fully billed")] and check["unbilled_total"] == 5000
    assert [(c["code"], c["last_invoice"], c["why"]) for c in check["still_live"]] == [("C223", date.today().isoformat(), "Recent supplier invoice")] and check["count"] == 2
    assert h["tiles"]["left_to_bill"]["total"] == 80000 and h["tiles"]["live_jobs"] == 2
    # set by hand: Live adds the unbilled amount to Left to bill and takes the job off the list
    r = admin.put("/api/admin/job-state", json={"ref": "C155", "state": "live"})
    assert r.status_code == 200 and r.json()["states"] == {"155": "live"}
    h = admin.get("/api/home").json()
    live = {j["code"]: j for j in h["jobs"]}
    assert live["C155"]["state"] == "live" and live["C155"]["wih"] == 5000 and h["tiles"]["left_to_bill"]["total"] == 85000 and h["tiles"]["live_jobs"] == 3
    assert (h["check_finished"]["not_billed"], [c["code"] for c in h["check_finished"]["still_live"]], h["check_finished"]["count"]) == ([], ["C223"], 1)
    page = admin.get("/api/home/job?ref=C155").json()
    assert (page["live"], page["state"], page["unbilled"], page["finished_label"]) == (True, "live", 5000, None)
    rows = db.audit_rows(action="job_state")
    assert rows and (rows[0]["target"], rows[0]["details"], rows[0]["actor"]) == ("C155", "live", "Admin") and rows[0]["at"]  # the built-in admin signs as "Admin"
    jobs.refresh()  # the directory rebuilt, as a sync does: the state is kept
    assert "C155" in {j["code"] for j in admin.get("/api/home").json()["jobs"]}
    # Finished by hand: reads "Finished" (not "Finished?") though money is unbilled, and is not on the list; Left to bill drops it
    assert admin.put("/api/admin/job-state", json={"ref": "Harbour View (job 290)", "state": "finished"}).status_code == 200
    h = admin.get("/api/home").json()
    finished = {j["code"]: j for j in h["finished"]}
    assert (finished["C290"]["finished_label"], finished["C290"]["state"], finished["C290"]["unbilled"]) == ("Finished", "finished", 80000)
    assert h["check_finished"]["count"] == 1 and h["check_finished"]["not_billed"] == [] and h["tiles"]["left_to_bill"]["total"] == 5000
    page = admin.get("/api/home/job?ref=C290").json()
    assert (page["live"], page["state"], page["finished_label"]) == (False, "finished", "Finished")
    # back to Automatic: the rule decides again
    assert admin.put("/api/admin/job-state", json={"ref": "C290", "state": "automatic"}).status_code == 200
    assert admin.put("/api/admin/job-state", json={"ref": "C155", "state": "automatic"}).status_code == 200
    h = admin.get("/api/home").json()
    assert {j["code"] for j in h["jobs"]} == {"C290", "C223"} and h["tiles"]["left_to_bill"]["total"] == 80000 and home.job_states() == {}
    assert admin.put("/api/admin/job-state", json={"ref": "C290", "state": "maybe"}).status_code == 422
    assert len(db.audit_rows(action="job_state")) == 4
    # a job short of the contract by less than the setting (€100 unless changed) is billed out: "Finished", off the list; the setting moves it
    _record("C156", "Old Mill (job 156)", "Riverside Developments", y - 1, 50000, 20)
    _billed("Old Mill (job 156)", f"{y - 1}-04", 49950)
    jobs.refresh()
    h = admin.get("/api/home").json()
    finished = {j["code"]: j for j in h["finished"]}
    assert (finished["C156"]["finished_label"], finished["C156"]["fully_billed"], finished["C156"]["unbilled"]) == ("Finished", True, 50) and [c["code"] for c in h["check_finished"]["not_billed"]] == ["C155"]
    try:
        assert admin.put("/api/admin/settings", json={"finished_short_eur": 20}).status_code == 200
        h = admin.get("/api/home").json()
        finished = {j["code"]: j for j in h["finished"]}
        assert finished["C156"]["finished_label"] == "Finished?" and [c["code"] for c in h["check_finished"]["not_billed"]] == ["C155", "C156"] and h["check_finished"]["unbilled_total"] == 5050
    finally:
        admin.put("/api/admin/settings", json={"finished_short_eur": 100})


def test_every_job_has_the_same_live_state_and_label_on_home_its_client_page_its_job_page_and_its_report(admin, fresh_db):
    """One computation behind every page: for each job, Home's card (the client page reads the same cards), the job
    page and the PDF report agree on live or finished, the state, the label shown and the unbilled amount."""
    y = date.today().year
    old = (date.today() - timedelta(days=200)).isoformat()
    _record("C254", "Oak Drive (job 254)", "Harbour Homes", y, 300000, 25)  # live: on the latest sheet, part billed, a cost
    _billed("Oak Drive (job 254)", f"{y}-03", 120000)
    _invoice("C254 a.pdf", "Membrane Supplies", 50000, f"{y}-03-10", "Oak Drive (job 254)")
    _record("C270", "Elm Court (job 270)", "Harbour Homes", y, 900000, 25)  # live, over budget
    _billed("Elm Court (job 270)", f"{y}-02", 100000)
    _invoice("C270 a.pdf", "Membrane Supplies", 700000, f"{y}-02-10", "Elm Court (job 270)")
    _record("C281", "Mill Lane (job 281)", "Riverside Developments", y, 200000, 25)  # live, nothing billed: Not started
    _record("C242", "Booth Row (job 242)", "Riverside Developments", y, 150000, 25)  # live, billed, no cost: Costs being checked
    _billed("Booth Row (job 242)", f"{y}-01", 60000)
    _record("C278", "Andrew Park (job 278)", "Oakfield Developments", y - 1, 80000, 25)  # off the latest sheet, a recent invoice: live
    _billed("Andrew Park (job 278)", f"{y - 1}-06", 80000)
    _invoice("C278 a.pdf", "Membrane Supplies", 2000, date.today().isoformat(), "Andrew Park (job 278)")
    _record("C155", "Old Yard (job 155)", "Riverside Developments", y - 1, 50000, 20)  # finished by the rule, short: Finished?
    _billed("Old Yard (job 155)", f"{y - 1}-04", 45000)
    _invoice("C155 a.pdf", "Membrane Supplies", 30000, old, "Old Yard (job 155)")
    _record("C214", "Elm Rise (job 214)", "Riverside Developments", y - 1, 100000, 25)  # billed out: Finished
    _billed("Elm Rise (job 214)", f"{y - 1}-06", 100000)
    jobs.refresh()
    assert admin.put("/api/admin/job-state", json={"ref": "C214", "state": "live"}).status_code == 200  # one set by hand
    h = admin.get("/api/home").json()
    cards = h["jobs"] + h["finished"]
    assert {c["code"] for c in h["jobs"]} == {"C254", "C270", "C281", "C242", "C278", "C214"} and {c["code"] for c in h["finished"]} == {"C155"}
    assert {c["code"]: c["shown_as"] for c in cards} == {"C254": "On track", "C270": "Over budget", "C281": "Not started", "C242": "Costs being checked", "C278": "Costs being checked", "C214": "Costs being checked", "C155": "Finished?"}
    for c in cards:
        page = admin.get(f"/api/home/job?ref={c['code']}").json()
        for k in ("live", "state", "shown_as", "status", "label", "finished_label", "fully_billed", "unbilled", "contract", "billed", "cost", "last_invoice", "wih"):
            assert page[k] == c[k], (c["code"], k, page[k], c[k])
        pdf = admin.get(f"/api/home/job/report?ref={c['code']}").content
        assert c["shown_as"].encode() in pdf, c["code"]
        assert (b"Finished" in pdf) == (not c["live"]), c["code"]
