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


class SfcBacktestFieldTest(unittest.TestCase):
    """历史列表必须带 backtest 摘要：ready/missing/official，且不返回奖金金额。"""

    @classmethod
    def setUpClass(cls):
        cls.db = SessionLocal()
        try:
            cls.r = s.list_issues(page=1, size=50)
        except Exception as e:
            cls.db.close()
            raise unittest.SkipTest(f"本地库不可用，跳过回测字段检查: {e}")
        cls.by_issue = {x["issue"]: x for x in cls.r.get("data") or []}
        if not cls.by_issue:
            cls.db.close()
            raise unittest.SkipTest("本地历史列表为空")

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def test_every_issue_has_backtest_summary(self):
        for issue, x in self.by_issue.items():
            self.assertIn("backtest", x, f"{issue} 缺 backtest 字段")
            b = x["backtest"] or {}
            self.assertIn(b.get("status"), ("ready", "missing", "official"),
                          f"{issue} 回测状态异常: {b.get('status')}")
            # 历史奖金乘注数会放大成假 ROI；接口只给命中场数，不给金额。
            self.assertNotIn("prize_amount", b, f"{issue} 不应返回奖金金额")
            if b.get("status") == "ready":
                self.assertRegex(str(b.get("face") or ""), r"^[013/]+$",
                                 f"{issue} 回测票面格式异常")
                self.assertGreater(int(b.get("notes") or 0), 0)
                self.assertGreater(int(b.get("cost") or 0), 0)
                self.assertIn(b.get("source"), ("jc", "mkt", "pinnacle"))
                self.assertIn("回测复算", b.get("label") or "")

    def test_ready_ticket_matches_db(self):
        row = self.db.execute(text(
            "SELECT t.issue, t.notes, t.cost, t.face, t.odds_src "
            "FROM sfc_tickets t "
            "WHERE t.kind = 'backtest' AND t.status = 'ready' "
            "  AND t.issue IN (SELECT issue FROM sfc_issues) "
            "ORDER BY t.issue DESC LIMIT 1"
        )).first()
        if not row:
            self.skipTest("本地没有回测票")
        issue, notes, cost, face, odds_src = row
        if issue not in self.by_issue:
            self.skipTest(f"最近回测期 {issue} 不在第一页")
        b = self.by_issue[issue]["backtest"]
        self.assertEqual(b["status"], "ready", f"{issue} 回测票未生效")
        self.assertEqual(b["notes"], int(notes), f"{issue} 注数不一致")
        self.assertEqual(b["cost"], int(cost), f"{issue} 金额不一致")
        self.assertEqual(b["face"], face, f"{issue} 票面不一致")
        self.assertEqual(b["source"], odds_src, f"{issue} 赔率来源不一致")

    def test_official_publication_hides_backtest(self):
        row = self.db.execute(text(
            "SELECT p.issue FROM sfc_publications p "
            "WHERE p.status = 'ready' ORDER BY p.issue DESC LIMIT 1"
        )).first()
        if not row:
            self.skipTest("本地没有已发布公共结果")
        issue = row[0]
        if issue not in self.by_issue:
            self.skipTest(f"最近发布期 {issue} 不在第一页")
        b = self.by_issue[issue]["backtest"]
        self.assertEqual(b["status"], "official",
                         f"{issue} 已有官方原票，不应再显示回测")


class SfcIssueReviewsTest(unittest.TestCase):
    """逐场复盘必须随 /api/sfc/issues 返回；历史期卡不再写死前端静态数据。"""

    @classmethod
    def setUpClass(cls):
        cls.db = SessionLocal()
        try:
            row = cls.db.execute(text(
                "SELECT issue FROM sfc_match_reviews "
                "WHERE review_type='miss' AND summary IS NOT NULL "
                "  AND TRIM(summary) <> '' "
                "ORDER BY CAST(issue AS UNSIGNED) DESC LIMIT 1"
            )).first()
        except Exception as e:
            cls.db.close()
            raise unittest.SkipTest(f"本地库不可用，跳过逐场复盘检查: {e}")
        if not row:
            cls.db.close()
            raise unittest.SkipTest("本地没有已生成正文明细的 miss 复盘")
        cls.issue = str(row[0])

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def test_reviews_returned_with_miss_summaries(self):
        d = s.get_issue_review(self.issue)
        self.assertIsNotNone(d, f"{self.issue} 应能从服务读回")
        reviews = d.get("reviews") or []
        self.assertTrue(reviews, f"{self.issue} 缺 reviews 字段")
        nos = [r["match_no"] for r in reviews]
        self.assertEqual(len(nos), len(set(nos)), f"{self.issue} 复盘场次重复")
        for r in reviews:
            self.assertIn("review_type", r)
            self.assertIn(r["review_type"],
                          ("miss", "saved", "ok", "data_gap", "postponed"))
            self.assertIn("actual_result", r)
            self.assertIn("ticket_selection", r)
        miss = [r for r in reviews if r["review_type"] == "miss"]
        self.assertTrue(miss, f"{self.issue} 应至少有一场 miss")
        self.assertTrue(any((r.get("summary") or "").strip() for r in miss),
                        f"{self.issue} 的 miss 场次应有输因正文")


if __name__ == "__main__":
    unittest.main()
