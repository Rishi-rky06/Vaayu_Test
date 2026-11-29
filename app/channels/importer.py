"""Excel / CSV / Google Sheets upload. Phone numbers normalised and de-duplicated."""
import csv
import io
import re
from dataclasses import dataclass, field

import httpx
from sqlalchemy.orm import Session

from app import crm
from app.jobs import enqueue
from app.models import utcnow
from app.phone import normalize_phone

COLUMN_ALIASES = {
    "phone": ["phone", "mobile", "mobile number", "phone number", "whatsapp", "whatsapp number", "contact",
              "contact number", "number", "cell", "mobile no", "phone no"],
    "name": ["name", "full name", "customer name", "contact name", "first name", "lead name"],
    "city": ["city", "town", "location", "district"],
    "pincode": ["pincode", "pin code", "pin", "zip", "postal code"],
    "email": ["email", "email address", "e-mail", "mail"],
    "source": ["source", "lead source", "channel"],
}


@dataclass
class ImportResult:
    rows: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def _map_headers(headers: list[str]) -> dict[str, int]:
    norm = [re.sub(r"[^a-z ]", "", (h or "").strip().lower()) for h in headers]
    out: dict[str, int] = {}
    for key, aliases in COLUMN_ALIASES.items():
        for i, h in enumerate(norm):
            if h in aliases and key not in out:
                out[key] = i
    return out


def read_rows(filename: str, data: bytes) -> list[list]:
    if filename.lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.worksheets[0]
        return [list(r) for r in ws.iter_rows(values_only=True)]
    text = data.decode("utf-8-sig", errors="ignore")
    return list(csv.reader(io.StringIO(text)))


def fetch_google_sheet(url: str) -> bytes:
    """Works for sheets shared as 'anyone with the link can view'."""
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", url)
    if not m:
        raise ValueError("Not a Google Sheets URL")
    gid = re.search(r"[#&?]gid=(\d+)", url)
    export = f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=csv"
    if gid:
        export += f"&gid={gid.group(1)}"
    with httpx.Client(timeout=30, follow_redirects=True) as c:
        r = c.get(export)
    r.raise_for_status()
    return r.content


def import_rows(s: Session, tenant_id: int, rows: list[list], *, default_source: str = "excel_upload",
                opted_in: bool = False, opt_in_source: str | None = None) -> ImportResult:
    res = ImportResult()
    if not rows:
        res.errors.append("File is empty")
        return res
    cols = _map_headers([str(h) if h is not None else "" for h in rows[0]])
    if "phone" not in cols:
        res.errors.append("No phone column found. Use a header like 'Phone' or 'Mobile'.")
        return res
    seen: set[str] = set()

    def cell(row, key):
        i = cols.get(key)
        if i is None or i >= len(row) or row[i] is None:
            return None
        v = str(row[i]).strip()
        if key == "pincode" and v.endswith(".0"):
            v = v[:-2]
        return v or None

    for n, row in enumerate(rows[1:], start=2):
        if not row or all(c in (None, "") for c in row):
            continue
        res.rows += 1
        raw_phone = row[cols["phone"]] if cols["phone"] < len(row) else None
        phone = normalize_phone(raw_phone)
        if not phone:
            res.skipped += 1
            if len(res.errors) < 20:
                res.errors.append(f"Row {n}: invalid phone {raw_phone!r}")
            continue
        if phone in seen:
            res.skipped += 1
            continue
        seen.add(phone)
        source = cell(row, "source") or default_source
        contact, created = crm.get_or_create_contact(
            s, tenant_id, phone, name=cell(row, "name"), source=source,
            city=cell(row, "city"), pincode=cell(row, "pincode"), email=cell(row, "email"))
        if opted_in and not contact.opted_in and not (contact.opt_in_source or "").startswith("opted_out"):
            contact.opted_in, contact.opted_in_at = True, utcnow()
            contact.opt_in_source = opt_in_source or source
        lead, lead_created = crm.get_or_create_lead(s, tenant_id, contact, source=source)
        enqueue(s, "rescore", {"lead_id": lead.id}, tenant_id=tenant_id, dedupe_key=f"rescore:{lead.id}")
        if created:
            res.created += 1
        else:
            res.updated += 1
    return res
