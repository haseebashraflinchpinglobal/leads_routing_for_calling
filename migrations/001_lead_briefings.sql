-- Additive PostgreSQL migration for Lead Briefing MVP v2.
-- Run with the backend database owner. No existing rows are deleted or modified.
BEGIN;

ALTER TABLE lp_events ADD COLUMN IF NOT EXISTS company_id text;
ALTER TABLE lp_events ADD COLUMN IF NOT EXISTS activity_at varchar(40);

CREATE TABLE IF NOT EXISTS leads (
  id varchar(36) PRIMARY KEY, company_id text NOT NULL, lp_lead_id text NOT NULL,
  first_name text, last_name text, email text, phone text, original_lead_source text,
  source_website text, source_page text, marketing_campaign text, latest_activity_at varchar(40),
  first_seen_at varchar(40) NOT NULL, last_seen_at varchar(40) NOT NULL,
  activity_count integer NOT NULL DEFAULT 0, is_new_contact boolean NOT NULL DEFAULT false,
  is_internal_test boolean NOT NULL DEFAULT false, input_fingerprint varchar(64),
  created_at varchar(40) NOT NULL, updated_at varchar(40) NOT NULL,
  CONSTRAINT uq_leads_company_lp_lead UNIQUE (company_id, lp_lead_id)
);
CREATE TABLE IF NOT EXISTS lead_briefings (
  id varchar(36) PRIMARY KEY, lead_id varchar(36) NOT NULL UNIQUE REFERENCES leads(id) ON DELETE CASCADE,
  source_summary text NOT NULL, expected_lead_type varchar(16) NOT NULL, lead_type_detail text,
  possible_intents text NOT NULL, confidence varchar(16) NOT NULL, briefing text NOT NULL,
  input_fingerprint varchar(64) NOT NULL, model_name text NOT NULL, prompt_version text NOT NULL,
  input_tokens integer, output_tokens integer, generation_status varchar(16) NOT NULL,
  generated_at varchar(40) NOT NULL, updated_at varchar(40) NOT NULL
);
CREATE TABLE IF NOT EXISTS lead_briefing_jobs (
  id varchar(36) PRIMARY KEY, lead_id varchar(36) NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
  input_fingerprint varchar(64) NOT NULL, status varchar(16) NOT NULL, attempt_count integer NOT NULL DEFAULT 0,
  scheduled_at varchar(40) NOT NULL, claimed_at varchar(40), lease_expires_at varchar(40),
  last_error_category text, created_at varchar(40) NOT NULL, updated_at varchar(40) NOT NULL,
  CONSTRAINT uq_briefing_job_input UNIQUE (lead_id, input_fingerprint)
);
CREATE INDEX IF NOT EXISTS ix_leads_latest_activity ON leads(latest_activity_at);
CREATE INDEX IF NOT EXISTS ix_leads_test_status ON leads(is_internal_test);
CREATE INDEX IF NOT EXISTS ix_briefing_jobs_claim ON lead_briefing_jobs(status, scheduled_at);
CREATE INDEX IF NOT EXISTS ix_briefing_jobs_lead ON lead_briefing_jobs(lead_id);

ALTER TABLE leads ENABLE ROW LEVEL SECURITY;
ALTER TABLE lead_briefings ENABLE ROW LEVEL SECURITY;
ALTER TABLE lead_briefing_jobs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON leads, lead_briefings, lead_briefing_jobs FROM anon, authenticated;
COMMIT;
