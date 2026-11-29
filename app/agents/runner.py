"""The tool-calling loop.

load conversation, lead, playbook
pick role from lead stage
repeat up to 6 times:
    reply = llm.chat(system = role prompt + playbook + lead facts, messages = last 20 + summary, tools = role tools)
    if tool calls: run them, add results, continue
    else: send reply on WhatsApp, stop
if no answer after 6 rounds: handoff_to_human
"""
import json
import logging
import re
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app import crm, llm, scoring
from app.agents import playbook as pbmod
from app.agents import roles as rolemod
from app.agents import tools as toolmod
from app.channels import whatsapp as wa
from app.closing import TZ, handoff
from app.db import Scoped
from app.jobs import enqueue
from app.models import Contact, Conversation, Lead, Message, Tenant

log = logging.getLogger("agent")

MAX_ROUNDS = 6
HISTORY = 20

HUMAN_RE = re.compile(r"\b(human|real person|talk to (a |some)?(person|someone|human|executive|agent)|"
                      r"customer care|representative|insaan|kisi se baat)\b", re.I)
ANGRY_RE = re.compile(r"\b(fraud|cheat(ed|ing)?|worst|useless|scam|pathetic|consumer court|angry|bakwas|ghatiya|"
                      r"bewakoof|nonsense)\b", re.I)
PRICE_RE = re.compile(r"\b(price|cost|rate|emi|subsidy|kitna|kitne|kimat|keemat|how much|loan|finance|discount|"
                      r"quotation|quote)\b", re.I)
MONEY_RE = re.compile(
    r"(?:₹|\brs\.?|\binr)\s*([\d,]+(?:\.\d+)?)\s*(lakhs?|lacs?|k|cr|crores?)?\b"
    r"|\b([\d,]+(?:\.\d+)?)\s*(lakhs?|lacs?|crores?|rupees|/-)", re.I)
UNIT = {"lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5, "k": 1e3, "cr": 1e7, "crore": 1e7, "crores": 1e7}


def amounts_in(text: str) -> list[tuple[str, float]]:
    out = []
    for m in MONEY_RE.finditer(text or ""):
        raw = (m.group(1) or m.group(3) or "").replace(",", "")
        if not raw:
            continue
        try:
            num = float(raw)
        except ValueError:
            continue
        unit = (m.group(2) or m.group(4) or "").lower()
        out.append((m.group(0), num * UNIT.get(unit, 1)))
    return out


def plain_numbers(text: str) -> set[float]:
    vals = set()
    for raw in re.findall(r"\d[\d,]*(?:\.\d+)?", text or ""):
        try:
            vals.add(float(raw.replace(",", "")))
        except ValueError:
            pass
    for _, v in amounts_in(text):
        vals.add(v)
    return vals


def unsupported_amounts(text: str, allowed: set[float]) -> list[str]:
    """Rupee amounts in the reply that did not come from a tool (or the customer)."""
    bad = []
    for shown, val in amounts_in(text):
        if not any(abs(val - a) <= max(1.0, 0.01 * abs(a)) for a in allowed):
            bad.append(shown)
    return bad


def build_system_prompt(tenant: Tenant, pb: dict, role: str, lead: Lead, contact: Contact, conv: Conversation) -> str:
    company = tenant.name
    parts = [rolemod.BASE_RULES.format(company=company)]
    parts.append(f"CURRENT ROLE: {role}\n" + rolemod.ROLES[role]["prompt"].format(booking_kind=pb["booking_kind"].replace("_", " ")))
    answers = {k: v for k, v in (lead.answers or {}).items() if not k.startswith("_")}
    pending = pbmod.pending_questions(pb, lead.answers or {})
    qs = "\n".join(f"- {q['key']}: \"{q['ask']}\"" + (f" options={q['options']}" if q.get("options") else "")
                   + (" [answered]" if q["key"] in answers else "") for q in pb["questions"])
    parts.append(f"INDUSTRY: {pb['industry']}. Next step to book: {pb['booking_kind'].replace('_', ' ')}.\n"
                 f"Topics the knowledge base covers: {pb.get('faq_hint', '')}\n"
                 f"QUALIFYING QUESTIONS (keys for save_answer):\n{qs}\n"
                 f"Next pending question: {pending[0]['ask'] if pending else 'none - all answered'}")
    parts.append("LEAD FACTS:\n" + json.dumps({
        "name": contact.name, "city": contact.city, "pincode": contact.pincode, "stage": lead.stage,
        "score": lead.score, "source": lead.source, "answers": answers}, ensure_ascii=False, default=str))
    if conv.summary:
        parts.append(f"EARLIER CONVERSATION SUMMARY:\n{conv.summary}")
    if not (conv.state or {}).get("greeted"):
        parts.append("This is your first reply to this customer. Start with this greeting, then continue: "
                     + pb["greeting"].format(company=company))
    parts.append(f"Now: {datetime.now(TZ):%A %d %B %Y, %I:%M %p} IST. Autonomy: {tenant.autonomy}.")
    return "\n\n".join(parts)


def build_history(s: Session, tenant_id: int, conv: Conversation) -> list[dict]:
    msgs = Scoped(s, tenant_id).all(Message, Message.conversation_id == conv.id, order_by=Message.id.desc(),
                                    limit=HISTORY)
    out = []
    for m in reversed(msgs):
        if not m.body:
            continue
        if m.direction == "in":
            body = m.body if m.type in ("text", "button", "interactive", "location") else f"[sent a {m.type}] {m.body or ''}"
            out.append({"role": "user", "content": body})
        else:
            who = "" if m.sent_by in ("ai", "system") else f"[{m.sent_by}] "
            out.append({"role": "assistant", "content": who + m.body})
    # chat APIs expect the last message to be from the user
    while out and out[-1]["role"] == "assistant":
        out.pop()
    return out


def run_agent(s: Session, tenant_id: int, conversation_id: int) -> str | None:
    sc = Scoped(s, tenant_id)
    conv = sc.get(Conversation, conversation_id)
    if conv is None or conv.mode != "ai":
        return None
    tenant = s.get(Tenant, tenant_id)
    contact = conv.contact
    lead = crm.get_open_lead(s, tenant_id, contact.id)
    if lead is None:
        lead, _ = crm.get_or_create_lead(s, tenant_id, contact)

    last_in = sc.first(Message, Message.conversation_id == conv.id, Message.direction == "in", order_by=Message.id.desc())
    last_out = sc.first(Message, Message.conversation_id == conv.id, Message.direction == "out",
                        Message.sent_by == "ai", order_by=Message.id.desc())
    if last_in is None or (last_out and last_out.id > last_in.id):
        return None  # nothing new to answer
    if not wa.in_window(conv):
        return None

    conv.unread = 0
    pb = pbmod.for_tenant(tenant)
    text_in = last_in.body or ""

    # Guard rails that do not need the model
    if HUMAN_RE.search(text_in):
        handoff(s, tenant, conv, lead, "customer asked for a person")
        return None
    if ANGRY_RE.search(text_in):
        handoff(s, tenant, conv, lead, "customer seems upset")
        return None
    if PRICE_RE.search(text_in):
        crm.log_event(s, tenant_id, lead.id, "asked_price", {"text": text_in[:200]})

    role = rolemod.role_for(lead.stage, len(pbmod.pending_questions(pb, lead.answers or {})),
                            (conv.state or {}).get("role"))
    ctx = toolmod.ToolContext(s=s, tenant=tenant, contact=contact, lead=lead, conv=conv, pb=pb, role=role)

    # Amounts the reply may mention: earlier tool outputs, the customer's own numbers, and saved answers
    ctx.numbers.update(float(x) for x in (conv.state or {}).get("quoted_numbers", []))
    for m in sc.all(Message, Message.conversation_id == conv.id, Message.direction == "in",
                    order_by=Message.id.desc(), limit=HISTORY):
        ctx.numbers |= plain_numbers(m.body or "")
    toolmod._collect_numbers({k: v for k, v in (lead.answers or {}).items()}, ctx.numbers)

    history = build_history(s, tenant_id, conv)
    scratch: list[dict] = []
    reply_text: str | None = None
    corrected = False

    for _ in range(MAX_ROUNDS):
        ctx.allowed = rolemod.tools_for(ctx.role, pb.get("tools") or [])
        system = build_system_prompt(tenant, pb, ctx.role, lead, contact, conv)
        reply = llm.chat([{"role": "system", "content": system}] + history + scratch,
                         tools=toolmod.specs(ctx.allowed))
        if reply.tool_calls:
            scratch.append(reply.raw_message)
            for call in reply.tool_calls:
                result = toolmod.execute(ctx, call.name, call.arguments)
                scratch.append({"role": "tool", "tool_call_id": call.id,
                                "content": json.dumps(result, ensure_ascii=False, default=str)})
            if ctx.handed_off:
                break
            continue

        text = (reply.content or "").strip()
        if not text:
            continue
        bad = unsupported_amounts(text, ctx.numbers)
        if bad and not corrected:
            corrected = True
            scratch.append({"role": "assistant", "content": text})
            scratch.append({"role": "user", "content": (
                f"[system check] Your reply mentions amounts {bad} that did not come from a tool. "
                "Call the right tool to get exact figures, or rewrite the reply without those amounts.")})
            continue
        if bad:
            handoff(s, tenant, conv, lead, f"agent could not support amounts {bad}")
            return None
        reply_text = text
        break

    if ctx.handed_off:
        return None
    if reply_text is None:
        handoff(s, tenant, conv, lead, f"no answer after {MAX_ROUNDS} rounds")
        return None

    # First message must say it is an AI assistant
    st = dict(conv.state or {})
    if not st.get("greeted"):
        greeting = pb["greeting"].format(company=tenant.name)
        if not re.search(r"\bAI\b", reply_text):
            reply_text = f"{greeting}\n\n{reply_text}"
        st["greeted"] = True
    quoted = set(st.get("quoted_numbers", [])) | {v for _, v in amounts_in(reply_text)}
    st["quoted_numbers"] = sorted(quoted)[-60:]
    conv.state = st

    wa.send_message(s, tenant, contact, conv, text=reply_text, sent_by="ai")
    crm.log_event(s, tenant_id, lead.id, "ai_replied", {"role": ctx.role})

    # After-turn checks
    scoring.score_lead(s, lead, tenant, pb)
    threshold = int(tenant.setting("handoff_score", pb.get("handoff_score", 70)))
    if int((conv.state or {}).get("kb_misses", 0)) >= 2:
        handoff(s, tenant, conv, lead, "question outside the knowledge base twice")
    elif lead.score >= threshold and lead.stage not in ("won", "lost", "handed_off"):
        handoff(s, tenant, conv, lead, f"hot lead (score {lead.score})")
    elif lead.stage not in ("won", "lost"):
        crm.schedule_followup(s, lead, "nudge", delay=timedelta(hours=20), data={"attempt": 1})

    n_msgs = sc.count(Message, Message.conversation_id == conv.id)
    if n_msgs - int((conv.state or {}).get("summarized_upto", 0)) > 30:
        enqueue(s, "summarize", {"conversation_id": conv.id}, tenant_id=tenant_id, dedupe_key=f"summarize:{conv.id}")
    return reply_text


def summarize_conversation(s: Session, tenant_id: int, conversation_id: int) -> None:
    sc = Scoped(s, tenant_id)
    conv = sc.get(Conversation, conversation_id)
    if not conv:
        return
    msgs = sc.all(Message, Message.conversation_id == conv.id, order_by=Message.id)
    older = msgs[:-HISTORY]
    if not older:
        return
    transcript = "\n".join(f"{'Customer' if m.direction == 'in' else 'Kavya'}: {m.body}" for m in older if m.body)
    conv.summary = llm.complete(
        "Summarise this sales conversation in under 120 words: customer needs, answers, products discussed, "
        "objections and agreed next steps. Copy any amounts exactly; do not invent any.",
        (f"Previous summary: {conv.summary}\n\n" if conv.summary else "") + transcript[-12000:])
    st = dict(conv.state or {})
    st["summarized_upto"] = len(msgs)
    conv.state = st
