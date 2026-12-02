# SpaceMatch Lead Gateway — Shadow Mode with GPT Lead Briefings

Receive signed LP lead activity, preserve raw events, aggregate unique contacts and optionally generate concise GPT lead briefings in a password-protected dashboard. The application remains in Shadow Mode: there are no Lofty API calls, outbound notifications, CRM writes or lead-routing changes.

## Lead Briefing architecture

- `lp_events` remains the immutable raw-event source of truth.
- `leads` aggregates a contact strictly by `companyId + leadId`. Activities are ordered by `activityAt`; `received_at` remains available for delivery analysis.
- `lead_briefings` stores one current validated result per lead, including model, prompt version, fingerprint, timestamps and token usage.
- `lead_briefing_jobs` is a PostgreSQL-backed queue. The in-process worker atomically claims jobs, uses five-minute leases, recovers abandoned work, retries transient failures and refuses to save a result when the lead fingerprint has changed.
- Rapid activities are debounced for 30 seconds. Duplicate deliveries, unchanged briefing inputs and repeated login activity do not trigger unnecessary model calls.
- Internal tests are recognized only through explicit payload markers or configured exact lead/email identifiers. They remain in raw storage but are excluded from GPT, genuine statistics and default lead lists.

The worker is suitable for the current single-instance Render MVP. PostgreSQL locking prevents duplicate claims if a second instance is temporarily present, but a separately scaled worker is preferable before sustained high volume.

## OpenAI configuration

Create a project API key at <https://platform.openai.com/api-keys> and add it only to Render's secret environment variables. The default `gpt-6-luna` is configurable and selected for focused, cost-sensitive, high-volume summarization. The integration uses the official Python SDK, Responses API, strict Pydantic Structured Outputs, a 30-second timeout and `store=False`.

```dotenv
OPENAI_API_KEY=
OPENAI_MODEL=gpt-6-luna
LEAD_BRIEFING_ENABLED=false
LEAD_BRIEFING_AUTO_GENERATE=true
LEAD_BRIEFING_BACKFILL_ON_STARTUP=false
LEAD_BRIEFING_MAX_CONCURRENCY=2
LEAD_BRIEFING_MAX_RETRIES=3
LEAD_BRIEFING_DEBOUNCE_SECONDS=30
LEAD_BRIEFING_TIMEOUT_SECONDS=30
INTERNAL_TEST_LEAD_IDS=
INTERNAL_TEST_EMAILS=
```

Keep `LEAD_BRIEFING_ENABLED=false` through the first deployment and migration review. Never enable `LEAD_BRIEFING_BACKFILL_ON_STARTUP` for routine deployments; the explicit CLI is safer and resumable.

Contact names, emails and phone numbers are extracted locally and are not part of the model input. Free-text email/phone patterns are redacted, irrelevant identifiers are removed and prompts/responses are not logged. `store=False` avoids Responses API application-state storage, but it does not by itself mean zero retention: default API abuse-monitoring logs may retain customer content for up to 30 days. Zero Data Retention or Modified Abuse Monitoring requires eligible account approval and must be verified in the OpenAI project settings before making any such claim. See <https://developers.openai.com/api/docs/guides/your-data>.

## Database migration

The migration is additive and must be reviewed before it is run against Supabase. It creates normalized lead, briefing and job tables, adds two nullable indexing columns to `lp_events`, enables RLS on the new lead tables and revokes Supabase `anon` and `authenticated` access. The backend database owner continues to use its direct PostgreSQL connection.

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/001_lead_briefings.sql
```

Do not run this command against production until approved. Take the normal Supabase backup/snapshot first and verify the target hostname without printing credentials.

## Existing-lead backfill

The dry run neither modifies data nor calls OpenAI:

```bash
python generate_lead_briefings.py --dry-run
python generate_lead_briefings.py --dry-run --limit 10
python generate_lead_briefings.py --dry-run --lead-id LP_LEAD_ID
```

After migration and explicit approval, enable briefing generation and run the resumable backfill. Existing briefings whose content fingerprint is current are skipped.

```bash
export LEAD_BRIEFING_ENABLED=true
python generate_lead_briefings.py --backfill --limit 10
python generate_lead_briefings.py --backfill
python generate_lead_briefings.py --failed-only
```

An interrupted command is safe to rerun. Jobs are unique by lead and input fingerprint. `--failed-only` resets only terminal failed jobs.

## Tests and synthetic OpenAI smoke test

Automated tests mock the provider and never make paid calls:

```bash
python -m pytest -q
python -m py_compile app.py database.py lead_service.py briefing_service.py job_service.py generate_lead_briefings.py smoke_test_openai.py
```

The live smoke test is deliberately separate, uses entirely synthetic data and incurs an API charge:

```bash
OPENAI_API_KEY=... OPENAI_MODEL=gpt-6-luna python smoke_test_openai.py
```

Do not use a real lead in the smoke test.

## Render rollout and independent verification

1. Review the diff, take a database backup and run the additive migration.
2. Deploy with all new variables present but `LEAD_BRIEFING_ENABLED=false`.
3. Verify `/health`, authenticated `/`, authenticated `/events`, and a genuine signed LP delivery independently. A successful deployment alone does not verify these.
4. Run `python generate_lead_briefings.py --dry-run` from a trusted Render shell and compare the unique-contact count.
5. Run the synthetic OpenAI smoke test and verify structured output plus token counts. This tests OpenAI, not the job queue.
6. Set `LEAD_BRIEFING_ENABLED=true`, restart, and run `--backfill --limit 10` first. Verify `lead_briefing_jobs`, dashboard results, model name and token usage before the full backfill.
7. Submit one coordinated, explicitly marked LP test contact. Confirm the webhook returns promptly, a pending job appears, and the briefing later completes. This tests incoming automatic generation separately from backfill.
8. Monitor structured `lead_briefing` logs for `job_created`, `generation_started`, `generation_completed`, `generation_failed`, retries and stale skips. Logs contain categories and counts, not prompts, payloads, contacts or secrets.

The app continues ingesting LP events when briefing generation is disabled, the API key is missing, OpenAI is unavailable or a job reaches terminal failure. Failed jobs remain visible and retryable. The last valid briefing remains stored while a replacement job runs.

## Authenticated lead interfaces

- UI: `/` or `/leads`, `/leads/{id}`, `/events`
- JSON: `/api/leads`, `/api/leads/{id}`, `/api/leads/{id}/activities`, `/api/leads/{id}/briefing`, `/api/events`, `/api/briefings/stats`
- Actions: `POST /api/leads/{id}/briefing/regenerate`, `POST /api/leads/{id}/briefing/retry`

All lead/event routes require HTTP Basic authentication. POST actions additionally require JSON and reject cross-origin browser requests. HTML output is escaped. `/health` contains no private data.

## Deploy on Render
1. This repository is public. Re-run the secret/PII review before pushing and keep every credential in Render environment variables only. Create the Python web service in the same region as Supabase and prefer an always-on instance.
2. Build command: `pip install -r requirements.txt`
3. Start command: `uvicorn app:app --host 0.0.0.0 --port $PORT`
4. Health check path: `/health`.
5. Configure `DATABASE_URL`, the exact existing `LP_WEBHOOK_URL`, `LP_WEBHOOK_SECRET`, `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD`, and the Lead Briefing variables above. Do not add LP API credentials to the web service. Generate secrets with `openssl rand -hex 32`.
6. Visit `/health` and `/` and verify that the dashboard requires authentication. Do not modify or recreate the existing LP webhook subscription for this rollout.

## Existing webhook subscription

`manage_webhook.py` is retained for historical administration, but it is not part of the Lead Briefing rollout. Do not create, update or delete LP subscriptions. The existing signed `/webhooks/lp` contract and LP-to-Lofty workflow remain unchanged.

## Test
Use an owned email and consented phone, a unique test name, and coordinate with the team: existing automation can still contact your test identity. Submit contact, buyer-access, IDX signup/contact agent and valuation forms independently. Refresh the authenticated dashboard and compare LP and Lofty records. Repeated events from one lead are normal. Missing identity fields are allowed. Anonymous non-capture activity and clearly other-domain URLs are ignored; relative/empty URLs retained for diagnosis. This is an event inbox, not a canonical contact database. All stored fields are raw LP data, including potentially private data; limit access and delete the disposable database when done. No automated retention in this MVP.

## Local run
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt pytest httpx
cp .env.example .env
# edit .env with random values, then:
set -a; source .env; set +a
uvicorn app:app --reload
python -m pytest -q
```
Tests simulate LP signatures using local SQLite. Production PostgreSQL and live webhook deliveries are not tested by these tests. The receiver requires signed requests and a timestamp within five minutes. See https://docs.luxurypresence.com/reference/webhookcontroller_createwebhook for the signature and retry contract.

## Synthetic deployed-endpoint diagnostic
This sends a clearly labelled synthetic event, not a genuine LP event. It uses
the exact production signing inputs but does not prove that the LP subscription
has the same URL and secret. Run it only from a trusted terminal; do not put the
secret in shell history or source control.

```bash
read -rsp 'Webhook signing secret (same as Render): ' LP_WEBHOOK_SECRET; echo; export LP_WEBHOOK_SECRET
export LP_WEBHOOK_URL='https://leads-routing-for-calling.onrender.com/webhooks/lp'
python send_synthetic_webhook.py
```

The response should be `HTTP 200 {"status":"stored"}` and the dashboard row is
labelled `SYNTHETIC WEBHOOK DIAGNOSTIC`. Render logs contain authentication,
parsing and insertion status but never the secret, complete signature, delivery
ID, or payload. A successful synthetic request verifies the deployed receiver's
configured URL and secret; it does not verify LP's stored subscription values.
