# -*- coding: utf-8 -*-
"""本地库功能测试：历史查询、分档统计（需要 local MySQL 已导入 jc_history_matches）。"""
import time
import unittest

from app.services import jc_history_service as h
from app.services import pick_service as p


class HistoryServiceTest(unittest.TestCase):
    def test_meta_coverage(self):
        m = h.meta()
        self.assertGreater(m["total"], 80000)
        self.assertLessEqual(m["first_date"], "2015-01-01")
        self.assertGreaterEqual(m["last_date"], "2026-01-01")
        names = {x["league"] for x in m["leagues"]}
        self.assertIn("英超", names)
        counts = {x["league"]: x["count"] for x in m["leagues"]}
        self.assertEqual(list(counts.values()), sorted(counts.values(), reverse=True))

    def test_default_page(self):
        r = h.list_matches(page=1, page_size=20)
        self.assertEqual(r["page"], 1)
        self.assertEqual(len(r["data"]), 20)
        self.assertGreater(r["total"], 80000)
        self.assertEqual(r["summary"]["matches"], r["total"])
        dates = [x["date"] for x in r["data"]]
        self.assertEqual(dates, sorted(dates, reverse=True))

    def test_pagination_moves(self):
        a = h.list_matches(page=1, page_size=10)
        b = h.list_matches(page=2, page_size=10)
        ids1 = {x["match_id"] for x in a["data"]}
        ids2 = {x["match_id"] for x in b["data"]}
        self.assertFalse(ids1 & ids2)

    def test_page_size_cap(self):
        r = h.list_matches(page=1, page_size=9999)
        self.assertEqual(r["page_size"], 100)
        self.assertLessEqual(len(r["data"]), 100)

    def test_settled_filter_and_summary(self):
        r = h.list_matches(page=1, page_size=50, settled=True)
        self.assertGreater(r["total"], 0)
        for x in r["data"]:
            self.assertIn(x["result"], ("3", "1", "0"))
            self.assertTrue(x["score"])
        s = r["summary"]
        self.assertGreater(s["settled"], 0)
        self.assertAlmostEqual(s["home_pct"] + s["draw_pct"] + s["away_pct"], 1.0, places=3)
        self.assertGreater(s["avg_goals"], 1.5)
        self.assertLess(s["avg_goals"], 4.0)
        self.assertGreater(s["over25_pct"], 0.3)

    def test_year_filter(self):
        r = h.list_matches(page=1, page_size=20, start="2025-01-01",
                           end="2025-12-31", settled=True)
        self.assertGreater(r["total"], 1000)
        for x in r["data"]:
            self.assertTrue(x["date"].startswith("2025-"))
            self.assertIsNotNone(x["result"])

    def test_league_filter(self):
        r = h.list_matches(page=1, page_size=20, league="英超", settled=True)
        self.assertGreater(r["total"], 100)
        for x in r["data"]:
            self.assertEqual(x["league"], "英超")

    def test_keyword_filter(self):
        r = h.list_matches(page=1, page_size=20, q="英超")
        self.assertGreater(r["total"], 100)
        for x in r["data"]:
            hay = f"{x['league'] or ''}{x['home']}{x['away']}{x['num'] or ''}"
            self.assertIn("英超", hay)


class PickStatsTest(unittest.TestCase):
    def test_bucket_monotonic_and_ci(self):
        s = p.bucket_stats(force=True)
        tiers = s["tiers"]
        self.assertEqual([t["tier"] for t in tiers], ["S", "A+", "A", "B"])
        for t in tiers:
            self.assertGreater(t["n"], 100, t["tier"])
            self.assertLessEqual(t["ci_low"], t["rate"])
            self.assertGreaterEqual(t["ci_high"], t["rate"])
            self.assertGreater(t["rate"], 0.5)
            self.assertLess(t["rate"], 0.95)
        rates = [t["rate"] for t in tiers]
        self.assertEqual(rates, sorted(rates, reverse=True))
        self.assertGreater(s["sample"], 80000)
        self.assertLessEqual(s["first_date"], "2015-01-01")
        self.assertGreaterEqual(s["last_date"], "2026-01-01")

    def test_cache_is_used(self):
        p.bucket_stats(force=True)
        t = time.time()
        s = p.bucket_stats()
        ms = (time.time() - t) * 1000
        self.assertLess(ms, 20, f"缓存命中应远快于现算，实际 {ms:.1f}ms")
        self.assertGreater(s["sample"], 80000)


if __name__ == "__main__":
    unittest.main()
