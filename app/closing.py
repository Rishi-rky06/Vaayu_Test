"""Closing actions shared by the agent tools and the dashboard approval queue:
quote PDFs, delivering quotes and payment links, booking slots, human handoff."""
import logging
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app import crm
from app.channels import payments as pay
from app.channels import whatsapp as wa
from app.config import settings
from app.db import Scoped
from app.models import (Booking, Contact, Conversation, Lead, Payment, Product, Quote, Template, Tenant, utcnow)

log = logging.getLogger("closing")
TZ = ZoneInfo(settings.timezone)


def media_url(rel: str) -> str:
    return f"{settings.public_url.rstrip('/')}/media/{rel}"


def save_media(data: bytes, ext: str, folder: str) -> str:
    rel = f"{folder}/{uuid.uuid4().hex}.{ext}"
    path = Path(settings.media_dir) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return rel


def _conv(s: Session, lead: Lead) -> Conversation:
    return crm.get_or_create_conversation(s, lead.tenant_id, lead.contact_id)


def _send_with_fallback(s: Session, tenant: Tenant, contact: Contact, conv: Conversation, *, text: str,
                        media: dict | None, template_setting: str, template_params: list[str]) -> None:
    """Free-form inside the 24h window; otherwise the tenant's approved template for this purpose."""
    if wa.in_window(conv):
        if media:
            wa.send_message(s, tenant, contact, conv, media=media)
        wa.send_message(s, tenant, contact, conv, text=text)
        return
    name = tenant.setting(template_setting)
    tpl = Scoped(s, tenant.id).first(Template, Template.wa_name == name, Template.approval_status == "APPROVED") if name else None
    if not tpl:
        raise wa.OutsideWindowError(f"outside 24h window and no approved template set for {template_setting}")
    wa.send_message(s, tenant, contact, conv, template=tpl, template_params=template_params, sent_by="system")


# ---------------------------------------------------------------- quotes
def quote_pdf(tenant: Tenant, lead: Lead, quote: Quote) -> bytes:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, tenant.name, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    pdf.cell(0, 8, f"Quotation #{quote.id}   Date: {datetime.now(TZ):%d %b %Y}", new_x="LMARGIN", new_y="NEXT")
    c = lead.contact
    pdf.cell(0, 8, f"Customer: {c.name or ''}  {c.phone}", new_x="LMARGIN", new_y="NEXT")
    if c.city or c.pincode:
        pdf.cell(0, 8, f"Location: {c.city or ''} {c.pincode or ''}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    pdf.set_font("Helvetica", "B", 11)
    for w, h in [(90, "Item"), (25, "Qty"), (35, "Unit price"), (40, "Amount")]:
        pdf.cell(w, 8, h, border=1)
    pdf.ln()
    pdf.set_font("Helvetica", "", 11)
    for it in quote.items:
        pdf.cell(90, 8, str(it["name"])[:45].encode("latin-1", "replace").decode("latin-1"), border=1)
        pdf.cell(25, 8, str(it["qty"]), border=1)
        pdf.cell(35, 8, f"Rs. {it['unit_price']:,.0f}", border=1)
        pdf.cell(40, 8, f"Rs. {it['amount']:,.0f}", border=1)
        pdf.ln()
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(150, 10, "Total", border=1)
    pdf.cell(40, 10, f"Rs. {float(quote.total):,.0f}", border=1)
    pdf.ln(14)
    pdf.set_font("Helvetica", "", 9)
    note = tenant.setting("quote_terms") or "Prices include GST unless stated. Valid for 15 days. Subject to site inspection."
    pdf.multi_cell(0, 5, note.encode("latin-1", "replace").decode("latin-1"))
    return bytes(pdf.output())


def build_quote(s: Session, tenant: Tenant, lead: Lead, items: list[dict]) -> Quote:
    sc = Scoped(s, tenant.id)
    lines, total = [], 0.0
    for it in items:
        p = sc.get(Product, it.get("product_id"))
        if not p or not p.active:
            raise ValueError(f"unknown product_id {it.get('product_id')}")
        qty = max(1, int(it.get("qty") or 1))
        amount = float(p.price) * qty
        lines.append({"product_id": p.id, "name": p.name, "qty": qty, "unit_price": float(p.price), "amount": amount})
        total += amount
    if not lines:
        raise ValueError("quote needs at least one item")
    q = sc.add(Quote(lead_id=lead.id, items=lines, total=total, status="pending_approval"))
    rel = save_media(quote_pdf(tenant, lead, q), "pdf", f"t{tenant.id}/quotes")
    q.pdf_url = media_url(rel)
    crm.log_event(s, tenant.id, lead.id, "quote_created", {"quote_id": q.id, "total": total})
    return q


def deliver_quote(s: Session, tenant: Tenant, quote: Quote) -> None:
    lead = quote.lead
    conv = _conv(s, lead)
    _send_with_fallback(
        s, tenant, lead.contact, conv,
        text=f"Here is your quotation #{quote.id}. Total: ₹{float(quote.total):,.0f}. Reply here if you have any questions.",
        media={"kind": "document", "url": quote.pdf_url, "filename": f"Quote-{quote.id}.pdf", "caption": f"Quotation #{quote.id}"},
        template_setting="quote_template", template_params=[lead.contact.name or "there", f"₹{float(quote.total):,.0f}", quote.pdf_url])
    quote.status = "sent"
    if lead.stage in ("new", "engaged", "qualified", "nurture", "handed_off"):
        crm.set_stage(s, lead, "quote_sent")
    crm.log_event(s, tenant.id, lead.id, "quote_sent", {"quote_id": quote.id})


# ---------------------------------------------------------------- payments
def upi_details(tenant: Tenant) -> tuple[str, str] | None:
    upi = tenant.setting("upi_id") or settings.upi_id
    if not upi:
        return None
    return upi, tenant.setting("upi_name") or settings.upi_name or tenant.name


def upi_uri(upi: str, name: str, amount: float, note: str) -> str:
    from urllib.parse import quote
    return (f"upi://pay?pa={quote(upi)}&pn={quote(name)}&am={amount:.2f}&cu=INR"
            f"&tn={quote(note[:50])}")


def deliver_upi_payment(s: Session, tenant: Tenant, payment: Payment, upi: str, name: str) -> None:
    """Free fallback: send a UPI QR code. No automatic confirmation; staff use 'Mark paid'."""
    import io

    import qrcode

    amount = float(payment.amount)
    note = payment.purpose or f"Payment to {tenant.name}"
    buf = io.BytesIO()
    qrcode.make(upi_uri(upi, name, amount, f"{note} #{payment.id}")).save(buf, format="PNG")
    payment.link_url = media_url(save_media(buf.getvalue(), "png", f"t{tenant.id}/upi"))
    payment.link_id = f"upi-{payment.id}"
    payment.status = "created"
    payment.due_at = payment.due_at or utcnow() + timedelta(days=3)
    lead = payment.lead
    conv = _conv(s, lead)
    _send_with_fallback(
        s, tenant, lead.contact, conv,
        text=(f"Please pay ₹{amount:,.0f} ({note}) to UPI ID *{upi}* ({name}). Scan the QR code above or pay from "
              "any UPI app, then reply here with the payment screenshot. Our team will confirm it."),
        media={"kind": "image", "url": payment.link_url, "caption": f"UPI QR: ₹{amount:,.0f}"},
        template_setting="payment_template",
        template_params=[lead.contact.name or "there", f"₹{amount:,.0f}", payment.link_url])
    crm.log_event(s, tenant.id, lead.id, "payment_link_sent", {"payment_id": payment.id, "amount": amount, "via": "upi"})
    crm.schedule_followup(s, lead, "payment_reminder", delay=timedelta(days=2), data={"payment_id": payment.id})


def deliver_payment(s: Session, tenant: Tenant, payment: Payment) -> None:
    if not payment.link_url and not pay.razorpay_enabled():
        upi = upi_details(tenant)
        if upi is None:
            raise pay.PaymentError("Set Razorpay keys or a UPI ID (Settings or .env) to collect payments")
        deliver_upi_payment(s, tenant, payment, *upi)
        return
    if not payment.link_url:
        pay.create_link(payment, payment.lead.contact, tenant)
    lead = payment.lead
    conv = _conv(s, lead)
    _send_with_fallback(
        s, tenant, lead.contact, conv,
        text=f"Here is your secure payment link for ₹{float(payment.amount):,.0f} ({payment.purpose or 'payment'}): {payment.link_url}",
        media=None, template_setting="payment_template",
        template_params=[lead.contact.name or "there", f"₹{float(payment.amount):,.0f}", payment.link_url])
    crm.log_event(s, tenant.id, lead.id, "payment_link_sent", {"payment_id": payment.id, "amount": float(payment.amount)})
    crm.schedule_followup(s, lead, "payment_reminder", delay=timedelta(days=2), data={"payment_id": payment.id})


# ---------------------------------------------------------------- slots and bookings
DEFAULT_SLOTS = {"days_ahead": 6, "start_hour": 10, "end_hour": 18, "slot_minutes": 60, "capacity": 2,
                 "closed_weekdays": [6]}  # Sunday closed


def list_slots(s: Session, tenant: Tenant, days: int | None = None, kind: str | None = None) -> list[datetime]:
    cfg = {**DEFAULT_SLOTS, **(tenant.setting("slots") or {})}
    now = datetime.now(TZ)
    start_day = now.date()
    end = now + timedelta(days=days or cfg["days_ahead"])
    taken: dict[datetime, int] = {}
    for b in Scoped(s, tenant.id).all(Booking, Booking.slot_at >= utcnow(), Booking.status == "confirmed"):
        k = b.slot_at.astimezone(TZ).replace(second=0, microsecond=0)
        taken[k] = taken.get(k, 0) + 1
    out = []
    d = start_day
    while datetime.combine(d, datetime.min.time(), TZ) < end and len(out) < 40:
        if d.weekday() not in cfg["closed_weekdays"]:
            t = datetime(d.year, d.month, d.day, cfg["start_hour"], 0, tzinfo=TZ)
            last = datetime(d.year, d.month, d.day, cfg["end_hour"], 0, tzinfo=TZ)
            while t < last:
                if t > now + timedelta(hours=2) and taken.get(t, 0) < cfg["capacity"]:
                    out.append(t)
                t += timedelta(minutes=cfg["slot_minutes"])
        d += timedelta(days=1)
    return out


def fmt_slot(dt: datetime) -> str:
    return dt.astimezone(TZ).strftime("%a %d %b, %I:%M %p")


# ---------------------------------------------------------------- handoff
def handoff(s: Session, tenant: Tenant, conv: Conversation, lead: Lead | None, reason: str,
            tell_customer: bool = True) -> None:
    from app import llm
    from app.models import Message

    if conv.mode == "human":
        return
    conv.mode = "human"
    st = dict(conv.state or {})
    st["handoff_reason"] = reason
    st["handoff_at"] = utcnow().isoformat()
    conv.state = st
    summary = conv.summary or ""
    try:
        recent = Scoped(s, tenant.id).all(Message, Message.conversation_id == conv.id,
                                          order_by=Message.id.desc(), limit=20)
        transcript = "\n".join(f"{'Customer' if m.direction == 'in' else 'Kavya'}: {m.body}" for m in reversed(recent) if m.body)
        summary = llm.complete(
            "Summarise this sales chat for a salesperson in 4 short bullet points: who the customer is, "
            "what they want, answers given, and the next step. Do not invent numbers.",
            f"Lead answers: {lead.answers if lead else {}}\n\n{transcript}", max_tokens=250) or summary
    except Exception as e:  # noqa: BLE001
        log.warning("handoff summary failed: %s", e)
    conv.summary = summary or conv.summary
    if lead:
        if lead.stage not in ("won", "lost"):
            crm.set_stage(s, lead, "handed_off", reason)
        crm.log_event(s, tenant.id, lead.id, "handoff", {"reason": reason})
    c = conv.contact
    wa.notify_team(s, tenant, f"Hot lead: {c.name or c.phone} ({c.phone}). Score {lead.score if lead else '-'}. "
                              f"Reason: {reason}.\n{(summary or '')[:600]}")
    if tell_customer:
        try:
            wa.send_message(s, tenant, c, conv, sent_by="ai",
                            text="I'm connecting you with a member of our team, who will reply here shortly.")
        except (wa.OutsideWindowError, wa.WhatsAppError):
            pass
