# -*- coding: utf-8 -*-
"""胜负14场「多个在售期号」的纯逻辑测试（不碰网络/数据库）。

2026-12-08：官网会同时卖两期（实测 sfclist=['26180','26181']），
`/api/sfc/matches` 只返回第一期，第二期必须用 `&lotteryDrawNum=26181` 单独拉。
这里只验证拼装/降级逻辑，真实上游由 HTTP 冒烟测。
"""
import asyncio
import copy
import time
import unittest
from datetime import datetime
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

    def test_strip_detail_keeps_odds_for_guests(self):
        """游客只丢模型/LLM 分析，had/book 赔率必须原样保留（2026-12-15 用户要求）。"""
        payload = {
            "issue": "26185",
            "matches": [{
                "no": 12,
                "had": {"h": 1.9, "d": 3.1, "a": 3.45},
                "book": {"h": 1.85, "d": 3.2, "a": 3.6},
                "pred": {"prob": [0.5, 0.3, 0.2]},
                "llm": {"win": "主胜"},
            }],
        }
        out = sfc._strip_sfc_detail(payload)
        m = out["matches"][0]
        self.assertIsNone(m["pred"])
        self.assertIsNone(m["llm"])
        self.assertEqual(m["had"], payload["matches"][0]["had"])
        self.assertEqual(m["book"], payload["matches"][0]["book"])
        # 不能改到缓存里的原对象
        self.assertIsNotNone(payload["matches"][0]["pred"])
        self.assertIsNotNone(payload["matches"][0]["book"])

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

    def test_day_fallback_fills_kickoff_per_fixture_across_days(self):
        """竞彩没开售的场次：日期窗兜底给出 fixture_id 后，必须补回精确开球时间。

        2026-12-10 的 26181 就是因为这一步没做，6 场 kickoff=None 被预测任务
        整场跳过，最后只有 8/14，公共结果没生成。14 场可能跨天，所以必须
        逐场按自己的 fixture.date 补，不能拿同一个日期套全部。
        """
        raw = [
            {"matchNum": 2, "masterTeamName": "主2", "guestTeamName": "客2",
             "startTime": "2026-12-11", "infohubMatchId": None},
            {"matchNum": 6, "masterTeamName": "主6", "guestTeamName": "客6",
             "startTime": "2026-12-12", "infohubMatchId": None},
        ]
        kicks = {
            101: datetime(2026, 12, 11, 4, 0),
            102: datetime(2026, 12, 12, 1, 45),
        }
        with patch.object(sfc, "_fetch_raw_cached",
                          return_value={"value": {"matchInfoList": []}}), \
             patch.object(sfc, "SessionLocal"), \
             patch.object(sfc.jc_match_service, "load_overrides", return_value={}), \
             patch.object(sfc.jc_match_service, "preload_day_candidates",
                          return_value={}), \
             patch.object(sfc.jc_match_service, "resolve_by_day",
                          side_effect=[{"fixture_id": 101, "how": "当日"},
                                       {"fixture_id": 102, "how": "当日"}]), \
             patch.object(sfc.sfc_archive_service, "kickoff_map",
                          return_value=kicks):
            entries = sfc._jc_link_map(raw)

        self.assertEqual(entries[0]["kickoff"], "2026-12-11 04:00:00")
        self.assertEqual(entries[1]["kickoff"], "2026-12-12 01:45:00")

    def test_day_fallback_retries_short_name_when_full_name_fails(self):
        """全称判不出时用简称再走一遍：26185 第 9/10 场就是全称对不上、简称能对上。"""
        raw = [
            {"matchNum": 9,
             "masterTeamAllName": "北西兰足球俱乐部", "guestTeamAllName": "库奥皮奥足球俱乐部",
             "masterTeamName": "北西兰", "guestTeamName": "库奥皮",
             "startTime": "2026-12-18", "infohubMatchId": None},
        ]
        with patch.object(sfc, "_fetch_raw_cached",
                          return_value={"value": {"matchInfoList": []}}), \
             patch.object(sfc, "SessionLocal"), \
             patch.object(sfc.jc_match_service, "load_overrides", return_value={}), \
             patch.object(sfc.jc_match_service, "load_team_aliases", return_value={}), \
             patch.object(sfc.jc_match_service, "preload_day_candidates",
                          return_value={}), \
             patch.object(sfc.jc_match_service, "resolve_by_day",
                          side_effect=[
                              {"fixture_id": None, "how": "全称没判出"},
                              {"fixture_id": 1636458, "how": "简称判出"},
                          ]) as rbd, \
             patch.object(sfc.sfc_archive_service, "kickoff_map", return_value={}):
            entries = sfc._jc_link_map(raw)

        self.assertEqual(rbd.call_count, 2)
        self.assertEqual(rbd.call_args_list[1].args[1:3], ("北西兰", "库奥皮"))
        self.assertEqual(entries[0]["fixture_id"], 1636458)
        self.assertIn("简称判出", entries[0]["fixture_match"])
        self.assertIn("全称没判出", entries[0]["fixture_match"])

    def test_day_fallback_does_not_retry_when_full_name_succeeds(self):
        raw = [
            {"matchNum": 1,
             "masterTeamAllName": "拜仁慕尼黑", "guestTeamAllName": "云达不来梅",
             "masterTeamName": "拜仁", "guestTeamName": "不来梅",
             "startTime": "2026-12-18", "infohubMatchId": None},
        ]
        with patch.object(sfc, "_fetch_raw_cached",
                          return_value={"value": {"matchInfoList": []}}), \
             patch.object(sfc, "SessionLocal"), \
             patch.object(sfc.jc_match_service, "load_overrides", return_value={}), \
             patch.object(sfc.jc_match_service, "load_team_aliases", return_value={}), \
             patch.object(sfc.jc_match_service, "preload_day_candidates",
                          return_value={}), \
             patch.object(sfc.jc_match_service, "resolve_by_day",
                          return_value={"fixture_id": 1575257, "how": "当日唯一"}) as rbd, \
             patch.object(sfc.sfc_archive_service, "kickoff_map", return_value={}):
            entries = sfc._jc_link_map(raw)

        self.assertEqual(rbd.call_count, 1)
        self.assertTrue(entries[0]["fixture_id"] == 1575257)

    def test_build_payload_with_eu_attaches_sfc_odds(self):
        payload = {"issue": "26185", "matches": [
            {"no": 1, "home": "主", "away": "客"}]}
        with patch.object(sfc, "_sfc_value", return_value={}), \
                patch.object(sfc, "_payload_from_value", return_value=payload), \
                patch.object(sfc.eu_odds_service, "attach_sfc") as attach:
            out = sfc._build_payload("26185", with_eu=True)
        attach.assert_called_once_with(payload)
        self.assertIs(out, payload)

    def test_build_payload_without_eu_does_not_hit_500(self):
        payload = {"issue": "26185", "matches": []}
        with patch.object(sfc, "_sfc_value", return_value={}), \
                patch.object(sfc, "_payload_from_value", return_value=payload), \
                patch.object(sfc.eu_odds_service, "attach_sfc") as attach:
            sfc._build_payload("26185")
        attach.assert_not_called()

    def test_build_payload_current_attaches_live_issues(self):
        def fake_http(url):
            if "lotteryDrawNum=26181" in url:
                return {"success": True, "value": {
                    "sfcMatch": _sfc_match("26181", "2026-12-10 22:00:00")}}
            return {"success": True, "value": _base_value()}

        fake_infos = [{"fixture_id": None, "kickoff": None,
                       "fixture_match": None} for _ in range(14)]
        sfc._live_cache.clear()
        try:
            with patch.object(sfc, "_http_json", side_effect=fake_http), \
                 patch.object(sfc, "_jc_link_map", return_value=fake_infos), \
                 patch.object(sfc, "_pred_rows", return_value={}):
                p = sfc._build_payload(live_issues=True)
            seeded = sfc._live_cache.get("26181")
        finally:
            sfc._live_cache.clear()

        self.assertEqual(p["issue"], "26180")
        self.assertEqual([x["issue"] for x in p["live_issues"]], ["26180", "26181"])
        self.assertEqual(p["live_issues"][1]["sale_end"], "2026-12-10 22:00:00")
        # 另一期的完整 payload 必须顺手进切期缓存，点过去不再重复拉上游。
        self.assertIsNotNone(seeded)
        self.assertEqual(seeded["payload"]["issue"], "26181")
        self.assertFalse(seeded["eu_ready"])
        self.assertEqual(len(seeded["payload"]["matches"]), 14)


class SfcLivePayloadCacheTest(unittest.TestCase):
    """2026-12-17：在售另期先出赛事，欧赔二次补；缓存时间按构建完成计。"""

    def setUp(self):
        sfc._live_cache.clear()
        sfc._live_building.clear()

    def tearDown(self):
        sfc._live_cache.clear()
        sfc._live_building.clear()

    @staticmethod
    def _payload(issue="26187"):
        return {"issue": issue, "matches": [{"no": 1, "had": {"h": 2.0}}]}

    def test_core_first_then_eu_reuses_cached_core(self):
        built = []

        def fake_build(issue, with_eu=False):
            built.append((issue, with_eu))
            return copy.deepcopy(self._payload(issue))

        def fake_attach(payload):
            payload["matches"][0]["eu"] = {"h": 1.9, "d": 3.2, "a": 4.1}
            return 1

        with patch.object(sfc, "_build_payload", side_effect=fake_build), \
             patch.object(sfc.eu_odds_service, "attach_sfc",
                          side_effect=fake_attach):
            core, f1 = asyncio.run(sfc._live_payload("26187"))
            self.assertFalse(f1["eu_ready"])
            self.assertNotIn("eu", core["matches"][0])
            self.assertEqual(built, [("26187", False)])

            full, f2 = asyncio.run(
                sfc._live_payload("26187", with_eu=True))
            self.assertTrue(f2["eu_ready"])
            self.assertEqual(f2["eu_attached"], 1)
            self.assertEqual(full["matches"][0]["eu"]["h"], 1.9)
            # 第二次只补欧赔，不再打赛事上游
            self.assertEqual(built, [("26187", False)])

            with patch.object(sfc.eu_odds_service, "attach_sfc") as attach2:
                again, f3 = asyncio.run(
                    sfc._live_payload("26187", with_eu=True))
            attach2.assert_not_called()
            self.assertTrue(f3["eu_ready"])
            self.assertEqual(again["matches"][0]["eu"]["h"], 1.9)

    def test_eu_failure_keeps_core_and_marks_ready(self):
        with patch.object(sfc, "_build_payload",
                          return_value=self._payload()), \
             patch.object(sfc.eu_odds_service, "attach_sfc",
                          side_effect=RuntimeError("500 down")):
            payload, flags = asyncio.run(
                sfc._live_payload("26187", with_eu=True))

        self.assertTrue(flags["eu_ready"])
        self.assertEqual(flags["eu_attached"], 0)
        self.assertEqual(payload["issue"], "26187")
        self.assertNotIn("eu", payload["matches"][0])

    def test_refresh_rebuilds_even_when_eu_ready(self):
        calls = []

        def fake_build(issue, with_eu=False):
            calls.append((issue, with_eu))
            return copy.deepcopy(self._payload(issue))

        def fake_attach(payload):
            payload["matches"][0]["eu"] = {"h": 1.9, "d": 3.2, "a": 4.1}
            return 1

        with patch.object(sfc, "_build_payload", side_effect=fake_build), \
             patch.object(sfc.eu_odds_service, "attach_sfc",
                          side_effect=fake_attach):
            asyncio.run(sfc._live_payload("26187", with_eu=True))
            payload, flags = asyncio.run(
                sfc._live_payload("26187", refresh=True, with_eu=False))

        self.assertEqual(len(calls), 2)
        self.assertFalse(flags["cached"])
        # refresh 重建的是纯赛事，不能把旧缓存的 eu 混进新数据
        self.assertNotIn("eu", payload["matches"][0])

    def test_cache_time_is_stored_after_build_finishes(self):
        def slow_build(issue, with_eu=False):
            time.sleep(0.05)
            return copy.deepcopy(self._payload(issue))

        with patch.object(sfc, "_build_payload", side_effect=slow_build):
            t0 = time.time()
            asyncio.run(sfc._live_payload("26187"))

        self.assertGreaterEqual(sfc._live_cache["26187"]["at"] - t0, 0.04)

    def test_swr_serves_stale_immediately_and_refreshes_in_background(self):
        """swr=1：过期缓存先秒回，后台重建写回；前端不能收到 stale 故障标记。"""
        old = self._payload()
        sfc._live_cache["26187"] = {"at": time.time() - sfc._LIVE_TTL - 30,
                                    "payload": old, "eu_ready": False}
        new = self._payload()
        built = []

        def fake_build(issue, with_eu=False):
            built.append(issue)
            return new

        async def scenario():
            with patch.object(sfc, "_build_payload", side_effect=fake_build):
                t0 = time.time()
                payload, flags = await sfc._live_payload("26187", swr=True)
                elapsed = time.time() - t0
                for _ in range(100):
                    if sfc._live_cache["26187"]["payload"] is new:
                        break
                    await asyncio.sleep(0.01)
            return payload, flags, elapsed

        payload, flags, elapsed = asyncio.run(scenario())

        self.assertLess(elapsed, 0.05)          # 不现场等上游，直接回旧数据
        self.assertIs(payload, old)
        self.assertTrue(flags["cached"])
        self.assertTrue(flags["refreshing"])
        self.assertFalse(flags.get("stale"))    # 不是故障，前端别弹提示
        self.assertEqual(built, ["26187"])
        self.assertIs(sfc._live_cache["26187"]["payload"], new)
        self.assertFalse(sfc._live_cache["26187"]["eu_ready"])

    def test_swr_too_old_payload_still_rebuilds_sync(self):
        """旧到超过 _LIVE_STALE_MAX 的盘不能再垫给用户，宁可同步重建。"""
        old = self._payload()
        sfc._live_cache["26187"] = {
            "at": time.time() - sfc._LIVE_STALE_MAX - 1,
            "payload": old, "eu_ready": False}
        new = self._payload()
        with patch.object(sfc, "_build_payload", return_value=new) as build:
            payload, flags = asyncio.run(sfc._live_payload("26187", swr=True))

        build.assert_called_once_with("26187", with_eu=False)
        self.assertIs(payload, new)
        self.assertFalse(flags["cached"])
        self.assertFalse(flags.get("refreshing"))

    def test_refresh_bypasses_swr(self):
        """refresh=true 必须现场重建，不能拿旧缓存糊弄。"""
        sfc._live_cache["26187"] = {"at": time.time() - sfc._LIVE_TTL - 5,
                                    "payload": self._payload(),
                                    "eu_ready": False}
        new = self._payload()
        with patch.object(sfc, "_build_payload", return_value=new) as build:
            payload, flags = asyncio.run(
                sfc._live_payload("26187", refresh=True, swr=True))

        build.assert_called_once_with("26187", with_eu=False)
        self.assertIs(payload, new)
        self.assertFalse(flags["cached"])

    def test_stale_cache_is_returned_when_build_fails(self):
        old = self._payload()
        sfc._live_cache["26187"] = {"at": 0, "payload": old,
                                    "eu_ready": False}
        with patch.object(sfc, "_build_payload",
                          side_effect=RuntimeError("upstream down")):
            payload, flags = asyncio.run(sfc._live_payload("26187"))

        self.assertTrue(flags["stale"])
        self.assertEqual(payload["issue"], "26187")

    def test_prewarm_does_not_overwrite_fresh_eu_ready_entry(self):
        old = self._payload()
        old["matches"][0]["eu"] = {"h": 1.9, "d": 3.2, "a": 4.1}
        sfc._live_cache["26187"] = {"at": time.time(), "payload": old,
                                    "eu_ready": True}

        sfc._seed_live_cache("26187", self._payload())

        # 用户已经点过并补过欧赔：不能被一份没挂欧赔的预构建顶掉。
        self.assertIs(sfc._live_cache["26187"]["payload"], old)
        self.assertTrue(sfc._live_cache["26187"]["eu_ready"])

    def test_prewarm_replaces_expired_entry(self):
        old = self._payload()
        sfc._live_cache["26187"] = {"at": time.time() - sfc._LIVE_TTL - 1,
                                    "payload": old, "eu_ready": True}
        new = self._payload()

        sfc._seed_live_cache("26187", new)

        self.assertIs(sfc._live_cache["26187"]["payload"], new)
        self.assertFalse(sfc._live_cache["26187"]["eu_ready"])


if __name__ == "__main__":
    unittest.main()
