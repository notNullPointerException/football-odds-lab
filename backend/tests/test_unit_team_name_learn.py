# -*- coding: utf-8 -*-
"""自动学名（team_id -> 历史中文名）与青年队标记的单测。

2026-12-17 26185 的根因：teams.name_zh 为空时，体彩中文全称/简称对不上
fixtures 里的英文队名，fixture_id 判不出。修复不是再手写别名，而是从
【已经关联过 fixture 的中文源】自动学出每支队被叫过的名字，并让候选
按这组名字比较。这里锁住三件事：
  1. 名字指向多支队时的取舍（宁可丢，不能锁错）；
  2. 候选带多名字时能取最高分；
  3. 「荷兰」和「荷兰U17」不能打平。
"""
import unittest

from app.services import jc_match_service as jms


def _cand(fid, home_id, away_id, home_zh, away_zh,
          home_zhs=None, away_zhs=None):
    return {
        "id": fid, "home_id": home_id, "away_id": away_id,
        "home_zh": home_zh, "away_zh": away_zh,
        "home_zhs": set(home_zhs) if home_zhs is not None else {home_zh},
        "away_zhs": set(away_zhs) if away_zhs is not None else {away_zh},
        "home_name": home_zh, "away_name": away_zh,
        "home_raw": home_zh, "away_raw": away_zh,
        "home_code": None, "away_code": None,
        "league_name": "L",
    }


class MergeNameRowsTest(unittest.TestCase):
    def test_unique_name_and_whitespace(self):
        out = jms._merge_name_rows([(505, "国 际 米 兰"), (505, "国米")])
        self.assertEqual(out, {505: {"国际米兰", "国米"}})

    def test_majority_wins_obvious_conflict(self):
        # 「桑德兰」实测 39 条指向 746(桑德兰)、1 条错指向 397(中日德兰)
        rows = [(746, "桑德兰")] * 39 + [(397, "桑德兰")]
        out = jms._merge_name_rows(rows)
        self.assertEqual(out, {746: {"桑德兰"}})

    def test_close_conflict_dropped(self):
        # 两支不同的队恰好同一个中文名：不能猜
        out = jms._merge_name_rows([(7618, "比格尔斯韦德"), (7700, "比格尔斯韦德")])
        self.assertEqual(out, {})

    def test_three_vs_one_kept(self):
        out = jms._merge_name_rows([(1, "某队")] * 3 + [(2, "某队")])
        self.assertEqual(out, {1: {"某队"}})


class VariantScoringTest(unittest.TestCase):
    def test_variant_with_learned_full_name_resolves(self):
        """26185 第 9 场：name_zh 为空，靠历史中文名「北西兰/库奥皮奥」判出。"""
        cands = [
            _cand(1636458, 398, 1165, "FC Nordsjaelland", "KuPS",
                  home_zhs={"北西兰"}, away_zhs={"库奥皮", "库奥皮奥"}),
            _cand(1636384, 499, 2240, "亚特兰大", "米亚尔比",
                  home_zhs={"亚特兰大"}, away_zhs={"米亚尔比"}),
        ]
        r = jms._decide(cands, "北西兰", "库奥皮", scope="当日", scope_long="当日")
        self.assertEqual(r["fixture_id"], 1636458)
        self.assertIn("1.00", r["how"])

    def test_youth_marker_breaks_tie(self):
        """「德国 vs 荷兰」不能被「Malta U17 vs 荷兰U17」拉成平手。"""
        cands = [
            _cand(1528990, 25, 1118, "德国", "荷兰",
                  home_zhs={"德国"}, away_zhs={"荷兰"}),
            _cand(1559502, 17964, 12514, "Malta U17", "荷兰U17",
                  home_zhs={"Malta U17"}, away_zhs={"荷兰U17"}),
        ]
        r = jms._decide(cands, "德国", "荷兰", scope="当日", scope_long="当日")
        self.assertEqual(r["fixture_id"], 1528990)

    def test_same_youth_marker_not_penalized(self):
        cands = [
            _cand(1, 1, 2, "德国U17", "荷兰U17",
                  home_zhs={"德国U17"}, away_zhs={"荷兰U17"}),
        ]
        r = jms._decide(cands, "德国U17", "荷兰U17", scope="当日", scope_long="当日")
        self.assertEqual(r["fixture_id"], 1)

    def test_women_marker_synonyms_not_penalized(self):
        """「女足/女子/女」是同一个标记，不能因为写法不同白降权。"""
        self.assertEqual(jms._variant_factor("荷兰女足", "荷兰女子"), 1.0)
        self.assertEqual(jms._variant_factor("荷兰女足", "荷兰"), 0.25)
        self.assertEqual(jms._variant_factor("德国B队", "德国预备队"), 1.0)

    def test_ambiguous_tie_still_unresolved(self):
        """没有额外信号时，两个 1.00 仍然判不出 —— 安全优先。"""
        cands = [
            _cand(1, 25, 1118, "德国", "荷兰"),
            _cand(2, 25, 1118, "德国", "荷兰"),
        ]
        r = jms._decide(cands, "德国", "荷兰", scope="当日", scope_long="当日")
        self.assertIsNone(r["fixture_id"])
        self.assertIn("平手", r["how"])


class ResolveByDayVariantTest(unittest.TestCase):
    def test_resolves_without_manual_alias(self):
        cands = [
            _cand(1636458, 398, 1165, "FC Nordsjaelland", "KuPS",
                  home_zhs={"北西兰"}, away_zhs={"库奥皮", "库奥皮奥"}),
        ]
        r = jms.resolve_by_day(None, "北西兰", "库奥皮", "2026-12-18",
                               num="9", cands=cands, aliases={})
        self.assertEqual(r["fixture_id"], 1636458)
        self.assertIn("当日唯一", r["how"])


class FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class FakeDB:
    """只按 SQL 关键字返回四类源数据，证明 _learned_team_names 的接线。"""

    def execute(self, stmt):
        sql = str(stmt)
        if "FROM teams" in sql:
            return FakeResult([(505, "国米")])
        if "odds_snapshots" in sql:
            return FakeResult([(398, 1165, "北西兰 vs 库奥皮奥")])
        if "jc_play_snapshots" in sql:
            return FakeResult([])
        if "history_predictions" in sql:
            return FakeResult([])
        if "sfc_issue_matches" in sql:
            return FakeResult([])
        return FakeResult([])


class LearnedSourcesTest(unittest.TestCase):
    def setUp(self):
        # 别的测试可能已经用真实 DB 建过缓存，先清掉，保证这里读到 FakeDB
        jms.invalidate_learned_names()

    def tearDown(self):
        # 全局缓存不能留 FakeDB 的数据给别的测试
        jms.invalidate_learned_names()

    def test_build_from_sources_and_cache(self):
        out = jms._learned_team_names(FakeDB())
        self.assertIn("国米", out[505])
        self.assertIn("北西兰", out[398])
        self.assertIn("库奥皮奥", out[1165])
        # 第二次必须读缓存（再传一个只含不同数据的 db 也不会变）
        again = jms._learned_team_names(FakeDB())
        self.assertIs(again, out)


if __name__ == "__main__":
    unittest.main()
