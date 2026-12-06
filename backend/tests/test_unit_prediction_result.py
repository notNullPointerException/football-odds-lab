# -*- coding: utf-8 -*-
"""prediction_result_service 判定纯函数单测（2026-12 重算/补全的回归护栏）。"""
import unittest

from app.services import prediction_result_service as s


class OuTest(unittest.TestCase):
    def test_parse_prefers_structured(self):
        self.assertEqual(s.parse_ou_prediction("大 3.5", 2.5, "小"), (2.5, "小"))
        self.assertEqual(s.parse_ou_prediction("大2.5", None, None), (2.5, "大"))
        self.assertEqual(s.parse_ou_prediction("看小，2/2.5", None, None), (2.0, "小"))
        self.assertEqual(s.parse_ou_prediction("", "2.75", "大"), (2.75, "大"))
        self.assertEqual(s.parse_ou_prediction("", None, None), (None, ""))

    def test_judge(self):
        self.assertEqual(s.judge_ou(3, 2.5, "大"), 1)
        self.assertEqual(s.judge_ou(2, 2.5, "大"), 0)
        self.assertEqual(s.judge_ou(2, 2, "大"), 1)    # 整数盘走水算正确
        self.assertEqual(s.judge_ou(1, 2, "小"), 1)
        self.assertEqual(s.judge_ou(2, 2, "小"), 1)
        self.assertEqual(s.judge_ou(1, None, "大"), None)
        self.assertEqual(s.judge_ou(1, 2.5, ""), None)


class HandicapTest(unittest.TestCase):
    def test_parse_forms(self):
        self.assertEqual(s.parse_handicap("-1.5 主队86%", None, None), -1.5)
        self.assertEqual(s.parse_handicap("0.5 客队70%", None, None), 0.5)
        self.assertEqual(s.parse_handicap("主队让1.0球", None, None), -1.0)
        self.assertEqual(s.parse_handicap("客队让1.0球", None, None), 1.0)
        self.assertEqual(s.parse_handicap("平手盘", None, None), 0.0)

    def test_parse_structured_fallback(self):
        self.assertEqual(s.parse_handicap("", "1", "客队"), 1.0)
        self.assertEqual(s.parse_handicap("", "1", "主队"), -1.0)
        self.assertEqual(s.parse_handicap("", "-0.5", ""), -0.5)
        self.assertIsNone(s.parse_handicap("", None, None))

    def test_judge(self):
        self.assertEqual(s.judge_handicap(2, 1, -1), 1)   # 让一球赢一球 = 走水
        self.assertEqual(s.judge_handicap(1, 0, -1), 1)
        self.assertEqual(s.judge_handicap(0, 1, -1), 0)
        self.assertEqual(s.judge_handicap(1, 1, 0.5), 1)  # 受让半球平局 = 赢
        self.assertEqual(s.judge_handicap(1, 1, -0.5), 0)
        self.assertIsNone(s.judge_handicap(1, 1, None))


class WinTest(unittest.TestCase):
    def test_win(self):
        self.assertEqual(s.judge_win("主胜", 2, 1), 1)
        self.assertEqual(s.judge_win("平局", 1, 1), 1)
        self.assertEqual(s.judge_win("客胜", 1, 1), 0)
        self.assertIsNone(s.judge_win("", 1, 1))
        self.assertIsNone(s.judge_win(None, 1, 1))


class ScoreTop3Test(unittest.TestCase):
    def test_score(self):
        self.assertEqual(s.judge_score_top3("2-1, 1-0", 2, 1), 1)
        self.assertEqual(s.judge_score_top3("2:1", 2, 1), 1)
        self.assertEqual(s.judge_score_top3("2：1", 2, 1), 1)
        self.assertEqual(s.judge_score_top3("1-0,0-0", 2, 1), 0)
        self.assertIsNone(s.judge_score_top3("", 2, 1))


if __name__ == "__main__":
    unittest.main()
