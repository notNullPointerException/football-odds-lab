# -*- coding: utf-8 -*-
"""胜负14场「多个在售期号」的纯逻辑测试（不碰网络/数据库）。

2026-12-08：官网会同时卖两期（实测 sfclist=['26180','26181']），
`/api/sfc/matches` 只返回第一期，第二期必须用 `&lotteryDrawNum=26181` 单独拉。
这里只验证拼装/降级逻辑，真实上游由 HTTP 冒烟测。
"""
import unittest
from unittest.mock import patch

from app.api import sfc


def _raw_match(no, result=""):
    return {
        "matchNum": no,
        "matchName": "测试联赛",
        "masterTeamName": f"主{no}",
        "guestTeamName": f"客{no}",
        "startTime": "2026-12-12",
        "h": "2.00", "d": "3.00", "a": "3.00",
        "result": result,
    }


def _sfc_match(issue, sale_end, drawn=False):
    return {
        "lotteryDrawNum": issue,
        "lotteryGameName": "胜负游戏",
        "lotterySaleBegintime": "2026-12-06 20:00:00",
        "lotterySaleEndtime": sale_end,
        "lotteryDrawTime": "2026-12-10 14:00:00",
        "estimateDrawTime": "2026-12-10 00:00:00",
        "matchList": [_raw_match(i + 1, "3" if drawn else "")
                      for i in range(14)],
    }


def _base_value():
    return {
        "sfcMatch": _sfc_match("26180", "2026-12-08 22:00:00"),
        "sfclist": ["26180", "26181"],
    }


class SfcLiveIssuesUnitTest(unittest.TestCase):
    def test_live_issue_meta_lists_both_and_marks_current(self):
        with patch.object(sfc, "_sfc_value",
                          return_value={"sfcMatch": _sfc_match(
                              "26181", "2026-12-10 22:00:00")}) as m:
            rows = sfc._live_issue_meta(_base_value(), "26180")
        self.assertEqual([x["issue"] for x in rows], ["26180", "26181"])
        self.assertTrue(rows[0]["current"])
        self.assertFalse(rows[1]["current"])
        self.assertEqual(rows[0]["sale_end"], "2026-12-08 22:00:00")
        self.assertEqual(rows[1]["sale_end"], "2026-12-10 22:00:00")
        self.assertEqual(rows[1]["total_count"], 14)
        m.assert_called_once_with("26181")

    def test_extra_issues_are_fetched_in_parallel(self):
        """4 期在售时，3 个附加期必须并发拉；串行会在这里被 Barrier 卡到超时。"""
        import threading

        barrier = threading.Barrier(3, timeout=2)

        def fake(issue):
            barrier.wait()
            return {"sfcMatch": _sfc_match(issue, "2026-12-13 22:00:00")}

        val = {"sfcMatch": _sfc_match("26181", "2026-12-10 22:00:00"),
               "sfclist": ["26181", "26182", "26183", "26184"]}
        with patch.object(sfc, "_sfc_value", side_effect=fake):
            rows = sfc._live_issue_meta(val, "26181")

        self.assertEqual([x["issue"] for x in rows],
                         ["26181", "26182", "26183", "26184"])
        self.assertFalse(any(x.get("meta_error") for x in rows))
        self.assertEqual(rows[3]["sale_end"], "2026-12-13 22:00:00")

    def test_secondary_failure_degrades_to_issue_only(self):
        with patch.object(sfc, "_sfc_value", side_effect=RuntimeError("boom")):
            rows = sfc._live_issue_meta(_base_value(), "26180")
        self.assertEqual([x["issue"] for x in rows], ["26180", "26181"])
        self.assertIsNone(rows[1]["sale_end"])
        self.assertTrue(rows[1]["meta_error"])
        self.assertFalse(rows[1]["current"])

    def test_build_payload_with_issue_uses_lottery_draw_num(self):
        calls = []

        def fake_http(url):
            calls.append(url)
            return {"success": True, "value": {
                "sfcMatch": _sfc_match("26181", "2026-12-10 22:00:00"),
                "sfclist": ["26180", "26181"],
            }}

        fake_infos = [{"fixture_id": None, "kickoff": None,
                       "fixture_match": None} for _ in range(14)]
        with patch.object(sfc, "_http_json", side_effect=fake_http), \
             patch.object(sfc, "_jc_link_map", return_value=fake_infos), \
             patch.object(sfc, "_pred_rows", return_value={}):
            p = sfc._build_payload("26181")

        self.assertIn("lotteryDrawNum=26181", calls[-1])
        self.assertEqual(p["issue"], "26181")
        self.assertEqual(p["sale_end"], "2026-12-10 22:00:00")
        self.assertEqual(p["total_count"], 14)
        # 指定期号的 payload 不附带 live_issues（那是当前期路由的事）
        self.assertNotIn("live_issues", p)

    def test_build_payload_current_attaches_live_issues(self):
        def fake_http(url):
            if "lotteryDrawNum=26181" in url:
                return {"success": True, "value": {
                    "sfcMatch": _sfc_match("26181", "2026-12-10 22:00:00")}}
            return {"success": True, "value": _base_value()}

        fake_infos = [{"fixture_id": None, "kickoff": None,
                       "fixture_match": None} for _ in range(14)]
        with patch.object(sfc, "_http_json", side_effect=fake_http), \
             patch.object(sfc, "_jc_link_map", return_value=fake_infos), \
             patch.object(sfc, "_pred_rows", return_value={}):
            p = sfc._build_payload(live_issues=True)

        self.assertEqual(p["issue"], "26180")
        self.assertEqual([x["issue"] for x in p["live_issues"]], ["26180", "26181"])
        self.assertEqual(p["live_issues"][1]["sale_end"], "2026-12-10 22:00:00")


if __name__ == "__main__":
    unittest.main()
