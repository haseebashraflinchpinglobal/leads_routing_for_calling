import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from html import escape
from urllib.parse import urlencode, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError

from database import (
    briefing_jobs,
    briefings,
    create_schema,
    engine,
    events,
    leads,
    metadata,
    utcnow,
)
from job_service import schedule_job, worker_loop
from lead_service import (
    clean_phone,
    event_identity,
    human_readable_source,
    rebuild_all_leads,
    rows_for_identity,
    upsert_lead,
)

URL = os.environ["LP_WEBHOOK_URL"]
SECRET = os.environ["LP_WEBHOOK_SECRET"].encode()
PASSWORD = os.environ["DASHBOARD_PASSWORD"].encode()
USERNAME = os.getenv("DASHBOARD_USERNAME", "admin").encode()
if len(SECRET) < 32 or len(PASSWORD) < 16:
    raise RuntimeError(
        "Use a webhook secret of at least 32 characters and a dashboard password of at least 16 characters."
    )

CAPTURE = {
    "SIGNUP",
    "GOOGLE_SIGN_ON",
    "CONTACT_INQUIRY",
    "HOME_VALUE",
    "PROPERTY_ACCESS",
    "FORCED_LEAD_CAPTURE",
    "NEWSLETTER_SIGNUP",
    "EBOOK",
    "REFERRAL",
}
HOSTS = {"spacematchinc.com", "www.spacematchinc.com"}
logger = logging.getLogger("spacematch.lp_webhook")
logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())


def enabled(name, default="false"):
    return os.getenv(name, default).lower() in {"1", "true", "yes", "on"}


def log_webhook(level, event, **fields):
    getattr(logger, level)(
        "lp_webhook %s",
        json.dumps({"event": event, **fields}, separators=(",", ":"), sort_keys=True),
    )


def request_url_without_query(request):
    return str(request.url.replace(query=None, fragment=None))


def reject_auth(reason, **fields):
    log_webhook("warning", "authentication_failed", reason=reason, **fields)
    raise HTTPException(401, "Invalid webhook authentication")


@asynccontextmanager
async def lifespan(app):
    create_schema()
    if enabled("LEAD_BRIEFING_BACKFILL_ON_STARTUP"):
        with engine.begin() as conn:
            for lead, changed in rebuild_all_leads(conn):
                if (
                    changed
                    and not lead["is_internal_test"]
                    and not lead["is_synthetic_diagnostic"]
                ):
                    schedule_job(conn, lead["id"], lead["input_fingerprint"])
    stop_event = asyncio.Event()
    task = None
    if enabled("LEAD_BRIEFING_ENABLED") and enabled(
        "LEAD_BRIEFING_AUTO_GENERATE", "true"
    ):
        task = asyncio.create_task(worker_loop(stop_event))
    yield
    stop_event.set()
    if task:
        await task
    engine.dispose()


app = FastAPI(
    title="SpaceMatch Lead Gateway — Shadow MVP",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
basic = HTTPBasic()


def auth(credentials: HTTPBasicCredentials = Depends(basic)):
    if not (
        secrets.compare_digest(credentials.username.encode(), USERNAME)
        and secrets.compare_digest(credentials.password.encode(), PASSWORD)
    ):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})


def protect_post(request: Request):
    origin = request.headers.get("origin")
    if origin:
        expected = f"{request.url.scheme}://{request.url.netloc}"
        if not secrets.compare_digest(origin.rstrip("/"), expected.rstrip("/")):
            raise HTTPException(403, "Invalid request origin")
    if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
        raise HTTPException(415, "Content-Type must be application/json")


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
        }
    )
    return response


@app.get("/health")
def health():
    with engine.connect() as conn:
        conn.execute(select(1))
    return {"status": "ok", "mode": "shadow"}


@app.post("/webhooks/lp")
async def receive(request: Request):
    received_at = datetime.now(timezone.utc)
    incoming_url = request_url_without_query(request)
    body = await request.body()
    if len(body) > 1024 * 1024:
        log_webhook(
            "warning",
            "payload_rejected",
            reason="payload_too_large",
            body_length=len(body),
        )
        raise HTTPException(413, "Payload too large")
    timestamp = request.headers.get("x-lp-timestamp", "")
    signature = request.headers.get("x-lp-signature", "")
    version = request.headers.get("x-lp-signature-version", "")
    delivery = request.headers.get("x-lp-delivery-id", "")
    signature_is_hex = bool(re.fullmatch(r"[0-9a-fA-F]+", signature))
    missing = [
        x
        for x in ("x-lp-signature", "x-lp-timestamp", "x-lp-signature-version")
        if not request.headers.get(x)
    ]
    timestamp_valid = bool(re.fullmatch(r"[0-9]{1,16}", timestamp))
    timestamp_ms = int(timestamp) if timestamp_valid else None
    clock_difference_ms = (
        round(time.time() * 1000 - timestamp_ms) if timestamp_ms is not None else None
    )
    log_webhook(
        "info",
        "request_received",
        received_at=received_at.isoformat(),
        header_names=sorted({x.lower() for x in request.headers}),
        missing_signature_headers=missing,
        signature_present=bool(signature),
        signature_length=len(signature),
        signature_format=(
            "hex" if signature_is_hex else ("absent" if not signature else "non_hex")
        ),
        signature_version=version or None,
        webhook_timestamp=timestamp or None,
        clock_difference_ms=clock_difference_ms,
        delivery_id_present=bool(delivery),
        delivery_id_length=len(delivery),
        body_length=len(body),
        configured_webhook_url=URL,
        incoming_request_url=incoming_url,
        webhook_url_matches_request=secrets.compare_digest(URL, incoming_url),
        signing_secret_present=bool(SECRET),
        signing_secret_length=len(SECRET),
    )
    if missing:
        reject_auth("missing_signature_headers", missing_headers=missing)
    if version != "v1":
        reject_auth("unsupported_signature_version", signature_version=version)
    if not timestamp_valid:
        reject_auth("invalid_timestamp_format", timestamp_length=len(timestamp))
    if abs(clock_difference_ms) > 300_000:
        reject_auth("expired_timestamp", clock_difference_ms=clock_difference_ms)
    if len(signature) != 64:
        reject_auth("invalid_signature_length", signature_length=len(signature))
    if not signature_is_hex:
        reject_auth(
            "invalid_signature_encoding",
            signature_length=len(signature),
            signature_format="non_hex",
        )
    expected = hmac.new(
        SECRET, timestamp.encode() + URL.encode() + body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, signature.lower()):
        incoming_expected = hmac.new(
            SECRET, timestamp.encode() + incoming_url.encode() + body, hashlib.sha256
        ).hexdigest()
        incoming_match = hmac.compare_digest(incoming_expected, signature.lower())
        reject_auth(
            (
                "configured_webhook_url_mismatch"
                if incoming_match
                else "signature_mismatch"
            ),
            webhook_url_matches_request=secrets.compare_digest(URL, incoming_url),
            incoming_url_signature_matches=incoming_match,
            possible_causes=(
                ["configured_webhook_url_mismatch"]
                if incoming_match
                else [
                    "signing_secret_mismatch",
                    "registered_url_mismatch",
                    "sender_signing_input_mismatch",
                ]
            ),
        )
    log_webhook(
        "info", "signature_verified", signature_version=version, body_length=len(body)
    )
    if not re.fullmatch(r"[0-9a-f]{64}", delivery):
        log_webhook(
            "warning",
            "delivery_rejected",
            reason="invalid_delivery_id",
            delivery_id_present=bool(delivery),
            delivery_id_length=len(delivery),
        )
        raise HTTPException(400, "Invalid delivery ID")
    try:
        payload = json.loads(body)
        data = payload["data"]
        activity = data["activityType"]
        source = data.get("activitySourceUrl") or ""
        if (
            payload["eventName"] != "leads"
            or not isinstance(activity, str)
            or not isinstance(source, str)
        ):
            raise ValueError()
        host = urlsplit(source).hostname
    except (ValueError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
        log_webhook("warning", "payload_parsing_failed", reason="invalid_payload")
        raise HTTPException(400, "Invalid payload")
    log_webhook("info", "payload_parsed", event_name="leads", activity_type=activity)
    if host and host.lower() not in HOSTS:
        log_webhook("info", "event_ignored", reason="other_host")
        return {"status": "ignored", "reason": "other_host"}
    if activity not in CAPTURE and not (data.get("leadId") or data.get("leadEmail")):
        log_webhook(
            "info", "event_ignored", reason="anonymous_activity", activity_type=activity
        )
        return {"status": "ignored", "reason": "anonymous_activity"}
    company_id, lp_lead_id = event_identity(payload)
    try:
        with engine.begin() as conn:
            conn.execute(
                events.insert().values(
                    delivery_id=delivery,
                    received_at=received_at.isoformat(),
                    activity=activity,
                    source_url=source,
                    lead_id=lp_lead_id,
                    company_id=company_id,
                    activity_at=str(data.get("activityAt") or ""),
                    payload=body.decode("utf-8"),
                )
            )
            normalized, changed = None, False
            if company_id and lp_lead_id:
                normalized, changed = upsert_lead(conn, company_id, lp_lead_id)
                if (
                    normalized
                    and changed
                    and not normalized["is_internal_test"]
                    and not normalized["is_synthetic_diagnostic"]
                    and enabled("LEAD_BRIEFING_ENABLED")
                    and enabled("LEAD_BRIEFING_AUTO_GENERATE", "true")
                ):
                    schedule_job(
                        conn, normalized["id"], normalized["input_fingerprint"]
                    )
    except IntegrityError:
        with engine.connect() as conn:
            existing = conn.execute(
                select(events.c.delivery_id).where(events.c.delivery_id == delivery)
            ).first()
        if not existing:
            log_webhook(
                "error",
                "database_insert_failed",
                reason="integrity_error_not_duplicate",
            )
            raise
        log_webhook(
            "info", "duplicate_event_detected", delivery_id_length=len(delivery)
        )
        return {"status": "duplicate"}
    except Exception:
        log_webhook(
            "error", "database_insert_failed", reason="unexpected_database_error"
        )
        raise
    log_webhook(
        "info",
        "database_inserted",
        status="stored",
        lead_aggregated=bool(normalized),
        briefing_input_changed=changed,
    )
    return {"status": "stored"}


def joined_lead_query():
    latest_job_status = (
        select(briefing_jobs.c.status)
        .where(briefing_jobs.c.lead_id == leads.c.id)
        .order_by(briefing_jobs.c.updated_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    return select(leads, briefings, latest_job_status.label("job_status")).select_from(
        leads.outerjoin(briefings, leads.c.id == briefings.c.lead_id)
    )


def serialize_lead(row):
    data = dict(row)
    data["name"] = (
        " ".join(x for x in (data.get("first_name"), data.get("last_name")) if x)
        or "Unknown Name"
    )
    data["email"] = data.get("email") or "Not provided"
    data["phone"] = clean_phone(data.get("phone")) or "Not provided"
    data["display_source"] = human_readable_source(data)
    if data.get("possible_intents"):
        data["possible_intents"] = json.loads(data["possible_intents"])
    return data


@app.get("/api/events", dependencies=[Depends(auth)])
def get_events(limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    with engine.connect() as conn:
        rows = (
            conn.execute(
                select(events)
                .order_by(events.c.received_at.desc())
                .limit(limit)
                .offset(offset)
            )
            .mappings()
            .all()
        )
    return [
        {
            "delivery_id": r["delivery_id"],
            "received_at": r["received_at"],
            "payload": json.loads(r["payload"]),
        }
        for r in rows
    ]


@app.get("/api/leads", dependencies=[Depends(auth)])
def get_leads(
    q: str | None = None,
    expected_type: str | None = None,
    status: str | None = None,
    source: str | None = None,
    is_new: bool | None = None,
    include_tests: bool = False,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    stmt, filters = joined_lead_query(), []
    filters.append(leads.c.is_synthetic_diagnostic.is_(False))
    if not include_tests:
        filters.append(leads.c.is_internal_test.is_(False))
    if q:
        term = f"%{q.strip()}%"
        filters.append(
            or_(
                leads.c.first_name.ilike(term),
                leads.c.last_name.ilike(term),
                leads.c.email.ilike(term),
                leads.c.phone.ilike(term),
            )
        )
    if expected_type:
        filters.append(briefings.c.expected_lead_type == expected_type.upper())
    if status:
        current_job_status = (
            select(briefing_jobs.c.status)
            .where(briefing_jobs.c.lead_id == leads.c.id)
            .order_by(briefing_jobs.c.updated_at.desc())
            .limit(1)
            .scalar_subquery()
        )
        filters.append(
            or_(
                current_job_status == status.upper(),
                briefings.c.generation_status == status.upper(),
            )
        )
    if source:
        filters.append(leads.c.original_lead_source == source)
    if is_new is not None:
        filters.append(leads.c.is_new_contact.is_(is_new))
    if date_from:
        filters.append(leads.c.latest_activity_at >= date_from)
    if date_to:
        filters.append(
            leads.c.latest_activity_at
            <= (date_to + "T23:59:59.999999+00:00" if len(date_to) == 10 else date_to)
        )
    if filters:
        stmt = stmt.where(and_(*filters))
    with engine.connect() as conn:
        rows = (
            conn.execute(
                stmt.order_by(leads.c.latest_activity_at.desc())
                .limit(limit)
                .offset(offset)
            )
            .mappings()
            .all()
        )
    return [serialize_lead(row) for row in rows]


@app.get("/api/leads/{lead_id}", dependencies=[Depends(auth)])
def get_lead(lead_id: str):
    with engine.connect() as conn:
        row = (
            conn.execute(joined_lead_query().where(leads.c.id == lead_id))
            .mappings()
            .first()
        )
    if not row:
        raise HTTPException(404, "Lead not found")
    return serialize_lead(row)


@app.get("/api/leads/{lead_id}/activities", dependencies=[Depends(auth)])
def get_activities(lead_id: str):
    lead = get_lead(lead_id)
    with engine.connect() as conn:
        rows = rows_for_identity(conn, lead["company_id"], lead["lp_lead_id"])
    values = []
    for row in rows:
        payload = json.loads(row["payload"])
        values.append(
            {
                "received_at": row["received_at"],
                "activity_at": (payload.get("data") or {}).get("activityAt"),
                "payload": payload,
            }
        )
    return sorted(
        values, key=lambda x: (x["activity_at"] or x["received_at"], x["received_at"])
    )


@app.get("/api/leads/{lead_id}/briefing", dependencies=[Depends(auth)])
def get_briefing(lead_id: str):
    with engine.connect() as conn:
        row = (
            conn.execute(select(briefings).where(briefings.c.lead_id == lead_id))
            .mappings()
            .first()
        )
    if not row:
        raise HTTPException(404, "Briefing not found")
    return dict(row)


def queue_manual(lead_id, retry_failed=False):
    with engine.begin() as conn:
        lead = (
            conn.execute(select(leads).where(leads.c.id == lead_id)).mappings().first()
        )
        if not lead:
            raise HTTPException(404, "Lead not found")
        if lead["is_internal_test"] or lead["is_synthetic_diagnostic"]:
            raise HTTPException(409, "Test and synthetic leads are excluded")
        existing = (
            conn.execute(
                select(briefing_jobs).where(
                    and_(
                        briefing_jobs.c.lead_id == lead_id,
                        briefing_jobs.c.input_fingerprint == lead["input_fingerprint"],
                    )
                )
            )
            .mappings()
            .first()
        )
        if retry_failed and (not existing or existing["status"] != "FAILED"):
            raise HTTPException(409, "No failed current briefing job")
        if existing:
            conn.execute(
                briefing_jobs.update()
                .where(briefing_jobs.c.id == existing["id"])
                .values(
                    status="PENDING",
                    attempt_count=0,
                    scheduled_at=utcnow(),
                    claimed_at=None,
                    lease_expires_at=None,
                    last_error_category=None,
                    updated_at=utcnow(),
                )
            )
            job_id = existing["id"]
        else:
            job_id, _ = schedule_job(
                conn, lead_id, lead["input_fingerprint"], delay_seconds=0
            )
    return {"status": "queued", "job_id": job_id}


@app.post(
    "/api/leads/{lead_id}/briefing/regenerate",
    dependencies=[Depends(auth), Depends(protect_post)],
)
def regenerate(lead_id: str):
    return queue_manual(lead_id)


@app.post(
    "/api/leads/{lead_id}/briefing/retry",
    dependencies=[Depends(auth), Depends(protect_post)],
)
def retry(lead_id: str):
    return queue_manual(lead_id, retry_failed=True)


@app.get("/api/briefings/stats", dependencies=[Depends(auth)])
def stats():
    with engine.connect() as conn:
        genuine = and_(
            leads.c.is_internal_test.is_(False),
            leads.c.is_synthetic_diagnostic.is_(False),
        )
        internal_filter = and_(
            leads.c.is_internal_test.is_(True),
            leads.c.is_synthetic_diagnostic.is_(False),
        )
        synthetic_filter = leads.c.is_synthetic_diagnostic.is_(True)
        total = conn.scalar(select(func.count()).select_from(leads).where(genuine)) or 0
        internal = (
            conn.scalar(
                select(func.count())
                .select_from(leads)
                .where(internal_filter)
            )
            or 0
        )
        event_count = (
            conn.scalar(
                select(func.coalesce(func.sum(leads.c.activity_count), 0)).where(
                    genuine
                )
            )
            or 0
        )
        internal_events = (
            conn.scalar(
                select(func.coalesce(func.sum(leads.c.activity_count), 0)).where(
                    internal_filter
                )
            )
            or 0
        )
        synthetic_events = (
            conn.scalar(
                select(func.coalesce(func.sum(leads.c.activity_count), 0)).where(
                    synthetic_filter
                )
            )
            or 0
        )
        generated = (
            conn.scalar(
                select(func.count()).select_from(briefings).join(leads).where(genuine)
            )
            or 0
        )
        pending = (
            conn.scalar(
                select(func.count())
                .select_from(briefing_jobs)
                .join(leads)
                .where(
                    and_(genuine, briefing_jobs.c.status.in_(["PENDING", "PROCESSING"]))
                )
            )
            or 0
        )
        failed = (
            conn.scalar(
                select(func.count())
                .select_from(briefing_jobs)
                .join(leads)
                .where(and_(genuine, briefing_jobs.c.status == "FAILED"))
            )
            or 0
        )
        phones = sum(
            bool(clean_phone(value))
            for value in conn.scalars(select(leads.c.phone).where(genuine))
        )
        new_count = (
            conn.scalar(
                select(func.count())
                .select_from(leads)
                .where(and_(genuine, leads.c.is_new_contact.is_(True)))
            )
            or 0
        )
        distribution = dict(
            conn.execute(
                select(briefings.c.expected_lead_type, func.count())
                .join(leads)
                .where(genuine)
                .group_by(briefings.c.expected_lead_type)
            ).all()
        )
    return {
        "total_unique_genuine_leads": total,
        "total_lp_contacts_including_internal": total + internal,
        "total_genuine_events": event_count,
        "internal_test_events": internal_events,
        "synthetic_diagnostic_events": synthetic_events,
        "new_leads": new_count,
        "existing_contacts": max(0, total - new_count),
        "generated_briefings": generated,
        "pending_briefings": pending,
        "failed_briefings": failed,
        "leads_with_phone_numbers": phones,
        "expected_lead_type_distribution": distribution,
        "internal_test_count": internal,
    }


def format_lead_briefing(lead):
    lead_type = (lead.get("expected_lead_type") or "Pending").title()
    if lead.get("lead_type_detail"):
        lead_type = f"{lead_type} — {lead['lead_type_detail']}"
    return "\n".join(
        [
            "New SpaceMatch Lead",
            "",
            f"Name: {lead['name']}",
            f"Email: {lead['email']}",
            f"Phone: {lead['phone']}",
            f"Source: {lead['display_source']}",
            f"Expected Lead Type: {lead_type}",
            f"Briefing: {lead.get('briefing') or 'Not generated'}",
        ]
    )


def pagination_html(offset, has_more, limit, filters):
    links = []
    if offset > 0:
        links.append(("Previous", max(0, offset - limit)))
    if has_more:
        links.append(("Next", offset + limit))
    return " · ".join(
        f'<a href="?{escape(urlencode({**filters, "offset": target}))}">{label}</a>'
        for label, target in links
    )


def shell(title, body):
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)}</title><style>
    :root{{--bg:#f4f7fa;--ink:#172b3a;--muted:#5d7080;--line:#dce3ea;--blue:#145ca3}}*{{box-sizing:border-box}}body{{font:14px system-ui;margin:0;color:var(--ink);background:var(--bg)}}header,main{{max-width:1400px;margin:auto;padding:20px}}header{{display:flex;gap:18px;align-items:center;flex-wrap:wrap}}nav a{{margin-right:14px}}a{{color:var(--blue)}}.tag,.type{{display:inline-block;padding:5px 9px;border-radius:6px;background:#e4efe9}}.type{{font-weight:700;background:#e8eef7}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin:14px 0}}.card{{background:white;padding:12px;border:1px solid var(--line);border-radius:8px}}table{{width:100%;border-collapse:collapse;background:white}}td,th{{padding:10px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}}th{{background:#eaf0f5}}.table{{overflow:auto;border:1px solid var(--line);border-radius:8px}}pre{{white-space:pre-wrap;max-width:700px}}summary{{cursor:pointer;color:var(--blue)}}input,button{{padding:8px;border:1px solid #b9c5cf;border-radius:5px;background:white}}button{{cursor:pointer}}.muted{{color:var(--muted)}}.brief{{min-width:320px;max-width:520px;line-height:1.45}}.filters{{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}}@media(max-width:700px){{header,main{{padding:14px}}td,th{{padding:8px}}.brief{{min-width:240px}}}}
    </style></head><body><header><div><h1 style="margin:0">SpaceMatch Lead Gateway</h1><span class="tag">Shadow mode — no CRM writes</span></div><nav><a href="/">Leads</a><a href="/events">Raw Events</a><a href="/api/briefings/stats">Stats JSON</a></nav></header><main>{body}</main></body></html>"""
    )


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(auth)])
@app.get("/leads", response_class=HTMLResponse, dependencies=[Depends(auth)])
def dashboard(
    q: str | None = None,
    expected_type: str | None = None,
    status: str | None = None,
    source: str | None = None,
    is_new: bool | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    include_tests: bool = False,
    offset: int = 0,
):
    page_rows = get_leads(
        q=q,
        expected_type=expected_type,
        status=status,
        source=source,
        is_new=is_new,
        date_from=date_from,
        date_to=date_to,
        include_tests=include_tests,
        limit=51,
        offset=max(0, offset),
    )
    has_more = len(page_rows) > 50
    rows = page_rows[:50]
    summary = stats()
    cards = "".join(
        f'<div class="card"><div class="muted">{escape(k.replace("_", " ").title())}</div><strong>{escape(str(v))}</strong></div>'
        for k, v in summary.items()
        if not isinstance(v, dict)
    )
    parts = []
    for row in rows:
        lead_type, display_status = (
            row.get("expected_lead_type") or "Pending",
            row.get("job_status") or row.get("generation_status") or "Not generated",
        )
        lead_type_display = lead_type.title()
        if row.get("lead_type_detail"):
            lead_type_display = f"{lead_type_display} — {row['lead_type_detail']}"
        copy_id = f"copy-{row['id']}"
        copy_text = format_lead_briefing(row)
        parts.append(
            f"""<tr><td><a href="/leads/{escape(row["id"])}"><strong>{escape(row["name"])}</strong></a><br>{escape(row["email"])}<br>{escape(row["phone"])}</td><td>{escape(row["display_source"])}</td><td><span class="type">AI-suggested: {escape(lead_type_display)}</span></td><td class="brief">{escape(row.get("briefing") or "Briefing not generated.")}<br><button type="button" onclick="copyLead('{escape(copy_id)}')">Copy Lead Briefing</button><textarea id="{escape(copy_id)}" hidden>{escape(copy_text)}</textarea></td><td>{row["activity_count"]}</td><td>{escape(row.get("latest_activity_at") or "")}</td><td>{escape(display_status)}</td></tr>"""
        )
    checked = " checked" if include_tests else ""
    type_options = "".join(
        f'<option value="{x}"{" selected" if expected_type == x else ""}>{x.title()}</option>'
        for x in ("BUYER", "SELLER", "OTHER", "RENTER")
    )
    status_options = "".join(
        f'<option value="{x}"{" selected" if status == x else ""}>{x.title()}</option>'
        for x in ("PENDING", "PROCESSING", "COMPLETED", "FAILED", "SKIPPED")
    )
    page_filters = {
        key: value
        for key, value in {
            "q": q,
            "expected_type": expected_type,
            "status": status,
            "source": source,
            "is_new": str(is_new).lower() if is_new is not None else None,
            "date_from": date_from,
            "date_to": date_to,
            "include_tests": "true" if include_tests else None,
        }.items()
        if value not in (None, "")
    }
    pagination = pagination_html(max(0, offset), has_more, 50, page_filters)
    return shell(
        "SpaceMatch Leads",
        f"""<h2>Leads</h2><div class="cards">{cards}</div><form class="filters"><input name="q" value="{escape(q or '')}" placeholder="Search name, email, phone"><select name="expected_type"><option value="">All types</option>{type_options}</select><select name="status"><option value="">All statuses</option>{status_options}</select><input name="source" value="{escape(source or '')}" placeholder="Exact source"><select name="is_new"><option value="">New or existing</option><option value="true"{" selected" if is_new is True else ""}>New</option><option value="false"{" selected" if is_new is False else ""}>Existing</option></select><input type="date" name="date_from" value="{escape(date_from or '')}"><input type="date" name="date_to" value="{escape(date_to or '')}"><label><input type="checkbox" name="include_tests" value="true"{checked}> Show internal tests</label><button>Filter</button></form><div class="table"><table><thead><tr><th>Contact</th><th>Source</th><th>Expected Type</th><th>Briefing</th><th>Activities</th><th>Latest activity</th><th>Status</th></tr></thead><tbody>{''.join(parts) or '<tr><td colspan="7">No leads found.</td></tr>'}</tbody></table></div><p>{pagination}</p><script>function copyLead(id){{navigator.clipboard.writeText(document.getElementById(id).value)}}</script>""",
    )


@app.get("/events", response_class=HTMLResponse, dependencies=[Depends(auth)])
def events_dashboard(offset: int = 0):
    parts = []
    for row in get_events(limit=100, offset=max(0, offset)):
        data = row["payload"].get("data") or {}
        name = " ".join(
            str(data.get(k) or "") for k in ("leadFirstName", "leadLastName")
        ).strip()
        parts.append(
            f'<tr><td>{escape(row["received_at"])}</td><td>{escape(data.get("activityType") or "")}</td><td>{escape(name or "Unknown Name")}<br>{escape(data.get("leadEmail") or "Not provided")}<br>{escape(data.get("leadPhoneNumber") or "Not provided")}</td><td>{escape(data.get("activitySourceUrl") or "")}</td><td><details><summary>Raw JSON</summary><pre>{escape(json.dumps(row["payload"], indent=2, ensure_ascii=False))}</pre></details></td></tr>'
        )
    return shell(
        "Raw LP Events",
        f'<h2>Raw Events</h2><p class="muted">Original payloads are preserved for authenticated debugging.</p><div class="table"><table><thead><tr><th>Received UTC</th><th>Activity</th><th>Contact</th><th>Source</th><th>Payload</th></tr></thead><tbody>{"".join(parts) or "<tr><td colspan=5>No events.</td></tr>"}</tbody></table></div>',
    )


@app.get("/leads/{lead_id}", response_class=HTMLResponse, dependencies=[Depends(auth)])
def lead_detail(lead_id: str):
    lead, activities = get_lead(lead_id), get_activities(lead_id)
    activity_html = "".join(
        f'<details><summary>{escape(x.get("activity_at") or x["received_at"])} — {escape((x["payload"].get("data") or {}).get("activityType") or "Activity")}</summary><pre>{escape(json.dumps(x["payload"], indent=2, ensure_ascii=False))}</pre></details>'
        for x in activities
    )
    detail = format_lead_briefing(lead)
    technical_source = lead.get("original_lead_source") or "Not provided"
    body = f"""<p><a href="/">← Leads</a></p><h2>{escape(lead["name"])}</h2><p>{escape(lead["email"])} · {escape(lead["phone"])}</p><p><strong>Source:</strong> {escape(lead["display_source"])}<br><span class="muted">Original LP source: {escape(technical_source)}</span></p><p><span class="type">AI-suggested: {escape((lead.get("expected_lead_type") or "Pending").title())}</span> {escape(lead.get("lead_type_detail") or "")}</p><div class="card brief"><strong>Briefing</strong><p id="briefing">{escape(lead.get("briefing") or "Not generated")}</p><small class="muted">Confidence: {escape(lead.get("confidence") or "Unavailable")} · Generated: {escape(lead.get("generated_at") or "Never")}</small></div><p><button onclick="navigator.clipboard.writeText(document.getElementById('briefing').innerText)">Copy Briefing</button> <button onclick="navigator.clipboard.writeText(document.getElementById('copy').value)">Copy Lead Details</button> <button onclick="action('regenerate')">Regenerate Briefing</button> <button onclick="action('retry')">Retry Failed Briefing</button> <button onclick="location.reload()">Refresh</button></p><textarea id="copy" hidden>{escape(detail)}</textarea><h3>Chronological activity history</h3>{activity_html or '<p>No activities.</p>'}<script>async function action(name){{const r=await fetch('/api/leads/{escape(lead_id)}/briefing/'+name,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:'{{}}'}});alert(r.ok?'Briefing queued':await r.text())}}</script>"""
    return shell(lead["name"], body)
