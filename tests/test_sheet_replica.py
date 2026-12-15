"""A year sheet laid out exactly like the real one (title, caption line, date-cell month headers from an older year, a
job listed again on the next year's sheet, Secured / Work in Hand / Actual turnover lines at the bottom): the app gives
the sheet's own numbers row by row, and a year's view uses that year's sheet row even when a later sheet lists the job
again."""
from __future__ import annotations

from datetime import datetime

import openpyxl

from app import jobtable
from conftest import CANNED, wait_sync
from test_jobsheet import _job_sheet


def _year_sheet(ws, hdr_year, rows, bottom=True):
    ws.append([None, None, None, None, "Turnover & Work In Hand"]); ws.append([]); ws.append([None, None, "Budget", None, "Total Contract"])
    ws.append(["Job", "Description", "Margin", "Client", "/Carry Over", "Variation", "Total", *[datetime(hdr_year, m, 1) for m in range(1, 13)], "Value", "Gross Profit", "Carry Over"])  # "Total Contract" sits in the cell above
    for r in rows:
        ws.append(r)
    if bottom:
        ws.append([]); ws.append([None, "Secured", None, None, None, None, None, *([1000] * 12), 12000, None, 9000])
        ws.append([]); ws.append([None, "Work in Hand", None, None, 500000, *([None] * 13), 1000, 1000])
        ws.append([None, "Actual / Projected turnover by month", None, None, None, None, None, *([1000] * 12), 12000, 3000, 0.25])


def test_a_year_sheet_comes_out_row_by_row_as_on_the_sheet(admin, fresh_db, fake_claude, tmp_path):
    folder = tmp_path / "Turnover"; folder.mkdir()
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    m = [None] * 12
    a1 = ["C301", "Barracks Site", 0.29, "Alpha Builders", 300000, None, 300000, *m, 200000, 58000, 100000]
    a1[7 + 2], a1[7 + 3], a1[7 + 5], a1[7 + 6], a1[7 + 9], a1[7 + 10], a1[7 + 11] = 20000, 2000, 15000, 8000, 50000, 60000, 45000
    a2 = ["C302", "Weir Site", 0.30, "Alpha Builders", 150000, None, 150000, *m, 100000, 30000, 50000]
    a2[7 + 0], a2[7 + 3], a2[7 + 5], a2[7 + 10], a2[7 + 11] = 25000, 40000, 2000, 18000, 15000
    b1 = ["C303", "Lane Site", 0.25, "Beta Construction", 250000, 100000, 350000.45, *m, 300000, 75000, 50000]
    b1[7 + 0], b1[7 + 1], b1[7 + 2], b1[7 + 3], b1[7 + 4], b1[7 + 5], b1[7 + 8], b1[7 + 9], b1[7 + 10] = 40000, 55000, 78000, 100000, 20000, 10000, 5000, 2000, -10000
    c1 = ["C304", "Athlone Site", 0.27, "Gamma Homes", 180000, None, 180000, *m, None, None, 180000]
    _year_sheet(wb.create_sheet("Turnover and WIH 2026"), 2024, [a1, a2, b1, c1])
    # the 2027 sheet carries C301 again with a different figure in its contract column
    _year_sheet(wb.create_sheet("Turnover and WIH 2027"), 2024, [["C301", "Barracks Site", 0.29, "Alpha Builders", 120000, None, 120000, *m, None, None, None]], bottom=False)
    ws = wb.create_sheet("Retention")
    ws.append(["Job Nr", "Project", "Client", "Total Contract Value", "Valuations to Date", "Paid to Date", "Current Due", "Overdue", "Retention Due"])
    ws.append([301, "Barracks Site", "Alpha Builders", 300000, 200000, 160000, 40000, None, 0])
    wb.save(folder / "Turnover.xlsx")
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Turnover", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    assert fake_claude.calls == []
    docs = admin.get("/api/documents?limit=500&from=2000-01-01").json()
    book = next(d for d in docs if d["name"] == "Turnover.xlsx")
    assert "3 turnover tables with 6 job rows and 21 turnover figures" in book["error"]
    yt = admin.get("/api/year?year=2026").json()
    rows = {r["job_no"]: r for r in yt["rows"]}
    assert rows["C302"]["months"] == {"2026-01": 25000, "2026-04": 40000, "2026-06": 2000, "2026-11": 18000, "2026-12": 15000} and rows["C302"]["value"] == 100000
    assert rows["C301"]["value"] == 200000 and rows["C301"]["contract"] == 300000 and rows["C301"]["sheet_value"] == 200000
    assert rows["C303"]["value"] == 300000 and rows["C303"]["variations"] == 100000 and rows["C303"]["contract"] == 350000.45
    assert rows["C304"]["value"] == 0 and rows["C304"]["carry_over"] == 180000
    j4 = admin.get("/api/jobs", params={"name": "Athlone Site (job 304)", "from": "2026-01-01", "to": "2026-12-31"}).json()
    rec = [d for d in j4["documents"] if d["group"] == "record"]  # a row with no month figure is still on the page, with its story
    assert len(rec) == 1 and rec[0]["net_amount"] is None and "No turnover figure on this row for the year." in rec[0]["summary"] and j4["revenue"] == 0
    assert yt["totals"]["value"] == 600000 and yt["totals"]["by_month"]["2026-01"] == 65000
    cl = {c["name"]: c for c in admin.get("/api/clients?from=2026-01-01&to=2026-12-13").json()}
    a = cl["Alpha Builders"]
    assert {p["job_no"]: p["contract"] for p in a["jobs"]} == {"C301": 300000, "C302": 150000}  # the 2026 view uses the 2026 sheet's own contract
    assert {p["job_no"]: p["revenue"] for p in a["jobs"]} == {"C301": 200000, "C302": 100000}
    assert {p["job_no"]: p["wih"] for p in a["jobs"]} == {"C301": 100000, "C302": 50000} and not any(p["sheet_mismatch"] for p in a["jobs"])
    assert {p["job_no"]: p["sheet_value"] for p in a["jobs"]} == {"C301": 200000, "C302": 100000}
    jp = admin.get("/api/jobs", params={"name": "Barracks Site (job 301)", "from": "2026-01-01", "to": "2026-12-31"}).json()
    assert jp["contract"] == 300000 and jp["quoted_margin"] == 29 and jp["sheet_value"] == 200000
    assert jp["contract_full"] >= jp["contract"] and jp["budget_cost"] == round(jp["contract_full"] * (1 - 0.29), 2)  # the budget is the whole job's contract, never a later year's carry-over and jp["sheet_mismatch"] is False and jp["revenue"] == 200000
    assert jp["record"]["paid_to_date"] == 160000 and jp["wih"] == 100000
    # rows written by an older parser are read again by the next sync, file unchanged
    import json
    from app import db
    with db.connect() as conn:
        sheet_id = conn.execute("SELECT id FROM documents WHERE name = 'Turnover.xlsx › Turnover and WIH 2026'").fetchone()["id"]
        row_id = conn.execute("SELECT id FROM documents WHERE name = 'Turnover.xlsx › Turnover and WIH 2026 › C302 Weir Site › Jan 2026'").fetchone()["id"]
        old = json.loads(conn.execute("SELECT raw FROM documents WHERE id=?", (sheet_id,)).fetchone()["raw"]); old["parser"] = 1
        conn.execute("UPDATE documents SET raw=? WHERE id=?", (json.dumps(old), sheet_id))
        conn.execute("UPDATE documents SET net_amount=1, subtotal=1, total=1 WHERE id=?", (row_id,))
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    assert admin.get(f"/api/documents/{row_id}").json()["net_amount"] == 25000 and admin.get(f"/api/documents/{sheet_id}").json()["raw"]["parser"] == jobtable.PARSER_VERSION
    # 2027: that sheet's own row
    a27 = {c["name"]: c for c in admin.get("/api/clients?from=2027-01-01&to=2027-12-31").json()}["Alpha Builders"]
    assert [(p["job_no"], p["contract"], p["revenue"]) for p in a27["jobs"]] == [("C301", 120000, 0)]


def test_a_row_whose_month_cells_are_text_still_counts_its_value_and_its_invoices_find_it(admin, fresh_db, fake_claude, tmp_path):
    folder = tmp_path / "Turnover"; folder.mkdir()
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    m = [None] * 12
    typed = ["C265", "XYZ 051", 0.35, "Delta Air Systems", 4100, None, 4100, *m, 4100, 1435, 0]
    typed[7 + 2] = "4,100 "  # typed as text with a trailing space: a figure all the same
    unreadable = ["C266", "QRS060 x 72nr", 0.35, "Delta Air Systems", 210000, None, 210000, *m, 20000, 7000, 189000]
    unreadable[7 + 4] = "see valuation"  # no month cell can be read: the Value column counts, dated 1 January
    _year_sheet(wb.create_sheet("Turnover and WIH 2026"), 2024, [typed, unreadable], bottom=False)
    wb.save(folder / "Turnover.xlsx")
    (folder / "XYZ051 fixings.pdf").write_bytes(b"%PDF-1.4 arn")  # no job number, the site code only
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Turnover", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=500&from=2000-01-01").json()}
    assert docs["Turnover.xlsx › Turnover and WIH 2026 › C265 XYZ 051 › Mar 2026"]["net_amount"] == 4100
    fallback = docs["Turnover.xlsx › Turnover and WIH 2026 › C266 QRS060 x 72nr › Turnover 2026"]
    assert fallback["net_amount"] == 20000 and fallback["issue_date"] == "2026-01-01"
    assert docs["XYZ051 fixings.pdf"]["project"] == "XYZ 051 (job 265)"
    jp = admin.get("/api/jobs", params={"name": "XYZ 051 (job 265)", "from": "2026-01-01", "to": "2026-12-31"}).json()
    assert jp["revenue"] == 4100 and jp["sheet_value"] == 4100 and jp["sheet_mismatch"] is False and jp["sheet"]["cells"] == {"2026-03": "4,100"}
    assert jp["revenue_by_file"] == [{"file": "Turnover.xlsx › Turnover and WIH 2026", "revenue": 4100, "rows": 1}]  # the figure says which workbook it comes from
    assert {d["name"] for d in jp["documents"]} == {"Turnover.xlsx › Turnover and WIH 2026 › C265 XYZ 051 › Mar 2026", "XYZ051 fixings.pdf"}
    jn = admin.get("/api/jobs", params={"name": "QRS060 x 72nr (job 266)", "from": "2026-01-01", "to": "2026-12-31"}).json()
    assert jn["revenue"] == 20000 and jn["sheet_mismatch"] is False and jn["sheet"]["cells"] == {"2026-05": "see valuation"}


def test_an_older_copy_of_the_workbook_counts_nowhere_and_a_job_spelt_two_ways_is_one_job(admin, fresh_db, fake_claude, tmp_path):
    import os
    folder = tmp_path / "Turnover"; folder.mkdir(); (folder / "Superceeded Copies").mkdir()
    m = [None] * 12
    # the current workbook: the Retention sheet says "XYZ 051", the year sheet "XYZ051"
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    row = ["C301", "XYZ051", 0.35, "Delta Air Systems", 4100, None, 4100, *m, 4100, 1435, 0]; row[7 + 1] = 4100
    _year_sheet(wb.create_sheet("Turnover and WIH 2026"), 2024, [row], bottom=False)
    ws = wb.create_sheet("Retention")
    ws.append(["Job Nr", "Project", "Client", "Total Contract Value", "Valuations to Date", "Paid to Date", "Current Due", "Overdue", "Retention Due"])
    ws.append([301, "XYZ 051", "Delta Air Systems", 4100, 4100, 4100, 0, None, 0, "0% retention"])
    wb.save(folder / "Turnover.xlsx")
    # the old job-costing workbook next to it: JOB SUMMARY sheets with the invoices raised on each job, the same job among them
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    _job_sheet(wb.create_sheet("301"), "XYZ 051", "301", [("Invoice 1", 2500.5, datetime(2026, 2, 10), "Y"), ("Invoice 2", 1599.5, datetime(2026, 4, 2), "N")])
    _job_sheet(wb.create_sheet("250"), "Old Depot", "250", [("Invoice 1", 7000, datetime(2024, 5, 1), "Y")])  # a job the turnover workbook has not got: its invoices are its turnover
    wb.save(folder / "Vista Job Summary.xlsx")
    (folder / "Invoices").mkdir(); (folder / "Invoices" / "INV 2001.pdf").write_bytes(b"%PDF-1.4 inv2001")  # the copy of the job sheet's Invoice 1: same net, close date, no job named anywhere
    fake_claude.by_name["INV 2001.pdf"] = {**CANNED["sales"], "counterparty": "Delta Air Systems", "document_number": "INV 2001", "issue_date": "2026-02-12", "due_date": "2026-03-12", "subtotal": 2500.5, "vat_amount": 0, "total": 2500.5, "project": None}
    # an older copy in a subfolder, with the same sheet and other figures
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    old = ["C301", "XYZ051", 0.35, "Delta Air Systems", 4100, None, 4100, *m, 9999, 1435, 0]; old[7 + 3] = 9999
    _year_sheet(wb.create_sheet("Turnover and WIH 2026"), 2024, [old], bottom=False)
    path = folder / "Superceeded Copies" / "Turnover 2024.xlsx"; wb.save(path)
    st = os.stat(path); os.utime(path, (st.st_atime - 86400 * 30, st.st_mtime - 86400 * 30))
    # and an even older copy connected as a second source, the sheet spelt "Turnover & WIH 2026"
    other = tmp_path / "Old Turnover"; other.mkdir()
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    old2 = ["C301", "XYZ051", 0.35, "Delta Air Systems", 4100, None, 4100, *m, 7777, 1435, 0]; old2[7 + 4] = 7777
    _year_sheet(wb.create_sheet("Turnover & WIH 2026"), 2024, [old2], bottom=False)
    path2 = other / "Turnover copy.xlsx"; wb.save(path2)
    st = os.stat(path2); os.utime(path2, (st.st_atime - 86400 * 60, st.st_mtime - 86400 * 60))
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Turnover", "local_folder": str(folder)}).json()
    src2 = admin.post("/api/admin/sources", json={"kind": "local", "name": "Old Turnover", "local_folder": str(other)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    admin.post(f"/api/admin/sources/{src2['id']}/sync"); wait_sync()
    jp = admin.get("/api/jobs", params={"name": "XYZ 051 (job 301)", "from": "2026-01-01", "to": "2026-12-31"}).json()
    assert jp["revenue"] == 4100 and jp["sheet_value"] == 4100 and jp["sheet_mismatch"] is False and jp["all_time"]["revenue"] == 4100
    assert {d["name"] for d in jp["documents"] if d["group"] == "revenue"} == {"Turnover.xlsx › Turnover and WIH 2026 › C301 XYZ051 › Feb 2026"}
    assert {d["name"] for d in jp["documents"] if d["group"] == "invoice"} == {"INV 2001.pdf", "Vista Job Summary.xlsx › 301 › Invoice 2"}  # the job sheet's invoices: listed, not added (4,100 + 4,100 was the bug); the copy stands for Invoice 1 and is on the job through it
    assert jp["docs"] == 0 and jp["sales_docs"] == 2 and jp["by_supplier"] == [] and jp["revenue_by_file"] == [{"file": "Turnover.xlsx › Turnover and WIH 2026", "revenue": 4100, "rows": 1}]
    old_job = admin.get("/api/jobs", params={"name": "Old Depot (job 250)"}).json()
    assert old_job["revenue"] == 7000 and old_job["all_time"]["revenue"] == 7000  # no turnover workbook row: the job sheet's invoices are its turnover
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=500&from=2000-01-01").json()}
    assert docs["Turnover.xlsx › Turnover and WIH 2026 › C301 XYZ051 › Feb 2026"]["project"] == "XYZ 051 (job 301)"  # one name per job
    cl = {c["name"]: c for c in admin.get("/api/clients?from=2026-01-01&to=2026-12-31").json()}
    assert [(p["name"], p["revenue"], p["wih"]) for p in cl["Delta Air Systems"]["jobs"]] == [("XYZ 051 (job 301)", 4100, 0)]
    assert admin.get("/api/year?year=2026").json()["totals"]["value"] == 4100  # the older copies' 9,999 and 7,777 count nowhere
    assert [d["name"] for d in jp["documents"] if d["group"] == "revenue"] == ["Turnover.xlsx › Turnover and WIH 2026 › C301 XYZ051 › Feb 2026"]
    assert admin.get("/api/summary?from=2026-01-01&to=2026-12-31").json()["totals"]["revenue"] == 4100
