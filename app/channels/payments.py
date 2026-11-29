"""Razorpay payment links and the payment webhook."""
import logging
from datetime import timedelta

import httpx
from sqlalchemy.orm import Session

from app import crm
from app.config import settings
from app.models import Contact, Lead, Payment, Tenant, utcnow

log = logging.getLogger("payments")
API = "https://api.razorpay.com/v1"


class PaymentError(RuntimeError):
    pass


def razorpay_enabled() -> bool:
    return bool(settings.razorpay_key_id and settings.razorpay_key_secret)


def create_link(payment: Payment, contact: Contact, tenant: Tenant, expire_days: int = 7) -> None:
    """Create a Razorpay payment link for an existing Payment row and fill link_id / link_url."""
    if not razorpay_enabled():
        raise PaymentError("Razorpay is not configured")
    expire_by = int((utcnow() + timedelta(days=expire_days)).timestamp())
    body = {
        "amount": int(round(float(payment.amount) * 100)),  # paise
        "currency": "INR",
        "accept_partial": False,
        "description": (payment.purpose or f"Payment to {tenant.name}")[:2048],
        "reference_id": f"t{tenant.id}-p{payment.id}",
        "expire_by": expire_by,
        "customer": {"name": contact.name or "", "contact": contact.phone, **({"email": contact.email} if contact.email else {})},
        "notify": {"sms": False, "email": False},
        "reminder_enable": True,
        "notes": {"tenant_id": str(tenant.id), "payment_id": str(payment.id), "lead_id": str(payment.lead_id)},
    }
    with httpx.Client(timeout=30, auth=(settings.razorpay_key_id, settings.razorpay_key_secret)) as c:
        r = c.post(f"{API}/payment_links", json=body)
    if r.status_code >= 400:
        raise PaymentError(f"Razorpay HTTP {r.status_code}: {r.text[:500]}")
    data = r.json()
    payment.link_id = data["id"]
    payment.link_url = data["short_url"]
    payment.status = "created"
    payment.due_at = payment.due_at or utcnow() + timedelta(days=expire_days)


def handle_webhook(s: Session, event: dict) -> None:
    kind = event.get("event")
    entity = event.get("payload", {}).get("payment_link", {}).get("entity", {})
    link_id = entity.get("id")
    if not link_id:
        return
    p = s.query(Payment).filter(Payment.link_id == link_id).first()
    if p is None:
        log.warning("webhook for unknown payment link %s", link_id)
        return
    if kind == "payment_link.paid" and p.status != "paid":
        p.status = "paid"
        p.paid_at = utcnow()
        lead = s.get(Lead, p.lead_id)
        crm.log_event(s, p.tenant_id, p.lead_id, "payment_paid", {"amount": float(p.amount), "payment_id": p.id})
        if lead and lead.stage not in ("won",):
            crm.set_stage(s, lead, "won", "payment received")
    elif kind in ("payment_link.expired", "payment_link.cancelled"):
        p.status = "expired" if kind.endswith("expired") else "cancelled"
        crm.log_event(s, p.tenant_id, p.lead_id, "payment_" + p.status, {"payment_id": p.id})
