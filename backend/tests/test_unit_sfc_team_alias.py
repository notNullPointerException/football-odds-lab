# -*- coding: utf-8 -*-
"""胜负14队名别名 + 「停售后补预测」标记的单测。

别名表是【确定信号】：中文全称/简称 -> teams.id，精确命中就不必再过
MIN_SCORE/MARGIN。2026-12-17 的 26185 第 9/10 场就是因为全称和
teams.name_zh 的简称对不上，fixture_id 为 NULL，公共结果整期出不来。
"""
import unittest
from datetime import datetime

from app.services import jc_match_service as jms
from app.services import sfc_archive_service as archive


def _cand(fid, home_id, away_id, home_zh, away_zh):
    return {
        "id": fid, "home_id": home_id, "away_id": away_id,
        "home_zh": home_zh, "away_zh": away_zh,
        "home_name": home_zh, "away_name": away_zh,
        "home_raw": home_zh, "away_raw": away_zh,
        "home_code": None, "away_code": None,
        "league_name": "L", "date": datetime(2026, 12, 18, 4, 0),
    }


class AliasFileTest(unittest.TestCase):
    def test_load_aliases_from_repo_file(self):
        aliases = jms.load_team_aliases()
        # 26185 的四支球队必须在表里，否则本期又会缺 fixture_id。
        for name in ("北西兰", "库奥皮", "帕福斯", "哈茨"):
            self.assertIn(name, aliases)
            self.assertIsInstance(aliases[name], int)

    def test_alias_key_strips_whitespace_only(self):
        self.assertEqual(jms._alias_key(" 国 际 米 兰 "), "国际米兰")
        # 不做模糊归一化：别名是确定信号，错一个字就不该命中。
        self.assertNotEqual(jms._alias_key("国际米兰"), "国米")


class AliasNarrowTest(unittest.TestCase):
    def setUp(self):
        self.cands = [
            _cand(1, 398, 1165, "北西兰", "库奥皮"),
            _cand(2, 3403, 254, "帕福斯", "哈茨"),
            _cand(3, 60, 62, "西布罗姆维奇", "谢菲尔德联"),
        ]
        self.aliases = jms.load_team_aliases()

    def test_both_sides_narrow_to_single(self):
        out, why = jms._alias_narrow(
            self.cands, "北西兰", "库奥皮", self.aliases)
        self.assertEqual([c["id"] for c in out], [1])
        self.assertIn("北西兰->#398", why)
        self.assertIn("库奥皮->#1165", why)

    def test_one_side_also_narrows(self):
        out, why = jms._alias_narrow(
            self.cands, "北西兰", "查无此队", self.aliases)
        self.assertEqual([c["id"] for c in out], [1])
        self.assertIn("主 北西兰->#398", why or "")

    def test_no_alias_leaves_candidates_untouched(self):
        out, why = jms._alias_narrow(
            self.cands, "某队", "另一队", {"别的队": 1})
        self.assertIsNone(out)
        self.assertIsNone(why)

    def test_contradictory_alias_returns_empty_not_none(self):
        # 主客两侧都命中却缩成空 = 别名/日期矛盾。返回 [] 让调用方退回原候选，
        # 不能拿一条坏别名把本来能匹配的比赛判死。
        out, why = jms._alias_narrow(
            self.cands, "北西兰", "哈茨", self.aliases)
        self.assertEqual(out, [])
        self.assertTrue(why)


class ResolveByDayAliasTest(unittest.TestCase):
    def test_alias_locks_fixture_without_fuzzy_scoring(self):
        """全称/简称对不上时（北西兰 vs 中日兰这类），别名必须直接锁定。"""
        cands = [_cand(1, 398, 1165, "北西兰", "库奥皮"),
                 _cand(2, 3403, 254, "帕福斯", "哈茨")]
        r = jms.resolve_by_day(None, "北西兰", "库奥皮", "2026-12-18",
                               num="9", cands=cands,
                               aliases={"北西兰": 398, "库奥皮": 1165})
        self.assertEqual(r["fixture_id"], 1)
        self.assertIn("队名别名锁定", r["how"])


class OfficialLateNosTest(unittest.TestCase):
    def _pub(self, payload):
        per_match = [{"match_no": i + 1, "selection": ["3"]} for i in range(14)]
        return {"version": 2, "source": "admin", "published_at": None,
                "payload": {**payload, "ticket": {
                    "per_match": per_match, "notes": 1, "cost": 2,
                    "n_double": 0, "n_triple": 0, "n_single": 14}}}

    def test_late_nos_exposed_sorted_and_deduplicated(self):
        out = archive._official_out(self._pub(
            {"late": True, "late_pred_nos": [10, 9, 10]}))
        self.assertTrue(out["late"])
        self.assertEqual(out["late_nos"], [9, 10])

    def test_no_late_flag_gives_empty_list(self):
        out = archive._official_out(self._pub({}))
        self.assertFalse(out["late"])
        self.assertEqual(out["late_nos"], [])

    def test_garbage_late_values_dropped(self):
        out = archive._official_out(self._pub(
            {"late_pred_nos": ["9", "x", None, ""]}))
        self.assertEqual(out["late_nos"], [9])


if __name__ == "__main__":
    unittest.main()
