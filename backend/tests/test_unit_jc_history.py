# -*- coding: utf-8 -*-
"""jc_history_service 纯函数单测（不碰 DB）。"""
import json
import unittest
from datetime import date, datetime, timedelta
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


class StatusOfTest(unittest.TestCase):
    """竞彩延期/取消的状态口径：不判命中，补赛后能自然变回 finished。"""

    def test_finished_by_result_or_score(self):
        self.assertEqual(h.status_of("2:1", "3", "2026-12-01"), "finished")
        # result 已经回填但比分暂缺，也算完赛
        self.assertEqual(h.status_of(None, "1", "2026-12-01"), "finished")

    def test_official_cancel_sentinels(self):
        for v in h.CANCEL_SCORE_TEXTS:
            self.assertEqual(h.status_of(v, None, "2026-12-01"), "cancelled", v)
            self.assertFalse(h.result_of(v))

    def test_postponed_text_and_past_empty(self):
        self.assertEqual(h.status_of("延期", None, "2026-12-01"), "postponed")
        self.assertEqual(h.status_of("推迟", None, "2026-12-01"), "postponed")
        # 过去日期空比分：多为延期/晚到赛果，展示延期但同步任务会回头补
        self.assertEqual(h.status_of(None, None, "2026-12-01"), "postponed")
        self.assertEqual(h.status_of("", None, "2026-12-01"), "postponed")

    def test_today_or_future_empty_is_pending(self):
        today = date.today()
        self.assertEqual(h.status_of(None, None, today.isoformat()), "pending")
        self.assertEqual(
            h.status_of(None, None, (today + timedelta(days=1)).isoformat()), "pending")

    def test_kickoff_passed_without_result_is_awaiting_result(self):
        # 13:00 开球，2.5h 内仍算未完赛；到 15:30 还没赛果 = 赛果未出。
        now = datetime(2026, 12, 19, 16, 0)
        self.assertEqual(
            h.status_of(None, None, "2026-12-19",
                        kickoff_at="2026-12-19 13:00", now=now),
            "awaiting_result")
        self.assertEqual(
            h.status_of("", None, "2026-12-19",
                        kickoff_at="2026-12-19 13:00",
                        now=datetime(2026, 12, 19, 15, 29)),
            "pending")
        self.assertEqual(
            h.status_of(None, None, "2026-12-19",
                        kickoff_at="2026-12-19 13:00",
                        now=datetime(2026, 12, 19, 15, 30)),
            "awaiting_result")
        # 开球前的今天场次仍是未完赛
        self.assertEqual(
            h.status_of(None, None, "2026-12-19",
                        kickoff_at="2026-12-19 20:00",
                        now=datetime(2026, 12, 19, 16, 0)),
            "pending")
        # 官方明确文字彩果优先，不能被开球时间改写成「赛果未出」
        self.assertEqual(
            h.status_of("延期", None, "2026-12-19",
                        kickoff_at="2026-12-19 13:00", now=now),
            "postponed")
        # 有比分就是 finished
        self.assertEqual(
            h.status_of("0:0", None, "2026-12-19",
                        kickoff_at="2026-12-19 13:00", now=now),
            "finished")

    def test_awaiting_result_requires_kickoff_else_legacy(self):
        now = datetime(2026, 12, 19, 16, 0)
        # 没有开球时间：过去的日期仍按旧口径=延期，不凭空猜。
        self.assertEqual(h.status_of(None, None, "2026-12-18", now=now),
                         "postponed")
        self.assertEqual(h.status_of(None, None, "2026-12-19", now=now),
                         "pending")
        # 无法解析的开球时间同样退回旧口径
        self.assertEqual(h.status_of(None, None, "2026-12-19",
                                     kickoff_at="不是时间", now=now),
                         "pending")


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
        self.assertIn("home LIKE :q0", where)
        self.assertIn("match_num LIKE :q0", where)
        self.assertIn("result IS NOT NULL", where)
        self.assertEqual(params["league"], "英超")
        self.assertEqual(params["q0"], "%阿森纳%")

    def test_model_ids_filter(self):
        where, params = h._where(None, None, None, None,
                                 model_ids=frozenset({5, 2, 5}))
        self.assertIn("match_id IN (2,5)", where)
        self.assertEqual(params, {})
        # 空集合 = 没有任何一场有真实模型，必须变成恒假，而不是漏掉条件
        where, _ = h._where(None, None, None, None, model_ids=frozenset())
        self.assertIn("1 = 0", where)


class HistoryTimesTest(unittest.TestCase):
    """历史赛果只有开球日：业务日按场次号星期前缀回推，停售时间按时段推算。"""

    def test_cross_midnight_business_date(self):
        # 周三001 周四凌晨开球 -> 业务日仍是周三。
        self.assertEqual(h.business_date_of("周三001", "2026-12-17"),
                         date(2026, 12, 16))

    def test_same_day_business_date(self):
        self.assertEqual(h.business_date_of("周三007", "2026-12-16"),
                         date(2026, 12, 16))

    def test_weekday_sale_end_2200(self):
        self.assertEqual(h.sale_end_of("周一006", "2026-12-15"),
                         "2026-12-14 22:00")

    def test_weekend_sale_end_2300(self):
        # 周日014 周一凌晨开球：业务日回推为周日 12-13，停售 23:00。
        self.assertEqual(h.sale_end_of("周日014", "2026-12-14"),
                         "2026-12-13 23:00")

    def test_unparseable_num_returns_none(self):
        self.assertIsNone(h.business_date_of("001", "2026-12-16"))
        self.assertIsNone(h.sale_end_of(None, None))

    def test_attach_times_to_replay_plays(self):
        plays = {"origin": "replay"}
        h._attach_history_times(plays, "周一006", "2026-12-15")
        self.assertEqual(plays["match_date"], "2026-12-15")
        self.assertEqual(plays["business_date"], "2026-12-14")
        self.assertEqual(plays["sale_end_at"], "2026-12-14 22:00")
        # 上游历史没有开球时分：不补 kickoff_at，更不拿 00:00 冒充。
        self.assertNotIn("kickoff_at", plays)

    def test_attach_times_only_fills_time_of_day_when_known(self):
        plays = {"kickoff_at": "2026-12-15 03:00"}
        h._attach_history_times(plays, "周一006", "2026-12-15",
                                kickoff="2026-12-15 00:00:00")
        self.assertEqual(plays["kickoff_at"], "2026-12-15 03:00")
        bare = {}
        h._attach_history_times(bare, "周一006", "2026-12-15",
                                kickoff="2026-12-15 00:00:00")
        self.assertNotIn("kickoff_at", bare)


class MarketTest(unittest.TestCase):
    def test_devig_sums_to_one_and_payback(self):
        p, payback = h.devig(1.33, 4.75, 5.70)
        self.assertAlmostEqual(sum(p), 1.0, places=9)
        self.assertAlmostEqual(payback, 1.0 / (1 / 1.33 + 1 / 4.75 + 1 / 5.70), places=9)
        self.assertEqual(h.devig(None, 3.2, 4.0), (None, None))
        self.assertEqual(h.devig(1.0, 0, 2.0), (None, None))

    def test_market_fav_and_hit(self):
        m = h.market_block(1.33, 4.75, 5.70, "3")
        self.assertEqual(m["fav"], "h")
        self.assertTrue(m["hit"])
        self.assertAlmostEqual(sum(m["prob"].values()), 1.0, places=6)
        self.assertFalse(h.market_block(1.33, 4.75, 5.70, "0")["hit"])
        # 没赛果 = 待定，不是「没中」
        self.assertIsNone(h.market_block(1.33, 4.75, 5.70, None)["hit"])

    def test_tie_prefers_home(self):
        # 与 pick_service 的 CASE 顺序一致：同赔时主胜优先
        self.assertEqual(h.market_block(2.0, 2.0, 2.0, "1")["fav"], "h")


class PageModelsErrorTest(unittest.TestCase):
    class BadDB:
        def execute(self, *a, **k):
            raise RuntimeError("db down")

    def test_query_failure_is_not_empty_result(self):
        models, err = h._page_models(self.BadDB(), [1], {1: "3"})
        self.assertEqual(models, {})
        self.assertTrue(err)   # 失败必须能和「没有模型记录」区分开

    def test_no_ids_is_not_error(self):
        self.assertEqual(h._page_models(object(), [], {}), ({}, False))


class ModelBlockTest(unittest.TestCase):
    def test_prob_pick_and_correctness(self):
        row = {
            "win_home": 0.2, "win_draw": 0.2, "win_away": 0.6,
            "top3_scores": '[{"score": "0-1", "prob": 0.1}]',
            "lambda_home": 1.2, "lambda_away": 1.1, "over25_prob": 0.5,
            "llm_win": "客胜", "win_correct": 1,
            "handicap_correct": 0, "over25_correct": 1, "score_in_top3": 1,
        }
        m = h._model_block(row, "0")
        self.assertEqual(m["prob_pick"], "away")
        self.assertTrue(m["prob_correct"])
        self.assertEqual(m["top3"][0]["score"], "0-1")
        self.assertEqual(m["llm"]["win_correct"], 1)
        self.assertEqual(m["llm"]["top3_correct"], 1)
        self.assertNotIn("brief", m["llm"])   # 公开历史接口不带 LLM 长文

        wrong = h._model_block(row, "3")
        self.assertFalse(wrong["prob_correct"])

    def test_bad_top3_and_no_result(self):
        m = h._model_block({"win_home": 0.6, "win_draw": 0.2, "win_away": 0.2,
                            "top3_scores": "not-json"}, None)
        self.assertEqual(m["top3"], [])
        self.assertIsNone(m["prob_correct"])

    def test_real_prediction_plays_json_is_returned_as_is(self):
        raw = {"had": {"options": [], "available": False,
                       "reason": "upstream_had_missing"},
               "ttg": {"options": [{"key": "2", "prob": 0.3}]},
               "anchor": "model"}
        m = h._model_block({"plays_json": json.dumps(raw, ensure_ascii=False)}, None)
        self.assertEqual(m["plays"]["origin"], "real")
        self.assertEqual(m["plays"]["source_label"], "真实预测")
        self.assertEqual(m["plays"]["had"]["options"], [])
        self.assertFalse(m["plays"]["had"]["available"])
        self.assertEqual(m["plays"]["ttg"]["options"][0]["key"], "2")

    def test_missing_plays_json_is_none(self):
        m = h._model_block({"plays_json": None}, None)
        self.assertIsNone(m["plays"])
        m = h._model_block({"plays_json": "not-json"}, None)
        self.assertIsNone(m["plays"])

    def test_real_plays_get_eval_for_history_checkmarks(self):
        """真实预测的 plays_json 不带 eval，历史卡就勾不了推荐选项。

        /api/jc/history 必须在服务端用该场比分补 eval；前端只认 eval 来打勾。
        """
        raw = {
            "had": {"options": [
                {"key": "home", "label": "主胜", "prob": 0.55},
                {"key": "draw", "label": "平局", "prob": 0.25},
                {"key": "away", "label": "客胜", "prob": 0.20},
            ], "combo": {"keys": ["home"], "labels": ["主胜"], "probability": 0.55}},
        }
        m = h._model_block({"plays_json": json.dumps(raw, ensure_ascii=False)},
                           "3", score="2:1", half_score="1:0")
        ev = m["plays"]["eval"]
        self.assertEqual(ev["actual"]["had"], "home")
        self.assertEqual(ev["hits"]["had"], 1)
        # 没有返回的玩法不核，不能算输
        self.assertIsNone(ev["hits"]["ttg"])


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
