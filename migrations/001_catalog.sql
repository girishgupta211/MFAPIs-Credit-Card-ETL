CREATE TABLE IF NOT EXISTS mf_issuers (
    issuer_id UUID PRIMARY KEY,
    name TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS mf_cards (
    card_id UUID PRIMARY KEY,
    issuer_id UUID NOT NULL REFERENCES mf_issuers(issuer_id),
    card_name TEXT NOT NULL,
    official_url TEXT UNIQUE NOT NULL,
    source_url TEXT NOT NULL,
    extracted_at TIMESTAMPTZ NOT NULL,
    last_fetched_at TIMESTAMPTZ NOT NULL,
    last_verified_at TIMESTAMPTZ NOT NULL,
    data_status TEXT NOT NULL CHECK (
        data_status IN ('partial', 'mapped_partial', 'official_document_fallback', 'reviewed', 'retired')
    ),
    completeness NUMERIC NOT NULL CHECK (completeness >= 0 AND completeness <= 1),
    pending_review BOOLEAN NOT NULL DEFAULT FALSE,
    version INTEGER NOT NULL CHECK (version >= 1),
    payload JSONB NOT NULL,
    UNIQUE(issuer_id, card_name)
);

CREATE TABLE IF NOT EXISTS mf_runs (
    run_id UUID PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    report JSONB NOT NULL
);

CREATE TABLE IF NOT EXISTS mf_history (
    observation_id UUID PRIMARY KEY,
    entity_id UUID NOT NULL,
    run_id UUID,
    issuer TEXT,
    card_name TEXT,
    source_url TEXT NOT NULL,
    source_type TEXT NOT NULL,
    extracted_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    content_hash TEXT NOT NULL,
    candidate_hash TEXT NOT NULL,
    archive_path TEXT,
    verification_status TEXT NOT NULL CHECK (
        verification_status IN ('inserted', 'unchanged', 'updated', 'flagged', 'approved', 'rejected', 'superseded')
    ),
    reviewed_at TIMESTAMPTZ,
    reviewed_by TEXT,
    candidate JSONB NOT NULL,
    issues JSONB NOT NULL,
    base_version INTEGER NOT NULL CHECK (base_version >= 0)
);

CREATE INDEX IF NOT EXISTS mf_cards_issuer ON mf_cards(issuer_id);
CREATE INDEX IF NOT EXISTS mf_cards_freshness ON mf_cards(last_fetched_at, last_verified_at);
CREATE INDEX IF NOT EXISTS mf_cards_pending_review ON mf_cards(last_fetched_at) WHERE pending_review = TRUE;

CREATE INDEX IF NOT EXISTS mf_history_entity ON mf_history(entity_id, extracted_at);
CREATE INDEX IF NOT EXISTS mf_history_open_flags ON mf_history(entity_id, verification_status);
CREATE UNIQUE INDEX IF NOT EXISTS mf_history_one_open_flag ON mf_history(entity_id) WHERE verification_status = 'flagged';
CREATE INDEX IF NOT EXISTS mf_history_queue ON mf_history(verification_status, last_seen_at);
CREATE INDEX IF NOT EXISTS mf_history_content_hash ON mf_history(content_hash);
CREATE INDEX IF NOT EXISTS mf_history_run ON mf_history(run_id);

CREATE INDEX IF NOT EXISTS mf_runs_started ON mf_runs(started_at);
