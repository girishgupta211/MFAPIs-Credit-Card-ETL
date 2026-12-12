"""Unit and integration tests for pipeline.quality_engine and GET /api/v1/etl/metrics."""

import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from api.server import create_app, handle_request
from pipeline.quality_engine import (
    DIMENSIONS_MAX,
    GRADE_ORDER,
    audit_card_anomalies,
    build_catalog_telemetry,
    main as quality_engine_main,
    score_card_quality,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_CARDS_PATH = REPO_ROOT / "data" / "cards.json"


def _rich_card(**overrides):
    card = {
        "card_id": "rich-card-001",
        "issuer": "HDFC Bank",
        "card_name": "HDFC Infinia Metal Credit Card",
        "official_url": "https://www.hdfc.bank.in/credit-cards/infinia",
        "source_url": "https://www.hdfc.bank.in/credit-cards/infinia",
        "joining_fee": 12500.0,
        "annual_fee": 12500.0,
        "annual_fee_waiver_spend": 1000000.0,
        "fee_options": [{"variant": "Metal", "annual_fee": 12500.0}],
        "forex_markup_pct": 2.0,
        "interest_rate_monthly_pct": 1.99,
        "interest_rate_annual_pct": 23.88,
        "fuel_surcharge_waiver_pct": 1.0,
        "late_payment_fee": "Up to Rs. 1,300 based on statement balance",
        "cash_advance_fee": "2.5% or Rs. 500",
        "addon_card_fee": 0.0,
        "rewards": [
            {
                "reward_type": "points",
                "reward_rate": 5.0,
                "reward_unit": "points per Rs. 150",
                "spend_category": "all retail spends",
                "evidence": "Earn 5 Reward Points for every Rs. 150 spent",
            }
        ],
        "reward_notes": ["1 Reward Point = Rs. 1 on SmartBuy flights and hotels"],
        "reward_point_value_inr": 1.0,
        "reward_exclusions": ["fuel", "rent", "wallet", "government"],
        "benefits": [
            {
                "benefit_type": "lounge",
                "benefit_description": "Unlimited domestic and international lounge access",
            }
        ],
        "domestic_lounge_visits": 12,
        "international_lounge_visits": 12,
        "welcome_benefits": ["12,500 Reward Points on fee realization"],
        "milestone_benefits": ["Club Marriott complimentary membership"],
        "card_network": ["Visa", "Mastercard"],
        "card_category": ["travel", "super-premium"],
        "eligibility_rules": [{"employment_type": "salaried", "min_income": 3600000}],
        "minimum_age": 21,
        "maximum_age": 65,
        "terms_links": ["https://www.hdfc.bank.in/mitc-infinia.pdf"],
        "application_links": ["https://apply.hdfc.bank.in/infinia"],
        "evidence": {
            "joining_fee": ["Joining Fee: Rs. 12,500 + GST"],
            "annual_fee": ["Renewal Fee: Rs. 12,500 + GST"],
        },
    }
    card.update(overrides)
    return card


def _partial_b_card(**overrides):
    # Expected score:
    # fees_and_waiver: joining(8) + annual(10) + fee_ev(2) = 20
    # rates_and_charges: forex(7) + fuel(4) = 11
    # rewards_and_exclusions: rewards(10) + reward_notes(5) = 15
    # perks_and_lounges: benefits(6) + welcome(4) = 10
    # identity_and_eligibility: network(4) = 4
    # provenance_and_links: official+source(3) + evidence(3) = 6
    # Total = 66 -> Grade B
    card = {
        "card_id": "partial-b-001",
        "issuer": "Axis Bank",
        "card_name": "Axis Select Credit Card",
        "official_url": "https://www.axisbank.com/cards/select",
        "source_url": "https://www.axisbank.com/cards/select",
        "joining_fee": 3000.0,
        "annual_fee": 3000.0,
        "forex_markup_pct": 3.5,
        "fuel_surcharge_waiver_pct": 1.0,
        "rewards": [{"reward_type": "points", "reward_rate": 10.0}],
        "reward_notes": ["10 EDGE points per Rs. 200"],
        "benefits": [{"benefit_type": "dining", "benefit_description": "EazyDiner discount"}],
        "welcome_benefits": ["10,000 EDGE Reward Points"],
        "card_network": ["Visa"],
        "evidence": {"annual_fee": ["Annual Fee: Rs. 3,000"]},
    }
    card.update(overrides)
    return card


def _partial_c_card(**overrides):
    # Expected score:
    # fees_and_waiver: joining(8) + annual(10) + fee_ev(2) = 20
    # rates_and_charges: forex(7) = 7
    # rewards_and_exclusions: reward_notes(5) = 5
    # perks_and_lounges: benefits(6) = 6
    # identity_and_eligibility: network(4) = 4
    # provenance_and_links: official+source(3) + evidence(3) = 6
    # Total = 48 -> Grade C
    card = {
        "card_id": "partial-c-001",
        "issuer": "SBI Card",
        "card_name": "SBI SimplySAVE Credit Card",
        "official_url": "https://www.sbicard.com/simplysave",
        "source_url": "https://www.sbicard.com/simplysave",
        "joining_fee": 499.0,
        "annual_fee": 499.0,
        "forex_markup_pct": 3.5,
        "reward_notes": ["10X Reward Points on dining and groceries"],
        "benefits": [{"benefit_type": "shopping", "benefit_description": "Dining & Movies"}],
        "card_network": ["RuPay"],
        "evidence": {"joining_fee": ["One-time fee Rs. 499"]},
    }
    card.update(overrides)
    return card


def _bare_d_card(**overrides):
    card = {
        "card_id": "bare-d-001",
        "issuer": "ICICI Bank",
        "card_name": "ICICI Basic Stub Card",
        "official_url": "https://www.icicibank.com/basic",
        "source_url": "https://www.icicibank.com/basic",
    }
    card.update(overrides)
    return card


class TestScoreCardQuality(unittest.TestCase):
    def test_rich_a_plus_card_scores_100(self):
        card = _rich_card()
        snapshot = copy.deepcopy(card)

        result = score_card_quality(card)

        self.assertEqual(card, snapshot)  # strictly read-only
        self.assertEqual(result["card_id"], "rich-card-001")
        self.assertEqual(result["issuer"], "HDFC Bank")
        self.assertEqual(result["card_name"], "HDFC Infinia Metal Credit Card")
        self.assertEqual(result["score"], 100)
        self.assertEqual(result["grade"], "A+")
        self.assertEqual(result["missing_high_value_fields"], [])

        dims = result["dimensions"]
        self.assertEqual(set(dims.keys()), set(DIMENSIONS_MAX.keys()))
        self.assertEqual(sum(d["score"] for d in dims.values()), result["score"])
        self.assertEqual(sum(d["max"] for d in dims.values()), 100)
        for name, max_pts in DIMENSIONS_MAX.items():
            self.assertEqual(dims[name]["score"], max_pts)
            self.assertEqual(dims[name]["max"], max_pts)
            self.assertEqual(dims[name]["pct"], 100.0)

    def test_zero_financial_values_count_as_populated_and_ltf_gets_waiver_credit(self):
        ltf_card = _rich_card(
            joining_fee=0.0,
            annual_fee=0.0,
            annual_fee_waiver_spend=None,
            fee_options=None,
            forex_markup_pct=0.0,
            late_payment_fee=None,
            cash_advance_fee=None,
            addon_card_fee=0.0,
            domestic_lounge_visits=0,
            international_lounge_visits=None,
        )
        result = score_card_quality(ltf_card)
        self.assertEqual(result["dimensions"]["fees_and_waiver"]["score"], 25)
        self.assertEqual(result["dimensions"]["rates_and_charges"]["score"], 20)
        self.assertEqual(result["dimensions"]["perks_and_lounges"]["score"], 15)
        self.assertEqual(result["score"], 100)
        self.assertNotIn("annual_fee_waiver_spend", result["missing_high_value_fields"])

    def test_partial_b_and_c_and_bare_d_cards_and_bounds(self):
        b_res = score_card_quality(_partial_b_card())
        c_res = score_card_quality(_partial_c_card())
        d_res = score_card_quality(_bare_d_card())
        empty_res = score_card_quality({})

        self.assertEqual(b_res["score"], 66)
        self.assertEqual(b_res["grade"], "B")

        self.assertEqual(c_res["score"], 48)
        self.assertEqual(c_res["grade"], "C")

        self.assertEqual(d_res["score"], 3)
        self.assertEqual(d_res["grade"], "D")

        self.assertEqual(empty_res["score"], 0)
        self.assertEqual(empty_res["grade"], "D")

        for res in (b_res, c_res, d_res, empty_res):
            self.assertGreaterEqual(res["score"], 0)
            self.assertLessEqual(res["score"], 100)
            self.assertEqual(
                sum(d["score"] for d in res["dimensions"].values()),
                res["score"],
            )
            self.assertEqual(sum(d["max"] for d in res["dimensions"].values()), 100)
            self.assertIn(res["grade"], GRADE_ORDER)

        self.assertGreater(b_res["score"], c_res["score"])
        self.assertGreater(c_res["score"], d_res["score"])
        self.assertIn("annual_fee", d_res["missing_high_value_fields"])
        self.assertIn("rewards", d_res["missing_high_value_fields"])

    def test_grade_a_threshold_band(self):
        # 72 <= score < 85 -> Grade A
        # Start from rich (100), remove rewards(10), reward_exclusions(5), terms_links(4), category(3) = 78 -> A
        card = _rich_card(rewards=[], reward_exclusions=[], terms_links=[], card_category=[])
        res = score_card_quality(card)
        self.assertEqual(res["score"], 78)
        self.assertEqual(res["grade"], "A")


class TestAuditCardAnomalies(unittest.TestCase):
    def test_clean_card_returns_empty_list_without_mutation(self):
        card = _rich_card()
        snapshot = copy.deepcopy(card)
        anomalies = audit_card_anomalies(card)
        self.assertEqual(anomalies, [])
        self.assertEqual(card, snapshot)

    def test_negative_fee(self):
        card = _rich_card(joining_fee=-500.0, annual_fee=-100.0)
        anomalies = audit_card_anomalies(card)
        codes = [(a["code"], a["severity"], a["field"]) for a in anomalies]
        self.assertIn(("negative_fee", "high", "joining_fee"), codes)
        self.assertIn(("negative_fee", "high", "annual_fee"), codes)

    def test_extreme_fee(self):
        card = _rich_card(joining_fee=250001.0, annual_fee=500000.0)
        anomalies = audit_card_anomalies(card)
        codes = [(a["code"], a["severity"], a["field"]) for a in anomalies]
        self.assertIn(("extreme_fee", "high", "joining_fee"), codes)
        self.assertIn(("extreme_fee", "high", "annual_fee"), codes)

        # Boundary 250,000 is allowed
        boundary = _rich_card(joining_fee=250000.0, annual_fee=250000.0)
        self.assertEqual(audit_card_anomalies(boundary), [])

    def test_invalid_forex(self):
        for bad_val in (-0.5, 10.5):
            anomalies = audit_card_anomalies(_rich_card(forex_markup_pct=bad_val))
            self.assertEqual(len(anomalies), 1)
            self.assertEqual(anomalies[0]["code"], "invalid_forex")
            self.assertEqual(anomalies[0]["severity"], "high")
            self.assertEqual(anomalies[0]["field"], "forex_markup_pct")
            self.assertEqual(anomalies[0]["value"], bad_val)

        # Boundaries 0.0 and 10.0 are valid
        self.assertEqual(audit_card_anomalies(_rich_card(forex_markup_pct=0.0)), [])
        self.assertEqual(audit_card_anomalies(_rich_card(forex_markup_pct=10.0)), [])

    def test_invalid_apr(self):
        for bad_monthly in (0.0, -1.5, 8.5):
            anomalies = audit_card_anomalies(
                _rich_card(interest_rate_monthly_pct=bad_monthly, interest_rate_annual_pct=None)
            )
            self.assertEqual(len(anomalies), 1)
            self.assertEqual(anomalies[0]["code"], "invalid_apr")
            self.assertEqual(anomalies[0]["severity"], "high")
            self.assertEqual(anomalies[0]["field"], "interest_rate_monthly_pct")

        for bad_annual in (0.0, -10.0, 96.5):
            anomalies = audit_card_anomalies(
                _rich_card(interest_rate_monthly_pct=None, interest_rate_annual_pct=bad_annual)
            )
            self.assertEqual(len(anomalies), 1)
            self.assertEqual(anomalies[0]["code"], "invalid_apr")
            self.assertEqual(anomalies[0]["severity"], "high")
            self.assertEqual(anomalies[0]["field"], "interest_rate_annual_pct")

        # Boundaries 8.0 and 96.0 are valid and consistent
        self.assertEqual(
            audit_card_anomalies(_rich_card(interest_rate_monthly_pct=8.0, interest_rate_annual_pct=96.0)),
            [],
        )

    def test_apr_mismatch(self):
        # 3.5 * 12 = 42.0; annual = 20.0 -> diff 22.0 > 4.0
        anomalies = audit_card_anomalies(
            _rich_card(interest_rate_monthly_pct=3.5, interest_rate_annual_pct=20.0)
        )
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0]["code"], "apr_mismatch")
        self.assertEqual(anomalies[0]["severity"], "medium")

        # Within tolerance (4.0 exact) is clean
        self.assertEqual(
            audit_card_anomalies(_rich_card(interest_rate_monthly_pct=3.5, interest_rate_annual_pct=46.0)),
            [],
        )

    def test_invalid_age_range(self):
        for min_age, max_age in ((65, 21), (25, 25), (16, 65), (21, 95)):
            anomalies = audit_card_anomalies(_rich_card(minimum_age=min_age, maximum_age=max_age))
            self.assertEqual(len(anomalies), 1)
            self.assertEqual(anomalies[0]["code"], "invalid_age_range")
            self.assertEqual(anomalies[0]["severity"], "high")

        # Boundary [18, 90] is valid
        self.assertEqual(audit_card_anomalies(_rich_card(minimum_age=18, maximum_age=90)), [])

    def test_extreme_lounge_count(self):
        anomalies = audit_card_anomalies(
            _rich_card(domestic_lounge_visits=120, international_lounge_visits=150)
        )
        codes = [(a["code"], a["severity"], a["field"]) for a in anomalies]
        self.assertIn(("extreme_lounge_count", "medium", "domestic_lounge_visits"), codes)
        self.assertIn(("extreme_lounge_count", "medium", "international_lounge_visits"), codes)

        # Boundary 100 is valid
        self.assertEqual(
            audit_card_anomalies(_rich_card(domestic_lounge_visits=100, international_lounge_visits=100)),
            [],
        )

    def test_html_leak_in_name(self):
        cases = [
            "HDFC <b>Regalia</b> Credit Card",
            "Axis Miles &amp; More Credit Card",
            "A" * 86,
        ]
        for bad_name in cases:
            anomalies = audit_card_anomalies(_rich_card(card_name=bad_name))
            self.assertEqual(len(anomalies), 1)
            self.assertEqual(anomalies[0]["code"], "html_leak_in_name")
            self.assertEqual(anomalies[0]["severity"], "medium")
            self.assertEqual(anomalies[0]["field"], "card_name")
            self.assertEqual(anomalies[0]["value"], bad_name)

        # Exactly 85 chars without HTML is valid
        self.assertEqual(audit_card_anomalies(_rich_card(card_name="A" * 85)), [])

    def test_missing_evidence_for_fees(self):
        for bad_ev in (None, {}, {"annual_fee": []}):
            anomalies = audit_card_anomalies(_rich_card(evidence=bad_ev))
            self.assertEqual(len(anomalies), 1)
            self.assertEqual(anomalies[0]["code"], "missing_evidence_for_fees")
            self.assertEqual(anomalies[0]["severity"], "low")
            self.assertEqual(anomalies[0]["field"], "evidence")

        # Card with no populated fees does not trigger missing_evidence_for_fees
        no_fee_card = _bare_d_card(evidence={})
        self.assertEqual(audit_card_anomalies(no_fee_card), [])


class TestBuildCatalogTelemetry(unittest.TestCase):
    def test_telemetry_aggregation_and_missing_operational_files(self):
        cards = [
            _rich_card(card_id="c1", issuer="HDFC Bank"),
            _rich_card(card_id="c2", issuer="HDFC Bank", forex_markup_pct=15.0),  # invalid_forex (high)
            _partial_b_card(card_id="c3", issuer="Axis Bank"),
            _partial_c_card(card_id="c4", issuer="SBI Card", evidence={}),  # missing_evidence_for_fees (low)
            _bare_d_card(card_id="c5", issuer="HDFC Bank"),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "does_not_exist"
            telemetry = build_catalog_telemetry(
                cards,
                dlq_path=missing_dir / "dlq.json",
                scheduler_state_path=missing_dir / "scheduler_state.json",
                auto_heal_state_path=missing_dir / "auto_heal_state.json",
                http_cache_path=missing_dir / "http_cache.json",
                generated_at="2026-12-12T17:00:00+00:00",
            )

        self.assertEqual(telemetry["generated_at"], "2026-12-12T17:00:00+00:00")
        self.assertEqual(telemetry["total_cards"], 5)
        self.assertEqual(telemetry["total_issuers"], 3)

        oq = telemetry["overall_quality"]
        self.assertEqual(sum(oq["grade_distribution"].values()), 5)
        self.assertEqual(oq["grade_distribution"], {"A+": 2, "A": 0, "B": 1, "C": 1, "D": 1})
        self.assertGreater(oq["avg_score"], 0)
        self.assertEqual(oq["median_score"], 66.0)

        # Issuer scorecard sorted by card_count DESC
        scorecard = telemetry["issuer_scorecard"]
        self.assertEqual(len(scorecard), 3)
        self.assertEqual(scorecard[0]["issuer"], "HDFC Bank")
        self.assertEqual(scorecard[0]["card_count"], 3)
        self.assertEqual(scorecard[0]["anomaly_count"], 1)
        self.assertEqual(scorecard[0]["fee_coverage_pct"], 66.67)
        self.assertEqual(scorecard[0]["forex_coverage_pct"], 66.67)
        self.assertEqual(scorecard[0]["lounge_coverage_pct"], 66.67)
        self.assertEqual(scorecard[0]["rewards_coverage_pct"], 66.67)

        # Field fill rates & top extraction gaps
        fill = telemetry["field_fill_rates"]
        self.assertIn("annual_fee", fill)
        self.assertEqual(fill["annual_fee"]["count"], 4)
        self.assertEqual(fill["annual_fee"]["pct"], 80.0)

        gaps = telemetry["top_extraction_gaps"]
        self.assertEqual(len(gaps), 10)
        for gap in gaps:
            self.assertEqual(gap["populated"] + gap["missing"], 5)
        self.assertEqual(gaps, sorted(gaps, key=lambda g: (g["fill_pct"], g["field"])))

        # Anomalies prioritized high -> low
        an = telemetry["anomalies"]
        self.assertEqual(an["total"], 2)
        self.assertEqual(an["by_severity"], {"high": 1, "medium": 0, "low": 1})
        self.assertEqual(an["by_code"], {"invalid_forex": 1, "missing_evidence_for_fees": 1})
        self.assertEqual(an["sample"][0]["severity"], "high")
        self.assertEqual(an["sample"][1]["severity"], "low")

        # Clean operational defaults when files are absent
        self.assertEqual(
            telemetry["operational"],
            {
                "dlq_count": 0,
                "http_cache_entries": 0,
                "last_scheduler_run": None,
                "last_auto_heal_status": None,
            },
        )

    def test_operational_files_populated_and_corrupt_handling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dlq_path = root / "dlq.json"
            http_cache_path = root / "http_cache.json"
            scheduler_state_path = root / "scheduler_state.json"
            auto_heal_state_path = root / "auto_heal_state.json"

            dlq_path.write_text(
                json.dumps([{"url": "https://a.example"}, {"url": "https://b.example"}]),
                encoding="utf-8",
            )
            http_cache_path.write_text(
                json.dumps(
                    {
                        "https://bank.example/c1": {"etag": "e1"},
                        "https://bank.example/c2": {"etag": "e2"},
                        "https://bank.example/c3": {"etag": "e3"},
                    }
                ),
                encoding="utf-8",
            )
            scheduler_state_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "updated_at": "2026-12-12T16:30:00+00:00",
                        "recent_runs": [
                            {
                                "job": "live_catalog_etl",
                                "status": "ok",
                                "started_at": "2026-12-12T16:28:00+00:00",
                                "finished_at": "2026-12-12T16:30:00+00:00",
                                "duration_ms": 120000,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            auto_heal_state_path.write_text(
                json.dumps(
                    {
                        "updated_at": "2026-12-12T16:31:00+00:00",
                        "last_report": {"status": "healthy", "checked_at": "2026-12-12T16:31:00+00:00"},
                    }
                ),
                encoding="utf-8",
            )

            telemetry = build_catalog_telemetry(
                [_rich_card()],
                dlq_path=dlq_path,
                scheduler_state_path=scheduler_state_path,
                auto_heal_state_path=auto_heal_state_path,
                http_cache_path=http_cache_path,
            )
            op = telemetry["operational"]
            self.assertEqual(op["dlq_count"], 2)
            self.assertEqual(op["http_cache_entries"], 3)
            self.assertEqual(op["last_scheduler_run"]["job"], "live_catalog_etl")
            self.assertEqual(op["last_scheduler_run"]["status"], "ok")
            self.assertEqual(op["last_auto_heal_status"], "healthy")

            # Corrupt JSON files must NEVER crash
            for p in (dlq_path, http_cache_path, scheduler_state_path, auto_heal_state_path):
                p.write_text("{broken json!!!", encoding="utf-8")

            corrupt_telemetry = build_catalog_telemetry(
                [],
                dlq_path=dlq_path,
                scheduler_state_path=scheduler_state_path,
                auto_heal_state_path=auto_heal_state_path,
                http_cache_path=http_cache_path,
            )
            self.assertEqual(corrupt_telemetry["total_cards"], 0)
            self.assertEqual(corrupt_telemetry["overall_quality"]["avg_score"], 0.0)
            self.assertEqual(
                corrupt_telemetry["operational"],
                {
                    "dlq_count": 0,
                    "http_cache_entries": 0,
                    "last_scheduler_run": None,
                    "last_auto_heal_status": None,
                },
            )

    def test_anomaly_sample_capped_at_25(self):
        cards = [
            _rich_card(card_id=f"bad-{i}", joining_fee=-100.0)
            for i in range(30)
        ]
        telemetry = build_catalog_telemetry(cards)
        self.assertEqual(telemetry["anomalies"]["total"], 30)
        self.assertEqual(len(telemetry["anomalies"]["sample"]), 25)

    def test_real_catalog_smoke_435_cards(self):
        cards = json.loads(REAL_CARDS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(cards), 435)

        telemetry = build_catalog_telemetry(cards)
        self.assertEqual(telemetry["total_cards"], 435)
        self.assertGreaterEqual(telemetry["total_issuers"], 15)

        oq = telemetry["overall_quality"]
        self.assertGreaterEqual(oq["avg_score"], 0.0)
        self.assertLessEqual(oq["avg_score"], 100.0)
        self.assertEqual(sum(oq["grade_distribution"].values()), 435)

        scorecard = telemetry["issuer_scorecard"]
        self.assertEqual(sum(row["card_count"] for row in scorecard), 435)
        counts = [row["card_count"] for row in scorecard]
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertEqual(len(telemetry["top_extraction_gaps"]), 10)


class TestQualityEngineCLIAndAPI(unittest.TestCase):
    def test_cli_writes_telemetry_to_temp_file_and_prints_json(self):
        cards = [_rich_card(), _partial_b_card(), _bare_d_card()]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_path = root / "cards.json"
            output_path = root / "out" / "telemetry.json"
            input_path.write_text(json.dumps(cards), encoding="utf-8")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = quality_engine_main(
                    [
                        "--input",
                        str(input_path),
                        "--output",
                        str(output_path),
                        "--dlq",
                        str(root / "missing_dlq.json"),
                        "--scheduler-state",
                        str(root / "missing_sched.json"),
                        "--auto-heal-state",
                        str(root / "missing_heal.json"),
                        "--http-cache",
                        str(root / "missing_cache.json"),
                        "--json",
                    ]
                )

            self.assertEqual(rc, 0)
            self.assertTrue(output_path.exists())
            file_payload = json.loads(output_path.read_text(encoding="utf-8"))
            stdout_payload = json.loads(buf.getvalue())
            self.assertEqual(file_payload, stdout_payload)
            self.assertEqual(file_payload["total_cards"], 3)
            self.assertEqual(file_payload["total_issuers"], 3)

    def test_api_etl_metrics_endpoint_and_secret_redaction(self):
        secret_token = "ultra-secret-admin-token-424242"
        secret_db_url = "postgresql://etl_user:supersecretpass99@db.internal:5432/mfapis"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").mkdir(parents=True)
            (root / "docs" / "data").mkdir(parents=True)
            (root / "artifacts").mkdir(parents=True)

            cards = [
                _rich_card(card_id="api-c1", issuer="HDFC Bank"),
                _partial_b_card(card_id="api-c2", issuer="HDFC Bank"),
                # Inject a card_name anomaly containing the secret token to verify redaction
                _bare_d_card(
                    card_id="api-c3",
                    issuer="Axis Bank",
                    card_name=f"<b>Leaked</b> {secret_token} Card",
                ),
            ]
            cards_path = root / "data" / "cards.json"
            cards_path.write_text(json.dumps(cards), encoding="utf-8")

            (root / "artifacts" / "dlq.json").write_text(
                json.dumps({"entries": [{"url": "https://fail.example/1"}]}),
                encoding="utf-8",
            )
            (root / "artifacts" / "http_cache.json").write_text(
                json.dumps({"https://ok.example/1": {}, "https://ok.example/2": {}}),
                encoding="utf-8",
            )
            (root / "artifacts" / "scheduler_state.json").write_text(
                json.dumps(
                    {
                        "recent_runs": [
                            {
                                "job": "live_catalog_etl",
                                "status": "failed",
                                "started_at": "2026-12-12T17:00:00+00:00",
                                "finished_at": "2026-12-12T17:01:00+00:00",
                                "duration_ms": 60000,
                                "error": f"DB connection failed for {secret_db_url}",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (root / "artifacts" / "auto_heal_state.json").write_text(
                json.dumps({"last_report": {"status": "healed"}}),
                encoding="utf-8",
            )

            prev_db_url = os.environ.get("DATABASE_URL")
            os.environ["DATABASE_URL"] = secret_db_url
            try:
                app = create_app(
                    cards_path=cards_path,
                    changelog_path=root / "docs" / "data" / "changelog.json",
                    admin_token=secret_token,
                    repo_root=root,
                    scheduler_state_path=root / "artifacts" / "scheduler_state.json",
                    auto_heal_state_path=root / "artifacts" / "auto_heal_state.json",
                    data_dir=root / "data",
                    docs_data_dir=root / "docs" / "data",
                )

                status, headers, body = handle_request(app, "GET", "/api/v1/etl/metrics")
            finally:
                if prev_db_url is None:
                    os.environ.pop("DATABASE_URL", None)
                else:
                    os.environ["DATABASE_URL"] = prev_db_url

            self.assertEqual(status, 200)
            self.assertIn("application/json", headers["Content-Type"])
            self.assertEqual(body["total_cards"], 3)
            self.assertEqual(body["total_issuers"], 2)
            self.assertEqual(body["issuer_scorecard"][0]["issuer"], "HDFC Bank")
            self.assertEqual(body["issuer_scorecard"][0]["card_count"], 2)
            self.assertEqual(body["operational"]["dlq_count"], 1)
            self.assertEqual(body["operational"]["http_cache_entries"], 2)
            self.assertEqual(body["operational"]["last_auto_heal_status"], "healed")
            self.assertEqual(body["operational"]["last_scheduler_run"]["job"], "live_catalog_etl")

            serialized = json.dumps(body)
            self.assertNotIn(secret_token, serialized)
            self.assertNotIn(secret_db_url, serialized)
            self.assertIn("[REDACTED]", serialized)

            # Method guard: POST to read-only metrics endpoint returns 405
            post_status, _, _ = handle_request(app, "POST", "/api/v1/etl/metrics")
            self.assertEqual(post_status, 405)


if __name__ == "__main__":
    unittest.main()
