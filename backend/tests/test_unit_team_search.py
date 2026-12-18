# -*- coding: utf-8 -*-
"""历史页搜索扩词：短名 / 英文 / 模糊匹配。

历史表存全称，用户搜「皇马」「巴萨」「Barcelona」。这里锁住三件事：
  1. 人工别名命中后只查别名目标，不把原词带回去（否则「曼联」会捞到「安曼联」）；
  2. 英文经 teams 翻中文，或直接命中英文别名；
  3. 胜负14 的缩写（皇马/巴萨/塞维利）能由全称/英文正确落位。
"""
import unittest

from sqlalchemy import create_engine, text

from app.services import jc_history_service
from app.services import team_search_service as svc


class ExpandTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        with cls.engine.begin() as c:
            c.execute(text("CREATE TABLE jc_history_matches (home TEXT, away TEXT)"))
            c.execute(text("CREATE TABLE sfc_issue_matches (home TEXT, away TEXT)"))
            c.execute(text("CREATE TABLE teams (name TEXT, name_zh TEXT, code TEXT)"))
            c.execute(text(
                "INSERT INTO jc_history_matches (home, away) VALUES "
                "('皇家马德里','巴塞罗那'), ('曼彻斯特联','塞维利亚'), "
                "('拜仁慕尼黑','多特蒙德')"))
            c.execute(text(
                "INSERT INTO sfc_issue_matches (home, away) VALUES "
                "('皇马','巴萨'), ('巴萨B','塞维利'), ('曼联','拜仁')"))
            c.execute(text(
                "INSERT INTO teams (name, name_zh, code) VALUES "
                "('Real Madrid','皇家马德里','REA'), "
                "('Barcelona','巴萨','BAR'), "
                "('Sevilla','塞维利亚','SEV'), "
                "('Bayern München','拜仁慕尼黑','BAY')"))

    def setUp(self):
        svc._pool_cache.clear()
        self.db = self.engine.connect()

    def tearDown(self):
        self.db.close()

    def _expand(self, q, table="jc_history_matches"):
        return svc.expand(self.db, q, table)

    def test_chinese_short_name_maps_to_full_name(self):
        frags, exact = self._expand("皇马")
        self.assertTrue(exact)
        self.assertEqual(frags, ["皇家马德里"])

    def test_barca_short_name_is_not_subsequence(self):
        # 巴萨 -> 巴塞罗那 缺「萨」，只能靠别名表；这条防以后误删别名。
        self.assertFalse(svc._loose_match("巴萨", "巴塞罗那"))
        frags, exact = self._expand("巴萨")
        self.assertTrue(exact)
        self.assertEqual(frags, ["巴塞罗那"])

    def test_english_uses_alias_table(self):
        self.assertEqual(self._expand("Real Madrid"), (["皇家马德里"], True))
        self.assertEqual(self._expand("Barcelona"), (["巴塞罗那"], True))

    def test_english_league_aliases(self):
        self.assertEqual(self._expand("Premier League"), (["英超"], True))
        self.assertEqual(self._expand("La Liga"), (["西甲"], True))

    def test_english_dynamic_via_teams_table(self):
        frags, exact = self._expand("Sevilla")
        self.assertFalse(exact)
        self.assertIn("塞维利亚", frags)

    def test_sfc_abbreviation_alias(self):
        self.assertEqual(self._expand("皇马", "sfc_issue_matches"), (["皇马"], True))
        self.assertEqual(self._expand("Real Madrid", "sfc_issue_matches"), (["皇马"], True))
        frags, exact = self._expand("巴萨", "sfc_issue_matches")
        self.assertTrue(exact)
        self.assertEqual(frags, ["巴萨", "巴萨B"])

    def test_sfc_english_dynamic_prefix(self):
        frags, exact = self._expand("Sevilla", "sfc_issue_matches")
        self.assertFalse(exact)
        self.assertIn("塞维利", frags)


class WhereClauseTest(unittest.TestCase):
    def test_exact_alias_drops_raw_query(self):
        sql, params = jc_history_service._where(
            None, None, None, "曼联",
            q_fragments=["曼彻斯特联"], q_exact=True)
        values = list(params.values())
        self.assertIn("%曼彻斯特联%", values)
        self.assertNotIn("%曼联%", values)
        self.assertNotIn("match_num", sql)

    def test_fuzzy_keeps_raw_and_fragments(self):
        sql, params = jc_history_service._where(
            None, None, None, "巴萨",
            q_fragments=["巴塞罗那"], q_exact=False)
        values = list(params.values())
        self.assertIn("%巴萨%", values)
        self.assertIn("%巴塞罗那%", values)
        self.assertIn("match_num", sql)


if __name__ == "__main__":
    unittest.main()
