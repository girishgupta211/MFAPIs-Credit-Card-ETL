DROP VIEW IF EXISTS mf_credit_card_master;
CREATE VIEW mf_credit_card_master AS
SELECT
    card_id,
    issuer_id,
    card_name,
    official_url,
    source_url,
    (payload->>'joining_fee')::numeric AS joining_fee,
    (payload->>'annual_fee')::numeric AS annual_fee,
    COALESCE(payload->'fee_options', '[]'::jsonb) AS fee_options,
    data_status,
    completeness,
    pending_review,
    last_fetched_at,
    last_verified_at,
    version
FROM mf_cards;

DROP VIEW IF EXISTS mf_eligibility;
CREATE VIEW mf_eligibility AS
SELECT
    card_id,
    (payload->>'minimum_age')::integer AS minimum_age,
    (payload->>'maximum_age')::integer AS maximum_age,
    (payload->>'minimum_monthly_salary')::numeric AS minimum_monthly_salary,
    (payload->>'minimum_annual_income')::numeric AS minimum_annual_income,
    payload->>'employment_type' AS employment_type,
    COALESCE(payload->'eligibility_notes', '[]'::jsonb) AS eligibility_notes
FROM mf_cards;

DROP VIEW IF EXISTS mf_rewards;
CREATE VIEW mf_rewards AS
SELECT card_id, r.*
FROM mf_cards
CROSS JOIN LATERAL jsonb_to_recordset(COALESCE(payload->'rewards', '[]'::jsonb)) AS r(
    spend_category text,
    reward_type text,
    reward_rate numeric,
    reward_unit text,
    rate_is_maximum boolean,
    monthly_cap numeric,
    statement_cycle_cap numeric,
    exclusions text,
    evidence text
);

DROP VIEW IF EXISTS mf_benefits;
CREATE VIEW mf_benefits AS
SELECT card_id, b.*
FROM mf_cards
CROSS JOIN LATERAL jsonb_to_recordset(COALESCE(payload->'benefits', '[]'::jsonb)) AS b(
    benefit_type text,
    benefit_description text,
    frequency text,
    conditions text
);

DROP VIEW IF EXISTS mf_merchant_offers;
CREATE VIEW mf_merchant_offers AS
SELECT card_id, o.*
FROM mf_cards
CROSS JOIN LATERAL jsonb_to_recordset(COALESCE(payload->'merchant_offers', '[]'::jsonb)) AS o(
    description text,
    source_url text
);

DROP VIEW IF EXISTS mf_employment_rules;
CREATE VIEW mf_employment_rules AS
SELECT card_id, e.*
FROM mf_cards
CROSS JOIN LATERAL jsonb_to_recordset(COALESCE(payload->'eligibility_rules', '[]'::jsonb)) AS e(
    employment_type text,
    minimum_age integer,
    maximum_age integer,
    minimum_monthly_salary numeric,
    minimum_annual_income numeric,
    income_evidence text,
    age_evidence text
);
