"""Segments and broadcast sending (throttled, opted-in contacts only)."""
import logging

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app import crm
from app.channels import whatsapp as wa
from app.config import settings
from app.db import Scoped
from app.models import Broadcast, BroadcastRecipient, Contact, Lead, Tenant, utcnow

log = logging.getLogger("broadcasts")


def segment_contacts(s: Session, tenant_id: int, seg: dict, limit: int | None = None) -> list[Contact]:
    """seg: {stages: [...], sources: [...], cities: [...], min_score, max_score, dealer_id}"""
    sc = Scoped(s, tenant_id)
    where = [Contact.opted_in.is_(True)]
    if seg.get("cities"):
        where.append(Contact.city.in_(seg["cities"]))
    lead_filters = []
    if seg.get("stages"):
        lead_filters.append(Lead.stage.in_(seg["stages"]))
    if seg.get("sources"):
        lead_filters.append(Lead.source.in_(seg["sources"]))
    if seg.get("min_score") not in (None, ""):
        lead_filters.append(Lead.score >= int(seg["min_score"]))
    if seg.get("max_score") not in (None, ""):
        lead_filters.append(Lead.score <= int(seg["max_score"]))
    if seg.get("dealer_id"):
        lead_filters.append(Lead.dealer_id == int(seg["dealer_id"]))
    if lead_filters:
        where.append(exists(select(Lead.id).where(Lead.contact_id == Contact.id, Lead.tenant_id == tenant_id,
                                                  *lead_filters)))
    return sc.all(Contact, *where, order_by=Contact.id, limit=limit)


def render_params(params: list[str], contact: Contact) -> list[str]:
    vals = {"name": contact.name or "there", "city": contact.city or "", "phone": contact.phone}
    out = []
    for p in params or []:
        try:
            out.append(str(p).format(**vals) or "-")
        except (KeyError, IndexError, ValueError):
            out.append(str(p))
    return out


def start(s: Session, b: Broadcast) -> int:
    contacts = segment_contacts(s, b.tenant_id, b.segment or {})
    sc = Scoped(s, b.tenant_id)
    existing = {r.contact_id for r in sc.all(BroadcastRecipient, BroadcastRecipient.broadcast_id == b.id)}
    n = 0
    for c in contacts:
        if c.id not in existing:
            sc.add(BroadcastRecipient(broadcast_id=b.id, contact_id=c.id, status="pending"))
            n += 1
    b.status = "sending"
    return n


def send_batch(s: Session, b: Broadcast) -> int:
    """Send one batch. Returns the number still pending."""
    tenant = s.get(Tenant, b.tenant_id)
    sc = Scoped(s, b.tenant_id)
    batch = sc.all(BroadcastRecipient, BroadcastRecipient.broadcast_id == b.id, BroadcastRecipient.status == "pending",
                   order_by=BroadcastRecipient.id, limit=settings.broadcast_batch_size)
    for r in batch:
        contact = s.get(Contact, r.contact_id)
        if not contact.opted_in:  # opted out after the segment was built
            r.status, r.error = "failed", "opted out"
            continue
        conv = crm.get_or_create_conversation(s, b.tenant_id, contact.id)
        try:
            msg = wa.send_message(s, tenant, contact, conv, template=b.template,
                                  template_params=render_params(b.params, contact), sent_by="broadcast",
                                  require_opt_in=True)
            r.wa_message_id = msg.wa_message_id
            r.status = "sent" if msg.status == "sent" else msg.status
            lead = crm.get_open_lead(s, b.tenant_id, contact.id)
            if lead:
                crm.log_event(s, b.tenant_id, lead.id, "broadcast_sent", {"broadcast_id": b.id})
                crm.log_event(s, b.tenant_id, lead.id, "action_reminder", {"via": "broadcast"})
        except (wa.WhatsAppError, wa.NotOptedInError) as e:
            r.status, r.error = "failed", str(e)[:500]
    s.flush()
    remaining = sc.count(BroadcastRecipient, BroadcastRecipient.broadcast_id == b.id,
                         BroadcastRecipient.status == "pending")
    if remaining == 0:
        b.status = "done"
    return remaining


def stats(s: Session, b: Broadcast) -> dict:
    rows = Scoped(s, b.tenant_id).all(BroadcastRecipient, BroadcastRecipient.broadcast_id == b.id)
    out = {"total": len(rows), "sent": 0, "delivered": 0, "read": 0, "failed": 0, "pending": 0, "clicks": {}}
    for r in rows:
        if r.status in ("sent", "delivered", "read"):
            out["sent"] += 1
        if r.status in ("delivered", "read"):
            out["delivered"] += 1
        if r.status == "read":
            out["read"] += 1
        if r.status == "failed":
            out["failed"] += 1
        if r.status == "pending":
            out["pending"] += 1
        if r.button_clicked:
            out["clicks"][r.button_clicked] = out["clicks"].get(r.button_clicked, 0) + 1
    return out


def due(s: Session) -> list[Broadcast]:
    return list(s.scalars(select(Broadcast).where(Broadcast.status == "scheduled", Broadcast.scheduled_at <= utcnow())))
