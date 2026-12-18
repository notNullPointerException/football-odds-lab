# -*- coding: utf-8 -*-
"""胜负14场盘口缓存：过期后先返回旧快照、后台单线程重建（SWR）。

不碰网络/数据库：只验证路由层的取数路径，避免把「上游慢」重新带回切 tab。
"""
import asyncio
import time
import unittest
from unittest.mock import patch

from app.api import sfc


def _payload(n=1):
    return {"issue": "26185", "matches": [{"match_num": f"场{n}"}]}


class SfcCacheSwrTest(unittest.TestCase):
    def setUp(self):
        self._old_cache = dict(sfc._cache)
        sfc._cache.update(at=0.0, payload=None)
        with sfc._bg_lock:
            sfc._bg.update(running=False, last_error=None)
        self._patches = [
            patch.object(sfc, "_archive_best_effort", return_value=None),
            patch.object(sfc, "_sfc_detail_lock", return_value=None),
            patch.object(sfc.live_cache_service, "save", return_value=None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        sfc._cache.clear()
        sfc._cache.update(self._old_cache)
        with sfc._bg_lock:
            sfc._bg.update(running=False, last_error=None)

    def _run(self):
        return asyncio.run(sfc.sfc_matches(None, False, None))

    def _wait_idle(self, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end:
            with sfc._bg_lock:
                if not sfc._bg["running"]:
                    return
            time.sleep(0.02)
        self.fail("后台刷新未结束")

    def test_fresh_cache_returns_without_build(self):
        old = _payload()
        sfc._cache.update(at=time.time(), payload=old)
        with patch.object(sfc, "_build_payload") as build:
            r = self._run()
        build.assert_not_called()
        self.assertTrue(r["cached"])
        self.assertNotIn("refreshing", r)

    def test_guest_public_route_strips_even_if_local(self):
        old = _payload()
        old["matches"][0]["pred"] = {"win_home": 1}
        old["matches"][0]["llm"] = {"label": "x"}
        sfc._cache.update(at=time.time(), payload=old)
        # 即使 _sfc_detail_lock 认为本机可看全量，public_only 也必须强制剥掉；
        # 否则登录态/管理员内容可能被 Cloudflare 的公共 .guest.js 缓存带出去。
        with patch.object(sfc, "_sfc_detail_lock", return_value=None):
            r = asyncio.run(sfc._serve_sfc_matches(None, False, None,
                                                   public_only=True))
        self.assertTrue(r["detail_locked"])
        self.assertEqual(r["detail_lock"], "guest")
        self.assertIsNone(r["matches"][0]["pred"])
        self.assertIsNone(r["matches"][0]["llm"])
        # 缓存对象本身必须保持全量，后续 admin/本机会员请求仍能拿到详情。
        self.assertEqual(old["matches"][0]["pred"], {"win_home": 1})

    def test_stale_cache_returns_now_then_background_refresh(self):
        old = _payload(1)
        new = _payload(2)
        sfc._cache.update(at=time.time() - sfc._CACHE_TTL - 5, payload=old)

        def slow_build(live_issues=False, with_eu=False):
            time.sleep(0.15)
            return new

        with patch.object(sfc, "_build_payload", side_effect=slow_build):
            t = time.time()
            r = self._run()
            elapsed = time.time() - t
        self.assertLess(elapsed, 0.1)       # 不等后台线程
        self.assertTrue(r["cached"] and r["refreshing"])
        self.assertEqual(r["issue"], "26185")
        self._wait_idle()
        self.assertIs(sfc._cache["payload"], new)

        r2 = self._run()
        self.assertTrue(r2["cached"])
        self.assertNotIn("refreshing", r2)

    def test_cold_memory_uses_redis_snapshot_and_refreshes(self):
        old = _payload(1)
        new = _payload(2)
        with patch.object(sfc.live_cache_service, "load",
                          return_value={"payload": old,
                                        "saved_at": "2026-12-15 12:00:00"}), \
                patch.object(sfc, "_build_payload", return_value=new):
            r = self._run()
            self.assertTrue(r["cached"] and r["stale"] and r["refreshing"])
            self.assertEqual(r["last_good_at"], "2026-12-15 12:00:00")
            self._wait_idle()
        self.assertIs(sfc._cache["payload"], new)

    def test_background_failure_keeps_payload(self):
        old = _payload(1)
        sfc._cache.update(at=time.time() - 3600, payload=old)
        with patch.object(sfc, "_build_payload",
                          side_effect=RuntimeError("boom")):
            r = self._run()
            self.assertTrue(r["cached"] and r["refreshing"])
            self._wait_idle()
        self.assertIs(sfc._cache["payload"], old)
        self.assertIn("boom", sfc._bg["last_error"])
        # 长时间失败后才在响应里标 stale，避免瞬时报错吓人。
        r2 = self._run()
        self.assertTrue(r2["stale"])


if __name__ == "__main__":
    unittest.main()
