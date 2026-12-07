# -*- coding: utf-8 -*-
"""HTTP 冒烟测试（需要本机 uvicorn 127.0.0.1:8000）。

只读：不写库、不改配置、不触发预测。服务器没起时整组 skip，
所以 `python -m unittest discover -s tests` 在任何环境都能跑完。
"""
import random
import time
import unittest
import uuid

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
            ("/cs-support.svg", "<svg"),
            ("/maintenance.html", "contact@zq168ai.com"),
        ]:
            r = self.c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn(needle, r.text, path)

    def test_login_guest_support_and_captcha_placeholders(self):
        r = self.c.get("/login.html")
        html = r.text
        # 注册：邮箱和邮箱验证码紧挨着，中间不能再隔密码框
        i_cap = html.index('id="reg-captcha"')
        i_email = html.index('id="reg-email"')
        i_code = html.index('id="reg-email-code"')
        self.assertLess(i_cap, i_email)
        self.assertLess(i_email, i_code)
        self.assertNotIn('type="password"', html[i_email:i_code])
        # 图形验证码加载期间是转圈，不是破图
        self.assertIn("captcha-spinner", html)
        self.assertIn(".captcha-box.ready", html)
        # 未登录也能联系客服：登录页自带访客聊天窗，不依赖登录态
        self.assertIn('id="cs-guest-modal"', html)
        self.assertIn("游客咨询", html)
        self.assertIn("cs_guest_token", html)
        self.assertIn("/api/cs/guest/session", html)

        idx = self.c.get("/").text
        self.assertIn('login.html?v=18&cs=1', idx)
        self.assertIn("cap-spin", idx)
        self.assertLess(idx.index('id="reg-email"'), idx.index('id="reg-email-code"'))

    # ---------------- 系统错误兜底（不向用户泄露内部细节） ----------------
    def test_friendly_404(self):
        r = self.c.get("/api/definitely-no-such-endpoint")
        self.assertEqual(r.status_code, 404)
        self.assertIn("不存在", r.json().get("detail", ""))
        self.assertNotIn("Not Found", r.text)

    def test_friendly_validation_error(self):
        r = self.c.get("/api/fixtures", params={"page": 0})
        self.assertEqual(r.status_code, 422)
        detail = r.json().get("detail", "")
        self.assertIn("参数", detail)
        self.assertIn("客服", detail)
        self.assertNotIn("greater_than_equal", r.text)

    def test_menus(self):
        r = self.c.get("/api/auth/menus")
        self.assertEqual(r.status_code, 200)
        self.assertIsInstance(r.json(), (list, dict))

    def test_admin_requires_auth(self):
        r = self.c.get("/api/auth/admin/users")
        self.assertIn(r.status_code, (401, 403))

    # ---------------- 邮箱找回密码（只做零副作用校验） ----------------
    def _fresh_ip(self):
        # 直接连本机时 client_ip() 认 CF-Connecting-IP；
        # 用 TEST-NET-2 随机地址，避免多次跑测试把限流桶打满
        return {"CF-Connecting-IP": f"198.51.100.{random.randint(1, 254)}"}

    def test_email_recovery_ui(self):
        r = self.c.get("/login.html")
        for needle in ('id="panel-forgot"', 'id="reg-email"', 'id="login-agree"',
                       'id="btn-send-code"', 'id="reg-email-code"',
                       'id="btn-send-reg-email-code"', "忘记密码",
                       "redirectToMaintenanceIfDown"):
            self.assertIn(needle, r.text, needle)
        r = self.c.get("/index.html")
        for needle in ('id="reg-email-code"', 'id="btn-send-reg-email-code"',
                       "contact@zq168ai.com", "/maintenance.html"):
            self.assertIn(needle, r.text, needle)
        r = self.c.get("/center.html")
        for needle in ('id="btn-email-action"', 'id="btn-password-action"',
                       "绑定邮箱", "修改密码"):
            self.assertIn(needle, r.text, needle)
        # 绑定/换绑和改密码都走独立页面，个人中心不再常驻表单卡片
        self.assertNotIn('id="email-card"', r.text)
        self.assertNotIn("找回邮箱", r.text)
        self.assertNotIn('id="bind-email"', r.text)
        r = self.c.get("/bind-email.html")
        for needle in ('id="bind-email"', 'id="bind-code"',
                       'id="btn-send-bind-code"', "绑定邮箱"):
            self.assertIn(needle, r.text, needle)
        r = self.c.get("/change-password.html")
        for needle in ('id="pwd-old"', 'id="pwd-new"', 'id="pwd-confirm"',
                       "修改密码"):
            self.assertIn(needle, r.text, needle)
        r = self.c.get("/legal.html")
        for needle in ("Resend", "邮箱", "验证码", "2026-12-07"):
            self.assertIn(needle, r.text, needle)

    def test_login_requires_privacy_consent(self):
        r = self.c.post("/api/auth/login", json={
            "username": "__smoke_no_such_user__", "password": "abc12345",
            "privacy_agree": False,
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("隐私政策", r.json().get("detail", ""))

    def test_register_requires_email_and_privacy(self):
        headers = self._fresh_ip()
        r = self.c.post("/api/auth/register", headers=headers, json={
            "username": "__smk", "password": "abc12345", "privacy_agree": True,
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("邮箱", r.json().get("detail", ""))

        r = self.c.post("/api/auth/register", headers=headers, json={
            "username": "__smk", "email": "smoke@example.com",
            "password": "abc12345", "privacy_agree": False,
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("隐私政策", r.json().get("detail", ""))

    def test_register_requires_email_code(self):
        """格式正确、勾了隐私，但没有邮箱验证码 → 不允许注册。"""
        r = self.c.post("/api/auth/register", headers=self._fresh_ip(), json={
            "username": "__" + uuid.uuid4().hex[:6],
            "email": f"verify-{uuid.uuid4().hex[:8]}@example.com",
            "password": "abc12345", "privacy_agree": True,
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("邮箱验证码", r.json().get("detail", ""))

    def test_register_code_rejects_bad_captcha(self):
        r = self.c.post("/api/auth/email/register-code", headers=self._fresh_ip(), json={
            "email": "verify-smoke@example.com", "captcha_id": "nope",
            "captcha_code": "XXXX",
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("验证码", r.json().get("detail", ""))

    def test_forgot_rejects_bad_captcha_without_sending(self):
        r = self.c.post("/api/auth/password/forgot", headers=self._fresh_ip(), json={
            "email": "smoke@example.com", "captcha_id": "nope",
            "captcha_code": "XXXX",
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("验证码", r.json().get("detail", ""))

    def test_reset_rejects_bad_code(self):
        r = self.c.post("/api/auth/password/reset", headers=self._fresh_ip(), json={
            "email": f"nobody-{uuid.uuid4().hex[:8]}@example.com",
            "code": "123456", "new_password": "abc12345",
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("验证码", r.json().get("detail", ""))

    def test_bind_email_requires_auth(self):
        r = self.c.post("/api/auth/email/bind", json={
            "email": "smoke@example.com", "password": "abc12345",
        })
        self.assertEqual(r.status_code, 401)

    def test_bind_email_code_requires_auth(self):
        r = self.c.post("/api/auth/email/bind-code", json={
            "email": "smoke@example.com", "password": "abc12345",
        })
        self.assertEqual(r.status_code, 401)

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
        self.assertGreater(s["market_fav_n"], 0)
        self.assertIn("market_fav_pct", s)
        # 每行市场块来自真实收盘赔率；模型块没有真实记录就是 null
        for x in d["data"]:
            if x["odds"]["h"] is not None:
                self.assertIsNotNone(x["market"])
                self.assertAlmostEqual(sum(x["market"]["prob"].values()), 1.0, places=3)
            self.assertIn("model", x)
        cov = d["model_coverage"]
        self.assertGreater(cov["total"], 0)
        self.assertFalse(cov["error"])
        self.assertEqual(cov["page_matched"],
                         sum(1 for x in d["data"] if x["model"] is not None))
        # S 档真实统计随历史接口返回（与竞彩页精选同一份）
        ps = d["pick_stats"]
        self.assertIsNotNone(ps)
        self.assertGreater(ps["sample"], 80000)
        self.assertTrue(any(t["tier"] == "S" and t["n"] > 0 for t in ps["tiers"]))

    def test_jc_history_model_only(self):
        r = self.c.get("/api/jc/history", params={
            "page": 1, "page_size": 10, "settled": 1, "model_only": 1})
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertGreater(d["total"], 0)
        self.assertLessEqual(d["total"], d["model_coverage"]["total"])
        for x in d["data"]:
            self.assertIsNotNone(x["model"])
            self.assertIn(x["model"]["match_source"], ("match_num", "team_name"))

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
