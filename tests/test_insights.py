"""Unit tests for pipeline.insights."""

from __future__ import annotations

import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import unittest

from pipeline.insights import (
    generate_insights,
    load_cards,
    load_changelog,
    main,
    write_insights,
)


REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_CARDS_PATH = REPO_ROOT / "data" / "cards.json"
REAL_CHANGELOG_PATH = REPO_ROOT / "docs" / "data" / "changelog.json"

EXPECTED_SLUGS_AND_CATEGORIES = [
    ("market-snapshot-india-credit-cards", "Data Study"),
    ("best-lifetime-free-credit-cards", "Guides"),
    ("best-rupay-upi-credit-cards", "UPI"),
    ("low-forex-international-travel-cards", "Travel"),
    ("airport-lounge-access-reality-check", "Travel"),
    ("cashback-cards-caps-and-exclusions", "Cashback"),
]

REQUIRED_ARTICLE_KEYS = {
    "slug",
    "category",
    "eyebrow",
    "title",
    "subtitle",
    "read_time_min",
    "published_at",
    "accent",
    "stats",
    "key_takeaways",
    "sections",
    "featured_cards",
}

REQUIRED_FEATURED_KEYS = {
    "card_id",
    "issuer",
    "card_name",
    "joining_fee",
    "annual_fee",
    "highlight",
    "source_url",
}


def _synthetic_cards() -> list[dict]:
    """Build a purely synthetic multi-issuer catalog with zero real bank names."""
    return [
        {
            "card_id": "syn-alpha-ltf-upi",
            "issuer": "Alpha Bank",
            "card_name": "Alpha Zero RuPay Card",
            "source_url": "https://alpha.example/zero-rupay",
            "official_url": "https://alpha.example/zero-rupay",
            "completeness": 0.95,
            "joining_fee": 0,
            "annual_fee": 0,
            "annual_fee_waiver_spend": None,
            "forex_markup_pct": 3.5,
            "domestic_lounge_visits": 4,
            "international_lounge_visits": None,
            "fuel_surcharge_waiver_pct": 1.0,
            "upi_enabled": True,
            "card_network": ["RuPay"],
            "card_category": ["upi", "cashback"],
            "reward_exclusions": ["fuel", "rent", "wallet", "utilities"],
            "rewards": [
                {
                    "reward_type": "cashback",
                    "reward_rate": 2.0,
                    "reward_unit": "percent",
                    "spend_category": "UPI Merchant Spends",
                    "monthly_cap": 500.0,
                    "statement_cycle_cap": None,
                }
            ],
            "benefits": [{"benefit_type": "lounge", "benefit_description": "4 domestic visits/yr"}],
        },
        {
            "card_id": "syn-beta-travel",
            "issuer": "Beta FinCorp",
            "card_name": "Beta Globe Zero Forex Card",
            "source_url": "https://beta.example/globe",
            "official_url": "https://beta.example/globe",
            "completeness": 0.90,
            "joining_fee": 3000.0,
            "annual_fee": 3000.0,
            "annual_fee_waiver_spend": 300000.0,
            "forex_markup_pct": 0.0,
            "domestic_lounge_visits": 12,
            "international_lounge_visits": 8,
            "lounge_spend_requirement": "₹50,000 spend in the preceding calendar quarter",
            "upi_enabled": False,
            "card_network": ["Visa"],
            "card_category": ["travel"],
            "reward_exclusions": ["fuel", "government", "emi"],
            "rewards": [
                {
                    "reward_type": "points",
                    "reward_rate": 4.0,
                    "reward_unit": "points per INR 100",
                    "spend_category": "Travel bookings",
                    "monthly_cap": None,
                    "statement_cycle_cap": None,
                }
            ],
            "benefits": [],
        },
        {
            "card_id": "syn-gamma-cashback",
            "issuer": "Gamma Credit",
            "card_name": "Gamma Online Cashback Card",
            "source_url": "https://gamma.example/cashback",
            "official_url": "https://gamma.example/cashback",
            "completeness": 0.85,
            "joining_fee": 1000.0,
            "annual_fee": 1000.0,
            "annual_fee_waiver_spend": 200000.0,
            "forex_markup_pct": 3.5,
            "domestic_lounge_visits": 2,
            "international_lounge_visits": None,
            "lounge_spend_requirement": "₹25,000 retail spend in previous quarter",
            "upi_enabled": True,
            "card_network": ["RuPay", "Mastercard"],
            "card_category": ["cashback", "shopping"],
            "reward_exclusions": ["fuel", "rent", "wallet", "government", "utility"],
            "rewards": [
                {
                    "reward_type": "cashback",
                    "reward_rate": 5.0,
                    "reward_unit": "percent",
                    "spend_category": "Online Shopping",
                    "monthly_cap": None,
                    "statement_cycle_cap": 2000.0,
                }
            ],
            "benefits": [],
        },
        {
            "card_id": "syn-delta-fyf",
            "issuer": "Delta Bank",
            "card_name": "Delta First Year Free Card",
            "source_url": "https://delta.example/fyf",
            "official_url": "https://delta.example/fyf",
            "completeness": 0.70,
            "joining_fee": 0.0,
            "annual_fee": 500.0,
            "annual_fee_waiver_spend": 100000.0,
            "forex_markup_pct": 1.5,
            "domestic_lounge_visits": 6,
            "international_lounge_visits": 2,
            "upi_enabled": False,
            "card_network": ["Visa"],
            "card_category": ["travel"],
            "reward_exclusions": ["fuel", "rent"],
            "rewards": [],
            "benefits": [],
        },
        {
            "card_id": "syn-epsilon-unknown-fee",
            "issuer": "Epsilon Card Co",
            "card_name": "Epsilon Mystery Zero-FX Card",
            "source_url": "https://epsilon.example/mystery",
            "official_url": "https://epsilon.example/mystery",
            "completeness": 0.60,
            "joining_fee": None,
            "annual_fee": None,
            "annual_fee_waiver_spend": None,
            "forex_markup_pct": 0.0,
            "domestic_lounge_visits": None,
            "international_lounge_visits": 4,
            "upi_enabled": None,
            "card_network": ["Mastercard"],
            "card_category": ["travel"],
            "reward_exclusions": None,
            "rewards": [],
            "benefits": [],
        },
    ]


class TestInsightsSchemaAndDynamicComputation(unittest.TestCase):
    def _assert_valid_payload(self, payload: dict, input_cards: list[dict]) -> None:
        self.assertEqual(set(payload.keys()), {"generated_at", "total_cards", "articles"})
        self.assertIsInstance(payload["generated_at"], str)
        self.assertEqual(payload["total_cards"], len(input_cards))
        self.assertEqual(len(payload["articles"]), 6)

        cards_by_id = {c["card_id"]: c for c in input_cards}
        actual_pairs = [(a["slug"], a["category"]) for a in payload["articles"]]
        self.assertEqual(actual_pairs, EXPECTED_SLUGS_AND_CATEGORIES)

        for article in payload["articles"]:
            self.assertEqual(set(article.keys()), REQUIRED_ARTICLE_KEYS)
            self.assertIsInstance(article["eyebrow"], str)
            self.assertTrue(article["eyebrow"].strip())
            self.assertIsInstance(article["title"], str)
            self.assertTrue(article["title"].strip())
            self.assertIsInstance(article["subtitle"], str)
            self.assertTrue(article["subtitle"].strip())
            self.assertIsInstance(article["read_time_min"], int)
            self.assertGreaterEqual(article["read_time_min"], 1)
            self.assertRegex(article["published_at"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertTrue(article["accent"].startswith("linear-gradient("))

            self.assertIsInstance(article["stats"], list)
            self.assertGreaterEqual(len(article["stats"]), 3)
            for stat in article["stats"]:
                self.assertEqual(set(stat.keys()), {"label", "value"})
                self.assertTrue(stat["label"].strip())
                self.assertTrue(stat["value"].strip())

            self.assertIsInstance(article["key_takeaways"], list)
            self.assertGreaterEqual(len(article["key_takeaways"]), 3)
            for takeaway in article["key_takeaways"]:
                self.assertIsInstance(takeaway, str)
                self.assertTrue(takeaway.strip())

            self.assertIsInstance(article["sections"], list)
            self.assertGreaterEqual(len(article["sections"]), 2)
            for section in article["sections"]:
                self.assertEqual(set(section.keys()), {"heading", "paragraphs"})
                self.assertTrue(section["heading"].strip())
                self.assertIsInstance(section["paragraphs"], list)
                self.assertGreaterEqual(len(section["paragraphs"]), 1)
                for para in section["paragraphs"]:
                    self.assertIsInstance(para, str)
                    self.assertTrue(para.strip())
                    self.assertNotIn("None", para)

            seen_featured: set[str] = set()
            for fc in article["featured_cards"]:
                self.assertEqual(set(fc.keys()), REQUIRED_FEATURED_KEYS)
                cid = fc["card_id"]
                self.assertIn(cid, cards_by_id, f"Unknown featured card_id {cid}")
                self.assertNotIn(cid, seen_featured, f"Duplicate featured card_id {cid}")
                seen_featured.add(cid)

                src = cards_by_id[cid]
                self.assertEqual(fc["issuer"], src["issuer"])
                self.assertEqual(fc["card_name"], src["card_name"])
                self.assertEqual(fc["source_url"], src.get("source_url") or src.get("official_url"))
                if src.get("joining_fee") is None or isinstance(src.get("joining_fee"), bool):
                    self.assertIsNone(fc["joining_fee"])
                else:
                    self.assertEqual(fc["joining_fee"], src["joining_fee"])
                if src.get("annual_fee") is None or isinstance(src.get("annual_fee"), bool):
                    self.assertIsNone(fc["annual_fee"])
                else:
                    self.assertEqual(fc["annual_fee"], src["annual_fee"])
                self.assertIsInstance(fc["highlight"], str)
                self.assertTrue(fc["highlight"].strip())
                self.assertNotIn("None", fc["highlight"])

    def test_dynamic_computation_and_zero_hardcoded_real_names(self):
        cards = _synthetic_cards()
        changelog = {
            "generated_at": "2026-12-12T08:00:00+00:00",
            "total_cards": len(cards),
            "events": [
                {"card_id": "syn-beta-travel", "field": "annual_fee", "impact": "devaluation"},
                {"card_id": "syn-gamma-cashback", "field": "forex_markup_pct", "impact": "improvement"},
            ],
        }
        payload = generate_insights(
            cards,
            changelog=changelog,
            generated_at="2026-12-12T09:00:00+00:00",
        )
        self._assert_valid_payload(payload, cards)

        by_slug = {a["slug"]: a for a in payload["articles"]}
        serialized = json.dumps(payload, ensure_ascii=False)

        # Ensure zero hardcoded real issuer/card names leak when given synthetic data.
        for forbidden in ("HDFC", "SBI", "HSBC", "ICICI", "Axis", "Kotak", "Swiggy", "Live+"):
            self.assertNotIn(forbidden, serialized)

        # Article 1: Market Snapshot
        # Disclosed annual fees: [0, 3000, 1000, 500] -> median = 750, mean = 1125
        snap = by_slug["market-snapshot-india-credit-cards"]
        snap_stats = {s["label"]: s["value"] for s in snap["stats"]}
        self.assertEqual(snap_stats["Verified Catalog"], "5 cards · 5 issuers")
        self.assertEqual(snap_stats["Median Annual Fee"], "₹750")
        self.assertEqual(snap_stats["Lifetime Free"], "1 verified ₹0")
        self.assertEqual(snap_stats["RuPay / UPI Share"], "40%")
        snap_text = json.dumps(snap, ensure_ascii=False)
        self.assertIn("₹1,125", snap_text)
        self.assertIn("Fuel (4)", snap_text)
        self.assertIn("Rent (3)", snap_text)
        # "utilities" on syn-alpha + "utility" on syn-gamma should normalize cleanly
        self.assertIn("2 verified revisions (1 devaluation)", snap_text)

        # Article 2: Lifetime Free (only syn-alpha-ltf-upi has BOTH joining_fee==0 & annual_fee==0)
        ltf = by_slug["best-lifetime-free-credit-cards"]
        self.assertEqual([fc["card_id"] for fc in ltf["featured_cards"]], ["syn-alpha-ltf-upi"])
        ltf_text = json.dumps(ltf, ensure_ascii=False)
        self.assertIn("1 card in the dataset has a ₹0 joining fee", ltf_text)

        # Article 3: RuPay UPI (syn-alpha-ltf-upi and syn-gamma-cashback)
        upi = by_slug["best-rupay-upi-credit-cards"]
        self.assertEqual(
            {fc["card_id"] for fc in upi["featured_cards"]},
            {"syn-alpha-ltf-upi", "syn-gamma-cashback"},
        )
        upi_stats = {s["label"]: s["value"] for s in upi["stats"]}
        self.assertEqual(upi_stats["Verified RuPay + UPI"], "2")
        self.assertEqual(upi_stats["Median Annual Fee"], "₹500")

        # Article 4: Low Forex (<= 2%: beta 0%, epsilon 0%, delta 1.5%)
        forex = by_slug["low-forex-international-travel-cards"]
        forex_stats = {s["label"]: s["value"] for s in forex["stats"]}
        self.assertEqual(forex_stats["Low Forex (≤ 2%)"], "3")
        self.assertEqual(forex_stats["Zero Forex (0%)"], "2")
        self.assertEqual(forex_stats["Lowest Verified Rate"], "0%")
        self.assertEqual(forex_stats["3.5%+ Markup Cards"], "2")
        forex_text = json.dumps(forex, ensure_ascii=False)
        self.assertIn("₹3,500", forex_text)
        self.assertIn("₹1,00,000", forex_text)
        # Epsilon has unknown annual_fee -> must stay None in featured_cards
        eps_featured = next(
            fc for fc in forex["featured_cards"] if fc["card_id"] == "syn-epsilon-unknown-fee"
        )
        self.assertIsNone(eps_featured["annual_fee"])
        self.assertIsNone(eps_featured["joining_fee"])
        self.assertIn("Annual fee not disclosed", eps_featured["highlight"])

        # Article 5: Airport Lounge Reality Check + lounge_spend_requirement
        lounge = by_slug["airport-lounge-access-reality-check"]
        lounge_stats = {s["label"]: s["value"] for s in lounge["stats"]}
        self.assertEqual(lounge_stats["Domestic Lounge Cards"], "4")
        self.assertEqual(lounge_stats["Intl Lounge Cards"], "3")
        self.assertEqual(lounge_stats["Peak Visits Disclosed"], "12 dom · 8 intl")
        self.assertEqual(lounge_stats["Spend-Trigger Rules"], "2")
        lounge_text = json.dumps(lounge, ensure_ascii=False)
        self.assertIn("₹50,000 spend in the preceding calendar quarter", lounge_text)
        self.assertIn("₹25,000 retail spend in previous quarter", lounge_text)
        self.assertEqual(lounge["featured_cards"][0]["card_id"], "syn-beta-travel")

        # Article 6: Cashback Caps and Exclusions
        cb = by_slug["cashback-cards-caps-and-exclusions"]
        cb_stats = {s["label"]: s["value"] for s in cb["stats"]}
        self.assertEqual(cb_stats["Cashback Cards"], "2")
        self.assertEqual(cb_stats["Verified Cap Rules"], "2")
        cb_text = json.dumps(cb, ensure_ascii=False)
        # 5% capped at ₹2,000/cycle -> ₹40,000 spend ceiling
        self.assertIn("₹2,000 per statement cycle", cb_text)
        self.assertIn("₹40,000", cb_text)
        # 2% capped at ₹500/month -> ₹25,000 spend ceiling
        self.assertIn("₹500 per month", cb_text)
        self.assertIn("₹25,000", cb_text)

    def test_null_safety_with_all_unknown_fields(self):
        cards = [
            {
                "card_id": "null-1",
                "issuer": "Unknown Bank",
                "card_name": "Opaque Card A",
                "source_url": "https://unknown.example/a",
                "completeness": 0.1,
                "joining_fee": None,
                "annual_fee": None,
                "annual_fee_waiver_spend": None,
                "forex_markup_pct": None,
                "domestic_lounge_visits": None,
                "international_lounge_visits": None,
                "lounge_spend_requirement": None,
                "upi_enabled": None,
                "card_network": None,
                "card_category": None,
                "reward_exclusions": None,
                "rewards": None,
                "benefits": None,
            },
            {
                "card_id": "null-2",
                "issuer": "Unknown Bank",
                "card_name": "Opaque Card B",
                "official_url": "https://unknown.example/b",
                "completeness": None,
                # Booleans in numeric fields must never be treated as 0 or 1
                "joining_fee": False,
                "annual_fee": True,
                "forex_markup_pct": False,
            },
        ]
        payload = generate_insights(cards, generated_at="2026-12-12T00:00:00+00:00")
        self._assert_valid_payload(payload, cards)

        by_slug = {a["slug"]: a for a in payload["articles"]}
        snap_stats = {s["label"]: s["value"] for s in by_slug["market-snapshot-india-credit-cards"]["stats"]}
        self.assertEqual(snap_stats["Median Annual Fee"], "Not disclosed")
        self.assertEqual(snap_stats["Lifetime Free"], "0 verified ₹0")
        self.assertEqual(snap_stats["RuPay / UPI Share"], "0%")

        # Never treat None or False as ₹0 Lifetime Free
        self.assertEqual(by_slug["best-lifetime-free-credit-cards"]["featured_cards"], [])
        self.assertEqual(by_slug["best-rupay-upi-credit-cards"]["featured_cards"], [])
        self.assertEqual(by_slug["low-forex-international-travel-cards"]["featured_cards"], [])
        self.assertEqual(by_slug["airport-lounge-access-reality-check"]["featured_cards"], [])
        self.assertEqual(by_slug["cashback-cards-caps-and-exclusions"]["featured_cards"], [])

        # Featured cards on Market Snapshot must preserve None for unknown fees
        for fc in by_slug["market-snapshot-india-credit-cards"]["featured_cards"]:
            self.assertIsNone(fc["joining_fee"])
            self.assertIsNone(fc["annual_fee"])

    def test_empty_catalog_produces_valid_zero_state(self):
        payload = generate_insights([], generated_at="2026-12-12T00:00:00+00:00")
        self._assert_valid_payload(payload, [])
        self.assertEqual(payload["total_cards"], 0)
        for article in payload["articles"]:
            self.assertEqual(article["featured_cards"], [])

    def test_deterministic_generation(self):
        cards = _synthetic_cards()
        ts = "2026-12-12T10:15:00+00:00"
        first = generate_insights(cards, generated_at=ts)
        second = generate_insights(cards, generated_at=ts)
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))

    def test_lounge_zero_structured_triggers_distinguishes_benefit_mentions(self):
        cards = [
            {
                "card_id": "ben-lounge-1",
                "issuer": "Zeta Bank",
                "card_name": "Zeta Flyer Card",
                "source_url": "https://zeta.example/flyer",
                "completeness": 0.8,
                "joining_fee": 1500,
                "annual_fee": 1500,
                "domestic_lounge_visits": 8,
                "international_lounge_visits": 2,
                "lounge_spend_requirement": None,
                "benefits": [
                    {
                        "benefit_type": "lounge",
                        "benefit_description": "2 complimentary domestic lounge visits per quarter on spends of ₹50,000 in preceding quarter.",
                    }
                ],
            }
        ]
        payload = generate_insights(cards, generated_at="2026-12-12T00:00:00+00:00")
        self._assert_valid_payload(payload, cards)
        lounge = next(a for a in payload["articles"] if a["slug"] == "airport-lounge-access-reality-check")
        lounge_stats = {s["label"]: s["value"] for s in lounge["stats"]}
        self.assertEqual(lounge_stats["Spend-Trigger Rules"], "0")
        lounge_text = json.dumps(lounge, ensure_ascii=False)
        self.assertIn("0 cards currently have a structured lounge_spend_requirement", lounge_text)
        self.assertIn("1 card—including Zeta Flyer Card—explicitly mentions spend-conditioned lounge eligibility", lounge_text)

    def test_cashback_notes_sanitization_and_changelog_list_input(self):
        cards = [
            {
                "card_id": "note-cb-1",
                "issuer": "Omega Bank",
                "card_name": "Omega Live+ Card",
                "source_url": "https://omega.example/live-plus",
                "completeness": 0.75,
                "joining_fee": 999,
                "annual_fee": 999,
                "annual_fee_waiver_spend": 200000,
                "card_category": ["cashback"],
                "rewards": [],
                "reward_notes": [
                    "10% accelerated cashback on dining and grocery[@anchor-ref] up to ₹1,200/mo"
                ],
            }
        ]
        # Pass bare list changelog format directly
        events_list = [
            {"card_id": "note-cb-1", "field": "annual_fee", "impact": "devaluation"},
            {"card_id": "note-cb-1", "field": "rewards", "impact": "devaluation"},
        ]
        payload = generate_insights(cards, changelog=events_list, generated_at="2026-12-12T00:00:00+00:00")
        self._assert_valid_payload(payload, cards)
        cb = next(a for a in payload["articles"] if a["slug"] == "cashback-cards-caps-and-exclusions")
        self.assertEqual(len(cb["featured_cards"]), 1)
        self.assertNotIn("[@anchor-ref]", cb["featured_cards"][0]["highlight"])
        self.assertIn("10% accelerated cashback", cb["featured_cards"][0]["highlight"])

        snap = next(a for a in payload["articles"] if a["slug"] == "market-snapshot-india-credit-cards")
        self.assertIn("2 verified revisions (2 devaluations)", json.dumps(snap, ensure_ascii=False))


class TestInsightsCLIAndIO(unittest.TestCase):
    def test_cli_main_and_missing_changelog_fallback(self):
        cards = _synthetic_cards()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cards_path = tmp / "cards.json"
            changelog_path = tmp / "changelog.json"
            out_path = tmp / "nested" / "insights.json"

            cards_path.write_text(json.dumps(cards), encoding="utf-8")
            changelog_path.write_text(
                json.dumps({"generated_at": "2026-12-12T00:00:00Z", "events": []}),
                encoding="utf-8",
            )

            exit_code = main(
                [
                    "--input",
                    str(cards_path),
                    "--changelog",
                    str(changelog_path),
                    "--output",
                    str(out_path),
                ]
            )
            self.assertEqual(exit_code, 0)
            self.assertTrue(out_path.exists())

            written = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(written["total_cards"], len(cards))
            self.assertEqual(len(written["articles"]), 6)

            # Missing changelog path should succeed gracefully with 0 events
            out_path_no_cl = tmp / "insights_no_cl.json"
            payload = write_insights(
                cards_path,
                out_path_no_cl,
                changelog_path=tmp / "does_not_exist.json",
                generated_at="2026-12-12T12:00:00+00:00",
            )
            self.assertEqual(payload["total_cards"], len(cards))
            self.assertTrue(out_path_no_cl.exists())

    def test_module_cli_subprocess(self):
        cards = _synthetic_cards()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cards_path = tmp / "cards.json"
            out_path = tmp / "insights.json"
            cards_path.write_text(json.dumps(cards), encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pipeline.insights",
                    "--input",
                    str(cards_path),
                    "--changelog",
                    str(tmp / "missing_changelog.json"),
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
            parsed = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["total_cards"], len(cards))
            self.assertEqual(len(parsed["articles"]), 6)


class TestInsightsRealCatalogSmoke(unittest.TestCase):
    def test_smoke_on_real_cards_json(self):
        self.assertTrue(REAL_CARDS_PATH.exists(), "data/cards.json must exist")
        cards = load_cards(REAL_CARDS_PATH)
        changelog = load_changelog(REAL_CHANGELOG_PATH)

        payload = generate_insights(cards, changelog=changelog)

        # Full schema & featured-card integrity verification against real cards.json
        schema_helper = TestInsightsSchemaAndDynamicComputation()
        schema_helper._assert_valid_payload(payload, cards)

        self.assertEqual(payload["total_cards"], len(cards))
        self.assertGreater(payload["total_cards"], 100)

        by_slug = {a["slug"]: a for a in payload["articles"]}

        # Independently verify key live metrics match data/cards.json dynamically
        disclosed_af = [float(c["annual_fee"]) for c in cards if c.get("annual_fee") is not None]
        expected_median_af = int(statistics.median(disclosed_af))
        expected_ltf = sum(
            1 for c in cards if c.get("annual_fee") == 0 and c.get("joining_fee") == 0
        )
        expected_low_fx = sum(
            1
            for c in cards
            if c.get("forex_markup_pct") is not None and float(c["forex_markup_pct"]) <= 2.0
        )
        expected_dom_lounge = sum(
            1 for c in cards if (c.get("domestic_lounge_visits") or 0) > 0
        )

        snap_stats = {s["label"]: s["value"] for s in by_slug["market-snapshot-india-credit-cards"]["stats"]}
        self.assertIn(f"{len(cards)} cards", snap_stats["Verified Catalog"])
        self.assertEqual(snap_stats["Lifetime Free"], f"{expected_ltf} verified ₹0")
        parsed_median = int(snap_stats["Median Annual Fee"].lstrip("₹").replace(",", ""))
        self.assertEqual(parsed_median, expected_median_af)

        ltf_art = by_slug["best-lifetime-free-credit-cards"]
        self.assertGreaterEqual(len(ltf_art["featured_cards"]), 5)
        for fc in ltf_art["featured_cards"]:
            self.assertEqual(fc["joining_fee"], 0)
            self.assertEqual(fc["annual_fee"], 0)

        forex_stats = {s["label"]: s["value"] for s in by_slug["low-forex-international-travel-cards"]["stats"]}
        self.assertEqual(forex_stats["Low Forex (≤ 2%)"], str(expected_low_fx))
        self.assertGreaterEqual(len(by_slug["low-forex-international-travel-cards"]["featured_cards"]), 5)

        lounge_stats = {s["label"]: s["value"] for s in by_slug["airport-lounge-access-reality-check"]["stats"]}
        self.assertEqual(lounge_stats["Domestic Lounge Cards"], str(expected_dom_lounge))
        self.assertGreaterEqual(len(by_slug["airport-lounge-access-reality-check"]["featured_cards"]), 5)

        cb_art = by_slug["cashback-cards-caps-and-exclusions"]
        self.assertGreaterEqual(len(cb_art["featured_cards"]), 5)

        # Ensure clean JSON round-trip without NaN/Infinity
        dumped = json.dumps(payload, allow_nan=False, ensure_ascii=False)
        self.assertIsInstance(json.loads(dumped), dict)


if __name__ == "__main__":
    unittest.main()
