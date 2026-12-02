import unittest

from services.intent_engine import (
    extract_budget, extract_requirements, merge_requirements, missing_requirements
)

class BudgetExtractionTests(unittest.TestCase):
    def test_rupee_amount_under(self):
        self.assertEqual(extract_budget("laptop under ₹70,000")["budget_max"], 70000)

    def test_k_shorthand(self):
        self.assertEqual(extract_budget("phone below 20k")["budget_max"], 20000)

    def test_thousand_words(self):
        self.assertEqual(extract_budget("budget 70 thousand")["budget_max"], 70000)

    def test_range(self):
        self.assertEqual(extract_budget("between 50k and 70k"),
                         {"budget_min": 50000, "budget_max": 70000})

    def test_ambiguous_bare_number_is_not_budget(self):
        self.assertEqual(extract_budget("laptop 70000 for coding"),
                         {"budget_min": None, "budget_max": None})

class RequirementTests(unittest.TestCase):
    def test_laptop_coding_gaming(self):
        result = extract_requirements("I want a laptop under ₹70,000 for coding and gaming")
        self.assertEqual(result["category"], "laptop")
        self.assertEqual(result["budget_max"], 70000)
        self.assertEqual(result["use_cases"], ["coding", "gaming"])

    def test_merge_preserves_known_facts(self):
        previous = {"category": "laptop", "budget_max": 70000, "use_cases": ["coding"]}
        updated = merge_requirements(previous, extract_requirements("gaming matters too"))
        self.assertEqual(updated["category"], "laptop")
        self.assertEqual(updated["budget_max"], 70000)
        self.assertEqual(updated["use_cases"], ["coding", "gaming"])

    def test_category_missing(self):
        self.assertEqual(missing_requirements({}), ["category"])

if __name__ == "__main__":
    unittest.main()
