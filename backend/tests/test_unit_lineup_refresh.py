# -*- coding: utf-8 -*-
"""预计首发定时刷新单测：只改首发/伤停两列，不降级确认名单。"""
import unittest
from datetime import datetime
from unittest.mock import patch

from app.services import lineup_refresh_service as lr


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _DB:
    def __init__(self, rows):
        self.rows = rows
        self.updates = []
        self.commits = 0

    def execute(self, stmt, params=None):
        s = str(stmt)
        if "SELECT p.fixture_id" in s:
            return _Result(self.rows)
        if "UPDATE predictions" in s:
            self.updates.append(params)
        return _Result([])

    def commit(self):
        self.commits += 1


def _row(**kw):
    data = {
        "fixture_id": 123,
        "home_id": 1,
        "away_id": 2,
        "date": datetime(2026, 12, 20, 22, 0),
        "home_name": "主队",
        "away_name": "客队",
        "league_name": "测试联赛",
        "llm_lineups": "预计首发（参考上一场，非官方确认）:\n主队 A: X(G)",
        "llm_injuries": "旧伤停",
    }
    data.update(kw)
    return data


class MergeTest(unittest.TestCase):
    def test_confirmed_lineup_wins(self):
        self.assertEqual(lr._pick_lineup("预计首发", "确认首发:\nA"), "确认首发:\nA")

    def test_confirmed_lineup_never_downgraded(self):
        self.assertEqual(lr._pick_lineup("确认首发:\nA", "预计首发:\nB"),
                         "确认首发:\nA")
        self.assertEqual(lr._pick_lineup("确认首发:\nA", "首发阵容获取失败。"),
                         "确认首发:\nA")

    def test_projected_lineup_refreshes(self):
        self.assertEqual(lr._pick_lineup("预计首发:\nA", "预计首发:\nB"),
                         "预计首发:\nB")

    def test_failed_new_lineup_keeps_stored(self):
        self.assertEqual(lr._pick_lineup("预计首发:\nA", ""), "预计首发:\nA")
        self.assertEqual(lr._pick_lineup("预计首发:\nA", "未获取到确认首发。"),
                         "预计首发:\nA")

    def test_failed_new_injuries_keep_stored(self):
        self.assertEqual(lr._pick_injuries("旧伤停", "伤停数据获取失败。"), "旧伤停")
        self.assertEqual(lr._pick_injuries("", "伤停数据获取失败。"),
                         "伤停数据获取失败。")


class JobTest(unittest.TestCase):
    def test_refreshes_only_lineup_and_injuries(self):
        db = _DB([_row()])
        marked = []
        with patch.object(lr, "_recently_refreshed", return_value=False), \
             patch.object(lr, "_mark_refreshed",
                          side_effect=lambda fid, *a: marked.append(fid)), \
             patch("prediction.predict._fetch_injuries_data",
                   return_value=("新伤停", {})), \
             patch("prediction.predict._fetch_lineups_text",
                   return_value="确认首发:\n主队 A: X(G)"):
            lr.lineup_refresh_job(db)

        self.assertEqual(db.updates, [{
            "lineups": "确认首发:\n主队 A: X(G)",
            "injuries": "新伤停",
            "fid": 123,
        }])
        self.assertEqual(marked, [123])
        self.assertEqual(db.commits, 1)

    def test_no_write_when_unchanged(self):
        db = _DB([_row(llm_lineups="确认首发:\n主队 A: X(G)",
                       llm_injuries="新伤停")])
        with patch.object(lr, "_recently_refreshed", return_value=False), \
             patch.object(lr, "_mark_refreshed"), \
             patch("prediction.predict._fetch_injuries_data",
                   return_value=("新伤停", {})), \
             patch("prediction.predict._fetch_lineups_text",
                   return_value="确认首发:\n主队 A: X(G)"):
            lr.lineup_refresh_job(db)

        self.assertEqual(db.updates, [])
        self.assertEqual(db.commits, 0)

    def test_skip_recently_refreshed(self):
        db = _DB([_row()])
        with patch.object(lr, "_recently_refreshed", return_value=True), \
             patch("prediction.predict._fetch_injuries_data") as inj, \
             patch("prediction.predict._fetch_lineups_text") as line:
            lr.lineup_refresh_job(db)

        self.assertEqual(db.updates, [])
        inj.assert_not_called()
        line.assert_not_called()

    def test_fetch_failure_still_marks_ttl(self):
        db = _DB([_row()])
        marked = []
        with patch.object(lr, "_recently_refreshed", return_value=False), \
             patch.object(lr, "_mark_refreshed",
                          side_effect=lambda fid, *a: marked.append(fid)), \
             patch("prediction.predict._fetch_injuries_data",
                   side_effect=RuntimeError("boom")):
            lr.lineup_refresh_job(db)

        self.assertEqual(db.updates, [])
        self.assertEqual(marked, [123])


if __name__ == "__main__":
    unittest.main()
