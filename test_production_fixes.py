import json
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app import (
    dashboard,
    format_lead_briefing,
    pagination_html,
    serialize_lead,
    stats,
)
from briefing_service import PROMPT_VERSION, minimized_input
from database import briefing_jobs, briefings, engine, events, leads, metadata
from generate_lead_briefings import candidates_dry_run, queue_backfill
from lead_service import aggregate_payloads, human_readable_source, persist_aggregate
from reconcile_leads import apply_plan, reconciliation_plan


def raw_event(delivery, lead_id="lead-1", activity_at="2026-01-01T00:00:00Z", **data):
    payload = {
        "eventName": "leads",
        "companyId": "company-1",
        "data": {
            "leadId": lead_id,
            "activityType": "CONTACT_INQUIRY",
            "activitySourceUrl": "https://spacematchinc.com/chicago/listing-1",
            "activityAt": activity_at,
            **data,
        },
    }
    return {
        "delivery_id": delivery,
        "received_at": "2026-01-03T00:00:00+00:00",
        "activity": payload["data"]["activityType"],
        "source_url": payload["data"]["activitySourceUrl"],
        "lead_id": lead_id,
        "company_id": "company-1",
        "activity_at": activity_at,
        "payload": json.dumps(payload),
    }


@pytest.fixture(autouse=True)
def clean_database():
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(briefing_jobs.delete())
        conn.execute(briefings.delete())
        conn.execute(leads.delete())
        conn.execute(events.delete())


def test_boolean_phone_never_becomes_normalized_text():
    aggregate = aggregate_payloads([raw_event("1" * 64, leadPhoneNumber=False)])
    assert aggregate["phone"] is None
    assert serialize_lead(aggregate)["phone"] == "Not provided"


def test_newer_false_phone_does_not_overwrite_valid_older_phone():
    older = raw_event(
        "1" * 64,
        activity_at="2026-01-01T00:00:00Z",
        leadPhoneNumber="+1 312-555-0100",
    )
    newer = raw_event(
        "2" * 64,
        activity_at="2026-01-02T00:00:00Z",
        leadPhoneNumber=False,
    )
    assert aggregate_payloads([newer, older])["phone"] == "+1 312-555-0100"


def insert_lead(index, *, internal=False, synthetic=False, phone=None, activities=1):
    now = datetime.now(timezone.utc).isoformat()
    lead_id = str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(
            leads.insert().values(
                id=lead_id,
                company_id="stats-company",
                lp_lead_id=f"stats-lead-{index}",
                first_name=f"Lead {index}",
                phone=phone,
                first_seen_at=now,
                last_seen_at=now,
                activity_count=activities,
                is_new_contact=False,
                is_internal_test=internal,
                is_synthetic_diagnostic=synthetic,
                input_fingerprint=f"{index:064x}",
                created_at=now,
                updated_at=now,
            )
        )
    return lead_id


def test_production_statistics_exclude_internal_and_synthetic_contacts():
    for index in range(14):
        insert_lead(
            index,
            phone=(
                f"+1 312-555-{index:04d}"
                if index < 10
                else ("False" if index == 10 else None)
            ),
            activities=1 if index == 13 else 2,
        )
    insert_lead(20, internal=True, activities=1)
    insert_lead(21, internal=True, activities=1)
    insert_lead(30, synthetic=True, activities=1)
    result = stats()
    assert result["total_lp_contacts_including_internal"] == 16
    assert result["total_unique_genuine_leads"] == 14
    assert result["internal_test_count"] == 2
    assert result["total_genuine_events"] == 27
    assert result["internal_test_events"] == 2
    assert result["synthetic_diagnostic_events"] == 1
    assert result["leads_with_phone_numbers"] == 10


def test_reconciliation_repairs_false_phone_from_raw_event():
    row = raw_event("1" * 64, leadPhoneNumber=False)
    with engine.begin() as conn:
        conn.execute(events.insert().values(**row))
        normalized, _ = persist_aggregate(conn, aggregate_payloads([row]))
        conn.execute(
            leads.update().where(leads.c.id == normalized["id"]).values(phone="False")
        )
    with engine.connect() as conn:
        _aggregates, plan = reconciliation_plan(conn)
    assert plan[0][1]["phone"] == {"before": "False", "after": None}
    with engine.begin() as conn:
        apply_plan(conn, plan)
    with engine.connect() as conn:
        assert conn.scalar(select(leads.c.phone)) is None
        assert conn.scalar(select(events.c.payload)) == row["payload"]


def test_configuration_change_reclassifies_existing_internal_test(monkeypatch):
    row = raw_event("1" * 64, leadEmail="internal@example.test")
    with engine.begin() as conn:
        conn.execute(events.insert().values(**row))
        normalized, _ = persist_aggregate(conn, aggregate_payloads([row]))
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            briefing_jobs.insert().values(
                id=str(uuid.uuid4()),
                lead_id=normalized["id"],
                input_fingerprint=normalized["input_fingerprint"],
                status="PENDING",
                attempt_count=0,
                scheduled_at=now,
                created_at=now,
                updated_at=now,
            )
        )
    assert normalized["is_internal_test"] is False
    monkeypatch.setenv("INTERNAL_TEST_EMAILS", " internal@example.test ")
    with engine.connect() as conn:
        _aggregates, plan = reconciliation_plan(conn)
    with engine.begin() as conn:
        apply_plan(conn, plan)
    with engine.connect() as conn:
        assert conn.scalar(select(leads.c.is_internal_test)) is True
        assert conn.scalar(select(briefing_jobs.c.status)) == "SKIPPED"
    assert serialize_lead({**normalized, "is_internal_test": True})["email"] != ""


def test_human_source_combines_model_page_and_real_campaign():
    source = human_readable_source(
        {
            "source_summary": "SpaceMatch — Home valuation",
            "original_lead_source": "HOME_VALUE",
            "source_page": "https://spacematchinc.com/home-valuation/chicago",
            "marketing_campaign": "Google Seller Ads",
        }
    )
    assert source == (
        "SpaceMatch — Home valuation — spacematchinc.com/home-valuation/chicago"
        " / Google Seller Ads"
    )
    assert human_readable_source({"original_lead_source": "HOME_SEARCH"}) == "Property search"


def test_prompt_input_retains_numeric_and_qualification_details():
    aggregate = aggregate_payloads(
        [
            raw_event(
                "1" * 64,
                activityMessage="Just looking for now",
                formCustomFields=[
                    {"label": "Financing", "value": "Not arranged"},
                    {"label": "Working with an agent", "value": "No"},
                ],
                meta={
                    "valuation": 963610,
                    "timeline": "6-12 months",
                    "financing": "Not arranged",
                    "workingWithAgent": "No",
                    "property": {"city": "Chicago"},
                },
            )
        ]
    )
    encoded = json.dumps(minimized_input(aggregate))
    assert "Just looking for now" in encoded
    assert "963610" in encoded
    assert "6-12 months" in encoded
    assert "Not arranged" in encoded
    assert "workingWithAgent" in encoded
    assert "Chicago" in encoded


def test_prompt_version_marks_unchanged_briefing_outdated_and_preserves_text():
    row = raw_event("1" * 64, activityMessage="Synthetic buyer inquiry")
    with engine.begin() as conn:
        conn.execute(events.insert().values(**row))
        normalized, _ = persist_aggregate(conn, aggregate_payloads([row]))
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            briefings.insert().values(
                id=str(uuid.uuid4()),
                lead_id=normalized["id"],
                source_summary="SpaceMatch — Contact inquiry",
                expected_lead_type="BUYER",
                possible_intents='["BUYER"]',
                confidence="HIGH",
                briefing="Previous valid briefing remains visible.",
                input_fingerprint=normalized["input_fingerprint"],
                model_name="gpt-4o-mini",
                prompt_version="lead-briefing-v1",
                generation_status="COMPLETED",
                generated_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            briefing_jobs.insert().values(
                id=str(uuid.uuid4()),
                lead_id=normalized["id"],
                input_fingerprint=normalized["input_fingerprint"],
                status="COMPLETED",
                attempt_count=1,
                scheduled_at=now,
                created_at=now,
                updated_at=now,
            )
        )
    assert len(candidates_dry_run()) == 1
    assert queue_backfill(limit=1) == 1
    with engine.connect() as conn:
        job = conn.execute(select(briefing_jobs)).mappings().one()
        saved = conn.execute(select(briefings)).mappings().one()
    assert job["status"] == "PENDING"
    assert job["attempt_count"] == 0
    assert saved["briefing"] == "Previous valid briefing remains visible."
    assert saved["prompt_version"] != PROMPT_VERSION


def test_copy_lead_briefing_contains_all_six_fields():
    copied = format_lead_briefing(
        {
            "name": "Synthetic Person",
            "email": "synthetic@example.test",
            "phone": "Not provided",
            "display_source": "SpaceMatch — Property search",
            "expected_lead_type": "OTHER",
            "lead_type_detail": "Possible Buyer",
            "briefing": "Browsed a Chicago listing without submitting a timeline.",
        }
    )
    for label in ("Name:", "Email:", "Phone:", "Source:", "Expected Lead Type:", "Briefing:"):
        assert label in copied
    assert "Other — Possible Buyer" in copied


def test_main_dashboard_displays_detail_source_and_copy_button():
    lead_id = insert_lead(1, phone=None)
    now = datetime.now(timezone.utc).isoformat()
    with engine.begin() as conn:
        conn.execute(
            leads.update().where(leads.c.id == lead_id).values(
                original_lead_source="HOME_SEARCH",
                source_page="https://spacematchinc.com/chicago",
            )
        )
        conn.execute(
            briefings.insert().values(
                id=str(uuid.uuid4()), lead_id=lead_id,
                source_summary="SpaceMatch — Chicago property listing",
                expected_lead_type="OTHER", lead_type_detail="Possible Buyer",
                possible_intents='["BUYER"]', confidence="MEDIUM",
                briefing="Browsed a Chicago property listing and supplied no timeline.",
                input_fingerprint=f"{1:064x}", model_name="gpt-4o-mini",
                prompt_version=PROMPT_VERSION, generation_status="COMPLETED",
                generated_at=now, updated_at=now,
            )
        )
    html = dashboard(q=None, include_tests=False, offset=0).body.decode()
    assert "Not provided" in html
    assert "Other — Possible Buyer" in html
    assert "Chicago property listing" in html
    assert "Copy Lead Briefing" in html


def test_pagination_has_no_previous_on_first_page_or_next_on_short_page():
    assert pagination_html(0, False, 50, {}) == ""
    assert "Next" in pagination_html(0, True, 50, {"q": "Chicago"})
    last = pagination_html(50, False, 50, {"q": "Chicago"})
    assert "Previous" in last
    assert "Next" not in last
    assert "q=Chicago" in last
