# -*- coding: utf-8 -*-
"""索引回归：2026-12 查询优化建立的索引不能被后续建表/迁移悄悄丢掉。"""
import unittest

from sqlalchemy import text

from app.db.session import SessionLocal

EXPECTED = {
    "fixtures": {
        "ix_fixtures_home_date", "ix_fixtures_away_date",
        "ix_fixtures_league_date", "ix_fixtures_status_date",
        "ix_fixtures_date",
    },
    "predictions": {
        "ix_predictions_match_date", "ix_predictions_model_date",
    },
    "sfc_issues": {
        "ix_sfc_issues_sale_end",
    },
    "sfc_issue_matches": {
        "ix_sfc_matches_kickoff",
    },
    "jc_history_matches": {
        "ix_jc_hist_date", "ix_jc_hist_league_date",
        "ix_jc_hist_num", "ix_jc_hist_names",
    },
}


class IndexRegressionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = SessionLocal()
        try:
            rows = cls.db.execute(text("""
                SELECT TABLE_NAME, INDEX_NAME
                FROM information_schema.statistics
                WHERE TABLE_SCHEMA = DATABASE()
            """)).all()
        except Exception as e:
            cls.db.close()
            raise unittest.SkipTest(f"本地库不可用，跳过索引检查: {e}")
        cls.have = {}
        for table, index in rows:
            cls.have.setdefault(table, set()).add(index)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def test_expected_indexes_present(self):
        missing = []
        for table, names in EXPECTED.items():
            got = self.have.get(table, set())
            for n in sorted(names - got):
                missing.append(f"{table}.{n}")
        self.assertEqual(missing, [], f"缺索引: {missing}")


if __name__ == "__main__":
    unittest.main()
