"""A one-page PDF job report, written by hand (no PDF library): the four figures, the two progress bars, where the
money went, the top ten suppliers and the latest invoices, in the client view's plain words. Text is Helvetica in
WinAnsi (the euro sign included); anything outside that encoding becomes "?"."""
from __future__ import annotations

from datetime import date
from typing import Any

W, H = 595.0, 842.0  # A4 points
INK, SOFT, LINE = (0.086, 0.125, 0.173), (0.29, 0.333, 0.388), (0.886, 0.898, 0.918)
TONE = {"green": (0.118, 0.557, 0.353), "amber": (0.851, 0.545, 0.0), "red": (0.761, 0.255, 0.176), "none": (0.6, 0.63, 0.67),
        "incomplete": (0.357, 0.553, 0.839), "check": (0.42, 0.357, 0.824), "not_started": (0.6, 0.63, 0.67)}
BAR_BG, BLUE, GREY = (0.93, 0.937, 0.949), (0.122, 0.373, 0.749), (0.353, 0.42, 0.502)


def _eur(v: float | None) -> str:
    return "—" if v is None else f"€{float(v):,.0f}"


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{round(float(v))}%"


def _day(s: str | None) -> str:
    if not s:
        return "—"
    try:
        return date.fromisoformat(s[:10]).strftime("%d %b %Y")
    except ValueError:
        return s[:10]


class _Page:
    def __init__(self) -> None:
        self.ops: list[str] = []

    @staticmethod
    def _esc(s: str) -> str:
        raw = s.encode("cp1252", "replace").decode("cp1252")
        return raw.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    def text(self, x: float, y: float, s: str, size: float = 10, bold: bool = False, color: tuple[float, float, float] = INK, right: float | None = None) -> None:
        if right is not None:  # right-aligned at ``right`` (Helvetica widths are not embedded: an average 0.5 em per character is close enough for figures)
            x = right - 0.52 * size * len(s)
        r, g, b = color
        self.ops.append(f"BT /{'F2' if bold else 'F1'} {size:g} Tf {r:.3f} {g:.3f} {b:.3f} rg {x:.1f} {y:.1f} Td ({self._esc(s)}) Tj ET")

    def rect(self, x: float, y: float, w: float, h: float, color: tuple[float, float, float], radius: float = 0) -> None:
        r, g, b = color
        self.ops.append(f"{r:.3f} {g:.3f} {b:.3f} rg {x:.1f} {y:.1f} {max(w, 0):.1f} {h:.1f} re f")

    def line(self, x1: float, y1: float, x2: float, y2: float, color: tuple[float, float, float] = LINE) -> None:
        r, g, b = color
        self.ops.append(f"{r:.3f} {g:.3f} {b:.3f} RG 0.6 w {x1:.1f} {y1:.1f} m {x2:.1f} {y2:.1f} l S")

    def bar(self, x: float, y: float, w: float, pct: float | None, color: tuple[float, float, float], h: float = 8) -> None:
        self.rect(x, y, w, h, BAR_BG)
        if pct:
            self.rect(x, y, w * min(float(pct), 100) / 100, h, color)


def _build(pages: list[_Page]) -> bytes:
    objs: list[bytes] = []

    def add(body: str | bytes) -> int:
        objs.append(body.encode("cp1252", "replace") if isinstance(body, str) else body)
        return len(objs)

    font1 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    font2 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    pages_id = len(objs) + 1 + 2 * len(pages)  # the Pages object comes after the pages and their streams
    page_ids = []
    for p in pages:
        stream = "\n".join(p.ops).encode("cp1252", "replace")
        sid = add(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
        pid = add(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {W:g} {H:g}] /Contents {sid} 0 R /Resources << /Font << /F1 {font1} 0 R /F2 {font2} 0 R >> >> >>")
        page_ids.append(pid)
    assert add(f"<< /Type /Pages /Kids [{' '.join(f'{i} 0 R' for i in page_ids)}] /Count {len(page_ids)} >>") == pages_id
    catalog = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>")
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for o in offsets:
        out += f"{o:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def job_report(j: dict[str, Any], company: str | None = None, today: date | None = None) -> bytes:
    """The one-page report for ``home.job_page``'s answer."""
    p = _Page()
    today = today or date.today()
    m = 44.0
    y = H - 56
    p.text(m, y, j["name"], 20, True)
    p.text(m, y - 18, " · ".join(x for x in (j.get("client"), j.get("code")) if x), 10.5, color=SOFT)
    live = j.get("live", True)
    tone = TONE.get(j.get("status") or "none", TONE["none"]) if live else TONE["amber" if j.get("shown_as") == "Finished?" else "none"]
    label = j.get("shown_as") or j.get("label") or ""  # the pill as Home, the client page and the job page show it
    p.rect(W - m - 0.52 * 9 * len(label) - 16, y - 6, 0.52 * 9 * len(label) + 16, 18, tone)
    p.text(W - m - 0.52 * 9 * len(label) - 8, y - 1, label, 9, True, (1, 1, 1))
    p.text(W - m, y - 18, f"{company + ' · ' if company else ''}{today.strftime('%d %b %Y')}", 9, color=SOFT, right=W - m)
    y -= 48
    # the four figures
    cols = [("Contract value", _eur(j.get("contract"))), ("Cost so far", _eur(j.get("cost"))), ("Billed to client", _eur(j.get("billed"))), ("Forecast margin", _pct(j.get("margin"))) if j.get("margin") is not None or j.get("quoted_margin") is None or j.get("status") == "red" else ("Quoted margin", _pct(j.get("quoted_margin")))]
    cw = (W - 2 * m - 3 * 10) / 4
    for i, (lab, val) in enumerate(cols):
        x = m + i * (cw + 10)
        p.rect(x, y - 44, cw, 52, (0.97, 0.91, 0.90) if i == 3 and j.get("status") == "red" else (0.96, 0.965, 0.975))
        p.text(x + 10, y - 6, lab, 8.5, color=SOFT)
        p.text(x + 10, y - 32, val, 15, True, TONE["red"] if i == 3 and j.get("status") == "red" else INK)
    y -= 72
    # spend against progress
    p.text(m, y, "Spend against progress", 12, True)
    y -= 20
    bw = W - 2 * m
    p.text(m, y, "Budget spent", 9.5, color=SOFT); p.text(W - m, y, _pct(j.get("spent_pct")), 9.5, True, right=W - m)
    p.bar(m, y - 14, bw, j.get("spent_pct"), tone if j.get("status") != "none" else GREY); y -= 32
    p.text(m, y, "Work done (billed to the client)", 9.5, color=SOFT); p.text(W - m, y, _pct(j.get("done_pct")), 9.5, True, right=W - m)
    p.bar(m, y - 14, bw, j.get("done_pct"), GREY); y -= 30
    sentence = j.get("sentence") or ""
    while sentence:  # wrap at about 105 characters
        cut = sentence if len(sentence) <= 105 else sentence[:105].rsplit(" ", 1)[0]
        p.text(m, y, cut, 9.5, color=SOFT); y -= 13
        sentence = sentence[len(cut):].strip()
    y -= 10
    # where the money went and the suppliers, side by side
    top = y
    p.text(m, y, "Where the money went", 12, True); y -= 20
    half = (W - 2 * m - 24) / 2
    biggest = max((w["amount"] or 0 for w in j.get("where") or []), default=0) or 1
    for w in j.get("where") or []:
        p.text(m, y, w["label"], 9.5); p.text(m + half, y, _eur(w["amount"]), 9.5, True, right=m + half)
        p.bar(m, y - 12, half, (w["amount"] or 0) / biggest * 100, BLUE, 6); y -= 28
    y2 = top
    x2 = m + half + 24
    p.text(x2, y2, "Top suppliers", 12, True); y2 -= 20
    for s in (j.get("suppliers") or [])[:10]:
        p.text(x2, y2, s["supplier"][:34], 9.5); p.text(W - m, y2, _eur(s["amount"]), 9.5, True, right=W - m)
        p.line(x2, y2 - 5, W - m, y2 - 5); y2 -= 15
    y = min(y, y2) - 12
    # the invoices
    p.text(m, y, f"Invoices ({j.get('invoice_count', 0)})", 12, True); y -= 18
    xs = (m, m + 70, m + 230, W - m)
    for lab, x in zip(("Date", "Supplier", "What for"), xs):
        p.text(x, y, lab.upper(), 7.5, True, SOFT)
    p.text(W - m, y, "AMOUNT", 7.5, True, SOFT, right=W - m)
    p.line(m, y - 5, W - m, y - 5); y -= 18
    shown = 0
    for inv in j.get("invoices") or []:
        if y < 60:
            break
        p.text(xs[0], y, _day(inv.get("date")), 8.5, color=SOFT)
        p.text(xs[1], y, (inv.get("supplier") or "")[:30], 8.5)
        p.text(xs[2], y, (inv.get("what") or "")[:52], 8.5, color=SOFT)
        p.text(W - m, y, _eur(inv.get("amount")), 8.5, True, right=W - m)
        p.line(m, y - 5, W - m, y - 5, (0.93, 0.937, 0.949)); y -= 14
        shown += 1
    left = (j.get("invoice_count") or 0) - shown
    if left > 0:
        p.text(m, max(y, 44), f"and {left} more in the app", 8.5, color=SOFT)
    return _build([p])
