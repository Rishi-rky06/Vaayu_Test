"""Pull new leads from IndiaMART's CRM Lead Pull API every few minutes, per tenant.

API: https://mapi.indiamart.com/wservce/crm/crmListing/v2/?glusr_crm_key=KEY&start_time=..&end_time=..
Times are in IST, format DD-Mon-YYYYHH:MM:SS. IndiaMART limits pulls to once per 5 minutes per key
and a 7-day window per request.
"""
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.orm import Session

from app import crm
from app.db import Scoped
from app.jobs import enqueue
from app.models import Lead, Tenant, utcnow
from app.phone import normalize_phone
from app.security import decrypt

log = logging.getLogger("indiamart")
URL = "https://mapi.indiamart.com/wservce/crm/crmListing/v2/"
IST = ZoneInfo("Asia/Kolkata")


def _fmt(dt: datetime) -> str:
    return dt.astimezone(IST).strftime("%d-%b-%Y%H:%M:%S")


def fetch(key: str, start: datetime, end: datetime) -> list[dict]:
    with httpx.Client(timeout=30) as c:
        r = c.get(URL, params={"glusr_crm_key": key, "start_time": _fmt(start), "end_time": _fmt(end)})
    r.raise_for_status()
    data = r.json()
    code = int(data.get("CODE", 0) or 0)
    if code == 204:  # no new leads
        return []
    if code != 200:
        raise RuntimeError(f"IndiaMART error {code}: {data.get('MESSAGE')}")
    return data.get("RESPONSE") or []


def ingest(s: Session, tenant: Tenant, rows: list[dict]) -> int:
    sc = Scoped(s, tenant.id)
    created = 0
    for r in rows:
        qid = str(r.get("UNIQUE_QUERY_ID") or "")
        if qid and sc.first(Lead, Lead.external_id == f"im:{qid}"):
            continue
        phone = normalize_phone(r.get("SENDER_MOBILE") or r.get("SENDER_MOBILE_ALT"))
        if not phone:
            continue
        treat_opt_in = bool(tenant.setting("indiamart_opt_in", False))
        contact, _ = crm.get_or_create_contact(
            s, tenant.id, phone, name=r.get("SENDER_NAME"), source="indiamart",
            email=r.get("SENDER_EMAIL") or None, city=r.get("SENDER_CITY") or None,
            pincode=r.get("SENDER_PINCODE") or None)
        if treat_opt_in and not contact.opted_in:
            contact.opted_in, contact.opted_in_at, contact.opt_in_source = True, utcnow(), "indiamart_enquiry"
        lead = sc.add(Lead(contact_id=contact.id, stage="new", source="indiamart", external_id=f"im:{qid}",
                           answers={"enquiry": r.get("QUERY_MESSAGE"), "product": r.get("QUERY_PRODUCT_NAME")}))
        crm.log_event(s, tenant.id, lead.id, "lead_created", {"source": "indiamart", "query_id": qid})
        if tenant.setting("welcome_template"):
            enqueue(s, "send_welcome", {"lead_id": lead.id}, tenant_id=tenant.id)
        enqueue(s, "rescore", {"lead_id": lead.id}, tenant_id=tenant.id, dedupe_key=f"rescore:{lead.id}")
        created += 1
    return created


def poll_tenant(s: Session, tenant: Tenant) -> int:
    key = decrypt(tenant.setting("indiamart_key_enc"))
    if not key:
        return 0
    end = utcnow()
    last = tenant.setting("indiamart_last_pull")
    start = datetime.fromisoformat(last) if last else end - timedelta(days=1)
    start = max(start, end - timedelta(days=7))
    rows = fetch(key, start, end)
    n = ingest(s, tenant, rows)
    tenant.set_setting("indiamart_last_pull", end.isoformat())
    log.info("tenant %s: %d IndiaMART rows, %d new leads", tenant.id, len(rows), n)
    return n


def poll_all(s: Session) -> None:
    for t in s.query(Tenant).all():
        if t.setting("indiamart_key_enc"):
            try:
                poll_tenant(s, t)
                s.commit()
            except Exception as e:  # noqa: BLE001 - one tenant must not block others
                s.rollback()
                log.error("IndiaMART poll failed for tenant %s: %s", t.id, e)

