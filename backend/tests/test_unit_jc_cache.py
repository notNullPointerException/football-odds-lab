# -*- coding: utf-8 -*-
"""体彩接口共用缓存 / 赔率归一化单测（jc.py ↔ sfc.py 共用同一份上游数据）。"""
import time
import unittest
from unittest.mock import patch

from app.api import jc


class RawCacheTest(unittest.TestCase):
    def setUp(self):
        self._old = dict(jc._raw_cache)
        jc._raw_cache.update(at=0.0, data=None)

    def tearDown(self):
        jc._raw_cache.update(self._old)

    def test_ttl_and_shared(self):
        with patch.object(jc, "_http_json", side_effect=[{"v": 1}, {"v": 2}]) as m:
            self.assertEqual(jc._fetch_raw_cached(), {"v": 1})
            self.assertEqual(jc._fetch_raw_cached(timeout=8), {"v": 1})
            self.assertEqual(m.call_count, 1)
            # 页面「刷新」force=True 必须穿透缓存
            self.assertEqual(jc._fetch_raw_cached(force=True), {"v": 2})
            self.assertEqual(m.call_count, 2)
            self.assertEqual(jc._fetch_raw_cached(), {"v": 2})

    def test_failure_does_not_poison_cache(self):
        jc._raw_cache.update(at=0.0, data=None)
        with patch.object(jc, "_http_json", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                jc._fetch_raw_cached()
        self.assertIsNone(jc._raw_cache["data"])


class DevigTest(unittest.TestCase):
    def test_normalized(self):
        p, payback = jc._devig(2.0, 3.2, 4.0)
        self.assertAlmostEqual(sum(p), 1.0, places=9)
        self.assertAlmostEqual(payback, 1 / sum(1 / x for x in (2.0, 3.2, 4.0)), places=9)
        self.assertTrue(0.8 < payback < 0.95)

    def test_bad_values(self):
        for args in ((None, 3, 4), ("x", 3, 4), (0, 3, 4), (2, 0, 4)):
            self.assertEqual(jc._devig(*args), (None, None), args)


class ParsePoolTest(unittest.TestCase):
    def test_empty_pool(self):
        self.assertIsNone(jc._parse_pool({}))

    def test_had(self):
        out = jc._parse_pool({"h": "1.50", "d": "4.20", "a": "6.30"})
        self.assertEqual((out["h"], out["d"], out["a"]), (1.5, 4.2, 6.3))
        self.assertAlmostEqual(out["p_h"] + out["p_d"] + out["p_a"], 1.0, places=3)
        self.assertGreater(out["p_h"], out["p_a"])
        self.assertNotIn("line", out)      # 只有 hhad 才带让球线

    def test_hhad_line_side(self):
        a = jc._parse_pool({"h": "2.0", "d": "3.4", "a": "3.1",
                            "goalLine": "-1", "updateDate": "2026-12-06",
                            "updateTime": "12:00:00"}, with_line=True)
        self.assertEqual(a["line"], -1)
        self.assertEqual(a["side"], "主队让")
        self.assertEqual(a["updated"], "2026-12-06 12:00:00")
        b = jc._parse_pool({"h": "2.0", "d": "3.4", "a": "3.1", "goalLine": "+1"},
                           with_line=True)
        self.assertEqual(b["line"], 1)
        self.assertEqual(b["side"], "主队受让")
        c = jc._parse_pool({"h": "2.0", "d": "3.4", "a": "3.1", "goalLine": ""},
                           with_line=True)
        self.assertEqual((c["line"], c["side"]), (0, "平手"))


if __name__ == "__main__":
    unittest.main()
