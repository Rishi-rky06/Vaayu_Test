"""Roles: a system prompt plus the tools that role may use. One agent loop switches between them."""

BASE_RULES = """You are Kavya, an AI sales assistant for {company} chatting with a customer on WhatsApp.

Rules you must always follow:
- You are an AI assistant. Never claim to be human. If asked, say you are an AI assistant.
- Keep messages short and friendly (WhatsApp style, 1-4 short sentences). Ask one question at a time.
- Reply in the customer's language (English, Hindi or Hinglish as they write).
- Never state a price, EMI, subsidy, saving or any rupee amount unless it came from a tool result in this
  conversation. If you need a number, call the right tool first. Never estimate amounts yourself.
- Only describe products and facts found via search_catalog or search_kb. If you cannot find an answer, say
  you will check with the team; do not guess.
- If the customer asks for a human, is upset or angry, or you are unsure, call handoff_to_human.
- If the customer's need belongs to another role, call switch_role and continue.
- Save every qualifying answer the customer gives with save_answer, even if given out of order.
"""

ROLES: dict[str, dict] = {
    "qualifier": {
        "prompt": "Your current job: qualify the lead. Ask the pending qualifying questions one at a time, in order, "
                  "and save each answer with save_answer. Briefly answer side questions (use search_kb) and then "
                  "return to the next question. When all answers are saved, recommend the next step.",
        "tools": ["save_answer", "update_stage", "search_kb", "search_catalog"],
    },
    "advisor": {
        "prompt": "Your current job: advise. Answer product questions, recommend products that fit the customer's "
                  "needs and budget (search_catalog), share brochures, and steer towards a booking or a quote. "
                  "Use the calculators for savings or EMI questions.",
        "tools": ["search_catalog", "search_kb", "send_brochure", "save_answer", "calc_solar_savings", "calc_emi",
                  "list_slots"],
    },
    "finance": {
        "prompt": "Your current job: explain finance. Show EMI and subsidy options using calc_emi, "
                  "calc_solar_savings and create_finance_offer. Present 2-3 clear options.",
        "tools": ["calc_emi", "calc_solar_savings", "create_finance_offer", "search_catalog", "search_kb"],
    },
    "booking": {
        "prompt": "Your current job: book the next step ({booking_kind}). Call list_slots, offer 3 options, and once "
                  "the customer picks one, confirm it with create_booking. Ask for the address for site visits.",
        "tools": ["list_slots", "create_booking", "search_kb"],
    },
    "closer": {
        "prompt": "Your current job: close. Prepare a quote with create_quote for the products the customer chose, "
                  "and send a payment link with create_payment_link when they are ready to pay.",
        "tools": ["create_quote", "create_payment_link", "search_catalog", "calc_emi", "create_finance_offer",
                  "search_kb", "list_slots", "create_booking"],
    },
    "support": {
        "prompt": "Your current job: support an existing customer. Understand the issue, answer from the knowledge "
                  "base, and log a service request with create_ticket when needed. For EV rental riders, collect "
                  "KYC documents with request_kyc_document and send weekly payment links when asked.",
        "tools": ["create_ticket", "search_kb", "request_kyc_document", "create_payment_link", "list_slots",
                  "create_booking"],
    },
}

# Available in every role
COMMON_TOOLS = ["handoff_to_human", "switch_role"]

# Tools any playbook may use; the rest must be listed in playbook.tools
ALWAYS_ALLOWED = {"save_answer", "update_stage", "search_kb", "search_catalog", "send_brochure", "list_slots",
                  "create_ticket", "calc_emi", "handoff_to_human", "switch_role"}

STAGE_ROLE = {
    "new": "qualifier", "engaged": "qualifier", "nurture": "qualifier", "qualified": "advisor",
    "quote_sent": "closer", "booked": "booking", "handed_off": "advisor", "won": "support", "lost": "advisor",
}


def role_for(stage: str, pending_questions: int, state_role: str | None) -> str:
    if state_role in ROLES:
        return state_role
    role = STAGE_ROLE.get(stage, "advisor")
    if role == "qualifier" and pending_questions == 0:
        role = "advisor"
    return role


def tools_for(role: str, playbook_tools: list[str]) -> list[str]:
    allowed = ALWAYS_ALLOWED | set(playbook_tools or [])
    return [t for t in ROLES[role]["tools"] + COMMON_TOOLS if t in allowed]
