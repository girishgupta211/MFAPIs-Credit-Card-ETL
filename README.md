# MFAPIs — India Credit Card ETL & Discovery Platform

An **evidence-first, auditable ETL pipeline, PostgreSQL catalog, REST API, and Apple Liquid Glass discovery platform** for Indian credit cards. Every extracted financial value keeps its exact official source line, source URL, and SHA-256 archived raw HTML/PDF digest. Missing values remain `null` (never guessed as `0`).

> **Live Catalog Snapshot:** **435** verified Indian credit cards across **18** active live issuers (**526** clean mapped product URLs), **51+** official RBI MITC/KFS PDFs parsed live, **202** airport lounge cards & **9** verified loyalty transfer partners (`docs/data/transfers.json`), **54.52** avg / **57.0** median Decision-Readiness Score (`docs/data/telemetry.json`, **0** anomalies), **6** auto-generated editorial insights, **459** programmatic SEO URLs, an installable VisionOS Liquid Glass PWA with **Global Spotlight Search (`⌘K`)**, **Data Trust Hub (`#trust`)**, **Interactive OpenAPI `/docs`**, **Embeddable Card Widget (`docs/embed.js`)**, a **10x Concurrent ETL Engine + Scheduler + Auto-Heal System**, and **257** automated tests.

---

## 1. End-to-End Platform & ETL Architecture

```mermaid
flowchart TD
    subgraph Orchestrate["0. ETL Scheduler & Self-Healing Control Plane"]
        SchedCfg["config/schedule.json (IST Cron DAG)"] --> Sched["pipeline/scheduler.py (Cron Parser, LockManager, Daemon & Rollback Guard)"]
        Healer["pipeline/auto_heal.py (Circuit Breakers, Backoff, .bank.in URL Heal, Artifact Repair)"] <--> Sched
    end

    subgraph Discovery["1. Source Discovery (robots.txt compliant)"]
        Sched --> Disc
        Issuers["config/issuers.json (23 Indian Issuers)"] --> Disc["pipeline/discovery.py (XML Sitemaps + Listing Pages)"]
        Disc --> Manifest["config/products.json (501 Official HTTPS URLs)"]
    end

    subgraph Extract["2. Polite Collection & Durable Archive"]
        Manifest --> Collector["pipeline/evidence.py :: Collector (HTTPS, robots.txt, retries, same-domain redirects)"]
        Collector --> Archive["ArchiveStore (SHA-256 Local + S3 / Cloudflare R2)"]
        Collector --> DocParse["document() :: BeautifulSoup HTML + pdfplumber PDF"]
    end

    subgraph Transform["3. Multi-Stage Evidence-First Transformation"]
        DocParse --> CoreParse["pipeline/evidence.py :: parse() (Conservative Regex + Validation)"]
        CoreParse --> Enrich["pipeline/enrichment.py :: enrich() (Fees, Income Bands, Points, Offers, Links)"]
        Enrich --> Decision["pipeline/decision_fields.py (Waivers, Forex, APR, Lounges, UPI, Perks, Exclusions)"]
        Decision --> MITC["pipeline/mitc_parser.py (Linked RBI KFS & MITC PDFs)"]
        MITC --> Rules["extractors/catalog_rules.py :: rules_for(issuer) (HDFC, HSBC, SBI, IDFC, AU)"]
    end

    subgraph Load["4. Transactional State & Governance (PostgreSQL / SQLite)"]
        Rules --> Store["pipeline/catalog.py :: Store.observe() (Advisory Lock + Critical/Descriptive Split)"]
        Store --> DB[("PostgreSQL 16 (mf_issuers, mf_cards, mf_history, mf_runs)")]
        ReviewCLI["main.py --review UUID / GET /admin/review Workbench"] --> Store
        Coverage["pipeline/coverage.py (Live Official-Document Fallback)"] --> Store
    end

    subgraph Serve["5. Serving, Analytics & Publishing Layer"]
        DB --> Views["SQL Views (mf_card_decision_profile, mf_credit_card_master, mf_review_queue)"]
        DB --> Export["data/cards.json + quality.json + field-gaps.json"]
        DB --> API["api/server.py (REST API: /cards, /compare, /recommend, /stacks, /ask, /transfers, /etl/status, /admin/*)"]
        Sched --> API
        Healer --> API
        Export --> API
        Assistant["pipeline/assistant.py (Deterministic NL Card Assistant)"] --> API
        Export --> Changelog["pipeline/changelog.py (Devaluation & Term-Change Diff)"]
        Changelog --> Alerts["pipeline/alerts.py (Telegram, Slack/Discord Webhook, SMTP Email)"]
        Export --> Insights["pipeline/insights.py (6 Live Data-Backed Editorial Guides)"]
        Export --> Transfers["pipeline/transfer_partners.py (Airline/Hotel Partners & Lounge Matrix)"]
        Export --> SEO["pipeline/seo_generator.py (330 Static Pages + JSON-LD + sitemap.xml)"]
        Export --> UI["docs/index.html (Liquid Glass PWA: Discover, My Wallet, Quiz, NL Ask, Calculator, Compare, Insights, Changes)"]
        Insights --> UI
        Transfers --> UI
        Transfers --> API
        Changelog --> UI
    end
```

---

## 2. Weekly Refresh & Zero-Touch Publishing Sequence

```mermaid
sequenceDiagram
    autonumber
    participant Cron as GitHub Actions (weekly.yml / Mondays 02:15 IST)
    participant Banks as Official Bank Sites & MITC PDFs
    participant S3 as Durable Object Storage (S3 / R2)
    participant PG as Persistent PostgreSQL DB
    participant Verify as Ephemeral Postgres 16 (restore_verify)
    participant Notify as Alerts (Telegram / Webhook / SMTP)
    participant Pages as GitHub Pages (main /docs)

    Cron->>Banks: Fetch official product HTML & linked MITC/KFS PDFs (MFAPIS_FETCH_MITC=1)
    Banks-->>Cron: Raw HTML / PDF bytes
    Cron->>S3: Put immutable raw/<sha256[:2]>/<sha256>.{html,pdf}
    Cron->>PG: Upsert cards under pg_advisory_xact_lock (auto-apply descriptive, flag critical)
    Cron->>PG: pg_dump -Fc (backup only — never overwrites production)
    Cron->>Verify: pg_restore & compare mf_cards / mf_history row counts
    Cron->>Cron: Diff previous data/cards.json vs new run -> docs/data/changelog.json
    Cron->>Cron: Generate docs/data/insights.json, docs/data/transfers.json & 330+ SEO HTML pages
    Cron->>Notify: Dispatch devaluation alerts (if any devaluations detected)
    Cron->>Pages: Commit & push updated data/ and docs/ to main
```

---

## 3. Observation & Human-in-the-Loop Review State Machine

Critical financial fields (`joining_fee`, `annual_fee`, `annual_fee_waiver_spend`, `forex_markup_pct`, `interest_rate_*`, `fuel_surcharge_waiver_*`, `addon_card_fee`, `reward_point_value_inr`, `fee_options`, `eligibility_rules`, structured `rewards`) are change-gated for manual review, while descriptive copy (`benefits`, `merchant_offers`, `reward_notes`, `application_links`, `terms_links`, `welcome_benefits`, `milestone_benefits`, `reward_exclusions`) auto-applies with full audit history.

```mermaid
stateDiagram-v2
    [*] --> Extracted: Fetch & Parse Official Page

    Extracted --> inserted: First observation & 0 issues
    Extracted --> flagged: Validation issue OR critical field changed
    Extracted --> updated: Existing card & only descriptive fields changed
    Extracted --> unchanged: Existing card & no changes (supersedes open flags)

    flagged --> flagged: Same candidate_hash seen next week (updates last_seen_at in place)
    flagged --> superseded: Newer differing candidate OR page reverts to baseline
    flagged --> approved: Human runs --review UUID --decision approve [--set K=V]
    flagged --> rejected: Human runs --review UUID --decision reject

    approved --> [*]: mf_cards updated (version + 1, pending_review = false, audited)
    rejected --> [*]: mf_cards preserved (pending_review cleared)
    superseded --> [*]: Closed automatically
```

---

## 4. Database Design & Entity-Relationship Diagram

The database uses a **Hybrid Relational + JSONB Architecture** compatible with **PostgreSQL 16** (production) and **SQLite 3** (fast local/rehearsal testing), managed by transactional, semicolon-safe migrations tracked in `schema_migrations`.

```mermaid
erDiagram
    schema_migrations {
        TEXT version PK
        TIMESTAMPTZ applied_at
    }

    mf_issuers {
        UUID issuer_id PK "UUIDv5(mfapis:issuer)"
        TEXT name UK "Canonical issuer name"
    }

    mf_cards {
        UUID card_id PK "UUIDv5(mfapis:issuer/card_name)"
        UUID issuer_id FK "REFERENCES mf_issuers(issuer_id)"
        TEXT card_name "UNIQUE(issuer_id, card_name)"
        TEXT official_url UK "Canonical product page HTTPS URL"
        TEXT source_url "Latest fetched source (page or fallback PDF)"
        TIMESTAMPTZ extracted_at
        TIMESTAMPTZ last_fetched_at "Updated on every successful parse"
        TIMESTAMPTZ last_verified_at "Updated when critical fields confirmed/approved"
        TEXT data_status "CHECK: partial|mapped_partial|official_document_fallback|reviewed|retired"
        NUMERIC completeness "CHECK: 0.0 to 1.0"
        BOOLEAN pending_review "TRUE while an open flagged row exists"
        INTEGER version "CHECK: >= 1 (optimistic concurrency)"
        JSONB payload "Structured attributes + per-field evidence"
    }

    mf_runs {
        UUID run_id PK
        TIMESTAMPTZ started_at
        JSONB report "Run counts, mode, and per-source events"
    }

    mf_history {
        UUID observation_id PK
        UUID entity_id "Logical card_id (supports base_version=0 before insert)"
        UUID run_id "Logical FK to mf_runs.run_id"
        TEXT issuer
        TEXT card_name
        TEXT source_url
        TEXT source_type "html|pdf|mapped_excerpt|official_document_fallback"
        TIMESTAMPTZ extracted_at "First seen timestamp"
        TIMESTAMPTZ last_seen_at "Updated on deduplicated weekly hits"
        TEXT content_hash "Raw document SHA-256"
        TEXT candidate_hash "Normalized critical payload + issues SHA-256"
        TEXT archive_path "Durable s3://bucket/raw/... or local path"
        TEXT verification_status "CHECK: inserted|unchanged|updated|flagged|approved|rejected|superseded"
        TIMESTAMPTZ reviewed_at "Audit timestamp of approve/reject"
        TEXT reviewed_by "Audit actor (--reviewer / $REVIEWER / $USER)"
        JSONB candidate "Candidate payload snapshot"
        JSONB issues "Validation or changed-field reasons"
        INTEGER base_version "CHECK: >= 0 (0 = initial uninserted card)"
    }

    mf_issuers ||--o{ mf_cards : "issues"
    mf_cards ||--o{ mf_history : "audited by (logical entity_id)"
    mf_runs ||--o{ mf_history : "produces"
```

### PostgreSQL Analytical & Operational Views (`migrations/002_views.postgres.sql` & `003_architectural_hardening.postgres.sql`)

| View | Purpose | Key Columns |
|---|---|---|
| **`mf_card_decision_profile`** | Single denormalized view for discovery UI, calculator, and BI | Issuer, network, category, UPI, joining/annual fee, waiver spend, forex, monthly/annual APR, fuel waiver, add-on/cash/late/overlimit/redemption fees, lounge counts & spend triggers, rewards, eligibility, perks, exclusions, freshness |
| **`mf_credit_card_master`** | Clean master summary table | `card_id`, `issuer_id`, `card_name`, `official_url`, `joining_fee`, `annual_fee`, `fee_options`, `data_status`, `completeness`, `pending_review`, `last_fetched_at`, `last_verified_at`, `version` |
| **`mf_review_queue`** | Ready-to-act reviewer workbench | Open `flagged` observations joined with current verified `mf_cards.payload`, `candidate_payload`, `issues`, `first_seen_at`, `last_seen_at`, `archive_path` |
| **`mf_eligibility`** | Scalar age/income thresholds & notes | `minimum_age`, `maximum_age`, `minimum_monthly_salary`, `minimum_annual_income`, `employment_type`, `eligibility_notes` |
| **`mf_employment_rules`** | Exploded salaried vs. self-employed bands | `employment_type`, `minimum_age`, `maximum_age`, `minimum_monthly_salary`, `minimum_annual_income`, evidence |
| **`mf_rewards`** | Exploded structured cashback & points rules | `spend_category`, `reward_type`, `reward_rate`, `reward_unit`, `rate_is_maximum`, `monthly_cap`, `statement_cycle_cap`, `exclusions`, `evidence` |
| **`mf_benefits`** | Exploded lounge/fuel/dining/shopping perks | `benefit_type`, `benefit_description`, `frequency`, `conditions` |
| **`mf_merchant_offers`** | Exploded co-brand & partner discounts | `description`, `source_url` |

---

## 5. Principal Data Architect & ETL Architect Review

### A. Architectural Strengths (Worth Keeping)
1. **Deterministic Idempotent Keys (`UUIDv5`):** Generating `card_id = UUIDv5(NAMESPACE_URL, "mfapis:<issuer>/<card_name>")` and `issuer_id = UUIDv5(...)` guarantees idempotent reruns and deterministic cross-environment joins without surrogate sequence drift.
2. **Evidence-First Financial Provenance:** Every extracted attribute carries exact source lines (`payload.evidence`), field-level source URLs (`payload.field_sources`), raw document SHA-256 (`content_hash`), and durable object storage URI (`archive_path`). Unknowns stay `NULL`—never imputed as `0`.
3. **Concurrency Safety:** Every card write executes inside a transaction protected by `pg_advisory_xact_lock(hashtext(card_id))` (PostgreSQL) or `BEGIN IMMEDIATE` (SQLite), combined with optimistic version checking (`WHERE card_id = ? AND version = ?`) on approvals so concurrent reviews cannot silently overwrite each other.
4. **Intentional Event-Sourced Inbox (`mf_history.entity_id`):** `mf_history.entity_id` intentionally omits a hard foreign key to `mf_cards(card_id)` so a conflicted **first observation** (`base_version = 0`) can land in the review queue before the card exists in `mf_cards`, and be promoted to `version = 1` via `--review --decision approve --set ...`.
5. **Two-Tier Change Governance:** Splitting `CRITICAL_FIELDS` (financial rates/fees/eligibility) from `DESCRIPTIVE_FIELDS` (offers/notes/links) prevents alert fatigue across hundreds of cards while strictly protecting financial accuracy.

### B. Database Audit Findings & Hardening Implemented (`001_catalog.sql` + `003_architectural_hardening.postgres.sql`)

| # | Audit Finding | Severity | Resolution Implemented |
|---|---|---|---|
| 1 | **Single-open-flag invariant only in Python:** Application deduplication had no DB-level guard against duplicate open `flagged` rows for the same card. | **High** | Added engine-enforced partial unique index `mf_history_one_open_flag ON mf_history(entity_id) WHERE verification_status = 'flagged'` (with safe deduplication CTE for brownfield upgrades). |
| 2 | **Missing domain `CHECK` constraints:** `data_status`, `verification_status`, `completeness`, `version`, and `base_version` accepted arbitrary values. | **High** | Added strict `CHECK` constraints on allowed status enums, `completeness BETWEEN 0 AND 1`, `version >= 1`, and `base_version >= 0`. |
| 3 | **Missing production & JSONB query indexes:** Unindexed FK `mf_cards(issuer_id)`, no freshness SLA index, no queue index, and full-table scans on JSONB decision filters (`annual_fee`, `forex_markup_pct`, `upi_enabled`). | **High** | Added B-tree indexes (`mf_cards_issuer`, `mf_cards_freshness`, `mf_history_queue`, `mf_history_content_hash`, `mf_history_run`, `mf_runs_started`), partial index `mf_cards_pending_review`, PostgreSQL GIN index `mf_cards_payload_gin`, and functional expression indexes on `annual_fee`, `forex_markup_pct`, and `upi_enabled`. |
| 4 | **Incomplete governance audit trail:** `mf_history` lacked `run_id` lineage and human approval audit columns (`reviewed_at`, `reviewed_by`). | **Medium** | Added `run_id`, `reviewed_at`, and `reviewed_by` to `mf_history` (populated automatically by `execute()` and `review(..., reviewer=...)`), plus an operational `mf_review_queue` view. |
| 5 | **Semicolon-split SQL migrations:** Naive `.split(";")` broke procedural SQL and lacked version tracking. | **Medium** | Replaced with transactional `schema_migrations` tracking using native multi-statement execution on PostgreSQL (`DO $$ ... $$;`) and `sqlite3.complete_statement` lexer parsing on SQLite. |

### C. Hybrid Relational + JSONB Tradeoffs & Next-Stage Scale Roadmap (10k+ Products / High-QPS SaaS)

The current Hybrid Relational + JSONB design is optimal for **300–3,000 Indian banking products**, balancing strict transactional governance on lifecycle columns with rapid schema agility as issuers change page structures. When scaling to **10,000+ financial products, multi-region teams, or high-QPS public SaaS**, evolve along these four steps:

1. **Promote Hot JSONB Arrays to Physical 3NF Child Tables:** Materialize `mf_card_rewards` and `mf_card_eligibility_rules` as physical tables synced inside the same advisory-locked transaction to enable direct B-tree indexing on `(spend_category, reward_rate)` and DB-level `CHECK (reward_rate <= 100)` constraints without `CROSS JOIN LATERAL jsonb_to_recordset(...)` overhead.
2. **Decompose `mf_runs.report` & Partition `mf_history`:** Move per-source run outcomes out of the monolithic `mf_runs.report` JSONB blob into a normalized `mf_run_events(run_id, card_id, result, error, elapsed_ms)` table to prevent PostgreSQL TOAST bloat, and partition `mf_history` by `RANGE (extracted_at)` annually.
3. **Add SCD Type-2 Temporal Versioning (`valid_from`, `valid_to`):** Introduce `mf_card_versions` with PostgreSQL `tstzrange` exclusion constraints (`EXCLUDE USING GIST`) for instant point-in-time historical queries (*"What was SBI Cashback's cap on 1 Jan 2026?"*) without replaying `mf_history`.
4. **Relax `mf_cards.official_url UNIQUE` for Multi-Variant Pages:** If an issuer launches two distinct card variants (e.g., Visa & RuPay) hosted on a single shared URL, rely solely on `UNIQUE(issuer_id, card_name)` and downgrade `official_url` to a non-unique B-tree index.

---

## 6. Quick Start & Developer Reference

### Install & Run
```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Configure persistent DATABASE_URL and optional ARCHIVE_S3_BUCKET in .env
python main.py
```

### Key Pipeline Commands
| Task | Command |
|---|---|
| **Auto-discover official card URLs (23 issuers)** | `python -m pipeline.discovery` |
| **Live collection + MITC PDFs + official fallbacks** | `MFAPIS_FETCH_MITC=1 python -m pipeline.coverage` |
| **Inspect ETL schedule, next runs & status** | `python -m pipeline.scheduler --status` *(add `--json` for machine output)* |
| **Run scheduled job immediately (with rollback guard)** | `python -m pipeline.scheduler --run-now live_catalog_etl` *(or `--run-now health_auto_heal --dry-run`)* |
| **Run continuous ETL Scheduler daemon** | `python -m pipeline.scheduler --daemon --tick-seconds 30` |
| **Audit / Auto-heal catalog, locks & derived artifacts** | `python -m pipeline.auto_heal --check` / `python -m pipeline.auto_heal --repair` |
| **Offline 2-pass sample rehearsal** | `python main.py --sample --sqlite demo.sqlite --output demo` |
| **Approve flagged change (with optional overrides)** | `python main.py --review <UUID> --decision approve [--set annual_fee=12500] [--reviewer alice]` |
| **Reject flagged change** | `python main.py --review <UUID> --decision reject [--reviewer alice]` |
| **Generate devaluation changelog** | `python -m pipeline.changelog --old prev.json --new data/cards.json --output docs/data/changelog.json` |
| **Dispatch devaluation alerts** | `python -m pipeline.alerts --changelog docs/data/changelog.json --only-devaluations` |
| **Generate live editorial insights** | `python -m pipeline.insights --input data/cards.json --changelog docs/data/changelog.json --output docs/data/insights.json` |
| **Generate transfer partner & lounge matrix** | `python -m pipeline.transfer_partners --input data/cards.json --output docs/data/transfers.json` |
| **Generate static SEO pages & sitemap** | `python -m pipeline.seo_generator --input data/cards.json --output docs --base-url https://<user>.github.io/<repo>` |
| **Start REST API + Visual Review UI** | `python -m api.server --port 8080` *(set `MFAPIS_API_USE_DB=1`, `DATABASE_URL`, and optional `MFAPIS_ADMIN_TOKEN` for live DB & `/admin/review`)* |
| **Preview Liquid Glass PWA locally** | `python3 -m http.server 8000 -d docs` |
| **Run 10x concurrent ETL (ETag/304 cache + DLQ + resume)** | `python -m pipeline.engine --workers 6 --max-per-host 2` *(add `--resume`, `--replay-dlq`, or `--dlq-status`)* |
| **Compute catalog Decision-Readiness & anomaly telemetry** | `python -m pipeline.quality_engine --input data/cards.json --output docs/data/telemetry.json` |
| **Run full test suite (257 tests)** | `python -m unittest discover -s tests -v` *(set `TEST_POSTGRES=1` for PostgreSQL 16)* |

### ETL Scheduler & Auto-Heal System (`pipeline/scheduler.py`, `pipeline/auto_heal.py`, `config/schedule.json`)
- **Declarative IST Cron DAG (`config/schedule.json`):** Schedules `url_discovery` (Sun 01:00 IST), `live_catalog_etl` (Mon 02:15 IST, auto-cascading `derived_artifacts`), `derived_artifacts` (Mon 03:45 IST), and `health_auto_heal` (every 6 hours) using a zero-dependency 5-field cron engine (`CronSchedule`) with single-fire protection and exclusive PID lockfiles (`LockManager`).
- **8-Category Failure Classification & Resilience:** Classifies `transient_network`, `domain_migration`, `url_moved_404`, `waf_or_robots_blocked`, `parse_drift`, `artifact_corrupt_or_missing`, and `db_lock_or_connection`; applies bounded exponential-backoff retry (`retry_with_backoff`) strictly on retryable errors and per-issuer circuit breakers (`IssuerCircuitBreaker`: `closed → open → half_open → closed`).
- **Evidence-First URL & Artifact Self-Healing:** Automatically resolves RBI `.bank.in` domain migrations, same-domain URL moves (strict HTTPS + same-issuer similarity `≥ 0.72`), and official MITC/KFS PDF fallbacks; cleans dead-PID stale lockfiles (`heal_stale_lock`); enforces a catastrophic-drop non-regression guard (`min_retention_ratio = 0.70`) so a broken scrape never overwrites `data/cards.json`; and atomically repairs missing/corrupt `docs/data/*.json` artifacts from verified `data/cards.json`.

### REST API & Admin Review Endpoints (`api/server.py`)
- `GET /docs` & `GET /openapi.json` — Offline-ready **Apple Liquid Glass Interactive API Explorer** + full **OpenAPI 3.1.0** specification covering all 14 endpoints
- `GET /api/v1/health` — Backend (`json` / `database`), cache timestamp, card count
- `GET /api/v1/etl/status` — Live ETL scheduler jobs, next run times, recent run history, freshness SLA, circuit breakers, and read-only artifact health audit (with automatic secret sanitization)
- `GET /api/v1/etl/metrics` — Live Decision-Readiness scorecard (`0–100`, `A+`–`D`), per-issuer fill rates, anomaly audit, top extraction gaps, DLQ count, and HTTP cache telemetry
- `GET /api/v1/cards` — Filter by `issuer`, `category`, `network`, `upi`, `max_fee`, `min_lounge`, `q`, `limit`, `offset`
- `GET /api/v1/cards/<card_id>` — Full verified card record with source evidence
- `GET /api/v1/compare?ids=<id1>,<id2>` — Side-by-side comparison payload
- `GET /api/v1/recommend` — Transparent Net Annual Value (₹) + CIBIL-safe eligibility check across 7 Indian spend categories
- `GET /api/v1/stacks` — Optimal 2-card & 3-card wallet stack optimizer (`extra_value_vs_best_single_inr`)
- `GET /api/v1/ask?q=<query>&top=5` — Deterministic, zero-hallucination Natural-Language Card Assistant powered by `pipeline/assistant.py`
- `GET /api/v1/transfers` — Evidence-backed airline/hotel transfer partners & airport lounge spend-requirement directory
- `GET /api/v1/changelog` — Verified devaluations & improvements (`?impact=devaluation`)
- `GET /admin/review` — Apple Liquid Glass Visual Review Queue Workbench (`api/review_ui.html`) for inspecting side-by-side diffs and approving/rejecting flagged changes
- `GET /api/v1/admin/review-queue` & `POST /api/v1/admin/review` — Auth-gated review queue API (enforces `Authorization: Bearer $MFAPIS_ADMIN_TOKEN` when configured)
- `POST /api/v1/admin/auto-heal` — Auth-gated on-demand artifact & health auto-heal trigger (`{ "dry_run": false, "stale_days": 14 }`) with instant API cache refresh

### Liquid Glass Discovery PWA (`docs/`)
- **Data Trust & Live Telemetry Hub (`#trust`):** Independence pledge (*zero paid rankings*), live 18-bank Decision-Readiness scorecard from `docs/data/telemetry.json`, grade distribution bar, and 1-click embeddable widget generator (`docs/embed.js` + `docs/og-card.svg`).
- **Global Spotlight Search (`⌘K` / `/`):** Always-accessible navbar Search button opening a frosted overlay that searches all 435 credit cards, plain-English Instant Answers, airline/hotel transfer partners, Priority Pass/DreamFolks lounge networks, editorial insights, recent card changes, Data Trust telemetry, and quick-jump tools simultaneously.
- **My Wallet (`#wallet`):** Save the cards you already own locally (`localStorage`) and tap 11 Indian swipe scenarios (*Swiggy, Zomato, Amazon, Flipkart, UPI, Fuel, Flights, Forex, Rent, Utilities, Airport Lounge*) for instant best-card guidance plus verified reward-exclusion warnings.
- **30-Second Guided Quiz (`#quiz`):** 4-step wizard outputting your Top 3 verified matches with plain-English fit reasons.
- **Instant Natural-Language Ask:** Ask plain-English questions directly from the Discover hero with instant evidence-grounded matches.
- **Shareable Comparisons (`#compare?ids=...`):** Deep-linkable side-by-side comparisons plus 1-click **Copy WhatsApp / Reddit Summary** buttons across Compare, Calculator, and Quiz.
- **Transfer Partner & Lounge Spend-Trigger Matrix:** Searchable airline/hotel transfer ratios and airport lounge directory distinguishing **Priority Pass / DreamFolks / LoungeKey** networks and **Spend Trigger vs. No Spend Trigger Detected**.
- **Installable Mobile PWA & Adaptive Dark Glass:** `docs/manifest.json`, `docs/icon.svg`, offline-capable network-first `docs/sw.js`, and Light / Obsidian Dark Liquid Glass mode toggle.

### Deployment
- **Static Discovery App + 330 SEO Pages:** Enable **GitHub Pages** (`Settings → Pages → Branch: main / Folder: /docs`). Updated automatically every Monday by `.github/workflows/weekly.yml`.
- **REST API:** Deploy via `deploy/Dockerfile` or one-click Render Blueprint (`deploy/render.yaml`).
- **Self-Hosted VM Cron:** Install `deploy/mfapis.cron` with persistent PostgreSQL `DATABASE_URL` and durable `ARCHIVE_S3_BUCKET`.
