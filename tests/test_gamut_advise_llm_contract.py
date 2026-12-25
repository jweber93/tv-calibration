"""#651: POST /api/session/{sid}/gamut/advise must return the typed-null
contract (200 + null + reason) when the LLM is unconfigured, matching every
other LLM-gated endpoint (get_suggested_patches, post_delta_summary,
next-settings) instead of a 400.
"""

import unittest

from fastapi.testclient import TestClient

from server import app as server_app


class TestGamutAdviseLlmContract(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(server_app)

    def _create_session(self):
        resp = self.client.post("/api/session", json={"tv_key": "u8g"})
        self.assertEqual(resp.status_code, 200)
        return resp.json()["id"]

    def test_returns_typed_null_when_llm_not_configured(self):
        sid = self._create_session()
        resp = self.client.post(f"/api/session/{sid}/gamut/advise")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIsNone(data["advice"])
        self.assertEqual(data["reason"], "LLM not configured")

    def test_no_longer_raises_400(self):
        sid = self._create_session()
        resp = self.client.post(f"/api/session/{sid}/gamut/advise")
        self.assertNotEqual(resp.status_code, 400)
