"""Comprehensive unit tests for deep financial extraction and new Indian issuer rules."""
import unittest

from extractors.catalog_rules import (
    AxisBankRules,
    IciciRules,
    KotakRules,
    RblBankRules,
    rules_for,
)
from pipeline.decision_fields import extract_decision_fields
from pipeline.enrichment import enrich
from pipeline.evidence import parse


class EligibilityExtractionTests(unittest.TestCase):
    def test_monthly_income_patterns_and_evidence(self):
        cases = [
            ("Net Monthly Income > ₹25,000", 25000.0),
            ("Monthly Income: Rs. 1,00,000", 100000.0),
            ("Minimum monthly salary of ₹35,000", 35000.0),
            ("Gross Monthly Income of INR 50,000", 50000.0),
            ("Monthly salary >= ₹25,000", 25000.0),
        ]
        for line, expected in cases:
            with self.subTest(line=line):
                payload, _ = parse([line])
                extract_decision_fields(payload, [line])
                self.assertEqual(payload["minimum_monthly_salary"], expected)
                self.assertIn(line, payload["evidence"]["minimum_monthly_salary"])

    def test_annual_income_and_itr_lakh_patterns(self):
        cases = [
            ("ITR > ₹6 Lakhs per annum", 600000.0),
            ("Annual income of ₹12 lakh", 1200000.0),
            ("Minimum Annual Income: ₹6,00,000", 600000.0),
            ("Gross Annual Income >= Rs. 18 Lakhs", 1800000.0),
            ("ITR of Rs 6,00,000 p.a.", 600000.0),
            ("Personal Annual Income of INR 4.5 Lacs and above.", 450000.0),
        ]
        for line, expected in cases:
            with self.subTest(line=line):
                payload, _ = parse([line])
                extract_decision_fields(payload, [line])
                self.assertEqual(payload["minimum_annual_income"], expected)
                self.assertIn(line, payload["evidence"]["minimum_annual_income"])

    def test_age_patterns_and_structured_employment_bands(self):
        range_cases = [
            ("Age: 21 to 60 years", 21, 60),
            ("Aged between 21 and 65 years", 21, 65),
            ("21 - 65 yrs", 21, 65),
            ("Salaried: Min 21 yrs, Max 60 yrs", 21, 60),
            ("Primary Cardholder should be 18-70 years of age", 18, 70),
        ]
        for line, exp_min, exp_max in range_cases:
            with self.subTest(line=line):
                payload, _ = parse([line])
                extract_decision_fields(payload, [line])
                self.assertEqual(payload["minimum_age"], exp_min)
                self.assertEqual(payload["maximum_age"], exp_max)
                self.assertIn(line, payload["evidence"]["minimum_age"])
                self.assertIn(line, payload["evidence"]["maximum_age"])

        # Individual min / max age lines
        lines = ["Minimum age: 21 years", "Maximum age: 70 years"]
        payload, _ = parse(lines)
        extract_decision_fields(payload, lines)
        self.assertEqual(payload["minimum_age"], 21)
        self.assertEqual(payload["maximum_age"], 70)

        # Structured salaried & self-employed bands with scalars populated only when None
        band_lines = [
            "Salaried: Net Monthly Income > ₹35,000; Min 21 yrs, Max 60 yrs",
            "Self-Employed: ITR > ₹6 Lakhs per annum; Age: 21 to 65 years",
        ]
        band_payload, _ = parse(band_lines)
        extract_decision_fields(band_payload, band_lines)
        self.assertEqual(band_payload["minimum_monthly_salary"], 35000.0)
        self.assertEqual(band_payload["minimum_annual_income"], 600000.0)
        self.assertEqual(band_payload["minimum_age"], 21)
        self.assertEqual(band_payload["maximum_age"], 60)
        # Dual-band card must not restrict scalar employment_type to a single type
        self.assertIsNone(band_payload["employment_type"])
        rules_by_type = {r["employment_type"]: r for r in band_payload["eligibility_rules"]}
        self.assertEqual(set(rules_by_type), {"salaried", "self-employed"})
        self.assertEqual(rules_by_type["salaried"]["minimum_monthly_salary"], 35000.0)
        self.assertEqual(rules_by_type["salaried"]["maximum_age"], 60)
        self.assertEqual(rules_by_type["self-employed"]["minimum_annual_income"], 600000.0)
        self.assertEqual(rules_by_type["self-employed"]["maximum_age"], 65)
        self.assertIn("eligibility_rules", band_payload["evidence"])

        # Single-band salaried card sets employment_type scalar cleanly
        sal_payload, _ = parse(["Salaried: Min 21 yrs, Max 60 yrs"])
        extract_decision_fields(sal_payload, ["Salaried: Min 21 yrs, Max 60 yrs"])
        self.assertEqual(sal_payload["employment_type"], "salaried")
        self.assertIn("Salaried: Min 21 yrs, Max 60 yrs", sal_payload["evidence"]["employment_type"])

    def test_sanity_rejects_impossible_eligibility_values(self):
        bad_lines = [
            "Net Monthly Income > ₹500",
            "Gross Monthly Income of INR 90,00,000",
            "ITR > ₹50,000 per annum",
            "Annual income of ₹99,00,00,000",
            "Age: 10 to 90 years",
            "Age: 65 to 21 years",
            "Minimum age: 14 years",
            "Maximum age: 110 years",
            "Monthly salary: INR -25,000",
            "What is the minimum monthly salary of ₹25,000?",
        ]
        payload, _ = parse(bad_lines)
        # Clear any parse()-side invalid age capture to verify decision_fields rejects them
        payload.update(
            minimum_monthly_salary=None,
            minimum_annual_income=None,
            minimum_age=None,
            maximum_age=None,
        )
        extract_decision_fields(payload, bad_lines)
        self.assertIsNone(payload["minimum_monthly_salary"])
        self.assertIsNone(payload["minimum_annual_income"])
        self.assertIsNone(payload["minimum_age"])
        self.assertIsNone(payload["maximum_age"])


class LoungeExtractionTests(unittest.TestCase):
    def test_annual_quarterly_monthly_and_combined_lounge_counts(self):
        cases = [
            ("8 complimentary domestic airport lounge visits per year", 8, None),
            ("Up to 12 domestic lounge access in a year", 12, None),
            ("6 complimentary international lounge visits per calendar year", None, 6),
            ("2 complimentary domestic lounge visits per calendar quarter", 8, None),
            ("4 domestic airport lounge visits per quarter", 16, None),
            ("1 domestic lounge visit per month", 12, None),
            ("2 International airport lounge access per calendar quarter", None, 8),
            ("8 domestic and 6 international airport lounge visits per year", 8, 6),
            ("2 domestic and 1 international airport lounge visits per quarter", 8, 4),
            (
                "2 complimentary domestic lounge visits per calendar quarter and 4 international lounge visits per year",
                8,
                4,
            ),
            ("Unwind in comfort with 16 complimentary domestic lounge accesses annually (4 per quarter)", 16, None),
        ]
        for line, exp_dom, exp_intl in cases:
            with self.subTest(line=line):
                payload, _ = parse([line])
                extract_decision_fields(payload, [line])
                self.assertEqual(payload.get("domestic_lounge_visits"), exp_dom)
                self.assertEqual(payload.get("international_lounge_visits"), exp_intl)
                if exp_dom is not None:
                    self.assertIn(line, payload["evidence"]["domestic_lounge_visits"])
                if exp_intl is not None:
                    self.assertIn(line, payload["evidence"]["international_lounge_visits"])

    def test_unlimited_lounge_records_in_benefits_without_fake_integer(self):
        line = "Unlimited complimentary domestic and international airport lounge access for primary cardholders."
        payload, _ = parse([line])
        extract_decision_fields(payload, [line])
        self.assertIsNone(payload.get("domestic_lounge_visits"))
        self.assertIsNone(payload.get("international_lounge_visits"))
        self.assertTrue(
            any(
                b.get("benefit_type") == "lounge"
                and b.get("frequency") == "unlimited"
                and b.get("benefit_description") == line
                for b in payload["benefits"]
            )
        )
        self.assertIn(line, payload["evidence"]["benefits"])
        self.assertIn("travel", payload["card_category"])

    def test_lounge_spend_requirements_extracted_and_noise_rejected(self):
        spend_lines = [
            "Domestic lounge access: Spend ₹50,000 in the previous calendar quarter to unlock 2 complimentary visits.",
            "Enjoy 2 complimentary domestic lounge visits per calendar quarter on minimum spend of Rs. 75,000 in preceding quarter.",
            "Complimentary domestic airport lounge access on spending Rs. 20,000 in a calendar month.",
        ]
        for line in spend_lines:
            with self.subTest(line=line):
                payload, _ = parse([line])
                extract_decision_fields(payload, [line])
                self.assertEqual(payload["lounge_spend_requirement"], line)
                self.assertIn(line, payload["evidence"]["lounge_spend_requirement"])

        # Annual count with quarterly spend trigger must NOT multiply 8 by 4
        annual_with_q_spend = (
            "Enjoy 8 complimentary domestic airport lounge visits per year upon spending ₹50,000 in the previous calendar quarter."
        )
        p_combo, _ = parse([annual_with_q_spend])
        extract_decision_fields(p_combo, [annual_with_q_spend])
        self.assertEqual(p_combo["domestic_lounge_visits"], 8)
        self.assertEqual(p_combo["lounge_spend_requirement"], annual_with_q_spend)

        # Tiny lounge validation fees and FAQ questions must NOT populate lounge_spend_requirement
        noise = [
            "Visit validation charges of ₹2 would be charged at the lounge.",
            "How much do I need to spend in a quarter for lounge access?",
        ]
        p_noise, _ = parse(noise)
        extract_decision_fields(p_noise, noise)
        self.assertIsNone(p_noise.get("lounge_spend_requirement"))


class LifetimeFreeAndZeroForexTests(unittest.TestCase):
    def test_explicit_lifetime_free_sets_zero_with_evidence(self):
        for line in (
            "Lifetime Free Credit Card",
            "Enjoy a Free for life credit card with instant rewards.",
            "Zero Joining & Annual Fee",
            "Joining & Annual Fee: Nil",
        ):
            with self.subTest(line=line):
                payload, _ = parse([line])
                extract_decision_fields(payload, [line])
                self.assertEqual(payload["joining_fee"], 0.0)
                self.assertEqual(payload["annual_fee"], 0.0)
                self.assertIn(line, payload["evidence"]["joining_fee"])
                self.assertIn(line, payload["evidence"]["annual_fee"])

    def test_first_year_free_and_waived_on_spend_never_set_annual_fee_zero(self):
        non_ltf_cases = [
            ["First Year Free Credit Card"],
            ["Spend ₹1,00,000 in 90 days to make it lifetime free."],
            ["Annual fee waived on spending ₹2,00,000 in an anniversary year."],
            [
                "Joining Fee: ₹500 + GST",
                "Annual Fee: ₹500 + GST",
                "Enjoy financial freedom with our Lifetime Free Credit Card - no annual fees.",
            ],
            ["Fee schedule applies as per bank terms and conditions."],
        ]
        for lines in non_ltf_cases:
            with self.subTest(lines=lines):
                payload, _ = parse(lines)
                enrich(payload, lines, "https://www.examplebank.in/cards/test", card_name="Test Card")
                self.assertNotEqual(payload["annual_fee"], 0.0)

    def test_zero_forex_and_expanded_forex_and_waiver_and_categories(self):
        for line in (
            "Zero Forex Markup",
            "0% Forex Markup on international transactions",
            "0% Foreign Currency Markup",
            "Zero Foreign Currency Markup on overseas spends",
        ):
            with self.subTest(line=line):
                payload, _ = parse([line])
                extract_decision_fields(payload, [line])
                self.assertEqual(payload["forex_markup_pct"], 0.0)
                self.assertIn(line, payload["evidence"]["forex_markup_pct"])

        for line, expected in (
            ("Foreign currency markup fee of 1.99%", 1.99),
            ("Markup fee: 3.5%", 3.5),
            ("Forex fee @ 2%", 2.0),
        ):
            with self.subTest(line=line):
                payload, _ = parse([line])
                extract_decision_fields(payload, [line])
                self.assertEqual(payload["forex_markup_pct"], expected)
                self.assertIn(line, payload["evidence"]["forex_markup_pct"])

        # Existing non-zero forex must NEVER be overwritten by a zero-forex mention
        p_preserve, _ = parse(["Markup fee: 3.5%", "Zero Forex Markup"])
        extract_decision_fields(p_preserve, ["Markup fee: 3.5%", "Zero Forex Markup"])
        self.assertEqual(p_preserve["forex_markup_pct"], 3.5)

        # Distant non-forex percentage on a long line must not falsely populate forex_markup_pct
        edu_line = (
            "Education transaction | A transaction fee of 1% will be applicable on education payments "
            "made via third-party apps such as CRED, PayTM, Cheq, and Mobikwik. "
            "Note- DCC & International markup fee will be applicable on educational transactions."
        )
        p_edu, _ = parse([edu_line])
        extract_decision_fields(p_edu, [edu_line])
        self.assertIsNone(p_edu.get("forex_markup_pct"))

        # Expanded annual fee waiver phrasings
        for line, expected in (
            ("Annual fee waived on spending ₹2,00,000", 200000.0),
            ("Spend Rs. 1.5 Lakh in an anniversary year for renewal fee waiver", 150000.0),
            ("Renewal fee reversal on annual spends of ₹3 Lakhs", 300000.0),
        ):
            with self.subTest(line=line):
                payload, _ = parse([line])
                extract_decision_fields(payload, [line])
                self.assertEqual(payload["annual_fee_waiver_spend"], expected)
                self.assertIn(line, payload["evidence"]["annual_fee_waiver_spend"])

        # Fuel surcharge waiver cap in anniversary year must NOT trigger annual_fee_waiver_spend
        fuel_cap = (
            "Cardholders get 1% waiver across all petrol pumps in India. "
            "Capped at ₹10,000 in an anniversary year."
        )
        p_fuel, _ = parse([fuel_cap])
        extract_decision_fields(p_fuel, [fuel_cap])
        self.assertIsNone(p_fuel.get("annual_fee_waiver_spend"))

        # Compact monthly + annual interest pair
        apr_line = "Finance Charges - Interest | 3.75% (55.55% annual)"
        p_apr, _ = parse([apr_line])
        extract_decision_fields(p_apr, [apr_line])
        self.assertEqual(p_apr["interest_rate_monthly_pct"], 3.75)
        self.assertEqual(p_apr["interest_rate_annual_pct"], 55.55)

        # Richer card_category detection
        cat_lines = [
            "Link your RuPay Credit Card to UPI for instant merchant UPI payments.",
            "5% cashback on Amazon and Flipkart online shopping",
            "Complimentary golf rounds and concierge services every quarter.",
            "Complimentary movie tickets on BookMyShow every month.",
            "EazyDiner dining discounts up to 25% off.",
            "4 complimentary domestic airport lounge visits per year.",
            "Super-premium metal credit card for business and travel.",
        ]
        p_cat, _ = parse(cat_lines)
        extract_decision_fields(
            p_cat,
            cat_lines,
            source_url="https://www.bank.in/credit-cards/fd-backed-hpcl-card",
            card_name="FD-Backed HPCL Super-Premium Credit Card",
        )
        for expected_cat in (
            "travel",
            "cashback",
            "shopping",
            "dining",
            "fuel",
            "upi",
            "business",
            "secured",
            "entertainment",
            "lifestyle",
            "premium",
        ):
            self.assertIn(expected_cat, p_cat["card_category"])


class NewIssuerRulesTests(unittest.TestCase):
    def test_axis_bank_rules_fees_and_edge_rewards(self):
        self.assertIsInstance(rules_for("Axis Bank"), AxisBankRules)
        lines = [
            "Axis Bank Atlas Credit Card",
            "Joining Fee: ₹5,000 + GST",
            "Annual Fee: ₹5,000 + GST",
            "Earn 5 EDGE Miles per ₹100 spent on travel bookings. 1 EDGE Mile = ₹1.",
            "Transfer EDGE Rewards to airline and hotel loyalty partners.",
        ]
        payload, warnings = parse(lines)
        issues = rules_for("Axis Bank").apply(
            payload,
            lines,
            source={"issuer": "Axis Bank", "card_name": "Axis Bank Atlas Credit Card"},
            warnings=warnings,
        )
        self.assertEqual(issues, [])
        self.assertEqual((payload["joining_fee"], payload["annual_fee"]), (5000.0, 5000.0))
        self.assertEqual(payload["reward_point_value_inr"], 1.0)
        self.assertEqual(len(payload["reward_notes"]), 2)
        self.assertIn("reward_notes", payload["evidence"])

        # First Year Fee: Nil + Renewal Fee: ₹500
        fy_lines = [
            "Axis Bank Neo Credit Card",
            "First Year Fee: Nil",
            "Renewal Fee: ₹500 + GST",
        ]
        p2, w2 = parse(fy_lines)
        iss2 = rules_for("Axis Bank").apply(
            p2,
            fy_lines,
            source={"issuer": "Axis Bank", "card_name": "Axis Bank Neo Credit Card"},
            warnings=w2,
        )
        self.assertEqual(iss2, [])
        self.assertEqual(p2["joining_fee"], 0.0)
        self.assertEqual(p2["annual_fee"], 500.0)
        self.assertIn("First Year Fee: Nil", p2["evidence"]["joining_fee"])
        self.assertIn("Renewal Fee: ₹500 + GST", p2["evidence"]["annual_fee"])

    def test_kotak_rules_fees_waiver_and_variants(self):
        self.assertIsInstance(rules_for("Kotak Mahindra Bank"), KotakRules)
        lines = [
            "Kotak Zen Signature Credit Card",
            "Joining Fee: Nil",
            "Annual Fee: ₹1,500 + GST",
            "Renewal fee waived on annual spend of ₹1,50,000",
        ]
        payload, warnings = parse(lines)
        issues = rules_for("Kotak Mahindra Bank").apply(
            payload,
            lines,
            source={"issuer": "Kotak Mahindra Bank", "card_name": "Kotak Zen Signature Credit Card"},
            warnings=warnings,
        )
        self.assertEqual(issues, [])
        self.assertEqual(payload["joining_fee"], 0.0)
        self.assertEqual(payload["annual_fee"], 1500.0)
        self.assertEqual(payload["annual_fee_waiver_spend"], 150000.0)
        self.assertIn("Renewal fee waived on annual spend of ₹1,50,000", payload["evidence"]["annual_fee_waiver_spend"])

        # Multi-variant fee line recorded in fee_options without forcing unconditional scalar
        var_lines = ["Kotak League Credit Card", "Joining fee | ₹ 499/Nil", "Annual fees | ₹ 499/ Nil"]
        pv, wv = parse(var_lines)
        iss_v = rules_for("Kotak Mahindra Bank").apply(
            pv,
            var_lines,
            source={"issuer": "Kotak Mahindra Bank", "card_name": "Kotak League Credit Card"},
            warnings=wv,
        )
        self.assertEqual(iss_v, [])
        self.assertIsNone(pv["joining_fee"])
        self.assertEqual(len(pv["fee_options"]), 2)

    def test_rbl_bank_rules_paired_prose_and_first_year_free(self):
        self.assertIsInstance(rules_for("RBL Bank"), RblBankRules)
        paired_lines = [
            "RBL Bank ShopRite Credit Card",
            "Joining / Annual Membership Fee: ₹1,000 + GST",
        ]
        p1, w1 = parse(paired_lines)
        iss1 = rules_for("RBL Bank").apply(
            p1,
            paired_lines,
            source={"issuer": "RBL Bank", "card_name": "RBL Bank ShopRite Credit Card"},
            warnings=w1,
        )
        self.assertEqual(iss1, [])
        self.assertEqual((p1["joining_fee"], p1["annual_fee"]), (1000.0, 1000.0))

        # First Year Free sets ONLY joining_fee = 0.0, NEVER annual_fee = 0.0
        fyf_lines = [
            "RBL Bank Platinum Delight Credit Card",
            "First Year Free",
            "Annual Fee: ₹500 + GST",
        ]
        p2, w2 = parse(fyf_lines)
        iss2 = rules_for("RBL Bank").apply(
            p2,
            fyf_lines,
            source={"issuer": "RBL Bank", "card_name": "RBL Bank Platinum Delight Credit Card"},
            warnings=w2,
        )
        self.assertEqual(iss2, [])
        self.assertEqual(p2["joining_fee"], 0.0)
        self.assertEqual(p2["annual_fee"], 500.0)
        self.assertIn("First Year Free", p2["evidence"]["joining_fee"])

        # First Year Free alone leaves annual_fee as None (NEVER guesses 0.0)
        p3, w3 = parse(["First Year Free"])
        rules_for("RBL Bank").apply(
            p3,
            ["First Year Free"],
            source={"issuer": "RBL Bank", "card_name": "RBL Starter Card"},
            warnings=w3,
        )
        self.assertEqual(p3["joining_fee"], 0.0)
        self.assertIsNone(p3["annual_fee"])

        # Caveat line about First Year Free cards must NOT trigger joining_fee = 0.0
        caveat_lines = [
            "No welcome rewards will be given to First Year Free cards.",
            "Platinum Delight Credit Card comes with an annual membership fee of INR 1,000 + GST.",
        ]
        p4, w4 = parse(caveat_lines)
        rules_for("RBL Bank").apply(
            p4,
            caveat_lines,
            source={"issuer": "RBL Bank", "card_name": "Platinum Delight Credit Card"},
            warnings=w4,
        )
        self.assertIsNone(p4["joining_fee"])
        self.assertEqual(p4["annual_fee"], 1000.0)

    def test_icici_rules_second_year_and_lifetime_free(self):
        self.assertIsInstance(rules_for("ICICI Bank"), IciciRules)
        paid_lines = [
            "ICICI Bank Coral Credit Card",
            "Joining Fee: ₹500 + GST",
            "Annual Fee (2nd Year onwards): ₹500 + GST",
            "Annual fee waived on spending ₹1,50,000 in an anniversary year.",
        ]
        p1, w1 = parse(paid_lines)
        iss1 = rules_for("ICICI Bank").apply(
            p1,
            paid_lines,
            source={"issuer": "ICICI Bank", "card_name": "ICICI Bank Coral Credit Card"},
            warnings=w1,
        )
        self.assertEqual(iss1, [])
        self.assertEqual((p1["joining_fee"], p1["annual_fee"]), (500.0, 500.0))
        self.assertEqual(p1["annual_fee_waiver_spend"], 150000.0)

        ltf_lines = [
            "Amazon Pay ICICI Bank Credit Card",
            "Lifetime Free",
            "5% cashback on Amazon shopping for Prime members.",
        ]
        p2, w2 = parse(ltf_lines)
        iss2 = rules_for("ICICI Bank").apply(
            p2,
            ltf_lines,
            source={"issuer": "ICICI Bank", "card_name": "Amazon Pay ICICI Bank Credit Card"},
            warnings=w2,
        )
        self.assertEqual(iss2, [])
        self.assertEqual((p2["joining_fee"], p2["annual_fee"]), (0.0, 0.0))
        self.assertIn("Lifetime Free", p2["evidence"]["joining_fee"])
        self.assertIn("Lifetime Free", p2["evidence"]["annual_fee"])


class RealWorldSmokeTests(unittest.TestCase):
    def test_end_to_end_realistic_indian_bank_cards_preserve_evidence(self):
        cards = [
            (
                "Axis Bank",
                "Axis Bank Horizon Credit Card",
                "https://www.axis.bank.in/cards/credit-card/horizon-credit-card",
                [
                    "Axis Bank Horizon Credit Card",
                    "Joining fee | 3000 (Nil* for customers with a Burgundy Savings Account)",
                    "Annual Fee | 3000 (Nil* for customers with a Burgundy Savings Account)",
                    "2 International airport lounge access per calendar quarter",
                    "8 Complimentary domestic airport lounge visits per calendar quarter",
                    "Finance Charges - Interest | 3.75% (55.55% annual)",
                    "Primary Cardholder should be 18-70 years of age",
                    "Accelerated EDGE REWARD Points (5 EDGE Miles for every ₹100 spent. 1 EDGE Mile = ₹1)",
                    "Enjoy financial freedom with our Lifetime Free Credit Card - no annual fees.",
                ],
                {
                    "joining_fee": 3000.0,
                    "annual_fee": 3000.0,
                    "domestic_lounge_visits": 32,
                    "international_lounge_visits": 8,
                    "interest_rate_monthly_pct": 3.75,
                    "interest_rate_annual_pct": 55.55,
                    "minimum_age": 18,
                    "maximum_age": 70,
                    "reward_point_value_inr": 1.0,
                },
            ),
            (
                "ICICI Bank",
                "ICICI Bank Emeralde Credit Card",
                "https://www.icici.bank.in/personal-banking/cards/credit-card/emeralde-credit-card",
                [
                    "ICICI Bank Emeralde Credit Card",
                    "Joining Fee- ₹12,000 + GST",
                    "Annual Fee- ₹12,000 + GST (Spend over ₹10 lakh and get your Annual Fee waived for the next year)",
                    "Salaried: Net Monthly Income > ₹1,50,000",
                    "Self-employed with an annual income of ₹18,00,000",
                    "Aged between 21 and 65 years",
                    "Foreign currency markup fee of 1.99%",
                    "Unlimited complimentary domestic and international airport lounge access",
                ],
                {
                    "joining_fee": 12000.0,
                    "annual_fee": 12000.0,
                    "annual_fee_waiver_spend": 1000000.0,
                    "minimum_monthly_salary": 150000.0,
                    "minimum_annual_income": 1800000.0,
                    "minimum_age": 21,
                    "maximum_age": 65,
                    "forex_markup_pct": 1.99,
                    "domestic_lounge_visits": None,
                    "international_lounge_visits": None,
                },
            ),
            (
                "Kotak Mahindra Bank",
                "Kotak Solitaire Credit Card",
                "https://www.kotak.bank.in/en/personal-banking/cards/credit-cards/solitaire.html",
                [
                    "Kotak Solitaire Credit Card",
                    "Joining Fee | Nil",
                    "Zero Forex Markup",
                    "Unlimited Domestic lounge access for primary and add-on card holders",
                    "Renewal fee waived on annual spend of ₹5,00,000",
                ],
                {
                    "joining_fee": 0.0,
                    "annual_fee": None,
                    "forex_markup_pct": 0.0,
                    "annual_fee_waiver_spend": 500000.0,
                },
            ),
        ]

        for issuer, card_name, url, lines, expected in cards:
            with self.subTest(card=card_name):
                payload, warnings = parse(lines)
                warnings.extend(enrich(payload, lines, url, card_name=card_name))
                issues = rules_for(issuer).apply(
                    payload,
                    lines,
                    source={"issuer": issuer, "card_name": card_name},
                    warnings=warnings,
                )
                self.assertEqual(issues, [])
                for field, exp_val in expected.items():
                    self.assertEqual(payload.get(field), exp_val, f"{card_name}: {field}")
                    if exp_val is not None:
                        self.assertIn(field, payload["evidence"], f"missing evidence for {field}")
                        self.assertTrue(payload["evidence"][field], f"empty evidence for {field}")


if __name__ == "__main__":
    unittest.main()
