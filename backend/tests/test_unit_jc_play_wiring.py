# -*- coding: utf-8 -*-
"""predict_fixture 必须把五项玩法 plays 带进返回结果（全外部调用打桩）。"""
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

import prediction.predict as p


class _Model:
    def __init__(self, proba=None, pred=None):
        self._p = proba
        self._v = pred

    def predict_proba(self, X):
        return np.array([self._p])

    def predict(self, X):
        return np.array([self._v])


LLM = {
    "win": "主胜", "win_pct": "60%", "score": "2-0",
    "handicap_num": 2, "handicap_team": "主队",
    "ou_type": "大", "ou_line": "2.5",
    "brief": "测试", "core_data": "", "deep_report": "",
}


def _db():
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = MagicMock(_mapping={
        "id": 123, "home_id": 1, "away_id": 2, "league_id": 3, "season": 2026,
        "date": "2026-12-10 20:00:00", "timestamp": 1765368000,
        "goals_home": None, "goals_away": None,
        "home_name": "主队", "away_name": "客队",
        "home_logo": "", "away_logo": "", "league_name": "测试联赛",
    })
    return db


def _models():
    return {
        "win": _Model(proba=[0.05, 0.13, 0.82]),
        "over25": _Model(proba=[0.4, 0.6]),
        "lambda_home": _Model(pred=2.4),
        "lambda_away": _Model(pred=0.6),
    }


JC = {"match_num": "周一001",
      "had": {"h": 1.25, "d": 5.2, "a": 9.0,
              "p_h": 0.8, "p_d": 0.14, "p_a": 0.06},
      "hhad": {"h": 2.1, "d": 3.6, "a": 2.8,
               "p_h": 0.43, "p_d": 0.25, "p_a": 0.32,
               "line": -1, "side": "主队让"}}


class PredictWiringTest(unittest.TestCase):
    def test_result_contains_plays(self):
        with patch.object(p, "extract_features_for_fixture", return_value={}), \
             patch.object(p, "_load_feature_cols", return_value=[]), \
             patch.object(p, "_load_best_models", return_value=(_models(), "GLOBAL")), \
             patch.object(p, "_fetch_odds", return_value=None), \
             patch.object(p, "_fetch_jc_odds", return_value=JC), \
             patch.object(p, "_fetch_team_recent_via_api",
                          return_value="5胜3平2负 进15球"), \
             patch.object(p, "_fetch_standings_text", return_value="排名3 积20分"), \
             patch.object(p, "_fetch_lineups_text",
                          return_value="未获取到确认首发。"), \
             patch.object(p, "_fetch_injuries_data",
                          return_value=("伤停名单:\n主队: A | B\n客队: C",
                                        {1: {9}})), \
             patch.object(p, "_call_llm", return_value=LLM), \
             patch.object(p, "_save_prediction", return_value=None), \
             patch("app.services.context_service.context_for_fixtures",
                   return_value={123: {"rest_days_home": 3, "rest_days_away": 5,
                                       "xg5_home": 2.0, "xg5_away": 1.0,
                                       "h2h": [{"result": "W"}]}}):
            result = p.predict_fixture(123, _db())

        self.assertIsNotNone(result)
        plays = result.get("plays")
        self.assertIsInstance(plays, dict)
        for key in ("had", "hhad", "ttg", "crs", "hafu"):
            self.assertIn(key, plays)
        self.assertAlmostEqual(plays["had"]["options"][0]["prob"], 0.80, places=4)
        self.assertEqual(plays["anchor"], "jc")
        self.assertEqual(plays["hhad"]["line"], -1.0)
        self.assertEqual(len(plays["crs"]["options"]), 2)
        self.assertIn("difficulty", plays)

    def test_plays_failure_does_not_break_prediction(self):
        with patch.object(p, "extract_features_for_fixture", return_value={}), \
             patch.object(p, "_load_feature_cols", return_value=[]), \
             patch.object(p, "_load_best_models", return_value=(_models(), "GLOBAL")), \
             patch.object(p, "_fetch_odds", return_value=None), \
             patch.object(p, "_fetch_jc_odds", return_value=None), \
             patch.object(p, "_fetch_team_recent_via_api", return_value="无"), \
             patch.object(p, "_fetch_standings_text", return_value="无积分榜数据"), \
             patch.object(p, "_fetch_lineups_text", return_value="未获取到确认首发。"), \
             patch.object(p, "_fetch_injuries_data",
                          return_value=("伤停数据获取失败。", {})), \
             patch.object(p, "_call_llm", return_value=LLM), \
             patch.object(p, "_save_prediction", return_value=None), \
             patch.object(p, "build_plays", side_effect=RuntimeError("boom")):
            result = p.predict_fixture(123, _db())

        self.assertIsNotNone(result)
        self.assertIsNone(result.get("plays"))
        self.assertEqual(result["win_home"], 0.82)


if __name__ == "__main__":
    unittest.main()
