import unittest

from pipeline.enrichment import enrich
from pipeline.evidence import parse


class DecisionFieldsTests(unittest.TestCase):
    def test_extracts_all_applicant_decision_fields_with_evidence(self):
        lines = [
            "Joining fee: ₹1,000 + GST",
            "Annual fee: ₹1,000 + GST",
            "Annual fee waived if annual spends exceed ₹2,00,000 in the previous year.",
            "Low foreign currency markup fee of 2% on international transactions.",
            "Interest rate: 3.5% per month (42% per annum) on revolving credit.",
            "1% fuel surcharge waiver on fuel transactions up to ₹250 per statement cycle.",
            "Enjoy 8 complimentary domestic airport lounge visits and 4 complimentary international airport lounge visits per year.",
            "1 Reward Point = ₹0.25 on statement credit redemption.",
            "Welcome benefit: 2,000 bonus reward points on first spend within 30 days.",
            "Milestone benefit: ₹1,500 flight voucher on annual spends of ₹3,00,000.",
            "Free add-on cards for family members.",
            "Link your RuPay Credit Card to UPI for instant merchant UPI payments.",
            "Cash advance fee: 2.5% or ₹500 whichever is higher.",
            "Late payment fee: ₹1,200 for outstanding above ₹50,000.",
            "Rent, wallet load, fuel and government spends are excluded from reward points.",
        ]
        payload, issues = parse(lines)
        issues.extend(
            enrich(
                payload,
                lines,
                "https://www.hdfc.bank.in/credit-cards/rupay-travel-card",
                card_name="HDFC RuPay Travel Credit Card",
            )
        )
        self.assertEqual(issues, [])
        self.assertIn("RuPay", payload["card_network"])
        self.assertIn("travel", payload["card_category"])
        self.assertTrue(payload["upi_enabled"])
        self.assertEqual(payload["annual_fee_waiver_spend"], 200000.0)
        self.assertEqual(payload["forex_markup_pct"], 2.0)
        self.assertEqual(payload["interest_rate_monthly_pct"], 3.5)
        self.assertEqual(payload["interest_rate_annual_pct"], 42.0)
        self.assertEqual(payload["fuel_surcharge_waiver_pct"], 1.0)
        self.assertEqual(payload["fuel_surcharge_waiver_cap"], 250.0)
        self.assertEqual(payload["domestic_lounge_visits"], 8)
        self.assertEqual(payload["international_lounge_visits"], 4)
        self.assertEqual(payload["reward_point_value_inr"], 0.25)
        self.assertEqual(payload["addon_card_fee"], 0.0)
        self.assertEqual(len(payload["welcome_benefits"]), 1)
        self.assertEqual(len(payload["milestone_benefits"]), 1)
        self.assertIn("cash_advance_fee", payload)
        self.assertIn("late_payment_fee", payload)
        self.assertEqual(payload["reward_exclusions"], ["fuel", "government", "rent", "wallet"])
        self.assertIn("annual_fee_waiver_spend", payload["evidence"])
        self.assertIn("forex_markup_pct", payload["evidence"])
