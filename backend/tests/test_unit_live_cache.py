# -*- coding: utf-8 -*-
"""live_cache_service 单测：上游故障时的最后一份实时快照。"""
import json
import unittest
from unittest.mock import patch

from app.services import live_cache_service as live


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.ttl = {}

    def setex(self, key, ttl, value):
        self.data[key] = value
        self.ttl[key] = ttl

    def get(self, key):
        return self.data.get(key)


class LiveCacheTest(unittest.TestCase):
    def setUp(self):
        self.r = FakeRedis()
        self.p = patch.object(live, "get_redis", return_value=self.r)
        self.p.start()

    def tearDown(self):
        self.p.stop()

    def test_roundtrip_and_ttl(self):
        live.save("jc", {"total_count": 3, "days": []})
        got = live.load("jc")
        self.assertEqual(got["payload"]["total_count"], 3)
        self.assertTrue(got["saved_at"])
        self.assertEqual(self.r.ttl["live:jc:last"], 48 * 3600)

    def test_missing_and_broken(self):
        self.assertIsNone(live.load("sfc"))
        self.r.data["live:sfc:last"] = "{not json"
        self.assertIsNone(live.load("sfc"))
        self.r.data["live:sfc:last"] = json.dumps({"payload": "not-a-dict"})
        self.assertIsNone(live.load("sfc"))

    def test_redis_unavailable_is_silent(self):
        with patch.object(live, "get_redis", return_value=None):
            live.save("jc", {"a": 1})
            self.assertIsNone(live.load("jc"))


if __name__ == "__main__":
    unittest.main()
