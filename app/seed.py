"""Demo tenant, solar playbook, sample catalogue, FAQ and templates.

python -m app.seed
"""
import secrets

from sqlalchemy import select

from app import rag
from app.config import settings
from app.db import session_scope
from app.models import Dealer, Product, Template, Tenant, User
from app.security import hash_password

FAQ = """PM Surya Ghar Muft Bijli Yojana
Residential homes get a central subsidy of Rs 30,000 per kW for the first 2 kW and Rs 18,000 for the 3rd kW, up to Rs 78,000 in total. The house must be owned and have a valid electricity connection. Apply on the national portal pmsuryaghar.gov.in; we handle the paperwork.

Net metering
Extra units your panels produce go back to the grid and are adjusted against your bill. We apply for net metering with your DISCOM after installation.

Warranty and maintenance
Panels carry a 25-year performance warranty, inverters 5-10 years depending on the brand. We offer free cleaning visits for the first year.

Installation time
Installation takes 1-2 days after site inspection. Subsidy and net metering approvals usually take 3-6 weeks.

Roof requirements
About 100 square feet of shadow-free roof is needed per kW. RCC and metal-sheet roofs both work.
"""


def run() -> None:
    with session_scope() as s:
        if s.scalars(select(Tenant).where(Tenant.name == "Demo Solar Pvt Ltd")).first():
            print("Demo tenant already exists.")
            return
        t = Tenant(name="Demo Solar Pvt Ltd", industry="solar", playbook="solar",
                   settings={"autonomy": "semi", "handoff_score": 70, "campaigns": {"EXPO24": "tradeshow",
                                                                                    "PAMPHLET1": "pamphlet"}})
        s.add(t)
        s.flush()
        password = settings.seed_admin_password or secrets.token_urlsafe(12)
        s.add(User(tenant_id=t.id, email=settings.seed_admin_email.lower(), name="Admin",
                   password_hash=hash_password(password), role="admin"))
        s.add(Dealer(tenant_id=t.id, name="Pune Solar Partners", region="Pune, 411, 412"))
        for name, kw, price in [("Rooftop Solar 2 kW", 2, 130000), ("Rooftop Solar 3 kW", 3, 185000),
                                ("Rooftop Solar 5 kW", 5, 295000)]:
            s.add(Product(tenant_id=t.id, name=name, category="rooftop", price=price,
                          specs={"kw": kw, "panels": "540 Wp mono PERC", "inverter": "on-grid",
                                 "booking_amount": 5000}))
        s.add(Template(tenant_id=t.id, wa_name="solar_monthly_offer", language="en", category="MARKETING",
                       body="Hi {{1}}, cut your electricity bill with rooftop solar and get up to Rs 78,000 subsidy "
                            "under PM Surya Ghar. Interested?",
                       buttons=["Interested", "Request Call Back", "Share Quote"], approval_status="draft"))
        s.add(Template(tenant_id=t.id, wa_name="team_alert", language="en", category="UTILITY",
                       body="Kavya alert: {{1}}", buttons=[], approval_status="draft"))
        s.flush()
        rag.index_document(s, t.id, "Solar FAQ", FAQ)
        print(f"Created demo tenant {t.id}.")
        print(f"Login: {settings.seed_admin_email} / {password}")


if __name__ == "__main__":
    run()
