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
SOURCE_LABELS = {
    "GOOGLE_SIGN_ON": "Google sign-on",
    "HOME_VALUE": "Home valuation",
    "HOME_SEARCH": "Property search",
    "CONTACT_INQUIRY": "Contact inquiry",
    "PROPERTY_ACCESS": "Property inquiry",
    "FORCED_LEAD_CAPTURE": "Property registration",
    "NEWSLETTER_SIGNUP": "Newsletter signup",
    "SIGNUP": "Website registration",
    "LOGIN": "Website login",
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
    if value is None or isinstance(value, (bool, dict, list, tuple, set)):
        return None
    value = str(value).strip()
    return value or None


def clean_phone(value):
    """Return an LP phone as text, rejecting Boolean and false-like placeholders."""
    if isinstance(value, bool):
        return None
    value = clean_value(value)
    if not value or value.casefold() in {
        "false",
        "true",
        "null",
        "none",
        "nan",
        "undefined",
    }:
        return None
    if len(re.sub(r"\D", "", value)) < 7:
        return None
    return value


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
    def configured(name):
        raw = os.getenv(name, "")
        return {
            value.strip().strip('"\'').casefold()
            for value in re.split(r"[,;\n]", raw)
            if value.strip().strip('"\'')
        }

    return {
        "lead_ids": configured("INTERNAL_TEST_LEAD_IDS"),
        "emails": configured("INTERNAL_TEST_EMAILS"),
    }


def is_synthetic_diagnostic(payload, data):
    return bool(
        payload.get("syntheticDiagnostic")
        or data.get("syntheticDiagnostic")
        or payload.get("companyId") == "synthetic-diagnostic-not-luxury-presence"
    )


def is_internal_test(payload, data):
    markers = marker_values()
    lead_id = (clean_value(data.get("leadId")) or "").casefold()
    email = (clean_value(data.get("leadEmail")) or "").casefold()
    tags = data.get("leadTags") or []
    tag_text = " ".join(
        str(x.get("name") if isinstance(x, dict) else x) for x in tags
    ).lower()
    explicit = bool(
        data.get("isInternalTest")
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


def briefing_activity(data, activity_at, received_at):
    """Build a model-friendly activity without contact or delivery identifiers."""
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    form_answers = []
    for field in data.get("formCustomFields") or []:
        if not isinstance(field, dict):
            continue
        label = clean_value(field.get("label") or field.get("name") or field.get("key"))
        value = field.get("value")
        if label and value not in EMPTY and not isinstance(value, bool):
            form_answers.append({"question": label, "answer": value})

    explicit_interest = meta.get("interest")
    if not explicit_interest:
        for answer in form_answers:
            if "interest" in answer["question"].casefold():
                explicit_interest = answer["answer"]
                break

    qualification_keys = {
        "timeline",
        "financing",
        "workingWithAgent",
        "triggerSource",
    }
    relevant_terms = (
        "budget",
        "price",
        "bed",
        "bath",
        "timeline",
        "financ",
        "agent",
        "sell",
        "buy",
        "valuation",
        "property",
        "lease",
        "rent",
        "interest",
    )
    qualification = {
        key: value
        for key, value in sorted(meta.items())
        if value not in EMPTY
        and (
            key in qualification_keys
            or any(term in key.casefold() for term in relevant_terms)
        )
    }
    property_details = {
        key: data.get(key)
        for key in (
            "activityListingMlsId",
            "activityListingAddress",
            "activityListingCity",
            "activityListingState",
            "activityListingZip",
        )
        if data.get(key) not in EMPTY
    }
    for key in ("valuation", "property", "params"):
        if meta.get(key) not in EMPTY:
            property_details[key] = meta[key]

    activity = {
        "activity_at": activity_at,
        "received_at": received_at,
        **meaningful_data(data),
    }
    activity.update(
        {
            "customer_message": data.get("activityMessage") or None,
            "explicit_interest": explicit_interest,
            "form_answers": form_answers,
            "property_details": property_details,
            "qualification": qualification,
            "marketing_attribution": {
                key: value
                for key, value in {
                    "utm_source": data.get("activityUtmSource"),
                    "utm_campaign": (
                        unquote(str(data["activityUtmCampaign"]))
                        if data.get("activityUtmCampaign")
                        else None
                    ),
                    "utm_medium": meta.get("utm_medium"),
                }.items()
                if value not in EMPTY
            },
        }
    )
    return {key: value for key, value in activity.items() if value not in EMPTY}


def human_readable_source(lead):
    summary = clean_value(lead.get("source_summary"))
    summary = SOURCE_LABELS.get(summary, summary)
    technical = clean_value(lead.get("original_lead_source"))
    source = summary or SOURCE_LABELS.get(technical, technical)
    if not source:
        source = "SpaceMatch website"

    page = normalize_url(lead.get("source_page"))
    if page:
        parts = urlsplit(page)
        page_label = f"{parts.hostname}{unquote(parts.path or '/')}"
        if page_label.casefold() not in source.casefold():
            source = f"{source} — {page_label}"

    campaign = clean_value(lead.get("marketing_campaign"))
    if campaign and campaign.casefold() not in source.casefold():
        source = f"{source} / {campaign}"
    return source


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
    synthetic = False
    activities = []
    for activity_at, received_at, payload, data in parsed:
        # Iterating in activity time means only valid chronologically newer values replace known data.
        for field, key in (
            ("first_name", "leadFirstName"),
            ("last_name", "leadLastName"),
            ("email", "leadEmail"),
            ("phone", "leadPhoneNumber"),
        ):
            cleaned = clean_phone(data.get(key)) if field == "phone" else clean_value(data.get(key))
            if cleaned:
                contact[field] = cleaned
        new_phone = clean_phone(data.get("newPhoneNumber"))
        if new_phone:
            contact["phone"] = new_phone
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
        synthetic = synthetic or is_synthetic_diagnostic(payload, data)
        activities.append(briefing_activity(data, activity_at, received_at))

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
        "is_synthetic_diagnostic": synthetic,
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
    aggregates = aggregate_all_events(conn)
    results = []
    for aggregate in aggregates:
        normalized, changed = persist_aggregate(conn, aggregate)
        if normalized:
            results.append((normalized, changed))
    return results


def aggregate_all_events(conn):
    groups = {}
    for row in conn.execute(select(events)).mappings():
        try:
            identity = event_identity(json.loads(row["payload"]))
        except (json.JSONDecodeError, TypeError):
            continue
        if all(identity):
            groups.setdefault(identity, []).append(row)
    return [aggregate_payloads(rows) for rows in groups.values()]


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
