import importlib.util
import os
from pathlib import Path

# The app only needs a non-empty key to initialize its API client in tests.
os.environ.setdefault("GROQ_API_KEY", "test-key")
import unittest


APP_PATH = Path(__file__).resolve().parents[1] / "index.html.py"
SPEC = importlib.util.spec_from_file_location("shopzen_app", APP_PATH)
shopzen = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shopzen)


class ProductRelevanceTests(unittest.TestCase):
    def test_garment_type_detection(self):
        cases = {
            "Men's relaxed cargo pants": "cargo",
            "Slim fit blue jeans": "jeans",
            "Casual cotton shirt": "shirt",
            "Oversized graphic t-shirt": "tshirt",
            "Fleece hoodie": "hoodie",
            "Winter jacket": "jacket",
            "Women's summer dress": "dress",
            "Cotton kurta": "kurta",
            "Men's shorts": "shorts",
        }
        for title, expected in cases.items():
            with self.subTest(title=title):
                self.assertEqual(shopzen.extract_garment_type(title), expected)

    def test_cargo_query_rejects_other_explicit_garments(self):
        data = {
            "intent": "search",
            "summary": "Options",
            "products": [
                {"name": "Men's cargo pants"},
                {"name": "Slim fit denim jeans"},
                {"name": "Casual cotton shirt"},
                {"name": "Utility wear by Brand X"},
            ],
        }
        result = shopzen.normalize_llm_data(data, "clothing", query="men's cargo pants")
        names = [item["name"] for item in result["products"]]
        self.assertIn("Men's cargo pants", names)
        self.assertNotIn("Slim fit denim jeans", names)
        self.assertNotIn("Casual cotton shirt", names)
        # Unknown garment labels are preserved rather than guessed.
        self.assertIn("Utility wear by Brand X", names)

    def test_generic_clothing_query_does_not_overfilter(self):
        data = {
            "intent": "search",
            "summary": "Options",
            "products": [
                {"name": "Men's cargo pants"},
                {"name": "Slim fit denim jeans"},
                {"name": "Casual cotton shirt"},
            ],
        }
        result = shopzen.normalize_llm_data(data, "clothing", query="clothing")
        self.assertEqual(len(result["products"]), 3)

    def test_generic_retailer_price_extractor_uses_structured_metadata(self):
        from unittest.mock import patch
        with patch.object(shopzen, "_fetch_product_metadata", return_value={"price": 24999}):
            self.assertEqual(shopzen._price_from_page("https://www.croma.com/product/example"), 24999)

    def test_generic_retailer_price_extractor_keeps_unavailable_as_none(self):
        from unittest.mock import patch
        with patch.object(shopzen, "_fetch_product_metadata", return_value={"price": None}):
            self.assertIsNone(shopzen._price_from_page("https://www.croma.com/product/example"))

    def test_phone_query_rejects_laptop(self):
        data = {
            "intent": "search",
            "summary": "Options",
            "products": [
                {"name": "Samsung Galaxy A55 phone"},
                {"name": "HP Pavilion laptop"},
            ],
        }
        result = shopzen.normalize_llm_data(data, "phone", query="phone")
        names = [item["name"] for item in result["products"]]
        self.assertIn("Samsung Galaxy A55 phone", names)
        self.assertNotIn("HP Pavilion laptop", names)


if __name__ == "__main__":
    unittest.main()
