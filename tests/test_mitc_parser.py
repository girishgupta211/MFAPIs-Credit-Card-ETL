import unittest

from pipeline.mitc_parser import enrich_from_terms_links, extract_mitc_fields


class StubCollector:
    def __init__(self, responses, archives=None):
        self.responses = responses
        self.archives = archives or {}
        self.fetched_urls = []

    def fetch(self, url):
        self.fetched_urls.append(url)
        item = self.responses[url]
        if isinstance(item, Exception):
            raise item
        return item

    def archive_path(self, content_hash):
        return self.archives.get(content_hash)


class MitcParserTests(unittest.TestCase):
    def test_extracts_all_mitc_and_backfill_fields_with_evidence_and_sources(self):
        source_url = "https://www.hdfcbank.com/content/dam/mitc-kfs.pdf"
        lines = [
            "Joining fee: ₹1,000 + GST",
            "Annual fee: ₹1,000 + GST",
            "Annual fee waived if annual spends exceed ₹2,00,000 in the previous year.",
            "Foreign currency markup fee: 3.5% on international transactions.",
            "Finance charges / Interest rate: 3.6% per month (43.2% per annum).",
            "Late payment fee: ₹1,300 for statement balance above ₹50,000.",
            "Cash advance fee: 2.5% or ₹500 whichever is higher.",
            "Rent, wallet load, fuel and government transactions are excluded from earning reward points.",
            "Spend ₹50,000 in the previous calendar quarter for complimentary domestic lounge access.",
            "Overlimit fee: 2.5% of overlimit amount (minimum ₹550).",
            "Reward redemption fee: ₹99 + GST per redemption request.",
        ]
        payload = {}
        warnings = extract_mitc_fields(payload, lines, source_url=source_url)

        self.assertEqual(warnings, [])
        self.assertEqual(payload["joining_fee"], 1000.0)
        self.assertEqual(payload["annual_fee"], 1000.0)
        self.assertEqual(payload["annual_fee_waiver_spend"], 200000.0)
        self.assertEqual(payload["forex_markup_pct"], 3.5)
        self.assertEqual(payload["interest_rate_monthly_pct"], 3.6)
        self.assertEqual(payload["interest_rate_annual_pct"], 43.2)
        self.assertEqual(
            payload["late_payment_fee"],
            "Late payment fee: ₹1,300 for statement balance above ₹50,000.",
        )
        self.assertEqual(
            payload["cash_advance_fee"],
            "Cash advance fee: 2.5% or ₹500 whichever is higher.",
        )
        self.assertEqual(payload["reward_exclusions"], ["fuel", "government", "rent", "wallet"])
        self.assertEqual(
            payload["lounge_spend_requirement"],
            "Spend ₹50,000 in the previous calendar quarter for complimentary domestic lounge access.",
        )
        self.assertEqual(
            payload["overlimit_fee"],
            "Overlimit fee: 2.5% of overlimit amount (minimum ₹550).",
        )
        self.assertEqual(payload["reward_redemption_fee"], 99.0)

        expected_fields = (
            "joining_fee",
            "annual_fee",
            "annual_fee_waiver_spend",
            "forex_markup_pct",
            "interest_rate_monthly_pct",
            "interest_rate_annual_pct",
            "late_payment_fee",
            "cash_advance_fee",
            "reward_exclusions",
            "lounge_spend_requirement",
            "overlimit_fee",
            "reward_redemption_fee",
        )
        for field in expected_fields:
            self.assertIn(field, payload["evidence"], f"missing evidence for {field}")
            self.assertTrue(payload["evidence"][field], f"empty evidence for {field}")
            self.assertEqual(payload["field_sources"][field], source_url)

    def test_reward_redemption_fee_nil_free_and_no_guessing(self):
        url = "https://www.icicibank.com/mitc.pdf"

        payload_nil = {}
        extract_mitc_fields(payload_nil, ["Reward redemption fee: Nil"], source_url=url)
        self.assertEqual(payload_nil["reward_redemption_fee"], 0.0)
        self.assertEqual(payload_nil["evidence"]["reward_redemption_fee"], ["Reward redemption fee: Nil"])
        self.assertEqual(payload_nil["field_sources"]["reward_redemption_fee"], url)

        payload_free = {}
        extract_mitc_fields(payload_free, ["Rewards redemption charge: Free"], source_url=url)
        self.assertEqual(payload_free["reward_redemption_fee"], 0.0)

        payload_unknown = {}
        extract_mitc_fields(
            payload_unknown,
            ["Reward redemption fee is applicable as per bank schedule."],
            source_url=url,
        )
        self.assertNotIn("reward_redemption_fee", payload_unknown)

    def test_conservative_extraction_ignores_non_matching_lines(self):
        lines = [
            "Enjoy 8 complimentary domestic airport lounge visits per year.",
            "How much do I need to spend for lounge access?",
            "Over-limit facility allows you to spend up to 10% above your credit limit.",
            "Overlimit fee applies as per bank policy.",
            "1 Reward Point = ₹0.25 on statement credit redemption.",
        ]
        payload = {}
        warnings = extract_mitc_fields(payload, lines, source_url="https://www.axisbank.com/kfs.pdf")
        self.assertEqual(warnings, [])
        self.assertNotIn("lounge_spend_requirement", payload)
        self.assertNotIn("overlimit_fee", payload)
        self.assertNotIn("reward_redemption_fee", payload)

    def test_preserves_existing_values_and_reports_only_fee_conflicts(self):
        html_url = "https://www.sbi.co.in/cards/prime"
        pdf_url = "https://www.sbi.co.in/docs/prime-mitc.pdf"
        payload = {
            "joining_fee": 2999.0,
            "annual_fee": 2999.0,
            "forex_markup_pct": 3.5,
            "annual_fee_waiver_spend": 300000.0,
            "reward_exclusions": ["fuel"],
            "overlimit_fee": "Existing HTML overlimit fee: ₹600",
            "evidence": {"joining_fee": ["Joining fee: ₹2,999"]},
            "field_sources": {
                "joining_fee": html_url,
                "annual_fee": html_url,
                "forex_markup_pct": html_url,
            },
        }
        lines = [
            "Joining fee: ₹1,999 + GST",
            "Annual fee: ₹2,499 + GST",
            "Foreign currency markup fee: 2.0%",
            "Annual fee waived on annual spends of ₹2,00,000.",
            "Rent and wallet transactions are excluded from reward points.",
            "Overlimit fee: 2.5% or ₹500 whichever is higher.",
            "Reward redemption fee: ₹99 + GST",
        ]
        warnings = extract_mitc_fields(payload, lines, source_url=pdf_url)

        self.assertEqual(
            warnings,
            ["HTML/PDF conflict: joining_fee", "HTML/PDF conflict: annual_fee"],
        )
        # Existing values must not be overwritten
        self.assertEqual(payload["joining_fee"], 2999.0)
        self.assertEqual(payload["annual_fee"], 2999.0)
        self.assertEqual(payload["forex_markup_pct"], 3.5)
        self.assertEqual(payload["annual_fee_waiver_spend"], 300000.0)
        self.assertEqual(payload["reward_exclusions"], ["fuel"])
        self.assertEqual(payload["overlimit_fee"], "Existing HTML overlimit fee: ₹600")
        self.assertEqual(payload["field_sources"]["joining_fee"], html_url)
        self.assertEqual(payload["field_sources"]["forex_markup_pct"], html_url)
        # Missing fields are still filled from PDF
        self.assertEqual(payload["reward_redemption_fee"], 99.0)
        self.assertEqual(payload["field_sources"]["reward_redemption_fee"], pdf_url)

    def test_matching_fees_do_not_raise_conflict_warning(self):
        payload = {"joining_fee": 0, "annual_fee": 500.0}
        lines = [
            "Joining fee: Nil",
            "Annual fee: ₹500 + GST",
        ]
        warnings = extract_mitc_fields(payload, lines, source_url="https://www.bank.in/mitc.pdf")
        self.assertEqual(warnings, [])

    def test_enrich_from_terms_links_filters_caps_handles_errors_and_records_docs(self):
        pdf1 = "https://www.bank.in/docs/kfs.PDF?v=2"
        pdf2 = "https://www.bank.in/docs/mitc.pdf?lang=en"
        pdf3 = "https://www.bank.in/docs/extra.pdf"
        collector = StubCollector(
            responses={
                pdf1: ValueError("source HTTP 404"),
                pdf2: (
                    [
                        "Annual fee: ₹999 + GST",
                        "Overlimit fee: 2.5% of overlimit amount (min ₹500).",
                        "Reward redemption fee: ₹99",
                        "Spend ₹50,000 in the previous calendar quarter for complimentary domestic lounge access.",
                    ],
                    "hash-pdf2",
                    "pdf",
                ),
                pdf3: (["Joining fee: ₹500"], "hash-pdf3", "pdf"),
            },
            archives={"hash-pdf2": "/tmp/archive/hash-pdf2.pdf"},
        )
        payload = {
            "annual_fee": 500.0,
            "terms_links": [
                "http://www.bank.in/docs/insecure.pdf",
                "https://www.bank.in/terms-and-conditions",
                pdf1,
                pdf2,
                pdf3,
            ],
        }

        warnings = enrich_from_terms_links(payload, collector, max_pdfs=2)

        # Only the first two valid HTTPS .pdf URLs should be fetched (respecting max_pdfs=2)
        self.assertEqual(collector.fetched_urls, [pdf1, pdf2])
        # Conflict from pdf2 is returned without overwriting annual_fee
        self.assertEqual(warnings, ["HTML/PDF conflict: annual_fee"])
        self.assertEqual(payload["annual_fee"], 500.0)
        # Fields from pdf2 are extracted with provenance
        self.assertEqual(payload["reward_redemption_fee"], 99.0)
        self.assertEqual(
            payload["overlimit_fee"],
            "Overlimit fee: 2.5% of overlimit amount (min ₹500).",
        )
        self.assertEqual(
            payload["lounge_spend_requirement"],
            "Spend ₹50,000 in the previous calendar quarter for complimentary domestic lounge access.",
        )
        self.assertEqual(payload["field_sources"]["reward_redemption_fee"], pdf2)
        # Only successfully fetched PDF is recorded in mitc_documents
        self.assertEqual(
            payload["mitc_documents"],
            [
                {
                    "source_url": pdf2,
                    "content_hash": "hash-pdf2",
                    "archive_path": "/tmp/archive/hash-pdf2.pdf",
                }
            ],
        )


if __name__ == "__main__":
    unittest.main()
