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

DROP VIEW IF EXISTS mf_card_decision_profile;
CREATE VIEW mf_card_decision_profile AS
SELECT
    c.card_id,
    i.name AS issuer,
    c.card_name,
    c.official_url,
    c.source_url,
    COALESCE(c.payload->'card_network', '[]'::jsonb) AS card_network,
    COALESCE(c.payload->'card_category', '[]'::jsonb) AS card_category,
    (c.payload->>'upi_enabled')::boolean AS upi_enabled,
    (c.payload->>'joining_fee')::numeric AS joining_fee,
    (c.payload->>'annual_fee')::numeric AS annual_fee,
    (c.payload->>'annual_fee_waiver_spend')::numeric AS annual_fee_waiver_spend,
    COALESCE(c.payload->'fee_options', '[]'::jsonb) AS fee_options,
    (c.payload->>'forex_markup_pct')::numeric AS forex_markup_pct,
    (c.payload->>'interest_rate_monthly_pct')::numeric AS interest_rate_monthly_pct,
    (c.payload->>'interest_rate_annual_pct')::numeric AS interest_rate_annual_pct,
    (c.payload->>'fuel_surcharge_waiver_pct')::numeric AS fuel_surcharge_waiver_pct,
    (c.payload->>'fuel_surcharge_waiver_cap')::numeric AS fuel_surcharge_waiver_cap,
    (c.payload->>'addon_card_fee')::numeric AS addon_card_fee,
    c.payload->>'cash_advance_fee' AS cash_advance_fee,
    c.payload->>'late_payment_fee' AS late_payment_fee,
    c.payload->>'overlimit_fee' AS overlimit_fee,
    c.payload->>'lounge_spend_requirement' AS lounge_spend_requirement,
    (c.payload->>'reward_redemption_fee')::numeric AS reward_redemption_fee,
    (c.payload->>'reward_point_value_inr')::numeric AS reward_point_value_inr,
    (c.payload->>'domestic_lounge_visits')::integer AS domestic_lounge_visits,
    (c.payload->>'international_lounge_visits')::integer AS international_lounge_visits,
    (c.payload->>'minimum_monthly_salary')::numeric AS minimum_monthly_salary,
    (c.payload->>'minimum_annual_income')::numeric AS minimum_annual_income,
    (c.payload->>'minimum_age')::integer AS minimum_age,
    (c.payload->>'maximum_age')::integer AS maximum_age,
    COALESCE(c.payload->'eligibility_rules', '[]'::jsonb) AS eligibility_rules,
    COALESCE(c.payload->'rewards', '[]'::jsonb) AS rewards,
    COALESCE(c.payload->'welcome_benefits', '[]'::jsonb) AS welcome_benefits,
    COALESCE(c.payload->'milestone_benefits', '[]'::jsonb) AS milestone_benefits,
    COALESCE(c.payload->'reward_exclusions', '[]'::jsonb) AS reward_exclusions,
    COALESCE(c.payload->'benefits', '[]'::jsonb) AS benefits,
    COALESCE(c.payload->'merchant_offers', '[]'::jsonb) AS merchant_offers,
    COALESCE(c.payload->'application_links', '[]'::jsonb) AS application_links,
    COALESCE(c.payload->'terms_links', '[]'::jsonb) AS terms_links,
    c.data_status,
    c.completeness,
    c.pending_review,
    c.last_fetched_at,
    c.last_verified_at,
    c.version
FROM mf_cards c
JOIN mf_issuers i ON i.issuer_id = c.issuer_id;
