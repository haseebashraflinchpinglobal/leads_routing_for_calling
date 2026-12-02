"""Explicit, paid OpenAI smoke test using synthetic data only."""

from briefing_service import OpenAIBriefingProvider

SYNTHETIC_LEAD = {
    "original_lead_source": "Synthetic acceptance test",
    "source_website": "example.test",
    "source_page": "https://example.test/contact",
    "marketing_campaign": "synthetic-buyer-test",
    "activities": [
        {
            "activity_at": "2026-01-01T12:00:00+00:00",
            "activityType": "CONTACT_INQUIRY",
            "activityMessage": "I want to buy a home in Chicago.",
        }
    ],
}


if __name__ == "__main__":
    result, usage = OpenAIBriefingProvider().generate(SYNTHETIC_LEAD)
    print(result.model_dump_json(indent=2))
    print(
        {
            "model": usage["model"],
            "input_tokens": usage["input_tokens"],
            "output_tokens": usage["output_tokens"],
        }
    )
