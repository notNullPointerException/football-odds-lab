# -*- coding: utf-8 -*-
"""邮箱格式 / 找回验证码单元测试（不写数据库）。"""
import unittest
import uuid

from fastapi import HTTPException

from app.api.auth import _ensure_can_change_email
from app.core.redis_client import get_redis
from app.models.user import User
from app.services.mail_service import is_valid_email, mask_email, normalize_email
from app.services.password_reset_service import (
    CooldownError,
    PURPOSE_BIND,
    PURPOSE_REGISTER,
    PURPOSE_RESET,
    _code_key,
    _email_hash,
    discard,
    request_code,
    verify_code,
)


class EmailFormatTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_email("  Foo@Example.COM "), "foo@example.com")
        self.assertEqual(normalize_email(None), "")

    def test_valid(self):
        for e in ("a@b.com", "a+b@qq.com", "first.last@example.co.uk",
                  "USER@Example.COM"):
            self.assertTrue(is_valid_email(e), e)

    def test_invalid(self):
        for e in ("", "a@b", "a@b.c", "a..b@c.com", ".a@b.com", "a.@b.com",
                  "a@-b.com", "a@b-.com", "a@b..com", "a b@c.com", "a@@b.com",
                  "a@b.123"):
            self.assertFalse(is_valid_email(e), e)
        self.assertFalse(is_valid_email("a" * 65 + "@example.com"))

    def test_mask(self):
        self.assertEqual(mask_email("alice@example.com"), "a***@example.com")
        self.assertEqual(mask_email("A@example.com"), "***@example.com")
        self.assertEqual(mask_email("bad"), "***")


class ResetCodeTest(unittest.TestCase):
    def _email(self):
        return f"unit-{uuid.uuid4().hex}@example.com"

    def test_code_is_six_digits_and_hashed(self):
        email = self._email()
        try:
            code = request_code(email)
            self.assertRegex(code, r"^\d{6}$")
            r = get_redis()
            if r:
                raw = r.get(_code_key(_email_hash(email)))
                self.assertTrue(raw)
                # Redis 里只有盐和哈希，不能出现明文验证码
                self.assertNotIn(code, raw)
                self.assertIn("hash", raw)
        finally:
            discard(email)

    def test_single_use_and_wrong_code(self):
        email = self._email()
        try:
            code = request_code(email)
            wrong = "000000" if code != "000000" else "111111"
            self.assertFalse(verify_code(email, wrong))
            self.assertTrue(verify_code(email, code))
            # 同一个码不能再用第二次
            self.assertFalse(verify_code(email, code))
        finally:
            discard(email)

    def test_five_wrong_attempts_invalidate(self):
        email = self._email()
        try:
            code = request_code(email)
            wrong = "000000" if code != "000000" else "111111"
            for _ in range(4):
                self.assertFalse(verify_code(email, wrong))
            # 第 5 次错误后作废，连正确码也不再接受
            self.assertFalse(verify_code(email, wrong))
            self.assertFalse(verify_code(email, code))
        finally:
            discard(email)

    def test_cooldown(self):
        email = self._email()
        try:
            request_code(email)
            with self.assertRaises(CooldownError):
                request_code(email)
            discard(email)
            # discard 同时清冷却，可立即重发
            code2 = request_code(email)
            self.assertRegex(code2, r"^\d{6}$")
        finally:
            discard(email)

    def test_verify_without_request(self):
        email = self._email()
        self.assertFalse(verify_code(email, "123456"))
        discard(email)

    def test_purpose_isolation(self):
        """注册码不能拿来重置密码，找回码也不能拿来换绑邮箱。"""
        email = self._email()
        try:
            code = request_code(email, PURPOSE_REGISTER)
            self.assertFalse(verify_code(email, code, PURPOSE_RESET))
            self.assertFalse(verify_code(email, code, PURPOSE_BIND))
            self.assertTrue(verify_code(email, code, PURPOSE_REGISTER))
            self.assertFalse(verify_code(email, code, PURPOSE_REGISTER))
        finally:
            for p in (PURPOSE_RESET, PURPOSE_REGISTER, PURPOSE_BIND):
                discard(email, p)

    def test_purpose_cooldown_isolation(self):
        """不同用途各自 60 秒冷却，互不阻塞。"""
        email = self._email()
        try:
            reset_code = request_code(email, PURPOSE_RESET)
            reg_code = request_code(email, PURPOSE_REGISTER)
            bind_code = request_code(email, PURPOSE_BIND)
            self.assertRegex(reset_code, r"^\d{6}$")
            self.assertRegex(reg_code, r"^\d{6}$")
            self.assertRegex(bind_code, r"^\d{6}$")
            with self.assertRaises(CooldownError):
                request_code(email, PURPOSE_REGISTER)
            self.assertTrue(verify_code(email, reset_code, PURPOSE_RESET))
            self.assertTrue(verify_code(email, reg_code, PURPOSE_REGISTER))
            self.assertTrue(verify_code(email, bind_code, PURPOSE_BIND))
        finally:
            for p in (PURPOSE_RESET, PURPOSE_REGISTER, PURPOSE_BIND):
                discard(email, p)

    def test_unknown_purpose_rejected(self):
        email = self._email()
        with self.assertRaises(ValueError):
            request_code(email, "unknown")
        discard(email)

    def test_purpose_key_shape(self):
        eh = _email_hash("a@example.com")
        self.assertIn(PURPOSE_REGISTER, _code_key(eh, PURPOSE_REGISTER))
        self.assertNotEqual(_code_key(eh, PURPOSE_RESET), _code_key(eh, PURPOSE_REGISTER))


class AdminEmailGuardTest(unittest.TestCase):
    def test_admin_cannot_change_email(self):
        for user in (User(username="admin", role="admin"),
                     User(username="ops", role="admin")):
            with self.assertRaises(HTTPException) as cm:
                _ensure_can_change_email(user)
            self.assertEqual(cm.exception.status_code, 403)

    def test_normal_user_can_change_email(self):
        _ensure_can_change_email(User(username="alice", role="user"))


if __name__ == "__main__":
    unittest.main()
