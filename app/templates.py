"""Supplier templates: one small set of rules per supplier for reading its documents.

Every supplier lays its invoice out its own way, so the reader gets the supplier, the amount or the job wrong on
some of them. A template says how to recognise one supplier's document (words on the letterhead, an invoice number
prefix, a VAT number, an e-mail domain, an IBAN), where its job reference sits (a labelled box, a "Ref:" line),
which labelled amounts are the net, the VAT and the total, which lines or pages to ignore (terms of sale), when it
is a credit note, its usual cost category, and a few special shapes (a subcontractor's "Subtotal" as the cost, an
"Order confirmation" that is a purchase order, the company's own sales invoice). The rules live in
``templates/suppliers.yaml``, one entry per supplier, reloaded when the file changes; no client data in it, supplier
rules only. The first template whose match rules hold wins; its id is kept on the document (``template``) with where
each value came from (``template_from``), shown in the document panel. A template value overrides the reader; a
hand edit overrides everything.

The job reference a template finds is resolved against the jobs the sheet knows, in order: a job number (C270) →
that job; a site name or code naming exactly one job → that job; a site name naming several → no link, marked
``job_ambiguous`` ("Job?"); nothing → no job (the client's "not yet on a job" bucket when the client is known).
Templates marked ``unit_map`` look the codes on their lines up in the unit → job map (Admin, stored in settings):
one job → the job, several → split by line, none → the map's client, no job.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Callable

import yaml

from . import config, jobs, overheads, settings, textract

log = logging.getLogger(__name__)

PATH = Path(config.ROOT) / "templates" / "suppliers.yaml"
UNIT_MAP_KEY = "unit_jobs"  # settings: JSON {"client": "...", "units": {"CODE": "C261", ...}}

_lock = threading.Lock()
_loaded: tuple[float, list[dict[str, Any]], list[str]] | None = None  # (mtime, templates, errors)


# ------------------------------------------------------------------ loading
def load(path: Path | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """The templates of the rules file (and the errors found in it), re-read when the file changed."""
    global _loaded
    p = path or PATH
    with _lock:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            return [], [f"{p.name}: not found"]
        if path is None and _loaded is not None and _loaded[0] == mtime:
            return _loaded[1], _loaded[2]
        errors: list[str] = []
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception as exc:  # a bad edit: the old rules stay until it is fixed
            errors.append(f"{p.name}: {exc}")
            data = {}
        raw = data.get("templates") if isinstance(data, dict) else data
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for i, t in enumerate(raw or []):
            if not isinstance(t, dict) or not t.get("id"):
                errors.append(f"template {i + 1}: no id")
                continue
            if t["id"] in seen:
                errors.append(f"{t['id']}: listed twice")
                continue
            bad = _check(t)
            if bad:
                errors.append(f"{t['id']}: {bad}")
                continue
            seen.add(t["id"])
            out.append(t)
        if path is None:
            _loaded = (mtime, out, errors)
        return out, errors


def _check(t: dict[str, Any]) -> str | None:
    """A template's regexes must compile; a template must say how to recognise the supplier."""
    m = t.get("match") or {}
    if not isinstance(m, dict) or not any(m.get(k) for k in ("text", "number_prefix", "vat_number", "email_domain", "iban", "supplier", "company_issuer", "file_name")):
        return "no match rule (text, number_prefix, vat_number, email_domain, iban, supplier, file_name or company_issuer)"
    for key in ("number", "date", "credit_job_from_invoice", "job_ref_strip"):
        if t.get(key):
            try:
                re.compile(t[key])
            except re.error as exc:
                return f"{key}: bad regex ({exc})"
    for key in ("job_ref", "ignore_lines", "job_ref_skip", "needs_review_if", "purchase_order_if"):
        for r in t.get(key) or []:
            pat = r.get("regex") if isinstance(r, dict) else r
            if pat:
                try:
                    re.compile(pat)
                except re.error as exc:
                    return f"{key}: bad regex ({exc})"
    if t.get("groups") is not None and not t.get("overhead"):
        return "groups: only an overhead template (overhead: true) has groups"
    return overheads.check_words(t.get("groups"))


def unit_map() -> dict[str, Any]:
    """The unit / order code → job map the admin filled in: {"client": name, "units": {code: job}}; empty at first."""
    try:
        data = json.loads(settings.get(UNIT_MAP_KEY, "") or "{}")
    except ValueError:
        data = {}
    units = {str(k).strip().upper(): str(v).strip() for k, v in (data.get("units") or {}).items() if str(k).strip() and str(v).strip()}
    return {"client": (data.get("client") or "").strip(), "units": units}


def save_unit_map(client: str, units: dict[str, str]) -> None:
    settings.set_many({UNIT_MAP_KEY: json.dumps({"client": client.strip(), "units": {k.strip().upper(): v.strip() for k, v in units.items() if k.strip() and v.strip()}})})


# ------------------------------------------------------------------ matching
def _texts(fields: dict[str, Any], text: str, name: str | None) -> str:
    return "\n".join(str(x) for x in (text, name, fields.get("counterparty"), fields.get("document_number")) if x)


def matches(t: dict[str, Any], fields: dict[str, Any], text: str, name: str | None, is_company: Callable[[str | None], bool] | None = None) -> bool:
    """Whether one template's match rules hold for this document (any one of its rules is enough, except
    ``company_issuer``, which needs the company's own name at the head of the text and an invoice word)."""
    m = t.get("match") or {}
    low = (text or "").lower()
    head = low[:600]
    if m.get("company_issuer"):
        if not is_company:
            return False
        first = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
        return bool(is_company(first) or is_company((name or "").split(" Invoice")[0]) and "invoice" in (name or "").lower())
    for w in m.get("text") or []:
        if str(w).lower() in low:
            return True
    for w in m.get("supplier") or []:
        if str(w).lower() in (fields.get("counterparty") or "").lower() or str(w).lower() in head:
            return True
    if overheads.supplier_group(fields.get("counterparty"), t.get("groups")):  # an overhead group's supplier word in the supplier's name
        return True
    for p in m.get("number_prefix") or []:
        if (fields.get("document_number") or "").upper().startswith(str(p).upper()) or re.search(r"(?<![A-Z0-9])" + re.escape(str(p)) + r"\d", text or "", re.I):
            return True
    for v in m.get("vat_number") or []:
        if re.sub(r"\s", "", str(v)).lower() in re.sub(r"\s", "", low):
            return True
    for d in m.get("email_domain") or []:
        if "@" + str(d).lower() in low:
            return True
    for i in m.get("iban") or []:
        if re.sub(r"\s", "", str(i)).lower() in re.sub(r"\s", "", low):
            return True
    for f in m.get("file_name") or []:
        if re.search(str(f), name or "", re.I):
            return True
    return False


def find(fields: dict[str, Any], text: str, name: str | None, is_company: Callable[[str | None], bool] | None = None) -> dict[str, Any] | None:
    """The first template that matches the document, if any."""
    for t in load()[0]:
        if matches(t, fields, text, name, is_company):
            return t
    return None


# ------------------------------------------------------------------ reading with a template
def _clean(t: dict[str, Any], text: str) -> str:
    """The text without the pages and lines the template says to ignore (terms of sale, a line billed last time)."""
    cut = t.get("ignore_from")
    if cut:
        m = re.search(cut, text, re.I | re.M)
        if m and m.start() > 200:
            text = text[: m.start()]
    drop = [re.compile(p, re.I) for p in (t.get("ignore_lines") or [])]
    if drop:
        text = "\n".join(ln for ln in text.splitlines() if not any(p.search(ln) for p in drop))
    return text


_OTHER_LABEL = re.compile(r"^[A-Za-z][A-Za-z ./']{1,30}:\s*\S")


def _label_value(text: str, label: str) -> str | None:
    """The value of a labelled box: on the label's own line after the label ("Customer Reference: C270 ORDER 4",
    "Ref | C270"), else the next non-empty line when the label stands alone."""
    lines = text.splitlines()
    pat = re.compile(r"^\W*" + re.escape(label).replace("\\ ", r"\s+") + r"\s*(?:no\.?|number|nr)?\s*[:\-|.]*\s*(.*)$", re.I)
    for i, ln in enumerate(lines):
        m = pat.match(ln.strip())
        if not m:
            continue
        val = m.group(1).strip(" |:-")
        if val:
            return val
        for nxt in lines[i + 1 : i + 3]:
            if nxt.strip():
                return None if _OTHER_LABEL.match(nxt.strip()) else nxt.strip(" |:-")  # the next line is another box's label: this box is empty
    return None


_EU_LINE_AMOUNT = re.compile(r"(-?\d{1,3}(?:\.\d{3})+,\d{2})(?!\d)")


def _last_amount(line: str) -> float | None:
    """The amount that ends a line, a European one ("21.790,00") read as such."""
    eu = _EU_LINE_AMOUNT.findall(line)
    if eu:
        return float(eu[-1].replace(".", "").replace(",", "."))
    return textract.line_amount(line)


def _labelled_amount(text: str, labels: list[str]) -> tuple[float | None, str | None]:
    """The last amount on the last line carrying one of the labels (the totals at the foot), or on the line after a
    label standing alone; (amount, "label: amount") or (None, None)."""
    lines = text.splitlines()
    for label in labels:
        pat = re.compile(r"(?<![a-z])" + re.escape(label).replace("\\ ", r"\s+") + r"(?![a-z])", re.I)
        hit: tuple[float, str] | None = None
        for i, ln in enumerate(lines):
            if not pat.search(ln):
                continue
            v = _last_amount(ln)
            if v is None:
                for nxt in lines[i + 1 : i + 3]:
                    if nxt.strip():
                        v = _last_amount(nxt)
                        break
            if v is not None:
                hit = (v, f"{label}: {v:,.2f}")
        if hit:
            return hit
    return None, None


_DATE = re.compile(r"(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})")


def _parse_date(s: str, day_first: bool = True) -> str | None:
    """"01/04/26" → "2026-04-01" (day first, Ireland and the UK), None when it is no date."""
    m = _DATE.search(s or "")
    if not m:
        return None
    a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    d, mo = (a, b) if day_first else (b, a)
    if y < 100:
        y += 2000
    if not (1 <= mo <= 12 and 1 <= d <= 31 and 2000 <= y <= 2100):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def job_candidates(ref: str | None, job_dir: dict[str, dict[str, Any]]) -> tuple[str | None, list[str], str]:
    """Resolve a job reference: (job key, the jobs a site name could mean, how). A job number names its job; a site
    code names its job; a site name naming one job names it; one naming several names none (ambiguous)."""
    if not ref or not job_dir:
        return None, [], "none"
    key = jobs.ref_from(ref)
    if key and key in job_dir:
        return key, [key], "job number"
    by_code = {j["code"]: k for k, j in job_dir.items() if j.get("code")}
    for c in jobs.site_codes(ref):
        if c in by_code:
            return by_code[c], [by_code[c]], "site code"
    words = jobs.site_words(ref)
    hits = [k for k, j in job_dir.items() if (j.get("words") or set()) and ((j["words"] <= words) or (len(words) >= 2 and words <= j["words"]))]
    if len(hits) == 1:
        return hits[0], hits, "site name"
    if not hits:  # a word that is one job's alone
        uniq = jobs.unique_words(job_dir)
        owners = {uniq[w] for w in words if w in uniq}
        if len(owners) == 1:
            k = next(iter(owners))
            return k, [k], "site name"
        hits = sorted(owners)
    return None, hits, "ambiguous" if len(hits) > 1 else "none"


def _unit_parts(text: str, umap: dict[str, Any], job_dir: dict[str, dict[str, Any]], net: float | None) -> list[dict[str, Any]]:
    """The lines whose unit / order code the map knows, summed per job: [{"site", "amount", "job"}], the remainder as
    "other lines"; [] when fewer than two jobs are named or the parts do not fit the net."""
    units = umap.get("units") or {}
    if not units or not job_dir or not net:
        return []
    sums: dict[str, float] = {}
    order: list[str] = []
    for ln in text.splitlines():
        up = ln.upper()
        code = next((c for c in sorted(units, key=len, reverse=True) if re.search(r"(?<![A-Z0-9])" + re.escape(c) + r"(?![A-Z0-9])", up)), None)
        if not code:
            continue
        key = jobs.ref_from(units[code]) or units[code]
        if key not in job_dir:
            continue
        v = _last_amount(ln)
        if v is None or abs(v) < 1:
            continue
        if key not in sums:
            sums[key] = 0.0
            order.append(key)
        sums[key] += v
    if len(order) < 2:
        return []
    named = round(sum(sums.values()), 2)
    if not 0.5 * float(net) <= named <= float(net) + 1:
        return []
    out = [{"site": job_dir[k]["name"], "amount": round(sums[k], 2), "job": k} for k in order]
    rest = round(float(net) - named, 2)
    if rest > 1:
        out.append({"site": "other lines", "amount": rest})
    return out


def _unit_jobs(text: str, umap: dict[str, Any], job_dir: dict[str, dict[str, Any]]) -> list[str]:
    """The jobs the unit / order codes in the text name, in order of appearance (one entry per job)."""
    units = umap.get("units") or {}
    out: list[str] = []
    up = text.upper()
    for code in sorted(units, key=len, reverse=True):
        if re.search(r"(?<![A-Z0-9])" + re.escape(code) + r"(?![A-Z0-9])", up):
            key = jobs.ref_from(units[code]) or units[code]
            if key in job_dir and key not in out:
                out.append(key)
    return out


def apply(fields: dict[str, Any], text: str, name: str | None, job_dir: dict[str, dict[str, Any]] | None = None,
          t: dict[str, Any] | None = None, invoice_job: Callable[[str, str], str | None] | None = None,
          is_company: Callable[[str | None], bool] | None = None, derive: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> dict[str, Any]:
    """The fields read again with the supplier's template (the first that matches, or ``t``): supplier, number,
    date, net / VAT / total, sign, category, job reference and where each came from (``template_from``). The reader's
    values stand where the template has no rule or finds nothing. ``invoice_job(supplier, number)`` gives the job
    of another invoice (a credit memo takes the job of the invoice it credits). Fields after ``derive`` when given."""
    t = t or find(fields, text or "", name, is_company)
    if t is None:
        return fields
    job_dir = job_dir or {}
    out = dict(fields)
    out.pop("template_from", None)
    src: dict[str, str] = {}
    flags = [f for f in (fields.get("flags") or []) if f not in ("template", "job_ambiguous", "needs_review")]
    body = _clean(t, text or "")

    if t.get("supplier"):
        out["counterparty"] = t["supplier"]
        out["counterparty_role"] = "supplier"
        src["supplier"] = "template"
    if t.get("number"):
        m = re.search(t["number"], body)
        if m:
            out["document_number"] = (m.group(1) if m.groups() else m.group(0)).strip()
            src["document_number"] = "number pattern"
    if t.get("date"):
        m = re.search(t["date"], body)
        if m:
            d = _parse_date(m.group(1) if m.groups() else m.group(0), day_first=bool(t.get("date_day_first", True)))
            if d:
                out["issue_date"] = d
                src["issue_date"] = "date pattern"

    # the type: a credit note, a purchase order, the company's own invoice, a document to look at
    credit = t.get("credit") or {}
    is_credit = any((out.get("document_number") or "").upper().startswith(str(p).upper()) for p in credit.get("number_prefix") or []) \
        or any(re.search(str(p), body, re.I) for p in credit.get("text") or []) \
        or bool(credit.get("number_regex") and re.search(credit["number_regex"], out.get("document_number") or ""))
    if is_credit:
        out["doc_type"] = "credit_note"
        out["direction"] = "money_out" if fields.get("direction") != "money_in" else fields["direction"]
        src["type"] = "credit note (" + (credit.get("why") or "number / wording") + ")"
    elif any(re.search(str(p), body, re.I) for p in t.get("purchase_order_if") or []):
        out["doc_type"] = "purchase_order"
        out["direction"] = "money_out"
        src["type"] = "purchase order (order confirmation)"
    elif t.get("own_invoice"):
        out["doc_type"] = "sales_invoice"
        out["direction"] = "money_in"
        out["counterparty_role"] = "customer"
        src["type"] = "the company's own sales invoice: revenue, never a cost"
    elif out.get("doc_type") not in ("supplier_invoice", "receipt") and not t.get("keep_type"):
        out["doc_type"] = "supplier_invoice"
        out["direction"] = "money_out"
        src["type"] = "supplier invoice (template)"

    # the figures
    am = t.get("amounts") or {}
    net, net_src = _labelled_amount(body, am.get("net") or []) if am.get("net") else (None, None)
    vat, vat_src = _labelled_amount(body, am.get("vat") or []) if am.get("vat") else (None, None)
    total, total_src = _labelled_amount(body, am.get("total") or []) if am.get("total") else (None, None)
    if am.get("vat_zero"):
        vat, vat_src = 0.0, "no VAT (" + (am.get("why") or "reverse charge") + ")"
        if "reverse_charge" not in flags and am.get("reverse_charge", True):
            flags.append("reverse_charge")
    if am.get("cost_is") == "net" and net is not None:
        total, total_src = net, f"the net is the cost ({am.get('why') or 'the total is after a deduction'})"
        vat, vat_src = 0.0, "no VAT"
    if net is not None and total is None and vat is not None:
        total, total_src = round(net + vat, 2), "net + VAT"
    if total is not None and net is None and vat is not None:
        net, net_src = round(total - vat, 2), "total − VAT"
    if net is not None and total is None and (vat == 0.0 or am.get("vat_zero")):
        total, total_src = net, "the net (no VAT)"
    if total is not None and net is None and (vat == 0.0 or am.get("vat_zero")):
        net, net_src = total, "the total (no VAT)"
    if net is not None and total is not None and abs(net) <= abs(total) + 0.01 and net * total >= 0:
        out["subtotal"], out["total"] = abs(net), abs(total)
        out["vat_amount"] = abs(vat) if vat is not None else round(abs(total) - abs(net), 2)
        src["net"], src["total"] = net_src or "template", total_src or "template"
        if vat_src:
            src["vat"] = vat_src
        flags = [f for f in flags if f not in ("needs_review", "total_not_in_text", "total_guessed", "figure_huge", "net_missing", "vat_unknown", "figures_fixed")]
    elif am and any(am.get(k) for k in ("net", "total")):
        src["figures"] = "the labelled amounts were not found: the reader's figures stand"

    # the category
    if t.get("overhead"):
        read_cat = fields.get("reader_category") or (fields.get("category") if fields.get("category") != "overhead" else None)  # the category before it was an overhead
        out["category"] = "overhead"
        src["category"] = "overhead supplier"
        out["overhead_group"], src["overhead_group"] = overheads.group_for(out.get("counterparty"), read_cat, t.get("groups"), name, fields.get("summary"))
    elif t.get("category"):
        unless = [w for w in (t.get("category_unless") or [])]
        if unless and any(re.search(r"\b" + re.escape(str(w)) + r"\w*", body, re.I) for w in unless):
            src["category"] = f"the reader's ({' / '.join(unless)} in the lines)"
        else:
            out["category"] = t["category"]
            src["category"] = "template"

    # the job
    umap = unit_map() if t.get("unit_map") else {"client": "", "units": {}}
    ref: str | None = None
    ref_where: str | None = None
    for rule in t.get("job_ref") or []:
        if isinstance(rule, dict) and rule.get("label"):
            val = _label_value(body, rule["label"])
            where = rule["label"]
        elif isinstance(rule, dict) and rule.get("regex"):
            m = re.search(rule["regex"], body, re.I | re.M)
            val, where = ((m.group(1) if m.groups() else m.group(0)).strip() if m else None), rule.get("name") or "pattern"
        else:
            continue
        if val and t.get("job_ref_strip"):
            val = re.sub(t["job_ref_strip"], "", val).strip() or None
        if val and any(re.search(str(p), val, re.I) for p in t.get("job_ref_skip") or []):
            src.setdefault("job", f"{where}: {val} (not a job)")
            val = None
        if val:
            ref, ref_where = val, where
            break
    if is_credit and t.get("credit_job_from_invoice") and invoice_job:
        m = re.search(t["credit_job_from_invoice"], body, re.I)
        if m:
            inv = m.group(1) if m.groups() else m.group(0)
            of = invoice_job(out.get("counterparty") or "", inv)
            if of:
                ref, ref_where = of, f"the invoice it credits ({inv})"
    key, hits, how = job_candidates(ref, job_dir)
    parts: list[dict[str, Any]] = []
    unit_jobs: list[str] = []
    if t.get("unit_map") and umap.get("units"):
        parts = _unit_parts(body, umap, job_dir, out.get("subtotal") if out.get("subtotal") is not None else fields.get("net_amount"))
        unit_jobs = _unit_jobs(body, umap, job_dir)
        if len(parts) > 1:
            out["site_split"] = parts
            src["job"] = "unit codes on the lines, split by job: " + "; ".join(f"{p['site']} {p['amount']:,.2f}" for p in parts)
            key, how = (unit_jobs[0] if unit_jobs else key), "unit map"
        elif len(unit_jobs) == 1 and key is None:
            key, how = unit_jobs[0], "unit map"
            ref_where = "unit code"
    unit_bills = bool(t.get("unit_map") and t.get("client_from_map") and umap.get("client"))  # a client's unit bills: the map's client, whatever the lines say
    if t.get("job_ref") or unit_bills or parts or unit_jobs or (is_credit and t.get("credit_job_from_invoice")):
        if key:
            out["project"] = job_dir[key]["name"]
            src.setdefault("job", f"{ref_where}: {ref}" if ref else f"{how}")
        elif how == "ambiguous":
            out["project"] = ref
            flags.append("job_ambiguous")
            src["job"] = f"{ref_where}: {ref} names {len(hits)} jobs ({', '.join(job_dir[h]['name'] for h in hits[:3])}): not linked"
        elif ref:
            out["project"] = ref  # kept as read: the linking may know the site by another name later
            src["job"] = f"{ref_where}: {ref} (no job of that name on the sheet)"
        else:
            out["project"] = None
            src.setdefault("job", "no job reference found: not yet on a job")
        if unit_bills and not key:
            out["project"] = None
            out["client"] = umap["client"]
            src["client"] = "unit map (the client whose unit bills these are)"
            src["job"] = src.get("job") if ref else "no unit code the map knows: not yet on a job"
    if any(re.search(str(p), body, re.I) for p in t.get("needs_review_if") or []):
        flags.append("needs_review")
        src["review"] = "wording the template says to look at"
    out["flags"] = flags + ["template"]
    out["template"] = t["id"]
    out["template_from"] = src
    if derive:
        kept = {k: out.get(k) for k in ("template", "template_from", "site_split", "client", "raw")}
        out = derive(out)
        out.update({k: v for k, v in kept.items() if v is not None})
    return out
