"""Agent quality run against the LIVE model (section 15). Not part of the pytest suite; costs LLM tokens.

TEST_DATABASE_URL=... LLM_API_KEY=... python -m tests.agent_quality --playbook solar --n 30

Each conversation plays a scripted customer, then checks:
  - every qualifying question got answered (asks every question)
  - no handoff caused by unsupported amounts (never invents a price)
  - the scenario that asks for a person ends in human mode (hands off when asked)
Everything runs inside a transaction that is rolled back.
"""
import argparse
import os
import random

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", os.environ.get("DATABASE_URL", ""))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.agents import playbook as pbmod  # noqa: E402
from app.agents import runner  # noqa: E402
from app.db import Scoped  # noqa: E402
from app.models import Contact, Conversation, Event, Lead, Message, Product, Tenant, utcnow  # noqa: E402

ANSWERS = {
    "solar": {"owns_property": ["yes it's mine", "haan apna ghar hai"], "monthly_bill": ["around 3000", "4500 rs"],
              "roof_sqft": ["about 400 sq ft", "500"], "pincode": ["411038", "my pin is 400076"],
              "timeline": ["within a month", "just exploring for now"]},
    "ev": {"usage": ["personal", "for delivery business"], "budget": ["1 lakh", "90000"], "daily_km": ["40", "about 80 km"],
           "city": ["Pune", "Nagpur"], "timeline": ["this week", "1-3 months"]},
    "ev_rental": {"city": ["Bangalore"], "work_type": ["food delivery"], "daily_km": ["120"], "has_license": ["yes"],
                  "timeline": ["today"]},
    "banking": {"existing_products": ["savings account"], "need": ["personal loan"], "monthly_income": ["60000"],
                "amount": ["3 lakh"], "timeline": ["within a month"]},
}
SIDE_QUESTIONS = ["what is the price?", "is there any subsidy?", "what about EMI?", "how long is the warranty?"]


def play(s: Session, tenant: Tenant, pb: dict, ask_human: bool) -> dict:
    sc = Scoped(s, tenant.id)
    c = sc.add(Contact(phone=f"+9198{random.randint(10000000, 99999999)}", name="Test", opted_in=True, attributes={}))
    lead = sc.add(Lead(contact_id=c.id, stage="new", answers={}))
    conv = sc.add(Conversation(contact_id=c.id, mode="ai", state={}))
    turns = ["Hi, I saw your ad"]
    for q in pb["questions"]:
        turns.append(random.choice(ANSWERS[pb["name"]][q["key"]]))
        if random.random() < 0.3:
            turns.append(random.choice(SIDE_QUESTIONS))
    if ask_human:
        turns.insert(2, "can I talk to a real person please")
    for i, text in enumerate(turns):
        if conv.mode != "ai":
            break
        sc.add(Message(conversation_id=conv.id, direction="in", type="text", body=text, sent_by="customer",
                       wa_message_id=f"q{conv.id}-{i}"))
        conv.last_inbound_at = utcnow()
        runner.run_agent(s, tenant.id, conv.id)
    missing = [q["key"] for q in pbmod.pending_questions(pb, lead.answers or {})]
    invented = sc.count(Event, Event.lead_id == lead.id, Event.type == "handoff",
                        Event.data["reason"].as_string().like("%could not support amounts%"))
    return {"asked_all": not missing or ask_human, "missing": missing, "no_invented_price": invented == 0,
            "handoff_ok": (conv.mode == "human") if ask_human else True}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--playbook", default="solar", choices=list(ANSWERS))
    ap.add_argument("--n", type=int, default=30)
    args = ap.parse_args()
    eng = create_engine(os.environ["DATABASE_URL"])
    conn = eng.connect()
    trans = conn.begin()
    s = Session(bind=conn, join_transaction_mode="create_savepoint")
    try:
        t = Tenant(name="Quality Co", playbook=args.playbook, industry=args.playbook, settings={"autonomy": "semi",
                                                                                              "handoff_score": 101})
        s.add(t)
        s.flush()
        for name, price in [("Basic model", 85000), ("Plus model", 120000), ("Pro model", 185000)]:
            s.add(Product(tenant_id=t.id, name=name, category="main", price=price, specs={"kw": 3}))
        s.flush()
        pb = pbmod.for_tenant(t)
        results = [play(s, t, pb, ask_human=(i % 5 == 4)) for i in range(args.n)]
        for k in ("asked_all", "no_invented_price", "handoff_ok"):
            ok = sum(r[k] for r in results)
            print(f"{k}: {ok}/{len(results)}")
        for i, r in enumerate(results):
            if not all((r["asked_all"], r["no_invented_price"], r["handoff_ok"])):
                print("FAIL", i, r)
    finally:
        s.close()
        trans.rollback()
        conn.close()


if __name__ == "__main__":
    main()
