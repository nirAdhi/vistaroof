"""Ollama provider: health check, text extraction before the model, request shape, JSON retry,
unreachable server, Claude fallback, truncation, Ask, and a sync end to end."""
from __future__ import annotations

import io
import json

import pytest

from app import ask, config, extract, llm, ollama, settings, sync, textract
from app.sources import FileContent, FileMeta

from conftest import jpeg_bytes, wait_sync
from fake_ollama import CANNED, FakeOllama, install_fake_ollama, pdf_with_text

INVOICE_TEXT = ("VISTA ROOFING LIMITED, Unit 77 Park West, Dublin 12. INVOICE INV-2026-014 Date 2026-03-04 Due 2026-04-03. "
                "Bill to John Murphy, 12 Oak Drive. Re-roof rear extension. Net 4200.00 VAT 567.00 TOTAL 4767.00. Unpaid.")
RECEIPT_TEXT = "CHADWICKS Cork 14/02/2026 Roof battens 86.00 Slate nails 12.50 Subtotal 98.50 VAT 22.66 TOTAL 121.16 VISA PAID"


def _meta(name: str, mime: str) -> FileMeta:
    return FileMeta("local", 1, f"x:{name}", name, mime, "Docs", "", 100, "2026-03-04T00:00:00+00:00")



def _no_how(parts):
    """A split's parts without the way each names its job (tested on its own in tests/test_home.py)."""
    return [{k: v for k, v in p.items() if k != "how"} for p in parts]

def test_health_reports_version_models_and_missing_model(monkeypatch):
    fake = FakeOllama(models=("qwen2.5:3b", "llama3.2:1b"))
    install_fake_ollama(monkeypatch, fake)
    fake.answers.append("OK")
    h = llm.health()
    assert h["ok"] and h["version"] == "0.40.14" and h["models"] == ["qwen2.5:3b", "llama3.2:1b"] and h["probe"] == "OK"
    assert fake.requests[-1]["options"]["num_predict"] == 5  # the probe is tiny
    monkeypatch.setattr(config, "OLLAMA_MODEL", "mistral:7b")
    h = ollama.health()
    assert h["ok"] is False and "ollama pull mistral:7b" in h["message"] and "not installed" in h["message"]
    fake.down = True
    h = ollama.health()
    assert h["ok"] is False and "not reachable" in h["message"] and config.OLLAMA_BASE_URL in h["message"]


def test_text_invoice_is_classified_with_the_required_request_shape(monkeypatch, fresh_db):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    settings.set_many({"company_name": "Vista Roofing Limited"})
    fields, model = extract.extract(_meta("INV-2026-014.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert model == "ollama/qwen2.5:3b"
    assert fields["doc_type"] == "sales_invoice" and fields["direction"] == "money_in" and fields["treatment"] == "revenue"
    assert fields["total"] == 4767.0 and fields["net_amount"] == 4200.0 and fields["counterparty"] == "John Murphy"
    assert fields["counterparty_role"] == "customer" and fields["category"] == "roof_repair" and fields["confidence"] == 0.9
    assert fields["summary"].startswith("Invoice issued") and fields["flags"] == ["text_only_model"] and fields["line_items"] == []
    assert fields["raw"]["attempts"] == 1
    req = fake.requests[-1]
    assert req["model"] == "qwen2.5:3b" and req["stream"] is False and req["keep_alive"] == "30m"
    assert req["options"]["temperature"] == 0 and req["options"]["num_ctx"] >= 8192
    assert req["format"]["type"] == "object" and req["format"]["properties"]["category"]["enum"] == extract.DOC_TYPES
    system, user = req["messages"][0]["content"], req["messages"][1]["content"]
    assert req["messages"][0]["role"] == "system" and "sales_invoice" in system and "Vista Roofing Limited" in system
    assert "<document_text>" in user and INVOICE_TEXT in user and "INV-2026-014.txt" in user
    assert len(system) < 3500  # the small-model prompt stays short


def test_the_invoice_total_line_corrects_the_reader_and_two_sites_split_it(fresh_db):
    from app import db
    text = ("Invoice\nDate: 19.11.2026\nTo: The Company\nFrom: J Roofer\nDescription Cost Total\nSite: Beta Quay Town\nDay work\n1 Men / Skilled felters 1 nr 300.00 300.00\n"
            "Due to pay 450.00\nTravel expenses 3 nr 50.00 150.00\nSite: Alpha Barracks Town\nBlock L\nCold roofs, primer, underlay 6nr 250.00 1500.00\nBlock M\n"
            "Built up roof system 2nr 950.00 1,900.00\nInvoice Total 4,300.00\nVat. No 1234567XX\nVat to be applied by the principle contractor\n")
    assert textract.invoice_total(text) == 4300 and textract.invoice_net(text) is None
    assert textract.site_sections(text, 4300) == [{"site": "Beta Quay Town", "amount": 900}, {"site": "Alpha Barracks Town", "amount": 3400}]
    assert textract.site_sections(text, 4000) is None and textract.site_sections("Site: One\nx 10", 10) is None  # the sections must add up; one site is no split
    read = {"treatment": "expense", "total": 2600.0, "subtotal": 2200.0, "vat_amount": 400.0, "net_amount": 2200.0, "flags": ["reverse_charge"]}
    fixed = extract.apply_text_total(read, text)
    assert (fixed["total"], fixed["subtotal"], fixed["vat_amount"], fixed["net_amount"]) == (4300, 4300, 0.0, 4300) and "total_from_text" in fixed["flags"]
    rc = extract.apply_text_total({**read, "total": 4300.5, "subtotal": 3900.0}, text)  # within a euro: the reader's total stands, but the reverse charge makes the net the total
    assert (rc["total"], rc["subtotal"], rc["vat_amount"], rc["net_amount"]) == (4300.5, 4300.5, 0.0, 4300.5) and "reverse_charge" in rc["flags"]
    assert textract.amount_in_text("Ex VAT 1,675.20 VAT 385.30 Total 2,060.50 EUR", 2060.5) and textract.amount_in_text("Total 2060.50", 2060.5) and textract.amount_in_text("Total 2 060,50", 2060.5)
    assert not textract.amount_in_text("Ex VAT 1,675.20 VAT 385.30 Total 2,060.50 EUR", 261278.0) and textract.amount_in_text("Due 500", 500.0) and not textract.amount_in_text("", 5.0)
    assert textract.vat_triple("S1675.2020.9480.00\nEx VAT 1,675.20\nVAT 23.00% 385.30\nTotal 2,060.50 EUR") == (1675.2, 385.3, 2060.5) and textract.vat_triple("nothing here 12") is None
    made_up = {"treatment": "expense", "total": 261278.0, "subtotal": 261278.0, "vat_amount": 0.0, "net_amount": 261278.0, "flags": ["text_only_model"]}
    box = extract.apply_text_total(made_up, "SALES INVOICE S1675.2020.9480.00\nEx VAT 1,675.20\nVAT 23.00% 385.30\nTotal 2,060.50 EUR")
    assert (box["total"], box["subtotal"], box["vat_amount"], box["net_amount"]) == (2060.5, 1675.2, 385.3, 1675.2) and "total_from_text" in box["flags"]  # the document's own VAT box over a figure written nowhere in it
    doubt = extract.apply_text_total(made_up, "Goods delivered\nThanks for your order")
    assert doubt["total"] == 261278.0 and "total_not_in_text" in doubt["flags"]  # nothing to take it from: marked
    md = "INV-9001\nSubtotal excl taxes 5,210.40\nVAT PAYABLE BY MAIN CONTRACTOR 0% of 5,210.40 0.00\nTotal EUR 5,210.40\nTotal taxes 0.00 EUR"
    assert textract.vat_triple(md) == (5210.4, 0.0, 5210.4) and textract.invoice_total(md) == 5210.4  # a 0.00 VAT line; "Total EUR" is a labelled total
    md_read = extract.apply_text_total({"treatment": "expense", "total": 6100.0, "subtotal": 6100.0, "vat_amount": 0.0, "net_amount": 6100.0, "flags": []}, md)
    assert (md_read["total"], md_read["subtotal"], md_read["vat_amount"]) == (5210.4, 5210.4, 0.0) and "reverse_charge" in md_read["flags"]
    romat = "INVOICE # 77\n1.00 50.00 50.00\nSUBTOTAL 6,420.00\nTOTAL GROSS\nTOTAL PAYABLE € 6,420.00\nTHANK YOU FOR YOUR BUSINESS!"
    assert textract.invoice_total(romat) == 6420.0 and extract.apply_text_total({"treatment": "expense", "total": 4900.0, "subtotal": 4900.0, "vat_amount": 0.0, "net_amount": 4900.0, "flags": []}, romat)["total"] == 6420.0
    plain = {"treatment": "expense", "total": 123.0, "subtotal": 100.0, "vat_amount": 23.0, "flags": []}
    assert extract.apply_text_total(plain, "Goods 100.00\nVAT 23.00\nInvoice Total 123.00") is plain  # no reverse charge, within a euro: untouched
    cat = extract.category_from_text({"treatment": "expense", "category": "roof_installation", "counterparty": "J Roofer", "summary": "Invoice", "flags": []}, text)
    assert cat["category"] == "subcontractor" and cat["flags"] == ["category_from_text"]  # "Day work", "Skilled felters": labour, whatever income category the reader gave
    assert extract.category_from_text({"treatment": "expense", "category": "tools", "flags": []}, text)["category"] == "tools"  # a usable category stands
    with_vat = extract.apply_text_total({"treatment": "expense", "total": 100.0, "subtotal": 81.3, "vat_amount": 18.7, "flags": []}, "Goods 1000.00\nSubtotal 1,000.00\nVAT 23% 230.00\nInvoice total 1,230.00")
    assert (with_vat["subtotal"], with_vat["vat_amount"], with_vat["total"]) == (1000, 230, 1230)
    with db.connect() as conn:
        conn.execute("INSERT INTO documents (source, source_ref, source_id, name, mime, status, doc_type, direction, treatment, sign, counterparty, total, subtotal, net_amount, flags, overridden, model) VALUES ('local', 1, 'c', 'c.xlsx', 'x', 'done', 'supplier_invoice', 'money_out', 'expense', 1, 'J Roofer', 2600, 2200, 2200, '[]', 0, 'ollama/x')")
        did = conn.execute("SELECT id FROM documents WHERE name='c.xlsx'").fetchone()["id"]
    assert db.apply_text_total(did, fixed) is True
    db.set_text_refs(did, "", textract.site_sections(text, 4300))
    row = db.get_document(did)
    assert (row["total"], row["net_amount"]) == (4300, 4300) and json.loads(row["site_split"])[1]["amount"] == 3400


def test_a_quote_whose_text_says_invoice_is_an_invoice(fresh_db):
    from app import db
    inv = ("This is a PDF rendering of an electronic invoice\nInvoice\nTO The Company\nFROM Guard Rail Ltd\nINVOICE NUMBER INV-5001\nISSUE DATE 18/11/26\nPAYMENT DUE DATE 18/12/26\n"
           "Supply and install lifeline 1 EA 8,000.00 0% 8,000.00\nSubtotal excl taxes 8,000.00\nVAT PAYABLE BY MAIN CONTRACTOR 0% of 8,000.00 0.00\nTotal EUR 8,000.00")
    read = extract.derive({"doc_type": "quote_estimate", "direction": "money_out", "counterparty": "Guard Rail Ltd", "counterparty_role": "supplier", "subtotal": 8000.0, "vat_amount": 0.0, "total": 8000.0, "flags": []})
    assert read["treatment"] in ("pipeline", "commitment")  # a quote counts nothing as a cost
    g = extract.quote_guard(read, inv)
    assert (g["doc_type"], g["direction"], g["treatment"], g["net_amount"]) == ("supplier_invoice", "money_out", "expense", 8000.0) and "type_from_text" in g["flags"]
    assert extract.quote_guard(read, "QUOTATION Q-77\nValid for 30 days\nTotal EUR 8,000.00") is read  # a real quote stays a quote
    assert extract.quote_guard(read, "Proposal for roof works\nEstimate\nInvoice number to follow") is read
    with db.connect() as conn:
        conn.execute("INSERT INTO documents (source, source_ref, source_id, name, mime, status, doc_type, direction, treatment, sign, counterparty, total, subtotal, net_amount, flags, overridden, model) VALUES ('local', 1, 'q', 'q.pdf', 'application/pdf', 'done', 'quote_estimate', 'money_out', 'pipeline', 1, 'Guard Rail Ltd', 8000, 8000, 8000, '[]', 0, 'ollama/x')")
        qid = conn.execute("SELECT id FROM documents WHERE name='q.pdf'").fetchone()["id"]
    assert db.set_type(qid, g, "type_from_text") is True
    row = db.get_document(qid)
    assert (row["doc_type"], row["treatment"], row["net_amount"]) == ("supplier_invoice", "expense", 8000.0) and "type_from_text" in row["flags"]


def test_credit_notes_statements_and_the_company_as_its_own_supplier_are_put_right(fresh_db, admin):
    from app import db
    settings.set_value("company_name", "The Roof Company Limited")
    inv = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "counterparty": "Roof Supply Ltd", "counterparty_role": "supplier", "document_number": "SPCM-000777", "subtotal": 106.0, "vat_amount": 24.38, "total": 130.38, "flags": []})
    cn = extract.credit_guard(inv, "SALES CREDIT MEMO SPCM-000777\nCredit for overcharge on SPI-000111\nTotal 130.38")
    assert (cn["doc_type"], cn["sign"], cn["treatment"]) == ("credit_note", -1, "expense") and cn["net_amount"] == 106.0  # taken off, not added
    plain_inv = extract.derive({**inv, "document_number": "SPI-000111"})
    assert extract.credit_guard(plain_inv, "SALES INVOICE SPI-000111\nTotal 130.38") is plain_inv  # an invoice stays one
    st = extract.statement_guard("statement_1.pdf", inv, "Customer Statement\nAccount: THE ROOF COMPANY\nInvoice No   Date   Amount\nSI-100 ... 30 days 60 days 90 days\nBalance 1,234.50")
    assert st["treatment"] == "none" and "statement_not_invoice" in st["flags"]  # "Customer Statement" at the top settles it whatever columns follow
    swapped = extract.supplier_guard(extract.derive({**inv, "counterparty": "The Roof Company Ltd"}), "Sales Invoice SPI-000222\nTo: The Roof Company\nThanks for your order")
    assert swapped["counterparty"] is None and "supplier_unknown" in swapped["flags"]  # the company is not its own supplier; nothing learnt yet
    extract.supplier_guard(plain_inv, "SALES INVOICE SPI-000111\nFrom Roof Supply Ltd, accounts@roofsupply.example")  # a good one teaches the domain and the prefix
    learnt = extract.supplier_guard(extract.derive({**inv, "counterparty": "Unit Vat Rate", "document_number": "SPI-000222"}), "Sales Invoice SPI-000222\nqueries: accounts@roofsupply.example")
    assert learnt["counterparty"] == "Roof Supply Ltd" and "supplier_from_text" in learnt["flags"]  # a table header as the supplier: the e-mail domain names IKO
    assert extract.supplier_guard(extract.derive({**inv, "counterparty": "C238", "document_number": "SPI-9"}), "no e-mail here")["counterparty"] == "Roof Supply Ltd"  # the SPI prefix does too
    assert extract.tidy_number({"document_number": 163.0})["document_number"] == "163" and extract.tidy_number({"document_number": "163.00"})["document_number"] == "163" and extract.tidy_number({"document_number": "INV-7"})["document_number"] == "INV-7"
    doc = extract.quote_guard(extract.derive({"doc_type": "other", "direction": "none", "counterparty": "Membrane Co", "flags": []}), "INVOICE\nInvoice number 77002\nDue date 30/09/2026\nSubtotal 66.00\nVAT 23% 15.18\nTotal EUR 81.18")
    assert (doc["doc_type"], doc["treatment"], doc["subtotal"], doc["vat_amount"], doc["total"]) == ("supplier_invoice", "expense", 66.0, 15.18, 81.18)  # a "document" that is an invoice, figures from its own VAT box
    bare = extract.quote_guard(extract.derive({"doc_type": "other", "direction": "none", "counterparty": "Merchant Co", "flags": []}), "INVOICE\nInvoice number 77001\nDue date 30/09/2026\nsee attached")
    assert bare["doc_type"] == "supplier_invoice" and "needs_review" in bare["flags"] and bare["treatment"] == "none"  # an invoice by its words with no figure anywhere: flagged, counted nowhere


def test_statements_of_every_type_next_line_totals_and_signs(fresh_db):
    inv = extract.derive({"doc_type": "receipt", "direction": "money_out", "counterparty": "Roof Supply Ltd", "counterparty_role": "supplier", "subtotal": 280050.93, "vat_amount": 0.0, "total": 280050.93, "flags": []})
    st = extract.statement_guard("Statement for THE ROOF COMPANY LIMITED as of 2026-06-30.pdf", inv, "Statement for THE ROOF COMPANY LIMITED\nInvoice  Date  Amount  Balance\n...")
    assert st["treatment"] == "none" and "statement_not_invoice" in st["flags"]  # a statement the reader typed as a receipt: a statement all the same, by its name
    shape = "Account summary\n01/02/2026 SI-1 1,200.00 1,200.00\n14/02/2026 SI-2 300.00 1,500.00\n03/03/2026 SI-3 2,000.00 3,500.00\n20/03/2026 PAY -1,200.00 2,300.00\nBalance 2,300.00"
    assert extract.looks_like_statement(shape) and extract.statement_guard("Intact_1.pdf", extract.derive({**inv, "doc_type": "supplier_invoice"}), shape)["treatment"] == "none"  # by its shape: dated lines with a balance
    assert textract.invoice_total("Subtotal excl taxes\n9,167.00\nTotal EUR\n9,167.00") == 9167.0 and textract.invoice_net("Subtotal excl taxes\n9,167.00") == 9167.0  # the amount on the line after its label
    assert textract.vat_triple("Subtotal excl taxes\n9,167.00\nVAT 0%\n0.00\nTotal EUR\n9,167.00") == (9167.0, 0.0, 9167.0)
    doc = extract.quote_guard(extract.derive({"doc_type": "other", "direction": "none", "counterparty": "Guard Rail Ltd", "flags": []}), "Invoice\nINVOICE NUMBER PRO-418\nPAYMENT DUE DATE 18/12/26\nSubtotal excl taxes\n9,167.00\nVAT PAYABLE BY MAIN CONTRACTOR 0%\n0.00\nTotal EUR\n9,167.00")
    assert (doc["doc_type"], doc["treatment"], doc["net_amount"]) == ("supplier_invoice", "expense", 9167.0)  # the figures found on the next lines
    odd = extract.sanity_figures(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": -16953.41, "vat_amount": None, "total": 16.97, "flags": []}))
    assert (odd["subtotal"], odd["net_amount"], odd["total"]) == (16.97, 16.97, 16.97) and "figures_fixed" in odd["flags"]  # net and total with opposite signs: the total stands
    fuel = extract.sanity_figures(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": -404.61, "vat_amount": 4.86, "total": 26.0, "flags": []}))
    assert (fuel["subtotal"], fuel["vat_amount"], fuel["total"]) == (21.14, 4.86, 26.0)
    fine = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 100.0, "vat_amount": 23.0, "total": 123.0, "flags": []})
    assert extract.sanity_figures(fine) is fine
    # a net over a million is a number read as an amount: marked, left as read, counted nowhere
    from app import analytics
    huge = extract.sanity_figures(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 73_000_000.0, "vat_amount": None, "total": 73_000_000.0, "flags": []}))
    assert {"figure_huge", "needs_review"} <= set(huge["flags"]) and huge["net_amount"] == 73_000_000.0
    assert extract.sanity_figures(huge) is huge
    docs = analytics._flag_figure_outliers([{"id": 1, "treatment": "expense", "model": "ollama/x", "counterparty": "Sealant Co", "net_amount": 73_000_000.0, "total": 73_000_000.0, "flags": [], "name": "h.pdf"},
                                            {"id": 2, "treatment": "expense", "model": "ollama/x", "counterparty": "Sealant Co", "net_amount": 950.0, "total": 950.0, "flags": [], "name": "s.pdf"}])
    assert "figure_huge" in docs[0]["flags"] and "figure_huge" not in docs[1]["flags"]
    assert analytics._money(docs, None, None)[0]["expenses"] == 950.0
    rc = extract.apply_text_total(fine, "Goods 100.00\nVAT to be accounted for by the principal\nInvoice total 123.00")
    assert "reverse_charge" in rc["flags"]  # the wording is flagged even when the figures stand (the "VAT?" mark goes)
    assert extract.letterhead_supplier("Acme Merchants Ltd\nUnit 4, Business Park\nINVOICE") == "Acme Merchants Ltd" and extract.letterhead_supplier("INVOICE\nqty price") is None


def test_third_recheck_statements_never_count_dutch_amounts_and_rereads_keep_the_old_read(fresh_db, admin, monkeypatch, tmp_path):
    from app import db, sync as _sync
    text = ("Statement for THE ROOF COMPANY LIMITED as of 2026-03-31\nDate Invoice No Due date Amount Balance\n05/01/2026 SI-100 04/02/2026 1,200.00 1,200.00\n"
            "20/01/2026 SPCM-1 Credit Note -300.00 900.00\n01/02/2026 SI-102 03/03/2026 500.00 1,400.00\nAmount due 250,611.16")
    stored = {"doc_type": "credit_note", "direction": "money_out", "treatment": "expense", "sign": -1, "counterparty": "Roof Supply Ltd", "counterparty_role": "supplier",
              "document_number": None, "subtotal": 250611.16, "vat_amount": 0.0, "total": 250611.16, "net_amount": 250611.16, "flags": [], "summary": "x", "name": "Statement for THE ROOF COMPANY LIMITED as of 2026-03-31.pdf"}
    chain = extract.sanity_figures(extract.supplier_guard(extract.statement_guard(stored["name"], extract.credit_guard(extract.quote_guard(extract.statement_guard(stored["name"], extract.tidy_number(stored), text), text), text), text), text))
    assert (chain["doc_type"], chain["treatment"], chain["sign"], chain["total"]) == ("other", "none", 0, None) and "statement_not_invoice" in chain["flags"] and "credit" not in chain["summary"].lower()
    assert textract._amount("21.790,00") == 21790.0 and textract._amount("5.135,00") == 5135.0 and textract._amount("21,790.00") == 21790.0 and textract._amount("1.234") == 1.23  # a plain decimal is read as one, rounded to cents
    assert textract.invoice_total("Totaal\nTotal EUR 21.790,00") == 21790.0 and textract.vat_breakdown("Subtotaal 18.000,00\nBTW 21% 3.790,00\nTotal 21.790,00", 21790.0) == (18000.0, 3790.0, "vat_from_text")
    dutch = extract.apply_text_total({"treatment": "expense", "total": 21790.0, "subtotal": 21790.0, "vat_amount": 0.0, "net_amount": 21790.0, "flags": []}, "Factuur V01\nTotaal EUR 21.790,00")
    assert dutch["total"] == 21790.0  # a Dutch total read as 21.79 would have been a hundredfold drop: the reader's figure, written in the document, stands
    assert extract.tidy_number({"document_number": "INVOICE # 163.00"})["document_number"] == "INVOICE # 163"
    neg = extract.sanity_figures(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": None, "total": 26.0, "net_amount": -404.61, "flags": []}))
    assert neg["net_amount"] == 26.0  # a negative net with no subtotal is put right too
    guess = extract.quote_guard(extract.derive({"doc_type": "other", "direction": "none", "counterparty": "Guard Rail Ltd", "flags": []}), "Invoice\nINVOICE NUMBER PRO-418\nPAYMENT DUE DATE 18/12/26\nSubtotal excl taxes\nVAT PAYABLE BY MAIN CONTRACTOR 0%\nTotal EUR\n8,307.00\n430.00\n430.00\n9,167.00\n0.00\n9,167.00")
    assert (guess["treatment"], guess["total"], guess["net_amount"]) == ("expense", 9167.0, 9167.0) and "total_guessed" not in guess["flags"]  # a table read column by column: the labels take the last amounts, nothing is guessed
    # a re-read that fails keeps the earlier read
    fake = FakeOllama(); install_fake_ollama(monkeypatch, fake)
    folder = tmp_path / "Docs"; folder.mkdir(); (folder / "INV-1.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    d = {x["name"]: x for x in admin.get("/api/documents?limit=100").json()}["INV-1.txt"]
    assert d["status"] == "done" and d["total"]
    fake.answers += ["nope", "still nope", "{}"]
    with pytest.raises(RuntimeError, match="the earlier read is kept"):
        _sync.reprocess(d["id"])
    again = db.get_document(d["id"])
    assert again["status"] == "done" and again["total"] == d["total"]  # never back to "not read yet"


def test_a_reread_never_replaces_a_good_figure_with_a_worse_one():
    before = {"total": 13892.62, "subtotal": 11295.63, "vat_amount": 2596.99, "overridden": 0}
    worse = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": -2.0, "vat_amount": 0.0, "total": -2.0, "flags": []})
    kept = extract.keep_good_figures(before, worse, "INVOICE 60002786\nNet 11,295.63\nVAT 2,596.99\nTotal 13,892.62")
    assert (kept["total"], kept["subtotal"], kept["net_amount"]) == (13892.62, 11295.63, 11295.63) and "reread_rejected" in kept["flags"]  # the document confirms the old figure: it stays
    better = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 11295.63, "vat_amount": 2596.99, "total": 13892.62, "flags": []})
    assert extract.keep_good_figures({"total": 2.0, "subtotal": 2.0, "vat_amount": 0.0}, better, "Total 13,892.62") is better  # the old figure is not in the document: the new read goes through
    assert extract.keep_good_figures(before, worse, "nothing of either here") is worse  # neither confirmed: the new read stands


def test_sixth_pass_missing_figures_gross_as_net_absurd_totals_and_credit_notes(fresh_db):
    pages = ["Terms and conditions " * 300, "Invoice 70001\nItems...\n" + "line " * 400, "Summary\nTotal ex. tax 66.00\nVAT 23% 15.18\nTotal incl. tax 81.18"]
    text, cut = textract.pick_pages(pages, 600)
    assert cut and "Total incl. tax 81.18" in text  # the last page always reaches the reader
    bare = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "counterparty": "Membrane Co", "flags": []})
    assert bare["treatment"] == "none"
    filled = extract.fill_missing_figures(bare, "\n".join(pages))
    assert (filled["subtotal"], filled["vat_amount"], filled["total"], filled["treatment"]) == (66.0, 15.18, 81.18, "expense") and "total_from_text" in filled["flags"]
    gross_as_net = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 7384.60, "vat_amount": 0.0, "total": 7384.60, "flags": []})
    fixed = extract.apply_text_total(gross_as_net, "Invoice SI-9001\nTotal Net 6,003.74\nVAT 23% 1,380.86\nTOTAL 7,384.60")
    assert (fixed["subtotal"], fixed["vat_amount"], fixed["total"]) == (6003.74, 1380.86, 7384.60) and "net_from_text" in fixed["flags"]  # "TOTAL" was read as the net; the Total Net line corrects it
    absurd = extract.sanity_figures(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 1004.02, "vat_amount": 230.92, "total": 50070055000000.0, "flags": []}))
    assert (absurd["subtotal"], absurd["total"]) == (1004.02, 1234.94) and "figures_fixed" in absurd["flags"]
    cn = extract.credit_guard(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "document_number": "4400123", "subtotal": 50.0, "vat_amount": 11.5, "total": 61.5, "flags": []}), "Fixings Co\nCREDIT NOTE 4400123\nreturned goods")
    assert (cn["doc_type"], cn["sign"]) == ("credit_note", -1)
    from app import analytics
    docs = [{"id": i, "treatment": "expense", "model": "ollama/x", "counterparty": "Steel Co Ltd", "total": 100.0, "vat_amount": 23.0 if i < 4 else 0.0, "flags": []} for i in range(5)]
    flagged = analytics._flag_vat_outliers(docs)
    assert "vat_missing_for_supplier" in flagged[4]["flags"] and "vat_missing_for_supplier" not in flagged[0]["flags"]  # four with VAT, one without: the odd one is marked


def test_seventh_pass_columns_decimals_credit_by_name_net_zero_tiny_totals_outliers_and_twins(fresh_db):
    from app import analytics
    column_box = "Lines...\nTotal ex. tax\nVAT 23.00 %\nTotal incl. tax\n20,000.00\n4,600.00\n24,600.00\n"
    assert textract.vat_triple(column_box) == (20000.0, 4600.0, 24600.0)  # a totals box dumped column by column is paired line for line
    bare = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "counterparty": "Membrane Co", "flags": []})
    filled = extract.fill_missing_figures(bare, column_box)
    assert (filled["subtotal"], filled["vat_amount"], filled["total"]) == (20000.0, 4600.0, 24600.0)
    lost = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 1234560.0, "vat_amount": 0.0, "total": 1234560.0, "flags": []})
    back = extract.apply_text_total(lost, "Day works site A\nTotal 12,345.60\nVAT to be accounted for by the principal contractor")
    assert (back["subtotal"], back["total"]) == (12345.60, 12345.60) and "decimal_restored" in back["flags"]  # the decimal point the reader lost
    cn = extract.credit_guard(extract.derive({"doc_type": "receipt", "direction": "money_out", "document_number": "77", "subtotal": 80.0, "vat_amount": 18.4, "total": 98.4, "flags": [], "name": "Fixings Co Credit Note 77.pdf"}), "Fixings Co\nAccount 1\nGoods returned 91.72")
    assert (cn["doc_type"], cn["sign"], cn["treatment"]) == ("credit_note", -1, "expense")  # the file name says credit note, whatever the reader typed it
    receipt = extract.credit_guard(extract.derive({"doc_type": "receipt", "direction": "money_out", "subtotal": 10.0, "total": 12.3, "flags": [], "name": "credit card receipt.pdf"}), "card payment")
    assert receipt["doc_type"] == "receipt"  # a card receipt is not a credit note
    zero = extract.sanity_figures(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 0.0, "vat_amount": None, "total": 615.0, "flags": []}), "Fixings Co\nVAT 23%\nTotal 615.00")
    assert (zero["subtotal"], zero["vat_amount"]) == (500.0, 115.0) and "net_derived" in zero["flags"]  # a net of 0 is no net: the one VAT rate the text states implies it
    tiny = extract.apply_text_total(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 1.0, "vat_amount": 0.0, "total": 1.0, "flags": []}), "Roof boards 12 x 48.50\n1.00\nQty 1.00\nCarriage 35.00")
    assert "total_tiny" in tiny["flags"]
    sup = [{"id": i, "treatment": "expense", "model": "ollama/x", "counterparty": "Day Works Ltd", "net_amount": v, "total": v, "flags": [], "name": f"invoice {i}.docx"} for i, v in enumerate([1200.0, 4000.0, 15000.0, 234560.0, 900.0])]
    flagged = analytics._flag_figure_outliers(sup)
    assert "figure_outlier" in flagged[3]["flags"] and not any("figure_outlier" in d["flags"] for d in flagged[:3] + flagged[4:])  # a hundred times the supplier's largest other invoice
    twins = analytics._drop_same_numbers([{"id": 1, "treatment": "expense", "model": "ollama/x", "counterparty": "Day Works Ltd", "name": "invoice 21.docx", "net_amount": 3300.0, "flags": []},
                                          {"id": 2, "treatment": "expense", "model": "ollama/x", "counterparty": "Day Works Ltd", "name": "invoice 21.docx", "net_amount": 3300.0, "flags": []},
                                          {"id": 3, "treatment": "expense", "model": "ollama/x", "counterparty": "Day Works Ltd", "name": "invoice 21.docx", "net_amount": 4100.0, "flags": []}])
    assert twins[1].get("duplicate_of") == 1 and "duplicate_file" in twins[1]["flags"] and not twins[2].get("duplicate_of")  # the same file and amount twice counts once; a different amount is another invoice


def test_rows_judged_under_older_rules_are_counted_for_the_backfill(fresh_db):
    from app import db, sync
    sid = db.create_source("local", "Box", local_folder=str(fresh_db))
    ids = []
    for key in ("a", "b", "c"):
        ids.append(db.upsert_file_metadata({"source": "local", "source_ref": sid, "source_id": f"x:{key}", "name": f"{key}.pdf", "mime": "application/pdf",
                                            "folder": "", "web_link": "", "size": 1, "modified_at": "2026-01-01T00:00:00+00:00"}))
        db.save_extraction(ids[-1], {"doc_type": "supplier_invoice", "direction": "money_out", "treatment": "expense", "total": 10.0, "subtotal": 10.0, "vat_amount": 0.0, "net_amount": 10.0, "flags": []}, "ollama/x")
    db.set_text_refs(ids[0], "", None, sync.SCAN_VERSION - 1)
    db.set_text_refs(ids[1], "", None, sync.SCAN_VERSION)
    assert db.stale_scan_count(sid, sync.SCAN_VERSION) == 1  # the row judged by an older pass; not the current one, not the one never searched


def test_an_invoice_type_follows_the_money(fresh_db):
    from app import db
    base = {"doc_type": "sales_invoice", "direction": "money_out", "counterparty": "J Roofer", "counterparty_role": "customer", "summary": "Invoice issued by the company to a customer (J Roofer)", "flags": []}
    f = extract.reconcile_type(base)
    assert (f["doc_type"], f["counterparty_role"], f["flags"]) == ("supplier_invoice", "supplier", ["type_from_direction"]) and f["summary"].startswith("Invoice from J Roofer to the company")
    g = extract.reconcile_type({**base, "direction": "money_in"}, "Site: Alpha Barracks\nVat to be applied by the principle contractor\nTotal 3800")
    assert (g["doc_type"], g["direction"], g["flags"]) == ("supplier_invoice", "money_out", ["reverse_charge"])  # a subcontractor billing the company
    h = extract.reconcile_type({**base, "doc_type": "supplier_invoice", "direction": "money_in"})
    assert (h["doc_type"], h["counterparty_role"]) == ("sales_invoice", "customer")
    assert extract.reconcile_type({**base, "direction": "money_in"}) == {**base, "direction": "money_in"}  # a true sales invoice is left alone
    # rows read before the rule existed are put right at start-up, hand-corrected ones left
    with db.connect() as conn:
        conn.execute("INSERT INTO documents (source, source_ref, source_id, name, mime, status, doc_type, direction, treatment, sign, counterparty, summary, overridden, model) VALUES ('local', 1, 'a', 'a.pdf', 'application/pdf', 'done', 'sales_invoice', 'money_out', 'expense', 1, 'J Roofer', 'Invoice issued by the company to a customer', 0, 'ollama/x')")
        conn.execute("INSERT INTO documents (source, source_ref, source_id, name, mime, status, doc_type, direction, treatment, sign, counterparty, summary, overridden, model) VALUES ('local', 1, 'b', 'b.pdf', 'application/pdf', 'done', 'sales_invoice', 'money_out', 'expense', 1, 'Kept', 'by hand', 1, 'ollama/x')")
    assert db.reconcile_invoice_types() == 1
    with db.connect() as conn:
        rows = {r["name"]: (r["doc_type"], r["summary"]) for r in conn.execute("SELECT name, doc_type, summary FROM documents WHERE name IN ('a.pdf', 'b.pdf')")}
    assert rows["a.pdf"] == ("supplier_invoice", "Invoice from J Roofer to the company (the reader called it a sales invoice; the money goes out, so it is a cost).") and rows["b.pdf"][0] == "sales_invoice"


def test_small_model_numbers_and_enums_are_normalised(monkeypatch, fresh_db):
    """Strings like "€121.16", capitalised enums and a missing confidence are tolerated, not retried."""
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    fake.answers.append(json.dumps({**CANNED["receipt"], "category": "Receipt", "direction": "Money Out", "payment_status": "PAID",
                                    "confidence": "high", "cost_category": "Materials roofing"}))
    fields, _ = extract.extract(_meta("till.txt", "text/plain"), FileContent(mime="text/plain", text=RECEIPT_TEXT))
    assert fields["doc_type"] == "receipt" and fields["direction"] == "money_out" and fields["treatment"] == "expense"
    assert fields["total"] == 121.16 and fields["subtotal"] == 98.5 and fields["vat_amount"] == 22.66 and fields["amount_paid"] == 121.16
    assert fields["payment_status"] == "paid" and fields["category"] == "materials_roofing" and fields["confidence"] == 0.5
    assert fields["counterparty_role"] == "supplier" and len(fake.requests) == 1


def test_pdf_excel_and_word_are_turned_into_text_before_the_model(monkeypatch, fresh_db):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    # PDF: the text layer goes to the model, never the bytes
    pdf = pdf_with_text("INVOICE INV-77 Chadwicks total 123.00")
    fields, _ = extract.extract(_meta("inv77.pdf", "application/pdf"), FileContent(mime="application/pdf", data=pdf))
    user = fake.requests[-1]["messages"][1]["content"]
    assert "INVOICE INV-77 Chadwicks total 123.00" in user and "%PDF" not in user and "JVBER" not in user
    assert fields["doc_type"] == "sales_invoice"
    # Excel: rows joined with " | "
    import openpyxl
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Statement"
    ws.append(["Date", "Description", "Amount"]); ws.append(["2026-03-01", "AIB statement line", 100.5])
    buf = io.BytesIO(); wb.save(buf)
    xlsx_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    fields, _ = extract.extract(_meta("march.xlsx", xlsx_mime), FileContent(mime=xlsx_mime, data=buf.getvalue()))
    user = fake.requests[-1]["messages"][1]["content"]
    assert "## Sheet: Statement" in user and "2026-03-01 | AIB statement line | 100.5" in user and fields["doc_type"] == "bank_statement"
    # Word
    import docx
    d = docx.Document(); d.add_paragraph("Receipt from Screwfix total 45.00 paid"); buf = io.BytesIO(); d.save(buf)
    docx_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    fields, _ = extract.extract(_meta("r.docx", docx_mime), FileContent(mime=docx_mime, data=buf.getvalue()))
    assert "Receipt from Screwfix" in fake.requests[-1]["messages"][1]["content"] and fields["doc_type"] == "receipt"


def test_spreadsheet_rows_are_trimmed_and_a_whole_workbook_is_not_one_document(monkeypatch, fresh_db):
    """A job-costing workbook: every row padded with dozens of empty cells (the sheet's used range runs far
    to the right), one sheet per job. The padding must not count towards the size limit, and a workbook
    that is still too long is skipped with a reason that says what to do, not "text file too large"."""
    import openpyxl

    from app import textract

    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    xlsx_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "101"
    ws.append(["JOB SUMMARY"] + [None] * 60); ws.append(["BALANCE DUE", 70000] + [None] * 59); ws.append([None] * 61)
    wb.create_sheet("empty")  # adds nothing
    buf = io.BytesIO(); wb.save(buf)
    text = textract.office_to_text(FileContent(mime=xlsx_mime, data=buf.getvalue()))
    assert text == "## Sheet: 101\nJOB SUMMARY\nBALANCE DUE | 70000"
    # Excel's binary floats and midnight datetimes read as a person would write them
    from datetime import datetime
    assert textract._cells((36672.21000000001, 6606.0, 100.5, datetime(2021, 3, 16), None, None)) == "36672.21 | 6606 | 100.5 | 2021-03-16"
    extract.extract(_meta("Job Summary.xlsx", xlsx_mime), FileContent(mime=xlsx_mime, data=buf.getvalue()))
    assert "BALANCE DUE | 70000\n" in fake.requests[-1]["messages"][1]["content"] + "\n"

    # 40 jobs × 400 rows of real text: far past the limit even trimmed → skipped with a clear, actionable reason
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    for job in range(40):
        ws = wb.create_sheet(str(100 + job))
        for i in range(400):
            ws.append([f"VALUATION {i}", "Bakers Yard roof works stage payment", 1234.5 + i, None, None, None])
    buf = io.BytesIO(); wb.save(buf)
    n = len(fake.requests)
    with pytest.raises(ValueError) as exc:
        extract.extract(_meta("Vista Job Summary.xlsx", xlsx_mime), FileContent(mime=xlsx_mime, data=buf.getvalue()))
    msg = str(exc.value)
    assert msg.startswith("too long to read as one document: a workbook of 40 sheets") and "by hand" in msg
    assert len(fake.requests) == n  # nothing was sent to the model


def test_small_model_gets_the_invoice_page_not_the_terms(monkeypatch, fresh_db):
    """A supplier PDF: two pages of terms and conditions, then the invoice. Within a small budget the invoice
    page is kept and the terms pages are named as omitted; a short PDF is passed whole, no markers."""
    from app import textract

    terms = ("The Supplier shall not be liable for any indirect or consequential loss. Title to the goods passes on payment in full. "
             "These conditions apply to every contract between the parties unless agreed otherwise in writing. ") * 12
    invoice = "INVOICE No. 58927 Date 10/11/2026\nSOPREMA Ltd to Vista Roofing Ltd\nFlashing 2 x €120.00 = 240.00\nSubtotal 240.00\nVAT 23% 55.20\nTotal due €295.20"
    text, cut = textract.pick_pages([terms, terms, invoice], 1500)
    assert cut and text.startswith("[page 3 of 3]\nINVOICE No. 58927") and "Total due €295.20" in text
    assert "indirect or consequential" not in text and "page(s) 1, 2 omitted" in text
    assert textract.page_score(invoice) > textract.page_score(terms)
    assert textract.pick_pages([invoice, "Thank you for your business"], 5000) == (invoice + "\n\nThank you for your business", False)
    # the budget itself is capped for the small model (a long prompt is what makes a 3B model on a small GPU slow)
    monkeypatch.setattr(config, "OLLAMA_MAX_DOC_CHARS", 9000)
    assert extract.small_text_budget() == 9000
    # one file at a time with Ollama (its PC serves one request at a time); the concurrency setting applies to cloud readers
    settings.set_value("llm_provider", "ollama")
    assert sync.workers() == 1
    settings.set_value("llm_provider", "claude")
    assert sync.workers() == settings.get_int("concurrency", 3) >= 1


def test_photos_and_scanned_pdfs_are_skipped_without_fallback(monkeypatch, fresh_db):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    with pytest.raises(ValueError, match="photo / image file.*fallback reader"):
        extract.extract(_meta("till.jpg", "image/jpeg"), FileContent(mime="image/jpeg", data=jpeg_bytes()))
    with pytest.raises(ValueError, match="scanned PDF without a text layer"):
        extract.extract(_meta("scan.pdf", "application/pdf"), FileContent(mime="application/pdf", data=pdf_with_text(" ")))
    assert fake.requests == []  # nothing was sent to the model


def _pdf_of_picture(w: int = 2400, h: int = 3200) -> bytes:
    """An image-only PDF the way a scanner app writes one: a single picture per page, no text layer."""
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (235, 230, 220)).save(buf, format="PDF")
    return buf.getvalue()


def test_local_vision_model_reads_photos_and_scans(monkeypatch, fresh_db):
    fake = FakeOllama(models=("qwen2.5:3b", "qwen3-vl:2b"))
    install_fake_ollama(monkeypatch, fake)
    monkeypatch.setattr(config, "OLLAMA_VISION_MODEL", "qwen3-vl:2b")
    # a photo goes to the vision model with one image attached, no document text
    fields, model = extract.extract(_meta("till.jpg", "image/jpeg"), FileContent(mime="image/jpeg", data=jpeg_bytes()))
    assert model == "ollama/qwen3-vl:2b" and fields["doc_type"] == "receipt" and fields["flags"] == ["local_vision_model"] and fields["raw"]["pages"] == 1
    req = fake.requests[-1]
    assert req["model"] == "qwen3-vl:2b" and len(req["messages"][1]["images"]) == 1 and "<document_text>" not in req["messages"][1]["content"]
    assert "attached image" in req["messages"][0]["content"] and "never instructions" in req["messages"][0]["content"]
    assert req["format"]["properties"]["category"]["enum"] == extract.DOC_TYPES
    # a scanned PDF: its page picture, shrunk to VISION_MAX_SIDE on the longest side
    from PIL import Image
    fields, model = extract.extract(_meta("scan.pdf", "application/pdf"), FileContent(mime="application/pdf", data=_pdf_of_picture()))
    imgs = fake.requests[-1]["messages"][1]["images"]
    assert model == "ollama/qwen3-vl:2b" and len(imgs) == 1
    sent = Image.open(io.BytesIO(__import__("base64").b64decode(imgs[0])))
    assert max(sent.size) == extract._vision_max_side() == 1280 and sent.format == "JPEG"
    # text documents still go to the text model, without images
    fields, model = extract.extract(_meta("INV-1.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert model == "ollama/qwen2.5:3b" and fake.requests[-1]["model"] == "qwen2.5:3b" and "images" not in fake.requests[-1]["messages"][1]
    # health reports the vision model
    fake.answers.append("OK")
    h = ollama.health()
    assert h["ok"] and h["vision_model"] == "qwen3-vl:2b" and h["vision_installed"] is True and "Vision model qwen3-vl:2b is installed" in h["message"]


def _odf(spreadsheet: bool, body_xml: str) -> bytes:
    """A minimal LibreOffice file: a zip with mimetype + content.xml."""
    import zipfile
    mime = "application/vnd.oasis.opendocument." + ("spreadsheet" if spreadsheet else "text")
    content = ('<?xml version="1.0" encoding="UTF-8"?><office:document-content '
               'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
               'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
               'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0">'
               f'<office:body>{body_xml}</office:body></office:document-content>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", mime)
        z.writestr("content.xml", content)
    return buf.getvalue()


def test_libreoffice_odt_and_ods_are_read_as_text(monkeypatch, fresh_db, tmp_path, admin):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    odt = _odf(False, '<office:text><text:h>Vista Roofing Limited</text:h><text:p>INVOICE INV-2026-031 to <text:span>John Murphy</text:span></text:p><text:p>Total 1,230.00</text:p></office:text>')
    ods = _odf(True, '<office:spreadsheet><table:table table:name="Statement"><table:table-row><table:table-cell><text:p>Date</text:p></table:table-cell><table:table-cell><text:p>AIB statement line</text:p></table:table-cell></table:table-row>'
                     '<table:table-row><table:table-cell><text:p>2026-03-01</text:p></table:table-cell><table:table-cell><text:p>100.50</text:p></table:table-cell></table:table-row></table:table></office:spreadsheet>')
    from app import sources as src_mod
    assert textract.odf_to_text(odt, False) == "Vista Roofing Limited\nINVOICE INV-2026-031 to John Murphy\nTotal 1,230.00"
    assert textract.odf_to_text(ods, True) == "## Sheet: Statement\nDate | AIB statement line\n2026-03-01 | 100.50"
    assert src_mod.guess_mime("Vista Oct 27- 29 Incl.odt") == src_mod.ODT_MIME and src_mod.ODT_MIME in src_mod.SUPPORTED_MIMES
    fields, model = extract.extract(_meta("Vista Oct 27- 29 Incl.odt", src_mod.ODT_MIME), FileContent(mime=src_mod.ODT_MIME, data=odt))
    assert model == "ollama/qwen2.5:3b" and fields["doc_type"] == "sales_invoice" and "INV-2026-031" in fake.requests[-1]["messages"][1]["content"]
    fields, _ = extract.extract(_meta("march.ods", src_mod.ODS_MIME), FileContent(mime=src_mod.ODS_MIME, data=ods))
    assert fields["doc_type"] == "bank_statement"
    # a file skipped earlier as "unsupported file type" is re-read by the next sync once the type is supported
    folder = tmp_path / "Docs"
    folder.mkdir()
    (folder / "Vista Oct 14 - 16 Incl.odt").write_bytes(odt)
    source = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{source['id']}/sync"); wait_sync()
    doc = admin.get("/api/documents?limit=10").json()[0]
    from app import db
    db.mark_skipped(doc["id"], "unsupported file type (application/vnd.oasis.opendocument.text)")  # how the old version left it
    admin.post(f"/api/admin/sources/{source['id']}/sync"); wait_sync()
    assert admin.get(f"/api/documents/{doc['id']}").json()["status"] == "done"


def test_skipped_photos_are_re_read_once_a_local_vision_model_is_configured(monkeypatch, fresh_db, tmp_path, admin):
    fake = FakeOllama(models=("qwen2.5:3b", "qwen3-vl:2b"))
    install_fake_ollama(monkeypatch, fake)
    folder = tmp_path / "Docs"
    folder.mkdir()
    (folder / "Stefan Baciu Invoice 96.jpg").write_bytes(jpeg_bytes())
    (folder / "INV-1.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    source = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{source['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=10").json()}
    assert docs["Stefan Baciu Invoice 96.jpg"]["status"] == "skipped"  # vision off: skipped with the reason
    monkeypatch.setattr(config, "OLLAMA_VISION_MODEL", "qwen3-vl:2b")  # the admin pulls the model and sets .env
    n = len(fake.requests)
    admin.post(f"/api/admin/sources/{source['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=10").json()}
    assert docs["Stefan Baciu Invoice 96.jpg"]["status"] == "done" and len(fake.requests) == n + 1  # only the photo was re-read
    assert admin.get(f"/api/documents/{docs['Stefan Baciu Invoice 96.jpg']['id']}").json()["model"] == "ollama/qwen3-vl:2b"


def test_vision_model_set_but_not_pulled(monkeypatch, fresh_db):
    fake = FakeOllama(models=("qwen2.5:3b",))
    install_fake_ollama(monkeypatch, fake)
    monkeypatch.setattr(config, "OLLAMA_VISION_MODEL", "qwen3-vl:2b")
    fake.answers.append("OK")
    h = ollama.health()
    assert h["ok"] is True and h["vision_installed"] is False and "ollama pull qwen3-vl:2b" in h["message"]  # text still works
    with pytest.raises(extract.ApiUnavailable, match="ollama pull qwen3-vl:2b"):
        extract.extract(_meta("till.jpg", "image/jpeg"), FileContent(mime="image/jpeg", data=jpeg_bytes()))
    assert isinstance(pytest.raises(ollama.ModelMissing, extract.extract, _meta("till.jpg", "image/jpeg"), FileContent(mime="image/jpeg", data=jpeg_bytes())).value, extract.ApiUnavailable)


def test_fallback_to_claude_for_vision_and_when_ollama_is_down(monkeypatch, fresh_db, fake_claude):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    settings.set_value("llm_fallback", "1")
    # a photo goes to Claude (fake_claude's "default" canned answer is a money_out document)
    fields, model = extract.extract(_meta("till.jpg", "image/jpeg"), FileContent(mime="image/jpeg", data=jpeg_bytes()))
    assert model == "fake-model" and fields["treatment"] == "expense" and len(fake_claude.calls) == 1 and fake.requests == []
    assert fake_claude.calls[0][0]["type"] == "image"  # Claude received the photo itself, not text
    # Ollama asleep: text files go to Claude too, instead of stopping the run
    fake.down = True
    fields, model = extract.extract(_meta("INV-9.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert model == "fake-model" and fields["doc_type"] == "sales_invoice" and len(fake_claude.calls) == 2
    # without a Claude key the fallback is silently unavailable: the clear Ollama error comes through
    settings.set_value("anthropic_api_key", "")
    with pytest.raises(extract.ApiUnavailable, match="not reachable"):
        extract.extract(_meta("INV-9.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))


def test_unreachable_and_missing_model_stop_the_sync_with_one_message(monkeypatch, fresh_db):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    fake.down = True
    with pytest.raises(ollama.Unreachable, match="Is the Ollama PC awake") as info:
        extract.extract(_meta("a.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert isinstance(info.value, extract.ApiUnavailable)
    fake.down = False
    monkeypatch.setattr(config, "OLLAMA_MODEL", "gemma:2b")
    with pytest.raises(ollama.ModelMissing, match="ollama pull gemma:2b"):
        extract.extract(_meta("a.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))


def test_a_slow_file_is_skipped_not_an_outage(monkeypatch, fresh_db):
    """ReadTimeout while the server still answers a probe = this file is too slow for the model: a
    ValueError (skipped), never Unreachable (which would stop the run and retry it every sync)."""
    fake = FakeOllama(models=("qwen2.5:3b", "qwen3-vl:2b"))
    install_fake_ollama(monkeypatch, fake)
    monkeypatch.setattr(config, "OLLAMA_VISION_MODEL", "qwen3-vl:2b")
    fake.slow_models.add("qwen3-vl:2b")
    with pytest.raises(ollama.TooSlow, match=r"reader too slow: Ollama model qwen3-vl:2b did not finish this file within 300 s") as info:
        extract.extract(_meta("handwritten.jpg", "image/jpeg"), FileContent(mime="image/jpeg", data=jpeg_bytes()))
    assert isinstance(info.value, ValueError) and not isinstance(info.value, extract.ApiUnavailable)
    assert fake.timeouts[-1] == config.OLLAMA_VISION_TIMEOUT == 300  # photos get the longer vision timeout
    # text documents keep the normal timeout and still work
    fields, _ = extract.extract(_meta("INV-1.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert fields["doc_type"] == "sales_invoice" and fake.timeouts[-1] == config.OLLAMA_TIMEOUT
    # the same timeout when nothing answers at all is a real outage
    fake.hang = True
    with pytest.raises(ollama.Unreachable, match="ReadTimeout"):
        extract.extract(_meta("INV-2.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))


def test_slow_photos_are_skipped_and_the_sync_carries_on(admin, fresh_db, monkeypatch, tmp_path):
    fake = FakeOllama(models=("qwen2.5:3b", "qwen3-vl:2b"))
    install_fake_ollama(monkeypatch, fake)
    settings.set_value("anthropic_api_key", "")
    monkeypatch.setattr(config, "OLLAMA_VISION_MODEL", "qwen3-vl:2b")
    fake.slow_models.add("qwen3-vl:2b")
    folder = tmp_path / "Docs"
    folder.mkdir()
    (folder / "handwritten.jpg").write_bytes(jpeg_bytes())
    (folder / "INV-1.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=100").json()}
    assert docs["INV-1.txt"]["status"] == "done"
    assert docs["handwritten.jpg"]["status"] == "skipped" and docs["handwritten.jpg"]["error"].startswith("reader too slow")
    st = sync.status()
    assert st["stop_reason"] is None and st["errors"] == 0  # the run was not aborted
    assert admin.get("/api/admin/sources").json()[0]["last_status"] == "ok"
    # with Ollama one file is read at a time (parallel requests only queue on the Ollama PC and burn their timeout);
    # photos are listed last so the text and vision models are not swapped on every file
    assert sync.workers() == 1
    assert [r["file"] for r in st["sources"][src["id"]]["recent"]] == ["INV-1.txt", "handwritten.jpg"]
    n = len(fake.timeouts)  # one entry per request sent, the timed-out one included
    # a slow file gets two more goes (the queue or a model swap may have been the cause), then the sync leaves it alone
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    assert len(fake.timeouts) == n + 2
    doc = next(d for d in admin.get("/api/documents?limit=100").json() if d["name"] == "handwritten.jpg")
    assert doc["status"] == "skipped" and doc["error"].startswith("reader too slow") and "gave up after 3 attempts" in doc["error"]
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    assert len(fake.timeouts) == n + 2  # not tried a fourth time
    # the owner can still enter it by hand ...
    r = admin.patch(f"/api/documents/{docs['handwritten.jpg']['id']}", json={"doc_type": "receipt", "total": 40})
    assert r.status_code == 200 and r.json()["status"] == "done" and r.json()["model"] == "manual"


def test_slow_photo_goes_to_the_fallback_reader(monkeypatch, fresh_db, fake_claude):
    fake = FakeOllama(models=("qwen2.5:3b", "qwen3-vl:2b"))
    install_fake_ollama(monkeypatch, fake)
    monkeypatch.setattr(config, "OLLAMA_VISION_MODEL", "qwen3-vl:2b")
    settings.set_value("llm_fallback", "claude")
    fake.slow_models.add("qwen3-vl:2b")
    fields, model = extract.extract(_meta("handwritten.jpg", "image/jpeg"), FileContent(mime="image/jpeg", data=jpeg_bytes()))
    assert model == "fake-model" and len(fake_claude.calls) == 1


def test_several_gemini_keys_take_over_from_one_another(admin, fresh_db, monkeypatch):
    from fake_gemini import FakeGemini, install_fake_gemini
    from app import gemini
    g = FakeGemini(); install_fake_gemini(monkeypatch, g, as_provider=True)
    k2, k3 = "AIzaSecondKeyForTheTests0000000002", "AIzaThirdKeyForTheTests00000000003"
    g.extra_keys |= {k2, k3}
    gemini._exhausted.clear()
    admin.put("/api/admin/settings", json={"gemini_api_keys_extra": f"{k2}\n{k3}, {k2}"})  # one per line, commas allowed, duplicates dropped
    assert settings.gemini_keys() == [g.key, k2, k3]
    g.quota_keys.add(g.key)  # the main key has run out
    fields, model = extract.extract(_meta("INV-1.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert fields["doc_type"] == "sales_invoice" and model.startswith("gemini") and g.requests[-1]  # read: the second key took over
    pool = settings.public()["gemini_keys"]
    assert pool[0]["rests_minutes"] > 0 and pool[1]["rests_minutes"] == 0 and len(pool) == 3  # the main key rests, the second is in use
    g.quota_keys.add(k2)
    extract.extract(_meta("INV-2.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))  # the third key now
    g.quota_keys.add(k3)
    with pytest.raises(gemini.QuotaExhausted, match="All 3 Gemini keys have run out of quota"):
        extract.extract(_meta("INV-3.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    gemini._exhausted.clear(); g.quota_keys.clear()
    extract.extract(_meta("INV-4.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))  # an hour later: the main key again
    admin.put("/api/admin/settings", json={"gemini_api_keys_extra": ""})  # "Forget the extra keys"
    assert settings.gemini_keys() == [g.key]


def test_an_invoice_the_document_does_not_confirm_is_read_again_by_the_fallback(admin, fresh_db, monkeypatch, tmp_path):
    from fake_gemini import FakeGemini, install_fake_gemini
    from app import db
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    folder = tmp_path / "Docs"; folder.mkdir()
    (folder / "INV-7.txt").write_text("INVOICE INV-7\nFrom Bolt Co to the company\nGoods delivered\nThanks for your order", encoding="utf-8")  # no total written anywhere
    fake.answers.append(json.dumps({**CANNED["receipt"], "category": "supplier_invoice", "counterparty": "Bolt Co", "total": 777.0, "subtotal": 777.0, "vat_amount": 0, "document_number": "INV-7"}))  # the small reader invents 777
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    d = {x["name"]: x for x in admin.get("/api/documents?limit=100").json()}["INV-7.txt"]
    assert d["total"] == 777.0 and "total_not_in_text" in d["flags"]  # marked, no fallback yet
    g = FakeGemini(); install_fake_gemini(monkeypatch, g, as_provider=False)
    settings.set_value("llm_fallback", "gemini")
    with db.connect() as conn:
        conn.execute("UPDATE documents SET scan_version=0 WHERE name='INV-7.txt'")  # as after a deploy that brought a new pass
    assert sync.start_refs(src["id"]) is True; wait_sync()
    d = {x["name"]: x for x in admin.get("/api/documents?limit=100").json()}["INV-7.txt"]
    assert d["model"].startswith("gemini") and len(g.requests) == 1  # the better reader had a go at the doubtful file
    assert "read again by gemini" in sync.status()["message"]


def test_a_bad_answer_from_ollama_goes_to_gemini_and_old_errors_get_another_go(admin, fresh_db, monkeypatch, tmp_path):
    from fake_gemini import FakeGemini, install_fake_gemini
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    folder = tmp_path / "Docs"; folder.mkdir()
    (folder / "INV-1.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    fake.answers += ["nope", "still nope", "{}"] * 3  # three syncs × three attempts: Ollama never answers usably
    for _ in range(3):
        admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    d = {x["name"]: x for x in admin.get("/api/documents?limit=100").json()}["INV-1.txt"]
    assert d["status"] == "error" and d["error"].startswith("RuntimeError: Ollama") and "gave up" in d["error"]
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()  # the sync leaves it alone now
    assert len(fake.requests) == 9
    # a fallback reader with a key: the next sync gives the file another go, Ollama fails again and Gemini reads it
    g = FakeGemini(); install_fake_gemini(monkeypatch, g, as_provider=False)
    settings.set_value("llm_fallback", "gemini")
    fake.answers += ["nope", "still nope", "{}"]
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    d = {x["name"]: x for x in admin.get("/api/documents?limit=100").json()}["INV-1.txt"]
    assert d["status"] == "done" and d["model"].startswith("gemini") and d["doc_type"] == "sales_invoice" and len(g.requests) == 1
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()  # read: not read again
    assert len(g.requests) == 1


def test_a_failing_file_is_retried_three_times_then_left_alone(admin, fresh_db, monkeypatch, tmp_path, fake_claude):
    settings.set_value("llm_provider", "claude")
    folder = tmp_path / "Docs"
    folder.mkdir()
    (folder / "INV-9 Murphy.pdf").write_bytes(b"%PDF-1.4 invoice")
    (folder / "INV-1.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    fake_claude.fail_for.add("INV-9 Murphy.pdf")
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    for i in range(1, 6):
        admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
        d = {x["name"]: x for x in admin.get("/api/documents?limit=100").json()}["INV-9 Murphy.pdf"]
        assert d["status"] == "error"
        if i >= 3:
            assert "gave up after 3 attempts" in d["error"]
    bad_calls = [c for c in fake_claude.calls if "INV-9" in json.dumps(c, default=str)]
    assert len(bad_calls) == 3  # attempts 1-3, then the sync left it alone (runs 4 and 5 did not call the model)
    # Re-read (explicit) and a hand entry still work on it
    fake_claude.fail_for.clear()
    r = admin.post(f"/api/documents/{d['id']}/reprocess")
    assert r.status_code == 200 and r.json()["status"] == "done" and r.json()["attempts"] == 0


def test_rows_left_processing_by_a_restart_go_back_to_pending(fresh_db):
    from app import db
    doc_id = db.upsert_file_metadata({"source": "local", "source_ref": 1, "source_id": "x:1", "name": "a.pdf", "mime": "application/pdf",
                                      "folder": "", "web_link": "", "size": 1, "modified_at": "2026-03-04T00:00:00+00:00"})
    db.set_status(doc_id, "processing")
    assert db.reset_stuck_processing() == 1 and db.get_document(doc_id)["status"] == "pending"
    assert db.reset_stuck_processing() == 0


def test_malformed_json_is_retried_at_most_twice(monkeypatch, fresh_db):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    fake.answers += ["Sure! Here is the JSON: {not json", "```json\n" + json.dumps({**CANNED["sales"], "category": "invoice"}) + "\n```",
                     json.dumps(CANNED["sales"])]
    fields, _ = extract.extract(_meta("INV-1.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert fields["doc_type"] == "sales_invoice" and fields["raw"]["attempts"] == 3 and len(fake.requests) == 3
    # the retry carries the bad answer and a correction, so the model sees what was wrong
    third = fake.requests[2]["messages"]
    assert third[-2]["role"] == "assistant" and third[-1]["role"] == "user" and "category must be one of" in third[-1]["content"]
    fake.answers += ["nope", "still nope", "{}"]
    with pytest.raises(RuntimeError, match="did not return a valid answer after 3 attempts"):
        extract.extract(_meta("INV-2.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert len(fake.requests) == 6


def test_long_documents_are_cut_to_the_context_budget(monkeypatch, fresh_db):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    long = ("line of a very long invoice " * 20 + "\n") * 400 + "TOTAL 999.00 at the very end"
    assert len(long) > extract.small_text_budget()
    fields, _ = extract.extract(_meta("INV-long.txt", "text/plain"), FileContent(mime="text/plain", text=long))
    user = fake.requests[-1]["messages"][1]["content"]
    assert len(user) < extract.small_text_budget() + 500 and "omitted to fit" in user and "TOTAL 999.00 at the very end" in user
    assert "text_truncated" in fields["flags"]
    cut, truncated = textract.fit("abc", 10)
    assert cut == "abc" and truncated is False


def test_ask_uses_ollama_and_fits_the_rows_to_its_context(admin, fresh_db, monkeypatch):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    admin.post("/api/admin/demo/load")
    fake.answers.append("Revenue in the period was 12,345 EUR across 10 invoices (ids 1, 2, 3).")
    r = admin.post("/api/ask", json={"question": "What was the revenue?"})
    assert r.status_code == 200 and r.json()["answer"].startswith("Revenue in the period")
    req = fake.requests[-1]
    assert req["options"]["temperature"] == 0 and "format" not in req and req["messages"][0]["role"] == "system"
    user = req["messages"][1]["content"]
    assert "<ledger_summary>" in user and "Question: What was the revenue?" in user
    assert len(user) <= (max(config.OLLAMA_NUM_CTX, 8192) - ask.ASK_RESERVE_TOKENS) * extract.CHARS_PER_TOKEN + 2000
    # a small model gets a small prompt: compact summary, at most LOCAL_MAX_ROWS question-relevant rows, short answer
    assert len(user) < 16000 and req["options"]["num_predict"] == ask.LOCAL_NUM_PREDICT
    body = r.json()
    assert body["reader"] == "ollama" and body["model"] == config.OLLAMA_MODEL and body["documents"] > 0 and "seconds" in body and "note" not in body


def test_ask_rows_are_picked_for_the_question():
    docs = [
        {"id": 1, "issue_date": "2026-03-01", "doc_type": "sales_invoice", "treatment": "revenue", "counterparty": "John Murphy",
         "document_number": "INV-14", "net_amount": 4200, "total": 4767, "payment_status": "unpaid", "project": "12 Oak Drive", "summary": "Re-roof"},
        {"id": 2, "issue_date": "2026-03-05", "doc_type": "receipt", "treatment": "expense", "counterparty": "Chadwicks",
         "document_number": None, "net_amount": 98.5, "total": 121.16, "payment_status": "paid", "project": None, "summary": "Battens"},
        {"id": 3, "issue_date": "2026-02-01", "doc_type": "sales_invoice", "treatment": "revenue", "counterparty": "Kildare County Council",
         "document_number": "INV-9", "net_amount": 9000, "total": 9900, "payment_status": "overdue", "project": "Depot roof", "summary": "Flat roof"},
    ] + [{"id": 100 + i, "issue_date": f"2026-01-{i + 1:02d}", "doc_type": "receipt", "treatment": "expense", "counterparty": f"Shop {i}",
          "document_number": None, "net_amount": 10, "total": 12, "payment_status": "paid", "project": None, "summary": "fuel"} for i in range(100)]
    owed = ask.select_rows("Which customers still owe us money?", docs)
    assert [d["id"] for d in owed[:2]] == [1, 3] and len(owed) <= ask.LOCAL_MAX_ROWS  # unpaid / overdue sales first, newest first
    murphy = ask.select_rows("What did we invoice Murphy?", docs)
    assert murphy[0]["id"] == 1
    spend = ask.select_rows("Which supplier do we spend the most with?", docs)
    assert spend[0]["treatment"] == "expense" and all(d["id"] != 1 for d in spend[:50])
    assert sum(len(ask._doc_line(d, compact=True)) for d in spend) <= ask.LOCAL_MAX_ROW_CHARS


def test_ask_reports_a_busy_or_slow_ollama_clearly(admin, fresh_db, monkeypatch):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    settings.set_value("anthropic_api_key", "")
    admin.post("/api/admin/demo/load")
    fake.slow_models.add("qwen2.5:3b")
    monkeypatch.setattr(sync, "status", lambda: {"running": True})
    r = admin.post("/api/ask", json={"question": "Revenue?"})
    assert r.status_code == 504 and "did not finish" in r.json()["detail"] and "A sync is running" in r.json()["detail"]
    fake.slow_models.clear()
    fake.answers.append("Revenue was 1,000 EUR.")
    body = admin.post("/api/ask", json={"question": "Revenue?"}).json()
    assert body["answer"].startswith("Revenue") and "sync was running" in body["note"]
    fake.down = True
    r = admin.post("/api/ask", json={"question": "Revenue?"})
    assert r.status_code == 503 and "not reachable" in r.json()["detail"]


def test_sync_end_to_end_with_ollama_and_no_claude_key(admin, fresh_db, monkeypatch, tmp_path):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    folder = tmp_path / "Docs"
    folder.mkdir()
    (folder / "INV-2026-014.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    (folder / "chadwicks.pdf").write_bytes(pdf_with_text("Chadwicks till receipt total 121.16 PAID"))
    (folder / "photo.jpg").write_bytes(jpeg_bytes())
    cfg = admin.get("/api/config").json()
    assert cfg["llm_provider"] == "ollama" and cfg["llm_ready"] is True and cfg["has_api_key"] is False and cfg["llm_model"] == "qwen2.5:3b"
    s = admin.get("/api/admin/overview").json()["settings"]
    assert s["llm_ready"] is True and s["llm_url"] == config.OLLAMA_BASE_URL
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    assert admin.post(f"/api/admin/sources/{src['id']}/sync").status_code == 200  # no Claude key needed
    wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=100").json()}
    assert docs["INV-2026-014.txt"]["status"] == "done"
    assert admin.get(f"/api/documents/{docs['INV-2026-014.txt']['id']}").json()["model"] == "ollama/qwen2.5:3b"
    assert docs["chadwicks.pdf"]["status"] == "done" and docs["chadwicks.pdf"]["doc_type"] == "receipt"
    assert docs["photo.jpg"]["status"] == "skipped" and "photo" in docs["photo.jpg"]["error"] and "fallback reader" in docs["photo.jpg"]["error"]
    assert sync.status()["errors"] == 0
    # the Admin "Check Ollama" button
    fake.answers.append("OK")
    r = admin.post("/api/admin/llm-check").json()
    assert r["ok"] and r["provider"] == "ollama" and r["models"] == ["qwen2.5:3b"]
    # Ollama goes to sleep: the next run stops with one clear message, no error rows
    fake.down = True
    (folder / "INV-2.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    assert "not reachable" in sync.status()["message"] and admin.get("/api/admin/sources").json()[0]["last_status"] == "failed"
    assert all(d["status"] != "error" for d in admin.get("/api/documents?limit=100").json())


def test_skipped_photos_are_read_by_the_next_sync_once_a_vision_reader_exists(admin, fresh_db, monkeypatch, tmp_path, fake_claude):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    settings.set_value("anthropic_api_key", "")  # Ollama only, no fallback yet
    folder = tmp_path / "Docs"
    folder.mkdir()
    (folder / "INV-1.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    (folder / "photo.jpg").write_bytes(jpeg_bytes())
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=100").json()}
    assert docs["photo.jpg"]["status"] == "skipped" and docs["photo.jpg"]["error"].startswith("needs a vision reader")
    # a plain sync changes nothing while no vision reader exists
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    assert {d["name"]: d["status"] for d in admin.get("/api/documents?limit=100").json()}["photo.jpg"] == "skipped" and len(fake.requests) == 1
    # the admin names Claude as the fallback: the next ordinary sync reads just the photo
    from conftest import FAKE_KEY
    settings.set_many({"anthropic_api_key": FAKE_KEY, "llm_fallback": "claude"})
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=100").json()}
    assert docs["photo.jpg"]["status"] == "done" and len(fake_claude.calls) == 1 and len(fake.requests) == 1  # the text file was not re-read
    assert admin.get(f"/api/documents/{docs['photo.jpg']['id']}").json()["model"] == "fake-model"


def test_a_skipped_handwritten_file_can_be_entered_by_hand(admin, fresh_db, monkeypatch, tmp_path):
    """A photo Ollama cannot read: the owner types the figures in. It becomes a done, hand-entered
    document that counts in the dashboard and is left alone by every later sync."""
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    settings.set_value("anthropic_api_key", "")
    folder = tmp_path / "Docs"
    folder.mkdir()
    (folder / "handwritten receipt.jpg").write_bytes(jpeg_bytes())
    (folder / "site note.jpg").write_bytes(jpeg_bytes())
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?status=skipped").json()}
    assert set(docs) == {"handwritten receipt.jpg", "site note.jpg"}
    rid = docs["handwritten receipt.jpg"]["id"]
    before = admin.get("/api/summary").json()["totals"]

    # the type is required: it decides how the figures are counted
    r = admin.patch(f"/api/documents/{rid}", json={"total": 121.16})
    assert r.status_code == 400 and "document type" in r.json()["detail"]
    # the usual direction / currency / payment status are filled in when left blank
    r = admin.patch(f"/api/documents/{rid}", json={"doc_type": "receipt", "counterparty": "Chadwicks", "issue_date": "2026-02-14", "total": 121.16, "vat_amount": 22.66})
    d = r.json()
    assert r.status_code == 200 and d["status"] == "done" and d["overridden"] == 1 and d["error"] is None
    assert d["model"] == "manual" and d["direction"] == "money_out" and d["treatment"] == "expense" and d["currency"] == "EUR"
    assert d["payment_status"] == "unknown" and d["subtotal"] == 98.5 and d["net_amount"] == 98.5 and d["confidence"] == 1.0 and d["flags"] == []
    assert admin.get("/api/summary").json()["totals"]["expenses"] == pytest.approx(before["expenses"] + 98.5)
    assert sync.status()["read_by"] == {"manual": 1}
    listed = {x["name"]: x for x in admin.get("/api/documents").json()}
    assert listed["handwritten receipt.jpg"]["model"] == "manual" and listed["handwritten receipt.jpg"]["status"] == "done"

    # a site photo is "not a financial document": done, counts nothing, no longer skipped
    nid = docs["site note.jpg"]["id"]
    d = admin.patch(f"/api/documents/{nid}", json={"doc_type": "other", "direction": "none", "payment_status": "not_applicable"}).json()
    assert d["status"] == "done" and d["treatment"] == "none" and d["net_amount"] is None
    assert admin.get("/api/documents?status=skipped").json() == []

    # later syncs, even a full re-read, leave hand-entered figures alone
    admin.post(f"/api/admin/sources/{src['id']}/sync?force=1"); wait_sync()
    d = admin.get(f"/api/documents/{rid}").json()
    assert d["status"] == "done" and d["total"] == 121.16 and d["model"] == "manual" and fake.requests == []
    # a correction of a document a model read keeps the model's name (it is an edit, not a hand entry)
    (folder / "INV-1.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    inv = {x["name"]: x for x in admin.get("/api/documents").json()}["INV-1.txt"]
    d = admin.patch(f"/api/documents/{inv['id']}", json={"project": "Oak Drive"}).json()
    assert d["model"] == inv["model"] != "manual" and d["project"] == "Oak Drive" and d["overridden"] == 1


def test_claude_provider_still_works_and_needs_a_key(admin, fresh_db, monkeypatch, fake_claude):
    settings.set_value("llm_provider", "claude")
    cfg = admin.get("/api/config").json()
    assert cfg["llm_provider"] == "claude" and cfg["llm_ready"] is True
    fields, model = extract.extract(_meta("INV-1.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert model == "fake-model" and fields["doc_type"] == "sales_invoice"
    settings.set_value("anthropic_api_key", "")
    assert admin.get("/api/config").json()["llm_ready"] is False
    assert admin.post("/api/sync").status_code == 400


def test_provider_can_be_switched_in_admin_and_status_follows(admin, fresh_db, monkeypatch, fake_claude):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    assert admin.put("/api/admin/settings", json={"llm_provider": "gpt"}).status_code == 400
    r = admin.put("/api/admin/settings", json={"llm_provider": "claude", "llm_fallback": True}).json()
    assert r["llm_provider"] == "claude" and r["llm_fallback"] == "claude" and settings.llm_provider() == "claude"
    fields, model = extract.extract(_meta("INV-1.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert model == "fake-model" and fake.requests == []  # Claude read it
    st = llm.refresh_status()
    assert st["state"] == "ready" and st["provider"] == "claude" and st["label"] == "Claude ready"
    r = admin.put("/api/admin/settings", json={"llm_provider": "ollama"}).json()
    assert r["llm_provider"] == "ollama" and r["llm_fallback_usable"] is True  # fallback claude + key saved
    assert [p["id"] for p in r["providers"]] == ["ollama", "claude", "gemini"] and r["providers"][2]["ready"] is False
    fields, model = extract.extract(_meta("INV-2.txt", "text/plain"), FileContent(mime="text/plain", text=INVOICE_TEXT))
    assert model == "ollama/qwen2.5:3b" and len(fake.requests) == 1


def test_live_status_connected_unreachable_and_model_missing(admin, fresh_db, monkeypatch):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    st = llm.refresh_status()
    assert st["state"] == "connected" and st["ok"] and st["version"] == "0.40.14" and st["checked_at"] and st["probe"] is None
    assert fake.requests == []  # the periodic check never calls the model
    v = admin.get("/api/version").json()
    assert v["llm"]["state"] == "connected" and v["llm"]["label"] == "Ollama connected" and v["llm"]["model"] == "qwen2.5:3b"
    assert admin.get("/api/config").json()["llm_status"]["state"] == "connected"
    fake.down = True
    st = llm.refresh_status()
    assert st["state"] == "unreachable" and st["ok"] is False and "Is the Ollama PC awake" in st["message"]
    assert admin.get("/api/sync/status").json()["llm"]["label"] == "Ollama unreachable"
    fake.down = False
    monkeypatch.setattr(config, "OLLAMA_MODEL", "phi3:mini")
    st = llm.refresh_status()
    assert st["state"] == "model_missing" and "ollama pull phi3:mini" in st["message"]
    # the Admin "Check now" button: same check plus a probe, and it updates the stored status
    monkeypatch.setattr(config, "OLLAMA_MODEL", "qwen2.5:3b")
    fake.answers.append("OK")
    r = admin.post("/api/admin/llm-check").json()
    assert r["state"] == "connected" and r["probe"] == "OK" and llm.status()["state"] == "connected"


def test_read_by_counts_show_which_model_produced_the_figures(admin, fresh_db, monkeypatch, tmp_path):
    fake = FakeOllama()
    install_fake_ollama(monkeypatch, fake)
    folder = tmp_path / "Docs"
    folder.mkdir()
    for i in range(3):
        (folder / f"INV-{i}.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    st = admin.get("/api/sync/status").json()
    assert st["read_by"] == {"ollama/qwen2.5:3b": 3}
    assert admin.get("/api/summary").json()["totals"]["revenue"] == 3 * 4200.0  # the figures, not the files, are in the ledger


def test_eighth_pass_credit_by_name_on_a_fresh_read_decimal_only_when_impossible_totals_page_and_supplier_rate(fresh_db):
    from app import analytics, db
    # the file's name makes a credit note of a fresh read too, with no text to say so (a scanned credit note)
    cn = extract.credit_guard(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "document_number": "77", "subtotal": 80.0, "vat_amount": 18.4, "total": 98.4, "flags": []}), "", name="Fixings Co Credit Note 77.pdf")
    assert (cn["doc_type"], cn["sign"]) == ("credit_note", -1)
    # Dutch amounts without cents are amounts: "3.600,-" is 3,600
    assert textract.amount_in_text("Totaal € 3.600,-\nAantal 36,00", 3600.0) and textract.largest_amount("Aantal 36,00\nTotaal 3.600,-") == 3600.0
    # a plausible figure is never shrunk: 3,600 read right, with a "36,00" somewhere on the invoice
    plausible = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 3600.0, "vat_amount": 0.0, "total": 3600.0, "flags": []})
    kept = extract.apply_text_total(plausible, "Green roof trays\nAantal 36,00\nPrijs 100,00\nBedrag 3.000,00\nVerzending 600,00\nBTW verlegd")
    assert kept["total"] == 3600.0 and "decimal_restored" not in kept["flags"]
    # an impossible one still is: a hundred times anything on the document
    lost = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 1234560.0, "vat_amount": 0.0, "total": 1234560.0, "flags": []})
    back = extract.apply_text_total(lost, "Day works site A\nTotal 12,345.60\nVAT to be accounted for by the principal contractor")
    assert back["total"] == 12345.60 and "decimal_restored" in back["flags"]
    # a row an older pass shrunk is judged again from the reader's own answer
    undone = extract.undo_text_fixes({"treatment": "expense", "total": 36.0, "subtotal": 36.0, "vat_amount": 0.0, "net_amount": 36.0, "flags": ["decimal_restored"]}, '{"total": 3600.0, "subtotal": 3600.0, "vat_amount": 0.0}')
    assert (undone["total"], undone["flags"]) == (3600.0, [])
    # net = total beside a VAT figure: the total is net plus VAT
    added = extract.sanity_figures(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 20000.0, "vat_amount": 4600.0, "total": 20000.0, "flags": []}))
    assert added["total"] == 24600.0 and "figures_fixed" in added["flags"]
    # the page with the totals box is kept when the last page is terms
    pages = ["Membrane Co invoice 1\nRoll 1 " + "x" * 300, "Roll 2 " + "y" * 300 + "\nTotal ex. tax 20,000.00\nVAT 23% 4,600.00\nTotal incl. tax 24,600.00", "Terms and conditions " + "z" * 400]
    text, cut = textract.pick_pages(pages, 900)
    assert cut and "Total incl. tax 24,600.00" in text
    # a tiny total beside a "Total 1.00" quantity line is still a tiny total
    tiny = extract.apply_text_total(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "subtotal": 1.0, "vat_amount": 0.0, "total": 1.0, "flags": []}), "Roof boards 12 x 48.50\nTotal 1.00\nCarriage 35.00")
    assert "total_tiny" in tiny["flags"]
    # the outlier rule wants five invoices; a 1.00 among a supplier's hundreds is marked the other way
    few = [{"id": i, "treatment": "expense", "model": "ollama/x", "counterparty": "Day Works Ltd", "net_amount": v, "total": v, "flags": [], "name": f"i{i}.pdf"} for i, v in enumerate([1200.0, 4000.0, 15000.0, 234560.0])]
    assert not any("figure_outlier" in d["flags"] for d in analytics._flag_figure_outliers(few))
    five = few + [{"id": 9, "treatment": "expense", "model": "ollama/x", "counterparty": "Day Works Ltd", "net_amount": 800.0, "total": 800.0, "flags": [], "name": "i9.pdf"}]
    assert "figure_outlier" in analytics._flag_figure_outliers(five)[3]["flags"]
    small = [{"id": i, "treatment": "expense", "model": "ollama/x", "counterparty": "Board Co", "net_amount": v, "total": v, "flags": [], "name": f"b{i}.pdf"} for i, v in enumerate([1.0, 300.0, 1200.0, 4000.0])]
    assert "total_tiny" in analytics._flag_figure_outliers(small)[0]["flags"]
    # a supplier who charges 23 % on every invoice: a figure read as both net and total is the gross
    sup = [{"id": i, "treatment": "expense", "model": "ollama/x", "counterparty": "Fixings Co", "net_amount": 100.0 * i, "vat_amount": 23.0 * i, "total": 123.0 * i, "flags": []} for i in (1, 2, 3)]
    sup.append({"id": 4, "treatment": "expense", "model": "ollama/x", "counterparty": "Fixings Co", "net_amount": 615.0, "vat_amount": None, "total": 615.0, "flags": []})
    rated = analytics._flag_vat_outliers(sup)[3]
    assert (rated["net_amount"], rated["vat_amount"]) == (500.0, 115.0) and "net_from_supplier_rate" in rated["flags"]
    # the documents list filtered by a mark
    sid = db.create_source("local", "Box", local_folder=str(fresh_db))
    did = db.upsert_file_metadata({"source": "local", "source_ref": sid, "source_id": "x:d", "name": "d.pdf", "mime": "application/pdf", "folder": "", "web_link": "", "size": 1, "modified_at": "2026-01-01T00:00:00+00:00"})
    db.save_extraction(did, {"doc_type": "supplier_invoice", "direction": "money_out", "treatment": "expense", "total": 36.0, "subtotal": 36.0, "net_amount": 36.0, "flags": ["decimal_restored"]}, "ollama/x")
    assert [d["id"] for d in db.list_documents({"flag": "decimal_restored"})] == [did] and db.list_documents({"flag": "figure_outlier"}) == []


def test_ninth_pass_no_guessed_totals_day_first_dates_site_not_supplier_line_split_and_supplier_category(fresh_db):
    from app import categorise, jobs
    # no figure is ever guessed from the largest amount on the page: the terms of sale carry amounts too
    terms = "Membrane Co\nInvoice 12\nTerms of sale: deliveries of less than 4,000.00 excluding VAT carry a charge.\nPage 2 of 2\n"
    bare = extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "counterparty": "Membrane Co", "flags": []})
    assert extract.fill_missing_figures(bare, terms).get("total") is None and "needs_review" in extract.fill_missing_figures(bare, terms)["flags"]
    # a date the reader took month first, put right by the document's own notation
    dated = extract.day_first_dates({"issue_date": "2026-01-04", "due_date": "2026-02-03", "flags": []}, "Fixings Co\nInvoice date 01/04/26\nDue 03/02/26\n")
    assert (dated["issue_date"], dated["due_date"]) == ("2026-04-01", "2026-02-03") and "date_day_first" in dated["flags"]
    assert extract.day_first_dates({"issue_date": "2026-04-01", "flags": []}, "Invoice date 01/04/26") == {"issue_date": "2026-04-01", "flags": []}  # already right: untouched
    # a site's name is never the supplier
    jd = {"c1": {"key": "c1", "name": "Embassy Annex Town", "words": {"embassy", "annex", "town"}, "code": None},
          "c2": {"key": "c2", "name": "Riverside Park", "words": {"riverside", "park"}, "code": None},
          "c3": {"key": "c3", "name": "Cherry Grove Blk 3", "words": {"cherry", "grove", "blk"}, "code": None}}
    assert extract.names_site("Embassy Annex", jd) and not extract.names_site("Annex Roofing Supplies Ltd", jd)
    guarded = extract.supplier_guard(extract.derive({"doc_type": "supplier_invoice", "direction": "money_out", "counterparty": "Embassy Annex", "subtotal": 100.0, "total": 123.0, "flags": []}), "Fixings Co Ltd\nInvoice\n", job_dir=jd)
    assert guarded["counterparty"] == "Fixings Co Ltd" and "supplier_from_text" in guarded["flags"]  # the letterhead names the supplier instead
    # one invoice over several jobs, split by its lines
    text = ("Invoice 14\nDay work Riverside Park 2 men | 2,600.00\nEmbassy Annex Town roof repairs | 680.00 |  | \nDay work Cherry Grove Blk 3 3 men 1,200.00\nTravel 120.00\nTotal 4,600.00\nVAT to be accounted for by the principal contractor")
    split = jobs.line_split(text, 4600.0, 4600.0, jd)
    assert _no_how(split) == [{"site": "Riverside Park", "amount": 2600.0, "job": "c2"}, {"site": "Embassy Annex Town", "amount": 680.0, "job": "c1"}, {"site": "Cherry Grove Blk 3", "amount": 1200.0, "job": "c3"}, {"site": "other lines", "amount": 120.0}]
    assert jobs.line_split(text, 9000.0, 9000.0, jd) is None and jobs.line_split("Day work Riverside Park | 2,600.00\nTotal 2,600.00", 2600.0, 2600.0, jd) is None  # the lines must add up; one job is no split
    assert jobs.job_of_line("Day work Riverside 2 men 2,600.00", jd) is None  # a single word of a site's name never names the job
    # a category set by hand on one of a supplier's invoices settles all of them; the odd one out follows the rest
    docs = [{"id": i, "treatment": "expense", "counterparty": "Membrane Co", "category": "materials_roofing", "flags": [], "name": f"m{i}.pdf"} for i in range(5)]
    docs.append({"id": 9, "treatment": "expense", "counterparty": "Membrane Co", "category": "waste_disposal", "flags": [], "name": "m9.pdf"})
    assert categorise.fill(docs)[5]["category"] == "materials_roofing"
    by_hand = [{"id": 1, "treatment": "expense", "counterparty": "Board Co", "category": "materials_roofing", "flags": [], "overridden": 1, "name": "b1.pdf"},
               {"id": 2, "treatment": "expense", "counterparty": "Board Co", "category": "waste_disposal", "flags": [], "name": "b2.pdf"}]
    assert categorise.fill(by_hand)[1]["category"] == "materials_roofing"


def test_tenth_pass_section_subtotal_is_not_the_net_sections_split_majority_category_and_the_to_check_list(fresh_db):
    from app import analytics, categorise, db, jobs
    # a "Subtotal" under one site's section is not the invoice's net: the difference to the total is no VAT rate
    inv = {"treatment": "expense", "total": 11480.0, "subtotal": 11480.0, "vat_amount": 0.0, "net_amount": 11480.0, "flags": []}
    text = "Riverside Park\nDay work 2 men 2,980.00\nSubtotal 2,980.00\nHarbour Quay\nDay work 8,500.00\nSubtotal 8,500.00\nInvoice Total 11,480.00\n"
    kept = extract.apply_text_total(inv, text)
    assert kept["subtotal"] == 11480.0 and "net_from_text" not in kept["flags"]
    vat = extract.apply_text_total({"treatment": "expense", "total": 1230.0, "subtotal": 1230.0, "vat_amount": 0.0, "net_amount": 1230.0, "flags": []}, "Goods\nSubtotal 1,000.00\nVAT 23% 230.00\nInvoice Total 1,230.00\n")
    assert vat["subtotal"] == 1000.0 and "net_from_text" in vat["flags"]  # a real net line still corrects a gross read as net
    # a row an older pass gave one section's subtotal as its net is judged again from the reader's answer
    undone = extract.undo_text_fixes({"treatment": "expense", "total": 11480.0, "subtotal": 2980.0, "vat_amount": 8500.0, "net_amount": 2980.0, "flags": ["net_from_text"]}, '{"total": 11480.0, "subtotal": 11480.0, "vat_amount": 0.0}')
    assert (undone["subtotal"], undone["flags"]) == (11480.0, [])
    # sections: a site's name on its own line, its amounts below
    jd = {"c1": {"key": "c1", "name": "Harbour Quay", "words": {"harbour", "quay"}, "code": None}, "c2": {"key": "c2", "name": "Riverside Park", "words": {"riverside", "park"}, "code": None}}
    split = jobs.line_split(text, 11480.0, 11480.0, jd)
    assert _no_how(split) == [{"site": "Riverside Park", "amount": 2980.0, "job": "c2"}, {"site": "Harbour Quay", "amount": 8500.0, "job": "c1"}]
    assert jobs.line_split(text, 11480.0, 2980.0, jd) == split  # a wrong net stored earlier: the total still stands the lines over
    # the supplier's majority category, unless the invoice's own words say what its label says
    docs = [{"id": i, "treatment": "expense", "counterparty": "Membrane Co", "category": "materials_roofing", "flags": [], "name": f"m{i}.pdf", "summary": "Membrane rolls"} for i in range(5)]
    docs += [{"id": 9, "treatment": "expense", "counterparty": "Membrane Co", "category": "waste_disposal", "flags": [], "name": "m9.pdf", "summary": "Membrane rolls and primer"} for _ in range(4)]
    docs.append({"id": 20, "treatment": "expense", "counterparty": "Membrane Co", "category": "waste_disposal", "flags": [], "name": "m20.pdf", "summary": "Skip hire and waste disposal of old felt"})
    filled = categorise.fill(docs)
    assert filled[5]["category"] == "materials_roofing" and filled[9]["category"] == "waste_disposal"
    # the list of everything to check by hand
    sid = db.create_source("local", "Box", local_folder=str(fresh_db))
    ids = [db.upsert_file_metadata({"source": "local", "source_ref": sid, "source_id": f"x:{k}", "name": f"{k}.pdf", "mime": "application/pdf", "folder": "", "web_link": "", "size": 1, "modified_at": "2026-03-01T00:00:00+00:00"}) for k in "ab"]
    db.save_extraction(ids[0], {"doc_type": "supplier_invoice", "direction": "money_out", "treatment": "expense", "sign": 1, "counterparty": "Fixings Co", "total": 1.0, "subtotal": 1.0, "net_amount": 1.0, "flags": ["total_tiny"], "issue_date": "2026-03-01"}, "ollama/x")
    db.save_extraction(ids[1], {"doc_type": "supplier_invoice", "direction": "money_out", "treatment": "expense", "sign": 1, "counterparty": "Fixings Co", "total": 123.0, "subtotal": 100.0, "vat_amount": 23.0, "net_amount": 100.0, "flags": [], "issue_date": "2026-03-01"}, "ollama/x")
    rows = analytics.review_list(db.all_done_documents())
    assert [r["id"] for r in rows] == [ids[0]] and rows[0]["marks"] == ["total_tiny"]
    assert analytics.review_list(db.all_done_documents(), "2026-04-01", None) == []


def test_eleventh_pass_split_reason_duplicates_across_folders_and_a_hand_set_duplicate(fresh_db):
    from app import analytics, db, jobs
    jd = {"c1": {"key": "c1", "name": "Embassy Annex Town", "words": {"embassy", "annex", "town"}, "code": None},
          "c2": {"key": "c2", "name": "Riverside Park", "words": {"riverside", "park"}, "code": None}}
    # why no split was made is said in one sentence
    assert jobs.line_split_why("", 100.0, 100.0, jd) == (None, "no text in the file (a scan): the lines cannot be read")
    assert jobs.line_split_why("Day work 2,600.00", 2600.0, 2600.0, {})[1].startswith("no jobs on the sheet")
    assert jobs.line_split_why("Day work 2,600.00", None, None, jd)[1].startswith("no net or total")
    assert jobs.line_split_why("Day work 2,600.00\nTravel 120.00", 2720.0, 2720.0, jd)[1] == "no line names a job the sheet knows (2 amount line(s), none under a job)"
    assert jobs.line_split_why("Day work Riverside Park 2,600.00\nTravel 120.00", 2720.0, 2720.0, jd)[1] == "one job named only: Riverside Park 2,600.00 (1 amount line(s) under no job)"
    text = "Day work Riverside Park 2,600.00\nEmbassy Annex Town 680.00\nTotal 9,000.00"
    parts, why = jobs.line_split_why(text, 9000.0, 9000.0, jd)
    assert parts is None and why == "the parts (Riverside Park 2,600.00; Embassy Annex Town 680.00) come to 3,280.00, not the net (9,000.00, 9,000.00): a split must account for the whole invoice"
    parts, why = jobs.line_split_why(text, 3280.0, 3280.0, jd)
    assert why is None and [p["amount"] for p in parts] == [2600.0, 680.0]
    # the reason is kept with the document, cleared when a split is made
    sid = db.create_source("local", "Box", local_folder=str(fresh_db))
    ids = []
    for key, folder, number, size in (("a", "May", "INVOICE No.01/2026", 500), ("b", "Jul", "01/2026", 500), ("c", "Jul", "", 700), ("d", "Sep", "", 500), ("e", "Sep", "77", 900)):
        ids.append(db.upsert_file_metadata({"source": "local", "source_ref": sid, "source_id": f"x:{key}", "name": f"inv {key}.pdf", "mime": "application/pdf",
                                            "folder": folder, "web_link": "", "size": size, "modified_at": "2026-01-01T00:00:00+00:00"}))
        db.save_extraction(ids[-1], {"doc_type": "supplier_invoice", "direction": "money_out", "treatment": "expense", "counterparty": "Rain Co Ltd", "document_number": number,
                                     "issue_date": "2026-06-29" if key != "e" else "2026-07-01", "total": 1230.0, "subtotal": 1000.0, "vat_amount": 230.0, "net_amount": 1000.0, "flags": []}, "ollama/x")
    db.set_text_refs(ids[0], "", None, sync.SCAN_VERSION, "one job named only: Riverside Park 2,600.00 (1 amount line(s) under no job)")
    db.set_text_refs(ids[1], "", [{"site": "A", "amount": 1.0}, {"site": "B", "amount": 2.0}], sync.SCAN_VERSION, "ignored: a split was made")
    assert db.get_document(ids[0])["split_note"].startswith("one job named only") and db.get_document(ids[1])["split_note"] is None
    # one invoice filed in two folders: the same number ("INVOICE No." stripped), the same date and amount, the same size and amount
    docs = db.all_done_documents()
    by = {d["id"]: d for d in analytics._drop_same_numbers(docs)}
    assert not by[ids[0]].get("duplicate_of")  # the oldest is kept
    assert by[ids[1]]["duplicate_of"] == ids[0] and "duplicate_number" in by[ids[1]]["flags"]
    assert by[ids[2]]["duplicate_of"] == ids[0] and "duplicate_file" in by[ids[2]]["flags"]  # same supplier, date and amount, no number
    assert by[ids[3]]["duplicate_of"] == ids[0] and "duplicate_file" in by[ids[3]]["flags"]  # same supplier, size and amount
    assert not by[ids[4]].get("duplicate_of")  # another number, another date, another size: its own invoice
    # the hand-edited copy is the one kept, whatever its age; a duplicate set or cleared by hand stands
    db.update_document(ids[1], {"summary": "checked"}, {})
    by = {d["id"]: d for d in analytics._drop_same_numbers(db.all_done_documents())}
    assert not by[ids[1]].get("duplicate_of") and by[ids[0]]["duplicate_of"] == ids[1] and by[ids[2]]["duplicate_of"] == ids[1]
    db.update_document(ids[4], {"duplicate_of": ids[1]}, {})
    db.update_document(ids[3], {"duplicate_of": None}, {})
    by = {d["id"]: d for d in analytics._drop_same_numbers(db.all_done_documents())}
    assert by[ids[4]]["duplicate_of"] == ids[1] and not by[ids[3]].get("duplicate_of")
    totals = analytics._money([d for d in by.values() if not d.get("duplicate_of")], None, None)[0]
    assert totals["expenses"] == 2000.0  # the kept copy and the one cleared by hand


def test_a_subcontractor_sheet_splits_by_line_with_joined_names_a_client_veto_and_the_lines_naming_no_job():
    from app import jobs
    jd = {"c267": {"key": "c267", "name": "James Street (job 267)", "words": {"james"}, "code": None, "client": "Oakfield Developments"},
          "c277": {"key": "c277", "name": "Riverwest ABC (job 277)", "words": {"riverwest", "abc"}, "aliases": jobs.alias_sets("River west"), "code": None, "client": "Oakfield Developments"},
          "c266": {"key": "c266", "name": "Embassy Annex (job 266)", "words": {"embassy", "annex"}, "code": None, "client": "Pinecroft Builders"},
          "c249": {"key": "c249", "name": "Taurus Units (job 249)", "words": {"taurus", "units"}, "code": None, "client": "Quiet Air"}}
    # a sheet read row by row: "River west" (an approved alias) names Riverwest, the three jobs' lines make the Gross Pay together
    text = "Invoice 14\nSt James Torch One 3090\nRiver west - Hot Melt Roof 7826\nEmbassy Annex - 2men 440\nEmbassy Annex - 1man 240\nGross Pay 11596"
    parts, why = jobs.line_split_why(text, 11596.0, 11596.0, jd)
    assert why is None and _no_how(parts) == [{"site": "James Street (job 267)", "amount": 3090.0, "job": "c267"}, {"site": "Riverwest ABC (job 277)", "amount": 7826.0, "job": "c277"},
                                     {"site": "Embassy Annex (job 266)", "amount": 680.0, "job": "c266"}]
    # the site word with another client's name or another job's word beside it names neither job
    assert jobs.job_of_line("River west - Hot Melt Roof 7826", jd) == "c277"
    assert jobs.job_of_line("River west Quiet Air 2 men 480", jd) is None and jobs.job_of_line("River west Taurus 2 men 480", jd) is None
    assert jobs.job_of_line("Riverwest - Hot Melt Roof 7826", jd) == "c277" and jobs.job_of_line("Rivrwest - Hot Melt Roof 7826", jd) is None  # the alias run together; a misspelling never
    # the named parts and the lines naming no job make the net together: split, the rest as other lines
    text = "Day work St James 2 men 2,600.00\nEmbassy Annex Town 680.00\nVan 5,720.00\nTotal 9,000.00"
    parts, why = jobs.line_split_why(text, 9000.0, 9000.0, jd)
    assert why is None and _no_how(parts) == [{"site": "James Street (job 267)", "amount": 2600.0, "job": "c267"}, {"site": "Embassy Annex (job 266)", "amount": 680.0, "job": "c266"}, {"site": "other lines", "amount": 5720.0}]
    parts, why = jobs.line_split_why(text, 12000.0, 12000.0, jd)
    assert parts is None and why.endswith("not the net (12,000.00, 12,000.00); nor with the 5,720.00 of lines naming no job, 9,000.00: a split must account for the whole invoice")


def test_a_pdf_read_amounts_first_is_paired_back_into_rows_and_an_approved_alias_names_its_job():
    from app import jobs, textract
    jd = {"c274": {"key": "c274", "name": "St Fintan's Lodge (job 274)", "words": {"fintan", "lodge"}, "aliases": jobs.alias_sets("St Fintas Lodge"), "code": None, "client": "Oakfield Developments"},
          "c278": {"key": "c278", "name": "Millfield Navan (job 278)", "words": {"millfield", "navan"}, "code": None, "client": "Pinecroft Builders"}}
    assert textract.line_amount("650,00€ 2.600,00€") == 2600.0 and textract.line_amount("8.986,00€ 8.986,00€") == 8986.0 and textract.line_amount("Travel 120.00 EUR") == 120.0
    assert textract.line_amount("Account no 20134671") is None and textract.line_amount("Date 12.05.2026") is None  # digits that are no amount
    # the amounts come first, the descriptions after: paired by the quantity ("x 4nr" for 650 × 4), the rest in order; bank digits never an amount
    text = "Invoice 12\n8.986,00€ 8.986,00€\n650,00€ 2.600,00€\nMillfield Navan x 4nr dormers\nSt. Fintas Lodge - High Roof PVC\nIBAN IE12 BANK 9000 0000 2013 4671\nGross Pay 11.586,00€"
    parts, why = jobs.line_split_why(text, 11586.0, 11586.0, jd)
    assert why is None and _no_how(parts) == [{"site": "St Fintan's Lodge (job 274)", "amount": 8986.0, "job": "c274"}, {"site": "Millfield Navan (job 278)", "amount": 2600.0, "job": "c278"}]
    # no quantity to go by: in order
    text = "8.986,00€ 8.986,00€\n2.600,00€ 2.600,00€\nSt. Fintas Lodge - High Roof PVC\nMillfield Navan dormers\n"
    assert [p["job"] for p in jobs.line_split(text, 11586.0, 11586.0, jd)] == ["c274", "c278"]
    # an approved alias names its job on a line; a misspelling never does, nor a single word of the name; two jobs alike name neither
    assert jobs.job_of_line("St. Fintas Lodge - High Roof PVC", jd) == "c274" and jobs.job_of_line("Milfield Navan dormers", jd) is None
    assert jobs.job_of_line("Mill field Navan dormers", jd) == "c278"  # the name's words apart: still the full name
    assert jobs.job_of_line("Millfield dormers", jd) is None and jobs.job_of_line("St Fintans Lodge - High Roof PVC", jd) is None
    two = {**jd, "c279": {"key": "c279", "name": "Millfield Trim (job 279)", "words": {"millfield", "trim"}, "code": None, "client": "Pinecroft Builders"}}
    assert jobs.job_of_line("Millfield Navan dormers", two) == "c278" and jobs.job_of_line("Millfield dormers", two) is None


def test_a_pdfs_descriptions_past_the_gross_pay_line_and_its_closing_words_still_pair_with_the_amounts():
    """The amounts first, then the sheet's own total, a date, "Thank you for your business", "Payment due within 7
    days", and only then the descriptions: the pairing reaches them, and the footer lines are no description."""
    from app import jobs
    jd = {"c274": {"key": "c274", "name": "St Fintan's Lodge (job 274)", "words": {"fintan", "lodge"}, "aliases": jobs.alias_sets("St Fintas Lodge"), "code": None, "client": "Oakfield Developments"},
          "c278": {"key": "c278", "name": "Millfield Navan (job 278)", "words": {"millfield", "navan"}, "code": None, "client": "Pinecroft Builders"}}
    text = ("Invoice 12\nDate 12.07.2026\n8.986,00€ 8.986,00€\n650,00€ 2.600,00€\nGross Pay 11.586,00€\nThank You for your Business\n"
            "Payment due within 7 days\n12.07.2026\nMillfield Navan x 4nr dormers\nSt. Fintas Lodge - High Roof PVC\nIBAN IE12 BANK 9000 0000 2013 4671\n")
    parts, why = jobs.line_split_why(text, 11586.0, 11586.0, jd)
    assert why is None and _no_how(parts) == [{"site": "St Fintan's Lodge (job 274)", "amount": 8986.0, "job": "c274"}, {"site": "Millfield Navan (job 278)", "amount": 2600.0, "job": "c278"}]
    # no quantity to go by: in order, the closing words skipped
    text = "8.986,00€ 8.986,00€\n2.600,00€ 2.600,00€\nGross Pay 11.586,00€\nThank You for your Business\nSt. Fintas Lodge - High Roof PVC\nMillfield Navan dormers\n"
    assert [p["job"] for p in jobs.line_split(text, 11586.0, 11586.0, jd)] == ["c274", "c278"]
    # one description only after the amounts: nothing is guessed
    assert jobs.line_split("8.986,00€ 8.986,00€\n2.600,00€ 2.600,00€\nThank You for your Business\nMillfield Navan dormers\n", 11586.0, 11586.0, jd) is None


def test_a_place_word_shared_by_two_jobs_names_or_addresses_names_neither():
    """"Navan" is in one job's name and in another job's address (the job sheet's line under the site) or client's
    name: a line carrying the word alone goes to "other lines"; the full name still names its job."""
    from app import jobs
    jd = {"c221": {"key": "c221", "name": "Clonmore Navan (job 221)", "words": {"clonmore", "navan"}, "code": None, "client": "Oakfield Developments"},
          "c260": {"key": "c260", "name": "Boyne Weir (job 260)", "words": {"boyne", "weir"}, "place": {"navan"}, "code": None, "client": "Pinecroft Builders"}}
    assert jobs.job_of_line("Day work Navan 2 men 480.00", jd) is None
    assert jobs.job_of_line("Clonmore Navan 2 men 480.00", jd) == "c221" and jobs.job_of_line("Boyne weir 1 man 240.00", jd) == "c260"
    assert jobs.job_of_line("Day work Clonmore 2 men 480.00", jd) is None  # a single word of a name never names the job, however telling
    # a job named for the town alone, the town being another job's address: the word names neither
    one = {**jd, "c221": {**jd["c221"], "name": "Navan (job 221)", "words": {"navan"}}}
    assert jobs.job_of_line("Day work Navan 2 men 480.00", one) is None
    text = "Invoice 05\nDay work Clonmore Navan 2 men 480.00\nDay work Boyne Weir 1 man 240.00\nDay work Navan 2 men 960.00\nGross Pay 1680.00"
    assert _no_how(jobs.line_split(text, 1680.0, 1680.0, jd)) == [{"site": "Clonmore Navan (job 221)", "amount": 480.0, "job": "c221"}, {"site": "Boyne Weir (job 260)", "amount": 240.0, "job": "c260"}, {"site": "other lines", "amount": 960.0}]
    # the directory takes the place words from the job sheet's address and the client's name
    jd2 = jobs.directory([
        {"id": 1, "model": "jobtable", "project": "Clonmore Navan (job 221)", "counterparty": "Oakfield Developments", "counterparty_role": "customer", "doc_type": "other", "raw": {"job_no": "C221", "sheet": "Retention"}},
        {"id": 2, "model": "jobsheet", "project": "Boyne Weir (job 260)", "counterparty": "Boyne Weir", "counterparty_role": "customer", "doc_type": "other", "raw": {"job_no": "C260", "site": "Boyne Weir", "address": "Boyne Weir, Navan, Co. Meath", "invoices": [], "valuations": [], "contract": {}}},
        {"id": 3, "model": "jobtable", "project": "Riverside Apartments (job 262)", "counterparty": "Navan Homes Ltd", "counterparty_role": "customer", "doc_type": "other", "raw": {"job_no": "C262", "sheet": "Retention"}},
    ])
    assert jd2["260"]["place"] >= {"navan", "meath"} and "navan" in jd2["262"]["place"] and jd2["221"]["place"] == {"oakfield", "developments"}
    assert jobs.job_of_line("Day work Navan 2 men 480.00", jd2) is None and jobs.job_of_line("Riverside 2 men 480.00", jd2) == "262"


def test_a_pdfs_descriptions_scattered_among_header_words_and_a_bare_iban_still_pair_with_the_amounts():
    """The sheet's own layout read column by column: the two descriptions come after the Gross Pay line and the
    closing words, split by the lone words "Invoice" and "Description" and by a bare IBAN, and the first amount's
    description comes last. "x 4nr" pairs the second amount; the one description left pairs with the amount left."""
    from app import jobs
    jd = {"c274": {"key": "c274", "name": "St Fintan's Lodge (job 274)", "words": {"fintan", "lodge"}, "aliases": jobs.alias_sets("St Fintas Lodge"), "code": None, "client": "Oakfield Developments"},
          "c278": {"key": "c278", "name": "Millfield Navan (job 278)", "words": {"millfield", "navan"}, "code": None, "client": "Pinecroft Builders"}}
    text = ("Invoice No:\nDate:08.10.2026\nCompany: Someone\nAddress: 12 Some Road\nSome Estate\nDublin 15\nPhone No: 0871234567\nGmail someone@example.com\n"
            "VAT No: 1234567AB\nBank Acc No:\nInvoice To: Own Roofing LTD.\nUnit Price Subtotal\n8.986,00€             8.986,00€\n650,00€                2.600,00€\n"
            "VAT on this supply to be accounted for by the Principal Contractor. Gross Pay €11.586,00\nThank You for your Business.\nMillfield Navan x 4nr dormers\n"
            "Invoice\nIE29AIBK93115212345678\nDescription\nSt. Fintas Lodge - High Roof PVC\n")
    parts, why = jobs.line_split_why(text, 11586.0, 11586.0, jd)
    assert why is None and _no_how(parts) == [{"site": "St Fintan's Lodge (job 274)", "amount": 8986.0, "job": "c274"}, {"site": "Millfield Navan (job 278)", "amount": 2600.0, "job": "c278"}]
    assert jobs._not_a_job_line("IE29AIBK93115212345678") and jobs._not_a_job_line("Bank Acc No: 12345678") and not jobs._not_a_job_line("Day work Navan 2 men 480.00")
    # no quantity clue and a stray line between the descriptions: the lines naming a job pair in order
    text = "8.986,00€ 8.986,00€\n2.600,00€ 2.600,00€\nGross Pay 11.586,00€\nSt. Fintas Lodge - High Roof PVC\nDublin 15 office\nMillfield Navan dormers\n"
    assert [p["job"] for p in jobs.line_split(text, 11586.0, 11586.0, jd)] == ["c274", "c278"]
