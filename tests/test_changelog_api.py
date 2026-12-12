import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from api.server import create_app, handle_request
from pipeline.catalog import Store, review
from pipeline.changelog import build_changelog_from_store, classify_change, cli as changelog_cli, diff_snapshots


def _sample_cards():
    return [
        {
            "card_id": "card-cashback-1",
            "issuer": "HDFC Bank",
            "card_name": "Millennia Credit Card",
            "official_url": "https://www.hdfcbank.com/millennia",
            "source_url": "https://www.hdfcbank.com/millennia",
            "completeness": 1.0,
            "card_category": ["cashback", "shopping"],
            "card_network": ["Visa", "RuPay"],
            "upi_enabled": True,
            "joining_fee": 1000.0,
            "annual_fee": 1000.0,
            "annual_fee_waiver_spend": 100000.0,
            "forex_markup_pct": 3.5,
            "fuel_surcharge_waiver_pct": 1.0,
            "fuel_surcharge_waiver_cap": 250.0,
            "domestic_lounge_visits": 4,
            "international_lounge_visits": 0,
            "reward_point_value_inr": 1.0,
            "reward_exclusions": ["fuel", "utility"],
            "eligibility_rules": [
                {
                    "employment_type": "salaried",
                    "minimum_monthly_salary": 35000.0,
                    "minimum_annual_income": None,
                    "minimum_age": 21,
                    "maximum_age": 40,
                }
            ],
            "rewards": [
                {
                    "reward_type": "cashback",
                    "reward_rate": 5.0,
                    "reward_unit": "percent",
                    "spend_category": "Online",
                    "monthly_cap": 1000.0,
                    "evidence": "5% cashback on Amazon, Flipkart online spends",
                },
                {
                    "reward_type": "cashback",
                    "reward_rate": 1.0,
                    "reward_unit": "percent",
                    "spend_category": "All Spends",
                    "monthly_cap": 1000.0,
                    "evidence": "1% cashback on all other retail spends",
                },
            ],
            "benefits": [{"benefit_description": "4 domestic lounge visits per year"}],
            "welcome_benefits": ["1000 CashPoints"],
            "evidence": {"annual_fee": ["Annual Fee: Rs. 1,000 + taxes"]},
        },
        {
            "card_id": "card-travel-2",
            "issuer": "Axis Bank",
            "card_name": "Atlas Travel Credit Card",
            "official_url": "https://www.axisbank.com/atlas",
            "source_url": "https://www.axisbank.com/atlas",
            "completeness": 0.75,
            "card_category": ["travel"],
            "card_network": ["Visa"],
            "upi_enabled": False,
            "joining_fee": 5000.0,
            "annual_fee": 5000.0,
            "annual_fee_waiver_spend": None,
            "forex_markup_pct": 2.0,
            "fuel_surcharge_waiver_pct": None,
            "domestic_lounge_visits": 8,
            "international_lounge_visits": 4,
            "reward_point_value_inr": 2.0,
            "reward_exclusions": ["fuel", "utility"],
            "eligibility_rules": [
                {
                    "employment_type": "salaried",
                    "minimum_monthly_salary": 100000.0,
                    "minimum_annual_income": None,
                    "minimum_age": 21,
                    "maximum_age": 65,
                }
            ],
            "rewards": [
                {
                    "reward_type": "points",
                    "reward_rate": 5.0,
                    "reward_unit": "points per INR 100",
                    "spend_category": "Travel",
                    "monthly_cap": None,
                    "evidence": "5 EDGE Miles per Rs 100 on travel airlines and hotels",
                },
                {
                    "reward_type": "points",
                    "reward_rate": 2.0,
                    "reward_unit": "points per INR 100",
                    "spend_category": "All Spends",
                    "monthly_cap": None,
                    "evidence": "2 EDGE Miles per Rs 100 on all other spends",
                },
            ],
            "benefits": [{"benefit_description": "8 domestic and 4 international lounge visits"}],
            "welcome_benefits": ["2500 EDGE Miles"],
            "evidence": {"annual_fee": ["Renewal fee: Rs. 5,000"]},
        },
        {
            "card_id": "card-unknown-3",
            "issuer": "SBI Card",
            "card_name": "Mystery Card",
            "official_url": "https://www.sbicard.com/mystery",
            "source_url": "https://www.sbicard.com/mystery",
            "completeness": 0.25,
            "card_category": ["fuel"],
            "card_network": ["Mastercard"],
            "upi_enabled": False,
            "joining_fee": None,
            "annual_fee": None,
            "annual_fee_waiver_spend": None,
            "forex_markup_pct": None,
            "domestic_lounge_visits": None,
            "international_lounge_visits": None,
            "reward_point_value_inr": None,
            "rewards": [],
            "benefits": [],
            "evidence": {},
        },
    ]


class ChangelogTests(unittest.TestCase):
    def test_classify_change_devaluation_and_improvement(self):
        for field in (
            "joining_fee",
            "annual_fee",
            "annual_fee_waiver_spend",
            "forex_markup_pct",
            "interest_rate_monthly_pct",
            "interest_rate_annual_pct",
            "addon_card_fee",
        ):
            self.assertEqual(classify_change(field, 500, 1000), "devaluation")
            self.assertEqual(classify_change(field, 1000, 500), "improvement")

        for field in (
            "domestic_lounge_visits",
            "international_lounge_visits",
            "fuel_surcharge_waiver_pct",
            "reward_point_value_inr",
        ):
            self.assertEqual(classify_change(field, 8, 4), "devaluation")
            self.assertEqual(classify_change(field, 4, 8), "improvement")

        self.assertEqual(classify_change("annual_fee", None, 500), "change")
        self.assertEqual(classify_change("annual_fee", 500, 500), "change")
        self.assertEqual(classify_change("upi_enabled", False, True), "change")
        self.assertEqual(classify_change("card_network", ["Visa"], ["Visa", "RuPay"]), "change")

    def test_build_changelog_from_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "catalog.sqlite")
            store = Store(db_path)
            try:
                source = {
                    "issuer": "HDFC Bank",
                    "card_name": "Regalia Gold",
                    "source_url": "https://www.hdfcbank.com/regalia-gold",
                }
                base_payload = {
                    "annual_fee": 2500.0,
                    "forex_markup_pct": 3.5,
                    "domestic_lounge_visits": 12,
                    "evidence": {
                        "annual_fee": ["Annual Fee: Rs. 2,500"],
                        "forex_markup_pct": ["Forex Markup: 3.5%"],
                        "domestic_lounge_visits": ["12 complimentary domestic lounge visits"],
                    },
                }
                self.assertEqual(
                    store.observe(source, base_payload, [], "h1", "html", "2026-01-01T00:00:00+00:00"),
                    "inserted",
                )

                # Descriptive change: lounge visits reduced -> updated + devaluation
                updated_payload = json.loads(json.dumps(base_payload))
                updated_payload["domestic_lounge_visits"] = 8
                updated_payload["evidence"]["domestic_lounge_visits"] = ["8 complimentary domestic lounge visits"]
                self.assertEqual(
                    store.observe(source, updated_payload, [], "h2", "html", "2026-02-01T00:00:00+00:00"),
                    "updated",
                )

                # Critical change: forex markup lowered -> flagged, then approved -> improvement
                approved_payload = json.loads(json.dumps(updated_payload))
                approved_payload["forex_markup_pct"] = 2.0
                approved_payload["evidence"]["forex_markup_pct"] = ["Forex Markup reduced to 2.0%"]
                self.assertEqual(
                    store.observe(source, approved_payload, [], "h3", "html", "2026-03-01T00:00:00+00:00"),
                    "flagged",
                )
                obs_id = store.sql(
                    "SELECT observation_id FROM mf_history WHERE verification_status='flagged'"
                ).fetchone()[0]
                review(store, obs_id, "approve")

                # Another critical change left flagged: annual_fee hiked -> flagged + devaluation
                flagged_payload = json.loads(json.dumps(approved_payload))
                flagged_payload["annual_fee"] = 3500.0
                flagged_payload["evidence"]["annual_fee"] = ["Annual Fee revised to Rs. 3,500"]
                self.assertEqual(
                    store.observe(source, flagged_payload, [], "h4", "html", "2026-04-01T00:00:00+00:00"),
                    "flagged",
                )

                events = build_changelog_from_store(store, limit=50)
                self.assertEqual(len(events), 3)
                by_field = {e["field"]: e for e in events}

                self.assertEqual(by_field["domestic_lounge_visits"]["status"], "updated")
                self.assertEqual(by_field["domestic_lounge_visits"]["impact"], "devaluation")
                self.assertEqual(by_field["domestic_lounge_visits"]["old_value"], 12)
                self.assertEqual(by_field["domestic_lounge_visits"]["new_value"], 8)
                self.assertEqual(
                    by_field["domestic_lounge_visits"]["evidence"],
                    ["8 complimentary domestic lounge visits"],
                )

                self.assertEqual(by_field["forex_markup_pct"]["status"], "approved")
                self.assertEqual(by_field["forex_markup_pct"]["impact"], "improvement")
                self.assertEqual(by_field["forex_markup_pct"]["old_value"], 3.5)
                self.assertEqual(by_field["forex_markup_pct"]["new_value"], 2.0)

                self.assertEqual(by_field["annual_fee"]["status"], "flagged")
                self.assertEqual(by_field["annual_fee"]["impact"], "devaluation")
                self.assertEqual(by_field["annual_fee"]["old_value"], 2500.0)
                self.assertEqual(by_field["annual_fee"]["new_value"], 3500.0)
                self.assertEqual(by_field["annual_fee"]["issuer"], "HDFC Bank")
                self.assertEqual(by_field["annual_fee"]["card_name"], "Regalia Gold")
            finally:
                store.db.close()

    def test_diff_snapshots_and_cli(self):
        old_cards = _sample_cards()
        new_cards = json.loads(json.dumps(old_cards))
        new_cards[0]["annual_fee"] = 1500.0
        new_cards[0]["evidence"]["annual_fee"] = ["Annual Fee hiked to Rs. 1,500"]
        new_cards[1]["domestic_lounge_visits"] = 12
        new_cards[1]["evidence"]["domestic_lounge_visits"] = ["12 domestic lounge visits"]

        events = diff_snapshots(old_cards, new_cards)
        self.assertEqual(len(events), 2)
        by_field = {(e["card_id"], e["field"]): e for e in events}
        self.assertEqual(by_field[("card-cashback-1", "annual_fee")]["impact"], "devaluation")
        self.assertEqual(by_field[("card-cashback-1", "annual_fee")]["evidence"], ["Annual Fee hiked to Rs. 1,500"])
        self.assertEqual(by_field[("card-travel-2", "domestic_lounge_visits")]["impact"], "improvement")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            old_path = tmp_path / "old.json"
            new_path = tmp_path / "new.json"
            out_diff = tmp_path / "diff.json"
            out_base = tmp_path / "baseline.json"
            old_path.write_text(json.dumps(old_cards), encoding="utf-8")
            new_path.write_text(json.dumps(new_cards), encoding="utf-8")

            self.assertEqual(
                changelog_cli(["--old", str(old_path), "--new", str(new_path), "--output", str(out_diff)]),
                0,
            )
            diff_doc = json.loads(out_diff.read_text(encoding="utf-8"))
            self.assertEqual(diff_doc["total_cards"], 3)
            self.assertEqual(len(diff_doc["events"]), 2)

            self.assertEqual(
                changelog_cli(["--cards", str(new_path), "--output", str(out_base)]),
                0,
            )
            base_doc = json.loads(out_base.read_text(encoding="utf-8"))
            self.assertEqual(base_doc["total_cards"], 3)
            self.assertEqual(base_doc["events"], [])
            self.assertIn("generated_at", base_doc)


class RestAPITests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.cards_path = self.tmp_path / "cards.json"
        self.changelog_path = self.tmp_path / "changelog.json"
        self.cards_path.write_text(json.dumps(_sample_cards()), encoding="utf-8")
        self.changelog_path.write_text(
            json.dumps(
                {
                    "generated_at": "2026-12-12T00:00:00+00:00",
                    "total_cards": 3,
                    "events": [
                        {
                            "card_id": "card-cashback-1",
                            "issuer": "HDFC Bank",
                            "card_name": "Millennia Credit Card",
                            "source_url": "https://www.hdfcbank.com/millennia",
                            "detected_at": "2026-12-12T00:00:00+00:00",
                            "status": "approved",
                            "impact": "devaluation",
                            "field": "annual_fee",
                            "old_value": 1000.0,
                            "new_value": 1500.0,
                            "evidence": ["Annual Fee: Rs. 1,500"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.app = create_app(cards_path=self.cards_path, changelog_path=self.changelog_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_health_and_cors(self):
        status, headers, body = handle_request(self.app, "GET", "/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["backend"], "json")
        self.assertIsInstance(body["cached_at"], str)
        self.assertTrue(body["cached_at"])
        self.assertEqual(body["cards_count"], 3)
        self.assertEqual(body["changelog_events"], 1)

        status, headers, body = handle_request(self.app, "OPTIONS", "/api/v1/cards")
        self.assertEqual(status, 204)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.assertIsNone(body)

        status, _, body = handle_request(self.app, "POST", "/api/v1/cards")
        self.assertEqual(status, 405)

    def test_cards_filtering_and_pagination(self):
        status, _, body = handle_request(self.app, "GET", "/api/v1/cards", "issuer=hdfc")
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["card_id"], "card-cashback-1")

        status, _, body = handle_request(self.app, "GET", "/api/v1/cards", "category=travel")
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["card_id"], "card-travel-2")

        status, _, body = handle_request(self.app, "GET", "/api/v1/cards", "network=rupay&upi=true")
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["card_id"], "card-cashback-1")

        # Unknown annual_fee (None) must NOT pass max_fee filter
        status, _, body = handle_request(self.app, "GET", "/api/v1/cards", "max_fee=1500")
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["card_id"], "card-cashback-1")

        status, _, body = handle_request(self.app, "GET", "/api/v1/cards", "min_lounge=10")
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["card_id"], "card-travel-2")

        status, _, body = handle_request(self.app, "GET", "/api/v1/cards", "q=atlas")
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["card_id"], "card-travel-2")

        status, _, body = handle_request(self.app, "GET", "/api/v1/cards", "limit=1&offset=1")
        self.assertEqual(body["total"], 3)
        self.assertEqual(len(body["items"]), 1)
        self.assertEqual(body["items"][0]["card_id"], "card-travel-2")

    def test_card_detail_and_compare_and_changelog(self):
        status, _, body = handle_request(self.app, "GET", "/api/v1/cards/card-travel-2")
        self.assertEqual(status, 200)
        self.assertEqual(body["card_name"], "Atlas Travel Credit Card")

        status, _, _ = handle_request(self.app, "GET", "/api/v1/cards/does-not-exist")
        self.assertEqual(status, 404)

        status, _, body = handle_request(self.app, "GET", "/api/v1/compare", "ids=card-cashback-1,card-travel-2,missing-x")
        self.assertEqual(status, 200)
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["missing_ids"], ["missing-x"])

        status, _, _ = handle_request(self.app, "GET", "/api/v1/compare")
        self.assertEqual(status, 400)

        status, _, body = handle_request(self.app, "GET", "/api/v1/changelog", "impact=devaluation&limit=5")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["events"]), 1)
        self.assertEqual(body["events"][0]["field"], "annual_fee")

    def test_recommend_net_annual_value_and_eligibility(self):
        # User with ₹50,000 monthly salary, salaried, age 28, ₹10,000/mo online + ₹2,000/mo fuel
        # Millennia: eligible (min salary 35k), annual spend 144k >= 100k waiver -> fee waived (₹0)!
        # Online cashback: 5% of 10k = 500/mo -> ₹6,000/yr; fuel waiver 1% of 2k = 20/mo -> ₹240/yr -> Net ₹6,240
        # Atlas: ineligible (min salary 100k > 50k) -> filtered out!
        status, _, body = handle_request(
            self.app,
            "GET",
            "/api/v1/recommend",
            "online=10000&fuel=2000&monthly_income=50000&employment_type=salaried&age=28&top=5",
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["total_annual_spend_inr"], 144000.0)
        rec_ids = [r["card_id"] for r in body["recommendations"]]
        self.assertNotIn("card-travel-2", rec_ids)
        self.assertEqual(rec_ids[0], "card-cashback-1")

        top_card = body["recommendations"][0]
        self.assertTrue(top_card["fee_waived"])
        self.assertEqual(top_card["effective_annual_fee"], 0.0)
        self.assertEqual(top_card["breakdown"]["category_rewards_inr"]["online"], 6000.0)
        self.assertEqual(top_card["fuel_waiver_inr"], 240.0)
        self.assertEqual(top_card["net_annual_value_inr"], 6240.0)
        self.assertEqual(top_card["eligibility"]["status"], "eligible")

        # High-income heavy traveler with forex spend: Atlas should win!
        # Travel 30k/mo -> 5 pts/100 * ₹2 = 10% -> ₹36,000/yr; Forex 10k/mo -> 2% cost = ₹2,400/yr; Fee ₹5,000
        status, _, body = handle_request(
            self.app,
            "GET",
            "/api/v1/recommend",
            "travel=30000&forex=10000&monthly_income=150000&employment_type=salaried&age=30&top=5",
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["recommendations"][0]["card_id"], "card-travel-2")
        atlas = body["recommendations"][0]
        self.assertEqual(atlas["forex_cost_inr"], 2400.0)
        self.assertEqual(atlas["effective_annual_fee"], 5000.0)
        self.assertGreater(atlas["net_annual_value_inr"], 25000.0)

    def test_stacks_2_card_and_3_card_optimization(self):
        stack_cards = [
            {
                "card_id": "card-online",
                "issuer": "HDFC Bank",
                "card_name": "Online Cashback Card",
                "official_url": "https://www.hdfcbank.com/online",
                "completeness": 1.0,
                "card_category": ["cashback", "shopping"],
                "card_network": ["Visa"],
                "upi_enabled": False,
                "annual_fee": 1000.0,
                "annual_fee_waiver_spend": 100000.0,
                "forex_markup_pct": 3.5,
                "reward_point_value_inr": 1.0,
                "reward_exclusions": ["fuel"],
                "eligibility_rules": [
                    {
                        "employment_type": "salaried",
                        "minimum_monthly_salary": 35000.0,
                        "minimum_age": 21,
                        "maximum_age": 60,
                    }
                ],
                "rewards": [
                    {
                        "reward_type": "cashback",
                        "reward_rate": 5.0,
                        "reward_unit": "percent",
                        "spend_category": "Online",
                        "monthly_cap": None,
                        "evidence": "5% cashback on online spends",
                    },
                    {
                        "reward_type": "cashback",
                        "reward_rate": 1.0,
                        "reward_unit": "percent",
                        "spend_category": "All Spends",
                        "monthly_cap": None,
                        "evidence": "1% cashback on all other spends",
                    },
                ],
            },
            {
                "card_id": "card-travel",
                "issuer": "Axis Bank",
                "card_name": "Atlas Travel Card",
                "official_url": "https://www.axisbank.com/atlas",
                "completeness": 1.0,
                "card_category": ["travel"],
                "card_network": ["Visa"],
                "upi_enabled": False,
                "annual_fee": 5000.0,
                "annual_fee_waiver_spend": None,
                "forex_markup_pct": 2.0,
                "reward_point_value_inr": 2.0,
                "reward_exclusions": ["fuel"],
                "eligibility_rules": [
                    {
                        "employment_type": "salaried",
                        "minimum_monthly_salary": 100000.0,
                        "minimum_age": 21,
                        "maximum_age": 65,
                    }
                ],
                "rewards": [
                    {
                        "reward_type": "points",
                        "reward_rate": 5.0,
                        "reward_unit": "points per INR 100",
                        "spend_category": "Travel",
                        "monthly_cap": None,
                        "evidence": "5 EDGE Miles per Rs 100 on travel airlines and hotels",
                    },
                    {
                        "reward_type": "points",
                        "reward_rate": 2.0,
                        "reward_unit": "points per INR 100",
                        "spend_category": "All Spends",
                        "monthly_cap": None,
                        "evidence": "2 EDGE Miles per Rs 100 on all other spends",
                    },
                ],
            },
            {
                "card_id": "card-upi",
                "issuer": "Kotak Mahindra Bank",
                "card_name": "RuPay UPI LTF Card",
                "official_url": "https://www.kotak.com/upi",
                "completeness": 1.0,
                "card_category": ["upi", "cashback"],
                "card_network": ["RuPay"],
                "upi_enabled": True,
                "annual_fee": 0.0,
                "annual_fee_waiver_spend": None,
                "forex_markup_pct": 3.5,
                "reward_point_value_inr": 1.0,
                "rewards": [
                    {
                        "reward_type": "cashback",
                        "reward_rate": 3.0,
                        "reward_unit": "percent",
                        "spend_category": "UPI",
                        "monthly_cap": None,
                        "evidence": "3% cashback on UPI scan and pay spends",
                    }
                ],
            },
            {
                "card_id": "card-fuel-forex",
                "issuer": "IDFC FIRST Bank",
                "card_name": "Zero Forex Fuel Card",
                "official_url": "https://www.idfcfirstbank.com/fuel",
                "completeness": 1.0,
                "card_category": ["fuel", "travel"],
                "card_network": ["Mastercard"],
                "upi_enabled": False,
                "annual_fee": 500.0,
                "annual_fee_waiver_spend": 50000.0,
                "forex_markup_pct": 0.0,
                "fuel_surcharge_waiver_pct": 1.0,
                "fuel_surcharge_waiver_cap": 250.0,
                "rewards": [
                    {
                        "reward_type": "cashback",
                        "reward_rate": 5.0,
                        "reward_unit": "percent",
                        "spend_category": "Fuel",
                        "monthly_cap": None,
                        "evidence": "5% cashback on petrol and diesel fuel spends",
                    }
                ],
            },
            {
                "card_id": "card-ineligible",
                "issuer": "Private Bank",
                "card_name": "Ultra Reserve Card",
                "official_url": "https://example.com/ultra",
                "completeness": 1.0,
                "card_category": ["travel"],
                "card_network": ["Visa"],
                "upi_enabled": True,
                "annual_fee": 0.0,
                "forex_markup_pct": 0.0,
                "eligibility_rules": [
                    {
                        "employment_type": "salaried",
                        "minimum_monthly_salary": 500000.0,
                        "minimum_age": 21,
                        "maximum_age": 65,
                    }
                ],
                "rewards": [
                    {
                        "reward_type": "cashback",
                        "reward_rate": 15.0,
                        "reward_unit": "percent",
                        "spend_category": "All Spends",
                        "monthly_cap": None,
                        "evidence": "15% cashback on all spends",
                    }
                ],
            },
        ]
        stack_cards_path = self.tmp_path / "stack_cards.json"
        stack_cards_path.write_text(json.dumps(stack_cards), encoding="utf-8")
        app = create_app(cards_path=stack_cards_path, changelog_path=self.changelog_path)

        # 2-card optimization:
        # Best single = Atlas Travel: online 4.8k + travel 36k + forex 4.8k - forex cost 2.4k - fee 5k = ₹38,200
        # Best 2-card = Atlas Travel + RuPay UPI LTF: adds ₹5,400 UPI cashback with ₹0 fee -> ₹43,600 (+₹5,400)
        qs_base = "online=10000&travel=30000&upi=15000&forex=10000&monthly_income=150000&employment_type=salaried&age=30"
        status, _, body2 = handle_request(app, "GET", "/api/v1/stacks", qs_base + "&max_cards=2")
        self.assertEqual(status, 200)
        self.assertEqual(body2["eligible_cards"], 4)  # Ultra Reserve filtered out
        self.assertEqual(body2["best_single_card"]["card_id"], "card-travel")
        self.assertEqual(body2["best_single_card"]["net_annual_value_inr"], 38200.0)
        self.assertIsNone(body2["best_3_card_stack"])

        best2 = body2["best_2_card_stack"]
        self.assertIsNotNone(best2)
        self.assertEqual(best2["stack_size"], 2)
        self.assertEqual(set(best2["card_ids"]), {"card-travel", "card-upi"})
        self.assertEqual(best2["category_assignments"]["upi"]["card_id"], "card-upi")
        self.assertEqual(best2["category_assignments"]["travel"]["card_id"], "card-travel")
        self.assertEqual(best2["category_assignments"]["forex"]["card_id"], "card-travel")
        self.assertEqual(best2["combined_annual_fee_inr"], 5000.0)
        self.assertEqual(best2["forex_cost_inr"], 2400.0)
        self.assertEqual(best2["net_annual_value_inr"], 43600.0)
        self.assertEqual(best2["extra_value_vs_best_single_inr"], 5400.0)

        # 3-card optimization:
        # Adds Online Cashback Card for online (₹1.2L >= ₹1L waiver -> fee waived ₹0, 5% = ₹6k vs Atlas 4% = ₹4.8k)
        # Net = ₹44,800 -> +₹6,600 over best single card, +₹1,200 over best 2-card stack!
        status, _, body3 = handle_request(app, "GET", "/api/v1/stacks", qs_base + "&max_cards=3")
        self.assertEqual(status, 200)
        best3 = body3["best_3_card_stack"]
        self.assertIsNotNone(best3)
        self.assertEqual(best3["stack_size"], 3)
        self.assertEqual(set(best3["card_ids"]), {"card-travel", "card-upi", "card-online"})
        self.assertEqual(best3["category_assignments"]["online"]["card_id"], "card-online")
        self.assertEqual(best3["category_assignments"]["upi"]["card_id"], "card-upi")
        self.assertEqual(best3["category_assignments"]["travel"]["card_id"], "card-travel")
        self.assertEqual(best3["combined_annual_fee_inr"], 5000.0)
        self.assertEqual(best3["net_annual_value_inr"], 44800.0)
        self.assertEqual(best3["extra_value_vs_best_single_inr"], 6600.0)
        self.assertGreater(best3["net_annual_value_inr"], body3["best_2_card_stack"]["net_annual_value_inr"])
        self.assertEqual(body3["stacks"][0]["stack_size"], 3)
        online_entry = next(c for c in best3["cards"] if c["card_id"] == "card-online")
        self.assertTrue(online_entry["fee_waived"])
        self.assertEqual(online_entry["effective_annual_fee"], 0.0)

        # Verify per-card fee waiver is checked on ASSIGNED spend (not total wallet spend):
        # Drop online spend to ₹5,000/mo (₹60,000/yr < ₹1,00,000 waiver) while total spend stays ₹7.2L/yr.
        # Online card's fee is NOT waived (₹1,000 > ₹600 extra reward), so 2-card stack beats 3-card stack!
        qs_low_online = "online=5000&travel=30000&upi=15000&forex=10000&monthly_income=150000&employment_type=salaried&age=30&max_cards=3"
        status, _, body_low = handle_request(app, "GET", "/api/v1/stacks", qs_low_online)
        self.assertEqual(status, 200)
        self.assertEqual(body_low["stacks"][0]["stack_size"], 2)
        self.assertEqual(set(body_low["stacks"][0]["card_ids"]), {"card-travel", "card-upi"})
        # Check the 3-card stack containing card-online shows fee NOT waived
        online_3 = next(
            s for s in body_low["stacks_by_size"]["3"] if "card-online" in s["card_ids"] and "card-travel" in s["card_ids"]
        )
        online_card_info = next(c for c in online_3["cards"] if c["card_id"] == "card-online")
        self.assertFalse(online_card_info["fee_waived"])
        self.assertEqual(online_card_info["effective_annual_fee"], 1000.0)
        self.assertEqual(online_card_info["assigned_annual_spend_inr"], 60000.0)

        # Fuel + Zero-Forex routing: card-fuel-forex wins fuel (5% + 1% waiver = ₹3,600) and saves 3.5% forex markup!
        # User with ₹50k salary (Atlas Travel is ineligible): online=10k, fuel=5k (₹60k/yr >= ₹50k waiver -> ₹0 fee), forex=10k
        qs_fuel_fx = "online=10000&fuel=5000&forex=10000&monthly_income=50000&employment_type=salaried&age=28&max_cards=2"
        status, _, body_fx = handle_request(app, "GET", "/api/v1/stacks", qs_fuel_fx)
        self.assertEqual(status, 200)
        best_fx2 = body_fx["best_2_card_stack"]
        self.assertEqual(set(best_fx2["card_ids"]), {"card-online", "card-fuel-forex"})
        self.assertEqual(best_fx2["category_assignments"]["online"]["card_id"], "card-online")
        self.assertEqual(best_fx2["category_assignments"]["fuel"]["card_id"], "card-fuel-forex")
        self.assertEqual(best_fx2["category_assignments"]["forex"]["card_id"], "card-fuel-forex")
        self.assertEqual(best_fx2["fuel_waiver_inr"], 600.0)
        self.assertEqual(best_fx2["forex_cost_inr"], 0.0)
        self.assertEqual(best_fx2["combined_annual_fee_inr"], 0.0)  # Both fees waived on assigned spend!
        self.assertEqual(best_fx2["net_annual_value_inr"], 9600.0)  # 6000 online + 3000 fuel + 600 waiver
        self.assertGreater(best_fx2["extra_value_vs_best_single_inr"], 0.0)

        # Invalid max_cards returns 400
        status, _, _ = handle_request(app, "GET", "/api/v1/stacks", qs_base + "&max_cards=4")
        self.assertEqual(status, 400)
        status, _, _ = handle_request(app, "GET", "/api/v1/stacks", qs_base + "&max_cards=1")
        self.assertEqual(status, 400)

    def test_database_backed_catalog_api_with_sqlite_store(self):
        db_path = self.tmp_path / "live_catalog.sqlite"
        store = Store(str(db_path))
        try:
            source_1 = {
                "issuer": "HDFC Bank",
                "card_name": "Regalia Gold",
                "source_url": "https://www.hdfcbank.com/regalia-gold",
            }
            payload_1 = {
                "card_category": ["travel"],
                "card_network": ["Visa"],
                "upi_enabled": False,
                "annual_fee": 2500.0,
                "forex_markup_pct": 3.5,
                "domestic_lounge_visits": 12,
                "evidence": {
                    "annual_fee": ["Annual Fee: Rs. 2,500"],
                    "forex_markup_pct": ["Forex Markup: 3.5%"],
                    "domestic_lounge_visits": ["12 complimentary domestic lounge visits"],
                },
            }
            self.assertEqual(
                store.observe(source_1, payload_1, [], "h1", "html", "2026-01-01T00:00:00+00:00"),
                "inserted",
            )

            # Update lounge visits (devaluation)
            payload_1_v2 = json.loads(json.dumps(payload_1))
            payload_1_v2["domestic_lounge_visits"] = 8
            payload_1_v2["evidence"]["domestic_lounge_visits"] = ["8 complimentary domestic lounge visits"]
            self.assertEqual(
                store.observe(source_1, payload_1_v2, [], "h2", "html", "2026-02-01T00:00:00+00:00"),
                "updated",
            )

            # Flagged critical fee hike -> appears in DB changelog
            payload_1_v3 = json.loads(json.dumps(payload_1_v2))
            payload_1_v3["annual_fee"] = 3500.0
            payload_1_v3["evidence"]["annual_fee"] = ["Annual Fee revised to Rs. 3,500"]
            self.assertEqual(
                store.observe(source_1, payload_1_v3, [], "h3", "html", "2026-03-01T00:00:00+00:00"),
                "flagged",
            )

            # Second card in DB
            source_2 = {
                "issuer": "Axis Bank",
                "card_name": "Ace Cashback",
                "source_url": "https://www.axisbank.com/ace",
            }
            payload_2 = {
                "card_category": ["cashback"],
                "card_network": ["Visa"],
                "upi_enabled": False,
                "annual_fee": 499.0,
                "evidence": {"annual_fee": ["Annual Fee: Rs. 499"]},
            }
            self.assertEqual(
                store.observe(source_2, payload_2, [], "h4", "html", "2026-03-05T00:00:00+00:00"),
                "inserted",
            )

            # 1) Direct Store-backed CatalogAPI with TTL caching
            app = create_app(store=store, cache_seconds=300)
            status, _, health = handle_request(app, "GET", "/api/v1/health")
            self.assertEqual(status, 200)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["backend"], "database")
            self.assertIsInstance(health["cached_at"], str)
            self.assertTrue(health["cached_at"])
            self.assertEqual(health["cache_seconds"], 300.0)
            self.assertEqual(health["cards_count"], 2)
            self.assertEqual(health["changelog_events"], 2)

            status, _, cards_resp = handle_request(app, "GET", "/api/v1/cards")
            self.assertEqual(status, 200)
            self.assertEqual(cards_resp["total"], 2)
            card_names = {c["card_name"] for c in cards_resp["items"]}
            self.assertEqual(card_names, {"Regalia Gold", "Ace Cashback"})

            status, _, filtered = handle_request(app, "GET", "/api/v1/cards", "issuer=hdfc")
            self.assertEqual(status, 200)
            self.assertEqual(filtered["total"], 1)
            self.assertEqual(filtered["items"][0]["card_name"], "Regalia Gold")

            status, _, changelog = handle_request(app, "GET", "/api/v1/changelog", "impact=devaluation")
            self.assertEqual(status, 200)
            self.assertEqual(changelog["total_cards"], 2)
            self.assertEqual(len(changelog["events"]), 2)
            fields = {e["field"] for e in changelog["events"]}
            self.assertEqual(fields, {"domestic_lounge_visits", "annual_fee"})

            # Insert a 3rd card into the live store: cached API should still serve 2 until refreshed
            source_3 = {
                "issuer": "SBI Card",
                "card_name": "Cashback SBI Card",
                "source_url": "https://www.sbicard.com/cashback",
            }
            payload_3 = {
                "card_category": ["cashback"],
                "annual_fee": 999.0,
                "evidence": {"annual_fee": ["Annual Fee: Rs. 999"]},
            }
            self.assertEqual(
                store.observe(source_3, payload_3, [], "h5", "html", "2026-03-10T00:00:00+00:00"),
                "inserted",
            )
            status, _, cached_health = handle_request(app, "GET", "/api/v1/health")
            self.assertEqual(cached_health["cards_count"], 2)
            self.assertEqual(cached_health["cached_at"], health["cached_at"])

            # Force refresh picks up the 3rd card immediately
            app.refresh()
            status, _, refreshed_health = handle_request(app, "GET", "/api/v1/health")
            self.assertEqual(refreshed_health["cards_count"], 3)

            # 2) sqlite_path mode with cache_seconds=0 refreshes live on every request
            app_sqlite = create_app(sqlite_path=db_path, cache_seconds=0)
            status, _, health_sq = handle_request(app_sqlite, "GET", "/api/v1/health")
            self.assertEqual(status, 200)
            self.assertEqual(health_sq["backend"], "database")
            self.assertEqual(health_sq["cards_count"], 3)

            # 3) Env-var driven database mode (MFAPIS_API_USE_DB=1 + DATABASE_URL + MFAPIS_API_CACHE_SECONDS)
            sqlite_url = f"sqlite:///{db_path}"
            with mock.patch.dict(
                os.environ,
                {
                    "MFAPIS_API_USE_DB": "1",
                    "DATABASE_URL": sqlite_url,
                    "MFAPIS_API_CACHE_SECONDS": "45",
                },
                clear=False,
            ):
                app_env = create_app()
                status, _, health_env = handle_request(app_env, "GET", "/api/v1/health")
                self.assertEqual(status, 200)
                self.assertEqual(health_env["backend"], "database")
                self.assertEqual(health_env["cache_seconds"], 45.0)
                self.assertEqual(health_env["cards_count"], 3)
                self.assertEqual(health_env["changelog_events"], 2)
        finally:
            store.db.close()

    def test_real_catalog_smoke(self):
        real_cards = Path(__file__).resolve().parents[1] / "data" / "cards.json"
        if not real_cards.exists():
            self.skipTest("data/cards.json not present")
        app = create_app(cards_path=real_cards, changelog_path=self.tmp_path / "missing_changelog.json")
        status, _, health = handle_request(app, "GET", "/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["backend"], "json")
        self.assertGreater(health["cards_count"], 0)

        status, _, rec = handle_request(
            app,
            "GET",
            "/api/v1/recommend",
            "online=15000&upi=5000&dining=5000&travel=10000&fuel=3000&utilities=4000&forex=2000&top=5",
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(rec["recommendations"]), 5)

        status, _, stacks = handle_request(
            app,
            "GET",
            "/api/v1/stacks",
            "online=15000&upi=5000&dining=5000&travel=10000&fuel=3000&utilities=4000&forex=2000&max_cards=3&top=3",
        )
        self.assertEqual(status, 200)
        self.assertIsNotNone(stacks["best_single_card"])
        self.assertIsNotNone(stacks["best_2_card_stack"])
        self.assertIsNotNone(stacks["best_3_card_stack"])
        self.assertGreaterEqual(stacks["best_2_card_stack"]["extra_value_vs_best_single_inr"], 0.0)
        self.assertGreaterEqual(stacks["best_3_card_stack"]["extra_value_vs_best_single_inr"], 0.0)


if __name__ == "__main__":
    unittest.main()
