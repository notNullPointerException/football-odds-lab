# -*- coding: utf-8 -*-
"""个人中心修改密码 HTTP 回归：旧密码校验、新密码规则、旧会话失效。

需要本机 uvicorn 127.0.0.1:8000，未启动时整组 skip；临时用户精确清理。
"""
import unittest
import uuid

import httpx

from app.api.auth import create_token, hash_password, verify_password
from app.db.session import SessionLocal
from app.models.user import User

BASE = "http://127.0.0.1:8000"
OLD = "OldPass1"
NEW = "NewPass8XyZ"


class ChangePasswordHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = httpx.Client(base_url=BASE, timeout=30)
        try:
            r = cls.c.get("/api/health")
            if r.status_code != 200:
                raise RuntimeError(r.text)
        except Exception as e:
            raise unittest.SkipTest(f"本地服务未启动，跳过 HTTP 修改密码测试: {e}")

    @classmethod
    def tearDownClass(cls):
        cls.c.close()

    def setUp(self):
        self.db = SessionLocal()
        self.user = User(
            username="p" + uuid.uuid4().hex[:7],
            email=f"pwd-{uuid.uuid4().hex}@example.com",
            password_hash=hash_password(OLD),
            role="user", is_active=True,
        )
        self.db.add(self.user)
        self.db.commit()
        self.db.refresh(self.user)
        self.uid = self.user.id

    def tearDown(self):
        try:
            self.db.query(User).filter(User.id == self.uid).delete(
                synchronize_session=False)
            self.db.commit()
        finally:
            self.db.close()

    def _post(self, token, old, new):
        return self.c.post("/api/auth/password/change", headers={
            "Authorization": "Bearer " + token,
        }, json={"old_password": old, "new_password": new})

    def test_change_password_rules_and_session_revocation(self):
        token = create_token(self.uid)

        r = self._post(token, "WrongPass1", NEW)
        self.assertEqual(r.status_code, 401, r.text)
        self.assertEqual(r.json().get("detail"), "当前密码错误")

        r = self._post(token, OLD, "12345678")
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("密码太简单", r.json().get("detail", ""))

        r = self._post(token, OLD, "Kp7mQ2xR9XyZ3")
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("6-12位", r.json().get("detail", ""))

        r = self._post(token, OLD, OLD)
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("不能和当前密码相同", r.json().get("detail", ""))

        r = self._post(token, OLD, NEW)
        self.assertEqual(r.status_code, 200, r.text)
        new_token = r.json().get("token")
        self.assertTrue(new_token)
        self.assertNotEqual(new_token, token)

        # 旧 token 立刻失效，接口返回的新 token 继续可用
        r = self.c.get("/api/auth/me", headers={
            "Authorization": "Bearer " + token})
        self.assertEqual(r.status_code, 401, r.text)
        r = self.c.get("/api/auth/me", headers={
            "Authorization": "Bearer " + new_token})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json().get("username"), self.user.username)

        # 库里只留新密码的 bcrypt，旧密码已不可用。
        # 先 rollback 结束旧事务：MySQL REPEATABLE READ 会一直读到建用户时的快照。
        self.db.rollback()
        user = self.db.query(User).filter(User.id == self.uid).first()
        self.assertTrue(verify_password(NEW, user.password_hash))
        self.assertFalse(verify_password(OLD, user.password_hash))

    def test_legacy_long_old_password_can_still_change(self):
        """登录/旧密码不受 6-12 位限制，已有长密码用户仍能改密。"""
        token = create_token(self.uid)
        self.db.query(User).filter(User.id == self.uid).update(
            {"password_hash": hash_password("LegacyPass1")},
            synchronize_session=False,
        )
        self.db.commit()

        r = self._post(token, "LegacyPass1", "Nw7kQ2xR")
        self.assertEqual(r.status_code, 200, r.text)

        self.db.rollback()
        user = self.db.query(User).filter(User.id == self.uid).first()
        self.assertTrue(verify_password("Nw7kQ2xR", user.password_hash))


if __name__ == "__main__":
    unittest.main()
