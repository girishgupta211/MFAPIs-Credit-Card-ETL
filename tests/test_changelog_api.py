import json
from pathlib import Path
import tempfile
import unittest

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

    def test_real_catalog_smoke(self):
        real_cards = Path(__file__).resolve().parents[1] / "data" / "cards.json"
        if not real_cards.exists():
            self.skipTest("data/cards.json not present")
        app = create_app(cards_path=real_cards, changelog_path=self.tmp_path / "missing_changelog.json")
        status, _, health = handle_request(app, "GET", "/api/v1/health")
        self.assertEqual(status, 200)
        self.assertGreater(health["cards_count"], 0)

        status, _, rec = handle_request(
            app,
            "GET",
            "/api/v1/recommend",
            "online=15000&upi=5000&dining=5000&travel=10000&fuel=3000&utilities=4000&forex=2000&top=5",
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(rec["recommendations"]), 5)


if __name__ == "__main__":
    unittest.main()
