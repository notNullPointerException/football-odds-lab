# -*- coding: utf-8 -*-
"""胜负14场历史列表：只返回已开奖的期号（lottery_draw_result 非空）。"""
import unittest

from sqlalchemy import text

from app.db.session import SessionLocal
from app.services import sfc_archive_service as s


class SfcIssuesDrawnOnlyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = SessionLocal()
        try:
            cls.drawn = cls.db.execute(text(
                "SELECT COUNT(*) FROM sfc_issues "
                "WHERE lottery_draw_result IS NOT NULL AND TRIM(lottery_draw_result) <> ''"
            )).scalar() or 0
            cls.undrawn = [r[0] for r in cls.db.execute(text(
                "SELECT issue FROM sfc_issues "
                "WHERE lottery_draw_result IS NULL OR TRIM(lottery_draw_result) = '' "
                "LIMIT 20"
            ))]
        except Exception as e:
            cls.db.close()
            raise unittest.SkipTest(f"本地库不可用，跳过胜负14场历史检查: {e}")

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def test_only_drawn_issues(self):
        if not self.drawn:
            self.skipTest("本地 sfc_issues 没有已开奖期号")
        r = s.list_issues(page=1, size=100)
        self.assertEqual(r["total"], self.drawn, "总数必须只算已开奖期号")
        got = [x["issue"] for x in r["data"]]
        self.assertLessEqual(len(got), 100)
        for issue in self.undrawn:
            self.assertNotIn(issue, got, f"未开奖期号 {issue} 不应出现在历史列表")

        if got:
            ph = ",".join(f":i{i}" for i in range(len(got)))
            params = {f"i{i}": v for i, v in enumerate(got)}
            n = self.db.execute(text(
                f"SELECT COUNT(*) FROM sfc_issues WHERE issue IN ({ph}) "
                "AND lottery_draw_result IS NOT NULL AND TRIM(lottery_draw_result) <> ''"
            ), params).scalar()
            self.assertEqual(n, len(got), "返回的期号里有未开奖记录")

    def test_date_filter_also_drawn_only(self):
        latest = self.db.execute(text(
            "SELECT issue, DATE(sale_end) FROM sfc_issues "
            "WHERE lottery_draw_result IS NOT NULL AND TRIM(lottery_draw_result) <> '' "
            "AND sale_end IS NOT NULL ORDER BY sale_end DESC LIMIT 1"
        )).first()
        if not latest:
            self.skipTest("没有带停售日的已开奖期号")
        issue, day = latest
        r = s.list_issues(page=1, size=100, date=str(day))
        self.assertIn(issue, [x["issue"] for x in r["data"]])
        for x in r["data"]:
            n = self.db.execute(text(
                "SELECT COUNT(*) FROM sfc_issues WHERE issue = :i "
                "AND lottery_draw_result IS NOT NULL AND TRIM(lottery_draw_result) <> ''"
            ), {"i": x["issue"]}).scalar()
            self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main()
