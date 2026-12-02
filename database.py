import os
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
)


def utcnow():
    return datetime.now(timezone.utc).isoformat()


DB = os.environ["DATABASE_URL"]
if DB.startswith("postgres://"):
    DB = DB.replace("postgres://", "postgresql+psycopg://", 1)
elif DB.startswith("postgresql://"):
    DB = DB.replace("postgresql://", "postgresql+psycopg://", 1)

engine = create_engine(
    DB,
    pool_pre_ping=True,
    connect_args={"check_same_thread": False} if DB.startswith("sqlite") else {},
)
metadata = MetaData()

events = Table(
    "lp_events",
    metadata,
    Column("delivery_id", String(64), primary_key=True),
    Column("received_at", String(40), nullable=False),
    Column("activity", Text, nullable=False),
    Column("source_url", Text, nullable=False),
    Column("lead_id", Text),
    Column("company_id", Text),
    Column("activity_at", String(40)),
    Column("payload", Text, nullable=False),
)

leads = Table(
    "leads",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("company_id", Text, nullable=False),
    Column("lp_lead_id", Text, nullable=False),
    Column("first_name", Text),
    Column("last_name", Text),
    Column("email", Text),
    Column("phone", Text),
    Column("original_lead_source", Text),
    Column("source_website", Text),
    Column("source_page", Text),
    Column("marketing_campaign", Text),
    Column("latest_activity_at", String(40)),
    Column("first_seen_at", String(40), nullable=False),
    Column("last_seen_at", String(40), nullable=False),
    Column("activity_count", Integer, nullable=False, default=0),
    Column("is_new_contact", Boolean, nullable=False, default=False),
    Column("is_internal_test", Boolean, nullable=False, default=False),
    Column("is_synthetic_diagnostic", Boolean, nullable=False, default=False),
    Column("input_fingerprint", String(64)),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
    UniqueConstraint("company_id", "lp_lead_id", name="uq_leads_company_lp_lead"),
)

briefings = Table(
    "lead_briefings",
    metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "lead_id",
        String(36),
        ForeignKey("leads.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("source_summary", Text, nullable=False),
    Column("expected_lead_type", String(16), nullable=False),
    Column("lead_type_detail", Text),
    Column("possible_intents", Text, nullable=False),
    Column("confidence", String(16), nullable=False),
    Column("briefing", Text, nullable=False),
    Column("input_fingerprint", String(64), nullable=False),
    Column("model_name", Text, nullable=False),
    Column("prompt_version", Text, nullable=False),
    Column("input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("generation_status", String(16), nullable=False),
    Column("generated_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
    UniqueConstraint("lead_id", name="uq_lead_briefings_lead"),
)

briefing_jobs = Table(
    "lead_briefing_jobs",
    metadata,
    Column("id", String(36), primary_key=True),
    Column(
        "lead_id",
        String(36),
        ForeignKey("leads.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("input_fingerprint", String(64), nullable=False),
    Column("status", String(16), nullable=False),
    Column("attempt_count", Integer, nullable=False, default=0),
    Column("scheduled_at", String(40), nullable=False),
    Column("claimed_at", String(40)),
    Column("lease_expires_at", String(40)),
    Column("last_error_category", Text),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
    UniqueConstraint("lead_id", "input_fingerprint", name="uq_briefing_job_input"),
)

Index("ix_leads_latest_activity", leads.c.latest_activity_at)
Index("ix_leads_test_status", leads.c.is_internal_test)
Index("ix_leads_synthetic_status", leads.c.is_synthetic_diagnostic)
Index("ix_briefing_jobs_claim", briefing_jobs.c.status, briefing_jobs.c.scheduled_at)
Index("ix_briefing_jobs_lead", briefing_jobs.c.lead_id)


def create_schema():
    metadata.create_all(engine)
