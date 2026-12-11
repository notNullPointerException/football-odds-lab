# -*- coding: utf-8 -*-
"""胜负14场历史列表：已开奖 + 已停售等开奖的期号都要返回，仍在售的当前期不返回。"""
import unittest
from datetime import datetime

from sqlalchemy import text

from app.db.session import SessionLocal
from app.services import sfc_archive_service as s


class SfcIssuesStoppedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = SessionLocal()
        cls.now = datetime.now()
        try:
            cls.included = cls.db.execute(text(
                "SELECT COUNT(*) FROM sfc_issues i "
                "WHERE TRIM(COALESCE(i.lottery_draw_result, '')) <> '' "
                "   OR (i.sale_end IS NOT NULL AND i.sale_end <= :now "
                "       AND EXISTS (SELECT 1 FROM sfc_issue_matches m "
                "                   WHERE m.issue = i.issue))"
            ), {"now": cls.now}).scalar() or 0
            cls.open_issues = [r[0] for r in cls.db.execute(text(
                "SELECT i.issue FROM sfc_issues i "
                "WHERE TRIM(COALESCE(i.lottery_draw_result, '')) = '' "
                "  AND i.sale_end IS NOT NULL AND i.sale_end > :now"
            ), {"now": cls.now})]
        except Exception as e:
            cls.db.close()
            raise unittest.SkipTest(f"本地库不可用，跳过胜负14场历史检查: {e}")

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def test_includes_stopped_and_drawn_excludes_open(self):
        if not self.included:
            self.skipTest("本地 sfc_issues 没有已开奖/已停售期号")
        r = s.list_issues(page=1, size=100)
        self.assertEqual(r["total"], self.included,
                         "总数必须包含已开奖 + 已停售等开奖的期号")
        got = [x["issue"] for x in r["data"]]
        self.assertLessEqual(len(got), 100)
        for issue in self.open_issues:
            self.assertNotIn(issue, got, f"仍在售期号 {issue} 不应出现在历史列表")

        # 2026-12-11 用户口径：历史按【期号】倒序，未开奖/停售时间都不能插队。
        nums = [int(x) for x in got if x.isdigit()]
        self.assertEqual(nums, sorted(nums, reverse=True),
                         f"历史期号没有按期号倒序: {got[:10]}")

        if got:
            ph = ",".join(f":i{i}" for i in range(len(got)))
            params = {f"i{i}": v for i, v in enumerate(got)}
            params["now"] = self.now
            bad = [r[0] for r in self.db.execute(text(
                f"SELECT i.issue FROM sfc_issues i WHERE i.issue IN ({ph}) "
                "AND TRIM(COALESCE(i.lottery_draw_result, '')) = '' "
                "AND (i.sale_end IS NULL OR i.sale_end > :now)"
            ), params)]
            self.assertFalse(bad, f"返回了未停售的期号: {bad}")

        by_issue = {x["issue"]: x for x in r["data"]}
        for issue in got:
            if issue not in by_issue:
                continue
            n = self.db.execute(text(
                "SELECT COUNT(*) FROM sfc_issues "
                "WHERE issue = :i AND TRIM(COALESCE(lottery_draw_result, '')) <> ''"
            ), {"i": issue}).scalar()
            self.assertEqual(by_issue[issue]["drawn"], bool(n),
                             f"{issue} 的 drawn 标记与库不一致")

    def test_date_filter_includes_stopped_issue(self):
        latest = self.db.execute(text(
            "SELECT i.issue, DATE(i.sale_end) FROM sfc_issues i "
            "WHERE i.sale_end IS NOT NULL AND i.sale_end <= :now "
            "  AND (TRIM(COALESCE(i.lottery_draw_result, '')) <> '' "
            "       OR EXISTS (SELECT 1 FROM sfc_issue_matches m "
            "                  WHERE m.issue = i.issue)) "
            "ORDER BY i.sale_end DESC LIMIT 1"
        ), {"now": self.now}).first()
        if not latest:
            self.skipTest("没有已停售的期号")
        issue, day = latest
        r = s.list_issues(page=1, size=100, date=str(day))
        self.assertIn(issue, [x["issue"] for x in r["data"]])


if __name__ == "__main__":
    unittest.main()
