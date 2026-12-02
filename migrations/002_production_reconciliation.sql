-- Additive PostgreSQL migration for production reconciliation.
-- Run before deploying code that references is_synthetic_diagnostic.
BEGIN;
ALTER TABLE leads
  ADD COLUMN IF NOT EXISTS is_synthetic_diagnostic boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS ix_leads_synthetic_status
  ON leads(is_synthetic_diagnostic);
COMMIT;
