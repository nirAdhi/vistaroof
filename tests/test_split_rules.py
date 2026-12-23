"""Line splitting after the correction round: a line names a job only by its C-number, its site code, its full site
name or an approved alias; never by one word, a near spelling, a product description, the supplier's name or the
company's own address; a customer number is no amount; a split must account for the whole invoice; a job number on
the invoice beats any name on its lines; the stored splits are reviewed, listed with the job costs before and after,
and written only when a person applies them, hand-edited rows left alone."""
from __future__ import annotations

import json

from app import analytics, db, jobs, sync, textract
from tests.test_home import _invoice, _record

JD = {"301": {"key": "301", "name": "Booth Row (job 301)", "words": {"booth", "row"}, "code": None, "client": "Harbour Homes"},
      "302": {"key": "302", "name": "Andrew Park (job 302)", "words": {"andrew", "park"}, "code": None, "client": "Riverside Developments"},
      "303": {"key": "303", "name": "St Fintan's Lodge (job 303)", "words": {"fintan", "lodge"}, "aliases": jobs.alias_sets("St Fintas Lodge"), "code": None, "client": "Harbour Homes"},
      "304": {"key": "304", "name": "Lindfield Ardee (job 304)", "words": {"lindfield", "ardee"}, "code": None, "client": "Riverside Developments"},
      "305": {"key": "305", "name": "Mill Lane (job 305)", "words": {"mill", "lane"}, "code": None, "client": "Harbour Homes"}}


def test_a_product_description_or_a_near_spelling_never_names_a_job_and_a_materials_invoice_is_never_split():
    # "FLATBAR TOOTH" is a product, and a word one letter off "Booth" at that: no job
    assert jobs.job_of_line("ARMOURPLAN FLATBAR TOOTH 10 x 2.5m 1,200.00", JD) is None
    assert jobs.job_of_line("Booth 2 men day work 480.00", JD) is None  # one word of the name
    assert jobs.job_of_line("Booth Row 2 men day work 480.00", JD) == "301"  # the full name
    text = "FLATBAR TOOTH 10 x 2.5m 1,200.00\nBooth Row membrane 800.00\nMill Lane fixings 500.00\nTotal 2,500.00"
    parts, why = jobs.line_split_why(text, 2500.0, 2500.0, JD, category="materials_roofing")
    assert parts is None and why == "a materials invoice: its lines are products, not sites; the job comes from the invoice's reference"
    parts, why = jobs.line_split_why(text, 2500.0, 2500.0, JD, category="labour_subcontract")
    assert why is None and [(p.get("job"), p["amount"]) for p in parts] == [("301", 800.0), ("305", 500.0), (None, 1200.0)] and parts[2]["site"] == "other lines"


def test_the_subcontractors_own_name_and_a_near_name_never_name_a_job():
    ex = jobs.site_words("Andrei Example")  # what excluded_words gives for the subcontractor, with the company's own words from the settings
    assert jobs.job_of_line("Andrei Example day work 480.00", JD, exclude=ex) is None  # "Andrei" is not "Andrew", and it is the subcontractor's own name
    assert jobs.job_of_line("Naas Andrews Site 480.00", JD, exclude=ex) is None  # "Andrews" is not "Andrew Park"
    assert jobs.job_of_line("Andrei Example day work Andrew Park 480.00", JD, exclude=ex) == "302"
    text = "Andrei Example\nDay work Andrew Park 2 men 960.00\nDay work Booth Row 480.00\nGross Pay 1,440.00"
    parts, why = jobs.line_split_why(text, 1440.0, 1440.0, JD, exclude=ex)
    assert why is None and [(p["job"], p["amount"]) for p in parts] == [("302", 960.0), ("301", 480.0)]


def test_a_customer_number_is_no_amount():
    assert textract.line_amount("Customer No: 005258") is None and textract.line_amount("Account 12345678") is None
    assert textract.line_amount("Day work 5,258.00") == 5258.0 and textract.line_amount("Day work 5258") == 5258.0
    text = "Customer No: 005258\nDay work Booth Row 2,600.00\nDay work Mill Lane 680.00\nTotal 3,280.00"
    parts, why = jobs.line_split_why(text, 3280.0, 3280.0, JD)
    assert why is None and [p["amount"] for p in parts] == [2600.0, 680.0]  # 5,258 was never a line's amount


def test_a_split_must_account_for_the_whole_invoice_and_an_alias_names_the_job():
    text = "Lindfield Ardee - High Roof 6,500.00\nSt. Fintas Lodge - Torch on 5,363.00\nGross Pay 11,863.00"
    parts, why = jobs.line_split_why(text, 11863.0, 11863.0, JD)
    assert why is None and [(p["job"], p["amount"]) for p in parts] == [("304", 6500.0), ("303", 5363.0)]
    parts, why = jobs.line_split_why(text, 11000.0, 11000.0, JD)
    assert parts is None and why == "the parts (Lindfield Ardee (job 304) 6,500.00; St Fintan's Lodge (job 303) 5,363.00) come to 11,863.00, not the net (11,000.00, 11,000.00): a split must account for the whole invoice"
    # the parts and the lines naming no job make the net together: the rest is "other lines"
    parts, why = jobs.line_split_why(text + "\nTravel 500.00", 12363.0, 12363.0, JD)
    assert why is None and [(p.get("job"), p["amount"]) for p in parts] == [("304", 6500.0), ("303", 5363.0), (None, 500.0)] and parts[2]["site"] == "other lines"
    # the net decides, not the total with VAT
    assert jobs.line_split_why(text, 14591.49, 11863.0, JD)[0] is not None
    # without the alias the second line names no job: the sheet's spelling or an approved one, never a near one
    plain = {k: {**j, "aliases": []} for k, j in JD.items()}
    assert jobs.line_split_why(text, 11863.0, 11863.0, plain)[1] == "one job named only: Lindfield Ardee (job 304) 6,500.00 (1 amount line(s) under no job)"


def test_a_job_number_on_the_invoice_beats_any_name_on_its_lines():
    text = "Your ref: C305\nDay work Booth Row 2,600.00\nDay work Lindfield Ardee 680.00\nTotal 3,280.00"
    parts, why = jobs.line_split_why(text, 3280.0, 3280.0, JD)
    assert parts is None and why == "the invoice's own reference carries job C305: a job number beats any name on its lines, so it is that job's whole (the lines named Booth Row (job 301) 2,600.00; Lindfield Ardee (job 304) 680.00)"
    assert jobs.doc_job_keys(text, JD) == ["305"]
    # job numbers on the lines themselves still split
    text = "C301 day work 2,600.00\nC304 day work 680.00\nTotal 3,280.00"
    assert [p["job"] for p in jobs.line_split_why(text, 3280.0, 3280.0, JD)[0]] == ["301", "304"]


def test_the_companys_own_address_never_names_a_job(admin, fresh_db):
    assert admin.put("/api/admin/settings", json={"company_name": "Example Roofing Ltd", "company_address": "Lindfield Rise, Ardee"}).status_code == 200
    ex = jobs.excluded_words("Some Sub Ltd")
    assert {"lindfield", "ardee", "example"} <= ex
    assert jobs.job_of_line("Example Roofing Ltd, Lindfield Rise, Ardee", JD, exclude=ex) is None
    assert jobs.job_of_line("Invoice to Example Roofing Ltd, Lindfield Rise, Ardee 2,600.00", JD, exclude=ex) is None
    text = "Example Roofing Ltd, Lindfield Rise, Ardee\nDay work Lindfield Ardee 2,600.00\nDay work Booth Row 680.00\nTotal 3,280.00"
    parts, why = jobs.line_split_why(text, 3280.0, 3280.0, JD, exclude=ex)
    assert parts is None and why.startswith("one job named only: Booth Row")  # the address words are gone from every line, the site's too: an alias would name it
    admin.put("/api/admin/settings", json={"company_name": "", "company_address": ""})


def test_the_approved_aliases_are_stored_per_job_and_the_stored_splits_are_reviewed_then_applied(admin, fresh_db):
    _record("C301", "Booth Row (job 301)", "Harbour Homes", 2026, 50000, 0.25)
    _record("C303", "St Fintan's Lodge (job 303)", "Harbour Homes", 2026, 80000, 0.25)
    _record("C304", "Lindfield Ardee (job 304)", "Riverside Developments", 2026, 60000, 0.25)
    # the aliases: keyed as the directory keys the jobs, a phrase per semicolon
    r = admin.put("/api/admin/site-aliases", json={"aliases": {"C303": " St Fintas  Lodge ; Fintas Lodge", "job 999": "Nowhere", "": "x", "C304": ""}})
    assert r.status_code == 200 and r.json()["aliases"] == {"303": "St Fintas Lodge; Fintas Lodge", "999": "Nowhere"}
    assert admin.get("/api/admin/templates").json()["alias_map"] == {"303": "St Fintas Lodge; Fintas Lodge", "999": "Nowhere"}
    jd = jobs.directory(db.all_done_documents())
    assert {"fintas", "lodge"} in jd["303"]["aliases"] and {"stfintaslodge"} in jd["303"]["aliases"] and not jd.get("304", {}).get("aliases")
    assert jobs.job_of_line("St. Fintas Lodge - Torch on 5,363.00", jd) == "303"
    # A: a sheet whose stored split (the old rules') charged the second line to a job it never named
    a = _invoice("C304 invoice 14.pdf", "Andrei Example", 11863.0, "2026-05-10", project="Lindfield Ardee (job 304)", category="labour_subcontract")
    db.save_text(a, "Lindfield Ardee - High Roof 6,500.00\nSt. Fintas Lodge - Torch on 5,363.00\nGross Pay 11,863.00")
    db.set_text_refs(a, "", [{"site": "Lindfield Ardee (job 304)", "amount": 6500.0, "job": "304"}, {"site": "Booth Row (job 301)", "amount": 5363.0, "job": "301"}], 20, None)
    # B: a materials invoice split by its product lines
    b = _invoice("C304 SPI-1.pdf", "Membrane Supplies", 2000.0, "2026-05-12", project="Lindfield Ardee (job 304)")
    db.save_text(b, "FLATBAR TOOTH 10 x 2.5m 1,200.00\nBooth Row membrane 800.00\nTotal 2,000.00")
    db.set_text_refs(b, "", [{"site": "Lindfield Ardee (job 304)", "amount": 1200.0, "job": "304"}, {"site": "Booth Row (job 301)", "amount": 800.0, "job": "301"}], 20, None)
    # C: set by hand: never listed, never changed
    c = _invoice("C303 invoice 15.pdf", "Andrei Example", 3000.0, "2026-05-14", project="St Fintan's Lodge (job 303)", category="labour_subcontract")
    db.save_text(c, "Day work Booth Row 2,000.00\nDay work St Fintas Lodge 1,000.00\nGross Pay 3,000.00")
    db.update_document(c, {"project": "St Fintan's Lodge (job 303)"}, {})
    # D: a stored split with no stored text: listed, never applied here
    d = _invoice("C301 invoice 16.pdf", "Andrei Example", 900.0, "2026-05-16", project="Booth Row (job 301)", category="labour_subcontract")
    db.set_text_refs(d, "", [{"site": "Booth Row (job 301)", "amount": 400.0, "job": "301"}, {"site": "Lindfield Ardee (job 304)", "amount": 500.0, "job": "304"}], 20, None)
    jobs.refresh()
    before = {pj["name"]: pj["paid_out_to_date"] for cl in analytics.clients(db.all_done_documents(), None, None) for pj in cl["jobs"]}
    assert before == {"Booth Row (job 301)": 5363.0 + 800.0 + 400.0, "St Fintan's Lodge (job 303)": 3000.0, "Lindfield Ardee (job 304)": 6500.0 + 1200.0 + 500.0}
    r = admin.get("/api/admin/split-review")
    assert r.status_code == 200
    review = r.json()
    by = {ch["id"]: ch for ch in review["changes"]}
    assert review["count"] == 3 and set(by) == {a, b, d}
    assert by[a]["after"] == [{"site": "Lindfield Ardee (job 304)", "amount": 6500.0, "job": "304", "how": "name"}, {"site": "St Fintan's Lodge (job 303)", "amount": 5363.0, "job": "303", "how": "alias"}]
    assert by[a]["jobs_before"] == {"Lindfield Ardee (job 304)": 6500.0, "Booth Row (job 301)": 5363.0} and by[a]["jobs_after"] == {"Lindfield Ardee (job 304)": 6500.0, "St Fintan's Lodge (job 303)": 5363.0}
    assert by[b]["after"] is None and by[b]["why"].startswith("a materials invoice") and by[b]["jobs_after"] == {"Lindfield Ardee (job 304)": 2000.0}
    assert by[d]["applicable"] is False and "not stored" in by[d]["why"] and by[a]["applicable"] and by[b]["applicable"]
    rows = {j["job"]: j for j in review["jobs"]}
    assert rows["Booth Row (job 301)"] == {"job": "Booth Row (job 301)", "cost_before": 6563.0, "cost_after": 400.0, "delta": -6163.0}
    assert rows["St Fintan's Lodge (job 303)"]["delta"] == 5363.0 and rows["Lindfield Ardee (job 304)"]["delta"] == 800.0
    # nothing is written by the review
    assert json.loads(db.get_document(a)["site_split"])[1]["job"] == "301"
    r = admin.post("/api/admin/split-review/apply")
    assert r.status_code == 200 and r.json() == {"applied": 2, "listed": 3}
    assert json.loads(db.get_document(a)["site_split"])[1]["job"] == "303" and db.get_document(a)["split_note"] is None
    assert json.loads(db.get_document(b)["site_split"]) == [] and db.get_document(b)["split_note"].startswith("a materials invoice")
    assert db.get_document(c)["overridden"] == 1 and json.loads(db.get_document(c)["site_split"] or "[]") == []
    assert json.loads(db.get_document(d)["site_split"])[1]["job"] == "304"  # no text: left for the next sync
    after = {pj["name"]: pj["paid_out_to_date"] for cl in analytics.clients(db.all_done_documents(), None, None) for pj in cl["jobs"]}
    assert after == {"Booth Row (job 301)": 400.0, "St Fintan's Lodge (job 303)": 3000.0 + 5363.0, "Lindfield Ardee (job 304)": 6500.0 + 2000.0 + 500.0}
    assert all(after[k] == rows[k]["cost_after"] for k in rows)
    assert admin.get("/api/admin/split-review").json()["count"] == 1  # only the one with no text is left
    assert admin.get("/api/admin/audit").json()[0]["action"] == "splits_applied"
