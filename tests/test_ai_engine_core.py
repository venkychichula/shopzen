import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from shopzen_engine.intent import classify_request
from shopzen_engine.orchestrator import create_plan
from shopzen_engine.policy import authorize_tool
from shopzen_engine.providers import complete_json, complete_text, provider_status


class EngineIntentTests(unittest.TestCase):
    def test_greeting_is_classified(self):
        self.assertEqual(classify_request("Hi!").intent, "greeting")

    def test_comparison_is_classified(self):
        self.assertEqual(classify_request("Compare iPhone and Samsung").intent, "product_comparison")

    def test_price_question_is_classified(self):
        self.assertEqual(classify_request("What is the current price of this laptop?").intent, "price_research")

    def test_general_question_is_not_forced_into_shopping(self):
        self.assertEqual(classify_request("Explain how neural networks work").intent, "general_conversation")

    def test_plan_verifies_before_ranking(self):
        plan = create_plan("Find me a laptop for college")
        self.assertEqual(plan.intent, "shopping_discovery")
        self.assertLess(plan.steps.index("verify_sources"), plan.steps.index("rank_options"))


class EngineSafetyTests(unittest.TestCase):
    def test_autonomous_mode_allows_read_only_research(self):
        decision = authorize_tool("web_search", "read_only", "autonomous")
        self.assertTrue(decision.allowed)
        self.assertFalse(decision.requires_approval)

    def test_autonomous_mode_never_auto_purchases(self):
        decision = authorize_tool("purchase", "financial", "autonomous")
        self.assertFalse(decision.allowed)
        self.assertTrue(decision.requires_approval)

    def test_unknown_actions_require_approval(self):
        self.assertTrue(authorize_tool("custom_action", "unknown", "autonomous").requires_approval)


class EngineProviderTests(unittest.TestCase):
    def test_local_provider_is_opt_in(self):
        with patch.dict(os.environ, {"SHOPZEN_LOCAL_BASE_URL": ""}, clear=False):
            self.assertFalse(provider_status(cloud_client=None)["local_configured"])

    def test_no_provider_returns_actionable_error(self):
        with patch.dict(os.environ, {"SHOPZEN_LOCAL_BASE_URL": "", "SHOPZEN_DISABLE_CLOUD": "true"}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "No AI provider is configured"):
                complete_json([{"role": "user", "content": "test"}], cloud_client=None, cloud_models=[])

    def test_plain_text_gateway_supports_cloud_client(self):
        fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **kwargs: SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Hello there"))])
        )))
        result, model = complete_text([{"role": "user", "content": "hello"}], fake, ["test-model"])
        self.assertEqual(result, "Hello there")
        self.assertEqual(model, "test-model")


if __name__ == "__main__":
    unittest.main()
