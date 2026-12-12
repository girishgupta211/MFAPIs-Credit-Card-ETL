import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from api.server import create_app, handle_request, make_server
from pipeline.assistant import answer_card_query, parse_nl_query
from pipeline.catalog import Store


def _assistant_sample_cards():
    return [
        {
            "card_id": "card-ltf-rupay-swiggy",
            "issuer": "Axis Bank",
            "card_name": "Fibe Axis Bank RuPay Credit Card",
            "official_url": "https://www.axisbank.com/fibe",
            "completeness": 1.0,
            "card_category": ["dining", "cashback"],
            "card_network": ["RuPay"],
            "upi_enabled": True,
            "joining_fee": 0.0,
            "annual_fee": 0.0,
            "annual_fee_waiver_spend": None,
            "forex_markup_pct": 3.5,
            "fuel_surcharge_waiver_pct": 1.0,
            "domestic_lounge_visits": 4,
            "international_lounge_visits": 0,
            "lounge_spend_requirement": None,
            "reward_point_value_inr": 1.0,
            "rewards": [
                {
                    "reward_type": "cashback",
                    "reward_rate": 3.0,
                    "reward_unit": "percent",
                    "spend_category": "UPI & Dining",
                    "monthly_cap": 1000.0,
                    "evidence": "3% cashback on UPI scan & pay and Swiggy dining",
                }
            ],
            "merchant_offers": [
                {"description": "10% instant discount on Swiggy food orders"}
            ],
            "benefits": [{"benefit_description": "4 complimentary domestic airport lounge visits per year"}],
        },
        {
            "card_id": "card-zero-forex-travel",
            "issuer": "IDFC FIRST Bank",
            "card_name": "Mayura Zero Forex Travel Card",
            "official_url": "https://www.idfcfirstbank.com/mayura",
            "completeness": 1.0,
            "card_category": ["travel"],
            "card_network": ["Mastercard"],
            "upi_enabled": False,
            "joining_fee": 5999.0,
            "annual_fee": 5999.0,
            "annual_fee_waiver_spend": None,
            "forex_markup_pct": 0.0,
            "domestic_lounge_visits": 16,
            "international_lounge_visits": 16,
            "lounge_spend_requirement": None,
            "reward_point_value_inr": 0.5,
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
                    "reward_rate": 10.0,
                    "reward_unit": "points per INR 100",
                    "spend_category": "Travel",
                    "monthly_cap": None,
                    "evidence": "10 points per INR 100 on travel, flights and hotels",
                }
            ],
            "benefits": [
                {"benefit_description": "16 domestic and 16 international lounge visits per year; transfer points to Marriott Bonvoy at 2:1 ratio"}
            ],
        },
        {
            "card_id": "card-lounge-trigger",
            "issuer": "HDFC Bank",
            "card_name": "Trigger Lounge Travel Card",
            "official_url": "https://www.hdfcbank.com/trigger",
            "completeness": 1.0,
            "card_category": ["travel"],
            "card_network": ["Visa"],
            "upi_enabled": False,
            "joining_fee": 2500.0,
            "annual_fee": 2500.0,
            "forex_markup_pct": 0.0,
            "domestic_lounge_visits": 20,
            "international_lounge_visits": 8,
            "lounge_spend_requirement": "Spend ₹50,000 per quarter to unlock domestic lounge visits",
            "eligibility_rules": [
                {
                    "employment_type": "salaried",
                    "minimum_monthly_salary": 500000.0,
                }
            ],
            "benefits": [{"benefit_description": "20 domestic lounge visits subject to quarterly spend criteria"}],
        },
        {
            "card_id": "card-fuel-499",
            "issuer": "SBI Card",
            "card_name": "BPCL SBI Credit Card",
            "official_url": "https://www.sbicard.com/bpcl",
            "completeness": 1.0,
            "card_category": ["fuel"],
            "card_network": ["RuPay", "Visa"],
            "upi_enabled": True,
            "joining_fee": 499.0,
            "annual_fee": 499.0,
            "annual_fee_waiver_spend": 50000.0,
            "forex_markup_pct": 3.5,
            "fuel_surcharge_waiver_pct": 1.0,
            "fuel_surcharge_waiver_cap": 100.0,
            "domestic_lounge_visits": None,
            "rewards": [
                {
                    "reward_type": "cashback",
                    "reward_rate": 4.25,
                    "reward_unit": "percent",
                    "spend_category": "Fuel",
                    "monthly_cap": 500.0,
                    "evidence": "4.25% value back on BPCL petrol and diesel fuel spends",
                }
            ],
        },
        {
            "card_id": "card-regalia-gold",
            "issuer": "HDFC Bank",
            "card_name": "Regalia Gold Credit Card",
            "official_url": "https://www.hdfcbank.com/regalia-gold",
            "completeness": 1.0,
            "card_category": ["travel", "shopping"],
            "card_network": ["Visa"],
            "upi_enabled": False,
            "joining_fee": 2500.0,
            "annual_fee": 2500.0,
            "annual_fee_waiver_spend": 400000.0,
            "forex_markup_pct": 2.0,
            "domestic_lounge_visits": 12,
            "international_lounge_visits": 6,
            "reward_point_value_inr": 0.5,
            "rewards": [
                {
                    "reward_type": "points",
                    "reward_rate": 4.0,
                    "reward_unit": "points per INR 150",
                    "spend_category": "All Spends",
                    "evidence": "4 Reward Points per INR 150 on retail spends",
                }
            ],
            "benefits": [
                {"benefit_description": "Convert reward points to Singapore Airlines KrisFlyer and Air India Maharaja Club"}
            ],
        },
        {
            "card_id": "card-sbi-cashback",
            "issuer": "SBI Card",
            "card_name": "Cashback SBI Card",
            "official_url": "https://www.sbicard.com/cashback",
            "completeness": 1.0,
            "card_category": ["cashback", "shopping"],
            "card_network": ["Visa"],
            "upi_enabled": False,
            "joining_fee": 999.0,
            "annual_fee": 999.0,
            "annual_fee_waiver_spend": 200000.0,
            "forex_markup_pct": None,
            "domestic_lounge_visits": None,
            "rewards": [
                {
                    "reward_type": "cashback",
                    "reward_rate": 5.0,
                    "reward_unit": "percent",
                    "spend_category": "Online",
                    "monthly_cap": 5000.0,
                    "evidence": "5% cashback on online Amazon and Flipkart spends",
                }
            ],
        },
        {
            "card_id": "card-unknown-fields",
            "issuer": "Mystery Bank",
            "card_name": "Undisclosed Mystery Card",
            "official_url": "https://example.com/mystery",
            "completeness": 0.25,
            "card_category": ["fuel", "travel"],
            "card_network": ["RuPay"],
            "upi_enabled": True,
            "joining_fee": None,
            "annual_fee": None,
            "forex_markup_pct": None,
            "domestic_lounge_visits": None,
            "rewards": [],
            "benefits": [],
        },
    ]


class AssistantTests(unittest.TestCase):
    def test_parse_nl_query_all_core_patterns(self):
        p1 = parse_nl_query("Best lifetime free RuPay card for 25k/mo UPI and Swiggy with lounge access")
        self.assertIn("lifetime_free", p1["goals"])
        self.assertIn("rupay_upi", p1["goals"])
        self.assertIn("travel_lounge", p1["goals"])
        self.assertIn("dining", p1["goals"])
        self.assertEqual(p1["max_fee"], 0.0)
        self.assertEqual(p1["monthly_spends"]["upi"], 25000.0)
        self.assertEqual(p1["merchants"], ["Swiggy"])
        self.assertIsNone(p1["monthly_income"])
        self.assertFalse(p1["compare_mode"])

        p2 = parse_nl_query("Zero forex travel card for 1.5L monthly salary")
        self.assertIn("zero_forex", p2["goals"])
        self.assertIn("travel_lounge", p2["goals"])
        self.assertEqual(p2["monthly_income"], 150000.0)
        self.assertEqual(p2["employment_type"], "salaried")
        self.assertEqual(p2["monthly_spends"], {})

        p3 = parse_nl_query("Best fuel card under 500 annual fee")
        self.assertEqual(p3["goals"], ["fuel"])
        self.assertEqual(p3["max_fee"], 500.0)
        self.assertIsNone(p3["monthly_income"])
        self.assertEqual(p3["monthly_spends"], {})

        p4 = parse_nl_query("Compare Regalia Gold vs SBI Cashback")
        self.assertTrue(p4["compare_mode"])
        self.assertEqual(p4["compare_targets"], ["Regalia Gold", "SBI Cashback"])

        # Annual LPA & self-employed + no lounge spend trigger + multi-spend + merchants + issuers
        p5 = parse_nl_query(
            "HDFC business card for self-employed earning 18 LPA with 1L/mo travel, 50,000 online "
            "Amazon Flipkart Zomato IndiGo Marriott Air India BookMyShow PVR EazyDiner Airtel Tata Neu "
            "and lounge access with no spend trigger"
        )
        self.assertEqual(p5["monthly_income"], 150000.0)
        self.assertEqual(p5["employment_type"], "self-employed")
        self.assertIn("business", p5["goals"])
        self.assertIn("travel_lounge", p5["goals"])
        self.assertTrue(p5["no_lounge_spend_trigger"])
        self.assertEqual(p5["monthly_spends"]["travel"], 100000.0)
        self.assertEqual(p5["monthly_spends"]["online"], 50000.0)
        self.assertEqual(p5["issuers"], ["HDFC Bank"])
        for expected_merchant in (
            "Zomato",
            "Amazon",
            "Flipkart",
            "IndiGo",
            "Marriott",
            "Air India",
            "BookMyShow",
            "PVR",
            "EazyDiner",
            "Airtel",
            "Tata Neu",
        ):
            self.assertIn(expected_merchant, p5["merchants"])

        p6 = parse_nl_query("Best card for 24 lakh annual income")
        self.assertEqual(p6["monthly_income"], 200000.0)

    def test_answer_card_query_zero_hallucination_and_ranking(self):
        cards = _assistant_sample_cards()

        # 1) Lifetime free RuPay UPI + Swiggy + lounge -> Fibe wins; unknown annual_fee NEVER treated as 0!
        res1 = answer_card_query(
            "Best lifetime free RuPay card for 25k/mo UPI and Swiggy with lounge access",
            cards,
            top=5,
        )
        for key in ("query", "parsed_intent", "summary", "recommendations", "disclaimer"):
            self.assertIn(key, res1)
        rec_ids = [r["card_id"] for r in res1["recommendations"]]
        self.assertEqual(rec_ids, ["card-ltf-rupay-swiggy"])
        self.assertNotIn("card-unknown-fields", rec_ids)
        top_rec = res1["recommendations"][0]
        for field in (
            "card_id",
            "issuer",
            "card_name",
            "match_reasons",
            "score",
            "joining_fee",
            "annual_fee",
            "forex_markup_pct",
            "domestic_lounge_visits",
            "upi_enabled",
            "official_url",
        ):
            self.assertIn(field, top_rec)
        self.assertEqual(top_rec["annual_fee"], 0.0)
        self.assertTrue(any("Swiggy" in r for r in top_rec["match_reasons"]))
        self.assertTrue(any("4 domestic lounge" in r for r in top_rec["match_reasons"]))

        # 2) Zero forex travel card for 1.5L monthly salary -> Mayura wins;
        # Trigger Lounge (min salary 5L) filtered out by eligibility; Mystery Card (forex=None) filtered out!
        res2 = answer_card_query("Zero forex travel card for 1.5L monthly salary", cards, top=5)
        rec_ids2 = [r["card_id"] for r in res2["recommendations"]]
        self.assertEqual(rec_ids2, ["card-zero-forex-travel"])
        self.assertEqual(res2["recommendations"][0]["forex_markup_pct"], 0.0)
        self.assertTrue(any("0% forex" in r for r in res2["recommendations"][0]["match_reasons"]))

        # 3) No lounge spend trigger excludes card-lounge-trigger even for high income (10L/mo)
        res_nolt = answer_card_query(
            "Best travel card with lounge access without quarterly spend trigger for 10L monthly salary",
            cards,
            top=5,
        )
        nolt_ids = [r["card_id"] for r in res_nolt["recommendations"]]
        self.assertIn("card-zero-forex-travel", nolt_ids)
        self.assertNotIn("card-lounge-trigger", nolt_ids)

        # 4) Fuel card under 500 annual fee -> BPCL SBI wins; Mystery Card (annual_fee=None) excluded!
        res3 = answer_card_query("Best fuel card under 500 annual fee", cards, top=5)
        rec_ids3 = [r["card_id"] for r in res3["recommendations"]]
        self.assertIn("card-fuel-499", rec_ids3)
        self.assertEqual(rec_ids3[0], "card-fuel-499")
        self.assertNotIn("card-unknown-fields", rec_ids3)
        # Unknown lounge visits stays None (never converted to 0)
        self.assertIsNone(res3["recommendations"][0]["domestic_lounge_visits"])

        # 5) Compare mode matches BOTH Regalia Gold (HDFC) and Cashback SBI Card (SBI)
        res4 = answer_card_query("Compare Regalia Gold vs SBI Cashback", cards, top=5)
        self.assertTrue(res4["parsed_intent"]["compare_mode"])
        cmp_ids = [r["card_id"] for r in res4["recommendations"]]
        self.assertEqual(cmp_ids, ["card-regalia-gold", "card-sbi-cashback"])
        self.assertIn("Regalia Gold Credit Card", res4["summary"])
        self.assertIn("Cashback SBI Card", res4["summary"])
        # Cashback SBI's unknown forex & lounge remain None
        sbi_rec = res4["recommendations"][1]
        self.assertIsNone(sbi_rec["forex_markup_pct"])
        self.assertIsNone(sbi_rec["domestic_lounge_visits"])


class AssistantTransfersAndReviewAPITests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.cards_path = self.tmp_path / "cards.json"
        self.changelog_path = self.tmp_path / "changelog.json"
        self.cards_path.write_text(json.dumps(_assistant_sample_cards()), encoding="utf-8")
        self.changelog_path.write_text(
            json.dumps({"generated_at": "2026-12-12T00:00:00+00:00", "total_cards": 7, "events": []}),
            encoding="utf-8",
        )
        self.json_app = create_app(cards_path=self.cards_path, changelog_path=self.changelog_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_ask_endpoint_and_validation(self):
        status, headers, body = handle_request(
            self.json_app,
            "GET",
            "/api/v1/ask",
            "q=Best+fuel+card+under+500+annual+fee&top=3",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")
        self.assertIn("POST", headers["Access-Control-Allow-Methods"])
        self.assertIn("Authorization", headers["Access-Control-Allow-Headers"])
        self.assertEqual(body["recommendations"][0]["card_id"], "card-fuel-499")
        self.assertLessEqual(len(body["recommendations"]), 3)

        status, _, err = handle_request(self.json_app, "GET", "/api/v1/ask")
        self.assertEqual(status, 400)
        self.assertIn("error", err)

    def test_transfers_endpoint_dynamic_and_static_file(self):
        # 1) Dynamic fallback computed directly from loaded cards when no transfers.json exists
        status, _, body = handle_request(self.json_app, "GET", "/api/v1/transfers")
        self.assertEqual(status, 200)
        partner_list = body.get("partner_summary") or body.get("partners") or []
        self.assertGreaterEqual(len(partner_list), 2)
        partners_by_name = {
            (p.get("partner_name") or p.get("partner")): p for p in partner_list
        }
        self.assertIn("Marriott Bonvoy", partners_by_name)
        self.assertTrue(
            any("KrisFlyer" in name for name in partners_by_name),
            f"Expected KrisFlyer in {list(partners_by_name)}",
        )
        # Explicit 2:1 ratio extracted for Marriott; undisclosed KrisFlyer ratio stays None!
        marriott_card = partners_by_name["Marriott Bonvoy"]["cards"][0]
        self.assertEqual(marriott_card["ratio"], "2:1")
        self.assertTrue(marriott_card["evidence"])
        kf_key = next(name for name in partners_by_name if "KrisFlyer" in name)
        kf_card = partners_by_name[kf_key]["cards"][0]
        self.assertIsNone(kf_card["ratio"])

        # 2) Static transfers.json file is served directly when present
        transfers_file = self.tmp_path / "transfers.json"
        static_doc = {
            "generated_at": "2026-12-12T00:00:00+00:00",
            "source": "static_file",
            "partner_summary": [{"partner_name": "Accor Live Limitless (ALL)", "card_count": 1}],
        }
        transfers_file.write_text(json.dumps(static_doc), encoding="utf-8")
        app_with_file = create_app(
            cards_path=self.cards_path,
            changelog_path=self.changelog_path,
            transfers_path=transfers_file,
        )
        status, _, served = handle_request(app_with_file, "GET", "/api/v1/transfers")
        self.assertEqual(status, 200)
        self.assertEqual(served, static_doc)

    def test_admin_review_ui_and_json_mode_queue(self):
        status, headers, html = handle_request(self.json_app, "GET", "/admin/review")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("MFAPIs Admin Review Workbench", html)
        self.assertIn("/api/v1/admin/review-queue", html)
        self.assertIn("/api/v1/admin/review", html)
        self.assertIn("sessionStorage", html)
        self.assertNotIn("localStorage", html)

        status, _, queue = handle_request(self.json_app, "GET", "/api/v1/admin/review-queue")
        self.assertEqual(status, 200)
        self.assertEqual(queue["backend"], "json")
        self.assertEqual(queue["items"], [])
        self.assertIn("MFAPIS_API_USE_DB=1", queue["note"])

        status, _, err = handle_request(
            self.json_app,
            "POST",
            "/api/v1/admin/review",
            body={"observation_id": "obs-1", "decision": "approve"},
        )
        self.assertEqual(status, 400)
        self.assertIn("error", err)

    def test_admin_review_queue_auth_approve_override_reject_and_cache_refresh(self):
        db_path = self.tmp_path / "review_catalog.sqlite"
        store = Store(str(db_path))
        try:
            # Card 1: inserted cleanly, then flagged with a critical change + conflicting annual_fee
            src1 = {
                "issuer": "HDFC Bank",
                "card_name": "Regalia Gold",
                "source_url": "https://www.hdfcbank.com/regalia-gold",
            }
            base1 = {
                "joining_fee": 2500.0,
                "annual_fee": 2500.0,
                "forex_markup_pct": 2.0,
                "evidence": {
                    "joining_fee": ["Joining Fee: Rs. 2,500"],
                    "annual_fee": ["Annual Fee: Rs. 2,500"],
                },
            }
            self.assertEqual(
                store.observe(src1, base1, [], "h1", "html", "2026-01-01T00:00:00+00:00", archive_path="raw/h1.html"),
                "inserted",
            )
            cand1 = {
                "joining_fee": 2500.0,
                "annual_fee": 3500.0,
                "forex_markup_pct": 2.0,
                "evidence": {
                    "joining_fee": ["Joining Fee: Rs. 2,500"],
                    "annual_fee": ["Annual Fee: Rs. 3,500 (HTML) vs Rs. 3,000 (PDF)"],
                },
            }
            self.assertEqual(
                store.observe(
                    src1,
                    cand1,
                    ["conflicting annual_fee"],
                    "h2",
                    "html",
                    "2026-02-01T00:00:00+00:00",
                    archive_path="raw/h2.html",
                ),
                "flagged",
            )

            # Card 2: inserted cleanly, then flagged later (should appear FIRST in DESC last_seen_at order!)
            src2 = {
                "issuer": "Axis Bank",
                "card_name": "Atlas Credit Card",
                "source_url": "https://www.axisbank.com/atlas",
            }
            base2 = {
                "joining_fee": 5000.0,
                "annual_fee": 5000.0,
                "evidence": {"annual_fee": ["Annual Fee: Rs. 5,000"]},
            }
            self.assertEqual(
                store.observe(src2, base2, [], "h3", "html", "2026-01-10T00:00:00+00:00"),
                "inserted",
            )
            cand2 = {
                "joining_fee": 5000.0,
                "annual_fee": 7500.0,
                "evidence": {"annual_fee": ["Annual Fee: Rs. 7,500"]},
            }
            self.assertEqual(
                store.observe(
                    src2,
                    cand2,
                    [],
                    "h4",
                    "html",
                    "2026-03-01T00:00:00+00:00",
                    archive_path="raw/h4.html",
                ),
                "flagged",
            )

            # Create DB-backed app with long cache TTL (300s) and explicit Bearer admin_token
            app = create_app(store=store, cache_seconds=300, admin_token="super-secret-token")

            # 1) Auth 401 checks (missing header, wrong token, bad scheme)
            status, headers, _ = handle_request(app, "GET", "/api/v1/admin/review-queue")
            self.assertEqual(status, 401)
            self.assertEqual(headers.get("WWW-Authenticate"), "Bearer")

            status, _, _ = handle_request(
                app,
                "GET",
                "/api/v1/admin/review-queue",
                headers={"Authorization": "Bearer wrong-token"},
            )
            self.assertEqual(status, 401)

            status, _, _ = handle_request(
                app,
                "POST",
                "/api/v1/admin/review",
                headers={"Authorization": "Basic abc"},
                body={"observation_id": "x", "decision": "reject"},
            )
            self.assertEqual(status, 401)

            # 2) Valid Bearer token returns both pending flagged observations sorted by last_seen_at DESC
            auth = {"Authorization": "Bearer super-secret-token"}
            status, _, queue = handle_request(app, "GET", "/api/v1/admin/review-queue", headers=auth)
            self.assertEqual(status, 200)
            self.assertEqual(queue["backend"], "database")
            self.assertEqual(queue["count"], 2)
            self.assertEqual([item["card_name"] for item in queue["items"]], ["Atlas Credit Card", "Regalia Gold"])

            atlas_item, regalia_item = queue["items"]
            self.assertEqual(regalia_item["archive_path"], "raw/h2.html")
            self.assertEqual(regalia_item["first_seen_at"], "2026-02-01T00:00:00+00:00")
            self.assertEqual(regalia_item["last_seen_at"], "2026-02-01T00:00:00+00:00")
            self.assertIn("conflicting annual_fee", regalia_item["issues"])
            self.assertEqual(regalia_item["current_payload"]["annual_fee"], 2500.0)
            self.assertEqual(regalia_item["candidate_payload"]["annual_fee"], 3500.0)
            self.assertTrue(any(d["field"] == "annual_fee" for d in regalia_item["diff"]))

            # 3) Approving conflicting observation WITHOUT override returns 400
            status, _, err = handle_request(
                app,
                "POST",
                "/api/v1/admin/review",
                headers=auth,
                body={
                    "observation_id": regalia_item["observation_id"],
                    "decision": "approve",
                    "overrides": None,
                    "reviewer": "alice@mfapis",
                },
            )
            self.assertEqual(status, 400)
            self.assertIn("conflicting annual_fee", err["error"])

            # 4) Approving WITH override succeeds, updates DB, and refreshes cached API snapshot immediately!
            status, _, approved = handle_request(
                app,
                "POST",
                "/api/v1/admin/review",
                headers=auth,
                body=json.dumps(
                    {
                        "observation_id": regalia_item["observation_id"],
                        "decision": "approve",
                        "overrides": {"annual_fee": 3000, "joining_fee": "2500"},
                        "reviewer": "alice@mfapis",
                    }
                ).encode("utf-8"),
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                approved,
                {
                    "status": "ok",
                    "observation_id": regalia_item["observation_id"],
                    "decision": "approve",
                },
            )

            # Verify live API cache immediately serves the overridden ₹3,000 fee (despite cache_seconds=300!)
            status, _, card_detail = handle_request(app, "GET", f"/api/v1/cards/{regalia_item['card_id']}")
            self.assertEqual(status, 200)
            self.assertEqual(card_detail["annual_fee"], 3000.0)
            self.assertEqual(card_detail["joining_fee"], 2500.0)
            self.assertFalse(card_detail["pending_review"])
            self.assertIn("reviewer override: annual_fee=3000.0", card_detail["evidence"]["annual_fee"])

            # Verify reviewer recorded in mf_history
            rev_row = store.sql(
                "SELECT verification_status, reviewed_by FROM mf_history WHERE observation_id=?",
                (regalia_item["observation_id"],),
            ).fetchone()
            self.assertEqual(rev_row, ("approved", "alice@mfapis"))

            # 5) Rejecting the second observation clears pending_review and preserves original ₹5,000 fee
            status, _, rejected = handle_request(
                app,
                "POST",
                "/api/v1/admin/review",
                headers=auth,
                body={
                    "observation_id": atlas_item["observation_id"],
                    "decision": "reject",
                    "overrides": {},
                    "reviewer": "bob@mfapis",
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(rejected["decision"], "reject")

            status, _, atlas_detail = handle_request(app, "GET", f"/api/v1/cards/{atlas_item['card_id']}")
            self.assertEqual(status, 200)
            self.assertEqual(atlas_detail["annual_fee"], 5000.0)
            self.assertFalse(atlas_detail["pending_review"])

            # 6) Queue is now empty; re-reviewing returns 404
            status, _, empty_q = handle_request(app, "GET", "/api/v1/admin/review-queue", headers=auth)
            self.assertEqual(status, 200)
            self.assertEqual(empty_q["items"], [])

            status, _, not_found = handle_request(
                app,
                "POST",
                "/api/v1/admin/review",
                headers=auth,
                body={"observation_id": atlas_item["observation_id"], "decision": "approve"},
            )
            self.assertEqual(status, 404)
            self.assertIn("error", not_found)

            # 7) Env-var MFAPIS_ADMIN_TOKEN works automatically
            with mock.patch.dict(os.environ, {"MFAPIS_ADMIN_TOKEN": "env-tok-99"}, clear=False):
                env_app = create_app(store=store)
                st_unauth, _, _ = handle_request(env_app, "GET", "/api/v1/admin/review-queue")
                self.assertEqual(st_unauth, 401)
                st_ok, _, _ = handle_request(
                    env_app,
                    "GET",
                    "/api/v1/admin/review-queue",
                    headers={"authorization": "Bearer env-tok-99"},
                )
                self.assertEqual(st_ok, 200)
        finally:
            store.db.close()

    def test_live_http_server_post_review_and_html_ui(self):
        db_path = self.tmp_path / "http_catalog.sqlite"
        store = Store(str(db_path))
        try:
            src = {
                "issuer": "SBI Card",
                "card_name": "Cashback SBI Card",
                "source_url": "https://www.sbicard.com/cashback",
            }
            store.observe(src, {"annual_fee": 999.0, "evidence": {"annual_fee": ["Rs. 999"]}}, [], "a1", "html", "2026-01-01T00:00:00+00:00")
            store.observe(src, {"annual_fee": 1499.0, "evidence": {"annual_fee": ["Rs. 1499"]}}, [], "a2", "html", "2026-02-01T00:00:00+00:00")
            obs_id = store.sql(
                "SELECT observation_id FROM mf_history WHERE verification_status='flagged'"
            ).fetchone()[0]
        finally:
            store.db.close()

        server = make_server(
            host="127.0.0.1",
            port=0,
            sqlite_path=db_path,
            cache_seconds=300,
            admin_token="http-secret",
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"

            # 1) HTML workbench served with text/html
            with urlopen(f"{base}/admin/review", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/html", resp.headers.get("Content-Type", ""))
                body_text = resp.read().decode("utf-8")
                self.assertIn("MFAPIs Admin Review Workbench", body_text)

            # 2) Unauthorized queue fetch returns HTTP 401
            with self.assertRaises(HTTPError) as ctx:
                urlopen(f"{base}/api/v1/admin/review-queue", timeout=5)
            try:
                self.assertEqual(ctx.exception.code, 401)
            finally:
                ctx.exception.close()

            # 3) Authorized POST /api/v1/admin/review approves observation over HTTP
            req = Request(
                f"{base}/api/v1/admin/review",
                data=json.dumps(
                    {
                        "observation_id": obs_id,
                        "decision": "approve",
                        "reviewer": "http-reviewer",
                    }
                ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer http-secret",
                },
                method="POST",
            )
            with urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                result = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(result, {"status": "ok", "observation_id": obs_id, "decision": "approve"})

            # 4) Verify refreshed card price via GET /api/v1/cards
            with urlopen(f"{base}/api/v1/cards", timeout=5) as resp:
                cards_doc = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(cards_doc["items"][0]["annual_fee"], 1499.0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_real_catalog_ask_and_transfers_smoke(self):
        real_cards = Path(__file__).resolve().parents[1] / "data" / "cards.json"
        if not real_cards.exists():
            self.skipTest("data/cards.json not present")
        app = create_app(cards_path=real_cards, changelog_path=self.tmp_path / "missing_changelog.json")

        status, _, ask = handle_request(
            app,
            "GET",
            "/api/v1/ask",
            "q=Best+lifetime+free+RuPay+card+for+25k%2Fmo+UPI+and+Swiggy+with+lounge+access&top=5",
        )
        self.assertEqual(status, 200)
        self.assertGreater(len(ask["recommendations"]), 0)
        for rec in ask["recommendations"]:
            self.assertEqual(rec["annual_fee"], 0.0)

        status, _, cmp_res = handle_request(
            app,
            "GET",
            "/api/v1/ask",
            "q=Compare+Regalia+Gold+vs+SBI+Cashback&top=5",
        )
        self.assertEqual(status, 200)
        self.assertTrue(cmp_res["parsed_intent"]["compare_mode"])
        self.assertEqual(len(cmp_res["recommendations"]), 2)

        status, _, transfers = handle_request(app, "GET", "/api/v1/transfers")
        self.assertEqual(status, 200)
        partner_list = transfers.get("partner_summary") or transfers.get("partners") or []
        self.assertGreater(len(partner_list), 0)


if __name__ == "__main__":
    unittest.main()
