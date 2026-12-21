"""A file served under a generic type is read by its own first bytes, an Excel 97-2003 workbook is read through
xlrd, and a file in an excluded folder (superseded copies) is left unread."""
from __future__ import annotations

import io
import struct
import zipfile

import openpyxl
import pytest

from app import db, sync, textract
from app.sources import XLS_MIME, FileContent, is_generic_mime, sniff_mime
from conftest import wait_sync
from fake_gemini import FakeGemini, install_fake_gemini
from test_gemini import INVOICE_TEXT


def biff2(rows: list[list]) -> bytes:
    """A one-sheet Excel 2.x (BIFF2) stream, the oldest .xls layout xlrd reads: BOF, LABEL / NUMBER cells, EOF."""
    out = struct.pack("<HHHH", 0x0009, 4, 0x0000, 0x0010)
    for r, row in enumerate(rows):
        for c, v in enumerate(row):
            if isinstance(v, (int, float)):
                out += struct.pack("<HHHH3sd", 0x0003, 15, r, c, b"\0\0\0", float(v))
            else:
                s = str(v).encode("latin-1")
                out += struct.pack("<HHHH3sB", 0x0004, 8 + len(s), r, c, b"\0\0\0", len(s)) + s
    return out + struct.pack("<HH", 0x000A, 0)


def xlsx_bytes(rows: list[list]) -> bytes:
    buf = io.BytesIO()
    wb = openpyxl.Workbook()
    for row in rows:
        wb.active.append(row)
    wb.save(buf)
    return buf.getvalue()


def test_sniff_mime_reads_the_first_bytes():
    assert sniff_mime(b"%PDF-1.4 ...") == "application/pdf"
    assert sniff_mime(b"\x89PNG\r\n\x1a\n" + b"\0" * 20) == "image/png"
    assert sniff_mime(b"\xff\xd8\xff\xe0" + b"\0" * 20) == "image/jpeg"
    assert sniff_mime(b"GIF89a" + b"\0" * 20) == "image/gif"
    assert sniff_mime(b"RIFF\x10\0\0\0WEBPVP8 " + b"\0" * 20) == "image/webp"
    assert sniff_mime(xlsx_bytes([["a", 1]])).endswith("spreadsheetml.sheet")
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w/>")
    assert sniff_mime(z.getvalue()).endswith("wordprocessingml.document")
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100 + "Workbook".encode("utf-16-le") + b"\0" * 10
    assert sniff_mime(ole) == XLS_MIME
    assert sniff_mime(ole.replace("Workbook".encode("utf-16-le"), "__substg1.0_".encode("utf-16-le"))) == "application/vnd.ms-outlook"
    assert sniff_mime(biff2([["x"]])) == XLS_MIME
    assert sniff_mime("Invoice 12\nTotal 40.00\n".encode()) == "text/plain"
    assert sniff_mime(bytes(range(256)) * 4) is None
    assert sniff_mime(b"") is None
    assert is_generic_mime("application/octet-stream") and is_generic_mime("") and not is_generic_mime("application/pdf")


def test_old_excel_is_read_sheet_by_sheet():
    data = biff2([["Supplier", "Net"], ["Roofs R Us Limited", 812.4], ["Dated", 45000.0]])
    sheets = textract.workbook_sheets(FileContent(mime=XLS_MIME, data=data))
    assert sheets == [("Sheet 1", "Supplier | Net\nRoofs R Us Limited | 812.4\nDated | 45000")]
    assert textract.is_spreadsheet(XLS_MIME)
    with pytest.raises(ValueError, match="unreadable .xls"):
        textract.workbook_sheets(FileContent(mime=XLS_MIME, data=b"not a workbook at all"))


def test_generic_types_are_sniffed_old_excel_read_and_excluded_folders_left(admin, fresh_db, monkeypatch, tmp_path):
    fake = FakeGemini()
    install_fake_gemini(monkeypatch, fake)
    folder = tmp_path / "Docs"
    folder.mkdir()
    (folder / "scan").write_bytes(INVOICE_TEXT.encode())  # no extension: served as octet-stream, its bytes are text
    (folder / "book.bin").write_bytes(xlsx_bytes([["Invoice", "Total", 4767.0]]))  # a workbook under a meaningless extension
    (folder / "old.xls").write_bytes(biff2([["INVOICE", "INV-7"], ["TOTAL", 4767.0]]))
    (folder / "blob.dat").write_bytes(b"MZ" + bytes(range(256)) * 8)  # bytes that are nothing the app reads
    sup = folder / "Superceeded Copies"
    sup.mkdir()
    (sup / "old summary.txt").write_text(INVOICE_TEXT, encoding="utf-8")
    src = admin.post("/api/admin/sources", json={"kind": "local", "name": "Docs", "local_folder": str(folder)}).json()
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    docs = {d["name"]: d for d in admin.get("/api/documents?limit=100").json()}
    assert docs["scan"]["status"] == "done" and docs["scan"]["mime"] == "text/plain"
    assert docs["book.bin"]["status"] == "done" and docs["book.bin"]["mime"].endswith("spreadsheetml.sheet")
    assert docs["old.xls"]["status"] == "done" and docs["old.xls"]["mime"] == XLS_MIME
    assert docs["blob.dat"]["status"] == "skipped" and docs["blob.dat"]["error"].startswith("unknown file type (application/octet-stream)")
    assert docs["old summary.txt"]["status"] == "skipped" and docs["old summary.txt"]["error"].startswith("folder excluded: its name contains 'superceed'")
    # a second listing still serves the generic type: the type found from the bytes stays, and nothing is read again
    calls = len(fake.requests)
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    assert admin.get(f"/api/documents/{docs['scan']['id']}").json()["mime"] == "text/plain" and len(fake.requests) == calls
    # the excluded word is a setting: "none" reads the superseded copy at the next sync, no download in between
    admin.put("/api/admin/settings", json={"skip_folder_words": "none"})
    admin.post(f"/api/admin/sources/{src['id']}/sync"); wait_sync()
    assert admin.get(f"/api/documents/{docs['old summary.txt']['id']}").json()["status"] == "done"
    assert sync.excluded_folder_word("Docs/Superseded 2024/x") is None
    admin.put("/api/admin/settings", json={"skip_folder_words": ""})
    assert sync.excluded_folder_word("Docs/Superseded 2024/x") == "supersed"
    assert db.get_document(docs["old.xls"]["id"])["model"]
