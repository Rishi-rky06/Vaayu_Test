"""All tables. Every tenant-owned table carries tenant_id."""
from datetime import datetime, timezone
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer,
                        Numeric, String, Text, UniqueConstraint)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.config import settings
from app.security import decrypt, encrypt


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class TenantMixin(TimestampMixin):
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)


# Lead stages
STAGES = ["new", "engaged", "qualified", "quote_sent", "booked", "handed_off", "won", "lost", "nurture"]


class Tenant(TimestampMixin, Base):
    __tablename__ = "tenants"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    industry: Mapped[str] = mapped_column(String(50), default="solar")
    playbook: Mapped[str] = mapped_column(String(50), default="solar")
    wa_phone_number_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    wa_business_account_id: Mapped[str | None] = mapped_column(String(64))
    wa_display_phone: Mapped[str | None] = mapped_column(String(32))
    wa_token_enc: Mapped[str | None] = mapped_column(Text)
    # autonomy, handoff_score, indiamart_key_enc, outbound_webhook_url, campaigns, slots, ...
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    @property
    def wa_token(self) -> str | None:
        return decrypt(self.wa_token_enc)

    @wa_token.setter
    def wa_token(self, value: str | None) -> None:
        self.wa_token_enc = encrypt(value)

    def setting(self, key: str, default: Any = None) -> Any:
        return (self.settings or {}).get(key, default)

    def set_setting(self, key: str, value: Any) -> None:
        s = dict(self.settings or {})
        s[key] = value
        self.settings = s  # reassign so SQLAlchemy sees the change

    @property
    def autonomy(self) -> str:
        return self.setting("autonomy", "semi")

    @property
    def handoff_score(self) -> int:
        return int(self.setting("handoff_score", 70))


class User(TenantMixin, Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("email"),)
    email: Mapped[str] = mapped_column(String(255))
    name: Mapped[str | None] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(20), default="agent")  # admin | agent | dealer
    dealer_id: Mapped[int | None] = mapped_column(ForeignKey("dealers.id", ondelete="SET NULL"))
    phone: Mapped[str | None] = mapped_column(String(20))  # gets hot-lead alerts on WhatsApp
    notify: Mapped[bool] = mapped_column(Boolean, default=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Dealer(TenantMixin, Base):
    __tablename__ = "dealers"
    name: Mapped[str] = mapped_column(String(200))
    region: Mapped[str | None] = mapped_column(String(200))  # comma-separated cities / pincode prefixes
    phone: Mapped[str | None] = mapped_column(String(20))


class Contact(TenantMixin, Base):
    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("tenant_id", "phone"),)
    phone: Mapped[str] = mapped_column(String(20))  # E.164
    name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(255))
    city: Mapped[str | None] = mapped_column(String(100))
    pincode: Mapped[str | None] = mapped_column(String(10))
    language: Mapped[str | None] = mapped_column(String(10), default="en")
    opted_in: Mapped[bool] = mapped_column(Boolean, default=False)
    opted_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    opt_in_source: Mapped[str | None] = mapped_column(String(100))
    source: Mapped[str | None] = mapped_column(String(100))
    attributes: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class Lead(TenantMixin, Base):
    __tablename__ = "leads"
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), index=True)
    stage: Mapped[str] = mapped_column(String(20), default="new", index=True)
    score: Mapped[int] = mapped_column(Integer, default=0, index=True)
    owner_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    dealer_id: Mapped[int | None] = mapped_column(ForeignKey("dealers.id", ondelete="SET NULL"), index=True)
    answers: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    source: Mapped[str | None] = mapped_column(String(100), index=True)
    external_id: Mapped[str | None] = mapped_column(String(100), index=True)  # e.g. IndiaMART query id
    lost_reason: Mapped[str | None] = mapped_column(Text)
    stage_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow)
    suggested_action: Mapped[str | None] = mapped_column(String(50))  # from decision model
    contact: Mapped[Contact] = relationship(lazy="joined")


class Conversation(TenantMixin, Base):
    __tablename__ = "conversations"
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), index=True)
    mode: Mapped[str] = mapped_column(String(10), default="ai")  # ai | human
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    summary: Mapped[str | None] = mapped_column(Text)
    # role, kb_misses, greeted, awaiting_kyc, summarized_upto ...
    state: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    unread: Mapped[int] = mapped_column(Integer, default=0)
    contact: Mapped[Contact] = relationship(lazy="joined")


class Message(TenantMixin, Base):
    __tablename__ = "messages"
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    direction: Mapped[str] = mapped_column(String(3))  # in | out
    wa_message_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    type: Mapped[str] = mapped_column(String(20), default="text")  # text|template|image|document|button|interactive|location
    body: Mapped[str | None] = mapped_column(Text)
    media: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="received")  # received|queued|sent|delivered|read|failed|not_sent
    error: Mapped[str | None] = mapped_column(Text)
    sent_by: Mapped[str | None] = mapped_column(String(50))  # customer | ai | user:<id> | system | broadcast


class Product(TenantMixin, Base):
    __tablename__ = "products"
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str | None] = mapped_column(String(100))
    price: Mapped[float] = mapped_column(Numeric(14, 2))
    specs: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    brochure_url: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class KBChunk(TenantMixin, Base):
    __tablename__ = "kb_chunks"
    source: Mapped[str] = mapped_column(String(255))
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(settings.embed_dim), nullable=True)


class Template(TenantMixin, Base):
    __tablename__ = "templates"
    wa_name: Mapped[str] = mapped_column(String(200))
    language: Mapped[str] = mapped_column(String(10), default="en")
    category: Mapped[str] = mapped_column(String(20), default="MARKETING")
    body: Mapped[str] = mapped_column(Text)
    buttons: Mapped[list[Any]] = mapped_column(JSON, default=list)  # quick-reply titles
    header_url: Mapped[str | None] = mapped_column(Text)  # optional image/document header
    approval_status: Mapped[str] = mapped_column(String(20), default="draft")  # draft|PENDING|APPROVED|REJECTED


class Broadcast(TenantMixin, Base):
    __tablename__ = "broadcasts"
    name: Mapped[str] = mapped_column(String(200))
    template_id: Mapped[int] = mapped_column(ForeignKey("templates.id"))
    params: Mapped[list[Any]] = mapped_column(JSON, default=list)  # e.g. ["{name}", "{city}"]
    segment: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="scheduled")  # scheduled|sending|done|cancelled
    template: Mapped[Template] = relationship(lazy="joined")


class BroadcastRecipient(TenantMixin, Base):
    __tablename__ = "broadcast_recipients"
    __table_args__ = (UniqueConstraint("broadcast_id", "contact_id"),)
    broadcast_id: Mapped[int] = mapped_column(ForeignKey("broadcasts.id", ondelete="CASCADE"), index=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|sent|delivered|read|failed
    wa_message_id: Mapped[str | None] = mapped_column(String(128), index=True)
    button_clicked: Mapped[str | None] = mapped_column(String(50))
    error: Mapped[str | None] = mapped_column(Text)


class Followup(TenantMixin, Base):
    __tablename__ = "followups"
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # nudge|nurture|booking_reminder|payment_reminder|rental_payment
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    done: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class Booking(TenantMixin, Base):
    __tablename__ = "bookings"
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # test_ride|site_visit|call_back
    slot_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    address: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="confirmed")  # confirmed|done|cancelled|no_show
    lead: Mapped[Lead] = relationship(lazy="joined")


class Quote(TenantMixin, Base):
    __tablename__ = "quotes"
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    items: Mapped[list[Any]] = mapped_column(JSON, default=list)
    total: Mapped[float] = mapped_column(Numeric(14, 2))
    pdf_url: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending_approval")  # pending_approval|sent|rejected
    lead: Mapped[Lead] = relationship(lazy="joined")


class FinanceOffer(TenantMixin, Base):
    __tablename__ = "finance_offers"
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    lender: Mapped[str] = mapped_column(String(100))
    amount: Mapped[float] = mapped_column(Numeric(14, 2))
    tenure: Mapped[int] = mapped_column(Integer)  # months
    rate: Mapped[float] = mapped_column(Float)    # annual %
    emi: Mapped[float] = mapped_column(Numeric(14, 2))


class Payment(TenantMixin, Base):
    __tablename__ = "payments"
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    amount: Mapped[float] = mapped_column(Numeric(14, 2))
    purpose: Mapped[str | None] = mapped_column(String(200))
    link_id: Mapped[str | None] = mapped_column(String(64), index=True)
    link_url: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending_approval")  # pending_approval|created|paid|expired|cancelled
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lead: Mapped[Lead] = relationship(lazy="joined")


class Ticket(TenantMixin, Base):
    __tablename__ = "tickets"
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), default="open")  # open|in_progress|closed
    notes: Mapped[str | None] = mapped_column(Text)
    contact: Mapped[Contact] = relationship(lazy="joined")


class Document(TenantMixin, Base):
    """KYC and other private files. Stored under PRIVATE_DIR, shown via short-lived signed links."""
    __tablename__ = "documents"
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), index=True)
    doc_type: Mapped[str] = mapped_column(String(50))
    path: Mapped[str] = mapped_column(Text)
    mime: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="received")  # received|verified|rejected
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class Event(TenantMixin, Base):
    """Append-only history. Feeds analytics, scoring and the decision model."""
    __tablename__ = "events"
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(50), index=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_pick", "status", "run_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(50), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    dedupe_key: Mapped[str | None] = mapped_column(String(200), index=True)
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued|running|done|failed
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
