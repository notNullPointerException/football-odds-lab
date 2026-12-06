# -*- coding: utf-8 -*-
"""jc_history_service 纯函数单测（不碰 DB）。"""
import unittest
from unittest.mock import patch

from app.services import jc_history_service as h


class ResultOfTest(unittest.TestCase):
    def test_regular_scores(self):
        self.assertEqual(h.result_of("2:1"), "3")
        self.assertEqual(h.result_of("1:1"), "1")
        self.assertEqual(h.result_of("0:2"), "0")
        self.assertEqual(h.result_of(" 3 : 0 "), "3")

    def test_bad_scores_are_null(self):
        for v in ("", None, "推迟", "*", "1-0", "2:", ":1", "1:2:3"):
            self.assertIsNone(h.result_of(v), v)


class NormalizeTest(unittest.TestCase):
    def test_cache_row(self):
        row = h.normalize({
            "id": 123, "d": "2024-05-01", "num": "周一001",
            "h": "瑞  士", "a": "意大利", "oh": "2.10", "od": "3.20",
            "oa": "3.40", "line": "-1", "sc": "1:0",
        })
        self.assertEqual(row["match_id"], 123)
        self.assertEqual(row["match_date"], "2024-05-01")
        self.assertEqual(row["match_num"], "周一001")
        self.assertEqual(row["home"], "瑞士")     # 视觉对齐空格被清掉
        self.assertEqual(row["away"], "意大利")
        self.assertEqual(row["goal_line"], -1.0)
        self.assertEqual(row["result"], "3")
        self.assertIsNone(row["league"])

    def test_api_row(self):
        row = h.normalize({
            "matchId": "9001", "matchDate": "2025-01-02",
            "matchNumStr": "周四005", "leagueId": 36,
            "leagueNameAbbr": "英超", "allHomeTeam": "阿森纳",
            "allAwayTeam": "切尔西", "h": "1.70", "d": "3.80",
            "a": "4.50", "goalLine": "+1", "sectionsNo999": "2:2",
            "sectionsNo1": "1:0", "winFlag": "D",
        })
        self.assertEqual(row["match_id"], 9001)
        self.assertEqual(row["league_id"], 36)
        self.assertEqual(row["league"], "英超")
        self.assertEqual(row["half_score"], "1:0")
        self.assertEqual(row["goal_line"], 1.0)
        self.assertEqual(row["result"], "1")       # 比分优先
        self.assertEqual(row["win_flag"], "D")

    def test_api_row_falls_back_to_win_flag(self):
        row = h.normalize({
            "matchId": 1, "matchDate": "2025-01-02",
            "allHomeTeam": "A", "allAwayTeam": "B",
            "sectionsNo999": "", "winFlag": "a",
        })
        self.assertEqual(row["result"], "0")

    def test_incomplete_rows_are_dropped_by_upsert(self):
        # normalize 本身不判空，upsert_rows 才丢；这里锁住关键判据
        for raw in ({}, {"matchId": 0, "matchDate": "2025-01-01"},
                    {"matchId": 1, "matchDate": "", "allHomeTeam": "A", "allAwayTeam": "B"}):
            r = h.normalize(raw)
            dropped = (not r or not r["match_id"] or not r["match_date"]
                       or not r["home"] or not r["away"])
            self.assertTrue(dropped, raw)


class WhereTest(unittest.TestCase):
    def test_empty(self):
        where, params = h._where(None, None, None, None)
        self.assertEqual(where, "")
        self.assertEqual(params, {})

    def test_combined_filters(self):
        where, params = h._where("2025-01-01", "2025-12-31", "英超", "阿森纳", settled=True)
        self.assertIn("match_date >= :start", where)
        self.assertIn("match_date <= :end", where)
        self.assertIn("league = :league", where)
        self.assertIn("home LIKE :q", where)
        self.assertIn("result IS NOT NULL", where)
        self.assertEqual(params["league"], "英超")
        self.assertEqual(params["q"], "%阿森纳%")


class EnsureOnceTest(unittest.TestCase):
    def test_ddl_runs_once_per_process(self):
        old = h._ensured
        try:
            h._ensured = False
            with patch.object(h, "ensure_table") as m:
                h.ensure_once(object())
                h.ensure_once(object())
                self.assertEqual(m.call_count, 1)
        finally:
            h._ensured = old


class LineTest(unittest.TestCase):
    def test_line(self):
        self.assertEqual(h._line("-1"), -1.0)
        self.assertEqual(h._line("+2"), 2.0)
        self.assertIsNone(h._line(""))
        self.assertIsNone(h._line("让一球"))


if __name__ == "__main__":
    unittest.main()
