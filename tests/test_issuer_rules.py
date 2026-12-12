import unittest

from extractors.catalog_rules import rules_for
from pipeline.enrichment import enrich
from pipeline.evidence import parse


class IssuerRulesTests(unittest.TestCase):
    def test_hsbc_prose_fees_eligibility_and_pdf_conflict(self):
        lines = [
            "The joining fee for the Live+ Credit Card is INR 999.",
            "Applicants must have a minimum income of INR 400,000 per year for salaried individuals "
            "or INR 600,000 per year for self-employed individuals.",
            "Applicants must be aged between 21 to 65 years old for salaried individuals.",
        ]
        payload, warnings = parse(lines)
        warnings.extend(enrich(payload, lines, "https://www.hsbc.bank.in/credit-cards/products/live-plus/"))
        issues = rules_for("HSBC").apply(
            payload,
            lines,
            source={"issuer": "HSBC", "card_name": "Live+ Card"},
            warnings=warnings,
            terms_lines=["Annual fee: INR 999", "Joining fee: INR 1,499"],
            terms_url="https://www.hsbc.bank.in/docs/live-plus.pdf",
        )
        self.assertEqual(payload["joining_fee"], 999.0)
        self.assertEqual(payload["annual_fee"], 999.0)
        self.assertEqual(payload["field_sources"]["annual_fee"], "https://www.hsbc.bank.in/docs/live-plus.pdf")
        self.assertIn("HTML/PDF conflict: joining_fee", issues)
        self.assertEqual(len(payload["eligibility_rules"]), 2)
        self.assertEqual(payload["eligibility_rules"][0]["minimum_annual_income"], 400000)

    def test_idfc_first_gaj_faq_sentence_resolves_conflict(self):
        lines = [
            "Joining fee: ₹12,500",
            "The Gaj: Credit Card comes with a Joining Fee of ₹12,500 + GST and an Annual Fee "
            "(applicable from second card anniversary year) of ₹12,500 + GST.",
            "Annual fee: ₹0",
        ]
        payload, warnings = parse(lines)
        issues = rules_for("IDFC FIRST Bank").apply(
            payload,
            lines,
            source={"issuer": "IDFC FIRST Bank", "card_name": "Gaj: Credit Card"},
            warnings=warnings,
        )
        self.assertEqual(issues, [])
        self.assertEqual((payload["joining_fee"], payload["annual_fee"]), (12500.0, 12500.0))

    def test_sbi_cashback_table_and_fee_schedule(self):
        lines = ["Cashback SBI Card"]
        payload, warnings = parse(lines)
        fee_schedule = (
            ["Cashback SBI Card 999 999", "SimplyCLICK SBI Card 499 499"],
            "https://www.sbicard.com/schedule",
            "abc123hash",
            "html",
        )
        issues = rules_for("SBI Card").apply(
            payload,
            lines,
            source={"issuer": "SBI Card", "card_name": "Cashback SBI Card"},
            warnings=warnings,
            terms_lines=["Online 5% ₹2,000", "Offline (POS at Merchant Outlets) 1% ₹2,000"],
            terms_url="https://www.sbicard.com/docs/cashback.pdf",
            fee_schedule=fee_schedule,
        )
        self.assertEqual(issues, [])
        self.assertEqual((payload["joining_fee"], payload["annual_fee"]), (999, 999))
        self.assertEqual(len(payload["rewards"]), 2)
        self.assertEqual(payload["fee_schedule"]["content_hash"], "abc123hash")

    def test_sbi_missing_pdf_layout_flags_when_no_schedule(self):
        payload, warnings = parse(["Cashback SBI Card"])
        issues = rules_for("SBI Card").apply(
            payload,
            ["Cashback SBI Card"],
            source={"issuer": "SBI Card", "card_name": "Cashback SBI Card"},
            warnings=warnings,
            terms_lines=["Unstructured marketing brochure without table"],
            terms_url="https://www.sbicard.com/docs/cashback.pdf",
        )
        self.assertIn("cashback PDF layout requires review", issues)

    def test_hdfc_infinia_metal_faq_resolves_legacy_plastic_fee_conflict(self):
        lines = [
            "Joining Fee: ₹12,500 plus Applicable Taxes",
            "Renewal Fee: ₹12,500 plus Applicable Taxes",
            "Joining Fee: ₹10,000 plus Applicable Taxes",
            "Renewal Fee: ₹10,000 plus Applicable Taxes",
            "No, the Infinia Metal Credit Card is not free. There is a joining fee of ₹12,500 plus applicable taxes and an annual renewal fee of ₹12,500 plus applicable taxes.",
        ]
        payload, warnings = parse(lines)
        issues = rules_for("HDFC Bank").apply(
            payload,
            lines,
            source={"issuer": "HDFC Bank", "card_name": "Infinia Metal Edition Credit Card"},
            warnings=warnings,
        )
        self.assertEqual(issues, [])
        self.assertEqual((payload["joining_fee"], payload["annual_fee"]), (12500.0, 12500.0))

    def test_au_bank_prose_fee_and_fee_options(self):
        lines = [
            "The joining fee is ₹1,999 when you take out a new card.",
            "The annual renewal fee is ₹1,999 / Nil on spend milestone.",
        ]
        payload, warnings = parse(lines)
        issues = rules_for("AU Small Finance Bank").apply(
            payload,
            lines,
            source={"issuer": "AU Small Finance Bank", "card_name": "Zenith+ Credit Card"},
            warnings=warnings,
        )
        self.assertEqual(issues, [])
        self.assertEqual(payload["joining_fee"], 1999.0)
        self.assertEqual(len(payload["fee_options"]), 1)

    def test_hdfc_membership_fee_with_annual_context_resolves_cleanly(self):
        lines = [
            "Diners Club Privilege Credit Card",
            "Membership Fee: ₹1,000 + applicable taxes",
            "Spend ₹3,00,000 in an anniversary year for annual renewal waiver",
        ]
        payload, warnings = parse(lines)
        issues = rules_for("HDFC Bank").apply(
            payload,
            lines,
            source={"issuer": "HDFC Bank", "card_name": "Diners Club Privilege Credit Card"},
            warnings=warnings,
        )
        self.assertEqual(issues, [])
        self.assertEqual((payload["joining_fee"], payload["annual_fee"]), (1000.0, 1000.0))

    def test_amex_first_year_and_second_year_fee_rules(self):
        lines = [
            "American Express Gold Card",
            "First Year fee : Rs. 1,000 plus applicable taxes",
            "Second Year onwards : Rs. 4,500 plus applicable taxes",
        ]
        payload, warnings = parse(lines)
        issues = rules_for("American Express").apply(
            payload,
            lines,
            source={"issuer": "American Express", "card_name": "American Express Gold Card"},
            warnings=warnings,
        )
        self.assertEqual(issues, [])
        self.assertEqual((payload["joining_fee"], payload["annual_fee"]), (1000.0, 4500.0))
