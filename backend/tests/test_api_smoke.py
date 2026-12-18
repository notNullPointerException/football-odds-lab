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
        # 注册协议：平台只给建议，不构成实际投注
        self.assertIn("《服务条款》", html)
        self.assertIn("平台仅提供数据分析与预测建议，不构成实际投注", html)

        idx = self.c.get("/").text
        self.assertIn('login.html?v=22&cs=1', idx)
        self.assertIn("cap-spin", idx)
        self.assertLess(idx.index('id="reg-email"'), idx.index('id="reg-email-code"'))
        self.assertIn("《服务条款》", idx)
        self.assertIn("平台仅提供数据分析与预测建议，不构成实际投注", idx)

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
        for needle in ('id="panel-forgot"', 'id="reg-email"', 'id="reg-agree"',
                       'id="btn-send-code"', 'id="reg-email-code"',
                       'id="btn-send-reg-email-code"', "忘记密码",
                       "6-12位", "redirectToMaintenanceIfDown"):
            self.assertIn(needle, r.text, needle)
        # 登录不再要求勾隐私，勾选框只保留在注册面板
        self.assertNotIn('id="login-agree"', r.text)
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
                       "修改密码", "6-12位"):
            self.assertIn(needle, r.text, needle)
        r = self.c.get("/legal.html")
        for needle in ("Resend", "邮箱", "验证码", "2026-12-07", "不构成实际投注", "不参与、不组织、不代购"):
            self.assertIn(needle, r.text, needle)

    def test_login_does_not_require_privacy_consent(self):
        # 不传 privacy_agree 也应继续走到验证码校验（而不是被隐私勾选拦下）
        r = self.c.post("/api/auth/login", headers=self._fresh_ip(), json={
            "username": "__smoke_no_such_user__", "password": "abc12345",
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("验证码", r.json().get("detail", ""))

    def test_register_requires_email_and_privacy(self):
        headers = self._fresh_ip()
        r = self.c.post("/api/auth/register", headers=headers, json={
            "username": "__smk", "password": "Kp7mQ2xR", "privacy_agree": True,
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("邮箱", r.json().get("detail", ""))

        r = self.c.post("/api/auth/register", headers=headers, json={
            "username": "__smk", "email": "smoke@example.com",
            "password": "Kp7mQ2xR", "privacy_agree": False,
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("隐私政策", r.json().get("detail", ""))

    def test_register_requires_email_code(self):
        """格式正确、勾了隐私，但没有邮箱验证码 → 不允许注册。"""
        r = self.c.post("/api/auth/register", headers=self._fresh_ip(), json={
            "username": "__" + uuid.uuid4().hex[:6],
            "email": f"verify-{uuid.uuid4().hex[:8]}@example.com",
            "password": "Kp7mQ2xR", "privacy_agree": True,
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("邮箱验证码", r.json().get("detail", ""))

    def test_register_rejects_weak_password(self):
        r = self.c.post("/api/auth/register", headers=self._fresh_ip(), json={
            "username": "__" + uuid.uuid4().hex[:6],
            "email": f"weak-{uuid.uuid4().hex[:8]}@example.com",
            "password": "12345678", "privacy_agree": True,
        })
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("密码太简单", r.json().get("detail", ""))

    def test_register_requires_6_to_12_char_password(self):
        for pwd in ("Ab3de", "Kp7mQ2xR9XyZ3"):
            r = self.c.post("/api/auth/register", headers=self._fresh_ip(), json={
                "username": "__" + uuid.uuid4().hex[:6],
                "email": f"len-{uuid.uuid4().hex[:8]}@example.com",
                "password": pwd, "privacy_agree": True,
            })
            self.assertEqual(r.status_code, 400, r.text)
            self.assertIn("6-12位", r.json().get("detail", ""))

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
            "code": "123456", "new_password": "Kp7mQ2xR",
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
                self.assertIsInstance(m.get("league_code"), str)
                color = m.get("league_color")
                if color is not None:
                    self.assertRegex(color, r"^#[0-9A-F]{6}$")
                logo = m.get("league_logo")
                if logo is not None:
                    self.assertRegex(logo, r"^/league-logos/\d+\.png$")
                self.assertIsInstance(m.get("single"), bool)
                self.assertIsInstance(m.get("single_pools"), list)
                for name in m["single_pools"]:
                    self.assertIn(name, ("had", "hhad"))
                    self.assertTrue((m.get(name) or {}).get("single"))
                if m.get("had") is not None:
                    self.assertIsInstance(m["had"].get("single"), bool)
                if m.get("hhad") is not None:
                    self.assertIsInstance(m["hhad"].get("single"), bool)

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
            self.assertIsInstance(pk.get("single"), bool)
            # 精选卡与赛事行共用联赛主题，不能在格式化时丢掉颜色/图标。
            self.assertEqual(pk.get("league_color"), m.get("league_color"))
            self.assertEqual(pk.get("league_logo"), m.get("league_logo"))
            # 精选腿=胜平负，单关状态只能取 HAD，不能被 HHAD 的单关带偏
            self.assertEqual(pk["single"], bool(had.get("single")))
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
            self.assertEqual(x["status"], "finished")
            self.assertFalse(x["postponed"])
        s = d["summary"]
        self.assertAlmostEqual(s["home_pct"] + s["draw_pct"] + s["away_pct"], 1.0, places=3)
        self.assertGreater(s["market_fav_n"], 0)
        self.assertIn("market_fav_pct", s)
        self.assertIn("postponed", s)
        self.assertIn("pending", s)
        # 每行市场块来自真实收盘赔率；模型块没有真实记录就是 null
        for x in d["data"]:
            if x["odds"]["h"] is not None:
                self.assertIsNotNone(x["market"])
                self.assertAlmostEqual(sum(x["market"]["prob"].values()), 1.0, places=3)
                # 每场历史都应带统一形状的回放模型，不再是空态
                p = x.get("prediction")
                self.assertIsNotNone(p, x["match_id"])
                self.assertAlmostEqual(sum(p["xgb"]["prob"].values()), 1.0, places=3)
                self.assertEqual(p["xgb"]["model_label"], "市场模型")
                self.assertIn("basic", p)
                self.assertIn("llm", p)
                self.assertIn("result", p)
            self.assertIn("model", x)
        hs = d.get("history_stats") or {}
        self.assertGreater(hs.get("forecast", {}).get("total"), 80000)
        self.assertGreater(hs.get("tiers") and hs["tiers"][0]["rate"], 0.80)
        # 比赛日回顾：默认取最近一个有赛果的比赛日，供历史页顶部展示
        ds = d.get("day_summary")
        self.assertIsNotNone(ds)
        self.assertTrue(ds["latest"])
        self.assertEqual(len(ds["date"]), 10)
        self.assertGreater(ds["total"], 0)
        self.assertLessEqual(ds["predicted"], ds["settled"])
        self.assertEqual(ds["hits"] + ds["misses"], ds["predicted"])
        self.assertIn("by_side", ds)
        self.assertIn("result_dist", ds)
        # 冷门复盘：未中逐场数据 + 按收盘概率推算的预期冷门数
        self.assertEqual(len(ds["miss_list"]), ds["misses"])
        self.assertGreaterEqual(ds["expected_misses"], 0)
        self.assertLessEqual(ds["expected_misses"], ds["predicted"])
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

    def test_jc_history_day_summary_for_date(self):
        latest = self.c.get("/api/jc/history", params={
            "page": 1, "page_size": 1}).json()["day_summary"]
        d = self.c.get("/api/jc/history", params={
            "start": latest["date"], "end": latest["date"], "page_size": 1}).json()
        ds = d["day_summary"]
        self.assertEqual(ds["date"], latest["date"])
        self.assertTrue(ds["latest"])
        self.assertGreater(ds["total"], 0)
        self.assertIn("postponed", ds)
        self.assertIn("pending", ds)
        self.assertLessEqual(ds["settled"] + ds["postponed"] + ds["pending"],
                             ds["total"])

    def test_jc_history_keyword(self):
        r = self.c.get("/api/jc/history", params={"q": "阿森纳", "page_size": 5})
        self.assertEqual(r.status_code, 200)
        self.assertGreater(r.json()["total"], 0)

    def test_jc_history_invalid_date(self):
        for params in ({"start": "2025-13-01"}, {"end": "abc"}, {"start": "2025/01/01"}):
            r = self.c.get("/api/jc/history", params=params)
            self.assertEqual(r.status_code, 400, params)

    def test_jc_history_requires_auth_remote(self):
        # 本机直连免 token；带 CF 头模拟公网匿名请求必须 401
        for path in ("/api/jc/history?page=1&page_size=1", "/api/jc/history/meta"):
            r = self.c.get(path, headers=self._fresh_ip())
            self.assertEqual(r.status_code, 401, path)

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

    def test_sfc_live_issues_and_second_issue(self):
        """官网同时卖两期时：列表能列出两期，第二期有独立停售时间和 14 场。

        上游只卖一期时跳过（不是失败）；两期都用同一套字段，前端靠 current 区分本期。
        """
        r = self.c.get("/api/sfc/matches")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        issues = d.get("live_issues")
        if not isinstance(issues, list) or len(issues) < 2:
            self.skipTest("当前官网只有一期在售")
        self.assertEqual(sum(1 for x in issues if x.get("current")), 1)
        second = next(x for x in issues if not x.get("current"))
        self.assertRegex(str(second.get("issue") or ""), r"^\d{5,6}$")
        self.assertTrue(second.get("sale_end"))
        self.assertEqual(second.get("total_count"), 14)

        r2 = self.c.get(f"/api/sfc/live/{second['issue']}")
        self.assertEqual(r2.status_code, 200)
        d2 = r2.json()
        self.assertEqual(str(d2.get("issue")), str(second["issue"]))
        self.assertEqual(d2.get("sale_end"), second.get("sale_end"))
        self.assertEqual(len(d2.get("matches") or []), 14)
        self.assertEqual(d2.get("total_count"), len(d2["matches"]))

        # 不存在/已停售的期号必须 404，不能拿当前期冒充
        r3 = self.c.get("/api/sfc/live/99999")
        self.assertEqual(r3.status_code, 404)

    def test_sfc_issues(self):
        r = self.c.get("/api/sfc/issues")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertTrue(d)
        preds = [m.get("prediction") for issue in d.get("data") or []
                 for m in issue.get("matches") or []]
        self.assertTrue(preds)
        # 有赔率的场次必须有市场模型；与竞彩历史同形
        for p in preds:
            if p is not None:
                self.assertEqual(p["xgb"]["model_label"], "市场模型")
                self.assertIn("history", p)
        self.assertGreater((d.get("history_stats") or {}).get("total", 0), 18000)

    def test_sfc_review_bundle(self):
        r = self.c.get("/api/sfc/review")
        self.assertEqual(r.status_code, 200)
        self.assertIn("no-store", (r.headers.get("cache-control") or "").lower())
        d = r.json()
        # 历史页只返回最近已开奖期的收盘赔率复盘；本期复式走 /api/sfc/current
        self.assertNotIn("current", d)
        # 未开奖且已让位给下一期的原票：开奖前也要能看到（本机=受信视角）
        self.assertIn("undrawn", d)
        self.assertIsInstance(d["undrawn"], list)
        for u in d["undrawn"]:
            self.assertEqual(u["status"], "ready")
            self.assertEqual(len(u["ticket"]["per_match"]), 14)
            self.assertEqual(len(u["matches"]), 14)
            self.assertIn("不会按赛果修改", u["note"])
        latest = d.get("latest") or {}
        self.assertIn(latest.get("status"), ("ready", "missing", "running", "error"))
        if latest.get("status") == "ready":
            t = latest["ticket"]
            self.assertEqual(t["cost"], t["notes"] * 2)
            self.assertGreaterEqual(t["cost"], 128)
            self.assertLessEqual(t["cost"], 512)
            self.assertEqual(len(t["per_match"]), 14)
            self.assertEqual(len(latest["matches"]), 14)
            self.assertIn(t.get("odds_src"), ("jc", "mkt", "pinnacle", "official"))
            for m in latest["matches"]:
                self.assertIn(m["review_type"],
                              ("miss", "saved", "ok", "data_gap", "postponed"))
                if m["review_type"] != "ok":
                    self.assertTrue((m.get("summary") or "").strip())

    def test_sfc_current(self):
        # 本机直连 = 受信视角（会员视图；管理员另有预览）。公网游客必须 401。
        r = self.c.get("/api/sfc/current", headers=self._fresh_ip())
        self.assertEqual(r.status_code, 401)
        self.assertIn("会员", r.json().get("detail", ""))

        r = self.c.get("/api/sfc/current")
        self.assertEqual(r.status_code, 200)
        self.assertIn("no-store", (r.headers.get("cache-control") or "").lower())
        d = r.json()
        self.assertIn(d.get("status"),
                      ("pending", "generating", "missing", "ready", "error"))
        self.assertIn("publish_at", d)
        self.assertIn("seconds_until_publish", d)
        if d.get("status") == "ready":
            t = d["ticket"]
            self.assertEqual(t["cost"], t["notes"] * 2)
            self.assertGreaterEqual(t["cost"], 128)
            self.assertLessEqual(t["cost"], 512)
            self.assertEqual(len(t["per_match"]), 14)
            self.assertGreater(t.get("p_all", 0), 0)
            self.assertLessEqual(t.get("p_all", 0), 1)
            self.assertIn("pred", d.get("odds_src") or "")
            self.assertGreaterEqual(d.get("version") or 0, 1)
        else:
            self.assertNotIn("ticket", d)
            if d.get("status") == "pending":
                self.assertFalse(d.get("visible"))
                self.assertGreater(d.get("seconds_until_publish") or 0, 0)

    def test_sfc_current_publish_requires_admin(self):
        r = self.c.post("/api/sfc/current/publish", headers=self._fresh_ip())
        self.assertIn(r.status_code, (401, 403))
        self.assertNotIn("ticket", r.text)

    def test_sfc_matches_hides_details_from_guests(self):
        r = self.c.get("/api/sfc/matches", headers=self._fresh_ip())
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertTrue(d.get("detail_locked"))
        self.assertEqual(d.get("detail_lock"), "guest")
        # 本机直连仍拿完整字段，供 tools/scheduler 复用
        full = self.c.get("/api/sfc/matches")
        self.assertEqual(full.status_code, 200)
        full_d = full.json()
        self.assertFalse(full_d.get("detail_locked"))
        full_ms = full_d.get("matches") or []
        for i, m in enumerate(d.get("matches") or []):
            # 只锁模型/LLM 分析；赔率（had/book/eu）对游客公开
            self.assertIsNone(m.get("pred"))
            self.assertIsNone(m.get("llm"))
            f = full_ms[i]
            self.assertEqual(m.get("had"), f.get("had"))
            self.assertEqual(m.get("book"), f.get("book"))
            self.assertEqual(m.get("eu"), f.get("eu"))
        # 至少验证一次赔率没有被剥空（本期有 3 场已开胜平负）
        self.assertTrue(any((m.get("had") or m.get("book") or m.get("eu"))
                            for m in full_ms))

    def test_sfc_review_stats(self):
        r = self.c.get("/api/sfc/review/stats", params={"limit": 5})
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertIsInstance(d.get("tags"), list)
        self.assertIn("types", d)

    def test_sfc_review_refresh_requires_admin(self):
        r = self.c.post("/api/sfc/review/refresh")
        self.assertIn(r.status_code, (401, 403))
        self.assertNotIn("started", r.text)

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
