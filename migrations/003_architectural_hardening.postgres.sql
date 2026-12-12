-- Principal Data Architect hardening migration for PostgreSQL:
-- 1) Audit & run-lineage columns on mf_history (safe for brownfield upgrades)
-- 2) Engine-enforced single open review flag invariant
-- 3) JSONB GIN & expression indexes for consumer decision-profile queries
-- 4) Operational mf_review_queue view

ALTER TABLE mf_history ADD COLUMN IF NOT EXISTS run_id UUID;
ALTER TABLE mf_history ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;
ALTER TABLE mf_history ADD COLUMN IF NOT EXISTS reviewed_by TEXT;

-- Safely supersede any legacy duplicate open flags before adding the partial unique index
WITH ranked_open AS (
    SELECT observation_id,
           ROW_NUMBER() OVER (PARTITION BY entity_id ORDER BY last_seen_at DESC, extracted_at DESC) AS rn
    FROM mf_history
    WHERE verification_status = 'flagged'
)
UPDATE mf_history
SET verification_status = 'superseded'
WHERE observation_id IN (SELECT observation_id FROM ranked_open WHERE rn > 1);

CREATE UNIQUE INDEX IF NOT EXISTS mf_history_one_open_flag
    ON mf_history(entity_id)
    WHERE verification_status = 'flagged';

CREATE INDEX IF NOT EXISTS mf_cards_issuer ON mf_cards(issuer_id);
CREATE INDEX IF NOT EXISTS mf_cards_freshness ON mf_cards(last_fetched_at, last_verified_at);
CREATE INDEX IF NOT EXISTS mf_cards_pending_review ON mf_cards(last_fetched_at) WHERE pending_review = TRUE;

CREATE INDEX IF NOT EXISTS mf_history_queue ON mf_history(verification_status, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS mf_history_content_hash ON mf_history(content_hash);
CREATE INDEX IF NOT EXISTS mf_history_run ON mf_history(run_id);
CREATE INDEX IF NOT EXISTS mf_runs_started ON mf_runs(started_at DESC);

-- PostgreSQL JSONB GIN and functional expression indexes for sub-ms filtering on mf_card_decision_profile
CREATE INDEX IF NOT EXISTS mf_cards_payload_gin
    ON mf_cards USING GIN (payload jsonb_path_ops);
CREATE INDEX IF NOT EXISTS mf_cards_annual_fee_idx
    ON mf_cards (((payload->>'annual_fee')::numeric))
    WHERE payload->>'annual_fee' IS NOT NULL;
CREATE INDEX IF NOT EXISTS mf_cards_forex_idx
    ON mf_cards (((payload->>'forex_markup_pct')::numeric))
    WHERE payload->>'forex_markup_pct' IS NOT NULL;
CREATE INDEX IF NOT EXISTS mf_cards_upi_idx
    ON mf_cards (card_id)
    WHERE (payload->>'upi_enabled')::boolean IS TRUE;

-- Operational review queue view joining open flagged observations with current verified state
DROP VIEW IF EXISTS mf_review_queue;
CREATE VIEW mf_review_queue AS
SELECT
    h.observation_id,
    h.entity_id AS card_id,
    COALESCE(i.name, h.issuer) AS issuer,
    COALESCE(c.card_name, h.card_name) AS card_name,
    h.base_version,
    h.source_url,
    h.source_type,
    h.extracted_at AS first_seen_at,
    h.last_seen_at,
    h.content_hash,
    h.candidate_hash,
    h.archive_path,
    h.issues,
    c.payload AS current_payload,
    h.candidate AS candidate_payload,
    h.run_id
FROM mf_history h
LEFT JOIN mf_cards c ON c.card_id = h.entity_id
LEFT JOIN mf_issuers i ON i.issuer_id = c.issuer_id
WHERE h.verification_status = 'flagged'
ORDER BY h.last_seen_at DESC;
