# -*- coding: utf-8 -*-
"""密码策略：6-12 位 + 弱密码识别（2026-12-07 用户拍板）。"""
import unittest

from fastapi import HTTPException

from app.api.auth import (
    PASSWORD_LENGTH_MSG,
    PASSWORD_WEAK_MSG,
    is_weak_password,
    validate_new_password,
)


class PasswordPolicyTest(unittest.TestCase):
    def test_accepts_normal_6_to_12_char_passwords(self):
        for pwd in ("Ab3def", "Kp7mQ2xR", "Zx8Qw2Er", "Kp7mQ2xR9",
                    "Kp7mQ2xR9XyZ"):
            self.assertFalse(is_weak_password(pwd), pwd)
            validate_new_password(pwd)   # 不抛异常

    def test_rejects_length_outside_6_to_12(self):
        for pwd in ("Ab3de", "Kp7mQ2xR9XyZ3"):
            self.assertTrue(is_weak_password(pwd), pwd)
            with self.assertRaises(HTTPException) as ctx:
                validate_new_password(pwd)
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertEqual(ctx.exception.detail, PASSWORD_LENGTH_MSG)

    def test_rejects_pure_digits_or_letters(self):
        for pwd in ("12345678", "abcdefgh", "AbCdEfGh"):
            self.assertTrue(is_weak_password(pwd), pwd)
            with self.assertRaises(HTTPException) as ctx:
                validate_new_password(pwd)
            self.assertEqual(ctx.exception.detail, PASSWORD_WEAK_MSG)

    def test_requires_letters_and_digits(self):
        # 页面提示要求「字母+数字」，纯符号或字母+符号都不符合
        for pwd in ("!@#$%^&", "Abc!def", "123!@#$"):
            self.assertTrue(is_weak_password(pwd), pwd)
            with self.assertRaises(HTTPException):
                validate_new_password(pwd)

    def test_rejects_common_passwords(self):
        for pwd in ("123456", "12345678", "password", "admin123", "qwerty12",
                    "abc123", "112233", "1qaz2wsx"):
            self.assertTrue(is_weak_password(pwd), pwd)

    def test_rejects_repeated_and_sequential_patterns(self):
        for pwd in ("aaaaaa", "abcabc", "121212", "Abcd123", "1234Abc",
                    "Kp7m1234"):
            self.assertTrue(is_weak_password(pwd), pwd)

    def test_rejects_fullwidth_or_edge_space(self):
        with self.assertRaises(HTTPException) as ctx:
            validate_new_password(" Ab3def")
        self.assertIn("全角", ctx.exception.detail)
        with self.assertRaises(HTTPException) as ctx:
            validate_new_password("Ab3def　")
        self.assertIn("全角", ctx.exception.detail)


if __name__ == "__main__":
    unittest.main()
