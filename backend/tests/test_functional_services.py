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
        # 市场块 = 真实收盘赔率去水；有赔率的行概率和必须为 1
        with_market = [x for x in r["data"] if x["market"]]
        self.assertGreater(len(with_market), 0)
        for x in with_market:
            self.assertAlmostEqual(sum(x["market"]["prob"].values()), 1.0, places=3)
            self.assertIn(x["market"]["fav"], ("h", "d", "a"))
            self.assertIn(x["market"]["hit"], (True, False, None))
        # 模型覆盖：本地库确有真实 predictions 能与历史对上
        cov = r["model_coverage"]
        self.assertGreater(cov["total"], 0)
        self.assertTrue(cov["first_date"] and cov["last_date"])
        self.assertFalse(cov["error"])
        self.assertEqual(cov["page_matched"],
                         sum(1 for x in r["data"] if x["model"] is not None))

    def test_day_summary_latest(self):
        d = h.day_summary()
        self.assertIsNotNone(d)
        self.assertTrue(d["latest"])
        self.assertEqual(len(d["date"]), 10)
        self.assertGreater(d["total"], 0)
        self.assertLessEqual(d["settled"], d["total"])
        self.assertLessEqual(d["predicted"], d["settled"])
        self.assertEqual(d["hits"] + d["misses"], d["predicted"])
        self.assertEqual(sum(d["result_dist"].values()), d["settled"])
        self.assertEqual(sum(x["n"] for x in d["by_side"].values()), d["predicted"])
        self.assertEqual(sum(x["hits"] for x in d["by_side"].values()), d["hits"])
        if d["predicted"]:
            self.assertAlmostEqual(d["hit_rate"], d["hits"] / d["predicted"], places=3)
            self.assertGreater(d["avg_confidence"], 0)
            self.assertLessEqual(d["avg_confidence"], 1)
            self.assertGreaterEqual(d["expected_misses"], 0)
            self.assertLessEqual(d["expected_misses"], d["predicted"])
        self.assertEqual(len(d["miss_list"]), d["misses"])

    def test_day_summary_miss_list(self):
        # 2026-12-06 本地库有 22 场已结算竞彩，其中 15 场收盘热门未中。
        d = h.day_summary(day="2026-12-06")
        self.assertGreater(d["misses"], 0)
        self.assertEqual(len(d["miss_list"]), d["misses"])
        for x in d["miss_list"]:
            self.assertIn(x["fav"], ("h", "d", "a"))
            self.assertIn(x["actual"], ("h", "d", "a"))
            self.assertNotEqual(x["fav"], x["actual"])
            self.assertEqual(x["result"], {"h": "3", "d": "1", "a": "0"}[x["actual"]])
            self.assertGreaterEqual(x["fav_prob"], x["actual_prob"])
            self.assertTrue(x["home"] and x["away"])
            self.assertTrue(x["score"])
        # 冷门幅度大的排前面
        probs = [x["actual_prob"] for x in d["miss_list"]]
        self.assertEqual(probs, sorted(probs))
        self.assertGreater(d["expected_misses"], 0)
        self.assertLess(d["expected_misses"], d["predicted"])

    def test_day_summary_specific_and_empty(self):
        latest = h.day_summary()
        same = h.day_summary(day=latest["date"])
        self.assertEqual(same["date"], latest["date"])
        self.assertTrue(same["latest"])
        empty = h.day_summary(day="1900-01-01")
        self.assertEqual(empty["date"], "1900-01-01")
        self.assertFalse(empty["latest"])
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["predicted"], 0)
        self.assertIsNone(empty["hit_rate"])
        self.assertIsNone(empty["expected_misses"])
        self.assertEqual(empty["miss_list"], [])

    def test_postponed_rows_labeled_and_excluded(self):
        # 2026-11-28 有一场官方「无效场次」（芬洛 vs 瓦尔韦克）。
        r = h.list_matches(page=1, page_size=50,
                           start="2026-11-28", end="2026-11-28")
        post = [x for x in r["data"] if x["postponed"]]
        self.assertTrue(post, "本地库应有官方取消/延期场次")
        for x in post:
            self.assertIn(x["status"], ("postponed", "cancelled"))
            self.assertIsNone(x["result"])
            self.assertEqual(x["market"]["hit"], None)
        self.assertGreaterEqual(r["summary"]["postponed"], len(post))
        d = h.day_summary(day="2026-11-28")
        self.assertGreaterEqual(d["postponed"], 1)
        self.assertEqual(d["hits"] + d["misses"], d["predicted"])
        self.assertLessEqual(d["settled"] + d["postponed"] + d["pending"],
                             d["total"])

    def test_market_favorite_summary(self):
        r = h.list_matches(page=1, page_size=20, settled=True)
        s = r["summary"]
        self.assertGreater(s["market_fav_n"], 0)
        self.assertGreater(s["market_fav_hits"], 0)
        self.assertAlmostEqual(s["market_fav_pct"],
                               s["market_fav_hits"] / s["market_fav_n"], places=3)
        self.assertGreater(s["market_fav_pct"], 0.4)
        self.assertLess(s["market_fav_pct"], 0.8)

    def test_model_only_filter(self):
        r = h.list_matches(page=1, page_size=20, settled=True, model_only=True)
        self.assertGreater(r["total"], 0)
        self.assertLessEqual(r["total"], r["model_coverage"]["total"])
        for x in r["data"]:
            self.assertIsNotNone(x["model"], x["match_id"])
            self.assertIn(x["model"]["match_source"], ("match_num", "team_name"))
            self.assertIn("prob", x["model"])
            # 公开历史接口不带 LLM 长文/伤停原文
            self.assertNotIn("brief", x["model"]["llm"])
            self.assertNotIn("injuries", x["model"]["llm"])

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

    def test_major_leagues_order_within_day(self):
        rank = {"西甲": 0, "英超": 1, "德甲": 2, "法甲": 3, "意甲": 4}
        r = h.list_matches(page=1, page_size=100,
                           start="2026-12-06", end="2026-12-06")
        ranks = [rank.get(x["league"], 5) for x in r["data"]]
        # 2026-12-06 这一天五大联赛都有，按指定顺序排，其他联赛在其后。
        self.assertGreaterEqual(len({x["league"] for x in r["data"]} & set(rank)), 4)
        self.assertEqual(ranks, sorted(ranks))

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
