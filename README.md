# MFAPIs credit card ETL

The catalog tracks official Indian credit card products across 22 configured issuers in `config/issuers.json` (currently 516 discovered & curated products in `config/products.json`). A mapped product entry is distinct from a successful live extraction. `main.py` runs one configurable product-page collector (`pipeline/catalog.py`, `pipeline/evidence.py`, `pipeline/enrichment.py`, `pipeline/decision_fields.py`) backed by per-issuer extraction rules behind `extractors.catalog_rules.rules_for(issuer)`.

## Auto-discover all Indian credit cards

Run `python -m pipeline.discovery` to crawl official `robots.txt`-permitted XML sitemaps and issuer listing pages across all 22 issuers in `config/issuers.json`, merging newly discovered card URLs into `config/products.json` while preserving existing curated metadata (`terms_url`, `fee_schedule`, `fallback_source`):

```sh
python -m pipeline.discovery
python -m pipeline.discovery --issuer "HDFC Bank" --dry-run
```

## Install and run

Use Python 3.11+ and PostgreSQL 15+. Dependencies are pinned in `requirements.txt` (compiled from `requirements.in`). Create a persistent PostgreSQL database and configure `.env`:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your persistent DATABASE_URL and optional ARCHIVE_S3_BUCKET.
python main.py
```

`main.py` loads `.env` automatically and performs both initial and incremental runs. Versioned SQL migrations in `migrations/` are tracked in `schema_migrations` and executed once per database in a transaction without splitting procedural SQL on semicolons. PostgreSQL views in `migrations/002_views.postgres.sql` expose `mf_credit_card_master`, `mf_card_decision_profile` (joining issuer, card network/category, UPI capability, joining/annual fees, fee waiver spend, forex markup, monthly/annual APR, fuel surcharge waiver, add-on/cash-advance/late fees, reward point value, domestic/international lounge visits, eligibility, welcome/milestone benefits, exclusions, and links), `mf_eligibility`, `mf_employment_rules`, `mf_rewards`, `mf_benefits`, and `mf_merchant_offers`. Indian rupee amounts exclude taxes when qualified by the source text. Missing fields remain `null` (unknown) rather than zero.

## Reproduce the offline sample

Keep demonstration fixtures in a separate SQLite or rehearsal database—`samples/observations.json` is never imported by production coverage runs:

```sh
python main.py --sample --sqlite demo.sqlite --output demo
python main.py --sample --sqlite demo.sqlite --output demo
python -m unittest discover -s tests -v
```

The checked-in sample export and execution reports are in `samples/replay/`. The first run inserts 52 records and the repeat run reports 52 unchanged (21 with joining fees, 5 with annual fees, 1 with employment-specific income bands, and 1 with two statement-cycle cashback rules). Sample observations older than 90 days are flagged by design.

## Persistent refresh, archiving, and review workflow

Run weekly refreshes against **one persistent PostgreSQL database**—either via `deploy/mfapis.cron` on a Linux host or via `.github/workflows/weekly.yml` pointed at `secrets.DATABASE_URL` (Mondays at 02:15 IST). Each weekly run executes against the shared database so manual review approvals persist across runs, and writes a verified `pg_dump` artifact strictly as an off-site backup rather than overwriting database state on the next run.

Raw HTML and PDF responses are archived by SHA-256 locally and, when `ARCHIVE_S3_BUCKET` is set (AWS S3, Cloudflare R2, GCS S3-interop, or MinIO), uploaded to durable object storage with the `s3://...` URI recorded in `mf_history.archive_path`.

Changes are split into two tiers:
- **Descriptive fields** (`benefits`, `merchant_offers`, `reward_notes`, `eligibility_notes`, `application_links`, `terms_links`, `terms`, `fee_schedule`, and wording-only provenance): auto-applied immediately with an `updated` history entry.
- **Critical fields** (`joining_fee`, `annual_fee`, `fee_options`, salary/income/age thresholds, `employment_type`, `eligibility_rules`, and structured `rewards` rates/caps): held for manual review while keeping verified stored values intact.

`mf_cards` tracks `last_fetched_at` (page retrieved and parsed), `last_verified_at` (stored critical values confirmed), `pending_review` (an open flagged candidate exists), and `completeness` (fraction of the four core fact groups populated). Repeated observations of the same pending change update `last_seen_at` on the existing open `mf_history` row instead of creating duplicate review items; newer differing candidates or page reverts mark older open items `superseded`.

```sql
SELECT observation_id, card_name, source_url, last_seen_at, issues, archive_path
FROM mf_history
WHERE verification_status = 'flagged';

SELECT card_name, pending_review, last_fetched_at, last_verified_at
FROM mf_cards
WHERE last_fetched_at < now() - interval '90 days' OR pending_review = TRUE;
```

Approve or reject a pending observation against the persistent database (and pass `--set FIELD=VALUE` when resolving conflicting fees or approving a conflicted first observation at `base_version = 0`):

```sh
python main.py --review <OBSERVATION_UUID> --decision approve
python main.py --review <OBSERVATION_UUID> --decision approve --set joining_fee=499 --set annual_fee=499
python main.py --review <OBSERVATION_UUID> --decision reject
```

## Combined coverage and official-document fallbacks

Run `python -m pipeline.coverage` to collect all 66 live product pages in `config/products.json`. When a primary product URL fails or yields no parsable facts and has no accepted record yet, `pipeline.coverage` refetches any configured official secondary document (`fallback_source`, `terms_url`, or `fee_schedule` in `config/products.json`) live, archives its current bytes and SHA-256 hash, and labels resulting records `official_document_fallback` while preserving the primary URL's failure count in `live_counts`. Because fallback documents are refetched live on each run rather than read from static sample fixtures, they carry current timestamps and do not expire after 90 days.

## Discovery web app, calculator, API, and programmatic SEO

- **Interactive web app (`docs/index.html`):** Apple Liquid Glass static site supporting **Discover**, **Net Annual Value (₹) Calculator** with CIBIL-safe eligibility pre-check and **Best 2–3 Card Wallet Optimizer**, **4-Card Side-by-Side Comparison**, **Insights & Data Studies** (`#insights` with distraction-free glass article reader powered by `docs/data/insights.json`), **Card Detail View** with MITC fields, source evidence, and GitHub Issue reporting, and **Devaluations & Changes**. Deploy directly via GitHub Pages (`main` → `/docs`).
- **Data-backed editorial insights (`pipeline/insights.py`):**
  ```sh
  python -m pipeline.insights --input data/cards.json --changelog docs/data/changelog.json --output docs/data/insights.json
  ```
- **MITC / KFS PDF deep extractor (`pipeline/mitc_parser.py`):** Set `MFAPIS_FETCH_MITC=1` during collection (enabled by default in `.github/workflows/weekly.yml`) to parse linked RBI Key Fact Statement & MITC PDFs (`lounge_spend_requirement`, `overlimit_fee`, `reward_redemption_fee`, APR, forex, exclusions).
- **Devaluation & change tracker + alerts (`pipeline/changelog.py`, `pipeline/alerts.py`):**
  ```sh
  python -m pipeline.changelog --old previous_cards.json --new data/cards.json --output docs/data/changelog.json
  python -m pipeline.alerts --changelog docs/data/changelog.json --only-devaluations
  ```
  Supports optional Telegram (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`), Slack/Discord webhook (`ALERT_WEBHOOK_URL`), and SMTP email notifications.
- **Read-only REST JSON API (`api/server.py`, `deploy/Dockerfile`, `deploy/render.yaml`):**
  ```sh
  python -m api.server --port 8080
  # Supports JSON mode (default) or live PostgreSQL mode (MFAPIS_API_USE_DB=1 + DATABASE_URL with TTL cache).
  # Endpoints: /api/v1/health, /api/v1/cards, /api/v1/cards/<id>, /api/v1/compare, /api/v1/changelog, /api/v1/recommend, /api/v1/stacks
  ```
- **Programmatic SEO generator (`pipeline/seo_generator.py`):**
  ```sh
  python -m pipeline.seo_generator --input data/cards.json --output docs --base-url https://girishgupta211.github.io/MFAPIs-Credit-Card-ETL
  ```
  Generates static indexable `/cards/<slug>`, `/best/<category>`, `/compare/<a>-vs-<b>` pages with schema.org `FinancialProduct` JSON-LD, `docs/sitemap.xml`, and `docs/robots.txt`.

## Verification

`.github/workflows/catalog.yml` installs pinned dependencies, runs all 77 unit tests against PostgreSQL 16 (`TEST_POSTGRES=1`)—covering parser validation, MITC/KFS PDF extraction, applicant decision fields, issuer auto-discovery, data-backed insights, devaluation changelog & alerts, dual-backend REST API & `/api/v1/stacks`, programmatic SEO generation, issuer rule fixtures (including HDFC Infinia Metal), four-week deduplicated flagging, critical/descriptive split, first-observation override approval, semicolon-safe migrations, `mf_credit_card_master` views, durable S3 archiving, and live official-document fallback—replays the sample twice, verifies `pg_dump`/`pg_restore`, and executes live collection on push or manual dispatch.
