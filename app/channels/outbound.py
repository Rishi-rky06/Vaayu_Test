"""Outbound integrations: stage-change webhooks for a client's CRM/ERP/DMS, CSV and Google Sheets export."""
import csv
import io
import json
import logging
import time

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.db import Scoped
from app.models import Dealer, Lead, Tenant
from app.security import hmac_sha256_hex

log = logging.getLogger("outbound")

EXPORT_COLUMNS = ["lead_id", "name", "phone", "email", "city", "pincode", "stage", "score", "source", "dealer",
                  "answers", "created_at", "last_activity_at"]


def lead_dict(lead: Lead, dealer_names: dict[int, str]) -> dict:
    c = lead.contact
    return {
        "lead_id": lead.id, "name": c.name, "phone": c.phone, "email": c.email, "city": c.city,
        "pincode": c.pincode, "stage": lead.stage, "score": lead.score, "source": lead.source,
        "dealer": dealer_names.get(lead.dealer_id or 0, ""), "answers": json.dumps(lead.answers or {}, ensure_ascii=False),
        "created_at": lead.created_at.isoformat() if lead.created_at else "",
        "last_activity_at": lead.last_activity_at.isoformat() if lead.last_activity_at else "",
    }


def send_stage_webhook(s: Session, tenant: Tenant, lead: Lead, old: str, new: str) -> None:
    url = tenant.setting("outbound_webhook_url")
    if not url:
        return
    dealers = {d.id: d.name for d in Scoped(s, tenant.id).all(Dealer)}
    body = json.dumps({"event": "lead.stage_changed", "from": old, "to": new, "ts": int(time.time()),
                       "lead": lead_dict(lead, dealers)}).encode()
    secret = tenant.setting("outbound_webhook_secret") or settings.secret_key
    with httpx.Client(timeout=15) as c:
        r = c.post(url, content=body, headers={"Content-Type": "application/json",
                                               "X-Kavya-Signature": hmac_sha256_hex(secret, body)})
    r.raise_for_status()


def leads_csv(s: Session, tenant_id: int, leads: list[Lead]) -> str:
    dealers = {d.id: d.name for d in Scoped(s, tenant_id).all(Dealer)}
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=EXPORT_COLUMNS)
    w.writeheader()
    for l in leads:
        w.writerow(lead_dict(l, dealers))
    return buf.getvalue()


def export_to_google_sheet(s: Session, tenant: Tenant, spreadsheet_id: str, sheet_name: str = "Leads") -> int:
    """Overwrite a sheet with all leads. Share the sheet with the service account's email first."""
    if not settings.google_service_account_file:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_FILE is not set")
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_file(
        settings.google_service_account_file, scopes=["https://www.googleapis.com/auth/spreadsheets"])
    creds.refresh(Request())
    leads = Scoped(s, tenant.id).all(Lead, order_by=Lead.id)
    dealers = {d.id: d.name for d in Scoped(s, tenant.id).all(Dealer)}
    values = [EXPORT_COLUMNS] + [[str(v if v is not None else "") for v in lead_dict(l, dealers).values()] for l in leads]
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values"
    h = {"Authorization": f"Bearer {creds.token}"}
    with httpx.Client(timeout=60) as c:
        c.post(f"{base}/{sheet_name}:clear", headers=h).raise_for_status()
        c.put(f"{base}/{sheet_name}!A1", params={"valueInputOption": "RAW"}, headers=h,
              json={"values": values}).raise_for_status()
    return len(leads)
