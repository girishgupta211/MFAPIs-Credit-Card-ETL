"""Unit tests for pipeline.seo_generator."""

from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET

from pipeline.seo_generator import (
    CATEGORY_SPECS,
    build_card_slugs,
    generate_seo_site,
    main,
    select_comparison_matchups,
    slugify,
)


def _extract_json_ld(html_text: str) -> dict:
    match = re.search(
        r'<script\s+type="application/ld\+json">(.*?)</script>',
        html_text,
        flags=re.DOTALL,
    )
    if not match:
        raise AssertionError("No JSON-LD script block found in HTML")
    return json.loads(match.group(1))


def _sample_cards() -> list[dict]:
    """Build a diverse 7-issuer fixture covering all 8 categories and unknown fields."""
    return [
        {
            "card_id": "card-hdfc-infinia",
            "issuer": "HDFC Bank",
            "card_name": "Infinia Metal Credit Card",
            "official_url": "https://www.hdfcbank.com/infinia",
            "source_url": "https://www.hdfcbank.com/infinia",
            "application_links": ["https://apply.hdfcbank.com/infinia"],
            "terms_links": ["https://www.hdfcbank.com/infinia-mitc.pdf"],
            "completeness": 0.95,
            "joining_fee": 12500,
            "annual_fee": 12500,
            "annual_fee_waiver_spend": 1000000,
            "forex_markup_pct": 2.0,
            "interest_rate_annual_pct": 43.2,
            "interest_rate_monthly_pct": 3.6,
            "domestic_lounge_visits": 12,
            "international_lounge_visits": 12,
            "fuel_surcharge_waiver_pct": 1.0,
            "fuel_surcharge_waiver_cap": 1000,
            "upi_enabled": False,
            "card_network": ["Visa"],
            "card_category": ["travel", "dining"],
            "reward_point_value_inr": 1.0,
            "rewards": [
                {
                    "reward_rate": 5.0,
                    "reward_type": "points",
                    "reward_unit": "points per INR 150",
                    "spend_category": "All retail spends",
                    "monthly_cap": 15000,
                    "exclusions": "Fuel, Rent",
                    "rate_is_maximum": False,
                }
            ],
            "reward_exclusions": ["fuel", "rent"],
            "welcome_benefits": ["12,500 reward points on fee realization"],
            "milestone_benefits": ["Annual fee waived at ₹10L spend"],
            "benefits": [
                {
                    "benefit_type": "lounge",
                    "benefit_description": "Unlimited Priority Pass lounge access",
                }
            ],
            "employment_type": "Salaried or Self-Employed",
            "minimum_age": 21,
            "maximum_age": 60,
            "minimum_annual_income": 3600000,
            "eligibility_notes": ["By invite only"],
            "last_verified_at": "2026-12-11T19:20:44+00:00",
        },
        {
            "card_id": "card-icici-apay",
            "issuer": "ICICI Bank",
            "card_name": "Amazon Pay Credit Card",
            "official_url": "https://www.icicibank.com/amazon-pay",
            "completeness": 0.90,
            "joining_fee": 0,
            "annual_fee": 0,
            "forex_markup_pct": 3.5,
            "interest_rate_annual_pct": 42.0,
            "upi_enabled": False,
            "card_network": ["Visa"],
            "card_category": ["cashback"],
            "rewards": [
                {
                    "reward_rate": 5.0,
                    "reward_type": "cashback",
                    "reward_unit": "% cashback",
                    "spend_category": "Amazon Prime",
                }
            ],
            "benefits": [{"benefit_type": "cashback", "benefit_description": "No cap on cashback"}],
        },
        {
            "card_id": "card-sbi-cashback",
            "issuer": "SBI Card",
            "card_name": "Cashback SBI Card",
            "official_url": "https://www.sbicard.com/cashback",
            "completeness": 0.88,
            "joining_fee": 999,
            "annual_fee": 999,
            "annual_fee_waiver_spend": 200000,
            "forex_markup_pct": 3.5,
            "card_network": ["Visa"],
            "card_category": ["shopping"],
            "rewards": [
                {
                    "reward_rate": 5.0,
                    "reward_type": "cashback",
                    "reward_unit": "% cashback",
                    "spend_category": "Online spends",
                    "monthly_cap": 5000,
                }
            ],
            "benefits": [],
        },
        {
            "card_id": "card-axis-rupay",
            "issuer": "Axis Bank",
            "card_name": "IndianOil RuPay Credit Card",
            "official_url": "https://www.axisbank.com/indianoil-rupay",
            "completeness": 0.85,
            "joining_fee": 500,
            "annual_fee": 500,
            "fuel_surcharge_waiver_pct": 1.0,
            "upi_enabled": True,
            "card_network": ["RuPay"],
            "card_category": ["fuel"],
            "rewards": [],
            "benefits": [],
        },
        {
            "card_id": "card-au-ixigo",
            "issuer": "AU Small Finance Bank",
            "card_name": "ixigo AU Credit Card",
            "official_url": "https://www.aubank.in/ixigo",
            "completeness": 0.84,
            "joining_fee": 0,
            "annual_fee": 0,
            "forex_markup_pct": 0.0,
            "domestic_lounge_visits": 8,
            "international_lounge_visits": 1,
            "card_network": ["RuPay"],
            "card_category": ["travel"],
            "rewards": [],
            "benefits": [],
        },
        {
            "card_id": "card-amex-biz",
            "issuer": "American Express",
            "card_name": "Business Platinum Card",
            "official_url": "https://www.americanexpress.com/in/business",
            "completeness": 0.80,
            "joining_fee": None,
            "annual_fee": None,
            "forex_markup_pct": None,
            "card_network": ["American Express"],
            "card_category": ["business"],
            "rewards": [],
            "benefits": [],
        },
        {
            "card_id": "card-idfc-wealth",
            "issuer": "IDFC FIRST Bank",
            "card_name": "FIRST Wealth Credit Card",
            "official_url": "https://www.idfcfirstbank.com/wealth",
            "completeness": 0.82,
            "joining_fee": 0,
            "annual_fee": 0,
            "forex_markup_pct": 1.5,
            "domestic_lounge_visits": 4,
            "card_network": ["Visa"],
            "card_category": ["lifestyle"],
            "rewards": [],
            "benefits": [],
        },
        # Second card from HDFC with lower completeness to verify distinct-issuer selection
        {
            "card_id": "card-hdfc-secondary",
            "issuer": "HDFC Bank",
            "card_name": "Freedom Credit Card",
            "completeness": 0.30,
            "joining_fee": 500,
            "annual_fee": 500,
            "card_network": ["Visa"],
            "card_category": [],
            "rewards": [],
            "benefits": [],
        },
    ]


class TestSeoGenerator(unittest.TestCase):
    def test_slugify(self) -> None:
        self.assertEqual(slugify("HDFC Bank Infinia Metal™ Credit Card"), "hdfc-bank-infinia-metal-credit-card")
        self.assertEqual(slugify("  RuPay / UPI & Fuel+ Card!  "), "rupay-upi-fuel-card")
        self.assertEqual(slugify("Café Crème"), "cafe-creme")
        self.assertEqual(slugify(""), "")

    def test_build_card_slugs_handles_collisions(self) -> None:
        cards = [
            {"card_id": "aaa11111", "issuer": "Axis Bank", "card_name": "My Zone"},
            {"card_id": "bbb22222", "issuer": "Axis Bank", "card_name": "My Zone"},
        ]
        slugs = build_card_slugs(cards)
        self.assertEqual(len(set(slugs.values())), 2)
        self.assertEqual(slugs["aaa11111"], "axis-bank-my-zone")
        self.assertEqual(slugs["bbb22222"], "axis-bank-my-zone-bbb22222")

    def test_generate_seo_site_end_to_end(self) -> None:
        cards = _sample_cards()
        base_url = "https://example.github.io/cards"

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            summary = generate_seo_site(cards, out_dir, base_url=base_url)

            # 1. Card pages generated for every card
            self.assertEqual(len(summary["card_pages"]), len(cards))
            slug_map = build_card_slugs(cards)

            # Check HDFC Infinia full card page
            infinia_slug = slug_map["card-hdfc-infinia"]
            infinia_path = out_dir / "cards" / infinia_slug / "index.html"
            self.assertTrue(infinia_path.is_file())
            infinia_html = infinia_path.read_text(encoding="utf-8")

            self.assertIn("<title>", infinia_html)
            self.assertIn('name="description"', infinia_html)
            self.assertIn(f'rel="canonical" href="{base_url}/cards/{infinia_slug}/"', infinia_html)
            self.assertIn('property="og:title"', infinia_html)
            self.assertIn('property="og:description"', infinia_html)
            self.assertIn('href="../../#card/card-hdfc-infinia"', infinia_html)
            self.assertIn("₹12,500", infinia_html)
            self.assertIn("₹1,000,000", infinia_html)
            self.assertIn("2%", infinia_html)
            self.assertIn("43.2% p.a.", infinia_html)
            self.assertIn("12 / year", infinia_html)
            self.assertIn("All retail spends", infinia_html)
            self.assertIn("By invite only", infinia_html)
            self.assertIn("Unlimited Priority Pass lounge access", infinia_html)
            self.assertIn("https://www.hdfcbank.com/infinia", infinia_html)

            infinia_ld = _extract_json_ld(infinia_html)
            self.assertEqual(infinia_ld["@context"], "https://schema.org")
            self.assertEqual(infinia_ld["@type"], "FinancialProduct")
            self.assertEqual(infinia_ld["provider"]["name"], "HDFC Bank")
            self.assertEqual(infinia_ld["offers"]["price"], 12500.0)
            self.assertEqual(infinia_ld["annualPercentageRate"], 43.2)

            # Check unknown financial values are NEVER guessed as 0/Free
            amex_slug = slug_map["card-amex-biz"]
            amex_html = (out_dir / "cards" / amex_slug / "index.html").read_text(encoding="utf-8")
            self.assertIn("Not disclosed", amex_html)
            self.assertNotIn("₹0 (Free)", amex_html)
            amex_ld = _extract_json_ld(amex_html)
            self.assertEqual(amex_ld["@type"], "FinancialProduct")
            self.assertNotIn("offers", amex_ld)

            # 2. All 8 category pages generated with accurate membership
            self.assertEqual(len(summary["category_pages"]), len(CATEGORY_SPECS))
            expected_category_members = {
                "lifetime-free": ["Amazon Pay Credit Card", "ixigo AU Credit Card", "FIRST Wealth Credit Card"],
                "rupay-upi": ["IndianOil RuPay Credit Card", "ixigo AU Credit Card"],
                "zero-forex": ["Infinia Metal Credit Card", "ixigo AU Credit Card", "FIRST Wealth Credit Card"],
                "travel-lounge": ["Infinia Metal Credit Card", "ixigo AU Credit Card", "FIRST Wealth Credit Card"],
                "cashback": ["Amazon Pay Credit Card", "Cashback SBI Card"],
                "fuel": ["Infinia Metal Credit Card", "IndianOil RuPay Credit Card"],
                "dining": ["Infinia Metal Credit Card"],
                "business": ["Business Platinum Card"],
            }
            for cat_slug, expected_names in expected_category_members.items():
                cat_path = out_dir / "best" / cat_slug / "index.html"
                self.assertTrue(cat_path.is_file(), f"Missing category page: {cat_slug}")
                cat_html = cat_path.read_text(encoding="utf-8")
                self.assertIn(f'rel="canonical" href="{base_url}/best/{cat_slug}/"', cat_html)
                for name in expected_names:
                    self.assertIn(name, cat_html, f"{name} missing from category {cat_slug}")
                cat_ld = _extract_json_ld(cat_html)
                self.assertEqual(cat_ld["@type"], "ItemList")
                self.assertEqual(cat_ld["numberOfItems"], len(expected_names))
                self.assertEqual(cat_ld["itemListElement"][0]["item"]["@type"], "FinancialProduct")

            # 3. Comparison pages: up to 15 matchups across distinct issuers
            self.assertEqual(len(summary["comparison_pages"]), 15)
            matchups = select_comparison_matchups(cards, slug_map, max_matchups=15)
            self.assertEqual(len(matchups), 15)
            for card_a, card_b, comp_slug in matchups:
                self.assertNotEqual(card_a["issuer"], card_b["issuer"])
                comp_path = out_dir / "compare" / comp_slug / "index.html"
                self.assertTrue(comp_path.is_file())

            first_comp_html = summary["comparison_pages"][0].read_text(encoding="utf-8")
            comp_ld = _extract_json_ld(first_comp_html)
            self.assertEqual(comp_ld["@type"], "WebPage")
            items = comp_ld["mainEntity"]["itemListElement"]
            self.assertEqual(len(items), 2)
            self.assertEqual(items[0]["item"]["@type"], "FinancialProduct")
            self.assertEqual(items[1]["item"]["@type"], "FinancialProduct")

            # 4. sitemap.xml & robots.txt
            sitemap_path = out_dir / "sitemap.xml"
            robots_path = out_dir / "robots.txt"
            self.assertTrue(sitemap_path.is_file())
            self.assertTrue(robots_path.is_file())

            root = ET.fromstring(sitemap_path.read_text(encoding="utf-8"))
            ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
            locs = [el.text for el in root.findall("sm:url/sm:loc", ns)]
            expected_total = 1 + len(cards) + len(CATEGORY_SPECS) + len(matchups)
            self.assertEqual(len(locs), expected_total)
            self.assertEqual(len(set(locs)), expected_total)
            self.assertIn(f"{base_url}/", locs)
            self.assertIn(f"{base_url}/cards/{infinia_slug}/", locs)
            self.assertIn(f"{base_url}/best/lifetime-free/", locs)

            robots_text = robots_path.read_text(encoding="utf-8")
            self.assertIn(f"Sitemap: {base_url}/sitemap.xml", robots_text)

    def test_cli_entrypoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            input_file = tmp_path / "cards.json"
            out_dir = tmp_path / "site"
            input_file.write_text(json.dumps(_sample_cards()[:3]), encoding="utf-8")

            rc = main([
                "--input", str(input_file),
                "--output", str(out_dir),
                "--base-url", "https://example.org/cc",
            ])
            self.assertEqual(rc, 0)
            self.assertTrue((out_dir / "sitemap.xml").is_file())
            self.assertTrue((out_dir / "robots.txt").is_file())
            self.assertTrue((out_dir / "best" / "cashback" / "index.html").is_file())


if __name__ == "__main__":
    unittest.main()
