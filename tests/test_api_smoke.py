import importlib.util
import os
import tempfile
import unittest
from unittest.mock import patch
import uuid
from pathlib import Path

# Isolate this smoke suite from any developer or CI data files.
os.environ.setdefault("GROQ_API_KEY", "shopzen-test-key")
os.environ.setdefault("SHOPZEN_APP_SECRET", "shopzen-smoke-test-secret")
os.environ["SHOPZEN_STORE_FILE"] = os.path.join(
    tempfile.mkdtemp(prefix="shopzen-api-smoke-"), "store.json"
)

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("shopzen_api_smoke_app", ROOT / "index.html.py")
shopzen = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shopzen)

from fastapi.testclient import TestClient


class ShopZenAPISmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(shopzen.app)

    def test_health_and_homepage(self):
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["ok"], True)
        self.assertEqual(health.json()["service"], "ShopZen AI")
        self.assertIn("ai_configured", health.json())

        engine = self.client.get("/engine/status")
        self.assertEqual(engine.status_code, 200)
        self.assertEqual(engine.json()["architecture"], "hybrid")
        self.assertTrue(engine.json()["safety"]["consequential_actions_require_approval"])
        self.assertNotIn("GROQ_API_KEY", str(engine.json()))

        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn("text/html", home.headers.get("content-type", ""))
        self.assertIn("ShopZen AI", home.text)

    def test_authenticated_core_user_journey(self):
        username = "smoke-" + uuid.uuid4().hex[:10]
        password = "ShopZen-Smoke-Password-2030"

        # Registration and login.
        registered = self.client.post(
            "/register", json={"name": username, "password": password}
        )
        self.assertEqual(registered.status_code, 200)
        self.assertTrue(registered.json()["ok"])
        self.assertTrue(registered.json()["token"])

        duplicate = self.client.post(
            "/register", json={"name": username, "password": password}
        )
        self.assertFalse(duplicate.json()["ok"])

        unknown_login = self.client.post(
            "/login", json={"name": username + "-missing", "password": password}
        )
        self.assertFalse(unknown_login.json()["ok"])

        logged_in = self.client.post(
            "/login", json={"name": username, "password": password}
        )
        self.assertTrue(logged_in.json()["ok"])
        token = logged_in.json()["token"]
        headers = {"Authorization": "Bearer " + token}

        # Protected endpoints must reject anonymous access.
        self.assertEqual(self.client.get("/wishlist").status_code, 401)
        self.assertEqual(self.client.get("/liveprices?name=Phone").status_code, 401)

        # Wishlist add/read/remove.
        product = {
            "name": "ShopZen Smoke Test Phone",
            "price": None,
            "image_url": "",
            "brand": "ShopZen Test",
        }
        added = self.client.post(
            "/wishlist/add",
            headers=headers,
            json={"user_id": username, "product": product},
        )
        self.assertEqual(added.status_code, 200)
        self.assertEqual(self.client.get("/wishlist", headers=headers).json()[0]["name"],
                         product["name"])

        removed = self.client.post(
            "/wishlist/remove",
            headers=headers,
            json={"user_id": username, "name": product["name"]},
        )
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(self.client.get("/wishlist", headers=headers).json(), [])

        # History, conversation and price-history endpoints.
        self.assertEqual(
            self.client.get("/history", params={"user_id": username}, headers=headers).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/conversation", params={"user_id": username}, headers=headers).status_code,
            200,
        )
        history = self.client.get(
            "/pricehistory", params={"name": "ShopZen Smoke Test Phone"}, headers=headers
        )
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json()["count"], 0)

        # Empty chat validates the authenticated chat route without calling Groq.
        chat = self.client.post(
            "/chat", headers=headers, json={"message": "", "user_id": username}
        )
        self.assertEqual(chat.status_code, 200)
        self.assertEqual(chat.json()["intent"], "chat")

        # Feedback write.
        feedback = self.client.post(
            "/feedback",
            headers=headers,
            json={"rating": "up", "reason": "smoke test", "summary": "API test",
                  "user_id": username},
        )
        self.assertEqual(feedback.status_code, 200)
        self.assertTrue(feedback.json()["ok"])

        # Group room create, send and read.
        created = self.client.post("/room/create", headers=headers, json={"user": username})
        self.assertEqual(created.status_code, 200)
        code = created.json()["code"]
        sent = self.client.post(
            "/room/send", headers=headers,
            json={"code": code, "user": username, "text": "Smoke test message"},
        )
        self.assertTrue(sent.json()["ok"])
        messages = self.client.get(
            "/room/messages", headers=headers, params={"code": code}
        )
        self.assertEqual(messages.status_code, 200)
        self.assertTrue(any(m["text"] == "Smoke test message" for m in messages.json()["messages"]))

        # Retailer lookup validates input but does not make external retailer calls.
        missing_name = self.client.get("/liveprices", headers=headers)
        self.assertEqual(missing_name.status_code, 400)

    def test_greeting_works_even_when_groq_is_unavailable(self):
        username = "hello-" + uuid.uuid4().hex[:10]
        token = shopzen.make_token(username)
        headers = {"Authorization": "Bearer " + token}
        with patch.object(shopzen, "client", None):
            response = self.client.post(
                "/chat", headers=headers,
                json={"message": "Hi", "user_id": username},
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["intent"], "chat")
        self.assertIn("ShopZen AI", data["summary"])
        self.assertIn("What are you looking for", data["summary"])

    def test_non_greeting_explains_missing_ai_configuration(self):
        username = "noai-" + uuid.uuid4().hex[:10]
        token = shopzen.make_token(username)
        headers = {"Authorization": "Bearer " + token}
        with patch.object(shopzen, "client", None):
            response = self.client.post(
                "/chat", headers=headers,
                json={"message": "Explain laptop processors", "user_id": username},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("GROQ_API_KEY", response.json()["summary"])

    def test_wrong_user_id_cannot_access_another_account(self):
        token = shopzen.make_token("smoke-owner")
        response = self.client.get(
            "/history",
            params={"user_id": "smoke-other"},
            headers={"Authorization": "Bearer " + token},
        )
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
