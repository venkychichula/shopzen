import email.message
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("shopzen_http_safety", ROOT / "index.html.py")
shopzen = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shopzen)


class FakeResponse:
    def __init__(self, final_url, body=b"<html>ok</html>"):
        self.final_url = final_url
        self.body = body
        self.headers = email.message.Message()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def geturl(self):
        return self.final_url

    def read(self, size=-1):
        return self.body[:size]


class UpstreamSafetyTests(unittest.TestCase):
    def test_http_get_accepts_same_retailer_host_redirect(self):
        response = FakeResponse("https://www.amazon.in/product/example")
        with patch.object(shopzen.urllib.request, "urlopen", return_value=response):
            self.assertIn("ok", shopzen._http_get("https://amazon.in/product/example"))

    def test_http_get_rejects_cross_domain_redirect(self):
        response = FakeResponse("https://attacker.example/collect")
        with patch.object(shopzen.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "unrelated host"):
                shopzen._http_get("https://www.amazon.in/product/example")

    def test_http_get_rejects_oversized_upstream_page(self):
        response = FakeResponse(
            "https://www.amazon.in/product/example",
            b"x" * (8 * 1024 * 1024 + 1)
        )
        with patch.object(shopzen.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "8 MB"):
                shopzen._http_get("https://www.amazon.in/product/example")

    def test_fashion_match_confidence_uses_verified_product_page_title(self):
        query = "Nike Pegasus Running Shoes"
        url = "https://www.myntra.com/shoes/pegasus-123"
        with patch.object(
            shopzen, "_search_engine_results",
            return_value=[(url, "Nike Pegasus")]
        ), patch.object(
            shopzen, "_fetch_product_metadata",
            return_value={"title": query, "price": 4999, "image_url": "", "brand": "", "sizes": []}
        ):
            found = shopzen._discover_fashion_listing("Myntra", query)
        self.assertIsNotNone(found)
        self.assertEqual(found["confidence"], 1.0)
        verified = shopzen._store_result(
            "Myntra", query, found["url"], price=found["price"],
            live=True, match_type="exact", confidence=found["confidence"],
            product_title=found["title"]
        )
        self.assertEqual(verified["status"], "price_verified")

    def test_live_result_cache_is_bounded(self):
        original_limit = shopzen.LIVE_CACHE_MAX
        original_cache = shopzen.LIVE_CACHE.copy()
        try:
            shopzen.LIVE_CACHE.clear()
            shopzen.LIVE_CACHE_MAX = 2
            shopzen._cache_live_results("one", [])
            shopzen._cache_live_results("two", [])
            shopzen._cache_live_results("three", [])
            self.assertEqual(list(shopzen.LIVE_CACHE), ["two", "three"])
        finally:
            shopzen.LIVE_CACHE.clear()
            shopzen.LIVE_CACHE.update(original_cache)
            shopzen.LIVE_CACHE_MAX = original_limit


if __name__ == "__main__":
    unittest.main()
