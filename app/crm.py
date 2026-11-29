"""CRM helpers shared by webhooks, importers and the agent: contacts, leads, stages, events."""
import logging
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.db import Scoped
from app.jobs import enqueue
from app.models import (STAGES, Contact, Conversation, Dealer, Event, Followup, Lead, Tenant, utcnow)

log = logging.getLogger("crm")

OPEN_STAGES = {"new", "engaged", "qualified", "quote_sent", "booked", "handed_off", "nurture"}


def log_event(s: Session, tenant_id: int, lead_id: int | None, type_: str, data: dict[str, Any] | None = None) -> Event:
    ev = Event(tenant_id=tenant_id, lead_id=lead_id, type=type_, data=data or {})
    s.add(ev)
    s.flush()
    return ev


def get_or_create_contact(s: Session, tenant_id: int, phone: str, *, name: str | None = None,
                          source: str | None = None, **fields: Any) -> tuple[Contact, bool]:
    sc = Scoped(s, tenant_id)
    c = sc.first(Contact, Contact.phone == phone)
    if c:
        if name and not c.name:
            c.name = name
        for k, v in fields.items():
            if v and not getattr(c, k, None):
                setattr(c, k, v)
        return c, False
    c = sc.add(Contact(phone=phone, name=name, source=source, attributes={},
                       **{k: v for k, v in fields.items() if v is not None}))
    return c, True


def get_open_lead(s: Session, tenant_id: int, contact_id: int) -> Lead | None:
    return Scoped(s, tenant_id).first(Lead, Lead.contact_id == contact_id, Lead.stage.in_(OPEN_STAGES | {"won"}),
                                      order_by=Lead.id.desc())


def get_or_create_lead(s: Session, tenant_id: int, contact: Contact, source: str | None = None,
                       external_id: str | None = None) -> tuple[Lead, bool]:
    lead = get_open_lead(s, tenant_id, contact.id)
    if lead:
        return lead, False
    lead = Scoped(s, tenant_id).add(Lead(contact_id=contact.id, stage="new", source=source or contact.source,
                                         answers={}, external_id=external_id))
    log_event(s, tenant_id, lead.id, "lead_created", {"source": lead.source})
    return lead, True


def get_or_create_conversation(s: Session, tenant_id: int, contact_id: int) -> Conversation:
    sc = Scoped(s, tenant_id)
    conv = sc.first(Conversation, Conversation.contact_id == contact_id)
    if conv:
        return conv
    return sc.add(Conversation(contact_id=contact_id, mode="ai", state={}))


def assign_dealer(s: Session, lead: Lead) -> None:
    if lead.dealer_id:
        return
    c = lead.contact
    keys = {x.lower() for x in [c.city or "", (c.pincode or "")[:3], str(lead.answers.get("city", ""))] if x}
    if not keys:
        return
    for d in Scoped(s, lead.tenant_id).all(Dealer):
        regions = {r.strip().lower() for r in (d.region or "").split(",") if r.strip()}
        if regions & keys:
            lead.dealer_id = d.id
            log_event(s, lead.tenant_id, lead.id, "dealer_assigned", {"dealer_id": d.id})
            return


def set_stage(s: Session, lead: Lead, stage: str, reason: str | None = None) -> None:
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage}")
    if lead.stage == stage:
        return
    old = lead.stage
    lead.stage = stage
    lead.stage_changed_at = utcnow()
    if stage == "lost" and reason:
        lead.lost_reason = reason
    log_event(s, lead.tenant_id, lead.id, "stage_changed", {"from": old, "to": stage, "reason": reason})

    # Clear any role override so the agent picks the role for the new stage
    from app.models import Conversation as Conv
    conv = Scoped(s, lead.tenant_id).first(Conv, Conv.contact_id == lead.contact_id)
    if conv and (conv.state or {}).get("role"):
        st = dict(conv.state)
        st.pop("role", None)
        conv.state = st

    if stage == "qualified":
        assign_dealer(s, lead)

    tenant = s.get(Tenant, lead.tenant_id)
    if tenant and tenant.setting("outbound_webhook_url"):
        enqueue(s, "outbound_webhook", {"lead_id": lead.id, "from": old, "to": stage}, tenant_id=lead.tenant_id)

    # EV rental: once a rider is won, start the weekly payment cycle
    if stage == "won" and tenant and tenant.playbook == "ev_rental":
        schedule_followup(s, lead, "rental_payment", delay=timedelta(minutes=1))


def touch(lead: Lead) -> None:
    lead.last_activity_at = utcnow()
    if lead.stage == "new":
        lead.stage = "engaged"
        lead.stage_changed_at = utcnow()


def schedule_followup(s: Session, lead: Lead, kind: str, *, delay: timedelta | None = None, due_at=None,
                      data: dict | None = None, replace: bool = True) -> Followup:
    sc = Scoped(s, lead.tenant_id)
    if replace:
        for f in sc.all(Followup, Followup.lead_id == lead.id, Followup.kind == kind, Followup.done.is_(False)):
            f.done = True
    f = sc.add(Followup(lead_id=lead.id, kind=kind, due_at=due_at or (utcnow() + (delay or timedelta(hours=24))),
                        data=data or {}, done=False))
    return f
