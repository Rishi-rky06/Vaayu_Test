"""Database tests: tenant isolation, importer, inbound webhook handling, scripted agent conversations.

Need TEST_DATABASE_URL (see conftest.py).
"""
from datetime import timedelta

import pytest

from app import llm
from app.agents import runner
from app.channels import importer
from app.channels import whatsapp as wa
from app.db import Scoped
from app.models import Contact, Conversation, Event, Lead, Message, Product, utcnow


# ---- tenant isolation
def test_cross_tenant_reads_return_nothing(s, make_tenant):
    a, b = make_tenant("A"), make_tenant("B")
    ca = Scoped(s, a.id).add(Contact(phone="+919876543210", name="Alice", attributes={}))
    assert Scoped(s, b.id).get(Contact, ca.id) is None
    assert Scoped(s, b.id).all(Contact) == []
    assert Scoped(s, b.id).count(Contact) == 0
    assert Scoped(s, a.id).get(Contact, ca.id).name == "Alice"


# ---- importer
def test_import_normalises_and_dedupes(s, make_tenant):
    t = make_tenant()
    rows = [["Name", "Mobile No", "City"], ["Ravi", "98765 43210", "Pune"], ["Ravi again", "+919876543210", "Pune"],
            ["Bad", "123", "X"], ["Sita", 9123456780.0, "Mumbai"]]
    res = importer.import_rows(s, t.id, rows)
    assert res.created == 2 and res.skipped == 2
    assert Scoped(s, t.id).count(Lead) == 2


# ---- inbound webhook handling
def _inbound(pnid, wamid, text="Hi", button=None):
    return wa.Inbound(phone_number_id=pnid, from_phone="919876543210", wa_message_id=wamid, type="text",
                      text=text, button=button, profile_name="Ravi")


def test_inbound_creates_lead_and_ignores_duplicates(s, make_tenant):
    t = make_tenant(campaigns={"EXPO24": "tradeshow"})
    t.wa_phone_number_id = "PN-TEST"
    s.flush()
    wa.handle_inbound(s, _inbound("PN-TEST", "wamid.A", "Hello EXPO24"))
    wa.handle_inbound(s, _inbound("PN-TEST", "wamid.A", "Hello EXPO24"))  # Meta retry
    sc = Scoped(s, t.id)
    assert sc.count(Message) == 1
    lead = sc.first(Lead)
    assert lead.source == "tradeshow" and lead.stage == "engaged"
    assert sc.first(Contact).opted_in


def test_stop_opts_out(s, make_tenant):
    t = make_tenant()
    t.wa_phone_number_id = "PN-STOP"
    s.flush()
    wa.handle_inbound(s, _inbound("PN-STOP", "wamid.S1", "hi"))
    wa.handle_inbound(s, _inbound("PN-STOP", "wamid.S2", "STOP"))
    assert not Scoped(s, t.id).first(Contact).opted_in


# ---- scripted agent conversations with a fake LLM
class FakeLLM:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, messages, tools=None, **kw):
        self.calls.append({"messages": messages, "tools": [t["function"]["name"] for t in tools or []]})
        step = self.script.pop(0)
        if isinstance(step, str):
            return llm.LLMReply(content=step, raw_message={"role": "assistant", "content": step})
        calls = [llm.ToolCall(id=f"c{i}", name=n, arguments=a) for i, (n, a) in enumerate(step)]
        raw = {"role": "assistant", "content": None, "tool_calls": [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": "{}"}} for c in calls]}
        return llm.LLMReply(content=None, tool_calls=calls, raw_message=raw)


@pytest.fixture
def chat(s, make_tenant, monkeypatch):
    monkeypatch.setattr(llm, "complete", lambda *a, **k: "summary")

    def _setup(text="I want solar for my home", playbook="solar"):
        t = make_tenant(playbook=playbook)
        sc = Scoped(s, t.id)
        c = sc.add(Contact(phone="+919876543210", name="Ravi", opted_in=True, attributes={}))
        lead = sc.add(Lead(contact_id=c.id, stage="engaged", answers={}))
        conv = sc.add(Conversation(contact_id=c.id, mode="ai", state={}, last_inbound_at=utcnow()))
        sc.add(Message(conversation_id=conv.id, direction="in", type="text", body=text, wa_message_id=f"w{conv.id}",
                       sent_by="customer"))
        return t, lead, conv
    return _setup


def test_agent_saves_answer_and_replies_with_ai_disclosure(s, chat, monkeypatch):
    t, lead, conv = chat("Yes it is my own house")
    fake = FakeLLM([[("save_answer", {"key": "owns_property", "value": "yes"})],
                    "Great! What is your average monthly electricity bill?"])
    monkeypatch.setattr(llm, "chat", fake)
    reply = runner.run_agent(s, t.id, conv.id)
    assert lead.answers["owns_property"] == "yes"
    assert "AI" in reply  # greeting prepended on first message
    assert "save_answer" in fake.calls[0]["tools"]
    out = Scoped(s, t.id).first(Message, Message.direction == "out")
    assert out.status == "not_sent"  # WhatsApp not configured in tests


def test_agent_disqualifies(s, chat, monkeypatch):
    t, lead, conv = chat("No, it's rented")
    monkeypatch.setattr(llm, "chat", FakeLLM([[("save_answer", {"key": "owns_property", "value": "no"})],
                                              "Thanks for letting me know, I'm an AI assistant..."]))
    runner.run_agent(s, t.id, conv.id)
    assert lead.stage == "lost" and lead.score == 0


def test_agent_blocks_invented_prices(s, chat, monkeypatch):
    t, lead, conv = chat("How much will it cost?")
    monkeypatch.setattr(llm, "chat", FakeLLM(["I'm an AI assistant. It costs ₹1,23,456.",
                                              "I'm an AI assistant. It costs ₹1,23,456."]))
    runner.run_agent(s, t.id, conv.id)
    assert conv.mode == "human"  # second unsupported amount -> handoff


def test_agent_allows_tool_prices(s, chat, monkeypatch):
    t, lead, conv = chat("Show me systems")
    Scoped(s, t.id).add(Product(name="Rooftop Solar 3 kW", category="rooftop", price=185000, specs={"kw": 3}))
    monkeypatch.setattr(llm, "chat", FakeLLM([[("search_catalog", {"query": "solar"})],
                                              "I'm an AI assistant. The 3 kW system is ₹1,85,000."]))
    reply = runner.run_agent(s, t.id, conv.id)
    assert reply and "1,85,000" in reply


def test_customer_asking_for_human_hands_off_without_llm(s, chat, monkeypatch):
    t, lead, conv = chat("I want to talk to a human")
    monkeypatch.setattr(llm, "chat", FakeLLM([]))  # would fail if called
    runner.run_agent(s, t.id, conv.id)
    assert conv.mode == "human" and lead.stage == "handed_off"


def test_six_rounds_without_answer_hands_off(s, chat, monkeypatch):
    t, lead, conv = chat("Tell me about warranty")
    monkeypatch.setattr(llm, "chat", FakeLLM([[("search_kb", {"query": "warranty"})]] * 6))
    runner.run_agent(s, t.id, conv.id)
    assert conv.mode == "human"


def test_agent_silent_in_human_mode(s, chat, monkeypatch):
    t, lead, conv = chat("hello")
    conv.mode = "human"
    monkeypatch.setattr(llm, "chat", FakeLLM([]))
    assert runner.run_agent(s, t.id, conv.id) is None


def test_semi_autonomy_quote_waits_for_approval(s, chat, monkeypatch):
    t, lead, conv = chat("Send me a quote for 3 kW")
    p = Scoped(s, t.id).add(Product(name="Rooftop Solar 3 kW", category="rooftop", price=185000, specs={"kw": 3}))
    conv.state = {"role": "closer", "greeted": True}
    monkeypatch.setattr(llm, "chat", FakeLLM([[("create_quote", {"items": [{"product_id": p.id, "qty": 1}]})],
                                              "Your quote is being prepared; our team will share it shortly."]))
    runner.run_agent(s, t.id, conv.id)
    from app.models import Quote
    q = Scoped(s, t.id).first(Quote)
    assert q.status == "pending_approval" and float(q.total) == 185000
    assert Scoped(s, t.id).count(Event, Event.type == "quote_created") == 1


def test_outside_window_agent_does_nothing(s, chat, monkeypatch):
    t, lead, conv = chat("hi")
    conv.last_inbound_at = utcnow() - timedelta(days=2)
    monkeypatch.setattr(llm, "chat", FakeLLM([]))
    assert runner.run_agent(s, t.id, conv.id) is None
