import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit, urlunsplit

from sqlalchemy import and_, select

from database import events, leads, utcnow

EMPTY = (None, "", [], {})
VOLATILE_KEYS = {
    "deliveryId",
    "webhookId",
    "integrationId",
    "received_at",
    "trackingId",
    "visitorId",
    "sessionId",
    "ipAddress",
    "signature",
}
BRIEFING_FIELDS = {
    "leadSource",
    "submissionSource",
    "leadOrigin",
    "activityType",
    "activityAction",
    "activityMessage",
    "activitySourceUrl",
    "activityAt",
    "isNewLead",
    "statusType",
    "formCustomFields",
    "leadTags",
    "activityListingMlsId",
    "activityListingAddress",
    "activityListingCity",
    "activityListingState",
    "activityListingZip",
    "activityUtmSource",
    "activityUtmCampaign",
    "assignedAgent",
    "meta",
}


def parse_timestamp(value, fallback=""):
    if not value:
        return fallback
    text = str(value).strip()
    try:
        return (
            datetime.fromisoformat(text.replace("Z", "+00:00"))
            .astimezone(timezone.utc)
            .isoformat()
        )
    except (ValueError, TypeError):
        return text


def clean_value(value):
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def normalize_url(value):
    value = clean_value(value)
    if not value:
        return None
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        if not host:
            return value
        netloc = host + (f":{parts.port}" if parts.port else "")
        path = unquote(parts.path or "/")
        return urlunsplit((parts.scheme.lower() or "https", netloc, path, "", ""))
    except (ValueError, UnicodeError):
        return value


def marker_values():
    return {
        "lead_ids": {
            x.strip()
            for x in os.getenv("INTERNAL_TEST_LEAD_IDS", "").split(",")
            if x.strip()
        },
        "emails": {
            x.strip().lower()
            for x in os.getenv("INTERNAL_TEST_EMAILS", "").split(",")
            if x.strip()
        },
    }


def is_internal_test(payload, data):
    markers = marker_values()
    lead_id = clean_value(data.get("leadId"))
    email = (clean_value(data.get("leadEmail")) or "").lower()
    tags = data.get("leadTags") or []
    tag_text = " ".join(
        str(x.get("name") if isinstance(x, dict) else x) for x in tags
    ).lower()
    explicit = bool(
        payload.get("syntheticDiagnostic")
        or data.get("syntheticDiagnostic")
        or data.get("isInternalTest")
        or payload.get("companyId") == "synthetic-diagnostic-not-luxury-presence"
        or re.search(r"\b(?:synthetic|internal)[-_ ](?:test|diagnostic)\b", tag_text)
    )
    return explicit or lead_id in markers["lead_ids"] or email in markers["emails"]


def event_identity(payload):
    data = payload.get("data") or {}
    company_id = clean_value(payload.get("companyId") or data.get("companyId"))
    lead_id = clean_value(data.get("leadId"))
    return company_id, lead_id


def meaningful_data(data):
    result = {}
    for key in sorted(BRIEFING_FIELDS):
        value = data.get(key)
        if value in EMPTY:
            continue
        if key == "activitySourceUrl":
            value = normalize_url(value)
        elif key == "activityUtmCampaign":
            value = unquote(str(value))
        elif key == "meta" and isinstance(value, dict):
            value = {
                k: v
                for k, v in sorted(value.items())
                if k not in VOLATILE_KEYS and v not in EMPTY
            }
        result[key] = value
    return result


def aggregate_payloads(rows):
    parsed = []
    for row in rows:
        payload = json.loads(row["payload"])
        data = payload.get("data") or {}
        company_id, lead_id = event_identity(payload)
        if not company_id or not lead_id:
            continue
        activity_at = parse_timestamp(data.get("activityAt"), row["received_at"])
        parsed.append((activity_at, row["received_at"], payload, data))
    parsed.sort(key=lambda item: (item[0], item[1]))
    if not parsed:
        return None

    first = parsed[0]
    latest = parsed[-1]
    company_id, lead_id = event_identity(first[2])
    contact = {"first_name": None, "last_name": None, "email": None, "phone": None}
    source = None
    website = None
    source_page = None
    campaign = None
    new_contact = False
    internal = False
    activities = []
    for activity_at, received_at, payload, data in parsed:
        # Iterating in activity time means only valid chronologically newer values replace known data.
        for field, key in (
            ("first_name", "leadFirstName"),
            ("last_name", "leadLastName"),
            ("email", "leadEmail"),
            ("phone", "leadPhoneNumber"),
        ):
            if clean_value(data.get(key)):
                contact[field] = clean_value(data[key])
        if clean_value(data.get("newPhoneNumber")):
            contact["phone"] = clean_value(data["newPhoneNumber"])
        source = clean_value(data.get("leadSource")) or source
        normalized = normalize_url(data.get("activitySourceUrl"))
        if normalized:
            website = urlsplit(normalized).hostname or website
            source_page = normalized
        campaign = (
            unquote(str(data.get("activityUtmCampaign")))
            if data.get("activityUtmCampaign")
            else campaign
        )
        new_contact = new_contact or data.get("isNewLead") is True
        internal = internal or is_internal_test(payload, data)
        activities.append(
            {
                "activity_at": activity_at,
                "received_at": received_at,
                **meaningful_data(data),
            }
        )

    fingerprint_activities = []
    seen = set()
    for activity in activities:
        canonical = {k: v for k, v in activity.items() if k not in {"received_at"}}
        if canonical.get("activityType") == "LOGIN":
            canonical.pop("activity_at", None)
            canonical.pop("activityAt", None)
        encoded = json.dumps(
            canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        if encoded not in seen:
            seen.add(encoded)
            fingerprint_activities.append(canonical)
    fingerprint_input = json.dumps(
        fingerprint_activities,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return {
        "company_id": company_id,
        "lp_lead_id": lead_id,
        **contact,
        "original_lead_source": source,
        "source_website": website,
        "source_page": source_page,
        "marketing_campaign": campaign,
        "latest_activity_at": latest[0],
        "first_seen_at": min(x[1] for x in parsed),
        "last_seen_at": max(x[1] for x in parsed),
        "activity_count": len(parsed),
        "is_new_contact": new_contact,
        "is_internal_test": internal,
        "input_fingerprint": hashlib.sha256(fingerprint_input.encode()).hexdigest(),
        "activities": activities,
    }


def rows_for_identity(conn, company_id, lp_lead_id):
    # Raw payloads remain the source of truth. This works for legacy rows before
    # company_id was added because those rows are included and filtered in Python.
    rows = conn.execute(select(events)).mappings().all()
    result = []
    for row in rows:
        try:
            identity = event_identity(json.loads(row["payload"]))
        except (json.JSONDecodeError, TypeError):
            continue
        if identity == (company_id, lp_lead_id):
            result.append(row)
    return result


def upsert_lead(conn, company_id, lp_lead_id):
    aggregate = aggregate_payloads(rows_for_identity(conn, company_id, lp_lead_id))
    if not aggregate:
        return None, False
    return persist_aggregate(conn, aggregate)


def persist_aggregate(conn, aggregate):
    company_id = aggregate["company_id"]
    lp_lead_id = aggregate["lp_lead_id"]
    existing = (
        conn.execute(
            select(leads).where(
                and_(leads.c.company_id == company_id, leads.c.lp_lead_id == lp_lead_id)
            )
        )
        .mappings()
        .first()
    )
    now = utcnow()
    values = {k: v for k, v in aggregate.items() if k != "activities"}
    if existing:
        changed = existing["input_fingerprint"] != values["input_fingerprint"]
        conn.execute(
            leads.update()
            .where(leads.c.id == existing["id"])
            .values(**values, updated_at=now)
        )
        lead_id = existing["id"]
    else:
        changed = True
        lead_id = str(uuid.uuid4())
        conn.execute(
            leads.insert().values(id=lead_id, **values, created_at=now, updated_at=now)
        )
    return {"id": lead_id, **values, "activities": aggregate["activities"]}, changed


def rebuild_all_leads(conn):
    groups = {}
    for row in conn.execute(select(events)).mappings():
        try:
            identity = event_identity(json.loads(row["payload"]))
        except (json.JSONDecodeError, TypeError):
            continue
        if all(identity):
            groups.setdefault(identity, []).append(row)
    results = []
    for _identity, rows in groups.items():
        normalized, changed = persist_aggregate(conn, aggregate_payloads(rows))
        if normalized:
            results.append((normalized, changed))
    return results


def briefing_input(lead):
    return {
        "source": {
            "platform": "Luxury Presence",
            "lead_source": lead.get("original_lead_source"),
            "website": lead.get("source_website"),
            "source_page": lead.get("source_page"),
            "campaign": lead.get("marketing_campaign"),
        },
        "activities": lead.get("activities", []),
    }
