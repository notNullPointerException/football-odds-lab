# -*- coding: utf-8 -*-
"""history_prediction_service 纯函数单测（不碰外部服务）。"""
import unittest
from datetime import date, datetime
from decimal import Decimal

from app.services import history_prediction_service as h


class MarketPoissonTest(unittest.TestCase):
    def test_probabilities_and_lambda(self):
        a = h.market_poisson(1.20, 5.50, 9.00)
        self.assertIsNotNone(a)
        p = a["prob"]
        self.assertAlmostEqual(sum(p.values()), 1.0, places=3)
        self.assertGreater(p["home"], p["draw"])
        self.assertGreater(p["draw"], p["away"])
        self.assertGreater(a["lambda"]["home"], a["lambda"]["away"])
        self.assertTrue(0 <= a["over25"] <= 1)
        self.assertEqual(len(a["top3"]), 3)
        probs = [x["prob"] for x in a["top3"]]
        self.assertEqual(probs, sorted(probs, reverse=True))
        self.assertIn("主让", a["handicap"])

    def test_invalid_odds(self):
        for odds in ((None, 3, 3), (0, 3, 3), ("x", 3, 3), (1.5, None, 3)):
            self.assertIsNone(h.market_poisson(*odds), odds)

    def test_pick_maps_home_draw_away_keys(self):
        # 回归：prob 的键是 home/draw/away，内部方向是 h/d/a。
        # 曾经直接 prob.get("h") 导致 8 万行 pick_side 全是主胜、pick_prob 全是 0。
        self.assertEqual(h._pick({"home": .2, "draw": .3, "away": .5}), ("a", .5))
        self.assertEqual(h._pick({"home": .1, "draw": .6, "away": .3}), ("d", .6))
        self.assertEqual(h._pick({"home": .7, "draw": .2, "away": .1}), ("h", .7))


class DateTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(h._parse_date("2024-01-02"), date(2024, 1, 2))
        self.assertEqual(h._parse_date("2024-01-02 19:30:00"), date(2024, 1, 2))
        self.assertEqual(h._parse_date(datetime(2024, 1, 2, 19, 30)), date(2024, 1, 2))
        self.assertEqual(h._parse_date(date(2024, 1, 2)), date(2024, 1, 2))
        for bad in (None, "", "推迟", "2024/13/40"):
            self.assertIsNone(h._parse_date(bad), bad)


class ToRecordTest(unittest.TestCase):
    def _row(self):
        return {
            "source": "jc", "source_match_id": 1,
            "match_date": date(2024, 1, 2), "fixture_id": None,
            "league": "英超", "home": "A", "away": "B",
            "model_kind": "market_poisson", "model_group": "MARKET",
            "prob_home": Decimal("0.5000"), "prob_draw": Decimal("0.3000"),
            "prob_away": Decimal("0.2000"),
            "lam_home": Decimal("1.500"), "lam_away": Decimal("0.900"),
            "over25": Decimal("0.4500"),
            "top3_json": '[{"score": "1-0", "prob": 0.1}]',
            "handicap": "主让0.5球", "pick_side": "h",
            "pick_prob": Decimal("0.5000"), "tier": "A", "is_pick": 1,
            "actual_result": "3", "score": "2:0",
            "pick_correct": 1, "over25_correct": 0,
        }

    def test_shape_and_decimal_conversion(self):
        r = h.to_record(self._row())
        self.assertEqual(r["xgb"]["model_label"], "市场模型")
        self.assertEqual(r["llm"]["label"], "模型结论")
        self.assertAlmostEqual(r["xgb"]["prob"]["home"], 0.5)
        self.assertAlmostEqual(r["xgb"]["over25"]["under"], 0.55)
        self.assertEqual(r["llm"]["win"], "主胜")
        self.assertEqual(r["llm"]["win_pct"], "50%")
        self.assertEqual(r["result"]["score"], "2-0")
        self.assertEqual(r["result"]["win_correct"], 1)
        self.assertEqual(r["history"]["engine"], "市场模型")
        # 不能把 Decimal 原样塞进 JSON
        import json
        json.dumps(r)

    def test_missing_prob_returns_none(self):
        row = self._row()
        row.update(prob_home=None, prob_draw=None, prob_away=None)
        self.assertIsNone(h.to_record(row))


class TierTest(unittest.TestCase):
    def test_pick_tier_only_for_home_or_away(self):
        row = h._row_common(
            "jc", 1, None, "英超", "A", "B", None,
            {"prob": {"home": .2, "draw": .6, "away": .2},
             "over25": .4, "top3": [], "handicap": "0.5"},
            "market_poisson", "MARKET", "1", "0:0", odds_min=1.20)
        # 平局热门即使赔率 <1.40，也不能算高命中档（平局历史命中只有 ~35%）
        self.assertIsNone(row["tier"])
        self.assertEqual(row["is_pick"], 0)
        self.assertEqual(row["pick_side"], "d")
        self.assertEqual(row["pick_prob"], .6)


if __name__ == "__main__":
    unittest.main()
