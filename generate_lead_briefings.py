#!/usr/bin/env python3
import argparse
import json
import os

from sqlalchemy import and_, select

from database import (
    briefing_jobs,
    briefings,
    create_schema,
    engine,
    events,
    leads,
    utcnow,
)
from job_service import process_one, schedule_job
from briefing_service import PROMPT_VERSION
from lead_service import aggregate_payloads, event_identity, rebuild_all_leads


def candidates_dry_run(lead_id=None, limit=None):
    with engine.connect() as conn:
        rows = conn.execute(select(events)).mappings().all()
        existing = {
            (x["company_id"], x["lp_lead_id"]): x
            for x in conn.execute(select(leads)).mappings()
        }
        current = {
            x["lead_id"]: (x["input_fingerprint"], x["prompt_version"])
            for x in conn.execute(select(briefings)).mappings()
        }
    groups = {}
    for row in rows:
        try:
            identity = event_identity(json.loads(row["payload"]))
        except (json.JSONDecodeError, TypeError):
            continue
        if all(identity) and (not lead_id or identity[1] == lead_id):
            groups.setdefault(identity, []).append(row)
    needed = []
    for identity, group in groups.items():
        aggregate = aggregate_payloads(group)
        normalized = existing.get(identity)
        if (
            aggregate
            and not aggregate["is_internal_test"]
            and not aggregate["is_synthetic_diagnostic"]
        ):
            if (
                not normalized
                or current.get(normalized["id"])
                != (aggregate["input_fingerprint"], PROMPT_VERSION)
            ):
                needed.append(identity)
    return needed[:limit] if limit else needed


def queue_backfill(lead_id=None, limit=None):
    queued = 0
    with engine.begin() as conn:
        results = rebuild_all_leads(conn)
        for lead, _changed in results:
            if (
                lead["is_internal_test"]
                or lead["is_synthetic_diagnostic"]
                or (lead_id and lead["lp_lead_id"] != lead_id)
            ):
                continue
            current = (
                conn.execute(
                    select(
                        briefings.c.input_fingerprint,
                        briefings.c.prompt_version,
                    ).where(
                        briefings.c.lead_id == lead["id"]
                    )
                )
                .mappings()
                .first()
            )
            if current and (
                current["input_fingerprint"] == lead["input_fingerprint"]
                and current["prompt_version"] == PROMPT_VERSION
            ):
                continue
            _job_id, created = schedule_job(
                conn,
                lead["id"],
                lead["input_fingerprint"],
                delay_seconds=0,
                reset_existing=True,
            )
            queued += int(created)
            if limit and queued >= limit:
                break
    return queued


def reset_failed(limit=None, lead_id=None):
    with engine.begin() as conn:
        stmt = select(briefing_jobs.c.id).join(leads).where(
            briefing_jobs.c.status == "FAILED",
            leads.c.is_internal_test.is_(False),
            leads.c.is_synthetic_diagnostic.is_(False),
        )
        if lead_id:
            stmt = stmt.where(leads.c.lp_lead_id == lead_id)
        stmt = stmt.limit(limit)
        ids = list(conn.scalars(stmt))
        if ids:
            conn.execute(
                briefing_jobs.update()
                .where(briefing_jobs.c.id.in_(ids))
                .values(
                    status="PENDING",
                    attempt_count=0,
                    scheduled_at=utcnow(),
                    last_error_category=None,
                    updated_at=utcnow(),
                )
            )
    return len(ids)


def main():
    parser = argparse.ArgumentParser(
        description="Dry-run, queue, and process SpaceMatch lead briefings."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Report needed briefings; never writes or calls OpenAI.",
    )
    mode.add_argument(
        "--backfill",
        "--regenerate-outdated",
        action="store_true",
        help="Idempotently aggregate, queue, and process current briefings.",
    )
    mode.add_argument(
        "--failed-only", action="store_true", help="Retry only terminal failed jobs."
    )
    parser.add_argument("--limit", type=int)
    parser.add_argument("--lead-id", help="Restrict to one Luxury Presence leadId.")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    create_schema()
    if args.dry_run:
        needed = candidates_dry_run(args.lead_id, args.limit)
        print(f"Unique genuine contacts requiring a briefing: {len(needed)}")
        return
    queued = (
        reset_failed(args.limit, args.lead_id)
        if args.failed_only
        else queue_backfill(args.lead_id, args.limit)
    )
    print(f"Briefing jobs queued: {queued}")
    if not os.getenv("OPENAI_API_KEY") or os.getenv(
        "LEAD_BRIEFING_ENABLED", "false"
    ).lower() not in {"1", "true", "yes", "on"}:
        print(
            "Jobs were not processed: set OPENAI_API_KEY and LEAD_BRIEFING_ENABLED=true after approval."
        )
        return
    processed = 0
    while (args.limit is None or processed < args.limit) and process_one():
        processed += 1
    print(f"Briefing jobs processed: {processed}")


if __name__ == "__main__":
    main()
