# -*- coding: utf-8 -*-
"""每期开奖结果快照：竞彩业务日回推、SFC 票面命中、JC 五项命中、定时任务登记。"""
import datetime
import json
import unittest

from app.services import draw_result_service as svc


def _sfc_rows(results="3/1/0/3/0/3/0/1/3/1/1/3/3/0", missing=()):
    syms = results.split("/")
    out = []
    for i in range(14):
        out.append({
            "no": i + 1, "fixture_id": 1000 + i, "league": "L",
            "home": f"H{i}", "away": f"A{i}", "match_date": "2026-12-10",
            "kickoff_at": datetime.datetime(2026, 12, 10, 20, 0),
            "cz_result": None if i in missing else syms[i],
            "cz_score": "1:0", "cz_half_score": "0:0",
            "status_short": "FT", "goals_home": 1, "goals_away": 0,
            "fulltime_home": 1, "fulltime_away": 0,
        })
    return out


def _sfc_meta(draw="3 1 0 3 0 3 0 1 3 1 1 3 3 0"):
    return {
        "issue": "26999",
        "sale_end": datetime.datetime(2026, 12, 10, 22, 0),
        "draw_time": datetime.datetime(2026, 12, 11, 0, 0),
        "lottery_draw_result": draw,
    }


def _sfc_pub(selection="3"):
    ticket = {
        "notes": 2, "cost": 4, "expected_hits": 10.5, "p_all": 0.01,
        "per_match": [{"match_no": i, "k": 1, "selection": [selection],
                       "cover_prob": 0.5} for i in range(1, 15)],
    }
    return {"status": "ready", "source": "auto", "version": 2,
            "publish_at": datetime.datetime(2026, 12, 10, 21, 0),
            "published_at": datetime.datetime(2026, 12, 10, 20, 5),
            "payload_json": json.dumps(
                {"ticket": ticket, "p_all": 0.01, "late": False})}


def _plays(actual="home"):
    return {
        "had": {"options": [{"key": actual, "prob": 0.9},
                            {"key": "draw", "prob": 0.05},
                            {"key": "away", "prob": 0.05}]},
        "hhad": {"line": -1,
                 "options": [{"key": "draw", "prob": 0.9},
                             {"key": "home", "prob": 0.05},
                             {"key": "away", "prob": 0.05}]},
        "ttg": {"options": [{"key": "3", "prob": 0.9},
                            {"key": "2", "prob": 0.1}]},
        "crs": {"options": [{"key": "2-1", "prob": 0.9},
                            {"key": "1-0", "prob": 0.1}]},
        "hafu": {"options": [{"key": "home_home", "prob": 0.9},
                             {"key": "draw_draw", "prob": 0.1}]},
    }


class BusinessDateTest(unittest.TestCase):
    def test_early_morning_match_belongs_to_previous_business_day(self):
        # 周二凌晨开球的「周一001」属于周一业务日。
        self.assertEqual(
            svc.business_date(datetime.date(2026, 12, 15), "周一001"),
            datetime.date(2026, 12, 14))
        self.assertEqual(
            svc.business_date(datetime.date(2026, 12, 15), "周二001"),
            datetime.date(2026, 12, 15))

    def test_sunday_prefix(self):
        # 2026-12-13 是周日；「周六001」应回到 12-12。
        self.assertEqual(
            svc.business_date(datetime.date(2026, 12, 13), "周六001"),
            datetime.date(2026, 12, 12))

    def test_bad_num_falls_back_to_match_date(self):
        d = datetime.date(2026, 12, 15)
        self.assertEqual(svc.business_date(d, ""), d)
        self.assertEqual(svc.business_date(d, "001"), d)


class SfcDrawRowTest(unittest.TestCase):
    def test_complete_row_with_published_ticket(self):
        row = svc.build_sfc_row(_sfc_meta(), _sfc_rows(), _sfc_pub("3"))
        self.assertEqual(row["kind"], "sfc")
        self.assertEqual(row["period"], "26999")
        self.assertEqual(row["status"], "complete")
        self.assertEqual((row["match_count"], row["result_count"]), (14, 14))
        self.assertEqual(row["source"], "sfc_publications")
        self.assertTrue(row["published"]["available"])
        # 票面每场只选 3，实际彩果有 6 个 3。
        self.assertEqual(row["hits"]["actual_hits"], 6)
        self.assertEqual(row["hits"]["hit_nos"], [1, 4, 6, 9, 12, 13])
        self.assertEqual(row["hits"]["miss_nos"], [2, 3, 5, 7, 8, 10, 11, 14])

    def test_official_draw_string_fills_missing_cz_result(self):
        # 个别场次 cz_result 缺、但官方开奖号有 14 位 → 按位置补。
        row = svc.build_sfc_row(_sfc_meta(), _sfc_rows(missing=(0, 13)),
                                None)
        self.assertEqual(row["result_count"], 14)
        self.assertEqual(row["matches"][0]["result"], "3")
        self.assertEqual(row["matches"][13]["result"], "0")

    def test_no_publication_is_explicit(self):
        row = svc.build_sfc_row(_sfc_meta(), _sfc_rows(), None)
        self.assertFalse(row["published"]["available"])
        self.assertFalse(row["hits"]["available"])
        self.assertIsNone(row["source"])

    def test_partial_when_a_result_is_missing(self):
        rows = _sfc_rows()
        rows[14 - 1].update(cz_result=None, status_short="NS",
                            fulltime_home=None, fulltime_away=None,
                            goals_home=None, goals_away=None)
        row = svc.build_sfc_row(_sfc_meta(draw=""), rows, None)
        self.assertEqual(row["status"], "partial")
        self.assertEqual(row["result_count"], 13)


class JcDrawRowTest(unittest.TestCase):
    def _hist(self, num, score, half, result):
        return {
            "match_id": 1, "match_date": datetime.date(2026, 12, 16),
            "match_num": num, "league": "L", "home": "H", "away": "A",
            "score": score, "half_score": half, "result": result,
            "win_flag": "H",
        }

    def _snap(self, num):
        return {
            "match_num": num, "fixture_id": 9, "league": "L",
            "home": "H", "away": "A",
            "kickoff": "2026-12-16 01:00:00",
            "cutoff_at": "2026-12-16 00:30:00",
            "source": "model", "frozen_at": "2026-12-16 00:00:00",
            "plays": _plays("home"),
        }

    def test_results_and_t30_hits(self):
        rows = [self._hist("周三001", "2:1", "1:0", "3"),
                self._hist("周三002", "0:2", "0:1", "0")]
        snaps = {"周三001": self._snap("周三001")}
        row = svc.build_jc_row(datetime.date(2026, 12, 16), rows, snaps)
        self.assertEqual(row["kind"], "jc")
        self.assertEqual(row["period"], "2026-12-16")
        self.assertEqual(row["status"], "complete")
        self.assertEqual((row["match_count"], row["result_count"]), (2, 2))
        self.assertTrue(row["published"]["available"])
        self.assertEqual(row["published"]["count"], 1)
        self.assertEqual(row["hits"]["evaluated"], 1)
        self.assertEqual(row["hits"]["by_play"]["had"], {"n": 1, "hits": 1})
        self.assertEqual(row["hits"]["full_covered"], {"n": 1, "hits": 1})
        self.assertEqual(row["deadline_at"].strftime("%H:%M"), "00:30")

    def test_partial_when_result_missing(self):
        rows = [self._hist("周三001", "2:1", "1:0", "3"),
                self._hist("周三002", None, None, None)]
        row = svc.build_jc_row(datetime.date(2026, 12, 16), rows, {})
        self.assertEqual(row["status"], "partial")
        self.assertEqual(row["result_count"], 1)
        self.assertFalse(row["hits"]["available"])


class SchedulerRegistrationTest(unittest.TestCase):
    def test_draw_result_job_registered_and_frequent(self):
        from app.services.scheduler import _DEFAULT_TASKS
        task = _DEFAULT_TASKS["draw_result_sync"]
        self.assertIsNone(task["start_hour"])
        self.assertEqual(task["interval_seconds"], 600)
        from app.api.scheduler import TASK_MAP
        self.assertIs(TASK_MAP["draw_result_sync"][1], svc.draw_result_job)


if __name__ == "__main__":
    unittest.main()
