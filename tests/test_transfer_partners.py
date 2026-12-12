"""Unit tests for pipeline.transfer_partners."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from pipeline.transfer_partners import (
    build_transfer_and_lounge_data,
    build_lounge_entry,
    classify_lounge_spend_status,
    detect_lounge_networks,
    detect_transfer_partners,
    extract_transfer_ratio,
    load_cards,
    main,
    write_transfer_data,
)


REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_CARDS_PATH = REPO_ROOT / "data" / "cards.json"

REQUIRED_TOP_LEVEL_KEYS = {
    "generated_at",
    "total_cards",
    "partner_summary",
    "cards_with_transfers",
    "lounge_directory",
}

REQUIRED_LOUNGE_ENTRY_KEYS = {
    "card_id",
    "issuer",
    "card_name",
    "joining_fee",
    "annual_fee",
    "domestic_lounge_visits",
    "international_lounge_visits",
    "lounge_networks",
    "lounge_spend_status",
    "lounge_spend_requirement",
    "evidence",
    "official_url",
}

VALID_LOUNGE_STATUSES = {
    "spend_required",
    "no_spend_trigger_detected",
    "check_terms",
}


class TestRatioExtraction(unittest.TestCase):
    def test_colon_ratios(self) -> None:
        cases = [
            ("Transfer EDGE Miles to Accor Live Limitless in 5:4 ratio", "5:4"),
            ("1:1 transfer to Singapore Airlines KrisFlyer", "1:1"),
            ("Convert points to Marriott Bonvoy at 2 : 1", "2:1"),
            ("Transfer ratio 4:1 for British Airways Avios", "4:1"),
            ("10:1 transfer to Air India Maharaja Club", "10:1"),
            ("Conversion ratio 2.5:1 to Etihad Guest", "2.5:1"),
            ("Transfer at 1:0.50 to Emirates Skywards", "1:0.5"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_transfer_ratio(text), expected)

    def test_equation_and_verb_ratios(self) -> None:
        cases = [
            ("1 point = 1 mile on Singapore Airlines KrisFlyer", "1:1"),
            (
                "Convert your Reward Points to Krisflyer miles with Singapore Airline in the ratio of 2 Reward Points = 1 Krisflyer mile",
                "2:1",
            ),
            ("4 Reward Points = 1 Krisflyer Mile", "4:1"),
            (
                "Convert reward points to miles on Air India and Singapore Airlines (1 reward point = 0.50 air mile)",
                "1:0.5",
            ),
            (
                "Redeem Rewards Point for AirMiles across InterMiles, Singapore Airlines (KrisFlyer Miles), Club Vistara , (1 Reward Point = Upto 1 Airmile).",
                "1:1",
            ),
            ("5 EDGE Miles = 4 Accor Live Limitless Points", "5:4"),
            ("100 Reward Points equals 25 Marriott Bonvoy Points", "100:25"),
            ("Convert 2 points to 1 Avios mile", "2:1"),
            ("Transfer 5 points for 4 miles on Flying Blue", "5:4"),
            ("1,000 Reward Points = 500 KrisFlyer Miles", "1000:500"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_transfer_ratio(text), expected)

    def test_no_fabricated_ratio_for_non_ratio_lines(self) -> None:
        non_ratio_lines = [
            None,
            "",
            "   ",
            "Redeem Reward Points for AirMiles via KrisFlyer by Singapore Airlines.",
            "Earn 4 Marriott Bonvoy Points per Rs. 150 spent on Travel, Dining & Entertainment",
            "Earn up to 2 Skywards Miles per ₹100 spent on most categories",
            "1 Reward Point = ₹0.50 on flight bookings",
            "1.5 reward points = INR 1 in your HSBC Taj Credit Card Wallet balance",
            "Valid from 9:30 AM to 6:00 PM on Air India lounge bookings",
            "Support desk open 09:00 hrs to 18:00 hrs IST",
            "Offer valid from 10:30 to 18:45 daily",
            "Note 1: 4 points on Air India bookings",
            "2025: 1 bonus mile on first flight",
            "Ratio 0:1 invalid zero test",
            "10:00 invalid zero right side",
        ]
        for text in non_ratio_lines:
            with self.subTest(text=text):
                self.assertIsNone(extract_transfer_ratio(text))

    def test_multiple_partners_with_distinct_ratios_on_same_line(self) -> None:
        card = {
            "card_id": "multi-ratio",
            "issuer": "Apex Bank",
            "card_name": "Apex Miles Card",
            "reward_notes": [
                "Transfer points to Singapore Airlines KrisFlyer at 2:1 and Accor Live Limitless at 5:4",
                "Air India Maharaja Club (1:1); Marriott Bonvoy (4:1)",
            ],
        }
        partners = {p["partner_id"]: p for p in detect_transfer_partners(card)}
        self.assertEqual(partners["singapore_airlines_krisflyer"]["ratio"], "2:1")
        self.assertEqual(partners["accor_all"]["ratio"], "5:4")
        self.assertEqual(partners["air_india_maharaja_club"]["ratio"], "1:1")
        self.assertEqual(partners["marriott_bonvoy"]["ratio"], "4:1")

    def test_single_shared_ratio_applies_to_all_partners_on_line(self) -> None:
        line = "Convert reward points to miles on Air India and Singapore Airlines (1 reward point = 0.50 air mile)"
        card = {
            "card_id": "shared-ratio",
            "issuer": "Bank A",
            "card_name": "Premium Card",
            "reward_notes": [line],
        }
        partners = {p["partner_id"]: p for p in detect_transfer_partners(card)}
        self.assertEqual(partners["air_india_maharaja_club"]["ratio"], "1:0.5")
        self.assertEqual(partners["air_india_maharaja_club"]["evidence"], line)
        self.assertEqual(partners["singapore_airlines_krisflyer"]["ratio"], "1:0.5")
        self.assertEqual(partners["singapore_airlines_krisflyer"]["evidence"], line)


class TestTransferPartnerDetection(unittest.TestCase):
    def test_all_required_partners_detected_across_all_fields(self) -> None:
        card = {
            "card_id": "all-partners",
            "issuer": "Global Bank",
            "card_name": "World Traveller",
            "reward_notes": [
                "Transfer to Air India Maharaja Club (Flying Returns) at 1:1",
                "Transfer to Singapore Airlines KrisFlyer at 2:1",
                "Convert points to British Airways Avios at 4:1",
                "Transfer EDGE Miles to Accor Live Limitless (ALL) at 5:4",
                "Convert to Marriott Bonvoy at 2:1",
                "Transfer to Etihad Guest at 4:1",
            ],
            "benefits": [
                {
                    "benefit_type": "travel",
                    "benefit_description": "Earn Emirates Skywards miles on flights",
                    "conditions": "Transfer to Club Vistara CV Points at 1:1",
                },
                {
                    "benefit_type": "dining",
                    "benefit_description": "Earn ITC Green Points on hotel stays",
                },
            ],
            "welcome_benefits": [
                "10,000 InterMiles welcome bonus",
                "Earn Tata NeuPass NeuCoins on activation",
            ],
            "milestone_benefits": [
                "Transfer bonus to Air France / KLM Flying Blue at 5:2",
                "Convert to Turkish Miles&Smiles at 2:1",
            ],
            "rewards": [
                {
                    "spending_category": "Travel",
                    "evidence": "Transfer points to United MileagePlus at 4:1",
                }
            ],
            "evidence": {
                "transfer_partners": [
                    "Transfer to Hilton Honors at 1:1",
                    "Transfer to IHG One Rewards at 2:1",
                    "Redeem into Taj InnerCircle points at 1:1",
                ]
            },
        }
        partners = {p["partner_id"]: p for p in detect_transfer_partners(card)}
        expected_ratios = {
            "air_india_maharaja_club": "1:1",
            "singapore_airlines_krisflyer": "2:1",
            "avios": "4:1",
            "accor_all": "5:4",
            "marriott_bonvoy": "2:1",
            "etihad_guest": "4:1",
            "emirates_skywards": None,
            "club_vistara": "1:1",
            "itc_green_points": None,
            "intermiles": None,
            "neupass": None,
            "air_france_klm_flying_blue": "5:2",
            "turkish_miles_and_smiles": "2:1",
            "united_mileageplus": "4:1",
            "hilton_honors": "1:1",
            "ihg_one_rewards": "2:1",
            "taj_innercircle": "1:1",
        }
        self.assertEqual(set(partners.keys()), set(expected_ratios.keys()))
        for pid, expected_ratio in expected_ratios.items():
            with self.subTest(partner_id=pid):
                self.assertEqual(partners[pid]["ratio"], expected_ratio)
                self.assertTrue(partners[pid]["evidence"])

    def test_avios_partner_aliases(self) -> None:
        for text in (
            "Transfer points to Qatar Airways Privilege Club at 2:1",
            "Convert points to Finnair Plus at 5:4",
            "Transfer to British Airways Executive Club",
        ):
            with self.subTest(text=text):
                partners = detect_transfer_partners({"card_id": "a", "reward_notes": [text]})
                self.assertEqual(len(partners), 1)
                self.assertEqual(partners[0]["partner_id"], "avios")

    def test_filters_discontinued_exclusions_and_false_positives(self) -> None:
        card = {
            "card_id": "noisy",
            "issuer": "Noise Bank",
            "card_name": "Standard Card",
            "reward_notes": [
                "Reward Points redemption towards InterMiles for your Card will be discontinued effective 21st January, 2025.",
                "Earn points on all spends across United States and Europe.",
                "Switch to UPI PIN for secure transactions.",
                "Complimentary Club Marriott annual membership on activation.",
                "Get Taj Stay voucher worth ₹5,000 on joining.",
            ],
            "benefits": [
                {
                    "benefit_type": "fuel",
                    "benefit_description": "Effective April 15, 2016, InterMiles will not be accrued on fuel transactions.",
                },
                {
                    "benefit_type": "dining",
                    "benefit_description": "Complimentary Club ITC Culinaire Select Membership.",
                },
                {
                    "benefit_type": "lounge",
                    "benefit_description": "No, the Emirates Rubyx Credit Card offers 1 domestic lounge visit per quarter.",
                },
            ],
            "evidence": {
                "annual_fee": ["Standard Card 499 Etihad Guest Card 1,499"],
                "forex_markup_pct": ["Signature / InterMiles cross currency mark-up of 3.5%"],
                "reward_exclusions": ["EMI and cash withdrawals are excluded in Maharaja Points"],
            },
        }
        self.assertEqual(detect_transfer_partners(card), [])

    def test_deduplicates_partner_and_keeps_explicit_ratio_evidence(self) -> None:
        no_ratio_line = "Redeem points via Singapore Airlines KrisFlyer."
        ratio_line = "Convert points to KrisFlyer miles in the ratio of 2 Reward Points = 1 Krisflyer mile"
        card = {
            "card_id": "dedup",
            "issuer": "Bank B",
            "card_name": "Miles Card",
            "reward_notes": [no_ratio_line],
            "welcome_benefits": [ratio_line],
        }
        partners = detect_transfer_partners(card)
        self.assertEqual(len(partners), 1)
        self.assertEqual(partners[0]["partner_id"], "singapore_airlines_krisflyer")
        self.assertEqual(partners[0]["ratio"], "2:1")
        self.assertEqual(partners[0]["evidence"], ratio_line)
        self.assertEqual(partners[0]["evidence_lines"], [no_ratio_line, ratio_line])


class TestLoungeNetworks(unittest.TestCase):
    def test_detects_all_supported_lounge_networks(self) -> None:
        texts = [
            "Complimentary Priority Pass membership with 6 visits per year",
            "Access domestic lounges via DreamFolks card",
            "15 international lounge visits annually through the Lounge Key program",
            "Unlimited access to Centurion Lounge locations worldwide",
            "Visit Plaza Premium lounges at international terminals",
        ]
        detected = detect_lounge_networks(texts)
        self.assertEqual(
            detected,
            ["Priority Pass", "DreamFolks", "LoungeKey", "Centurion", "Plaza Premium"],
        )

    def test_detects_compact_and_case_insensitive_variants(self) -> None:
        self.assertEqual(detect_lounge_networks(["loungekey & dreamfolks"]), ["DreamFolks", "LoungeKey"])
        self.assertEqual(detect_lounge_networks(["priority pass program"]), ["Priority Pass"])
        self.assertEqual(detect_lounge_networks(["No lounge network mentioned"]), [])
        self.assertEqual(detect_lounge_networks([]), [])


class TestLoungeDirectory(unittest.TestCase):
    def test_spend_required_from_structured_field(self) -> None:
        card = {
            "card_id": "l-1",
            "issuer": "Bank X",
            "card_name": "Travel One",
            "joining_fee": 1000,
            "annual_fee": 1000,
            "domestic_lounge_visits": 8,
            "international_lounge_visits": 2,
            "lounge_spend_requirement": "Spend ₹20,000 in the current calendar month",
            "benefits": [
                {
                    "benefit_type": "lounge",
                    "benefit_description": "International visits via DreamFolks",
                }
            ],
            "official_url": "https://bankx.example/travel-one",
        }
        entry = build_lounge_entry(card)
        self.assertIsNotNone(entry)
        assert entry is not None
        self.assertEqual(set(entry.keys()), REQUIRED_LOUNGE_ENTRY_KEYS)
        self.assertEqual(entry["lounge_spend_status"], "spend_required")
        self.assertEqual(entry["lounge_spend_requirement"], "Spend ₹20,000 in the current calendar month")
        self.assertEqual(entry["lounge_networks"], ["DreamFolks"])
        self.assertIn("Spend ₹20,000 in the current calendar month", entry["evidence"])

    def test_spend_required_from_benefit_patterns(self) -> None:
        trigger_lines = [
            "Get 2 domestic lounge visits on spend of ₹75,000 in the previous quarter.",
            "Complimentary access subject to quarterly spend of Rs. 50,000.",
            "Enjoy 4 visits on minimum spend of INR 25,000.",
            "2 complimentary visits on eligible spends in the preceding quarter.",
            "Lounge benefit is milestone-based for cardholders.",
        ]
        for line in trigger_lines:
            with self.subTest(line=line):
                status = classify_lounge_spend_status(
                    domestic_lounge_visits=4,
                    international_lounge_visits=None,
                    lounge_spend_requirement=None,
                    lounge_lines=[line],
                )
                self.assertEqual(status, "spend_required")

    def test_no_spend_trigger_detected_when_visits_disclosed_without_spend_text(self) -> None:
        card = {
            "card_id": "l-2",
            "issuer": "Bank Y",
            "card_name": "Infinite Lounge",
            "joining_fee": 0,
            "annual_fee": 0,
            "domestic_lounge_visits": 8,
            "international_lounge_visits": 4,
            "lounge_spend_requirement": None,
            "benefits": [
                {
                    "benefit_type": "lounge",
                    "benefit_description": "8 complimentary domestic lounge visits and 4 Priority Pass international visits per year.",
                }
            ],
            "official_url": "https://banky.example/infinite",
        }
        entry = build_lounge_entry(card)
        assert entry is not None
        self.assertEqual(entry["lounge_spend_status"], "no_spend_trigger_detected")
        self.assertIsNone(entry["lounge_spend_requirement"])
        self.assertEqual(entry["joining_fee"], 0)
        self.assertEqual(entry["annual_fee"], 0)
        self.assertEqual(entry["lounge_networks"], ["Priority Pass"])

    def test_check_terms_when_lounge_benefit_present_without_visit_counts_or_spend(self) -> None:
        card = {
            "card_id": "l-3",
            "issuer": "Bank Z",
            "card_name": "Classic Travel",
            "joining_fee": None,
            "annual_fee": None,
            "domestic_lounge_visits": None,
            "international_lounge_visits": None,
            "lounge_spend_requirement": None,
            "benefits": [
                {
                    "benefit_type": "lounge",
                    "benefit_description": "Airport lounge terms and conditions apply via Plaza Premium.",
                }
            ],
            "official_url": "https://bankz.example/classic",
        }
        entry = build_lounge_entry(card)
        assert entry is not None
        self.assertEqual(entry["lounge_spend_status"], "check_terms")
        self.assertIsNone(entry["joining_fee"])
        self.assertIsNone(entry["annual_fee"])
        self.assertIsNone(entry["domestic_lounge_visits"])
        self.assertIsNone(entry["international_lounge_visits"])
        self.assertEqual(entry["lounge_networks"], ["Plaza Premium"])

    def test_non_lounge_card_excluded_from_lounge_directory(self) -> None:
        card = {
            "card_id": "no-lounge",
            "issuer": "Bank N",
            "card_name": "Cashback Basic",
            "benefits": [
                {
                    "benefit_type": "fuel",
                    "benefit_description": "1% fuel surcharge waiver",
                }
            ],
        }
        self.assertIsNone(build_lounge_entry(card))


class TestNullSafetyAndPayload(unittest.TestCase):
    def test_handles_none_empty_and_malformed_cards(self) -> None:
        for raw in (None, [], [None, "bad-entry", 123]):
            with self.subTest(raw=raw):
                payload = build_transfer_and_lounge_data(raw, generated_at="2026-12-12T00:00:00+00:00")  # type: ignore[arg-type]
                self.assertEqual(set(payload.keys()), REQUIRED_TOP_LEVEL_KEYS)
                self.assertEqual(payload["generated_at"], "2026-12-12T00:00:00+00:00")
                self.assertEqual(payload["total_cards"], 0)
                self.assertEqual(payload["partner_summary"], [])
                self.assertEqual(payload["cards_with_transfers"], [])
                self.assertEqual(payload["lounge_directory"], [])

    def test_never_guesses_zero_for_unknown_numeric_fields(self) -> None:
        card = {
            "card_id": "null-safe",
            "issuer": "Safe Bank",
            "card_name": "Null Card",
            "joining_fee": None,
            "annual_fee": None,
            "domestic_lounge_visits": None,
            "international_lounge_visits": None,
            "lounge_spend_requirement": None,
            "reward_notes": None,
            "welcome_benefits": None,
            "milestone_benefits": None,
            "rewards": None,
            "evidence": None,
            "benefits": [
                {
                    "benefit_type": "lounge",
                    "benefit_description": "Complimentary airport lounge access via DreamFolks",
                    "conditions": None,
                },
                {
                    "benefit_type": "travel",
                    "benefit_description": "Transfer points to Accor Live Limitless",
                },
            ],
        }
        payload = build_transfer_and_lounge_data([card], generated_at="2026-12-12T00:00:00+00:00")
        self.assertEqual(payload["total_cards"], 1)

        t_card = payload["cards_with_transfers"][0]
        self.assertIsNone(t_card["joining_fee"])
        self.assertIsNone(t_card["annual_fee"])
        self.assertIsNone(t_card["transfer_partners"][0]["ratio"])

        l_card = payload["lounge_directory"][0]
        self.assertIsNone(l_card["joining_fee"])
        self.assertIsNone(l_card["annual_fee"])
        self.assertIsNone(l_card["domestic_lounge_visits"])
        self.assertIsNone(l_card["international_lounge_visits"])
        self.assertIsNone(l_card["lounge_spend_requirement"])
        self.assertEqual(l_card["lounge_spend_status"], "check_terms")

    def test_partner_summary_aggregates_counts_and_ratios(self) -> None:
        cards = [
            {
                "card_id": "c1",
                "issuer": "Bank A",
                "card_name": "Card One",
                "joining_fee": 5000,
                "annual_fee": 5000,
                "reward_notes": ["Transfer to Accor Live Limitless at 5:4"],
                "official_url": "https://a.example/1",
            },
            {
                "card_id": "c2",
                "issuer": "Bank B",
                "card_name": "Card Two",
                "joining_fee": None,
                "annual_fee": None,
                "reward_notes": ["Transfer points to Accor Live Limitless"],
                "official_url": "https://b.example/2",
            },
        ]
        payload = build_transfer_and_lounge_data(cards)
        self.assertEqual(len(payload["partner_summary"]), 1)
        summary = payload["partner_summary"][0]
        self.assertEqual(summary["partner_id"], "accor_all")
        self.assertEqual(summary["card_count"], 2)
        self.assertEqual(summary["cards_with_explicit_ratio"], 1)
        self.assertEqual(summary["ratios_observed"], ["5:4"])
        self.assertEqual(summary["issuers"], ["Bank A", "Bank B"])
        self.assertEqual(len(summary["cards"]), 2)


class TestCLIAndRealCatalogSmoke(unittest.TestCase):
    def test_cli_writes_valid_json_to_temp_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            in_path = tmp / "cards.json"
            out_path = tmp / "transfers.json"
            sample_cards = [
                {
                    "card_id": "cli-1",
                    "issuer": "Test Bank",
                    "card_name": "Test Miles",
                    "joining_fee": 2500,
                    "annual_fee": 2500,
                    "domestic_lounge_visits": 8,
                    "international_lounge_visits": 4,
                    "reward_notes": ["Transfer to Singapore Airlines KrisFlyer at 2:1"],
                    "benefits": [
                        {
                            "benefit_type": "lounge",
                            "benefit_description": "4 international lounge visits via Priority Pass",
                        }
                    ],
                    "official_url": "https://testbank.example/miles",
                }
            ]
            in_path.write_text(json.dumps(sample_cards), encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pipeline.transfer_partners",
                    "--input",
                    str(in_path),
                    "--output",
                    str(out_path),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertTrue(out_path.exists())
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(set(data.keys()), REQUIRED_TOP_LEVEL_KEYS)
            self.assertEqual(data["total_cards"], 1)
            self.assertEqual(len(data["cards_with_transfers"]), 1)
            self.assertEqual(len(data["lounge_directory"]), 1)

    def test_main_and_write_transfer_data_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            in_path = tmp / "cards.json"
            out_path = tmp / "nested" / "transfers.json"
            in_path.write_text("[]", encoding="utf-8")

            rc = main(["--input", str(in_path), "--output", str(out_path)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_path.exists())

            payload = write_transfer_data(
                in_path, out_path, generated_at="2026-12-12T08:00:00+00:00"
            )
            self.assertEqual(payload["generated_at"], "2026-12-12T08:00:00+00:00")

    def test_smoke_on_real_cards_json(self) -> None:
        self.assertTrue(REAL_CARDS_PATH.exists(), f"Missing {REAL_CARDS_PATH}")
        cards = load_cards(REAL_CARDS_PATH)
        payload = build_transfer_and_lounge_data(cards)

        self.assertEqual(set(payload.keys()), REQUIRED_TOP_LEVEL_KEYS)
        self.assertEqual(payload["total_cards"], len(cards))
        self.assertGreater(len(payload["partner_summary"]), 0)
        self.assertGreater(len(payload["cards_with_transfers"]), 0)
        self.assertGreater(len(payload["lounge_directory"]), 0)

        # Verify known real explicit transfer ratios from data/cards.json
        by_card_name = {
            (c["issuer"], c["card_name"]): {
                p["partner_id"]: p for p in c["transfer_partners"]
            }
            for c in payload["cards_with_transfers"]
        }
        self.assertEqual(
            by_card_name[("IndusInd Bank", "Pioneer Heritage Credit Card")][
                "singapore_airlines_krisflyer"
            ]["ratio"],
            "2:1",
        )
        self.assertEqual(
            by_card_name[("IndusInd Bank", "Tiger Credit Card")][
                "singapore_airlines_krisflyer"
            ]["ratio"],
            "4:1",
        )
        self.assertEqual(
            by_card_name[("HDFC Bank", "Diners Club Premium Credit Card")][
                "singapore_airlines_krisflyer"
            ]["ratio"],
            "1:0.5",
        )
        self.assertEqual(
            by_card_name[("HDFC Bank", "Hog Diners Club Credit Card")][
                "singapore_airlines_krisflyer"
            ]["ratio"],
            "1:1",
        )

        # Discontinued InterMiles notices on unrelated IndusInd cards must not appear
        self.assertNotIn(("IndusInd Bank", "ePay Amex Credit Card"), by_card_name)
        self.assertNotIn(("IndusInd Bank", "Legend Credit Card"), by_card_name)

        # Every transfer partner record must carry exact non-empty evidence
        for card_entry in payload["cards_with_transfers"]:
            self.assertGreater(len(card_entry["transfer_partners"]), 0)
            self.assertGreater(len(card_entry["evidence"]), 0)
            for partner in card_entry["transfer_partners"]:
                self.assertIsInstance(partner["evidence"], str)
                self.assertTrue(partner["evidence"].strip())

        # Every lounge record must satisfy exact schema and valid spend status
        statuses_seen = set()
        networks_seen = set()
        for entry in payload["lounge_directory"]:
            self.assertEqual(set(entry.keys()), REQUIRED_LOUNGE_ENTRY_KEYS)
            self.assertIn(entry["lounge_spend_status"], VALID_LOUNGE_STATUSES)
            statuses_seen.add(entry["lounge_spend_status"])
            networks_seen.update(entry["lounge_networks"])

        self.assertEqual(statuses_seen, VALID_LOUNGE_STATUSES)
        self.assertIn("Priority Pass", networks_seen)
        self.assertIn("LoungeKey", networks_seen)


if __name__ == "__main__":
    unittest.main()
