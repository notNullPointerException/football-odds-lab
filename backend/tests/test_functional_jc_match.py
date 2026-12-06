# -*- coding: utf-8 -*-
"""批量 fixture 解析与逐场解析的等价性（2026-12 批量优化的回归护栏）。

线上链路 `_resolve_fixture_ids` 走 resolve_batch（每销售日一次候选查询）；
这里拿同一份实时数据逐场再算一遍，两边 fixture_id 必须一致。
"""
import unittest

import httpx

from app.db.session import SessionLocal
from app.services import jc_match_service as s

BASE = "http://127.0.0.1:8000"


class BatchResolveEquivalenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            d = httpx.get(BASE + "/api/jc/matches", timeout=30).json()
        except Exception as e:
            raise unittest.SkipTest(f"本地服务未启动，跳过: {e}")
        if not d.get("days"):
            raise unittest.SkipTest("当前没有在售赛事")
        cls.payload = d
        cls.db = SessionLocal()

    @classmethod
    def tearDownClass(cls):
        cls.db.close()

    def test_batch_equals_individual(self):
        checked = 0
        for day in self.payload["days"]:
            for m in day["matches"]:
                r = s.resolve(
                    self.db, m.get("home", ""), m.get("away", ""), m.get("kickoff", ""),
                    day=day["business_date"], num=m.get("match_num"),
                    home_code=m.get("home_code"), away_code=m.get("away_code"))
                self.assertEqual(
                    r["fixture_id"], m.get("fixture_id"),
                    f"{m.get('match_num')} {m.get('home')} vs {m.get('away')}: "
                    f"逐场={r} 批量={m.get('fixture_id')}")
                checked += 1
        self.assertGreater(checked, 0)

    def test_preload_day_candidates_buckets(self):
        dates = [x["business_date"] for x in self.payload["days"]]
        buckets = s.preload_day_candidates(self.db, dates + ["not-a-date"])
        for d in dates:
            self.assertIn(d, buckets)
            self.assertIsInstance(buckets[d], list)
        # 解析失败的日期不该凭空建桶
        self.assertNotIn("not-a-date", buckets)
        self.assertGreater(sum(len(v) for v in buckets.values()), 0)

    def test_sfc_preload_equivalence(self):
        """胜负彩兜底路径：传预加载候选 vs 不传，结果必须一致。"""
        try:
            sfc = httpx.get(BASE + "/api/sfc/matches", timeout=30).json()
        except Exception as e:
            raise unittest.SkipTest(e)
        matches = sfc.get("matches") or []
        if not matches:
            raise unittest.SkipTest("当前没有胜负彩期次")
        days = [m.get("startTime") or m.get("match_date") for m in matches]
        buckets = s.preload_day_candidates(self.db, days)
        checked = 0
        for m in matches:
            day = str(m.get("startTime") or m.get("match_date") or "").strip()[:10]
            cands = buckets.get(day)
            if cands is None:
                continue
            a = s.resolve_by_day(self.db, m.get("home", ""), m.get("away", ""), day,
                                 num=m.get("no"), cands=cands)
            b = s.resolve_by_day(self.db, m.get("home", ""), m.get("away", ""), day,
                                 num=m.get("no"))
            self.assertEqual(a["fixture_id"], b["fixture_id"],
                             f"{day} {m.get('home')} vs {m.get('away')}: {a} != {b}")
            checked += 1
        self.assertGreater(checked, 0)


if __name__ == "__main__":
    unittest.main()
