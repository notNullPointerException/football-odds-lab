# -*- coding: utf-8 -*-
"""pick_service 纯函数单测（build_picks 用桩统计，不碰 DB）。"""
import unittest
from unittest.mock import patch

from app.services import pick_service as p


def _stats():
    return {
        "tiers": [
            {"tier": "S", "label": "高命中", "lo": 0.0, "hi": 1.10, "n": 300,
             "hits": 255, "rate": 0.85, "ci_low": 0.80, "ci_high": 0.89},
            {"tier": "A+", "label": "较高命中", "lo": 1.10, "hi": 1.20, "n": 3400,
             "hits": 2680, "rate": 0.788, "ci_low": 0.775, "ci_high": 0.801},
            {"tier": "A", "label": "中等命中", "lo": 1.20, "hi": 1.30, "n": 4600,
             "hits": 3340, "rate": 0.726, "ci_low": 0.713, "ci_high": 0.739},
            {"tier": "B", "label": "可看", "lo": 1.30, "hi": 1.40, "n": 5800,
             "hits": 3760, "rate": 0.648, "ci_low": 0.636, "ci_high": 0.661},
        ],
        "sample": 80000,
        "first_date": "2014-12-01",
        "last_date": "2026-12-05",
    }


class TierTest(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(p.tier_of(1.01), "S")
        self.assertEqual(p.tier_of(1.099), "S")
        self.assertEqual(p.tier_of(1.10), "A+")
        self.assertEqual(p.tier_of(1.199), "A+")
        self.assertEqual(p.tier_of(1.20), "A")
        self.assertEqual(p.tier_of(1.299), "A")
        self.assertEqual(p.tier_of(1.30), "B")
        self.assertEqual(p.tier_of(1.399), "B")
        self.assertIsNone(p.tier_of(1.40))
        self.assertIsNone(p.tier_of(5.0))

    def test_labels_have_no_guarantee_wording(self):
        # 足球是圆的：档位文案不能出现「稳/包/必/保证」这类承诺。
        for _key, _lo, _hi, label in p._TIERS:
            for word in ("稳", "包", "必", "保证"):
                self.assertNotIn(word, label)


class WilsonTest(unittest.TestCase):
    def test_inside_bounds(self):
        lo, hi = p._wilson(255, 300)
        self.assertLess(lo, 0.85)
        self.assertGreater(hi, 0.85)
        self.assertTrue(0 <= lo <= hi <= 1)

    def test_edge_cases(self):
        self.assertEqual(p._wilson(0, 0), (None, None))
        lo, hi = p._wilson(10, 10)
        self.assertLessEqual(hi, 1.0)
        self.assertLess(lo, hi)


class BuildPicksTest(unittest.TestCase):
    def _days(self):
        return [{"business_date": "2026-12-06", "matches": [
            # S：主胜 1.05
            {"match_num": "周六001", "league": "英超", "home": "A", "away": "B",
             "kickoff": "2026-12-06 20:00:00", "match_status": "Selling",
             "fixture_id": 11,
             "had": {"h": 1.05, "d": 9.0, "a": 15.0, "p_h": 0.88, "single": True}},
            # A：客胜 1.25，开球更早，但赔率更高 → 排在 S 后面
            {"match_num": "周六002", "league": "西甲", "home": "C", "away": "D",
             "kickoff": "2026-12-06 18:00:00", "match_status": "Selling",
             "fixture_id": 12,
             "had": {"h": 4.0, "d": 3.6, "a": 1.25, "p_a": 0.70}},
            # B：主胜 1.35
            {"match_num": "周六003", "league": "意甲", "home": "E", "away": "F",
             "kickoff": "2026-12-06 22:00:00", "match_status": "Selling",
             "fixture_id": None,
             "had": {"h": 1.35, "d": 3.8, "a": 6.0, "p_h": 0.62}},
            # 最小赔率 1.50 → 不在任何档
            {"match_num": "周六004", "league": "德甲", "home": "G", "away": "H",
             "kickoff": "2026-12-06 22:00:00", "match_status": "Selling",
             "had": {"h": 1.50, "d": 3.6, "a": 5.0}},
            # 非在售 → 排除
            {"match_num": "周六005", "league": "法甲", "home": "I", "away": "J",
             "kickoff": "2026-12-06 22:00:00", "match_status": "Ended",
             "had": {"h": 1.05, "d": 9.0, "a": 15.0}},
            # 没开胜平负 → 排除
            {"match_num": "周六006", "league": "葡超", "home": "K", "away": "L",
             "kickoff": "2026-12-06 22:00:00", "match_status": "Selling", "had": None},
        ]}]

    def test_selection_order_and_fields(self):
        with patch.object(p, "bucket_stats", return_value=_stats()):
            picks = p.build_picks(self._days(), limit=12)
        self.assertEqual([x["match_num"] for x in picks], ["周六001", "周六002", "周六003"])
        s, a, b = picks
        self.assertEqual((s["side"], s["tier"], s["odds"]), ("h", "S", 1.05))
        self.assertEqual((a["side"], a["tier"], a["odds"]), ("a", "A", 1.25))
        self.assertEqual((b["side"], b["tier"], b["odds"]), ("h", "B", 1.35))
        self.assertEqual(s["hist_n"], 300)
        self.assertAlmostEqual(a["hist_rate"], 0.726)
        self.assertEqual(a["side_label"], "客胜")
        self.assertEqual(a["fixture_id"], 12)
        self.assertEqual(a["market_prob"], 0.70)
        # 单关只跟着 HAD 走；缺字段=不能单关，不能默认放行
        self.assertIs(s["single"], True)
        self.assertIs(a["single"], False)
        self.assertIs(b["single"], False)

    def test_limit(self):
        with patch.object(p, "bucket_stats", return_value=_stats()):
            picks = p.build_picks(self._days(), limit=2)
        self.assertEqual(len(picks), 2)

    def test_empty_and_garbage(self):
        with patch.object(p, "bucket_stats", return_value=_stats()):
            self.assertEqual(p.build_picks([], limit=5), [])
            self.assertEqual(p.build_picks(None, limit=5), [])
            # 字符串赔率 / 1.0 / 缺失字段一律不进精选
            days = [{"matches": [{"match_status": "Selling",
                                 "had": {"h": "1.05", "d": 9, "a": 15}}]}]
            self.assertEqual(p.build_picks(days, limit=5), [])

    def test_tie_picks_first_key_stably(self):
        # 三路同赔是脏数据；min 固定返回 h，别让结果随机漂移
        days = [{"matches": [{"match_num": "x", "match_status": "Selling",
                             "had": {"h": 1.05, "d": 1.05, "a": 1.05}}]}]
        with patch.object(p, "bucket_stats", return_value=_stats()):
            picks = p.build_picks(days, limit=5)
        self.assertEqual(picks[0]["side"], "h")


if __name__ == "__main__":
    unittest.main()
