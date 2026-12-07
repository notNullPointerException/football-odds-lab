# -*- coding: utf-8 -*-
"""邮箱找回密码功能测试：临时用户 + 本地 MySQL/Redis。

只走服务层和 token 层，不实际发外部邮件；结束后清理临时数据。
"""
import unittest
import uuid
from datetime import datetime

from app.api.auth import (
    create_token, get_user_id_from_token, hash_password, revoke_user_tokens,
    verify_password,
)
from app.db.session import SessionLocal
from app.models.user import User
from app.services.password_reset_service import (
    discard, request_code, verify_code,
)


class EmailResetFlowTest(unittest.TestCase):
    def test_reset_updates_password_and_revokes_tokens(self):
        db = SessionLocal()
        uid = None
        email = f"func-{uuid.uuid4().hex}@example.com"
        try:
            user = User(
                username="__eml_" + uuid.uuid4().hex[:8],
                email=email,
                password_hash=hash_password("OldPass123"),
                role="user",
                is_active=True,
                privacy_agreed_at=datetime.utcnow(),
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            uid = user.id

            token = create_token(uid)
            self.assertEqual(get_user_id_from_token(token), uid)

            code = request_code(email)
            self.assertTrue(verify_code(email, code))

            # 模拟 reset 接口：写新密码 + 踢掉全部会话
            user.password_hash = hash_password("NewPass456")
            db.commit()
            revoke_user_tokens(uid)

            self.assertIsNone(get_user_id_from_token(token))
            db.refresh(user)
            self.assertTrue(verify_password("NewPass456", user.password_hash))
            self.assertFalse(verify_password("OldPass123", user.password_hash))
        finally:
            discard(email)
            if uid is not None:
                db.query(User).filter(User.id == uid).delete(synchronize_session=False)
                db.commit()
            db.close()

    def test_email_unique_index(self):
        db = SessionLocal()
        first = None
        email = f"dup-{uuid.uuid4().hex}@example.com"
        try:
            first = User(
                username="__dup_" + uuid.uuid4().hex[:8],
                email=email,
                password_hash=hash_password("Pass1234"),
                role="user",
                is_active=True,
            )
            db.add(first)
            db.commit()
            db.refresh(first)

            second = User(
                username="__dup_" + uuid.uuid4().hex[:8],
                email=email,
                password_hash=hash_password("Pass1234"),
                role="user",
                is_active=True,
            )
            db.add(second)
            with self.assertRaises(Exception):
                db.commit()
            db.rollback()
        finally:
            if first is not None:
                db.query(User).filter(User.id == first.id).delete(
                    synchronize_session=False)
                db.commit()
            db.close()


if __name__ == "__main__":
    unittest.main()
