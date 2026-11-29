"""WhatsApp Cloud API: verify webhook, parse inbound, send text / template / media / buttons.

The 24-hour customer-service window is enforced here, in `send_message`, and nowhere else.
"""
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import settings
from app.db import Scoped
from app.models import (BroadcastRecipient, Contact, Conversation, Message, Template, Tenant, User, utcnow)
from app.phone import normalize_phone, wa_id

log = logging.getLogger("whatsapp")

WINDOW = timedelta(hours=24)
STOP_WORDS = {"stop", "unsubscribe", "stop all", "opt out", "optout", "band karo", "बंद"}
START_WORDS = {"start", "subscribe", "resume"}

# Broadcast quick-reply buttons -> scoring event
BUTTON_EVENTS = {
    "interested": "button_interested",
    "buy now": "button_buy_now",
    "request call back": "button_callback",
    "request callback": "button_callback",
    "share quote": "button_share_quote",
}


class OutsideWindowError(Exception):
    """Free-form message attempted outside the 24-hour window."""


class NotOptedInError(Exception):
    pass


class WhatsAppError(Exception):
    pass


# ---------------------------------------------------------------- 24-hour rule
def in_window(conv: Conversation | None, now: datetime | None = None) -> bool:
    if conv is None or conv.last_inbound_at is None:
        return False
    now = now or utcnow()
    last = conv.last_inbound_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return now - last < WINDOW


# ---------------------------------------------------------------- client
class WhatsAppClient:
    def __init__(self, phone_number_id: str, token: str):
        self.phone_number_id = phone_number_id
        self.token = token
        self.base = f"{settings.wa_graph_url}/{settings.wa_api_version}"

    def _post(self, path: str, body: dict) -> dict:
        with httpx.Client(timeout=30) as c:
            r = c.post(f"{self.base}/{path}", json=body, headers={"Authorization": f"Bearer {self.token}"})
        if r.status_code >= 400:
            raise WhatsAppError(f"HTTP {r.status_code}: {r.text[:500]}")
        return r.json()

    def send(self, to: str, payload: dict) -> str:
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": wa_id(to), **payload}
        data = self._post(f"{self.phone_number_id}/messages", body)
        return data["messages"][0]["id"]

    def mark_read(self, message_id: str) -> None:
        try:
            self._post(f"{self.phone_number_id}/messages",
                       {"messaging_product": "whatsapp", "status": "read", "message_id": message_id})
        except WhatsAppError as e:
            log.debug("mark_read failed: %s", e)

    def download_media(self, media_id: str) -> tuple[bytes, str]:
        h = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(timeout=60) as c:
            meta = c.get(f"{self.base}/{media_id}", headers=h)
            meta.raise_for_status()
            info = meta.json()
            data = c.get(info["url"], headers=h)
            data.raise_for_status()
        return data.content, info.get("mime_type", "application/octet-stream")

    # Template management (needs the WhatsApp Business Account id)
    def list_templates(self, waba_id: str) -> list[dict]:
        with httpx.Client(timeout=30) as c:
            r = c.get(f"{self.base}/{waba_id}/message_templates", params={"limit": 200},
                      headers={"Authorization": f"Bearer {self.token}"})
        if r.status_code >= 400:
            raise WhatsAppError(f"HTTP {r.status_code}: {r.text[:500]}")
        return r.json().get("data", [])

    def submit_template(self, waba_id: str, t: Template) -> dict:
        n_params = len(re.findall(r"\{\{\d+\}\}", t.body))
        body_comp: dict[str, Any] = {"type": "BODY", "text": t.body}
        if n_params:
            body_comp["example"] = {"body_text": [[f"sample{i + 1}" for i in range(n_params)]]}
        comps: list[dict] = [body_comp]
        if t.buttons:
            comps.append({"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": b} for b in t.buttons[:3]]})
        return self._post(f"{waba_id}/message_templates",
                          {"name": t.wa_name, "language": t.language, "category": t.category, "components": comps})


def client_for(tenant: Tenant) -> WhatsAppClient | None:
    token = tenant.wa_token
    if not tenant.wa_phone_number_id or not token:
        return None
    return WhatsAppClient(tenant.wa_phone_number_id, token)


# ---------------------------------------------------------------- payload builders
def text_payload(text: str) -> dict:
    return {"type": "text", "text": {"body": text[:4096], "preview_url": True}}


def buttons_payload(text: str, buttons: list[str]) -> dict:
    return {"type": "interactive", "interactive": {
        "type": "button", "body": {"text": text[:1024]},
        "action": {"buttons": [{"type": "reply", "reply": {"id": f"b{i}", "title": b[:20]}}
                               for i, b in enumerate(buttons[:3])]}}}


def media_payload(kind: str, url: str, caption: str | None = None, filename: str | None = None) -> dict:
    obj: dict[str, Any] = {"link": url}
    if caption and kind in ("image", "document", "video"):
        obj["caption"] = caption[:1024]
    if filename and kind == "document":
        obj["filename"] = filename
    return {"type": kind, kind: obj}


def template_payload(t: Template, params: list[str] | None = None) -> dict:
    comps: list[dict] = []
    if t.header_url:
        kind = "document" if t.header_url.lower().endswith(".pdf") else "image"
        comps.append({"type": "header", "parameters": [{"type": kind, kind: {"link": t.header_url}}]})
    if params:
        comps.append({"type": "body", "parameters": [{"type": "text", "text": str(p)[:1000]} for p in params]})
    for i, b in enumerate((t.buttons or [])[:3]):
        comps.append({"type": "button", "sub_type": "quick_reply", "index": str(i),
                      "parameters": [{"type": "payload", "payload": b}]})
    tpl: dict[str, Any] = {"name": t.wa_name, "language": {"code": t.language}}
    if comps:
        tpl["components"] = comps
    return {"type": "template", "template": tpl}


def render_template_body(t: Template, params: list[str] | None) -> str:
    body = t.body
    for i, p in enumerate(params or []):
        body = body.replace("{{%d}}" % (i + 1), str(p))
    return body


# ---------------------------------------------------------------- the one send function
def send_message(s: Session, tenant: Tenant, contact: Contact, conv: Conversation, *,
                 text: str | None = None, buttons: list[str] | None = None,
                 media: dict | None = None, template: Template | None = None,
                 template_params: list[str] | None = None, sent_by: str = "ai",
                 require_opt_in: bool = False) -> Message:
    """Send and store one outbound message. Enforces the 24-hour rule and opt-in for templates.

    media: {"kind": "document"|"image", "url": ..., "caption": ..., "filename": ...}
    """
    if template is None and not in_window(conv):
        raise OutsideWindowError("free-form messages are only allowed within 24h of the customer's last message")
    if template is not None:
        if require_opt_in and not contact.opted_in:
            raise NotOptedInError(f"contact {contact.id} has not opted in")
        if template.approval_status != "APPROVED":
            raise WhatsAppError(f"template {template.wa_name} is not approved")

    if template is not None:
        payload, mtype = template_payload(template, template_params), "template"
        body = render_template_body(template, template_params)
    elif media:
        payload = media_payload(media["kind"], media["url"], media.get("caption"), media.get("filename"))
        mtype, body = media["kind"], media.get("caption") or media.get("filename") or media["url"]
    elif buttons:
        payload, mtype, body = buttons_payload(text or "", buttons), "interactive", f"{text}\n[{' | '.join(buttons)}]"
    else:
        payload, mtype, body = text_payload(text or ""), "text", text

    msg = Message(tenant_id=tenant.id, conversation_id=conv.id, direction="out", type=mtype, body=body,
                  media=media, status="queued", sent_by=sent_by)
    s.add(msg)
    client = client_for(tenant)
    if client is None:
        msg.status = "not_sent"
        msg.error = "WhatsApp not configured for tenant"
        log.warning("tenant %s: WhatsApp not configured; stored message without sending", tenant.id)
    else:
        try:
            msg.wa_message_id = client.send(contact.phone, payload)
            msg.status = "sent"
        except WhatsAppError as e:
            msg.status = "failed"
            msg.error = str(e)
            log.error("send failed to %s: %s", contact.phone, e)
    conv.last_message_at = utcnow()
    s.flush()
    if msg.status == "failed":
        raise WhatsAppError(msg.error)
    return msg


def notify_team(s: Session, tenant: Tenant, text: str) -> None:
    """Alert team members (users with phone + notify) on WhatsApp. Uses the 'team_alert' template
    when configured (needed outside the 24h window); otherwise tries free-form."""
    client = client_for(tenant)
    if client is None:
        log.info("team alert (WhatsApp not configured): %s", text)
        return
    tpl = Scoped(s, tenant.id).first(Template, Template.wa_name == tenant.setting("team_alert_template", "team_alert"),
                                     Template.approval_status == "APPROVED")
    for u in Scoped(s, tenant.id).all(User, User.notify.is_(True), User.phone.is_not(None), User.active.is_(True)):
        try:
            payload = template_payload(tpl, [text[:1000]]) if tpl else text_payload(text)
            client.send(u.phone, payload)
        except WhatsAppError as e:
            log.warning("team alert to user %s failed: %s", u.id, e)


# ---------------------------------------------------------------- inbound parsing
@dataclass
class Inbound:
    phone_number_id: str
    from_phone: str
    wa_message_id: str
    type: str
    text: str | None = None
    button: str | None = None
    media_id: str | None = None
    mime: str | None = None
    filename: str | None = None
    profile_name: str | None = None
    timestamp: datetime | None = None
    extra: dict = field(default_factory=dict)


@dataclass
class StatusUpdate:
    phone_number_id: str
    wa_message_id: str
    status: str
    error: str | None = None


def parse_webhook(payload: dict) -> tuple[list[Inbound], list[StatusUpdate]]:
    msgs: list[Inbound] = []
    statuses: list[StatusUpdate] = []
    for entry in payload.get("entry", []):
        for ch in entry.get("changes", []):
            v = ch.get("value", {})
            pnid = v.get("metadata", {}).get("phone_number_id", "")
            names = {c.get("wa_id"): c.get("profile", {}).get("name") for c in v.get("contacts", [])}
            for m in v.get("messages", []):
                t = m.get("type", "text")
                ib = Inbound(phone_number_id=pnid, from_phone=m.get("from", ""), wa_message_id=m.get("id", ""),
                             type=t, profile_name=names.get(m.get("from")))
                if m.get("timestamp"):
                    ib.timestamp = datetime.fromtimestamp(int(m["timestamp"]), tz=timezone.utc)
                if t == "text":
                    ib.text = m.get("text", {}).get("body")
                elif t == "button":  # quick reply on a template
                    ib.button = m.get("button", {}).get("payload") or m.get("button", {}).get("text")
                    ib.text = m.get("button", {}).get("text")
                elif t == "interactive":
                    it = m.get("interactive", {})
                    rep = it.get("button_reply") or it.get("list_reply") or {}
                    ib.button = rep.get("title")
                    ib.text = rep.get("title")
                elif t in ("image", "document", "video", "audio", "sticker"):
                    obj = m.get(t, {})
                    ib.media_id = obj.get("id")
                    ib.mime = obj.get("mime_type")
                    ib.filename = obj.get("filename")
                    ib.text = obj.get("caption")
                elif t == "location":
                    loc = m.get("location", {})
                    ib.text = f"[location] {loc.get('name') or ''} {loc.get('address') or ''} " \
                              f"({loc.get('latitude')}, {loc.get('longitude')})".strip()
                    ib.extra["location"] = loc
                if m.get("referral"):
                    ib.extra["referral"] = m["referral"]  # click-to-WhatsApp ads
                msgs.append(ib)
            for st in v.get("statuses", []):
                err = None
                if st.get("errors"):
                    err = "; ".join(f"{e.get('code')}: {e.get('title')}" for e in st["errors"])
                statuses.append(StatusUpdate(phone_number_id=pnid, wa_message_id=st.get("id", ""),
                                             status=st.get("status", ""), error=err))
    return msgs, statuses


# ---------------------------------------------------------------- inbound handling
STATUS_RANK = {"queued": 0, "sent": 1, "delivered": 2, "read": 3, "failed": 4}


def match_campaign(tenant: Tenant, text: str | None) -> str | None:
    """QR codes / links open wa.me/<number>?text=<code>. The code sets the lead's source."""
    if not text:
        return None
    campaigns: dict = tenant.setting("campaigns", {}) or {}
    up = text.upper()
    for code, source in campaigns.items():
        if code.upper() in up:
            return source or code
    return None


def handle_inbound(s: Session, ib: Inbound) -> None:
    from app import crm
    from app.jobs import enqueue

    tenant = s.query(Tenant).filter(Tenant.wa_phone_number_id == ib.phone_number_id).first()
    if tenant is None:
        log.warning("inbound for unknown phone_number_id %s", ib.phone_number_id)
        return
    phone = normalize_phone(ib.from_phone)
    if not phone:
        return

    contact, new_contact = crm.get_or_create_contact(s, tenant.id, phone, name=ib.profile_name, source="whatsapp")
    conv = crm.get_or_create_conversation(s, tenant.id, contact.id)

    # Store message; duplicates (Meta retries) are ignored by the unique wa_message_id
    stmt = pg_insert(Message).values(
        tenant_id=tenant.id, conversation_id=conv.id, direction="in", wa_message_id=ib.wa_message_id,
        type=ib.type, body=ib.text, status="received", sent_by="customer", created_at=utcnow(),
        media={"id": ib.media_id, "mime": ib.mime, "filename": ib.filename, **ib.extra} if (ib.media_id or ib.extra) else None,
    ).on_conflict_do_nothing(index_elements=["wa_message_id"]).returning(Message.id)
    inserted = s.execute(stmt).scalar()
    if inserted is None:
        return  # duplicate delivery

    now = utcnow()
    conv.last_inbound_at = now
    conv.last_message_at = now
    conv.unread = (conv.unread or 0) + 1

    # Messaging the business is an opt-in for service messages
    if not contact.opted_in and (ib.text or "").strip().lower() not in STOP_WORDS:
        contact.opted_in = True
        contact.opted_in_at = now
        contact.opt_in_source = "inbound_whatsapp"

    source = match_campaign(tenant, ib.text) if new_contact else None
    if ib.extra.get("referral"):
        source = source or "meta_ads"
    if source:
        contact.source = source
    lead, _ = crm.get_or_create_lead(s, tenant.id, contact, source=source)
    if lead.stage == "lost":
        crm.set_stage(s, lead, "engaged", "customer came back")
    crm.touch(lead)
    if lead.stage == "nurture":
        crm.set_stage(s, lead, "engaged", "replied to nurture")
    crm.log_event(s, tenant.id, lead.id, "replied", {"type": ib.type})

    text_l = (ib.text or "").strip().lower()

    # Opt-out is honoured immediately
    if text_l in STOP_WORDS:
        contact.opted_in = False
        contact.opt_in_source = f"opted_out:{now.isoformat()}"
        crm.log_event(s, tenant.id, lead.id, "opted_out", {})
        try:
            send_message(s, tenant, contact, conv, text="You have been unsubscribed. Reply START to subscribe again.",
                         sent_by="system")
        except (WhatsAppError, OutsideWindowError):
            pass
        return
    if text_l in START_WORDS:
        contact.opted_in = True
        contact.opted_in_at = now
        contact.opt_in_source = "start_keyword"

    # Broadcast button clicks
    if ib.button:
        ev = BUTTON_EVENTS.get(ib.button.strip().lower())
        if ev:
            crm.log_event(s, tenant.id, lead.id, ev, {"button": ib.button})
        rec = Scoped(s, tenant.id).first(BroadcastRecipient, BroadcastRecipient.contact_id == contact.id,
                                         BroadcastRecipient.button_clicked.is_(None),
                                         order_by=BroadcastRecipient.id.desc())
        if rec:
            rec.button_clicked = ib.button[:50]

    # KYC uploads (EV rental)
    if ib.media_id and (conv.state or {}).get("awaiting_kyc"):
        enqueue(s, "store_kyc", {"conversation_id": conv.id, "media_id": ib.media_id, "mime": ib.mime,
                                 "message_id": inserted}, tenant_id=tenant.id)

    enqueue(s, "rescore", {"lead_id": lead.id}, tenant_id=tenant.id, dedupe_key=f"rescore:{lead.id}")
    if conv.mode == "ai":
        # small delay lets bursts of messages arrive before replying once
        enqueue(s, "agent_reply", {"conversation_id": conv.id}, tenant_id=tenant.id, delay=3,
                dedupe_key=f"agent_reply:{conv.id}")
    else:
        enqueue(s, "human_alert", {"conversation_id": conv.id}, tenant_id=tenant.id,
                dedupe_key=f"human_alert:{conv.id}", delay=60)


def handle_status(s: Session, st: StatusUpdate) -> None:
    msg = s.query(Message).filter(Message.wa_message_id == st.wa_message_id).first()
    if msg and STATUS_RANK.get(st.status, 0) >= STATUS_RANK.get(msg.status, 0):
        msg.status = st.status
        if st.error:
            msg.error = st.error
    rec = s.query(BroadcastRecipient).filter(BroadcastRecipient.wa_message_id == st.wa_message_id).first()
    if rec and STATUS_RANK.get(st.status, 0) >= STATUS_RANK.get(rec.status, 0):
        rec.status = st.status
        if st.error:
            rec.error = st.error
