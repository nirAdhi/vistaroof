"""Supplier templates: one sample per template (supplier wording only, generic sites), the job resolution order,
the unit → job map, a credit memo taking its invoice's job, overheads apart, and the company's own invoice."""
from __future__ import annotations

from app import analytics, db, extract, jobs, settings, templates

JD = {jobs.ref_from("C270"): {"key": jobs.ref_from("C270"), "name": "Riverside (job 270)", "words": {"riverside"}, "code": None},
      jobs.ref_from("C238"): {"key": jobs.ref_from("C238"), "name": "Harbour Quay Blk 2 (job 238)", "words": {"harbour", "quay", "blk"}, "code": None},
      jobs.ref_from("C252"): {"key": jobs.ref_from("C252"), "name": "Harbour Quay Blk 3 (job 252)", "words": {"harbour", "quay", "blk"}, "code": None},
      jobs.ref_from("C261"): {"key": jobs.ref_from("C261"), "name": "Mill Lane (job 261)", "words": {"mill", "lane"}, "code": "ZAZ082"}}
INV = {"doc_type": "supplier_invoice", "direction": "money_out", "counterparty": "Some Reader Name", "flags": []}


def _read(text: str, name: str = "x.pdf", fields: dict | None = None, **kw) -> dict:
    f = extract.derive({**INV, **(fields or {})})
    return templates.apply(f, text, name, JD, derive=extract.derive, is_company=extract.is_company, **kw)


def test_rules_file_loads_and_every_template_has_a_match_rule():
    loaded, errors = templates.load()
    assert not errors and len(loaded) >= 19 and {t["id"] for t in loaded} >= {"iko", "soprema", "fixfast", "own_company", "overhead_suppliers"}


def test_iko_customer_reference_totals_and_a_credit_memo_from_its_invoice(fresh_db):
    text = "IKO Limited\nInvoice No SPI-012345\nCustomer Reference: C270 ORDER 04\nMembrane 10 rolls 1,000.00\nSub-Total 1,000.00\nTotal VAT 230.00\nTotal EUR Incl. VAT 1,230.00"
    d = _read(text)
    assert (d["template"], d["counterparty"], d["document_number"], d["project"]) == ("iko", "IKO Limited", "SPI-012345", "Riverside (job 270)")
    assert (d["subtotal"], d["vat_amount"], d["total"], d["category"]) == (1000.0, 230.0, 1230.0, "materials_roofing")
    assert d["template_from"]["job"] == "Customer Reference: C270 ORDER 04" and d["template_from"]["total"] == "Total EUR Incl. VAT: 1,230.00"
    credit = "IKO Limited\nCredit Memo SPCM-000777\nYour Reference: credit overcharge on inv SPI-012345\nSub-Total 100.00\nTotal VAT 23.00\nTotal EUR Incl. VAT 123.00"
    c = _read(credit, invoice_job=lambda sup, num: "Riverside (job 270)" if num == "SPI-012345" else None)
    assert c["doc_type"] == "credit_note" and c["sign"] == -1 and c["project"] == "Riverside (job 270)" and "the invoice it credits" in c["template_from"]["job"]


def test_job_resolution_order_number_then_site_then_ambiguous_then_none():
    key, hits, how = templates.job_candidates("C238 BLK2", JD)
    assert how == "job number" and JD[key]["name"].startswith("Harbour Quay Blk 2")
    key, hits, how = templates.job_candidates("ZAZ082 vents", JD)
    assert how == "site code" and JD[key]["name"].startswith("Mill Lane")
    key, hits, how = templates.job_candidates("Riverside apartments", JD)
    assert how == "site name" and JD[key]["name"].startswith("Riverside")
    key, hits, how = templates.job_candidates("Harbour Quay", JD)
    assert key is None and how == "ambiguous" and len(hits) == 2
    assert templates.job_candidates("Somewhere else", JD) == (None, [], "none")
    d = _read("MAX FASTENER SPECIALISTS LTD\nYour Ref: Harbour Quay\nTotal Net 200.00\nVAT Total 46.00\nTotal Due 246.00")
    assert "job_ambiguous" in d["flags"] and d["project"] == "Harbour Quay" and "names 2 jobs" in d["template_from"]["job"]
    d = _read("MAX FASTENER SPECIALISTS LTD\nYour Ref:\nJob Ref: nowhere known\nTotal Net 200.00\nVAT Total 46.00\nTotal Due 246.00")
    assert d["template"] == "max_fastener" and d["counterparty"] == "Max Fastener Specialists Ltd" and d["project"] == "nowhere known" and d["subtotal"] == 200.0


def test_soprema_reads_the_totals_box_not_the_terms_or_the_page_number():
    text = ("SOPREMA LTD - IRELAND\nINVOICE No. 51234\nRef: C270 RIVERSIDE\nMembrane 2 rolls 812.40\nTotal ex. tax 812.40\nVAT 23% 186.85\nTotal incl. tax 999.25\n"
            "Page 2\nTerms of Sale\nDeliveries of less than 4,000.00 excluding VAT carry a charge\nTotal 4,000.00")
    d = _read(text)
    assert (d["template"], d["document_number"], d["subtotal"], d["vat_amount"], d["total"]) == ("soprema", "51234", 812.40, 186.85, 999.25)
    assert d["project"] == "Riverside (job 270)" and d["category"] == "materials_roofing"
    skip = _read("SOPREMA LTD - IRELAND\nINVOICE No. 57506\nRef: C270 RIVERSIDE\nSkip hire and waste removal 300.00\nTotal ex. tax 300.00\nVAT 23% 69.00\nTotal incl. tax 369.00", fields={"category": "waste_disposal"})
    assert skip["category"] == "waste_disposal" and "skip" in skip["template_from"]["category"]


def test_bauder_bryko_alupress_abberanville_tj_omahony():
    d = _read("Bauder Ltd\nInvoice 50012345\nProject: Riverside Canteen Roof\nTotal Net 500.00\nTotal VAT 115.00\nTotal Amount 615.00")
    assert (d["template"], d["document_number"], d["project"], d["total"]) == ("bauder", "50012345", "Riverside (job 270)", 615.0)
    c = _read("Bauder Ltd\nCredit Note 60012345\nProject: Riverside\nTotal Net 50.00\nTotal VAT 11.50\nTotal Amount 61.50")
    assert c["doc_type"] == "credit_note" and c["sign"] == -1
    d = _read("BRYKO Ltd\nBagged Aggregates\nDeliver To: Riverside, Dublin\nSand 20 bags 100.00\nNet Total 100.00\nVAT 23.00\nTotal Due 123.00")
    assert (d["template"], d["project"], d["subtotal"]) == ("bryko", "Riverside (job 270)", 100.0)
    d = _read("alupress ltd\nReference: 32104 C252 HARBOUR QUAY BLK 3\nSubtotal 800.00\nTotal Tax 184.00\nTotal EUR 984.00")
    assert d["template"] == "alupress" and d["project"].startswith("Harbour Quay Blk 3") and d["template_from"]["job"].startswith("Reference: C252")
    dn = _read("alupress ltd\nReference: DN 4455\nSubtotal 800.00\nTotal Tax 184.00\nTotal EUR 984.00")
    assert dn["project"] is None and "(not a job)" in dn["template_from"]["job"]
    d = _read("Abberanville Ltd Trading as Dublin Steel Pressings\nSALES INVOICE SI-1\nReference: ZAZ082 vent units\nTotal Net 4,929.21\nVAT 1,133.68\nTotal 6,062.89")
    assert (d["template"], d["subtotal"], d["total"], d["project"]) == ("abberanville", 4929.21, 6062.89, "Mill Lane (job 261)")
    d = _read("TJ O MAHONY (KILSHANE)\nYour Reference: C270-RIVERSIDE B1\nTotal Goods 300.00\nTotal VAT 69.00\nTotal Due 369.00")
    assert (d["template"], d["project"], d["total"]) == ("tj_omahony", "Riverside (job 270)", 369.0)


def test_fixfast_sedumextra_nophadrain_euro_quality_md_protect_moy():
    d = _read("FIXFAST Ltd\nAylesford Kent\nInvoice Date 01/04/26\nYOUR ORDER NO. C238 HARBOUR\nFixings 100 451.24\nTOTAL 451.24")
    assert (d["template"], d["issue_date"], d["subtotal"], d["vat_amount"], d["total"]) == ("fixfast", "2026-04-01", 451.24, 0.0, 451.24) and "reverse_charge" in d["flags"]
    assert d["project"].startswith("Harbour Quay Blk 2")
    yard = _read("FIXFAST Ltd\nYOUR ORDER NO. D12C965 yard\nTOTAL 10.00")
    assert yard["project"] is None
    d = _read("SedumExtra B.V.\nVerkoopfactuur V0001\nReference: C270 RIVERSIDE\nSedum 21.790,00\nTotal excl. VAT 21.790,00")
    assert (d["template"], d["subtotal"], d["total"], d["vat_amount"], d["project"]) == ("sedumextra", 21790.0, 21790.0, 0.0, "Riverside (job 270)")
    po = _read("NOPHADRAIN\nOrder confirmation OC-1\nYour ref: C270\nNet amount 5,000.00")
    assert po["doc_type"] == "purchase_order" and po["treatment"] != "expense"
    d = _read("EURO QUALITY CLADDING\nInvoice 0000012345\nCustomer Order: C261 ZAZ082\nNET 2,000.00\nVAT 460.00\nTOTAL 2,460.00", name="Roofs R Us Ltd - HSBC remittance.pdf", fields={"counterparty": "HSBC"})
    assert (d["template"], d["counterparty"], d["document_number"], d["project"]) == ("euro_quality_cladding", "Euro Quality Cladding", "0000012345", "Mill Lane (job 261)")
    d = _read("MD Protect Safety Systems LTD\nInvoice PRO026-418\nCost Center: Harbour Quay, Block 3\nSubtotal excl taxes 9,167.00\nVAT 0% 0.00\nTotal EUR 9,167.00")
    assert (d["template"], d["document_number"], d["total"], d["category"]) == ("md_protect", "PRO026-418", 9167.0, "subcontractor")
    d = _read("MOY Materials\nShipping Address: Riverside\nReference: not invoiced in error\nUntaxed Amount 100.00\nVAT 23.00\nTotal 123.00")
    assert d["template"] == "moy" and "needs_review" in d["flags"] and d["project"] == "Riverside (job 270)"


def test_romat_subcontractor_sheet_rainshield_and_the_unit_map(fresh_db):
    d = _read("ROMAT CONSTRUCTION LIMITED\nDay work Riverside 8,148.00\nSUBTOTAL 8,148.00\nVAT to be accounted for by principal\nTOTAL PAYABLE 8,148.00", fields={"project": "Riverside"})
    assert (d["template"], d["subtotal"], d["vat_amount"], d["total"], d["project"]) == ("romat", 8148.0, 0.0, 8148.0, "Riverside")
    d = _read("Invoice 14\nRiverside\nDay work 2 men 3,090.00\nSubtotal 3,090.00\nHarbour Quay Blk 2\nDay work 7,826.00\nSubtotal 7,826.00\nGross Pay 10,916.00\nVat to be applied by the principal contractor", name="Invoice 14.xlsx")
    assert (d["template"], d["subtotal"], d["total"], d["category"]) == ("subcontractor_sheet", 10916.0, 10916.0, "subcontractor")
    old = _read("Riverside roof 500.00 included in the last invoice\nDay work 300.00\nInvoice Total 300.00\nVAT on this supply to be accounted for by the Principal Contractor")
    assert old["subtotal"] == 300.0
    # unit bills: the map empty, the reader's job stands; the map filled, the lines are split by job and the client set
    text = "Rainshield Roofing LTD\nPrice work\n6914 SYD 10 units 3,360.00\nNRT080 2 units 480.00\nSubtotal 3,840.00\nRCT 20% 768.00\nTotal 3,072.00"
    d = _read(text, fields={"project": "somewhere"})
    assert (d["template"], d["subtotal"], d["total"], d["project"]) == ("rainshield_vladmic", 3840.0, 3840.0, "somewhere") and "cost" in d["template_from"]["total"]
    templates.save_unit_map("Unit Client", {"6914 SYD": "C238", "NRT080": "C252"})
    d = _read(text, fields={"project": "somewhere"})
    assert [(p["site"], p["amount"]) for p in d["site_split"]] == [("Harbour Quay Blk 2 (job 238)", 3360.0), ("Harbour Quay Blk 3 (job 252)", 480.0)]
    assert d["project"].startswith("Harbour Quay Blk 2") and "unit codes" in d["template_from"]["job"]
    one = _read("Rainshield Roofing LTD\n6914 SYD 10 units 3,360.00\nSubtotal 3,360.00\nTotal 2,688.00")
    assert one["project"].startswith("Harbour Quay Blk 2") and one["template_from"]["job"] == "unit map"
    none = _read("Rainshield Roofing LTD\nXYZ 10 units 3,360.00\nSubtotal 3,360.00\nTotal 2,688.00", fields={"project": "somewhere"})
    assert none["project"] is None and none["client"] == "Unit Client"
    assert templates.unit_map() == {"client": "Unit Client", "units": {"6914 SYD": "C238", "NRT080": "C252"}}


def test_the_companys_own_invoice_is_revenue_and_overheads_sit_apart(fresh_db):
    settings.set_many({"company_name": "Roofs R Us Limited"})
    own = _read("Roofs R Us Limited\nInvoice C274\nTo: A Client\nTotal 10,000.00", name="Roofs R Us Ltd Invoice C274.pdf", fields={"counterparty": "A Client", "subtotal": 10000.0, "total": 10000.0})
    assert own["template"] == "own_company" and own["doc_type"] == "sales_invoice" and own["treatment"] == "revenue"
    fuel = _read("Perx Reward fuel statement\nTotal 400.00", fields={"counterparty": "Perx", "category": "vehicle_fuel", "subtotal": 400.0, "total": 400.0})
    assert fuel["template"] == "overhead_suppliers" and fuel["category"] == "overhead" and fuel["treatment"] == "expense"
    docs = [{"id": 1, "treatment": "expense", "model": "ollama/x", "counterparty": "Perx", "category": "overhead", "net_amount": 400.0, "total": 400.0, "flags": [], "name": "f.pdf", "sign": 1},
            {"id": 2, "treatment": "expense", "model": "ollama/x", "counterparty": "Board Co", "category": "materials_roofing", "net_amount": 100.0, "total": 123.0, "flags": [], "name": "b.pdf", "sign": 1}]
    totals = analytics._money(docs, None, None)[0]
    assert (totals["expenses"], totals["overheads"], totals["other_costs"], totals["materials"]) == (500.0, 400.0, 400.0, 100.0)


def test_the_pass_writes_the_template_and_a_hand_edit_is_left(fresh_db):
    sid = db.create_source("local", "Box", local_folder=str(fresh_db))
    ids = []
    for key in ("a", "b"):
        ids.append(db.upsert_file_metadata({"source": "local", "source_ref": sid, "source_id": f"x:{key}", "name": f"{key}.pdf", "mime": "application/pdf",
                                            "folder": "", "web_link": "", "size": 1, "modified_at": "2026-01-01T00:00:00+00:00"}))
        db.save_extraction(ids[-1], {"doc_type": "supplier_invoice", "direction": "money_out", "treatment": "expense", "counterparty": "Wrong Name", "total": 10.0, "subtotal": 10.0, "vat_amount": 0.0, "net_amount": 10.0, "flags": []}, "ollama/x")
    db.update_document(ids[1], {"counterparty": "Kept By Hand"}, {})
    text = "IKO Limited\nInvoice No SPI-012345\nCustomer Reference: C270 ORDER 04\nSub-Total 1,000.00\nTotal VAT 230.00\nTotal EUR Incl. VAT 1,230.00"
    for i in ids:
        row = db.get_document(i)
        tpl = templates.apply({k: row.get(k) for k in ("doc_type", "direction", "counterparty", "document_number", "subtotal", "vat_amount", "total", "net_amount", "category", "project")} | {"flags": []}, text, row["name"], JD, derive=extract.derive)
        db.apply_template(i, tpl)
    a, b = db.get_document(ids[0]), db.get_document(ids[1])
    assert (a["template"], a["counterparty"], a["net_amount"], a["project"], a["project_read"]) == ("iko", "IKO Limited", 1000.0, "Riverside (job 270)", "Riverside (job 270)")
    assert a["template_from"]["job"].startswith("Customer Reference") and "template" in a["flags"]
    assert b["counterparty"] == "Kept By Hand" and b["template"] is None and b["net_amount"] == 10.0
    assert db.template_counts() == {"iko": 1} and db.job_of_invoice("IKO Ltd", "spi-012345") == "Riverside (job 270)"
    assert db.mark_scan_stale(None, ["iko"]) == 1 and db.mark_scan_stale("nobody", []) == 0


def test_an_overhead_takes_its_group_from_the_supplier_word_then_the_readers_category(fresh_db):
    from app import overheads

    fin = _read("Perx Reward fuel statement\nTotal 400.00", fields={"counterparty": "Perx", "category": "vehicle_fuel", "subtotal": 400.0, "total": 400.0})
    assert (fin["category"], fin["overhead_group"]) == ("overhead", "Finance & bank") and fin["template_from"]["overhead_group"] == "supplier: Perx"
    hotel = _read("Legend Hotel\nRoom, 2 nights\nTotal 300.00", fields={"counterparty": "Legend Hotel Dublin", "category": "travel", "subtotal": 300.0, "total": 300.0})
    assert hotel["template"] == "overhead_suppliers" and hotel["overhead_group"] == "Accommodation & safety"  # a group word recognises the supplier too
    tyres = _read("Modern Tyres\nTotal 180.00", fields={"counterparty": "Modern Tyres Ltd", "category": None, "subtotal": 180.0, "total": 180.0})
    assert tyres["overhead_group"] == "Vehicles & fuel"
    words = overheads.words()
    assert overheads.group_for("Nowhere Garage", "vehicle_other", words) == ("Vehicles & fuel", "the reader's category (vehicle other)")
    assert overheads.group_for("Office Supplies Co", "office_admin", words)[0] == "Premises & admin"
    assert overheads.group_for("Bin Co", "waste_disposal", words)[0] == "Small tools & bins"
    assert overheads.group_for("Plant Co", "equipment_hire", words)[0] == "Equipment"
    assert overheads.group_for("Seaview B&B", None, words) == ("Accommodation & safety", "hotel / accommodation words")
    assert overheads.group_for("Unknown Co", "other", words) == ("Other overheads", "no supplier word, no telling category")
    assert overheads.group_for("Unknown Co", "overhead", words)[0] == "Other overheads"  # "overhead" itself says nothing
    assert overheads.check_words({"Vehicles & fuel": ["x"]}) is None and "unknown group" in overheads.check_words({"Vans": ["x"]})
    assert templates._check({"id": "t", "match": {"supplier": ["x"]}, "groups": {"Equipment": ["y"]}}).startswith("groups: only an overhead")


def test_the_overheads_card_the_filter_and_a_group_set_by_hand_that_nothing_overwrites(admin, fresh_db):
    from app import overheads
    from app.sources import FileMeta

    def stored(name: str, who: str, raw_cat: str | None, group: str | None = None) -> int:
        meta = FileMeta("local", 1, f"x:{name}", name, "application/pdf", "Docs", "", 10, "2026-05-01T00:00:00+00:00")
        doc_id = db.upsert_file_metadata(meta.as_dict())
        f = {"doc_type": "supplier_invoice", "direction": "money_out", "treatment": "expense", "sign": 1, "counterparty": who, "issue_date": "2026-05-01",
             "subtotal": 400.0, "total": 400.0, "net_amount": 400.0, "category": "overhead", "raw": {"category": raw_cat}, "template": "overhead_suppliers"}
        if group:
            f["overhead_group"] = group
        db.save_extraction(doc_id, f, "ollama/x")
        return doc_id

    a = stored("fuel.pdf", "Nowhere Fuels", "vehicle_fuel")  # read by an older build: no group yet
    b = stored("perx.pdf", "Perx", "vehicle_fuel", "Finance & bank")  # read by this build
    assert overheads.persist() == 1  # a: Vehicles & fuel from the reader's category in the stored answer; b already right
    docs = {d["name"]: d for d in admin.get("/api/documents?from=2026-01-01").json()}
    assert (docs["fuel.pdf"]["overhead_group"], docs["fuel.pdf"]["overhead_group_by"], docs["perx.pdf"]["overhead_group"]) == ("Vehicles & fuel", "rules", "Finance & bank")
    tree = {c["name"]: c for c in admin.get("/api/clients?from=2026-01-01&to=2026-12-31").json()}
    own = next(pj for pj in tree["(no client)"]["jobs"] if pj["name"] == jobs.NO_PROJECT)
    assert own["overhead_groups"] == [{"group": "Vehicles & fuel", "docs": 1, "expenses": 400.0}, {"group": "Finance & bank", "docs": 1, "expenses": 400.0}]
    assert own["overheads"] == 800.0
    assert "Vehicles & fuel" in admin.get("/api/meta").json()["overhead_groups"]
    # set by hand: the row is not a hand edit of the figures, and nothing overwrites the group from then on
    r = admin.patch(f"/api/documents/{a}", json={"overhead_group": "Equipment"})
    assert r.status_code == 200 and r.json()["overhead_group"] == "Equipment" and r.json()["overhead_group_by"] == "hand" and r.json()["overridden"] == 0
    assert admin.patch(f"/api/documents/{a}", json={"overhead_group": "Vans"}).status_code == 400
    assert overheads.persist() == 0
    db.save_extraction(a, {**db.get_document(a), "overhead_group": "Vehicles & fuel", "raw": {}}, "ollama/x")  # a re-read says fuel: the hand's group stays
    assert db.get_document(a)["overhead_group"] == "Equipment"
    assert db.apply_template(a, {**db.get_document(a), "overhead_group": "Vehicles & fuel"}) and db.get_document(a)["overhead_group"] == "Equipment"
    assert [d["name"] for d in admin.get("/api/documents?overhead_group=Equipment").json()] == ["fuel.pdf"]
    assert [d["name"] for d in admin.get("/api/documents?overhead_group=Finance%20%26%20bank").json()] == ["perx.pdf"]
    # the group cleared by hand stays cleared; a hand edit of the figures leaves the group alone
    assert admin.patch(f"/api/documents/{a}", json={"overhead_group": None, "total": 500.0}).json()["overhead_group"] is None
    assert db.get_document(a)["overridden"] == 1 and db.get_document(a)["total"] == 500.0


def test_the_admins_place_words_make_a_town_shared_by_two_jobs_name_neither(admin, fresh_db):
    """Admin → "Job → extra place words": a job named for a town, another job's site in that town that the sheet does
    not mention. With the town set on the other job, a line carrying the town alone names neither; the full site
    name still names its job. Saving sends the money documents through the text pass again."""
    from app import db, jobs
    docs = [{"id": 1, "model": "jobtable", "project": "Clonmore Navan (job 221)", "counterparty": "Oakfield Developments", "counterparty_role": "customer", "doc_type": "other", "raw": {"job_no": "C221", "sheet": "Retention"}},
            {"id": 2, "model": "jobtable", "project": "Boyne Weir (job 260)", "counterparty": "Pinecroft Builders", "counterparty_role": "customer", "doc_type": "other", "raw": {"job_no": "C260", "sheet": "Retention"}}]
    assert jobs.job_of_line("Day work Navan 2 men 480.00", jobs.directory(docs)) is None and jobs.job_of_line("Day work Clonmore Navan 2 men 480.00", jobs.directory(docs)) == "221"
    r = admin.put("/api/admin/place-words", json={"places": {"C260": " Navan ", "job 999": "Nowhere", "": "x", "C221": ""}})
    assert r.status_code == 200 and r.json()["places"] == {"260": "Navan", "999": "Nowhere"}
    assert admin.get("/api/admin/templates").json()["place_map"] == {"260": "Navan", "999": "Nowhere"}
    jd = jobs.directory(docs)
    assert jd["260"]["place"] == {"navan", "pinecroft", "builders"}
    assert jobs.job_of_line("Day work Navan 2 men 480.00", jd) is None
    assert jobs.job_of_line("Clonmore Navan 2 men 480.00", jd) == "221" and jobs.job_of_line("Boyne Weir Navan Blk D 240.00", jd) == "260"
    jobs.cached_directory()
    assert "Navan" in jobs._directory_cache[1]  # the readers' cached directory is rebuilt when the map changes
    admin.put("/api/admin/place-words", json={"places": {}})
    jobs.cached_directory()
    assert jobs.place_map() == {} and "Navan" not in jobs._directory_cache[1]
    assert db.mark_all_scan_stale() == 0  # nothing stored here to send through the pass
