# -*- coding: utf-8 -*-
"""HTTP 冒烟测试（需要本机 uvicorn 127.0.0.1:8000）。

只读：不写库、不改配置、不触发预测。服务器没起时整组 skip，
所以 `python -m unittest discover -s tests` 在任何环境都能跑完。
"""
import time
import unittest

import httpx

from app.services.pick_service import tier_of

BASE = "http://127.0.0.1:8000"


class ApiSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = httpx.Client(base_url=BASE, timeout=30)
        try:
            r = cls.c.get("/api/health")
            if r.status_code != 200:
                raise RuntimeError(r.text)
        except Exception as e:
            raise unittest.SkipTest(f"本地服务未启动，跳过 HTTP 冒烟: {e}")

    @classmethod
    def tearDownClass(cls):
        cls.c.close()

    # ---------------- 基础 ----------------
    def test_health(self):
        t = time.time()
        r = self.c.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "ok"})
        self.assertLess(time.time() - t, 1.0)

    def test_static_pages(self):
        for path, needle in [
            ("/", 'id="jc-picks"'),
            ("/", "高命中精选"),
            ("/login.html", "<html"),
            ("/center.html", "<html"),
            ("/audit.html", "<html"),
            ("/cs-admin.html", "<html"),
            ("/legal.html", "关于"),
        ]:
            r = self.c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn(needle, r.text, path)

    def test_menus(self):
        r = self.c.get("/api/auth/menus")
        self.assertEqual(r.status_code, 200)
        self.assertIsInstance(r.json(), (list, dict))

    def test_admin_requires_auth(self):
        r = self.c.get("/api/auth/admin/users")
        self.assertIn(r.status_code, (401, 403))

    # ---------------- 体彩实时盘口 + 精选 ----------------
    def test_jc_matches_shape_and_picks(self):
        r = self.c.get("/api/jc/matches")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertIn("days", d)
        self.assertEqual(d["total_count"], sum(x["count"] for x in d["days"]))
        self.assertEqual(d["total_count"], sum(len(x["matches"]) for x in d["days"]))
        for day in d["days"]:
            self.assertEqual(day["count"], len(day["matches"]))
            for m in day["matches"]:
                self.assertTrue(m["match_num"])
                self.assertTrue(m["home"] and m["away"])

        picks = d.get("picks")
        self.assertIsInstance(picks, list)
        self.assertLessEqual(len(picks), 12)

        stats = d.get("pick_stats") or {}
        tiers = {t["tier"]: t for t in stats.get("tiers") or []}
        self.assertEqual([t["tier"] for t in stats.get("tiers") or []], ["S", "A+", "A", "B"])
        self.assertGreater(stats.get("sample") or 0, 80000)

        all_m = {m["match_num"]: m for day in d["days"] for m in day["matches"]}
        for pk in picks:
            self.assertIn(pk["match_num"], all_m)
            m = all_m[pk["match_num"]]
            self.assertEqual(m["match_status"], "Selling")
            self.assertEqual(pk["fixture_id"], m.get("fixture_id"))
            had = m["had"]
            self.assertIsNotNone(had)
            self.assertEqual(pk["odds"], min(had["h"], had["d"], had["a"]))
            self.assertEqual(pk["side_label"], {"h": "主胜", "d": "平局", "a": "客胜"}[pk["side"]])
            self.assertLess(pk["odds"], 1.40)
            self.assertEqual(pk["tier"], tier_of(pk["odds"]))
            t = tiers[pk["tier"]]
            self.assertEqual(pk["hist_n"], t["n"])
            self.assertEqual(pk["hist_rate"], t["rate"])
            self.assertLessEqual(pk["ci_low"], pk["hist_rate"])
            self.assertGreaterEqual(pk["ci_high"], pk["hist_rate"])
            if pk["fixture_id"] is not None:
                self.assertIsInstance(pk["fixture_id"], int)
                self.assertGreater(pk["fixture_id"], 0)
        self.assertEqual([x["odds"] for x in picks], sorted(x["odds"] for x in picks))

    def test_jc_matches_cached_fast(self):
        self.c.get("/api/jc/matches")
        t = time.time()
        r = self.c.get("/api/jc/matches")
        self.assertEqual(r.status_code, 200)
        self.assertLess(time.time() - t, 2.0)
        self.assertTrue(r.json().get("cached"))

    # ---------------- 体彩历史 ----------------
    def test_jc_history_page(self):
        r = self.c.get("/api/jc/history", params={"page": 1, "page_size": 10, "settled": 1})
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["page"], 1)
        self.assertEqual(d["page_size"], 10)
        self.assertEqual(len(d["data"]), 10)
        self.assertGreater(d["total"], 80000)
        dates = [x["date"] for x in d["data"]]
        self.assertEqual(dates, sorted(dates, reverse=True))
        for x in d["data"]:
            self.assertIn(x["result"], ("3", "1", "0"))
            self.assertTrue(x["home"] and x["away"])
            self.assertIsInstance(x["match_id"], int)
        s = d["summary"]
        self.assertAlmostEqual(s["home_pct"] + s["draw_pct"] + s["away_pct"], 1.0, places=3)

    def test_jc_history_filters(self):
        r = self.c.get("/api/jc/history", params={
            "start": "2025-01-01", "end": "2025-12-31", "league": "英超",
            "page_size": 5, "settled": 1})
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertGreater(d["total"], 10)
        for x in d["data"]:
            self.assertTrue(x["date"].startswith("2025-"))
            self.assertEqual(x["league"], "英超")

    def test_jc_history_keyword(self):
        r = self.c.get("/api/jc/history", params={"q": "阿森纳", "page_size": 5})
        self.assertEqual(r.status_code, 200)
        self.assertGreater(r.json()["total"], 0)

    def test_jc_history_invalid_date(self):
        for params in ({"start": "2025-13-01"}, {"end": "abc"}, {"start": "2025/01/01"}):
            r = self.c.get("/api/jc/history", params=params)
            self.assertEqual(r.status_code, 400, params)

    def test_jc_history_meta(self):
        r = self.c.get("/api/jc/history/meta")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertGreater(d["total"], 80000)
        self.assertLessEqual(d["first_date"], "2015-01-01")
        self.assertGreaterEqual(d["last_date"], "2026-01-01")
        self.assertTrue(any(x["league"] == "英超" for x in d["leagues"]))

    # ---------------- 胜负14场 ----------------
    def test_sfc_matches(self):
        r = self.c.get("/api/sfc/matches")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertIn("issue", d)
        self.assertIn("sale_end", d)
        self.assertIn("matches", d)
        self.assertEqual(d["total_count"], len(d["matches"]))
        for m in d["matches"]:
            self.assertTrue(m["home"] and m["away"])
            self.assertIn("kickoff", m)

    def test_sfc_issues(self):
        r = self.c.get("/api/sfc/issues")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json())

    # ---------------- 其它只读面 ----------------
    def test_predictions_local(self):
        # 本机直连免 token（require_login_or_local），返回历史预测列表
        r = self.c.get("/api/predictions", params={"page": 1, "page_size": 2})
        self.assertEqual(r.status_code, 200)
        self.assertIn("data", r.json())

    def test_fixtures_and_dims(self):
        for path in ("/api/fixtures?page=1&page_size=2",
                     "/api/teams?page=1&page_size=2",
                     "/api/leagues?page=1&page_size=2"):
            r = self.c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn("data", r.json())


if __name__ == "__main__":
    unittest.main()
