# -*- coding: utf-8 -*-
"""模型清单缓存与上游失败回退的接口测试。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

import monitor
import server


class ModelCacheAPITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "history.db"
        for name, value in (("DATA_DIR", self.root), ("DB_PATH", self.db)):
            target = patch.object(monitor, name, value)
            target.start()
            self.addCleanup(target.stop)
        con = monitor.init_db()
        con.execute(
            """INSERT INTO relays(name, label, protocol, baseUrl, apiKey, model, enabled)
               VALUES('relay-a', 'A站', 'openai', 'https://example.test/v1', 'secret', 'default-model', 1)"""
        )
        con.commit()
        con.close()
        self.client = TestClient(server.app)
        self.addCleanup(self.client.close)

    def _cache(self, models, fetched_at="2026-12-15T10:00:00"):
        con = monitor.init_db()
        try:
            return server.save_relay_model_cache(con, "relay-a", models, fetched_at)
        finally:
            con.close()

    def test_cached_models_render_without_calling_upstream(self):
        self._cache(["model-a", "model-b"])
        with patch.object(server, "fetch_relay_models", side_effect=AssertionError("不应访问上游")):
            response = self.client.get("/api/relays/relay-a/models")
            listing = self.client.get("/api/relays").json()

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["models"], ["model-a", "model-b"])
        self.assertTrue(payload["cached"])
        self.assertFalse(payload["fallback"])
        self.assertEqual(payload["fetched_at"], "2026-12-15T10:00:00")
        self.assertIsNone(payload["warning"])
        self.assertEqual(listing[0]["cached_models"], ["model-a", "model-b"])
        self.assertEqual(listing[0]["cached_models_fetched_at"], "2026-12-15T10:00:00")

    def test_refresh_failure_falls_back_to_cached_models(self):
        self._cache(["model-a", "model-b"])
        with patch.object(
            server, "fetch_relay_models",
            side_effect=HTTPException(502, "上游模型列表请求失败（HTTP 502）"),
        ):
            response = self.client.post("/api/relays/relay-a/models/refresh")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["models"], ["model-a", "model-b"])
        self.assertTrue(payload["cached"])
        self.assertTrue(payload["fallback"])
        self.assertEqual(payload["fetched_at"], "2026-12-15T10:00:00")
        self.assertIn("HTTP 502", payload["warning"])

        # 回退后再次读取仍应拿到缓存，而不是空列表。
        cached = self.client.get("/api/relays/relay-a/models").json()
        self.assertEqual(cached["models"], ["model-a", "model-b"])
        self.assertEqual(cached["fetched_at"], "2026-12-15T10:00:00")

    def test_refresh_without_cache_reports_upstream_error(self):
        with patch.object(
            server, "fetch_relay_models",
            side_effect=HTTPException(502, "上游不可用"),
        ):
            response = self.client.post("/api/relays/relay-a/models/refresh")

        self.assertEqual(response.status_code, 502)
        self.assertIn("上游不可用", response.json()["detail"])

    def test_refresh_success_persists_models_and_timestamp(self):
        self._cache(["old-model"], "2026-12-15T09:00:00")
        with patch.object(server, "fetch_relay_models", return_value=["new-a", "new-b"]):
            response = self.client.post("/api/relays/relay-a/models/refresh")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["models"], ["new-a", "new-b"])
        self.assertFalse(payload["cached"])
        self.assertFalse(payload["fallback"])
        self.assertNotEqual(payload["fetched_at"], "2026-12-15T09:00:00")

        with patch.object(server, "fetch_relay_models", side_effect=AssertionError("不应访问上游")):
            cached = self.client.get("/api/relays/relay-a/models").json()
        self.assertEqual(cached["models"], ["new-a", "new-b"])
        self.assertEqual(cached["fetched_at"], payload["fetched_at"])

    def test_changing_base_url_invalidates_stale_cache(self):
        self._cache(["model-a"])
        body = {
            "name": "relay-a", "label": "A站", "protocol": "openai",
            "baseUrl": "https://new.example.test/v1", "apiKey": "", "model": "default-model",
            "enabled": True, "reasoning_effort": None,
        }
        updated = self.client.put("/api/relays/relay-a", json=body)
        self.assertEqual(updated.status_code, 200)
        listing = self.client.get("/api/relays").json()
        self.assertEqual(listing[0]["cached_models"], [])
        self.assertEqual(listing[0]["cached_models_fetched_at"], "")


if __name__ == "__main__":
    unittest.main()
