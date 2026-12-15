# -*- coding: utf-8 -*-
"""竞彩欧赔存档：键口径、payload 提取、读取映射（不依赖真实数据库）。"""
import unittest
from unittest.mock import patch

from app.services import jc_eu_store_service as store


def _eu(h=2.5, d=3.2, a=2.9):
    inv = [1 / h, 1 / d, 1 / a]
    total = sum(inv)
    return {
        "h": h, "d": d, "a": a,
        "p_h": inv[0] / total, "p_d": inv[1] / total, "p_a": inv[2] / total,
        "payback": round(total * 100, 2),
        "snapshot": "2026-12-11 18:01:33",
        "bookmaker": "平均欧赔", "source": "500",
    }


class CollectRowsTest(unittest.TestCase):
    def test_uses_kickoff_date_and_match_num(self):
        # 凌晨场次：销售日是 12-11（周五），开球日已是 12-12。
        # 历史表 match_date 用开球日，所以存档键必须取 kickoff[:10]。
        days = [{
            "business_date": "2026-12-11",
            "matches": [
                {"match_num": "周五003", "kickoff": "2026-12-12 01:30:00",
                 "home": "马格德堡", "away": "纽伦堡", "eu": _eu()},
                {"match_num": "周五004", "kickoff": "2026-12-12 03:30:00",
                 "home": "汉堡", "away": "沙尔克04"},
            ],
        }]
        rows = store.collect_rows(days)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["date"], rows[0]["num"]), ("2026-12-12", "周五003"))
        self.assertEqual((rows[0]["home"], rows[0]["away"]), ("马格德堡", "纽伦堡"))
        self.assertEqual((rows[0]["h"], rows[0]["d"], rows[0]["a"]), (2.5, 3.2, 2.9))

    def test_skips_bad_odds_or_bad_date(self):
        days = [{"matches": [
            {"match_num": "周五005", "kickoff": "2026-12-12 03:45:00",
             "eu": {"h": 0, "d": 3.2, "a": 2.9}},
            {"match_num": "周五006", "kickoff": "没给日期",
             "eu": _eu()},
            {"match_num": "", "kickoff": "2026-12-12 03:45:00",
             "eu": _eu()},
        ]}]
        self.assertEqual(store.collect_rows(days), [])

    def test_does_not_use_business_date(self):
        # 回归：早期实现容易拿 business_date 当键，导致凌晨场和历史表对不上。
        days = [{"business_date": "2026-12-11", "matches": [
            {"match_num": "周五003", "kickoff": "2026-12-12 01:30:00",
             "eu": _eu()}]}]
        self.assertEqual(store.collect_rows(days)[0]["date"], "2026-12-12")


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows


class _DB:
    def __init__(self, rows):
        self.rows = rows
        self.sql = None
        self.params = None

    def execute(self, stmt, params=None):
        self.sql, self.params = str(stmt), params
        return _Result(self.rows)


class LoadForTest(unittest.TestCase):
    def test_maps_by_date_and_num_and_devigs(self):
        db = _DB([{
            "match_date": "2026-12-12", "match_num": "周五003",
            "eu_home": 2.5, "eu_draw": 3.2, "eu_away": 2.9,
            "payback": 93.1, "snapshot": "2026-12-11 18:01:33",
            "bookmaker": "平均欧赔", "source": "500",
        }])
        rows = [{"match_date": "2026-12-12", "match_num": "周五003"}]
        with patch.object(store, "ensure_once"):
            got = store.load_for(db, rows)
        eu = got[("2026-12-12", "周五003")]
        self.assertEqual((eu["h"], eu["d"], eu["a"]), (2.5, 3.2, 2.9))
        self.assertAlmostEqual(eu["p_h"] + eu["p_d"] + eu["p_a"], 1.0, places=6)
        self.assertEqual((eu["bookmaker"], eu["origin"]), ("平均欧赔", "stored"))
        self.assertEqual(db.params, {"d0": "2026-12-12", "n0": "周五003"})

    def test_empty_or_bad_rows_do_not_query(self):
        db = _DB([])
        with patch.object(store, "ensure_once"):
            self.assertEqual(store.load_for(db, [{"match_date": "", "num": "x"}]), {})
        self.assertIsNone(db.sql)

    def test_page_map_keeps_only_rows_with_archive(self):
        # 同页有存档的挂到 match_id，没存档的保持 None（前端显示「–」）。
        db = _DB([{
            "match_date": "2026-12-12", "match_num": "周五003",
            "eu_home": 2.5, "eu_draw": 3.2, "eu_away": 2.9,
            "payback": 93.1, "snapshot": "2026-12-11 18:01:33",
            "bookmaker": "平均欧赔", "source": "500",
        }])
        rows = [
            {"match_date": "2026-12-12", "match_num": "周五003", "match_id": 7},
            {"match_date": "2026-12-13", "match_num": "周六001", "match_id": 8},
            {"match_date": "2026-12-13", "match_num": "周六002", "match_id": None},
        ]
        with patch.object(store, "ensure_once"):
            got = store.page_map(db, rows)
        self.assertEqual(list(got), [7])
        self.assertEqual((got[7]["h"], got[7]["a"]), (2.5, 2.9))


if __name__ == "__main__":
    unittest.main()
