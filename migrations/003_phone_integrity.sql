-- Run only after reconcile_leads.py --apply has repaired existing rows.
BEGIN;
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'ck_leads_phone_not_boolean'
      AND conrelid = 'leads'::regclass
  ) THEN
    ALTER TABLE leads ADD CONSTRAINT ck_leads_phone_not_boolean
      CHECK (
        phone IS NULL OR lower(btrim(phone)) NOT IN
          ('false', 'true', 'null', 'none', 'nan', 'undefined')
      );
  END IF;
END $$;
COMMIT;
