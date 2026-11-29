# Kavya Clone — an AI Worker for Lead-to-Revenue (modelled on Vaayushop AI)

A build plan and architecture for a product equivalent to **Vaayu / Vaayushop AI** (Sociotrade Pvt Ltd, Pune): AI workers that take a lead from first contact to revenue over WhatsApp, with a built-in CRM, plus a small "decision intelligence" model.

> **Honesty note.** Vaayu's internals are not public. Features and channels here are taken from their site, blog and press. The code structure, database and model design are a reconstruction: the simplest design that reproduces the behaviour they describe. Section 2 separates the two.

## 1. What the product is

Vaayu sells "AI Workers for High-Impact Decisions". The first and main one is **Kavya**, an "AI Employee" that:

1. Receives every lead from every channel into one CRM.
2. Replies on WhatsApp within seconds, at any hour.
3. Asks qualifying questions, answers product questions, and shares brochures, quotes and finance (EMI) options.
4. Books the next step (test ride, site inspection, call back).
5. Scores the lead and hands the hot ones to a human with a summary.
6. Keeps following up with the rest through scheduled broadcasts.
7. Reports what is helping or hurting sales.

Customers are solar OEMs and installers (EPCs), EV makers and dealers, EV rental fleets, and banks (cross-sell). Pricing reported in press: **about ₹2 lakh per year per deployment**, sold by demo, not self-serve.

Their headline numbers (self-reported): pre-sales qualification from 1–21 days down to 3 minutes, 3,000 → 300,000 customers handled per month, cost per customer ₹15 → ₹5, up to 28% lead conversion.

## 2. What is confirmed and what is inferred

| Area | Confirmed from public sources | Inferred in this design |
|---|---|---|
| Main channel | WhatsApp Business. The site's chat widget is a `wa.me` link named "Kaavya" | Direct use of Meta's WhatsApp Cloud API (no middleman provider) |
| Lead sources | Excel upload of old contacts, IndiaMART, LinkedIn, Apollo, tradeshows, pamphlets, Meta and Google ads | QR code → WhatsApp link for tradeshows and pamphlets; IndiaMART pull API |
| Broadcasts | Personalised WhatsApp broadcast with buttons: **Interested**, **Buy Now**, **Request Call Back**, **Share Quote**; scheduled monthly nurture | Implemented as approved WhatsApp templates |
| AI conversation | Answers questions, asks budget / need / timeline, guides through options, then notifies the team to close | One tool-calling LLM loop with role prompts |
| CRM | Contacts, history, lead scoring (engagement, intent, fit), segmentation, funnel analytics, automated follow-ups | Tables and scoring formula in sections 6 and 8 |
| Automotive / EV | Dealer onboarding, instant quotes, pre-approved finance offers, rider management | Playbook config per industry |
| EV rental | Rider KYC over WhatsApp, automated payment collection, profitability dashboards | Payment links plus reminder jobs |
| Solar | Filters: property ownership, roof size, electricity bill, subsidy eligibility; savings calculator; subsidy checker | Calculator tool with config values |
| Integrations | WhatsApp Business, Google Sheets, CRMs, ERPs, payment gateways, dealer management systems | Webhooks plus Sheets export; Razorpay for payment links |
| "Multi-agent" | "Semi and fully autonomous multi-agent systems"; 2023 patent on a multi-agent lending-rate negotiator | Agents are prompt-and-tool sets inside one loop, not separate services |
| Models | DeepSeek is the only LLM they name. They favour "small reasoning models" over frontier LLMs | LLM behind one wrapper, provider set by an environment variable |
| Decision intelligence | A small action-conditioned "world model" (a few hundred thousand to 1M parameters), JEPA-style, trained on-premises; benchmarked on default, churn, cross-sell, cash flow | Architecture in section 10 |
| Deployment | On-premises for banks ("Sovereign, On-premises, Proprietary") | Docker Compose on one machine, same for cloud and on-prem |
| Their website | Static HTML pages, a WordPress blog, Calendly for demos | Not rebuilt here |
| Voice calls, multi-language, live dashboards | Listed by Vaayu as **roadmap**, not shipped | Left out of the first version; see section 13 |

## 3. Tech stack

One language, one database, one server.

| Need | Choice | Why |
|---|---|---|
| Language | Python 3.12 | Same language for the web app, the agent and the model |
| Web app and API | FastAPI | Webhooks, JSON API and server-rendered pages in one process |
| Dashboard | Jinja2 templates + HTMX | No separate frontend build; the inbox updates with a few HTML attributes |
| Database | PostgreSQL 16 + `pgvector` | Business data, the job queue and document search all in one place |
| Database access | SQLAlchemy 2 + Alembic | Standard models and migrations |
| Background jobs | One worker process polling a `jobs` table (`FOR UPDATE SKIP LOCKED`) | No Redis or Celery to run. Upgrade when one worker cannot keep up |
| WhatsApp | Meta WhatsApp Cloud API over `httpx` | Free to connect, no provider markup |
| LLM | Any tool-calling chat model through `llm.py` | DeepSeek matches Vaayu; swapping provider is one variable |
| Document search | Embeddings stored in `pgvector` | Product catalogues are small; no vector database needed |
| Payments | Razorpay payment links | Standard in India, supports UPI |
| Decision model | PyTorch, CPU only | The model is under 1M parameters |
| Lead scoring | Rules first, then scikit-learn logistic regression | Works from day one with no training data |
| Login | Session cookie, passwords hashed with Argon2 | Dashboard is internal; no OAuth needed yet |
| Deploy | Docker Compose on one VM (AWS Mumbai) behind Caddy | Same file runs on a bank's own server |
| Tests | pytest | |

Left out on purpose: Kubernetes, microservices, Kafka, Redis, a React app, LangChain or other agent frameworks, a separate vector database.

## 4. System architecture

```mermaid
flowchart LR
  subgraph Sources
    WA[WhatsApp user]
    IM[IndiaMART]
    XL[Excel / Sheets upload]
    QR[QR code: tradeshow, pamphlet, ad]
    WEB[Website chat link]
  end

  subgraph App["FastAPI app (one process)"]
    WH[Webhook endpoints]
    API[Dashboard pages + JSON API]
  end

  subgraph Worker["Worker (one process)"]
    AG[Agent runner]
    BR[Broadcast sender]
    FU[Follow-up scheduler]
    PL[IndiaMART poller]
    SC[Lead scorer]
  end

  DB[(PostgreSQL + pgvector)]
  LLM[LLM API]
  META[WhatsApp Cloud API]
  PAY[Razorpay]
  DI[Decision model]

  WA --> META --> WH
  QR --> WA
  WEB --> WA
  XL --> API
  IM --> PL
  WH --> DB
  API --> DB
  DB --> Worker
  AG --> LLM
  AG --> META
  BR --> META
  AG --> PAY
  SC --> DI
  Worker --> DB
  Staff[Sales team] --> API
```

**How a message flows**

1. A customer sends a WhatsApp message. Meta posts it to `/webhooks/whatsapp`.
2. The app checks the signature, saves the message, adds an `agent_reply` job, and returns `200` straight away. Meta retries slow webhooks, so no AI work happens here.
3. The worker picks up the job, loads the conversation and the tenant's playbook, and runs the agent.
4. The agent calls tools (search the catalogue, save an answer, make a quote, book a slot) and writes a reply.
5. The reply goes out through the WhatsApp API. The lead's stage and score are updated.
6. If the lead is hot, or the agent is unsure, the conversation is flagged for a human and the team is notified on WhatsApp.

## 5. Repository layout

```
app/
  main.py            FastAPI app, mounts all routes
  config.py          Settings from environment variables
  db.py              Engine, session, tenant-scoped query helper
  models.py          All tables
  llm.py             chat(messages, tools) for any provider
  rag.py             Split, embed and search documents
  scoring.py         Lead score: rules, then logistic regression
  jobs.py            enqueue() and the worker loop
  channels/
    whatsapp.py      Verify webhook, parse inbound, send text / template / media / buttons
    indiamart.py     Pull new leads every few minutes
    importer.py      Excel / CSV / Google Sheets upload
  agents/
    runner.py        The tool-calling loop
    roles.py         Role prompts: qualifier, advisor, finance, booking, support
    tools.py         Functions the agent may call
    playbooks/       One YAML per industry: solar.yaml, ev.yaml, ev_rental.yaml, banking.yaml
  dashboard/
    routes.py        Inbox, leads, broadcasts, catalogue, analytics, settings
    templates/
  decision/
    world_model.py   Encoder, predictor, outcome heads
    train.py
    simulate.py      Compare candidate actions
migrations/
tests/
docker-compose.yml
Caddyfile
.env.example
```

## 6. Data model

Every table carries `tenant_id` (one tenant = one client company). All reads go through one helper in `db.py` that adds the tenant filter, so one client can never see another's data.

| Table | Key fields | Purpose |
|---|---|---|
| `tenants` | name, industry, playbook, wa_phone_number_id, wa_token (encrypted), settings | A client company |
| `users` | email, password_hash, role (`admin`, `agent`, `dealer`) | Dashboard logins |
| `contacts` | phone (E.164, unique per tenant), name, city, pincode, language, opted_in, source | A person |
| `leads` | contact_id, stage, score, owner_user_id, dealer_id, answers (JSON), source, lost_reason | A sales opportunity |
| `conversations` | contact_id, mode (`ai`, `human`), last_inbound_at, summary | One chat thread |
| `messages` | conversation_id, direction, wa_message_id (unique), type, body, status, sent_by | Every message in or out |
| `products` | name, category, price, specs (JSON), brochure_url | Catalogue |
| `kb_chunks` | source, text, embedding (vector) | Searchable brochure and FAQ text |
| `templates` | wa_name, language, body, buttons, approval_status | WhatsApp-approved message templates |
| `broadcasts` | template_id, segment (JSON filter), scheduled_at, status | A campaign |
| `broadcast_recipients` | broadcast_id, contact_id, status, button_clicked | Per-person delivery and response |
| `followups` | lead_id, due_at, kind, done | Scheduled nudges |
| `bookings` | lead_id, kind (`test_ride`, `site_visit`, `call_back`), slot_at, status | Appointments |
| `quotes` | lead_id, items (JSON), total, pdf_url | Quotes sent |
| `finance_offers` | lead_id, lender, amount, tenure, rate, emi | EMI options shown |
| `payments` | lead_id, amount, link_url, status, due_at | Payment links and collections |
| `dealers` | name, region, phone | Dealer / partner network |
| `tickets` | contact_id, kind, status, notes | Service requests |
| `events` | lead_id, type, data (JSON), at | Append-only history; feeds analytics and the model |
| `jobs` | kind, payload, run_at, attempts, status | Background work queue |

**Lead stages:** `new → engaged → qualified → quote_sent / booked → handed_off → won / lost`, with `nurture` as a side loop for leads that went quiet.

## 7. The agent

"Multi-agent" here means one loop that switches between **roles**. A role is a system prompt plus the list of tools it may use. This gives the behaviour Vaayu describes without running separate services.

| Role | Job | Tools |
|---|---|---|
| Qualifier | Ask the playbook's questions one at a time | `save_answer`, `update_stage` |
| Advisor | Answer product questions, recommend a product within budget | `search_catalog`, `search_kb`, `send_brochure` |
| Finance | Show EMI and subsidy options | `calc_emi`, `calc_solar_savings`, `create_finance_offer` |
| Booking | Offer slots and confirm | `list_slots`, `create_booking` |
| Closer | Send quote and payment link | `create_quote`, `create_payment_link` |
| Support | Log service requests for existing customers | `create_ticket` |
| (any) | Pass to a human | `handoff_to_human` |

**Loop (`agents/runner.py`):**

```
load conversation, lead, playbook
pick role from lead stage (new → qualifier, qualified → advisor, ...)
repeat up to 6 times:
    reply = llm.chat(system = role prompt + playbook + lead facts,
                     messages = last 20 messages + conversation summary,
                     tools = role tools)
    if reply has tool calls: run them, add results, continue
    else: send reply text on WhatsApp, stop
if no answer after 6 rounds: handoff_to_human
```

**Guard rails**

- Prices, EMI figures and subsidy amounts come only from tools, never from the model's own text.
- The agent says it is an AI assistant in its first message.
- Handoff happens when the customer asks for a person, is angry, asks something outside the knowledge base twice, or the score passes the tenant's threshold.
- Once a human takes over (`mode = human`), the agent stays silent until the human releases the chat.
- Autonomy is a tenant setting: **semi** (the agent drafts quotes and payment links, a human approves) or **full** (it sends them).

**Playbook example (`solar.yaml`):**

```yaml
industry: solar
greeting: "Namaste! I'm Kavya, an AI assistant from {company}."
questions:
  - {key: owns_property, ask: "Is the property your own?", type: yes_no}
  - {key: monthly_bill, ask: "What is your average electricity bill?", type: number}
  - {key: roof_sqft, ask: "Roughly how big is your roof?", type: number}
  - {key: pincode, ask: "What is your PIN code?", type: pincode}
  - {key: timeline, ask: "When do you plan to install?", type: choice}
disqualify_if: [ "owns_property == no" ]
tools: [calc_solar_savings, search_catalog, create_booking, create_quote]
booking_kind: site_visit
handoff_score: 70
```

The EV playbook asks budget, daily distance, city and offers a test ride. EV rental collects KYC documents and sends weekly payment links. Banking checks existing products and offers the next one.

## 8. Lead scoring

Start with rules, because a new client has no history to learn from.

| Signal | Points |
|---|---|
| Replied to any message | +10 |
| Clicked **Interested** | +15 |
| Clicked **Request Call Back** or **Share Quote** | +25 |
| Clicked **Buy Now** | +40 |
| Answered all qualifying questions | +20 |
| Budget fits a product in the catalogue | +15 |
| Timeline within 30 days | +15 |
| Asked about price, EMI or subsidy | +10 |
| No reply for 7 days | −20 |
| Failed a disqualify rule | score = 0 |

Score is capped at 100. Sales staff see leads sorted by score, so they spend time on the top 10–20%.

Once a tenant has about 500 leads marked won or lost, `scoring.py` fits a logistic regression on the same signals and replaces the hand-set points. Section 10 replaces that again later.

## 9. Channels and integrations

**WhatsApp (Meta Cloud API)**

- `GET /webhooks/whatsapp` answers Meta's verification challenge.
- `POST /webhooks/whatsapp` checks the `X-Hub-Signature-256` header, then stores messages and delivery statuses. Duplicate deliveries are ignored by the unique `wa_message_id`.
- **24-hour rule:** free-form replies are allowed only within 24 hours of the customer's last message. Outside that window, only pre-approved templates can be sent. `whatsapp.py` enforces this in one place.
- Broadcasts go only to contacts with `opted_in = true`, sent at a throttled rate, with a "Stop" option that clears the opt-in.

**Lead capture**

| Source | How |
|---|---|
| Excel / CSV / Google Sheets | Upload on the dashboard; phone numbers normalised and de-duplicated |
| IndiaMART | Worker polls IndiaMART's lead pull API every 5 minutes with the client's key |
| Tradeshows, pamphlets, ads | A QR code or link to `wa.me/<number>?text=<campaign code>`; the code sets the lead's source |
| Website | The same `wa.me` link as a floating button |
| Meta lead ads | Webhook into `contacts` (phase 5) |
| LinkedIn, Apollo | Exported list → Excel upload |

**Outbound integrations**

- Razorpay payment links, with a webhook that marks `payments` as paid.
- Google Sheets export of leads.
- Generic outbound webhook on stage change, for a client's own CRM, ERP or dealer system.

## 10. Decision intelligence module (later phase)

This reproduces the second product: a small model that answers "which action gives the best outcome for this customer?" rather than only "how likely is this customer to convert?".

**What Vaayu has said:** JEPA-style, action-conditioned, a few hundred thousand to 1M parameters, trained on the client's own data on their own hardware, evaluated on credit default, churn, cross-sell, future cash flow and "what happens if we send a reminder versus do nothing".

**Reconstruction (`decision/world_model.py`):**

```mermaid
flowchart LR
  S[State at time t: customer features + recent events] --> E[Encoder]
  E --> Z[Latent state z_t]
  A[Action: nothing, reminder, call, discount, finance offer] --> P[Predictor]
  Z --> P
  P --> Z1[Predicted z_t+1]
  Z1 --> H[Outcome heads: convert, churn, default, cash]
  S1[Actual state at t+1] --> TE[Target encoder, slow copy]
  TE --> L[Loss: predicted vs actual latent]
  Z1 --> L
```

- **Input:** one row per lead per week, built from the `events` table: counts of messages, clicks, days since last reply, stage, score, product price, region.
- **Encoder:** 3-layer MLP to a 64-dimension latent state.
- **Predictor:** MLP taking the latent state plus a one-hot action, predicting next week's latent state.
- **Training:** the JEPA recipe. Predict the latent of the next state, with the target coming from a slowly updated copy of the encoder, plus a variance penalty so the latents do not collapse to a constant. Small supervised heads predict the outcomes.
- **Use (`simulate.py`):** for a lead, roll the model forward 4 weeks under each candidate action and pick the action with the best expected outcome minus a risk penalty. The result appears in the dashboard as "suggested next step" and feeds the follow-up scheduler.
- **Size:** about 300k parameters. Trains on a laptop CPU in minutes.

Vaayu's own benchmark found their model *worse* than a general decision API on credit default and only slightly better on churn and cross-sell. Treat this module as an experiment that must beat the logistic regression of section 8 on held-out data before it is switched on.

## 11. Dashboard screens

| Screen | Contents |
|---|---|
| Inbox | Conversations, AI / human toggle, "take over" and "release" buttons, lead facts beside the chat |
| Leads | Table sorted by score, filters by stage, source, dealer, city; lead detail with timeline |
| Broadcasts | Pick template, pick segment, schedule; delivery, read and button-click counts |
| Catalogue | Products, brochure and FAQ upload (indexed for search) |
| Bookings | Calendar of test rides, site visits and call backs |
| Payments | Links sent, paid, overdue (EV rental) |
| Dealers | Dealer list, leads assigned, conversion per dealer |
| Analytics | Funnel by stage, median first-response time, conversion by source, cost per lead handled |
| Settings | WhatsApp number, playbook, autonomy level, handoff score, team members |

## 12. Security and compliance

- Webhook signatures verified on every request (Meta and Razorpay).
- WhatsApp tokens and API keys encrypted at rest; secrets only in environment variables.
- Tenant filter applied in one shared query helper; a test proves cross-tenant reads return nothing.
- Role checks: dealers see only their own leads.
- KYC documents stored in a private bucket with short-lived links, deleted after the retention period the client sets.
- Opt-in recorded per contact with time and source; opt-out honoured immediately (WhatsApp policy and India's DPDP Act).
- Data hosted in India (AWS Mumbai) or on the client's own server.
- Login rate-limited; all traffic over HTTPS through Caddy.

## 13. Build plan

One developer, roughly ten weeks to a sellable first version.

| Phase | Weeks | Deliverable | Done when |
|---|---|---|---|
| 0. Skeleton | 1 | Repo, Docker Compose, database, migrations, login, tenants | `docker compose up` shows a login page |
| 1. WhatsApp + inbox | 2 | Webhook in, send out, messages stored, human inbox | A human can chat with a test phone from the dashboard |
| 2. Agent | 3–4 | LLM wrapper, tool loop, solar and EV playbooks, catalogue search, handoff | A test phone gets qualified, receives a brochure and is handed off |
| 3. CRM | 5 | Leads table, stages, rule scoring, Excel import, IndiaMART poll | An uploaded list appears as scored leads |
| 4. Broadcasts + follow-ups | 6 | Templates, segments, scheduling, button handling, 24-hour rule, opt-out | A broadcast to 3 test phones records clicks and updates scores |
| 5. Closing tools | 7–8 | Bookings, quotes (PDF), EMI and solar calculators, Razorpay links, KYC upload, dealers | A lead goes from first message to paid link with no human |
| 6. Analytics + hardening | 9–10 | Analytics screen, Sheets export, outbound webhooks, tenant isolation tests, backups, pilot client | A pilot client runs for a week without intervention |
| 7. Decision model | +4 | Weekly feature builder, world model, simulator, "suggested next step" | Beats logistic regression on held-out leads |
| 8. Roadmap items | later | Voice calls, Indian languages, banking playbook, on-prem install guide | — |

## 14. Running it

```bash
cp .env.example .env        # fill in the values below
docker compose up -d        # app, worker, postgres, caddy
docker compose exec app alembic upgrade head
docker compose exec app python -m app.seed   # demo tenant, solar playbook, sample catalogue
```

| Variable | Meaning |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string |
| `SECRET_KEY` | Signs session cookies and encrypts stored tokens |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | Chat model endpoint |
| `EMBED_MODEL` | Embedding model for document search |
| `WA_VERIFY_TOKEN`, `WA_APP_SECRET` | WhatsApp webhook verification and signature check |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET` | Payment links |
| `PUBLIC_URL` | HTTPS address Meta can reach |

Per-client WhatsApp credentials and IndiaMART keys are entered in the dashboard, not in `.env`.

## 15. Testing

- **Unit:** webhook signature check, phone normalisation, 24-hour rule, scoring rules, EMI and solar calculators, tenant filter.
- **Agent:** scripted conversations with a fake LLM that returns fixed tool calls, asserting the right tools run and the lead reaches the right stage.
- **Agent quality:** 30 real-style conversations per playbook run against the live model, checked for: asks every question, never invents a price, hands off when asked.
- **End to end:** Meta's test phone number against a public tunnel; walk one lead from QR scan to paid link.
- **Model:** train/test split by time; report accuracy against the logistic regression baseline.

## 16. What this does not reproduce

- Vaayu's actual prompts, training data and patent-pending methods.
- Their "AI CFO / AI CXO" assistants (Disha, Tori), which have only blog-level descriptions.
- Voice calling and multi-language support, which Vaayu itself lists as roadmap.
- The homepage's $19 / $29 / $59 plans, which look like leftover template text (they describe products and newsletter subscribers) and do not match the reported ₹2 lakh per year pricing.

## 17. Sources

- Homepage: https://www.vaayushop.com/
- Blog index: https://www.vaayushop.com/blog/
- WhatsApp CRM and broadcasts: https://www.vaayushop.com/blog/boost-lead-conversion-whatsapp-crm-vaayu-ai/
- CRM + WhatsApp Business API workflow: https://www.vaayushop.com/blog/boost-sales-crm-whatsapp-business-apis/
- Kavya and AI CRM features (automotive): https://www.vaayushop.com/blog/best-ai-tools-for-automotive/
- EV rental: https://www.vaayushop.com/blog/ai-powered-ev-rental-fleet-management/
- Solar leads: https://www.vaayushop.com/blog/how-to-get-leads-for-pm-surya-ghar-yojna/
- Solar EPC co-workers: https://www.vaayushop.com/blog/epcs-are-going-to_africa-abroad-with-ai-co-workers/
- Mass outreach for EV and solar: https://www.vaayushop.com/blog/why-mass-outreach-matters-for-ev-solar-adoption-in-india/
- AI CXO: https://www.vaayushop.com/blog/ai-cxo-ola-use-case-example/
- Enterprise world model: https://www.vaayushop.com/blog/enterprise-world-model-next-deepseek-moment/
- World models for banks: https://www.vaayushop.com/blog/jepa-worldmodels-for-banks-by-vaayu/
- Decision intelligence infra: https://www.vaayushop.com/blog/decision-intelligence-openai-to-rbi-npci-to-unicorns-new-ai-infra-emergence/
- FinBench demo: https://www.youtube.com/watch?v=UN1LIF01uHQ and https://hnshowcase.com/post/50394904/jev-vs-openai-decision-vs-small-financial-world-models-finbe
- Press profile (founders, funding, pricing, history): https://ascendants.in/the-ascendants/vaayushop-ai-digital-coworkers-cleantech-fintech/
- Founder's LinkedIn: https://www.linkedin.com/in/atul-mehra-94475b8/
