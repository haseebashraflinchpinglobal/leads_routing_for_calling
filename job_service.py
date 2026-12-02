import asyncio
import json
import logging
import os
import random
import time
import uuid
from datetime import datetime, timedelta, timezone

from pydantic import ValidationError
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError

from briefing_service import OpenAIBriefingProvider, PROMPT_VERSION
from database import briefing_jobs, briefings, engine, leads, utcnow
from lead_service import rows_for_identity, aggregate_payloads

logger = logging.getLogger("spacematch.lead_briefing")


def log_event(level, event, **fields):
    getattr(logger, level)(
        "lead_briefing %s",
        json.dumps({"event": event, **fields}, sort_keys=True, separators=(",", ":")),
    )


def schedule_job(
    conn, lead_id, fingerprint, delay_seconds=None, reset_existing=False
):
    delay = (
        int(os.getenv("LEAD_BRIEFING_DEBOUNCE_SECONDS", "30"))
        if delay_seconds is None
        else delay_seconds
    )
    now = datetime.now(timezone.utc)
    values = {
        "id": str(uuid.uuid4()),
        "lead_id": lead_id,
        "input_fingerprint": fingerprint,
        "status": "PENDING",
        "attempt_count": 0,
        "scheduled_at": (now + timedelta(seconds=delay)).isoformat(),
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    try:
        with conn.begin_nested():
            conn.execute(briefing_jobs.insert().values(**values))
        log_event("info", "job_created", lead_id=lead_id, debounce_seconds=delay)
        return values["id"], True
    except IntegrityError:
        existing = (
            conn.execute(
                select(briefing_jobs).where(
                    and_(
                        briefing_jobs.c.lead_id == lead_id,
                        briefing_jobs.c.input_fingerprint == fingerprint,
                    )
                )
            )
            .mappings()
            .one()
        )
        if reset_existing:
            conn.execute(
                briefing_jobs.update()
                .where(briefing_jobs.c.id == existing["id"])
                .values(
                    status="PENDING",
                    attempt_count=0,
                    scheduled_at=(now + timedelta(seconds=delay)).isoformat(),
                    claimed_at=None,
                    lease_expires_at=None,
                    last_error_category=None,
                    updated_at=now.isoformat(),
                )
            )
            log_event("info", "job_requeued", lead_id=lead_id)
            return existing["id"], True
        log_event("info", "duplicate_job_prevented", lead_id=lead_id)
        return existing["id"], False


def claim_job(conn):
    now = utcnow()
    stmt = (
        select(briefing_jobs)
        .where(
            or_(
                and_(
                    briefing_jobs.c.status == "PENDING",
                    briefing_jobs.c.scheduled_at <= now,
                ),
                and_(
                    briefing_jobs.c.status == "PROCESSING",
                    briefing_jobs.c.lease_expires_at < now,
                ),
            )
        )
        .order_by(briefing_jobs.c.scheduled_at)
        .limit(1)
    )
    if conn.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    row = conn.execute(stmt).mappings().first()
    if not row:
        return None
    lease = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    claimed = conn.execute(
        briefing_jobs.update()
        .where(
            and_(
                briefing_jobs.c.id == row["id"],
                or_(
                    briefing_jobs.c.status == row["status"],
                    briefing_jobs.c.lease_expires_at < now,
                ),
            )
        )
        .values(
            status="PROCESSING",
            attempt_count=row["attempt_count"] + 1,
            claimed_at=now,
            lease_expires_at=lease,
            updated_at=now,
        )
    )
    return (
        {**row, "attempt_count": row["attempt_count"] + 1} if claimed.rowcount else None
    )


def load_lead(conn, lead_id):
    row = conn.execute(select(leads).where(leads.c.id == lead_id)).mappings().first()
    if not row:
        return None
    activities = aggregate_payloads(
        rows_for_identity(conn, row["company_id"], row["lp_lead_id"])
    )
    return {**row, "activities": (activities or {}).get("activities", [])}


def categorize_error(error):
    name = type(error).__name__.lower()
    if "ratelimit" in name:
        return "rate_limit"
    if "timeout" in name:
        return "timeout"
    if isinstance(error, (ValidationError, ValueError)):
        return "invalid_response"
    return "provider_error"


def process_one(provider=None):
    with engine.begin() as conn:
        job = claim_job(conn)
    if not job:
        return False
    started = time.monotonic()
    log_event(
        "info",
        "generation_started",
        lead_id=job["lead_id"],
        attempt=job["attempt_count"],
    )
    with engine.connect() as conn:
        lead = load_lead(conn, job["lead_id"])
    if not lead or lead["input_fingerprint"] != job["input_fingerprint"]:
        with engine.begin() as conn:
            conn.execute(
                briefing_jobs.update()
                .where(briefing_jobs.c.id == job["id"])
                .values(
                    status="SKIPPED",
                    last_error_category="stale_input",
                    updated_at=utcnow(),
                )
            )
        log_event(
            "info", "generation_skipped", reason="stale_input", lead_id=job["lead_id"]
        )
        return True
    try:
        provider = provider or OpenAIBriefingProvider()
        result, usage = provider.generate(lead)
        now = utcnow()
        with engine.begin() as conn:
            current = conn.execute(
                select(leads.c.input_fingerprint).where(leads.c.id == lead["id"])
            ).scalar_one_or_none()
            if current != job["input_fingerprint"]:
                conn.execute(
                    briefing_jobs.update()
                    .where(briefing_jobs.c.id == job["id"])
                    .values(
                        status="SKIPPED",
                        last_error_category="stale_result",
                        updated_at=now,
                    )
                )
                log_event(
                    "info",
                    "generation_skipped",
                    reason="stale_result",
                    lead_id=lead["id"],
                )
                return True
            values = {
                "source_summary": result.source_summary,
                "expected_lead_type": result.expected_lead_type.value,
                "lead_type_detail": result.lead_type_detail,
                "possible_intents": json.dumps(
                    [x.value for x in result.possible_intents]
                ),
                "confidence": result.confidence.value,
                "briefing": result.briefing,
                "input_fingerprint": job["input_fingerprint"],
                "model_name": usage["model"],
                "prompt_version": PROMPT_VERSION,
                "input_tokens": usage["input_tokens"],
                "output_tokens": usage["output_tokens"],
                "generation_status": "COMPLETED",
                "generated_at": now,
                "updated_at": now,
            }
            existing = conn.execute(
                select(briefings.c.id).where(briefings.c.lead_id == lead["id"])
            ).scalar_one_or_none()
            if existing:
                conn.execute(
                    briefings.update()
                    .where(briefings.c.id == existing)
                    .values(**values)
                )
            else:
                conn.execute(
                    briefings.insert().values(
                        id=str(uuid.uuid4()), lead_id=lead["id"], **values
                    )
                )
            conn.execute(
                briefing_jobs.update()
                .where(briefing_jobs.c.id == job["id"])
                .values(status="COMPLETED", updated_at=now)
            )
        log_event(
            "info",
            "generation_completed",
            lead_id=lead["id"],
            model=usage["model"],
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            duration_ms=round((time.monotonic() - started) * 1000),
        )
    except Exception as error:
        category = categorize_error(error)
        maximum = int(os.getenv("LEAD_BRIEFING_MAX_RETRIES", "3"))
        terminal = job["attempt_count"] >= maximum
        delay = min(300, (2 ** max(0, job["attempt_count"] - 1)) + random.random())
        with engine.begin() as conn:
            conn.execute(
                briefing_jobs.update()
                .where(briefing_jobs.c.id == job["id"])
                .values(
                    status="FAILED" if terminal else "PENDING",
                    scheduled_at=(
                        datetime.now(timezone.utc) + timedelta(seconds=delay)
                    ).isoformat(),
                    last_error_category=category,
                    lease_expires_at=None,
                    updated_at=utcnow(),
                )
            )
        log_event(
            "warning",
            "generation_failed",
            lead_id=job["lead_id"],
            category=category,
            retrying=not terminal,
        )
    return True


async def worker_loop(stop_event):
    concurrency = max(1, int(os.getenv("LEAD_BRIEFING_MAX_CONCURRENCY", "2")))
    while not stop_event.is_set():
        worked = await asyncio.gather(
            *(asyncio.to_thread(process_one) for _ in range(concurrency))
        )
        if not any(worked):
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass
