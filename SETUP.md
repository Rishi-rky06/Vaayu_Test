# Setup

```bash
cp .env.example .env                      # fill in values (see README section 14)
docker compose up -d --build              # db, app, worker, caddy
docker compose exec app alembic upgrade head
docker compose exec app python -m app.seed   # prints the admin login
```

Open `https://<DOMAIN>` (or `http://localhost:8000` locally) and log in.

Then in **Settings**:
1. WhatsApp: phone number ID, business account ID, display number, permanent token.
2. In Meta's app dashboard set the webhook to `<PUBLIC_URL>/webhooks/whatsapp` with your `WA_VERIFY_TOKEN`, subscribe to `messages`.
3. Templates: create, submit to Meta, then "Sync status from Meta". Pick which template serves each purpose.
4. Razorpay dashboard: webhook to `<PUBLIC_URL>/webhooks/razorpay` (events `payment_link.paid`, `.expired`, `.cancelled`).
5. Catalogue: products, brochures, FAQ documents.

More clients: `python -m app.cli create-tenant "Name" --playbook ev` then `python -m app.cli create-user <id> email`.

## Tests

```bash
pip install -r requirements.txt
pytest                                    # unit tests only
TEST_DATABASE_URL=postgresql+psycopg://kavya:kavya@localhost:5432/kavya_test pytest   # + DB and agent tests
python -m tests.agent_quality --playbook solar --n 30   # live-model quality run (uses LLM credits)
```

Decision model (phase 7): set `INSTALL_DECISION=1`, rebuild, then `python -m app.decision.train --tenant 1`.
