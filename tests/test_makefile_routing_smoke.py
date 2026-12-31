"""Static checks for the Makefile routing smoke target."""

from pathlib import Path
import re
import unittest


class RoutingSmokeMakefileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        makefile = Path("Makefile").read_text(encoding="utf-8")
        match = re.search(
            r"^routing-smoke:[^\n]*\n(?P<body>(?:\t.*\n)+)",
            makefile,
            re.MULTILINE,
        )
        if match is None:
            raise AssertionError("routing-smoke target not found")
        cls.recipe = match.group("body")

    def test_completion_requests_capture_and_check_http_status(self):
        self.assertIn('-w "%{http_code}"', self.recipe)
        self.assertIn('case "$$status" in', self.recipe)
        self.assertIn("2??)", self.recipe)
        self.assertIn("returned HTTP $$status", self.recipe)

    def test_completion_requests_use_versioned_chat_endpoint(self):
        self.assertIn('"$$LITELLM_URL/v1/chat/completions"', self.recipe)
        self.assertIn("$(DEPLOY) url", self.recipe)
        self.assertNotIn("http://localhost:4000/chat/completions", self.recipe)

    def test_default_routing_model_is_glm_53_flash(self):
        self.assertIn("ROUTING_SMOKE_MODEL:-glm-5.3-flash", self.recipe)
        self.assertIn('\\"model\\":\\"$$routing_model\\"', self.recipe)

    def test_failure_output_does_not_print_proxy_token(self):
        self.assertIn("Authorization: Bearer $$token", self.recipe)
        self.assertNotIn("echo \"$$token", self.recipe)
        self.assertNotIn("printf '%s' \"$$token", self.recipe)

    def test_both_turns_use_one_fresh_session_and_check_deployment(self):
        self.assertEqual(self.recipe.count("uuid.uuid4()"), 1)
        self.assertLess(self.recipe.index("session_id="), self.recipe.index("run_completion()"))
        self.assertIn('-H "X-Session-Id: $$session_id"', self.recipe)
        self.assertEqual(self.recipe.count('run_completion "'), 2)
        self.assertIn("x-litellm-model-id header not found", self.recipe)
        self.assertIn('[ "$$first_model" = "$$second_model" ]', self.recipe)


if __name__ == "__main__":
    unittest.main()
