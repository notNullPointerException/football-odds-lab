# -*- coding: utf-8 -*-
"""竞彩盘口缓存：过期后先返回旧快照、后台单线程重建（SWR）。

不碰网络/数据库：只验证路由层的取数路径，避免把「上游慢」重新带回首屏。
"""
import asyncio
import time
import unittest
from unittest.mock import patch

from app.api import jc


def _payload(n=1):
    return {"total_count": n, "days": [], "picks": [], "pick_stats": None}


class JcCacheSwrTest(unittest.TestCase):
    def setUp(self):
        self._old_cache = dict(jc._cache)
        jc._cache.update(at=0.0, payload=None)
        with jc._bg_lock:
            jc._bg.update(running=False, last_error=None)

    def tearDown(self):
        jc._cache.clear()
        jc._cache.update(self._old_cache)
        with jc._bg_lock:
            jc._bg.update(running=False, last_error=None)

    def _wait_idle(self, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end:
            with jc._bg_lock:
                if not jc._bg["running"]:
                    return
            time.sleep(0.02)
        self.fail("后台刷新未结束")

    def test_fresh_cache_returns_without_build(self):
        old = _payload()
        jc._cache.update(at=time.time(), payload=old)
        with patch.object(jc, "_build_payload") as build:
            r = asyncio.run(jc.jc_matches(None, False))
        build.assert_not_called()
        self.assertTrue(r["cached"])
        self.assertNotIn("refreshing", r)

    def test_stale_cache_returns_now_then_background_refresh(self):
        old = _payload(1)
        new = _payload(2)
        jc._cache.update(at=time.time() - jc._CACHE_TTL - 5, payload=old)

        def slow_build(force=False):
            time.sleep(0.15)
            return new

        with patch.object(jc, "_build_payload", side_effect=slow_build), \
                patch.object(jc.live_cache_service, "save"):
            t = time.time()
            r = asyncio.run(jc.jc_matches(None, False))
            elapsed = time.time() - t
        self.assertLess(elapsed, 0.1)       # 不等后台线程
        self.assertTrue(r["cached"] and r["refreshing"])
        self._wait_idle()
        self.assertIs(jc._cache["payload"], new)

        r2 = asyncio.run(jc.jc_matches(None, False))
        self.assertTrue(r2["cached"])
        self.assertNotIn("refreshing", r2)

    def test_cold_memory_uses_redis_snapshot_and_refreshes(self):
        old = _payload(1)
        new = _payload(2)
        with patch.object(jc.live_cache_service, "load",
                          return_value={"payload": old, "saved_at": "2026-12-15 12:00:00"}), \
                patch.object(jc, "_build_payload", return_value=new), \
                patch.object(jc.live_cache_service, "save"):
            r = asyncio.run(jc.jc_matches(None, False))
            self.assertTrue(r["cached"] and r["stale"] and r["refreshing"])
            self.assertEqual(r["last_good_at"], "2026-12-15 12:00:00")
            self._wait_idle()
        self.assertIs(jc._cache["payload"], new)

    def test_background_failure_keeps_payload(self):
        old = _payload(1)
        jc._cache.update(at=time.time() - 3600, payload=old)
        with patch.object(jc, "_build_payload", side_effect=RuntimeError("boom")), \
                patch.object(jc.live_cache_service, "save"):
            r = asyncio.run(jc.jc_matches(None, False))
            self.assertTrue(r["cached"] and r["refreshing"])
            self._wait_idle()
        self.assertIs(jc._cache["payload"], old)
        self.assertIn("boom", jc._bg["last_error"])
        # 长时间失败后才在响应里标 stale，避免瞬时报错吓人。
        r2 = asyncio.run(jc.jc_matches(None, False))
        self.assertTrue(r2["stale"])


if __name__ == "__main__":
    unittest.main()
