# -*- coding: utf-8 -*-
"""历史预测列表：当前未开奖胜负14 的逐场详情，只给 admin / 本机调度器。

用户口径（2026-12-08）：
  · 公共结果由 admin 统一生成，所有会员看到同一份；
  · 非会员和游客看不到逐场详情 —— /api/predictions 不能成为后门；
  · 已开奖的历史期不受影响。

这里只测“会不会加上那条 NOT IN”和“按谁的身份加”，
真正的 SQL 结果由冒烟/功能测试覆盖（需要 DB）。
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException
from starlette.requests import Request

from app.api import predictions as api


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value

    def fetchall(self):
        return self.value or []


class _DB:
    def __init__(self):
        self.sql = []
        self.params = []

    def execute(self, stmt, params=None):
        self.sql.append(str(stmt))
        self.params.append(params or {})
        return _Result(0 if len(self.sql) == 1 else [])


def _req(remote: bool) -> Request:
    headers = [(b"x-forwarded-for", b"203.0.113.9")] if remote else []
    scope = {
        "type": "http", "method": "GET", "path": "/api/predictions",
        "headers": headers, "query_string": b"",
        "client": ("127.0.0.1" if not remote else "10.0.0.5", 12345),
    }
    return Request(scope)


class GetPredictionsFilterTest(unittest.TestCase):
    def _run(self, show, ids):
        db = _DB()
        with mock.patch.object(api, "_current_sfc_fixture_ids",
                               return_value=ids), \
                mock.patch("app.api.predictions.context_for_fixtures",
                           return_value={}):
            api._get_predictions_sync(db, None, None, 1, 20, show)
        return db

    def test_show_current_keeps_old_query(self):
        db = self._run(True, [111, 222])
        self.assertEqual(len(db.sql), 2)
        self.assertNotIn("NOT IN", db.sql[0])
        self.assertNotIn("NOT IN", db.sql[1])

    def test_hide_current_excludes_fixture_ids(self):
        db = self._run(False, [111, 222])
        for sql in db.sql:
            self.assertIn(
                "p.fixture_id NOT IN (:sfcfid0,:sfcfid1)", sql)
        for params in db.params:
            self.assertEqual(params["sfcfid0"], 111)
            self.assertEqual(params["sfcfid1"], 222)

    def test_no_current_issue_adds_nothing(self):
        db = self._run(False, [])
        for sql in db.sql:
            self.assertNotIn("NOT IN", sql)


class GetPredictionsIdentityTest(unittest.TestCase):
    """有登录态按角色判；没有登录态才认本机直连。"""

    def _show(self, user, remote):
        seen = {}

        def fake_sync(db, date, category, page, page_size, show):
            seen["show"] = show
            return {"data": []}

        with mock.patch.object(api, "_get_predictions_sync", fake_sync):
            asyncio.run(api.get_predictions(
                _req(remote), None, None, 1, 20, db=object(), user=user))
        return seen["show"]

    def test_remote_admin_sees_current(self):
        self.assertTrue(self._show(SimpleNamespace(role="admin"), True))

    def test_remote_member_hidden(self):
        self.assertFalse(self._show(SimpleNamespace(role="user"), True))

    def test_local_scheduler_sees_current(self):
        self.assertTrue(self._show(None, False))

    def test_local_logged_in_member_still_hidden(self):
        # 本机浏览器登录成会员，不能靠 localhost 把公共结果看出来
        self.assertFalse(self._show(SimpleNamespace(role="user"), False))


class PredictGateTest(unittest.TestCase):
    """当前胜负14期：admin/本机可跑，普通会员不行；停售后【不】用 409 拦。

    用户 2026-12-08：「截止后谁都不能跑，没有任何意义，本地跑无所谓」。
    停售只锁公共结果（publish_current），不锁分析运行。
    """

    def _call(self, user, remote=False, closed=True):
        async def go():
            with mock.patch.object(
                    api.sfc_review_service, "current_sfc_fixture_state",
                    return_value={"is_current": True, "closed": closed}), \
                    mock.patch.object(api, "hit", return_value=False):
                return await api.predict_match(
                    1635744, _req(remote), user=user)

        try:
            asyncio.run(go())
        except HTTPException as e:
            return e
        return None

    def test_local_after_cutoff_not_blocked(self):
        e = self._call(None, remote=False, closed=True)
        # 通过了停售/角色闸门，随后被限速拦下（429），不是 409
        self.assertEqual(e.status_code, 429)

    def test_admin_after_cutoff_not_blocked(self):
        e = self._call(SimpleNamespace(role="admin", id=1), remote=True,
                       closed=True)
        self.assertEqual(e.status_code, 429)

    def test_member_after_cutoff_still_admin_only(self):
        e = self._call(SimpleNamespace(role="user", id=3), remote=True,
                       closed=True)
        self.assertEqual(e.status_code, 403)

    def test_guest_after_cutoff_still_login_required(self):
        e = self._call(None, remote=True, closed=True)
        self.assertEqual(e.status_code, 401)


if __name__ == "__main__":
    unittest.main()
