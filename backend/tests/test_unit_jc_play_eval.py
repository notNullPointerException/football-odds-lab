# -*- coding: utf-8 -*-
"""五项玩法赛后核对 + T-30 定版窗口单测（纯函数，不碰 DB/网络）。"""
import datetime
import unittest

from app.services import jc_play_service as j
from app.services import jc_play_snapshot_service as s


def _plays(had_combo=None, hhad_line=-1.0, crs_keys=("1-0", "2-0"),
           ttg_combo=None, hafu_combo=None):
    """手工构造一张五项卡，避免依赖难度/复式门槛的随机性。"""
    def opt(key, prob):
        return {"key": key, "label": key, "prob": prob}

    return {
        "had": {"options": [opt("home", 0.5), opt("draw", 0.3), opt("away", 0.2)],
                "combo": had_combo},
        "hhad": {"line": hhad_line,
                 "options": [opt("home", 0.4), opt("draw", 0.35), opt("away", 0.25)],
                 "combo": None},
        "ttg": {"options": [opt(str(i), 1 / 8) for i in range(7)] + [opt("7+", 1 / 8)],
                "combo": ttg_combo},
        "crs": {"options": [opt(k, 0.1 if i == 0 else 0.08)
                            for i, k in enumerate(crs_keys)],
                "combo": {"label": "波胆 2 选", "keys": list(crs_keys),
                          "labels": list(crs_keys),
                          "probability": 0.18}},
        "hafu": {"options": [opt(f"{h}_{f}", 1 / 9)
                             for h in ("home", "draw", "away")
                             for f in ("home", "draw", "away")],
                 "combo": hafu_combo},
    }


class EvaluatePlaysTest(unittest.TestCase):
    def test_had_hits_from_full_score(self):
        ev = j.evaluate_plays(_plays(), score="2:1")
        self.assertEqual(ev["actual"]["had"], "home")
        self.assertEqual(ev["hits"]["had"], 1)
        self.assertEqual(ev["top_hits"]["had"], 1)

    def test_had_from_actual_result_when_score_missing(self):
        ev = j.evaluate_plays(_plays(), actual_result="0")
        self.assertEqual(ev["actual"]["had"], "away")
        self.assertEqual(ev["hits"]["had"], 0)
        # 没有比分时，比分依赖的四项都不能猜。
        for k in ("ttg", "crs", "hafu"):
            self.assertIsNone(ev["hits"][k])
        self.assertIsNone(ev["covered"])

    def test_hhad_applies_line(self):
        # 2:1、主让1球 -> 走盘算平
        ev = j.evaluate_plays(_plays(hhad_line=-1.0), score="2:1")
        self.assertEqual(ev["actual"]["hhad"], "draw")
        # 3:1、主让1球 -> 主队让胜
        ev = j.evaluate_plays(_plays(hhad_line=-1.0), score="3:1")
        self.assertEqual(ev["actual"]["hhad"], "home")

    def test_ttg_bucket_and_7plus(self):
        ev = j.evaluate_plays(_plays(), score="3:2")
        self.assertEqual(ev["actual"]["ttg"], "5")
        ev = j.evaluate_plays(_plays(), score="5:3")
        self.assertEqual(ev["actual"]["ttg"], "7+")

    def test_crs_uses_fixed_top2(self):
        ev = j.evaluate_plays(_plays(crs_keys=("1-0", "2-0")), score="2:0")
        self.assertEqual(ev["actual"]["crs"], "2-0")
        self.assertEqual(ev["hits"]["crs"], 1)
        ev = j.evaluate_plays(_plays(crs_keys=("1-0", "2-0")), score="0-2")
        self.assertEqual(ev["hits"]["crs"], 0)

    def test_hafu_needs_half_score(self):
        ev = j.evaluate_plays(_plays(), score="2:1")
        self.assertIsNone(ev["actual"]["hafu"])
        self.assertIsNone(ev["hits"]["hafu"])
        ev = j.evaluate_plays(_plays(), score="2:1", half_score="1:0")
        self.assertEqual(ev["actual"]["hafu"], "home_home")
        self.assertEqual(ev["hits"]["hafu"], 1)

    def test_hits_use_combo_top_hits_use_top_option(self):
        combo = {"label": "胜平复式", "keys": ["home", "draw"],
                 "labels": ["主胜", "平局"], "probability": 0.8}
        # 平局：复式覆盖到了，但首选（home）没中
        ev = j.evaluate_plays(_plays(had_combo=combo), score="1:1")
        self.assertEqual(ev["hits"]["had"], 1)
        self.assertEqual(ev["top_hits"]["had"], 0)

    def test_covered_counts_all_five(self):
        plays = _plays(hafu_combo={"label": "半全场 2 选",
                                   "keys": ["home_home", "draw_home"],
                                   "labels": [], "probability": 0.4})
        ev = j.evaluate_plays(plays, score="2:1", half_score="1:0")
        self.assertEqual(ev["covered"],
                         sum(v for v in ev["hits"].values() if v is not None))

    def test_play_eval_columns(self):
        ev = j.evaluate_plays(_plays(), score="2:1", half_score="1:0")
        cols = j.play_eval_columns(ev)
        self.assertEqual(cols["plays_version"], j.PLAY_EVAL_VERSION)
        self.assertEqual(cols["plays_covered"], ev["covered"])
        self.assertIn(cols["play_crs"], (0, 1))
        self.assertIsNone(j.play_eval_columns(None)["plays_version"])


class FreezeWindowTest(unittest.TestCase):
    def _match(self, **kw):
        m = {"match_num": "周三001", "fixture_id": 1,
             "league": "英超", "home": "A", "away": "B",
             "kickoff": "2026-12-10 01:00:00", "close_time": None}
        m.update(kw)
        return m

    def test_inside_t30_window(self):
        now = datetime.datetime(2026, 12, 10, 0, 35)
        meta = s._due(self._match(), "2026-12-09", now)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["freeze_at"],
                         datetime.datetime(2026, 12, 10, 0, 30))
        self.assertEqual(meta["cutoff_at"],
                         datetime.datetime(2026, 12, 10, 1, 0))
        self.assertEqual(meta["match_date"], datetime.date(2026, 12, 9))

    def test_before_and_after_window(self):
        self.assertIsNone(s._due(self._match(), "2026-12-09",
                                 datetime.datetime(2026, 12, 10, 0, 29)))
        self.assertIsNone(s._due(self._match(), "2026-12-09",
                                 datetime.datetime(2026, 12, 10, 1, 0)))

    def test_close_time_wins_over_kickoff(self):
        now = datetime.datetime(2026, 12, 10, 0, 45)
        m = self._match(close_time="2026-12-10 00:55:00")
        self.assertIsNotNone(s._due(m, "2026-12-09", now))
        # 截止 00:55，T-30 从 00:25 开始；00:20 就不该定版
        self.assertIsNone(s._due(m, "2026-12-09",
                                 datetime.datetime(2026, 12, 10, 0, 20)))

    def test_business_date_falls_back_to_kickoff(self):
        now = datetime.datetime(2026, 12, 10, 0, 40)
        meta = s._due(self._match(), None, now)
        self.assertEqual(meta["match_date"], datetime.date(2026, 12, 10))


if __name__ == "__main__":
    unittest.main()
