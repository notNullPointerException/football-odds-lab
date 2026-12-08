# -*- coding: utf-8 -*-
"""用户名/邮箱唯一性 HTTP 回归：用户名唯一，邮箱也全局唯一。

覆盖用户 2026-12-07 明确的规则：
- 注册时用户名、邮箱都不能和已有账号重复（大小写也不放过）。
- 登录用户换绑邮箱时，不能抢别人已经绑定的邮箱。
- 同一个用户重复提交自己的邮箱是幂等的，不报「被占用」。

只做会被前置唯一性检查拦下的请求，不会真的发邮件；临时用户精确清理。
需要本机 uvicorn 127.0.0.1:8000，未启动时整组 skip。
"""
import random
import unittest
import uuid

import httpx

from app.api.auth import create_token, hash_password
from app.db.session import SessionLocal
from app.models.user import User

BASE = "http://127.0.0.1:8000"


class EmailUniqueHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = httpx.Client(base_url=BASE, timeout=30)
        try:
            r = cls.c.get("/api/health")
            if r.status_code != 200:
                raise RuntimeError(r.text)
        except Exception as e:
            raise unittest.SkipTest(f"本地服务未启动，跳过 HTTP 唯一性测试: {e}")

    @classmethod
    def tearDownClass(cls):
        cls.c.close()

    def setUp(self):
        self.db = SessionLocal()
        tag = uuid.uuid4().hex
        # 用户名最长 8 位：u + 7 位十六进制
        self.a_name = "u" + tag[:7]
        self.b_name = "v" + tag[7:14]
        self.a_email = f"uniq-a-{tag}@example.com"
        self.b_email = f"uniq-b-{tag}@example.com"
        self.password = "Kp7mQ2xR"
        self.a = User(username=self.a_name, email=self.a_email,
                      password_hash=hash_password(self.password),
                      role="user", is_active=True)
        self.b = User(username=self.b_name, email=self.b_email,
                      password_hash=hash_password(self.password),
                      role="user", is_active=True)
        self.db.add_all([self.a, self.b])
        self.db.commit()
        self.db.refresh(self.a)
        self.db.refresh(self.b)
        self.a_id, self.b_id = self.a.id, self.b.id

    def tearDown(self):
        try:
            self.db.query(User).filter(
                User.id.in_([self.a_id, self.b_id])).delete(
                synchronize_session=False)
            self.db.commit()
        finally:
            self.db.close()

    def _fresh_ip(self):
        return {"CF-Connecting-IP": f"198.51.100.{random.randint(1, 254)}"}

    def test_register_rejects_duplicate_username_case_insensitive(self):
        r = self.c.post("/api/auth/register", headers=self._fresh_ip(), json={
            "username": self.a_name.upper(),
            "email": f"new-{uuid.uuid4().hex}@example.com",
            "password": self.password,
            "privacy_agree": True,
        })
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("用户名已存在", r.json().get("detail", ""))

    def test_register_rejects_duplicate_email_case_insensitive(self):
        r = self.c.post("/api/auth/register", headers=self._fresh_ip(), json={
            "username": "w" + uuid.uuid4().hex[:7],
            "email": self.a_email.upper(),
            "password": self.password,
            "privacy_agree": True,
        })
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("该邮箱已被其他账号使用", r.json().get("detail", ""))

    def test_bind_email_cannot_steal_another_users_email(self):
        h = {"Authorization": "Bearer " + create_token(self.b_id)}
        # 1) 发码阶段就必须拦住，不能真的往 A 的邮箱发验证码
        r = self.c.post("/api/auth/email/bind-code", headers=h, json={
            "email": self.a_email.upper(), "password": self.password,
        })
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("该邮箱已被其他账号使用", r.json().get("detail", ""))

        # 2) 直接提交换绑也必须拦住，且两边邮箱都不变
        r = self.c.post("/api/auth/email/bind", headers=h, json={
            "email": self.a_email.upper(), "password": self.password,
            "code": "000000",
        })
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("该邮箱已被其他账号使用", r.json().get("detail", ""))
        self.db.expire_all()
        a_email = self.db.query(User.email).filter(User.id == self.a_id).scalar()
        b_email = self.db.query(User.email).filter(User.id == self.b_id).scalar()
        self.assertEqual(a_email, self.a_email)
        self.assertEqual(b_email, self.b_email)

        # 3) 同一个人重复提交自己的邮箱：幂等成功，不能误报被占用
        r = self.c.post("/api/auth/email/bind", headers=h, json={
            "email": self.b_email.upper(), "password": self.password,
            "code": "000000",
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json().get("changed"))


if __name__ == "__main__":
    unittest.main()
