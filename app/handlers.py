"""Job handlers and periodic tasks run by the worker."""
import logging
import mimetypes
import uuid
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import broadcasts, closing, crm, scoring
from app.agents import playbook as pbmod
from app.agents.runner import run_agent, summarize_conversation
from app.channels import indiamart, outbound
from app.channels import whatsapp as wa
from app.config import settings
from app.db import Scoped
from app.jobs import PERIODIC, enqueue, handler
from app.models import Broadcast, Conversation, Document, Followup, Lead, Payment, Template, Tenant, utcnow

log = logging.getLogger("handlers")


def _tenant(s: Session, job) -> Tenant:
    t = s.get(Tenant, job.tenant_id)
    if t is None:
        raise RuntimeError(f"tenant {job.tenant_id} not found")
    return t


# ---------------------------------------------------------------- conversation jobs
@handler("agent_reply")
def h_agent_reply(s: Session, job) -> None:
    run_agent(s, job.tenant_id, job.payload["conversation_id"])


@handler("summarize")
def h_summarize(s: Session, job) -> None:
    summarize_conversation(s, job.tenant_id, job.payload["conversation_id"])


@handler("human_alert")
def h_human_alert(s: Session, job) -> None:
    tenant = _tenant(s, job)
    conv = Scoped(s, tenant.id).get(Conversation, job.payload["conversation_id"])
    if conv and conv.mode == "human" and conv.unread:
        c = conv.contact
        wa.notify_team(s, tenant, f"{c.name or c.phone} is waiting for a reply ({conv.unread} unread). "
                                  f"{settings.public_url}/inbox/{conv.id}")


@handler("rescore")
def h_rescore(s: Session, job) -> None:
    tenant = _tenant(s, job)
    lead = Scoped(s, tenant.id).get(Lead, job.payload["lead_id"])
    if lead:
        scoring.score_lead(s, lead, tenant)


@handler("store_kyc")
def h_store_kyc(s: Session, job) -> None:
    tenant = _tenant(s, job)
    sc = Scoped(s, tenant.id)
    conv = sc.get(Conversation, job.payload["conversation_id"])
    client = wa.client_for(tenant)
    if not conv or not client:
        return
    doc_type = (conv.state or {}).get("awaiting_kyc")
    if not doc_type:
        return
    data, mime = client.download_media(job.payload["media_id"])
    ext = (mimetypes.guess_extension(mime or "") or ".bin").lstrip(".")
    rel = Path(f"t{tenant.id}") / f"c{conv.contact_id}" / f"{doc_type}-{uuid.uuid4().hex}.{ext}"
    path = Path(settings.private_dir) / "kyc" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    days = int(tenant.setting("kyc_retention_days", 180))
    sc.add(Document(contact_id=conv.contact_id, doc_type=doc_type, path=str(path), mime=mime,
                    status="received", expires_at=utcnow() + timedelta(days=days)))
    st = dict(conv.state or {})
    st.pop("awaiting_kyc", None)
    st["kyc_received"] = sorted(set(st.get("kyc_received", [])) | {doc_type})
    conv.state = st
    lead = crm.get_open_lead(s, tenant.id, conv.contact_id)
    if lead:
        crm.log_event(s, tenant.id, lead.id, "kyc_received", {"doc_type": doc_type})


@handler("send_welcome")
def h_send_welcome(s: Session, job) -> None:
    tenant = _tenant(s, job)
    sc = Scoped(s, tenant.id)
    lead = sc.get(Lead, job.payload["lead_id"])
    tpl = sc.first(Template, Template.wa_name == tenant.setting("welcome_template"), Template.approval_status == "APPROVED")
    if not lead or not tpl or not lead.contact.opted_in:
        return
    conv = crm.get_or_create_conversation(s, tenant.id, lead.contact_id)
    wa.send_message(s, tenant, lead.contact, conv, template=tpl, sent_by="system", require_opt_in=True,
                    template_params=broadcasts.render_params(tenant.setting("welcome_params") or [], lead.contact))
    crm.log_event(s, tenant.id, lead.id, "welcome_sent", {})


@handler("outbound_webhook")
def h_outbound_webhook(s: Session, job) -> None:
    tenant = _tenant(s, job)
    lead = Scoped(s, tenant.id).get(Lead, job.payload["lead_id"])
    if lead:
        outbound.send_stage_webhook(s, tenant, lead, job.payload.get("from"), job.payload.get("to"))


# ---------------------------------------------------------------- broadcasts
@handler("broadcast_tick")
def h_broadcast_tick(s: Session, job) -> None:
    for b in broadcasts.due(s):
        n = broadcasts.start(s, b)
        log.info("broadcast %s started with %d recipients", b.id, n)
        enqueue(s, "broadcast_send", {"broadcast_id": b.id}, tenant_id=b.tenant_id, dedupe_key=f"bsend:{b.id}")


@handler("broadcast_send")
def h_broadcast_send(s: Session, job) -> None:
    b = Scoped(s, job.tenant_id).get(Broadcast, job.payload["broadcast_id"])
    if not b or b.status != "sending":
        return
    remaining = broadcasts.send_batch(s, b)
    if remaining:
        enqueue(s, "broadcast_send", {"broadcast_id": b.id}, tenant_id=b.tenant_id,
                delay=settings.broadcast_batch_interval)


# ---------------------------------------------------------------- follow-ups
def _last_inbound_after(s: Session, lead: Lead, after) -> bool:
    conv = Scoped(s, lead.tenant_id).first(Conversation, Conversation.contact_id == lead.contact_id)
    return bool(conv and conv.last_inbound_at and conv.last_inbound_at > after)


def _send(s: Session, tenant: Tenant, lead: Lead, text: str, template_setting: str, params: list[str]) -> None:
    conv = crm.get_or_create_conversation(s, tenant.id, lead.contact_id)
    closing._send_with_fallback(s, tenant, lead.contact, conv, text=text, media=None,
                                template_setting=template_setting, template_params=params)


def run_followup(s: Session, f: Followup) -> None:
    tenant = s.get(Tenant, f.tenant_id)
    lead = Scoped(s, tenant.id).get(Lead, f.lead_id)
    f.done = True
    if lead is None or (not lead.contact.opted_in and f.kind in ("nudge", "nurture")):
        return
    name = lead.contact.name or "there"
    conv = crm.get_or_create_conversation(s, tenant.id, lead.contact_id)

    if f.kind == "nudge":
        if conv.mode == "human" or lead.stage in ("won", "lost") or _last_inbound_after(s, lead, f.created_at):
            return
        _send(s, tenant, lead, tenant.setting("nudge_text") or
              f"Hi {name}, just checking in. Do you have any other questions? I'm happy to help.",
              "nudge_template", [name])
        crm.log_event(s, tenant.id, lead.id, "action_reminder", {"via": "nudge"})
        crm.log_event(s, tenant.id, lead.id, "followup_sent", {"kind": "nudge"})

    elif f.kind == "nurture":
        if lead.stage != "nurture":
            return
        tpl_name = tenant.setting("nurture_template")
        if tpl_name:
            _send(s, tenant, lead, f"Hi {name}, we have new offers this month. Reply to know more.",
                  "nurture_template", [name])
            crm.log_event(s, tenant.id, lead.id, "action_reminder", {"via": "nurture"})
            crm.log_event(s, tenant.id, lead.id, "followup_sent", {"kind": "nurture"})
        crm.schedule_followup(s, lead, "nurture", delay=timedelta(days=30))

    elif f.kind == "booking_reminder":
        from app.models import Booking
        b = Scoped(s, tenant.id).get(Booking, f.data.get("booking_id"))
        if not b or b.status != "confirmed":
            return
        _send(s, tenant, lead, f"Reminder: your {b.kind.replace('_', ' ')} is on {closing.fmt_slot(b.slot_at)}. "
                               "Reply here if you need to change it.",
              "booking_template", [name, b.kind.replace("_", " "), closing.fmt_slot(b.slot_at)])

    elif f.kind == "payment_reminder":
        p = Scoped(s, tenant.id).get(Payment, f.data.get("payment_id"))
        if not p or p.status != "created":
            return
        attempt = int(f.data.get("attempt", 1))
        _send(s, tenant, lead, f"Hi {name}, a gentle reminder: your payment of ₹{float(p.amount):,.0f} is pending. "
                               f"Pay here: {p.link_url}",
              "payment_template", [name, f"₹{float(p.amount):,.0f}", p.link_url or ""])
        crm.log_event(s, tenant.id, lead.id, "action_reminder", {"via": "payment_reminder"})
        if p.due_at and utcnow() > p.due_at:
            crm.log_event(s, tenant.id, lead.id, "payment_overdue", {"payment_id": p.id})
        if attempt < 3:
            crm.schedule_followup(s, lead, "payment_reminder", delay=timedelta(days=2),
                                  data={"payment_id": p.id, "attempt": attempt + 1})

    elif f.kind == "rental_payment":
        pb = pbmod.for_tenant(tenant)
        rp = pb.get("recurring_payment")
        if not rp or lead.stage != "won":
            return
        p = Scoped(s, tenant.id).add(Payment(lead_id=lead.id, amount=float(rp["amount"]), purpose=rp.get("purpose"),
                                             status="pending_approval", due_at=utcnow() + timedelta(days=3)))
        if tenant.autonomy == "full":
            closing.deliver_payment(s, tenant, p)
        crm.schedule_followup(s, lead, "rental_payment", delay=timedelta(days=int(rp.get("every_days", 7))))


@handler("followups_tick")
def h_followups_tick(s: Session, job) -> None:
    due = list(s.scalars(select(Followup).where(Followup.done.is_(False), Followup.due_at <= utcnow())
                         .order_by(Followup.due_at).limit(200)))
    for f in due:
        try:
            with s.begin_nested():
                run_followup(s, f)
        except Exception as e:  # noqa: BLE001 - one bad follow-up must not block the rest
            log.warning("followup %s (%s) failed: %s", f.id, f.kind, e)
            f.done = True
            f.data = {**(f.data or {}), "error": str(e)[:300]}
    s.flush()


# ---------------------------------------------------------------- maintenance
@handler("rescore_all")
def h_rescore_all(s: Session, job) -> None:
    """Rescore open leads and move quiet ones (7 days without reply) to nurture."""
    for tenant in s.query(Tenant).all():
        pb = pbmod.for_tenant(tenant)
        week_ago = utcnow() - timedelta(days=7)
        for lead in Scoped(s, tenant.id).all(Lead, Lead.stage.in_(["new", "engaged", "qualified", "quote_sent", "booked"])):
            scoring.score_lead(s, lead, tenant, pb)
            if lead.last_activity_at and lead.last_activity_at < week_ago and lead.stage in ("engaged", "qualified", "quote_sent"):
                crm.set_stage(s, lead, "nurture", "no reply for 7 days")
                crm.schedule_followup(s, lead, "nurture", delay=timedelta(days=1))
        s.commit()


@handler("indiamart_poll")
def h_indiamart_poll(s: Session, job) -> None:
    indiamart.poll_all(s)


@handler("kyc_cleanup")
def h_kyc_cleanup(s: Session, job) -> None:
    for d in s.scalars(select(Document).where(Document.expires_at <= utcnow())):
        try:
            Path(d.path).unlink(missing_ok=True)
        except OSError as e:
            log.warning("could not delete %s: %s", d.path, e)
        s.delete(d)


@handler("train_scoring")
def h_train_scoring(s: Session, job) -> None:
    for tenant in s.query(Tenant).all():
        try:
            scoring.train_tenant_model(s, tenant)
            s.commit()
        except Exception as e:  # noqa: BLE001
            s.rollback()
            log.error("training failed for tenant %s: %s", tenant.id, e)


@handler("decision_suggest")
def h_decision_suggest(s: Session, job) -> None:
    try:
        from app.decision import simulate
    except ImportError:
        return  # torch not installed
    for tenant in s.query(Tenant).all():
        if tenant.setting("decision_enabled"):
            simulate.suggest_for_tenant(s, tenant)
            s.commit()


@handler("jobs_cleanup")
def h_jobs_cleanup(s: Session, job) -> None:
    from sqlalchemy import delete
    from app.models import Job
    s.execute(delete(Job).where(Job.status == "done", Job.finished_at < utcnow() - timedelta(days=7)))


PERIODIC.update({
    "broadcast_tick": 30,
    "followups_tick": 60,
    "indiamart_poll": 300,
    "rescore_all": 3600,
    "kyc_cleanup": 86400,
    "train_scoring": 7 * 86400,
    "decision_suggest": 86400,
    "jobs_cleanup": 86400,
})
