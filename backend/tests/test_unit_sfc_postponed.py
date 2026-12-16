# -*- coding: utf-8 -*-
"""胜负14 官方彩果 *（取消/延期）的判分与补赛展示。

🔴 口径：
  · * 是体彩的最终裁定，票面不判对错，也不拿补赛改写成 3/1/0；
  · 补赛若使用同一 fixture_id 且已同步成完赛，只附带 makeup 供页面显示比分；
  · 延期场连“已出赛果”都不算（scored_count 不含）。
"""
import unittest
from datetime import datetime

from app.services import sfc_archive_service as s


def _row(no=1, cz="*", status="PST", ft=(None, None), goals=(None, None)):
    return {
        "id": no, "no": no, "fixture_id": None,
        "league": "测试联赛", "home": f"主{no}", "away": f"客{no}",
        "match_date": "2026-12-01", "kickoff_at": None, "predict_at": None,
        "cz_result": cz, "cz_score": "*" if cz == "*" else "2-1",
        "cz_half_score": None,
        "had_h": 2.1, "had_d": 3.2, "had_a": 3.5,
        "mkt_h": 2.0, "mkt_d": 3.4, "mkt_a": 3.8,
        "prob_home": 0.5, "prob_draw": 0.3, "prob_away": 0.2,
        "lam_home": 1.5, "lam_away": 1.1, "llm_win": "主胜",
        "status_short": status,
        "goals_home": goals[0], "goals_away": goals[1],
        "fulltime_home": ft[0], "fulltime_away": ft[1],
    }


class RowOutcomePostponedTest(unittest.TestCase):
    def test_asterisk_stays_postponed_without_makeup(self):
        o = s._row_outcome(_row())
        self.assertEqual(o["result"], "*")
        self.assertTrue(o["postponed"])
        self.assertIsNone(o["makeup"])
        self.assertIsNone(o["score"])

    def test_finished_fixture_is_makeup_not_official_result(self):
        # 补赛踢完：官方彩果仍是 *；makeup 只用于展示。
        o = s._row_outcome(_row(status="FT", ft=(2, 1)))
        self.assertEqual(o["result"], "*")
        self.assertTrue(o["postponed"])
        self.assertEqual(o["makeup"], {"result": "3", "score": "2-1"})
        # 不能因为补赛有比分就把这场算成已出赛果
        self.assertIsNone(o["score"])

    def test_postponed_match_out_does_not_carry_official_hit(self):
        r = _row(no=10, status="FT", ft=(0, 2))
        r["_picks"] = s._picks(r)
        out = s._match_out(r)
        self.assertTrue(out["postponed"])
        self.assertEqual(out["result"], "*")
        self.assertEqual(out["makeup"], {"result": "0", "score": "0-2"})
        # 五个头都不判对错
        for cell in out["cells"].values():
            self.assertIsNone(cell["hit"])

    def test_issue_out_counts_postponed_separately(self):
        post = _row(no=1)
        normal = _row(no=2, cz="3", status="FT", ft=(2, 1))
        rows = [post, normal]
        for r in rows:
            r["_picks"] = s._picks(r)

        meta = {
            "issue": "26999", "lottery_draw_result": "* 3",
            "lottery_name": "胜负14", "sale_end": datetime.now(),
            "draw_time": datetime.now(), "archived_at": datetime.now(),
            "total_count": 2, "total_sale_amount": None,
            "rj_sale_amount": None, "lottery_prize_json": None,
        }
        d = s._issue_out(meta, rows, backtest={"status": "missing"})
        self.assertEqual(d["postponed_count"], 1)
        self.assertEqual(d["scored_count"], 1)
        self.assertTrue(d["matches"][0]["postponed"])
        self.assertFalse(d["matches"][1]["postponed"])
        self.assertTrue(any("延期" in b for b in d["bullets"]))


if __name__ == "__main__":
    unittest.main()
