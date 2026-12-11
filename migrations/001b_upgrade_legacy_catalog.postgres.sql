DROP VIEW IF EXISTS mf_credit_card_master;
DROP VIEW IF EXISTS mf_eligibility;
DROP VIEW IF EXISTS mf_rewards;
DROP VIEW IF EXISTS mf_benefits;
DROP VIEW IF EXISTS mf_merchant_offers;
DROP VIEW IF EXISTS mf_employment_rules;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'mf_cards'
          AND column_name = 'confidence_score'
    ) THEN
        ALTER TABLE mf_cards RENAME COLUMN confidence_score TO completeness;
    END IF;
END $$;

ALTER TABLE mf_cards ADD COLUMN IF NOT EXISTS last_fetched_at TIMESTAMPTZ;
UPDATE mf_cards SET last_fetched_at = extracted_at WHERE last_fetched_at IS NULL;
ALTER TABLE mf_cards ALTER COLUMN last_fetched_at SET NOT NULL;

ALTER TABLE mf_cards ADD COLUMN IF NOT EXISTS pending_review BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE mf_history ADD COLUMN IF NOT EXISTS issuer TEXT;
ALTER TABLE mf_history ADD COLUMN IF NOT EXISTS card_name TEXT;
ALTER TABLE mf_history ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ;
UPDATE mf_history SET last_seen_at = extracted_at WHERE last_seen_at IS NULL;
ALTER TABLE mf_history ALTER COLUMN last_seen_at SET NOT NULL;

ALTER TABLE mf_history ADD COLUMN IF NOT EXISTS candidate_hash TEXT;
UPDATE mf_history
SET candidate_hash = encode(sha256(convert_to(candidate::text, 'UTF8')), 'hex')
WHERE candidate_hash IS NULL;
ALTER TABLE mf_history ALTER COLUMN candidate_hash SET NOT NULL;

ALTER TABLE mf_history ADD COLUMN IF NOT EXISTS archive_path TEXT;
CREATE INDEX IF NOT EXISTS mf_history_open_flags ON mf_history(entity_id, verification_status);
