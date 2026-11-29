"""Admin commands.

python -m app.cli create-tenant "Acme EV" --playbook ev
python -m app.cli create-user 2 owner@acme.in --role admin
python -m app.cli list-tenants
"""
import argparse
import getpass

from sqlalchemy import select

from app.agents import playbook as pbmod
from app.db import session_scope
from app.models import Tenant, User
from app.security import hash_password


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("create-tenant")
    t.add_argument("name")
    t.add_argument("--playbook", default="solar", choices=pbmod.available())
    u = sub.add_parser("create-user")
    u.add_argument("tenant_id", type=int)
    u.add_argument("email")
    u.add_argument("--role", default="admin", choices=["admin", "agent", "dealer"])
    sub.add_parser("list-tenants")
    args = ap.parse_args()

    with session_scope() as s:
        if args.cmd == "create-tenant":
            pb = pbmod.load(args.playbook)
            tenant = Tenant(name=args.name, playbook=args.playbook, industry=pb["industry"],
                            settings={"autonomy": "semi", "handoff_score": pb["handoff_score"]})
            s.add(tenant)
            s.flush()
            print(f"Tenant {tenant.id} created")
        elif args.cmd == "create-user":
            if not s.get(Tenant, args.tenant_id):
                raise SystemExit("no such tenant")
            pw = getpass.getpass("Password (10+ chars): ")
            if len(pw) < 10:
                raise SystemExit("password too short")
            s.add(User(tenant_id=args.tenant_id, email=args.email.lower(), password_hash=hash_password(pw),
                       role=args.role))
            print("User created")
        else:
            for t in s.scalars(select(Tenant).order_by(Tenant.id)):
                print(t.id, t.name, t.playbook, t.wa_phone_number_id or "-")


if __name__ == "__main__":
    main()
