import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("shopzen_app", ROOT / "index.html.py")
shopzen = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shopzen)


class ExactVariantMatchingTests(unittest.TestCase):
    def test_exact_ram_and_storage_variant_matches(self):
        query = "Samsung Galaxy A55 5G 8GB RAM 256GB Storage"
        title = "Samsung Galaxy A55 5G 8GB RAM 256GB"
        self.assertGreaterEqual(shopzen._retailer_match_confidence(query, title), 0.65)

    def test_listing_missing_requested_ram_is_not_exact(self):
        query = "Samsung Galaxy A55 5G 8GB RAM 256GB Storage"
        title = "Samsung Galaxy A55 5G 256GB"
        self.assertEqual(shopzen._retailer_match_confidence(query, title), 0.0)

    def test_spaced_ram_and_storage_units_still_match(self):
        query = "Samsung Galaxy A55 5G 8GB RAM 256GB Storage"
        title = "Samsung Galaxy A55 5G 8 GB RAM 256 GB"
        self.assertGreaterEqual(shopzen._retailer_match_confidence(query, title), 0.65)

    def test_wrong_storage_variant_is_rejected(self):
        query = "Samsung Galaxy A55 5G 8GB RAM 256GB Storage"
        title = "Samsung Galaxy A55 5G 8GB RAM 128GB"
        self.assertEqual(shopzen._retailer_match_confidence(query, title), 0.0)

    def test_spaced_units_normalize_to_same_variant_tokens(self):
        self.assertEqual(
            shopzen._product_tokens("Phone 8 GB RAM 256 GB"),
            shopzen._product_tokens("Phone 8GB RAM 256GB"),
        )

    def test_wrong_model_variant_is_rejected(self):
        self.assertEqual(
            shopzen._retailer_match_confidence("Samsung Galaxy A55 5G", "Samsung Galaxy A55 Pro 5G"),
            0.0,
        )

    def test_decision_winner_price_rating_and_image_are_not_ai_evidence(self):
        data = {"intent": "decide", "summary": "Pick", "winner": {
            "name": "Phone", "rating": 4.8, "price": 42999,
            "image_url": "https://example.com/fake.jpg", "price_range": [40000, 45000]
        }}
        normalized = shopzen.normalize_llm_data(data)
        self.assertIsNone(normalized["winner"]["rating"])
        self.assertIsNone(normalized["winner"]["price"])
        self.assertEqual(normalized["winner"]["image_url"], "")
        self.assertNotIn("price_range", normalized["winner"])

    def test_search_product_does_not_keep_ai_generated_image(self):
        data = {"intent": "search", "summary": "Results", "products": [{
            "name": "Samsung Galaxy A55 5G", "image_url": "https://example.com/fake.jpg",
            "price": 42999, "rating": 4.7
        }]}
        normalized = shopzen.normalize_llm_data(data, cat="phone", query="Samsung Galaxy A55 5G")
        product = normalized["products"][0]
        self.assertEqual(product["image_url"], "")
        self.assertIsNone(product["price"])
        self.assertIsNone(product["rating"])


class ProductModalSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / "index.html.py").read_text(encoding="utf-8")

    def test_store_result_never_verifies_non_exact_or_untrusted_prices(self):
        search_only = shopzen._store_result(
            "Flipkart", "Phone", "https://www.flipkart.com/search?q=Phone",
            price=10000, live=True, match_type="search", confidence=1.0,
            product_title="Phone"
        )
        self.assertIsNone(search_only["price"])
        self.assertFalse(search_only["live"])
        self.assertNotEqual(search_only["status"], "price_verified")

    def test_store_result_requires_retailer_owned_product_url(self):
        untrusted = shopzen._store_result(
            "Flipkart", "Phone", "https://example.com/product",
            price=10000, live=True, match_type="exact", confidence=0.99,
            product_title="Phone"
        )
        self.assertIsNone(untrusted["price"])
        self.assertFalse(untrusted["live"])
        self.assertEqual(untrusted["match_type"], "search")

    def test_store_result_rejects_mismatched_product_title(self):
        mismatch = shopzen._store_result(
            "Flipkart", "Samsung Galaxy A55 5G 8GB RAM 256GB",
            "https://www.flipkart.com/samsung-galaxy-a55/p/itm123",
            price=42999, live=True, match_type="exact", confidence=0.99,
            product_title="Samsung Galaxy A35 5G 8GB RAM 256GB"
        )
        self.assertIsNone(mismatch["price"])
        self.assertFalse(mismatch["live"])

    def test_exact_product_without_price_remains_product_found(self):
        result = shopzen._store_result(
            "Flipkart", "Samsung Galaxy A55 5G",
            "https://www.flipkart.com/samsung-galaxy-a55/p/itm123",
            price=None, live=False, match_type="exact", confidence=0.99,
            product_title="Samsung Galaxy A55 5G"
        )
        self.assertEqual(result["match_type"], "exact")
        self.assertEqual(result["status"], "product_found_price_unavailable")

    def test_store_result_rejects_non_positive_price(self):
        result = shopzen._store_result(
            "Flipkart", "Samsung Galaxy A55 5G",
            "https://www.flipkart.com/samsung-galaxy-a55/p/itm123",
            price=0, live=True, match_type="exact", confidence=0.99,
            product_title="Samsung Galaxy A55 5G"
        )
        self.assertIsNone(result["price"])
        self.assertFalse(result["live"])

    def test_frontend_escapes_attribute_quotes_and_ampersands(self):
        self.assertIn(".replace(/&/g,'&amp;')", self.source)
        self.assertIn(".replace(/\"/g,'&quot;')", self.source)
        self.assertIn(".replace(/'/g,'&#39;')", self.source)

    def test_new_category_cancels_pending_clarification(self):
        self.assertIn("current_cat != st.get(\"cat\")", self.source)
        self.assertIn("CLARIFY_STATE.pop(uid, None)", self.source)

    def test_ai_errors_are_not_exposed_to_end_users(self):
        self.assertIn("I couldn't complete that request right now", self.source)
        self.assertNotIn('summary": f"⚠️ AI issue:', self.source)

    def test_app_can_start_without_an_ai_api_key(self):
        self.assertIn("if GROQ_API_KEY else None", self.source)

    def test_history_context_does_not_repeat_unverified_null_prices(self):
        summary = shopzen.condense({
            "intent": "search",
            "products": [{"name": "Samsung Galaxy A55 5G", "price": None}],
            "summary": "A relevant phone option."
        })
        self.assertIn("Samsung Galaxy A55 5G", summary)
        self.assertNotIn("None", summary)
        self.assertNotIn("Rs", summary)

    def test_empty_feedback_does_not_claim_a_perfect_score(self):
        original = shopzen.FEEDBACK
        try:
            shopzen.FEEDBACK = []
            self.assertEqual(shopzen.get_stats()["score"], 0)
            self.assertEqual(shopzen.get_stats()["total"], 0)
        finally:
            shopzen.FEEDBACK = original

    def test_modal_has_non_broken_image_fallback(self):
        self.assertIn('id="m-img-fallback"', self.source)
        self.assertIn("function setModalImage(url,alt)", self.source)
        self.assertIn("function imageFallback(img)", self.source)

    def test_price_ui_requires_exact_verified_listing(self):
        self.assertIn("s.match_type==='exact'&&s.status==='price_verified'&&s.live===true", self.source)
        self.assertIn("VERIFIED EXACT-VARIANT PRICE", self.source)
        self.assertIn("exact variant price not verified", self.source)

    def test_modal_rating_is_explicitly_unverified(self):
        self.assertIn("Retailer rating not verified", self.source)
        self.assertNotIn("(★'+p.rating+')", self.source)


if __name__ == "__main__":
    unittest.main()
