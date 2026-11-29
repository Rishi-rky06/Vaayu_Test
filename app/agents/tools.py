"""Functions the agent may call. Every rupee amount the agent quotes must come from one of these."""
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlalchemy import String, cast, or_
from sqlalchemy.orm import Session

from app import calculators, closing, crm, rag
from app.agents import playbook as pbmod
from app.agents.roles import ROLES
from app.channels import payments as pay
from app.channels import whatsapp as wa
from app.db import Scoped
from app.models import (Booking, Contact, Conversation, FinanceOffer, Lead, Payment, Product, Quote, Tenant, Ticket)

log = logging.getLogger("tools")


@dataclass
class ToolContext:
    s: Session
    tenant: Tenant
    contact: Contact
    lead: Lead
    conv: Conversation
    pb: dict
    role: str
    allowed: list[str] = field(default_factory=list)
    numbers: set[float] = field(default_factory=set)  # amounts the reply may mention
    handed_off: bool = False
    sent_messages: int = 0

    def state(self, key: str, default: Any = None) -> Any:
        return (self.conv.state or {}).get(key, default)

    def set_state(self, key: str, value: Any) -> None:
        st = dict(self.conv.state or {})
        st[key] = value
        self.conv.state = st


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    fn: Callable[..., dict]


TOOLS: dict[str, Tool] = {}


def tool(name: str, description: str, properties: dict | None = None, required: list[str] | None = None):
    def deco(fn):
        TOOLS[name] = Tool(name, description, {"type": "object", "properties": properties or {},
                                               "required": required or []}, fn)
        return fn
    return deco


def specs(names: list[str]) -> list[dict]:
    return [{"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
            for n in names if (t := TOOLS.get(n))]


def _collect_numbers(obj: Any, out: set[float]) -> None:
    if isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        out.add(float(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_numbers(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _collect_numbers(v, out)


def execute(ctx: ToolContext, name: str, args: dict) -> dict:
    if name not in ctx.allowed or name not in TOOLS:
        return {"error": f"tool {name!r} is not available in role {ctx.role}. Available: {ctx.allowed}"}
    args = {k: v for k, v in (args or {}).items() if not k.startswith("_")}
    try:
        result = TOOLS[name].fn(ctx, **args)
    except TypeError as e:
        result = {"error": f"bad arguments: {e}"}
    except (ValueError, wa.OutsideWindowError, wa.WhatsAppError, pay.PaymentError) as e:
        result = {"error": str(e)}
    except Exception as e:  # noqa: BLE001
        log.exception("tool %s failed", name)
        result = {"error": f"internal error: {type(e).__name__}"}
    _collect_numbers(result, ctx.numbers)
    crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "tool_called",
                  {"tool": name, "args": args, "ok": "error" not in result})
    return result


def _money(x: float) -> str:
    return f"₹{x:,.0f}"


# ================================================================ qualifier
@tool("save_answer", "Save the customer's answer to one qualifying question.",
      {"key": {"type": "string", "description": "Question key from the playbook"},
       "value": {"type": "string", "description": "The customer's answer"}}, ["key", "value"])
def save_answer(ctx: ToolContext, key: str, value: Any) -> dict:
    q = next((q for q in ctx.pb["questions"] if q["key"] == key), None)
    if q is None:
        return {"saved": False, "error": f"unknown key; valid keys: {[q['key'] for q in ctx.pb['questions']]}"}
    ok, v, err = pbmod.coerce_answer(q, value)
    if not ok:
        return {"saved": False, "error": err, "ask_again": q["ask"]}
    answers = dict(ctx.lead.answers or {})
    answers[key] = v
    ctx.lead.answers = answers
    if key == "city" and not ctx.contact.city:
        ctx.contact.city = str(v)
    if key == "pincode" and not ctx.contact.pincode:
        ctx.contact.pincode = str(v)
    crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "answer_saved", {"key": key, "value": v})

    rule = pbmod.disqualified(ctx.pb, answers)
    if rule:
        answers["_disqualified"] = rule
        ctx.lead.answers = answers
        ctx.lead.score = 0
        crm.set_stage(ctx.s, ctx.lead, "lost", f"disqualified: {rule}")
        crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "disqualified", {"rule": rule})
        return {"saved": True, "disqualified": True,
                "instruction": "Politely explain that this offer is not a fit right now, thank them, and offer help "
                               "with anything else."}
    pending = pbmod.pending_questions(ctx.pb, answers)
    if not pending:
        crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "all_answered", {})
        if ctx.lead.stage in ("new", "engaged", "nurture"):
            crm.set_stage(ctx.s, ctx.lead, "qualified")
        return {"saved": True, "all_answered": True,
                "instruction": "All questions answered. Recommend a product or the next step "
                               f"({ctx.pb['booking_kind'].replace('_', ' ')})."}
    nq = pending[0]
    return {"saved": True, "next_question": {"key": nq["key"], "ask": nq["ask"], "options": nq.get("options")}}


@tool("update_stage", "Move the lead to another stage. Use 'nurture' if the customer wants to buy later, "
                      "'lost' (with reason) if they clearly are not interested.",
      {"stage": {"type": "string", "enum": ["engaged", "qualified", "nurture", "lost"]},
       "reason": {"type": "string"}}, ["stage"])
def update_stage(ctx: ToolContext, stage: str, reason: str | None = None) -> dict:
    if stage not in ("engaged", "qualified", "nurture", "lost"):
        return {"error": "stage not allowed"}
    crm.set_stage(ctx.s, ctx.lead, stage, reason)
    if stage == "nurture":
        crm.schedule_followup(ctx.s, ctx.lead, "nurture", delay=timedelta(days=30))
    return {"ok": True, "stage": stage}


# ================================================================ advisor
@tool("search_catalog", "Search the product catalogue. Returns products with exact prices.",
      {"query": {"type": "string", "description": "Words to match in name, category or specs"},
       "category": {"type": "string"},
       "max_price": {"type": "number", "description": "Only products at or below this price"},
       "limit": {"type": "integer", "default": 5}})
def search_catalog(ctx: ToolContext, query: str = "", category: str | None = None, max_price: float | None = None,
                   limit: int = 5) -> dict:
    where = [Product.active.is_(True)]
    if category:
        where.append(Product.category.ilike(f"%{category}%"))
    if max_price:
        where.append(Product.price <= float(max_price))
    words = [w for w in (query or "").split() if len(w) > 2][:5]
    if words:
        where.append(or_(*[or_(Product.name.ilike(f"%{w}%"), Product.category.ilike(f"%{w}%"),
                               cast(Product.specs, String).ilike(f"%{w}%")) for w in words]))
    rows = Scoped(ctx.s, ctx.tenant.id).all(Product, *where, order_by=Product.price, limit=min(int(limit or 5), 10))
    if not rows and words:  # retry without the text filter
        rows = Scoped(ctx.s, ctx.tenant.id).all(Product, *where[:-1], order_by=Product.price, limit=5)
    return {"products": [{"product_id": p.id, "name": p.name, "category": p.category, "price": float(p.price),
                          "price_text": _money(float(p.price)), "specs": p.specs, "has_brochure": bool(p.brochure_url)}
                         for p in rows],
            "count": len(rows)}


@tool("search_kb", "Search brochures and FAQs for facts to answer a question.",
      {"query": {"type": "string"}}, ["query"])
def search_kb(ctx: ToolContext, query: str) -> dict:
    hits = rag.search(ctx.s, ctx.tenant.id, query, k=4)
    if not hits:
        misses = int(ctx.state("kb_misses", 0)) + 1
        ctx.set_state("kb_misses", misses)
        return {"found": False, "kb_misses": misses,
                "instruction": "No answer in the knowledge base. Say you will check with the team. Do not guess."}
    return {"found": True, "results": [{"source": h["source"], "text": h["text"]} for h in hits]}


@tool("send_brochure", "Send a product's brochure (PDF) to the customer on WhatsApp.",
      {"product_id": {"type": "integer"}}, ["product_id"])
def send_brochure(ctx: ToolContext, product_id: int) -> dict:
    p = Scoped(ctx.s, ctx.tenant.id).get(Product, product_id)
    if not p or not p.brochure_url:
        return {"sent": False, "error": "no brochure for this product"}
    wa.send_message(ctx.s, ctx.tenant, ctx.contact, ctx.conv,
                    media={"kind": "document", "url": p.brochure_url, "filename": f"{p.name}.pdf", "caption": p.name})
    ctx.sent_messages += 1
    crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "brochure_sent", {"product_id": p.id})
    return {"sent": True, "product": p.name}


# ================================================================ finance
def _lenders(ctx: ToolContext) -> list[dict]:
    return (ctx.pb.get("finance") or {}).get("lenders") or []


@tool("calc_emi", "Calculate the monthly EMI for a loan amount.",
      {"principal": {"type": "number"}, "tenure_months": {"type": "integer"},
       "annual_rate": {"type": "number", "description": "Annual interest %, default: partner lender rate"}},
      ["principal", "tenure_months"])
def calc_emi(ctx: ToolContext, principal: float, tenure_months: int, annual_rate: float | None = None) -> dict:
    lenders = _lenders(ctx)
    rate = float(annual_rate) if annual_rate is not None else (lenders[0]["rate"] if lenders else 12.0)
    e = calculators.emi(float(principal), rate, int(tenure_months))
    total = e * int(tenure_months)
    crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "asked_price", {"via": "calc_emi"})
    return {"principal": float(principal), "annual_rate": rate, "tenure_months": int(tenure_months), "emi": e,
            "emi_text": _money(e), "total_payable": round(total), "total_interest": round(total - float(principal))}


@tool("calc_solar_savings", "Estimate rooftop solar system size, cost, PM Surya Ghar subsidy and savings.",
      {"monthly_bill": {"type": "number", "description": "Defaults to the saved answer"},
       "roof_sqft": {"type": "number", "description": "Defaults to the saved answer"}})
def calc_solar_savings(ctx: ToolContext, monthly_bill: float | None = None, roof_sqft: float | None = None) -> dict:
    a = ctx.lead.answers or {}
    bill = monthly_bill or a.get("monthly_bill")
    if not bill:
        return {"error": "need the monthly electricity bill first"}
    roof = roof_sqft or a.get("roof_sqft")
    owns = a.get("owns_property", "yes") != "no"
    r = calculators.solar_savings(float(bill), float(roof) if roof else None, ctx.pb.get("calculator"),
                                  residential=True, owns_property=owns)
    crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "asked_price", {"via": "calc_solar_savings"})
    return r


@tool("create_finance_offer", "Show EMI options from partner lenders for a product or amount. Saves the offers.",
      {"product_id": {"type": "integer"}, "amount": {"type": "number", "description": "Use if no product"},
       "down_payment": {"type": "number", "default": 0}})
def create_finance_offer(ctx: ToolContext, product_id: int | None = None, amount: float | None = None,
                         down_payment: float = 0) -> dict:
    sc = Scoped(ctx.s, ctx.tenant.id)
    if product_id:
        p = sc.get(Product, product_id)
        if not p:
            return {"error": "unknown product"}
        base = float(p.price)
        if ctx.pb["industry"] == "solar":  # finance the post-subsidy amount
            kw = float((p.specs or {}).get("kw", 0) or 0)
            owns = (ctx.lead.answers or {}).get("owns_property", "yes") != "no"
            base -= calculators.solar_subsidy(kw, ctx.pb.get("calculator"), owns) if kw else 0
    elif amount:
        base = float(amount)
    else:
        return {"error": "give product_id or amount"}
    principal = max(0.0, base - float(down_payment or 0))
    offers = []
    for l in _lenders(ctx):
        dp_pct = float(l.get("down_payment_pct", 0))
        p_amt = min(principal * (1 - dp_pct / 100), float(l.get("max_amount", principal)))
        for tenure in (l.get("tenures") or [12, 24, 36])[:3]:
            e = calculators.emi(p_amt, float(l["rate"]), int(tenure))
            sc.add(FinanceOffer(lead_id=ctx.lead.id, lender=l["name"], amount=p_amt, tenure=int(tenure),
                                rate=float(l["rate"]), emi=e))
            offers.append({"lender": l["name"], "loan_amount": round(p_amt), "rate": l["rate"], "tenure_months": tenure,
                           "emi": e, "emi_text": _money(e)})
    if not offers:
        return {"error": "no finance partners configured"}
    crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "action_finance_offer", {"count": len(offers)})
    crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "asked_price", {"via": "finance"})
    return {"amount_financed_basis": round(principal), "offers": offers}


# ================================================================ booking
@tool("list_slots", "List available appointment slots (test ride, site visit or call back).",
      {"days": {"type": "integer", "description": "How many days ahead, default 6"}})
def list_slots(ctx: ToolContext, days: int | None = None) -> dict:
    slots = closing.list_slots(ctx.s, ctx.tenant, days)
    return {"kind": ctx.pb["booking_kind"], "slots": [{"slot": s.isoformat(), "label": closing.fmt_slot(s)} for s in slots[:12]]}


@tool("create_booking", "Book a slot the customer chose. Use the exact 'slot' value from list_slots.",
      {"slot": {"type": "string"}, "kind": {"type": "string", "enum": ["test_ride", "site_visit", "call_back"]},
       "address": {"type": "string"}}, ["slot"])
def create_booking(ctx: ToolContext, slot: str, kind: str | None = None, address: str | None = None) -> dict:
    try:
        when = datetime.fromisoformat(slot)
    except ValueError:
        return {"error": "slot must be one of the ISO values from list_slots"}
    valid = {s.isoformat() for s in closing.list_slots(ctx.s, ctx.tenant, 14)}
    if when.isoformat() not in valid:
        return {"error": "that slot is not available; call list_slots again"}
    kind = kind or ctx.pb["booking_kind"]
    b = Scoped(ctx.s, ctx.tenant.id).add(Booking(lead_id=ctx.lead.id, kind=kind, slot_at=when, address=address,
                                                 status="confirmed"))
    if ctx.lead.stage in ("new", "engaged", "qualified", "nurture"):
        crm.set_stage(ctx.s, ctx.lead, "booked")
    crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "booking_created", {"booking_id": b.id, "kind": kind})
    crm.schedule_followup(ctx.s, ctx.lead, "booking_reminder", due_at=when - timedelta(hours=3),
                          data={"booking_id": b.id})
    wa.notify_team(ctx.s, ctx.tenant, f"New {kind.replace('_', ' ')}: {ctx.contact.name or ctx.contact.phone} "
                                      f"({ctx.contact.phone}) at {closing.fmt_slot(when)}. {address or ''}")
    return {"booked": True, "booking_id": b.id, "kind": kind, "when": closing.fmt_slot(when)}


# ================================================================ closer
@tool("create_quote", "Create a quotation PDF for catalogue products. Prices come from the catalogue.",
      {"items": {"type": "array", "items": {"type": "object", "properties": {
          "product_id": {"type": "integer"}, "qty": {"type": "integer", "default": 1}}, "required": ["product_id"]}}},
      ["items"])
def create_quote(ctx: ToolContext, items: list[dict]) -> dict:
    q = closing.build_quote(ctx.s, ctx.tenant, ctx.lead, items)
    if ctx.tenant.autonomy == "full":
        closing.deliver_quote(ctx.s, ctx.tenant, q)
        ctx.sent_messages += 1
        return {"quote_id": q.id, "total": float(q.total), "total_text": _money(float(q.total)), "status": "sent",
                "instruction": "The quote PDF has been sent. Ask if they have questions or want to proceed."}
    wa.notify_team(ctx.s, ctx.tenant, f"Quote #{q.id} ({_money(float(q.total))}) for {ctx.contact.name or ctx.contact.phone} "
                                      "is waiting for approval in the dashboard.")
    return {"quote_id": q.id, "total": float(q.total), "total_text": _money(float(q.total)), "status": "pending_approval",
            "instruction": "Tell the customer the quote is being prepared and a team member will share it shortly."}


@tool("create_payment_link", "Create a secure payment link (Razorpay). Amount comes from a quote, a product, "
                             "or the weekly rental plan.",
      {"quote_id": {"type": "integer"}, "product_id": {"type": "integer"},
       "rental": {"type": "boolean", "description": "Weekly rental payment (EV rental)"},
       "purpose": {"type": "string"}})
def create_payment_link(ctx: ToolContext, quote_id: int | None = None, product_id: int | None = None,
                        rental: bool = False, purpose: str | None = None) -> dict:
    sc = Scoped(ctx.s, ctx.tenant.id)
    if quote_id:
        q = sc.get(Quote, quote_id)
        if not q or q.lead_id != ctx.lead.id:
            return {"error": "unknown quote"}
        amount, purpose = float(q.total), purpose or f"Quotation #{q.id}"
    elif product_id:
        p = sc.get(Product, product_id)
        if not p:
            return {"error": "unknown product"}
        amount = float(p.price) if not (p.specs or {}).get("booking_amount") else float(p.specs["booking_amount"])
        purpose = purpose or (f"Booking amount: {p.name}" if (p.specs or {}).get("booking_amount") else p.name)
    elif rental and ctx.pb.get("recurring_payment"):
        rp = ctx.pb["recurring_payment"]
        amount, purpose = float(rp["amount"]), rp.get("purpose", "Rental")
    else:
        return {"error": "give quote_id, product_id, or rental=true"}
    pmt = sc.add(Payment(lead_id=ctx.lead.id, amount=amount, purpose=purpose, status="pending_approval"))
    crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "payment_link_created", {"payment_id": pmt.id, "amount": amount})
    if ctx.tenant.autonomy == "full":
        closing.deliver_payment(ctx.s, ctx.tenant, pmt)
        ctx.sent_messages += 1
        return {"payment_id": pmt.id, "amount": amount, "amount_text": _money(amount), "status": "sent",
                "instruction": "The payment link has been sent in a separate message."}
    wa.notify_team(ctx.s, ctx.tenant, f"Payment link {_money(amount)} for {ctx.contact.name or ctx.contact.phone} "
                                      "is waiting for approval.")
    return {"payment_id": pmt.id, "amount": amount, "amount_text": _money(amount), "status": "pending_approval",
            "instruction": "Tell the customer a team member will share the payment link shortly."}


# ================================================================ support
@tool("create_ticket", "Log a service request for an existing customer.",
      {"kind": {"type": "string", "description": "e.g. breakdown, installation, billing, battery, other"},
       "notes": {"type": "string"}}, ["kind", "notes"])
def create_ticket(ctx: ToolContext, kind: str, notes: str) -> dict:
    t = Scoped(ctx.s, ctx.tenant.id).add(Ticket(contact_id=ctx.contact.id, kind=kind[:50], notes=notes, status="open"))
    crm.log_event(ctx.s, ctx.tenant.id, ctx.lead.id, "ticket_created", {"ticket_id": t.id, "kind": kind})
    wa.notify_team(ctx.s, ctx.tenant, f"New service request #{t.id} ({kind}) from {ctx.contact.name or ctx.contact.phone}: {notes[:300]}")
    return {"ticket_id": t.id, "status": "open"}


@tool("request_kyc_document", "Ask the rider to send a KYC document photo. The next image they send is stored "
                              "privately against this document type.",
      {"doc_type": {"type": "string", "description": "e.g. aadhaar, driving_license, selfie"}}, ["doc_type"])
def request_kyc_document(ctx: ToolContext, doc_type: str) -> dict:
    allowed = ctx.pb.get("kyc_documents") or []
    if allowed and doc_type not in allowed:
        return {"error": f"doc_type must be one of {allowed}"}
    ctx.set_state("awaiting_kyc", doc_type)
    received = ctx.state("kyc_received", [])
    return {"awaiting": doc_type, "already_received": received,
            "still_needed": [d for d in allowed if d not in received],
            "instruction": f"Ask the customer to send a clear photo of their {doc_type.replace('_', ' ')}."}


# ================================================================ any role
@tool("handoff_to_human", "Pass the conversation to a human salesperson. Use when the customer asks for a person, "
                          "is upset, or you cannot help.",
      {"reason": {"type": "string"}}, ["reason"])
def handoff_to_human(ctx: ToolContext, reason: str) -> dict:
    closing.handoff(ctx.s, ctx.tenant, ctx.conv, ctx.lead, reason)
    ctx.handed_off = True
    return {"ok": True, "instruction": "A human will take over. Do not send anything else."}


@tool("switch_role", "Switch to another role when the customer's need changes.",
      {"role": {"type": "string", "enum": list(ROLES.keys())}}, ["role"])
def switch_role(ctx: ToolContext, role: str) -> dict:
    if role not in ROLES:
        return {"error": f"unknown role; choose from {list(ROLES)}"}
    ctx.role = role
    ctx.set_state("role", role)
    return {"ok": True, "role": role}
