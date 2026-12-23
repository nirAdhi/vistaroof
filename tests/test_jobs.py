"""Costs land on their job (app/jobs.py): a supplier document that quotes the job number is put on the job the
turnover workbook knows, the Jobs tab shows materials / labour / contract / quoted margin per job, every figure is
before VAT (the VAT breakdown is read from the text when the reader gave only a gross total), and a supplier's
statement of account is never counted as an invoice."""
from __future__ import annotations

import json
from datetime import datetime

import openpyxl

from app import extract, jobs, settings
from app.sources import FileContent, FileMeta
from conftest import CANNED, wait_sync
from app import analytics
from fake_ollama import FakeOllama, install_fake_ollama

BILL = CANNED["default"]


def test_a_client_keeps_one_display_name(fresh_db):
    """A client spelt two ways on the sheets gets one name, chosen by the rule the first time the directory meets it
    (the fullest spelling, a note after a dash dropped), stored, and kept whatever order the sheets come in later
    and across a restart; Admin → Data replaces it by hand."""
    jobs._CLIENT_NAMES.clear(); jobs._client_names_text = None
    sheet = lambda i, no, client: {"id": i, "model": "jobtable", "project": f"Roof {no} (job {no})", "counterparty": client, "counterparty_role": "customer", "doc_type": "other", "raw": {"job_no": f"C{no}", "sheet": "Retention"}}
    docs = [sheet(1, 301, "Alphaserv"), sheet(2, 302, "Alphaserve Ltd"), sheet(3, 303, "Westpark - windows"), sheet(4, 304, "Westpark"), sheet(5, 305, "Deltas"), sheet(6, 306, "Delta Bros")]
    jobs.directory(docs)
    assert jobs.client_names() == {"alphaserv": "Alphaserve Ltd", "westpark": "Westpark", "delta": "Delta Bros"}
    assert jobs.canon_client("Alphaserv") == "Alphaserve Ltd" and jobs.canon_client("Westpark - windows") == "Westpark" and jobs.canon_client("Deltas") == "Delta Bros"
    jobs._CLIENT_NAMES.clear(); jobs._client_names_text = None  # a restart, then the sheets in the other order
    assert jobs.canon_client("Alphaserv") == "Alphaserve Ltd"
    jobs.directory(list(reversed(docs)))
    assert jobs.canon_client("Alphaserv") == "Alphaserve Ltd" and jobs.canon_client("Delta Bros") == "Delta Bros"
    jobs.directory([sheet(7, 307, "Alphaserve Construction Limited")])  # a fuller spelling later does not move a stored name
    assert jobs.canon_client("Alphaserve Construction Limited") == "Alphaserve Ltd"
    assert jobs.save_client_names({"Alphaserv Ltd": "Alpha Services", "westpark": "Westpark", "Delta Bros": "Delta Bros"}) == {"alphaserv": "Alpha Services", "westpark": "Westpark", "delta": "Delta Bros"}
    assert jobs.canon_client("Alphaserve Ltd") == "Alpha Services" and jobs.canon_client("Alphaserv") == "Alpha Services"
    jobs.save_client_names({}); jobs._CLIENT_NAMES.clear(); jobs._client_names_text = None  # nothing stored for the next test


def test_job_numbers_are_found_in_text_names_and_folders():
    assert jobs.ref_from("C274") == "274" and jobs.ref_from("c 274 Cherrywood") == "274" and jobs.ref_from("Job No. 274") == "274"
    assert jobs.ref_from("Cherrywood T3 (job 274)") == "274" and jobs.ref_from("Job: C102.A") == "102.A" and jobs.ref_from("Allenwood (job 118-2)") == "118.2"
    assert jobs.ref_from(None, "", "C266 Fixfast inv 4471.pdf") == "266" and jobs.ref_from("Invoices/C266 Dutch Embassy") == "266"
    assert jobs.ref_from("Job 274 - Cherrywood") == "274"  # "- Cherrywood" is not a sub-job
    assert jobs.ref_from("INV-C2741", "Sec 274", "phone 01 2740000", "ref 1274", "C27") is None
    assert jobs.normalise("C101") == "101" and jobs.normalise("118-2") == "118.2" and jobs.normalise("102.a") == "102.A"
    assert jobs.site_code("XYZ 051") == "XYZ051" and jobs.site_code("QRS060 x 72nr") == "QRS060" and jobs.site_code("LMN072 inv 4471.pdf") == "LMN072"
    assert jobs.site_code("XYZ 60x20nr + 40nr") is None and jobs.site_code("C274 Cherrywood") is None and jobs.site_code("Bakers Yard") is None
    assert jobs.refs_in_text("Your Ref: C242 Site\nItem C120 bolts\nJob No 118-2\nSite: XYZ 051 phase 2\nVAT 23% IE 12") == "job 242; job 118.2; XYZ051"
    jd = {"242": {"words": {"alpha", "barracks", "town"}}, "250": {"words": {"riverton"}}, "260": {"words": {"beta", "weir"}}, "261": {"words": {"beta", "weir"}}}
    assert jobs.refs_in_text("Deliver to: Alpha Barracks, Town, Co Shire\nTotal 100", jobs=jd) == "job 242"  # the site's name in the text
    assert jobs.refs_in_text("Supplier Ltd, Riverton Road\nTotal 100", jobs=jd) == "" and jobs.refs_in_text("Beta Weir site\nTotal", jobs=jd) == ""  # one word is not enough; two jobs on one site name nothing
    assert jobs.refs_in_text("Site: Alpha Barracks, block L\nTotal 100", jobs=jd) == "job 242"  # two of the three telling words, no other job fits
    assert jobs.refs_in_text("Site: Alpha Barracks\n", jobs={**jd, "243": {"words": {"alpha", "barracks", "mews"}}}) == ""  # two jobs could be meant: nothing
    assert jobs.refs_in_text("") == "" and jobs.refs_in_text("C150 is a product code") == "" and jobs.site_codes("XYZ 051 and QRS060, C274") == ["XYZ051", "QRS060"]
    from app import categorise
    assert categorise.valid_cost_category("roof_installation") is False and categorise.valid_cost_category("other") is False and categorise.valid_cost_category("tools") is True  # an income category on a cost is no category
    assert categorise.fill([{"treatment": "expense", "category": "roof_installation", "counterparty": "IKO Limited", "name": "Sales Invoice SPI-1.pdf"}])[0]["category"] == "materials_roofing"
    assert categorise.guess("IKO Limited", "inv 1.pdf", None) == "materials_roofing" and categorise.guess("P. Bloggs", "Invoice 12.03.pdf", "Labour for roofing works, 5 days") == "subcontractor"
    assert categorise.guess("Acme Scaffolding", None, None) == "scaffolding_access" and categorise.guess("DCI", "diesel card march.pdf") == "vehicle_fuel" and categorise.guess("Somebody", "x.pdf", "") is None
    sub = "Invoice\nMobile: 087 123\nSite: Alpha Barracks\nBlock L cold roofs, primer, underlay, capsheet 6nr 250.00\nInvoice Total 1,500.00\nVat to be applied by the principle contractor"
    assert categorise.guess("R Mic", "Invoice R Mic 08.12.xlsx", None, sub) == "subcontractor"  # the reverse charge: a subcontractor, whatever roof words describe the work
    assert categorise.guess("Someone", "inv.pdf", None, "Mobile: 087 123\nGoods\nTotal 10") is None  # a phone number in the text is not a phone bill
    assert categorise.guess("Eir", "bill.pdf", None, None) == "software_phone" and categorise.guess("Someone", "inv.pdf", None, "underlay and battens") == "materials_roofing"
    named_after_client = jobs.directory([{"id": 1, "model": "jobtable", "project": "Delta Air (job 106)", "counterparty": "Delta Air Systems", "counterparty_role": "customer", "doc_type": "other", "raw": {"job_no": "C106", "sheet": "Retention"}}])
    assert named_after_client["106"]["words"] == set() and jobs.by_site_name("Delta Air Systems invoice", named_after_client) is None  # a job named after its client collects nothing by name
    stale = {"id": 9, "model": "ollama/x", "project": "Delta Air (job 106)", "name": "inv.pdf", "folder": "x", "counterparty": "Delta Air Systems", "treatment": "expense"}
    assert jobs.link([stale], named_after_client) == {9: None}  # placed on the job by its client's name earlier: the link goes
    assert jobs.canon_supplier("Acme Ltd Trading as Steel Pressings") == jobs.canon_supplier("Steel Pressings") == "steel pressings"
    assert jobs.canon_client("Alphaserve Ltd") == jobs.canon_client("Alphaserv") == "Alphaserve Ltd" and jobs.canon_client("Beta Construction") == jobs.canon_client("Beta") and jobs.canon_client("Gamma Bros") == jobs.canon_client("Gammas")
    assert jobs.canon_supplier("ACME CONSTRUCTION LTD") == jobs.canon_supplier("Acme Construction Limited") == "acme construction" and jobs.canon_supplier("Membrane Co LTD - Ireland") == jobs.canon_supplier("Membrane Co Ltd") and jobs.canon_supplier("Guard Rail Safety Systems LTD") == jobs.canon_supplier("Guard Rail Safety Systems")
    assert categorise.name_category("Beta Construction Limited") == "subcontractor" and categorise.name_category("City Skips") == "waste_disposal" and categorise.name_category("Acme Supplies") is None
    named = categorise.fill([{"counterparty": "Beta Construction Limited", "category": "vehicle_fuel", "treatment": "expense", "flags": []}])
    assert (named[0]["category"], named[0]["category_from"]) == ("subcontractor", "name")  # a construction company is not vehicle fuel
    assert categorise.looks_like_person("Tomas Reed") and categorise.looks_like_person("P. Bloggs") and not categorise.looks_like_person("IKO Limited") and not categorise.looks_like_person("Reed Bros Roofing") and not categorise.looks_like_person("J & B Supplies") and not categorise.looks_like_person("DCI")
    person = categorise.fill([{"counterparty": "Tomas Reed", "category": "materials_general", "treatment": "expense", "flags": []}, {"counterparty": "IKO Limited", "category": "materials_roofing", "treatment": "expense", "flags": []}])
    assert (person[0]["category"], person[0]["category_from"], person[1]["category"]) == ("subcontractor", "person", "materials_roofing")  # a person billing "materials" is a subcontractor; a company is not
    kept = categorise.fill([{"counterparty": "Tomas Reed", "category": "materials_general", "treatment": "expense", "flags": []}, {"counterparty": "Tomas Reed", "category": "materials_general", "treatment": "expense", "overridden": 1, "flags": []}])
    assert kept[0]["category"] == "materials_general"  # a hand-set category for the supplier overrides the rule
    voted = categorise.by_supplier([{"counterparty": "R Mic", "category": "materials_roofing", "treatment": "expense", "flags": ["category_from_text"]}, {"counterparty": "R Mic", "category": "subcontractor", "treatment": "expense", "flags": []}])
    assert voted == {"r mic": "subcontractor"}  # a text guess does not vote
    refilled = categorise.fill([{"counterparty": "R Mic", "category": "materials_roofing", "treatment": "expense", "flags": ["category_from_text"]}, {"counterparty": "R Mic", "category": "subcontractor", "treatment": "expense", "flags": []}])
    assert (refilled[0]["category"], refilled[0]["category_from"]) == ("subcontractor", "supplier")  # and yields to the supplier's history
    docs_ = [{"counterparty": "P Donoi", "category": "subcontractor", "treatment": "expense", "overridden": 1}, {"counterparty": "p donoi", "category": "other", "treatment": "expense"},
             {"counterparty": "Hire Co", "category": "equipment_hire", "treatment": "expense"}, {"counterparty": "Hire Co", "category": "tools", "treatment": "expense"}, {"counterparty": "Hire Co", "category": "tools", "treatment": "expense"}]
    assert categorise.by_supplier(docs_) == {"p donoi": "subcontractor", "hire co": "tools"}  # a hand-set category outranks; else the commonest
    filled = categorise.fill(docs_ + [{"counterparty": "p donoi", "category": None, "treatment": "expense", "name": "inv.pdf"}, {"counterparty": "New Co", "category": None, "treatment": "expense", "name": "skip hire.pdf"}])
    assert (filled[-2]["category"], filled[-2]["category_from"], filled[-1]["category"], filled[-1]["category_from"]) == ("subcontractor", "supplier", "waste_disposal", "words")
    from app import sync as _sy
    assert _sy.file_year("HRAccounts/Invoices/2023/Invoice Jan-Feb 2023", "2025-08-27T00:00:00Z") == 2023 and _sy.file_year("HRAccounts/Invoices/Invoice Jan - Feb 2026", None) == 2026
    assert _sy.file_year("HRAccounts/Invoices/Flo Gas", "2025-08-27T00:00:00Z") == 2025 and _sy.file_year(None, None) is None
    assert jobs.sheet_key("Turnover & WIH 2026 ") == "turnover and wih 2026" == jobs.sheet_key("TURNOVER AND WIH 2026")
    assert jobs.site_words("Alpha Barracks Town") == {"alpha", "barracks", "town"} and jobs.site_words("XYZ x 100nr") == {"xyz"} and jobs.site_words("The Site") == set()
    jd = {"1": {"words": {"alpha", "barracks", "town"}}, "2": {"words": {"weir", "place"}}, "3": {"words": {"place", "lane"}}}
    assert jobs.by_site_name("Alpha Barracks Town - roof", jd) == "1" and jobs.by_site_name("Barracks Alpha", jd) == "1"  # the description's words all there
    assert jobs.by_site_name("Place", jd) is None and jobs.by_site_name("Weir Place phase 2", jd) == "2" and jobs.by_site_name("", jd) is None
    from app.jobsheet import _num
    assert (_num("4,100"), _num("4 100.00"), _num("€ 4,100"), _num("(1,234)"), _num("−500"), _num("4,100 *"), _num("27,308\u00a0")) == (4100, 4100, 4100, -1234, -500, 4100, 27308)
    assert _num("22.50%") is None and _num("XYZ051") is None and _num("") is None and _num("1,2,3") is None
    assert jobs.cost_group("subcontractor") == "labour" and jobs.cost_group("materials_roofing") == "materials" and jobs.cost_group("equipment_hire") == "other_costs"
    from app import jobsheet
    assert jobsheet._date("3/16/3036") is None and jobsheet._date("3036-03-16 00:00:00") is None and jobsheet._date("3/16/2026") == "2026-03-16"  # a mistyped year is no date


def _turnover_book(path) -> None:
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    ws = wb.create_sheet("Turnover and WIH 2026")
    ws.append([None, None, None, None, "Work In Hand 2026"]); ws.append([]); ws.append([None, None, "Budget", None, "Total"])
    ws.append(["Job", "Description", "Margin", "Client", "Contract", "Variations", "Total", *[datetime(2026, m, 1) for m in range(1, 13)], "Value 2026", "Gross Profit", "Carry Over"])
    ws.append(["C274", "Cherrywood T3", 0.28, "Glenveagh", 171000, 13000, 184000, 50000, 30000, *([None] * 10), 80000, 22400, 104000])
    ws.append(["C266", "Dutch Embassy", 0.3, "Clonlough", 177000, None, 177000, None, 20000, *([None] * 10), 20000, 6000, 157000])
    ws = wb.create_sheet("Retention")
    ws.append(["Job Nr", "Project", "Client", "Total Contract Value", "Valuations to Date", "Paid to Date", "Current Due", "Overdue", "Retention Due"])
    ws.append([274, "Cherrywood T3", "Glenveagh", 171000, 80000, 80000, 0, None, 0])
    ws.append([266, "Dutch Embassy", "Clonlough", 177000, 20000, 20000, 0, None, 0])
    wb.save(path)


def test_costs_land_on_their_job_and_the_jobs_tab_shows_the_real_margin(admin, fresh_db, fake_claude, tmp_path):
    folder = tmp_path / "Office"; folder.mkdir()
    _turnover_book(folder / "Vista Turnover.xlsx")
    (folder / "C274 Fixfast inv 4471.pdf").write_bytes(b"%PDF-1.4 fixfast")       # job number in the file name, reader says "Oak Drive"
    (folder / "labour.pdf").write_bytes(b"%PDF-1.4 labour")                       # job number in the reader's project text
    (folder / "hire.pdf").write_bytes(b"%PDF-1.4 hire")                           # no job number anywhere
    (folder / "old-labour.pdf").write_bytes(b"%PDF-1.4 old")                      # a 2025 cost on a project of the 2026 sheet
    (folder / "INV-77.pdf").write_bytes(b"%PDF-1.4 inv")                          # a sales invoice document naming an old job: listed, never turnover
    (folder / "scaffold.pdf").write_bytes(b"%PDF-1.4 scaff")                      # no number, no code: the reader named the site
    (folder / "felt.txt").write_text("INVOICE 9001\nYour ref: C274 Cherrywood\nItem C120 felt 10 rolls 300.00\nTotal 300.00")  # the job number only in the document's own text
    (folder / "slates note.txt").write_text("DELIVERY NOTE 12\nDelivered to: Dutch Embassy, Dublin 4\n40 slates")  # the site's name only in the document's own text
    old_dir = folder / "2023" / "Invoice Mar - Apr 2023"; old_dir.mkdir(parents=True)
    (old_dir / "old inv.txt").write_text("INVOICE 1\nYour ref: C274\nTotal 9,999.00")  # from 2023: left unread while the start year is 2024
    admin.put("/api/admin/settings", json={"read_from_year": 2024})
    (folder / "two sites.txt").write_text("INVOICE 55\nFrom: Roof Crew\nTo: The Company\nSite: Cherrywood T3 Dublin\nDay work 2 nr 300.00 600.00\nSite: Dutch Embassy Dublin\nFelt 1 nr 400.00 400.00\nInvoice Total 1,000.00\nVat to be applied by the principle contractor")  # one invoice, two sites
    (folder / "C274 delivery note.pdf").write_bytes(b"%PDF-1.4 dn")               # no money in it: still on the job, with its link
    (folder / "C274 site photo.jpg").write_bytes(b"\xff\xd8 photo")               # cannot be read by the fake reader: on the job as not read yet
    sub = folder / "C266 Dutch Embassy"; sub.mkdir(); (sub / "roofer.pdf").write_bytes(b"%PDF-1.4 roofer")  # job number in the folder
    (folder / "Chadwicks statement March.pdf").write_bytes(b"%PDF-1.4 statement")  # the reader calls it an invoice; the name says statement
    fake_claude.by_name["labour.pdf"] = {**BILL, "counterparty": "Joe Bloggs Roofing", "document_number": "JB-7", "category": "subcontractor", "project": "Job No. 274", "subtotal": 20000, "vat_amount": 0, "total": 20000}
    fake_claude.by_name["old-labour.pdf"] = {**BILL, "counterparty": "Joe Bloggs Roofing", "document_number": "JB-1", "category": "subcontractor", "project": "C274", "issue_date": "2025-06-01", "due_date": None, "subtotal": 500, "vat_amount": 0, "total": 500}
    fake_claude.by_name["INV-77.pdf"] = {**CANNED["sales"], "counterparty": "Glenveagh", "document_number": "INV-77", "project": "C199 Fargaristown", "subtotal": 9000, "vat_amount": 0, "total": 9000}
    fake_claude.by_name["scaffold.pdf"] = {**BILL, "counterparty": "Scaff Co", "document_number": "SC-9", "category": "scaffolding_access", "project": "Dutch Embassy, Dublin", "subtotal": 700, "vat_amount": 161, "total": 861}
    fake_claude.by_name["C274 delivery note.pdf"] = {**CANNED["bank"], "doc_type": "delivery_note", "counterparty": "Fixfast", "counterparty_role": "supplier", "summary": "Delivery note for fixings.", "project": None}
    fake_claude.fail_for.add("C274 site photo.jpg")
    fake_claude.by_name["slates note.txt"] = {**CANNED["bank"], "doc_type": "delivery_note", "counterparty": "Slate Co", "counterparty_role": "supplier", "summary": "Delivery note for slates.", "project": None}
    fake_claude.by_name["two sites.txt"] = {**BILL, "counterparty": "Roof Crew", "document_number": "55", "category": "subcontractor", "project": None, "subtotal": 950, "vat_amount": 0, "total": 950}  # the reader's 950 is wrong: the invoice says 1,000
    fake_claude.by_name["felt.txt"] = {**BILL, "counterparty": "Felt Co", "document_number": "9001", "category": "materials_roofing", "project": None, "subtotal": 300, "vat_amount": 0, "total": 300}
    fake_claude.by_name["hire.pdf"] = {**BILL, "counterparty": "HSS Hire", "document_number": "H-1", "category": "equipment_hire", "project": None, "subtotal": 500, "vat_amount": 115, "total": 615}
    fake_claude.by_name["roofer.pdf"] = {**BILL, "counterparty": "Slate Co", "document_number": "S-1", "category": "materials_roofing", "project": "Dutch Embassy roof", "subtotal": 4000, "vat_amount": 920, "total": 4920}
    fake_claude.by_name["Chadwicks statement March.pdf"] = {**BILL, "document_number": "STMT", "subtotal": 9000, "vat_amount": 2070, "total": 11070}
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Office", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=200&from=2000-01-01").json()}
    # the cost documents are on their job, named as the workbook names it
    assert docs["C274 Fixfast inv 4471.pdf"]["project"] == "Cherrywood T3 (job 274)" and docs["labour.pdf"]["project"] == "Cherrywood T3 (job 274)"
    assert docs["roofer.pdf"]["project"] == "Dutch Embassy (job 266)" and docs["hire.pdf"]["project"] is None
    assert docs["scaffold.pdf"]["project"] == "Dutch Embassy (job 266)"  # by the site name the reader found
    assert docs["felt.txt"]["project"] == "Cherrywood T3 (job 274)" and docs["felt.txt"]["text_refs"] == "job 274"  # by its own text ("Your ref: C274"); C120 in a goods line is not a job
    assert docs["old inv.txt"]["status"] == "skipped" and docs["old inv.txt"]["error"].startswith("before the start year 2024") and docs["old inv.txt"]["net_amount"] is None  # the 2023 file: left unread, no figure
    assert admin.get("/api/config").json()["read_from_year"] == 2024
    admin.put("/api/admin/settings", json={"read_from_year": 2026})  # the floor is for the figures too: the 2025 invoice read before counts nowhere now
    flo = admin.get("/api/jobs", params={"name": "Cherrywood T3 (job 274)", "from": "2026-01-01", "to": "2026-12-31"}).json()
    assert flo["all_time"]["expenses"] == flo["expenses"] and flo["documents_before"] == [] and flo["paid_out_to_date"] == flo["expenses"] if "paid_out_to_date" in flo else flo["documents_before"] == []
    assert next(c for c in admin.get("/api/clients?from=2026-01-01&to=2026-12-31").json() if c["name"] == "Glenveagh")["jobs"][0]["paid_out_to_date"] == flo["expenses"]
    gl = next(c for c in admin.get("/api/clients?from=2026-01-01&to=2026-12-31").json() if c["name"] == "Glenveagh")
    assert gl["unread_count"] == 1 and gl["jobs"][0]["unread_count"] == 1  # the site photo the reader could not read, named after the job
    assert gl["docs_to_date"] == gl["jobs"][0]["docs_to_date"] == gl["docs"]  # with the 2026 floor the period's and the all-time counts agree
    admin.put("/api/admin/settings", json={"read_from_year": 2024})
    assert docs["hire.pdf"]["text_refs"] == "" and docs["hire.pdf"]["project"] is None  # searched, nothing found
    assert docs["slates note.txt"]["text_refs"] == "job 266" and docs["slates note.txt"]["project"] == "Dutch Embassy (job 266)"  # by the site's name in its text
    from app import db as _db
    with _db.connect() as conn:
        conn.execute("UPDATE documents SET text_refs=NULL, project=NULL WHERE name='slates note.txt'")
    assert admin.post(f"/api/admin/sources/{src['id']}/refs").json()["started"] is True; wait_sync()  # the card's button: the search alone, no reader
    assert admin.get("/api/documents?limit=500&from=2000-01-01&q=slates").json()[0]["project"] == "Dutch Embassy (job 266)"
    with _db.connect() as conn:
        conn.execute("UPDATE documents SET text_refs=NULL, project=NULL WHERE name='slates note.txt'")
    from app import sync as _sync
    assert _sync.auto_refs() == src["id"]; wait_sync()  # and by itself, once per source, when the app is idle: no button needed after a deploy
    assert admin.get("/api/documents?limit=500&from=2000-01-01&q=slates").json()[0]["project"] == "Dutch Embassy (job 266)" and _sync.auto_refs() is None
    # a file read before the app searched the text: the next sync finds its reference without the reader, and links it
    from app import db as _db
    with _db.connect() as conn:
        conn.execute("UPDATE documents SET text_refs=NULL, project=NULL WHERE name='felt.txt'")
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=500&from=2000-01-01").json()}
    assert docs["felt.txt"]["text_refs"] == "job 274" and docs["felt.txt"]["project"] == "Cherrywood T3 (job 274)"
    from app import db as _db
    card = next(s for s in admin.get("/api/admin/sources").json() if s["id"] == src["id"])
    assert card["error_reasons"] and sum(r["count"] for r in card["error_reasons"]) == card["error_count"] + card["skipped_count"]  # why files were not read, by reason
    folders = {f["folder"]: f for f in admin.get("/api/folders").json()}  # the Clients page's Folders table: is every folder considered, and how far
    assert set(folders) == {"Office", "Office/C266 Dutch Embassy"} and folders["Office/C266 Dutch Embassy"] == {"folder": "Office/C266 Dutch Embassy", "files": 1, "read": 1, "on_project": 1, "no_project": 0, "unread": 0}
    office = folders["Office"]
    assert (office["files"], office["read"], office["on_project"], office["no_project"], office["unread"]) == (12, 11, 8, 3, 1)  # hire.pdf, the statement and the invoice naming a job the workbook has not got sit on no project; the photo is not read
    fp = admin.get("/api/folders", params={"name": "Office"}).json()
    assert {d["name"] for d in fp["documents"] if not d["job"] and d["group"] != "unread"} == {"hire.pdf", "Chadwicks statement March.pdf", "INV-77.pdf"} and fp["no_project"] == 3
    assert [d["job"] == "" for d in fp["documents"]][:3] == [True, True, True] and fp["documents"][-1]["job"] != "" and next(d for d in fp["documents"] if d["group"] == "unread")["job"] == "Cherrywood T3 (job 274)"
    assert admin.get("/api/folders", params={"name": "nowhere"}).status_code == 404
    # the statement is not an invoice
    st = docs["Chadwicks statement March.pdf"]
    assert st["doc_type"] == "other" and st["treatment"] == "none" and st["total"] is None and "statement_not_invoice" in st["flags"]
    assert st["summary"].startswith("Statement of account, not an invoice")
    # the Jobs tab: revenue from the turnover sheet, costs split, contract total and quoted margin from the sheet
    s = admin.get("/api/summary?from=2026-01-01&to=2026-12-31").json()
    jobs_ = {p["name"]: p for p in s["projects"]}
    cw = jobs_["Cherrywood T3 (job 274)"]
    assert cw["client"] == "Glenveagh" and cw["contract"] == 184000 and cw["quoted_margin"] == 28 and cw["variations"] == 13000 and cw["wih"] == 104000
    assert cw["revenue"] == 80000 and cw["materials"] == 1300 and cw["labour"] == 20600 and cw["other_costs"] == 0 and cw["expenses"] == 21900
    assert s["totals"]["revenue"] == 100000 + 9000  # the summary (full dashboard) counts the invoice; the tracker does not
    assert cw["profit"] == 58100 and cw["margin"] == 72.62
    de = jobs_["Dutch Embassy (job 266)"]
    assert de["revenue"] == 20000 and de["materials"] == 4000 and de["other_costs"] == 700 and de["contract"] == 177000 and de["quoted_margin"] == 30
    assert jobs_["(no project stated)"]["other_costs"] == 500 and s["totals"]["expenses"] == 27500  # the statement counts nothing; the two-site invoice counts its stated 1,000
    none = next(c for c in admin.get("/api/clients?from=2026-01-01&to=2026-12-31").json() if c["name"] == "(no client)")  # the company's own costs, by category
    assert none["expenses"] == 500 and [pj["categories"] for pj in none["jobs"] if pj["name"] == "(no project stated)"] == [{"equipment_hire": 500}]
    assert "Oak Drive" not in jobs_
    # the job's own page: the workbook's figures, the split, the months and every document behind the costs
    jp = admin.get("/api/jobs", params={"name": "Cherrywood T3 (job 274)", "from": "2026-01-01", "to": "2026-12-31"}).json()
    assert jp["client"] == "Glenveagh" and jp["contract"] == 184000 and jp["quoted_margin"] == 28 and jp["vat"] == "excl" and jp["wih"] == 104000
    assert (jp["revenue"], jp["materials"], jp["labour"], jp["profit"], jp["margin"]) == (80000, 1300, 20600, 58100, 72.62)
    assert jp["categories"] == {"subcontractor": 20600, "materials_roofing": 1300}  # the project page's "by category" line
    odd = next(d for d in jp["documents"] if d["name"] == "C274 Fixfast inv 4471.pdf")
    assert "vat_odd" not in odd["flags"]  # 1,000 net, 1,230 total: 23%, an Irish rate
    assert "vat_odd" in analytics._flags({"net_amount": 250.0, "total": 375.0, "treatment": "expense", "flags": []}) and "vat_odd" not in analytics._flags({"net_amount": 100.0, "total": 113.5, "treatment": "expense", "flags": []})
    assert jp["all_time"]["expenses"] == 22400 and [(d["name"], d["net_amount"]) for d in jp["documents_before"]] == [("old-labour.pdf", 500)]  # the 2025 invoice behind "paid out to date"
    assert (jp["budget_cost"], jp["budget_left"], jp["budget_used_pct"]) == (132480, 132480 - 22400, 16.91)  # 184,000 × (1 − 28%), less everything paid out so far (all time: 21,900 + 500 of 2025)
    assert (jp["margin_so_far"], jp["margin_so_far_pct"]) == (184000 - 22400, 87.83)  # contract less everything paid out so far, against the 28% budgeted
    assert jp["pct_complete"] == 43.48 and jp["forecast_cost"] == 51520 and jp["forecast_margin_pct"] == 72.0 and jp["over_budget"] is False  # 80,000 billed of 184,000: 43% complete; the budget's share for that is 57,600, costs 22,400; 600 = this job's part of the two-site invoice
    two = next(d for d in jp["documents"] if d["name"].startswith("two sites.txt"))
    assert (two["name"], two["net_amount"], two["group"]) == ("two sites.txt › Cherrywood T3 Dublin", 600, "labour") and "2 sites" in two["summary"]
    de_page = admin.get("/api/jobs", params={"name": "Dutch Embassy (job 266)"}).json()
    assert next(d["net_amount"] for d in de_page["documents"] if d["name"].startswith("two sites.txt")) == 400  # the other site's part on the other job
    assert [(s["supplier"], s["docs"], s["expenses"]) for s in jp["by_supplier"]] == [("Joe Bloggs Roofing", 1, 20000), ("Chadwicks", 1, 1000), ("Roof Crew", 1, 600), ("Felt Co", 1, 300)]  # spend by supplier, largest first; the two-site invoice for its part
    assert jp["record"]["valuations_to_date"] == 80000 and jp["record"]["paid_to_date"] == 80000 and jp["record"]["retention_due"] == 0 and jp["record"]["sheet"] == "Retention"
    assert [(m["month"], m["revenue"], m["costs"]) for m in jp["months"]] == [("2026-01", 50000, 0), ("2026-02", 30000, 0), ("2026-03", 0, 21900)]
    groups = {(d["name"], d["group"]) for d in jp["documents"]}
    assert ("C274 Fixfast inv 4471.pdf", "materials") in groups and ("labour.pdf", "labour") in groups and jp["docs"] == 4 and jp["suppliers"] == ["Chadwicks", "Felt Co", "Joe Bloggs Roofing", "Roof Crew"]
    assert ("C274 delivery note.pdf", "document") in groups and ("C274 site photo.jpg", "unread") in groups and jp["unread"] == 1 and len(jp["documents"]) == 9
    photo = next(d for d in jp["documents"] if d["group"] == "unread")
    assert photo["status"] in ("error", "skipped") and photo["net_amount"] is None and docs["C274 delivery note.pdf"]["project"] == "Cherrywood T3 (job 274)"
    page = admin.get("/api/clients", params={"name": "Glenveagh", "from": "2026-01-01", "to": "2026-12-31"}).json()
    assert page["jobs"][0]["unread"] == 1 and any(d["group"] == "unread" for d in page["jobs"][0]["documents"])
    assert [d["name"] for d in jp["documents"] if d["group"] == "record"] == ["Vista Turnover.xlsx › Retention › 274 Cherrywood T3"]  # the Retention row, listed with its story
    assert admin.get("/api/jobs", params={"name": "No Such Job"}).status_code == 404
    # the header switch: every figure with VAT instead
    jv = admin.get("/api/jobs", params={"name": "Cherrywood T3 (job 274)", "from": "2026-01-01", "to": "2026-12-31", "vat": "incl"}).json()
    assert jv["materials"] == 1530 and jv["labour"] == 20600 and jv["revenue"] == 80000 and jv["vat"] == "incl"  # the turnover rows carry no VAT
    sv = admin.get("/api/summary?from=2026-01-01&to=2026-12-31&vat=incl").json()["totals"]
    assert sv["expenses"] == 27500 + 230 + 115 + 920 + 161 and sv["expenses_net"] == 27500 and sv["vat"] == "incl"
    assert admin.get("/api/summary?vat=gross").status_code == 422
    assert {c["name"]: c["expenses"] for c in admin.get("/api/companies?vat=incl").json() if c["name"] == "HSS Hire"} == {"HSS Hire": 615}
    # the client tree: every client, their projects with the sheet's figures and the month-by-month turnover, the documents
    cl = {c["name"]: c for c in admin.get("/api/clients?from=2026-01-01&to=2026-12-31").json()}
    g = cl["Glenveagh"]
    assert [pj["name"] for pj in g["jobs"]] == ["Cherrywood T3 (job 274)"] and g["contract"] == 184000 and g["revenue"] == 80000 and g["expenses"] == 21900
    assert "C199 Fargaristown" not in cl  # a 2026 invoice document for a job on no sheet does not make a project for 2026
    pj = g["jobs"][0]
    assert (pj["job_no"], pj["contract_value"], pj["variations"], pj["contract"], pj["quoted_margin"], pj["carry_over"]) == ("C274", 171000, 13000, 184000, 28, 104000)
    assert [(m["month"], m["revenue"]) for m in pj["months"]] == [("2026-01", 50000), ("2026-02", 30000), ("2026-03", 0)]
    assert pj["retention"]["valuations_to_date"] == 80000 and pj["retention"]["sheet"] == "Retention" and "documents" not in pj
    assert pj["wih"] == 104000 and pj["turnover_to_date"] == 80000 and g["wih"] == 104000 and g["variations"] == 13000  # contract 184,000 less 80,000 turned over
    assert [(m["month"], m["revenue"]) for m in g["months"]] == [("2026-01", 50000), ("2026-02", 30000), ("2026-03", 0)]
    assert admin.get("/api/clients?from=2025-01-01&to=2025-12-31").json() == []  # 2026 projects do not show for 2025, a 2025 cost alone does not list one
    allc = {c["name"]: c for c in admin.get("/api/clients").json()}
    assert allc["Glenveagh"]["jobs"][0]["labour"] == 21100 and allc["Glenveagh"]["jobs"][0]["sheet_year"] == 2026  # all time: the 2025 cost counts
    assert {c["name"] for c in admin.get("/api/clients").json()} == {"Glenveagh", "Clonlough", "(no client)"}  # all time
    none = next(d for d in admin.get("/api/clients", params={"name": "(no client)"}).json()["jobs"] if d["name"] == "(no project stated)")
    assert [d["name"] for d in none["documents"] if d["group"] == "invoice"] == ["INV-77.pdf"] and none["revenue"] == 0  # a job the workbook has not got is no job: the invoice naming it sits under "not on a job", no turnover from it
    assert cl["Clonlough"]["jobs"][0]["materials"] == 4000 and cl["(no client)"]["jobs"][0]["name"] == "(no project stated)"
    assert list(cl)[-1] == "(no client)"
    page = admin.get("/api/clients", params={"name": "Glenveagh", "from": "2026-01-01", "to": "2026-12-31"}).json()
    assert page["vat"] == "excl" and {d["name"] for d in page["jobs"][0]["documents"]} >= {"C274 Fixfast inv 4471.pdf", "labour.pdf"} and [(d["name"], d["group"]) for d in page["other_documents"]] == [("INV-77.pdf", "invoice")]
    assert admin.get("/api/clients", params={"name": "Nobody"}).status_code == 404
    assert admin.get("/api/clients?from=2026-01-01&to=2026-12-31&vat=incl").json()[0]["materials"] in (1530, 4920)
    # a year's sheet straight away: every column, the months, the bottom lines
    assert admin.get("/api/years").json() == {"years": [2026]}
    yt = admin.get("/api/year?year=2026").json()
    assert yt["sheet"] == "Turnover and WIH 2026" and yt["months"][0] == "2026-01" and yt["months"][-1] == "2026-12" and yt["other_columns"] == []
    r = {row["name"]: row for row in yt["rows"]}
    cw = r["Cherrywood T3 (job 274)"]
    assert (cw["job_no"], cw["client"], cw["budget_margin"], cw["contract_value"], cw["variations"], cw["contract"]) == ("C274", "Glenveagh", 28, 171000, 13000, 184000)
    assert cw["months"] == {"2026-01": 50000, "2026-02": 30000} and cw["value"] == 80000 and cw["sheet_value"] == 80000
    assert (cw["gross_profit"], cw["carry_over"], cw["wih"], cw["expenses"], cw["materials"], cw["labour"]) == (22400, 104000, 104000, 21900, 1300, 20600)
    assert cw["other"] == {} and cw["on_sheet"] is True and cw["margin"] == 72.62
    t = yt["totals"]
    assert t["by_month"]["2026-01"] == 50000 and t["by_month"]["2026-02"] == 50000 and t["by_month"]["2026-12"] == 0
    assert (t["value"], t["contract"], t["variations"], t["gross_profit"], t["carry_over"], t["wih"]) == (100000, 361000, 13000, 28400, 261000, 261000)
    assert t["sheet_margin"] == 28.4 and t["expenses"] == 27000 and t["profit"] == 73000
    assert admin.get("/api/year?year=2025").json()["rows"] == [] and admin.get("/api/year?year=1999").status_code == 422
    assert admin.get("/api/year?year=2026&vat=incl").json()["rows"][0]["expenses"] in (22130, 4920 + 861 + 400)
    # a hand correction of the project is kept through the next refresh
    fid = docs["C274 Fixfast inv 4471.pdf"]["id"]
    assert admin.patch(f"/api/documents/{fid}", json={"project": "Cherrywood T3 (job 274) - snagging"}).status_code == 200
    assert jobs.refresh() == 0
    assert admin.get(f"/api/documents/{fid}").json()["project"] == "Cherrywood T3 (job 274) - snagging"
    # the job record carries the contract total and the quoted margin
    rec = docs["Vista Turnover.xlsx › Retention › 274 Cherrywood T3"]
    assert rec["total"] == 171000
    row = admin.get(f"/api/documents/{docs['Vista Turnover.xlsx › Turnover and WIH 2026 › C274 Cherrywood T3 › Jan 2026']['id']}").json()
    assert row["raw"]["contract_total"] == 184000 and row["raw"]["budget_margin"] == 28 and row["raw"]["variations"] == 13000


def _meta(name: str, mime: str = "text/plain") -> FileMeta:
    return FileMeta("local", 1, f"x:{name}", name, mime, "Docs", "", 100, "2026-03-04T00:00:00+00:00")


def _answer(**over) -> str:
    base = {"category": "supplier_invoice", "direction": "money_out", "confidence": 0.8, "reason": "Supplier invoice.", "counterparty": "Fixfast",
            "document_number": "4471", "issue_date": "2026-02-14", "due_date": None, "currency": "EUR", "subtotal": None, "vat_amount": None,
            "total": 1230.0, "amount_paid": None, "payment_status": "unpaid", "cost_category": "materials_roofing", "project": "C274"}
    return json.dumps({**base, **over})


def test_vat_is_taken_from_the_text_when_the_reader_gives_only_a_gross_total(monkeypatch, fresh_db):
    fake = FakeOllama(); install_fake_ollama(monkeypatch, fake)
    settings.set_many({"company_name": "Vista Roofing Limited"})
    # the subtotal and VAT lines add up to the total
    fake.answers.append(_answer())
    text = "FIXCO INVOICE 4471 Job C274\nFixings 1,000.00\nSubtotal 1,000.00\nVAT @ 23% 230.00\nTotal 1,230.00\nVAT No IE1234567X"
    f, _ = extract.extract(_meta("fixfast.txt"), FileContent(mime="text/plain", text=text))
    assert (f["subtotal"], f["vat_amount"], f["total"], f["net_amount"]) == (1000, 230, 1230, 1000) and "vat_from_text" in f["flags"]
    # only a VAT rate is stated
    fake.answers.append(_answer(total=1135.0))
    f, _ = extract.extract(_meta("fixfast2.txt"), FileContent(mime="text/plain", text="FIXCO INVOICE 4472\nAll prices subject to VAT at 13.5%\nAmount due 1,135.00"))
    assert (f["subtotal"], f["vat_amount"], f["net_amount"]) == (1000, 135, 1000) and "vat_from_rate" in f["flags"]
    # a reverse-charge subcontractor invoice is all net
    fake.answers.append(_answer(total=5000.0, cost_category="subcontractor", counterparty="Joe Bloggs Roofing"))
    f, _ = extract.extract(_meta("sub.txt"), FileContent(mime="text/plain", text="JOE BLOGGS ROOFING\nLabour C274 week 7\nVAT: reverse charge applies, RCT\nTotal 5,000.00"))
    assert (f["subtotal"], f["vat_amount"], f["net_amount"]) == (5000, 0, 5000) and "vat_reverse_charge" in f["flags"]
    # nothing in the text: the figure stays as given and is flagged
    fake.answers.append(_answer(total=800.0))
    f, _ = extract.extract(_meta("till.txt"), FileContent(mime="text/plain", text="CHADWICKS\nSlates 800.00\nThank you"))
    assert f["net_amount"] == 800 and f["subtotal"] == 800 and f["vat_amount"] is None and "vat_unknown" in f["flags"]
    # a reader that gave a breakdown written nowhere in the document: the document's own box wins
    fake.answers.append(_answer(subtotal=900.0, vat_amount=207.0, total=1107.0))
    f, _ = extract.extract(_meta("ok.txt"), FileContent(mime="text/plain", text="Subtotal 1,000.00\nVAT 230.00\nTotal 1,230.00"))
    assert (f["subtotal"], f["vat_amount"], f["total"]) == (1000, 230, 1230) and "total_from_text" in f["flags"] and not [x for x in f["flags"] if x.startswith("vat_")]
    # a reader whose total is in the document is left alone
    fake.answers.append(_answer(subtotal=1000.0, vat_amount=230.0, total=1230.0))
    f, _ = extract.extract(_meta("ok2.txt"), FileContent(mime="text/plain", text="Subtotal 1,000.00\nVAT 230.00\nTotal 1,230.00"))
    assert (f["subtotal"], f["vat_amount"], f["total"]) == (1000, 230, 1230) and "total_from_text" not in f["flags"]
    # the text says it is a statement of account
    fake.answers.append(_answer(total=11070.0))
    f, _ = extract.extract(_meta("chadwicks march.txt"), FileContent(mime="text/plain", text="CHADWICKS\nStatement of Account\nAccount 44512 Period March 2026\nInvoice 100 1,230.00\nInvoice 101 9,840.00\nBalance 11,070.00"))
    assert f["doc_type"] == "other" and f["treatment"] == "none" and f["total"] is None and "statement_not_invoice" in f["flags"]
    assert textract_breakdown_examples()


def textract_breakdown_examples() -> bool:
    from app import textract
    assert textract.vat_breakdown("Net 2,000.00  VAT 460.00  Gross 2,460.00", 2460) == (2000, 460, "vat_from_text")
    assert textract.vat_breakdown("Total excl. VAT 100.00\nVAT 13.5% 13.50\nTotal 113.50", 113.5) == (100, 13.5, "vat_from_text")
    assert textract.vat_breakdown("Net 30 days. VAT 23% applies.", 123) == (100, 23, "vat_from_rate")
    assert textract.vat_breakdown("Discount 10%. Thanks.", 100) is None
    assert textract.vat_breakdown("VAT 23% and VAT 13.5% on different lines", 100) is None  # two rates: no guess
    return True


def test_the_dashboard_is_the_project_tracker_unless_the_admin_wants_everything(admin, fresh_db):
    assert admin.get("/api/config").json()["full_dashboard"] is False and admin.get("/api/config").json()["code_updated"].endswith("UTC")
    assert admin.put("/api/admin/settings", json={"full_dashboard": True}).status_code == 200
    assert admin.get("/api/config").json()["full_dashboard"] is True
    assert admin.put("/api/admin/settings", json={"full_dashboard": False}).status_code == 200
    assert admin.get("/api/config").json()["full_dashboard"] is False
    page = admin.get("/ledger").text  # the full ledger; "/" is the client view
    assert 'data-view="clients" class="active">Clients<' in page and 'data-view="projects" data-full' in page and 'data-view="money-out" data-full' in page and 'data-view="ask" data-full' in page
    assert 'data-view="documents" data-full' in page and 'data-view="sync" data-full' in page and 'id="uploadBtn" data-full' in page


def test_a_clients_invoices_with_no_job_sit_in_its_bucket_counted_for_the_client_and_no_job(admin, fresh_db, fake_claude, tmp_path):
    folder = tmp_path / "Office"; folder.mkdir()
    _turnover_book(folder / "Vista Turnover.xlsx")
    for n in ("hire.pdf", "bolts.pdf", "rain.pdf", "felt.pdf", "C274 bolts 2.pdf"):
        (folder / n).write_bytes(b"%PDF-1.4 " + n.encode())
    fake_claude.by_name["hire.pdf"] = {**BILL, "counterparty": "Hire Co", "document_number": "H-1", "category": "equipment_hire", "project": None, "subtotal": 500, "vat_amount": 115, "total": 615}
    fake_claude.by_name["bolts.pdf"] = {**BILL, "counterparty": "Bolt Co", "document_number": "B-1", "project": None, "subtotal": 200, "vat_amount": 46, "total": 246}
    fake_claude.by_name["rain.pdf"] = {**BILL, "counterparty": "Rain Co", "document_number": "R-1", "project": None, "subtotal": 300, "vat_amount": 69, "total": 369}
    fake_claude.by_name["felt.pdf"] = {**BILL, "counterparty": "Felt Co", "document_number": "F-1", "project": None, "subtotal": 400, "vat_amount": 92, "total": 492}
    fake_claude.by_name["C274 bolts 2.pdf"] = {**BILL, "counterparty": "Bolt Co", "document_number": "B-2", "project": None, "subtotal": 100, "vat_amount": 23, "total": 123}
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Office", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=200&from=2000-01-01").json()}
    job = "Cherrywood T3 (job 274)"
    assert docs["C274 bolts 2.pdf"]["project"] == job and docs["hire.pdf"]["project"] is None
    tree = lambda: {c["name"]: c for c in admin.get("/api/clients?from=2026-01-01&to=2026-12-31").json()}  # noqa: E731
    before = tree()
    assert before["(no client)"]["docs"] == 4 and before["Glenveagh"]["bucket"]["docs"] == 0
    # the client known, the job not: the invoice goes to the client's bucket, counted for the client and for no job
    r = admin.patch(f"/api/documents/{docs['hire.pdf']['id']}", json={"client": "Glenveagh"}); assert r.status_code == 200 and r.json()["overridden"] == 1 and r.json()["client"] == "Glenveagh"
    t = tree()
    g = t["Glenveagh"]
    assert g["bucket"]["docs"] == 1 and g["bucket"]["expenses"] == 500.0 and g["expenses"] == before["Glenveagh"]["expenses"] + 500.0
    assert next(pj for pj in g["jobs"] if pj["name"] == job)["expenses"] == 100.0  # the job's own cost: the bucket adds nothing to it
    assert t["(no client)"]["docs"] == 3  # out of "(no client)"
    page = admin.get("/api/clients?name=Glenveagh&from=2026-01-01&to=2026-12-31").json()
    assert [d["id"] for d in page["bucket"]["documents"]] == [docs["hire.pdf"]["id"]]
    # the hand-set client survives a re-sync and a re-link
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    assert tree()["Glenveagh"]["bucket"]["docs"] == 1
    # several at once onto a job: hand-set, so the re-link leaves them
    ids = [docs["bolts.pdf"]["id"], docs["rain.pdf"]["id"]]
    assert admin.patch("/api/documents/bulk", json={"ids": ids, "project": job}).json()["changed"] == 2
    moved = {d["name"]: d for d in admin.get("/api/documents?limit=200&from=2000-01-01").json()}
    assert moved["bolts.pdf"]["project"] == job and moved["bolts.pdf"]["overridden"] == 1 and moved["rain.pdf"]["project"] == job
    assert next(pj for pj in tree()["Glenveagh"]["jobs"] if pj["name"] == job)["expenses"] == 600.0
    # a suggestion: the supplier's other invoices sit on the job (never applied by itself)
    assert admin.patch(f"/api/documents/{docs['felt.pdf']['id']}", json={"client": "Glenveagh"}).status_code == 200
    assert admin.patch("/api/documents/bulk", json={"ids": [docs["bolts.pdf"]["id"]], "project": None, "client": "Glenveagh"}).json()["changed"] == 1  # back off the job, into the bucket
    page = admin.get("/api/clients?name=Glenveagh&from=2026-01-01&to=2026-12-31").json()
    by_name = {d["name"]: d for d in page["bucket"]["documents"]}
    assert by_name["bolts.pdf"]["suggested_job"] == job and by_name["bolts.pdf"]["suggested_how"] == "supplier" and by_name["felt.pdf"].get("suggested_job") is None
    assert moved["bolts.pdf"]["project"] == job  # (the earlier read) and now:
    assert admin.get(f"/api/documents/{docs['bolts.pdf']['id']}").json()["project"] is None
    # the migration: the invoices parked on a job by hand whose supplier matches, into the client's bucket; others on the job stay
    assert admin.patch("/api/documents/bulk", json={"ids": [docs["bolts.pdf"]["id"]], "project": job}).json()["changed"] == 1
    dry = admin.post("/api/documents/to-bucket", json={"project": job, "suppliers": "rain|bolt co"}).json()
    assert dry["client"] == "Glenveagh" and dry["would_move"] == 3 and dry["net"] == 600.0  # rain.pdf, bolts.pdf and C274 bolts 2.pdf
    assert admin.post("/api/documents/to-bucket", json={"project": job, "suppliers": "rain|^bolt co$", "dry_run": False}).json()["moved"] == 3
    after = {d["name"]: d for d in admin.get("/api/documents?limit=200&from=2000-01-01").json()}
    assert all(after[n]["project"] is None and after[n]["client"] == "Glenveagh" and after[n]["overridden"] == 1 for n in ("rain.pdf", "bolts.pdf", "C274 bolts 2.pdf"))
    t = tree()
    assert t["Glenveagh"]["bucket"]["docs"] == 5 and next(pj for pj in t["Glenveagh"]["jobs"] if pj["name"] == job)["expenses"] == 0.0
    assert admin.post("/api/documents/to-bucket", json={"project": job, "suppliers": "("}).status_code == 400


def test_the_source_cards_count_stale_rows_against_the_current_pass():
    from app import db, sync
    assert db.SCAN_VERSION == sync.SCAN_VERSION
