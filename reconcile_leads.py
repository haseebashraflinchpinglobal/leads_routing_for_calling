#!/usr/bin/env python3
"""Safely re-derive normalized leads from immutable LP event payloads."""
import argparse

from sqlalchemy import and_, select

from database import briefing_jobs, create_schema, engine, leads, utcnow
from lead_service import aggregate_all_events, persist_aggregate


RECONCILED_FIELDS = (
    "first_name",
    "last_name",
    "email",
    "phone",
    "original_lead_source",
    "source_website",
    "source_page",
    "marketing_campaign",
    "latest_activity_at",
    "first_seen_at",
    "last_seen_at",
    "activity_count",
    "is_new_contact",
    "is_internal_test",
    "is_synthetic_diagnostic",
    "input_fingerprint",
)


def reconciliation_plan(conn):
    current = {
        (row["company_id"], row["lp_lead_id"]): row
        for row in conn.execute(select(leads)).mappings()
    }
    plan = []
    aggregates = aggregate_all_events(conn)
    for aggregate in aggregates:
        identity = (aggregate["company_id"], aggregate["lp_lead_id"])
        existing = current.get(identity)
        differences = {
            field: {
                "before": existing.get(field) if existing else None,
                "after": aggregate.get(field),
            }
            for field in RECONCILED_FIELDS
            if not existing or existing.get(field) != aggregate.get(field)
        }
        if differences:
            plan.append((aggregate, differences))
    return aggregates, plan


def dataset_counts(aggregates):
    genuine = [
        lead
        for lead in aggregates
        if not lead["is_internal_test"] and not lead["is_synthetic_diagnostic"]
    ]
    internal = [
        lead
        for lead in aggregates
        if lead["is_internal_test"] and not lead["is_synthetic_diagnostic"]
    ]
    synthetic = [lead for lead in aggregates if lead["is_synthetic_diagnostic"]]
    return {
        "lp_contacts_including_internal": len(genuine) + len(internal),
        "genuine_contacts": len(genuine),
        "internal_test_contacts": len(internal),
        "genuine_events": sum(lead["activity_count"] for lead in genuine),
        "internal_test_events": sum(lead["activity_count"] for lead in internal),
        "synthetic_diagnostic_events": sum(
            lead["activity_count"] for lead in synthetic
        ),
        "genuine_contacts_with_phone": sum(bool(lead["phone"]) for lead in genuine),
    }


def print_report(aggregates, plan):
    print("Reconciliation preview (raw lp_events are never modified)")
    print(f"Normalized contacts requiring changes: {len(plan)}")
    phone_repairs = sum("phone" in differences for _, differences in plan)
    test_repairs = sum(
        "is_internal_test" in differences or "is_synthetic_diagnostic" in differences
        for _, differences in plan
    )
    print(f"Phone fields requiring repair: {phone_repairs}")
    print(f"Test/synthetic classifications requiring repair: {test_repairs}")
    for key, value in dataset_counts(aggregates).items():
        print(f"{key}: {value}")


def apply_plan(conn, plan):
    changed = 0
    excluded_job_count = 0
    for aggregate, _differences in plan:
        normalized, _ = persist_aggregate(conn, aggregate)
        changed += 1
        if normalized["is_internal_test"] or normalized["is_synthetic_diagnostic"]:
            result = conn.execute(
                briefing_jobs.update()
                .where(
                    and_(
                        briefing_jobs.c.lead_id == normalized["id"],
                        briefing_jobs.c.status.in_(["PENDING", "PROCESSING"]),
                    )
                )
                .values(
                    status="SKIPPED",
                    last_error_category="excluded_contact",
                    lease_expires_at=None,
                    updated_at=utcnow(),
                )
            )
            excluded_job_count += result.rowcount
    return changed, excluded_job_count


def main():
    parser = argparse.ArgumentParser(
        description="Reconcile normalized contacts from original LP events."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    create_schema()
    with engine.connect() as conn:
        aggregates, plan = reconciliation_plan(conn)
    print_report(aggregates, plan)
    if args.dry_run:
        print("No database changes made.")
        return
    with engine.begin() as conn:
        changed, skipped = apply_plan(conn, plan)
    print(f"Normalized contacts reconciled: {changed}")
    print(f"Pending test/synthetic briefing jobs skipped: {skipped}")


if __name__ == "__main__":
    main()
