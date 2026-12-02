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

    def test_unverified_ai_rating_is_not_displayed_as_a_retailer_rating(self):
        data = {
            "intent": "search",
            "summary": "Options",
            "products": [{"name": "Samsung Galaxy A55 5G", "rating": 4.9}],
        }
        result = shopzen.normalize_llm_data(data, "phone", query="Samsung Galaxy A55 5G")
        self.assertIsNone(result["products"][0]["rating"])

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

    def test_retailer_match_rejects_conflicting_phone_variant(self):
        self.assertEqual(
            shopzen._retailer_match_confidence("Apple iPhone 15", "Apple iPhone 15 Pro"),
            0.0,
        )

    def test_retailer_match_rejects_conflicting_storage(self):
        self.assertEqual(
            shopzen._retailer_match_confidence(
                "Samsung Galaxy S24 128GB", "Samsung Galaxy S24 256GB"
            ),
            0.0,
        )

    def test_retailer_match_rejects_accessory_for_main_product(self):
        self.assertEqual(
            shopzen._retailer_match_confidence(
                "Samsung Galaxy A55 5G", "Samsung Galaxy A55 5G Back Cover"
            ),
            0.0,
        )

    def test_retailer_match_accepts_same_exact_model(self):
        self.assertGreaterEqual(
            shopzen._retailer_match_confidence(
                "Samsung Galaxy A55 5G", "Samsung Galaxy A55 5G 8GB RAM"
            ),
            0.65,
        )

    def test_store_result_distinguishes_hidden_price_from_verified_price(self):
        hidden = shopzen._store_result(
            "Croma", "Example Phone", "https://www.croma.com/example",
            match_type="exact", confidence=0.9, product_title="Example Phone"
        )
        verified = shopzen._store_result(
            "Croma", "Example Phone", "https://www.croma.com/example",
            price=19999, live=True, match_type="exact", confidence=0.9,
            product_title="Example Phone"
        )
        self.assertEqual(hidden["status"], "product_found_price_unavailable")
        self.assertIsNone(hidden["price"])
        self.assertEqual(verified["status"], "price_verified")
        self.assertEqual(verified["price_source"], "retailer_product_metadata")
        self.assertTrue(verified["checked_at"])

    def test_price_observations_store_only_verified_prices(self):
        key = shopzen._normalize_product_text("Sample Phone 5G")
        previous = shopzen.PRICE_OBSERVATIONS.pop(key, None)
        try:
            shopzen.record_price_observations("Sample Phone 5G", [
                shopzen._store_result(
                    "Croma", "Sample Phone 5G", "https://www.croma.com/sample",
                    price=14999, live=True, match_type="exact", confidence=0.9,
                    product_title="Sample Phone 5G"
                ),
                shopzen._store_result(
                    "Amazon", "Sample Phone 5G", "https://www.amazon.in/s?k=sample",
                    match_type="search"
                ),
            ])
            saved = shopzen.PRICE_OBSERVATIONS[key]
            self.assertIn("Croma", saved)
            self.assertNotIn("Amazon", saved)
            self.assertEqual(saved["Croma"][-1]["price"], 14999)
        finally:
            shopzen.PRICE_OBSERVATIONS.pop(key, None)
            if previous is not None:
                shopzen.PRICE_OBSERVATIONS[key] = previous

    def test_price_history_endpoint_returns_real_observations(self):
        key = shopzen._normalize_product_text("History Test Phone")
        previous = shopzen.PRICE_OBSERVATIONS.pop(key, None)
        try:
            shopzen.PRICE_OBSERVATIONS[key] = {
                "Croma": [
                    {"date": "2026-11-30", "price": 15999, "checked_at": "2026-11-30T10:00:00+05:30", "url": "https://www.croma.com/test"},
                    {"date": "2026-12-01", "price": 14999, "checked_at": "2026-12-01T10:00:00+05:30", "url": "https://www.croma.com/test"},
                ],
                "Amazon": [
                    {"date": "2026-12-01", "price": 15499, "checked_at": "2026-12-01T11:00:00+05:30", "url": "https://www.amazon.in/dp/TEST123456"},
                ],
            }
            result = shopzen.pricehistory(
                "History Test Phone",
                authorization="Bearer " + shopzen.make_token("history-test")
            )
            self.assertEqual(result["history"], [15999, 14999])
            self.assertEqual(result["count"], 2)
            self.assertEqual(result["observations"][-1]["store"], "Croma")
        finally:
            shopzen.PRICE_OBSERVATIONS.pop(key, None)
            if previous is not None:
                shopzen.PRICE_OBSERVATIONS[key] = previous

    def test_review_intent_does_not_return_fabricated_scores_or_quotes(self):
        result = shopzen.normalize_llm_data({
            "intent": "review",
            "summary": "I found reviews",
            "trust_score": 98,
            "fake_pct": 1,
            "reviews": [{"text": "Amazing product", "verified": True, "rating": 5}],
        })
        self.assertIsNone(result["trust_score"])
        self.assertIsNone(result["fake_pct"])
        self.assertEqual(result["reviews"], [])
        self.assertIn("does not currently retrieve verified retailer reviews", result["summary"])

    def test_synthetic_price_history_generator_is_removed(self):
        self.assertFalse(hasattr(shopzen, "build_price_data"))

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


    def test_retailer_meta_price_is_read_in_indian_currency(self):
        from unittest.mock import patch
        page = """<html><head>
        <meta content="Samsung Galaxy A55 5G" property="og:title">
        <meta content="27999" itemprop="price">
        </head></html>"""
        with patch.object(shopzen, "_http_get", return_value=page):
            details = shopzen._fetch_product_metadata("https://www.croma.com/product/a55")
        self.assertEqual(details["title"], "Samsung Galaxy A55 5G")
        self.assertEqual(details["price"], 27999)

    def test_jsonld_offer_price_is_extracted(self):
        from unittest.mock import patch
        page = """<script type="application/ld+json">
        {"@type":"Product","name":"Example Phone","offers":{"@type":"Offer","price":"18999","priceCurrency":"INR"}}
        </script>"""
        with patch.object(shopzen, "_http_get", return_value=page):
            details = shopzen._fetch_product_metadata("https://www.reliancedigital.in/example")
        self.assertEqual(details["price"], 18999)

    def test_embedded_retailer_product_json_price_is_extracted(self):
        from unittest.mock import patch
        page = """<script id="__NEXT_DATA__" type="application/json">
        {"props":{"pageProps":{"product":{"name":"OnePlus Nord CE 4","sellingPrice":"19999","currency":"INR"}}}}
        </script>"""
        with patch.object(shopzen, "_http_get", return_value=page):
            details = shopzen._fetch_product_metadata("https://www.croma.com/oneplus-nord-ce-4")
        self.assertEqual(details["title"], "OnePlus Nord CE 4")
        self.assertEqual(details["price"], 19999)

    def test_recommended_product_price_is_not_borrowed_from_main_product(self):
        from unittest.mock import patch
        page = """<html><head>
        <meta property="og:title" content="Example Phone">
        <script type="application/ld+json">
        [
          {"@type":"Product","name":"Example Phone","offers":{"@type":"Offer","price":"19999","priceCurrency":"INR"}},
          {"@type":"Product","name":"Suggested Tablet","offers":{"@type":"Offer","price":"9999","priceCurrency":"INR"}}
        ]
        </script></head></html>"""
        with patch.object(shopzen, "_http_get", return_value=page):
            details = shopzen._fetch_product_metadata("https://www.croma.com/example-phone")
        self.assertEqual(details["price"], 19999)

    def test_embedded_foreign_currency_price_is_rejected(self):
        from unittest.mock import patch
        page = """<script type="application/json">
        {"product":{"name":"Example Product","salePrice":"199","currency":"USD"}}
        </script>"""
        with patch.object(shopzen, "_http_get", return_value=page):
            details = shopzen._fetch_product_metadata("https://www.croma.com/example")
        self.assertIsNone(details["price"])

    def test_foreign_currency_price_is_not_reported_as_inr(self):
        from unittest.mock import patch
        page = """<script type="application/ld+json">
        {"@type":"Product","name":"Example Product","offers":{"@type":"Offer","price":"199","priceCurrency":"USD"}}
        </script>"""
        with patch.object(shopzen, "_http_get", return_value=page):
            details = shopzen._fetch_product_metadata("https://www.croma.com/example")
        self.assertIsNone(details["price"])

    def test_flipkart_scraper_does_not_borrow_search_page_price(self):
        from unittest.mock import patch
        search_page = '<a href="/brand-phone/p/itm123">Product</a> ₹999'
        product_page = '<html><head><title>Brand Phone 5G</title></head><body>No structured price</body></html>'
        with patch.object(shopzen, "_http_get", side_effect=[search_page, product_page]):
            result = shopzen._scrape_flipkart("Brand Phone 5G")
        self.assertIsNotNone(result)
        self.assertIsNone(result["price"])
        self.assertEqual(result["status"], "product_found_price_unavailable")



    def test_search_anchor_parser_handles_href_before_class(self):
        parser = shopzen._SearchAnchorParser()
        parser.feed('<a href="https://www.croma.com/example-phone" class="result__a">Example Phone</a>')
        self.assertEqual(len(parser.results), 1)
        self.assertEqual(parser.results[0]["url"], "https://www.croma.com/example-phone")
        self.assertEqual(parser.results[0]["title"], "Example Phone")

    def test_search_redirect_unwraps_duckduckgo_url(self):
        target = "https://www.croma.com/example-phone"
        wrapped = "https://duckduckgo.com/l/?uddg=" + shopzen.urllib.parse.quote(target)
        self.assertEqual(shopzen._unwrap_search_result_url(wrapped), target)

    def test_search_redirect_unwraps_bing_url(self):
        import base64
        target = "https://www.reliancedigital.in/example-phone"
        encoded = "a1" + base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
        wrapped = "https://www.bing.com/ck/a?u=" + encoded
        self.assertEqual(shopzen._unwrap_search_result_url(wrapped), target)

    def test_search_engine_falls_back_when_first_provider_has_no_target_retailer(self):
        from unittest.mock import patch
        first = '<a href="https://example.com/unrelated">Unrelated</a>'
        second = '<a href="https://www.croma.com/example-phone">Example Phone</a>'
        with patch.object(shopzen, "_http_get", side_effect=[first, second]) as get:
            results = shopzen._search_engine_results("site:croma.com Example Phone", "croma.com")
        self.assertEqual(results, [("https://www.croma.com/example-phone", "Example Phone")])
        self.assertEqual(get.call_count, 2)

    def test_resolver_accepts_parsed_exact_retailer_result(self):
        from unittest.mock import patch
        with patch.object(
            shopzen, "_search_engine_results",
            return_value=[("https://www.croma.com/example-phone", "Example Phone")]
        ), patch.object(
            shopzen, "_fetch_product_metadata",
            return_value={"title": "Example Phone", "price": 19999}
        ):
            result = shopzen._resolve_exact("croma.com", "Example Phone")
        self.assertIsNotNone(result)
        self.assertEqual(result["url"], "https://www.croma.com/example-phone")
        self.assertEqual(result["details"]["price"], 19999)

if __name__ == "__main__":
    unittest.main()
