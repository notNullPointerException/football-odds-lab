# -*- coding: utf-8 -*-
"""未登录访客客服：影子账号、会话复用、管理端回复、访客隔离。"""
import hashlib
import secrets
import unittest
import uuid
from types import SimpleNamespace

from fastapi import HTTPException

from app.api import auth as auth_api
from app.api import cs as cs_api
from app.db.session import SessionLocal
from app.models.user import User
from app.models.cs_guest import CsGuest
from app.models.cs_session import CsSession, CsMessage
from app.models.cs_rating import CsRating


class _Req:
    """只实现 client_ip/login 用到的 headers + client。"""
    def __init__(self):
        self.headers = {}
        self.client = SimpleNamespace(host="198.51.100." + str(secrets.randbelow(200) + 1))


class CsGuestTest(unittest.TestCase):
    def setUp(self):
        self.db = SessionLocal()
        self.req = _Req()
        self.token = secrets.token_hex(32)
        self.uid = None
        self.admin_uid = None

    def tearDown(self):
        db = self.db
        if self.uid is not None:
            sids = [row[0] for row in db.query(CsSession.id).filter(
                CsSession.user_id == self.uid).all()]
            if sids:
                db.query(CsMessage).filter(
                    CsMessage.session_id.in_(sids)).delete(synchronize_session=False)
                db.query(CsRating).filter(
                    CsRating.session_id.in_(sids)).delete(synchronize_session=False)
                db.query(CsSession).filter(
                    CsSession.id.in_(sids)).delete(synchronize_session=False)
            db.query(CsGuest).filter(CsGuest.user_id == self.uid).delete(
                synchronize_session=False)
            db.query(User).filter(User.id == self.uid).delete(synchronize_session=False)
        if self.admin_uid is not None:
            db.query(User).filter(User.id == self.admin_uid).delete(
                synchronize_session=False)
        db.commit()
        db.close()

    def _guest(self):
        return self.db.query(User).filter(User.role == "guest").order_by(
            User.id.desc()).first()

    def test_guest_session_message_and_admin_reply(self):
        db = self.db
        # 1) 首次打开：建影子用户 + 会话，显示名固定「游客」
        out = cs_api.guest_session(
            request=self.req, x_cs_guest=self.token, db=db)
        self.assertEqual(out["username"], "游客")
        self.assertEqual(out["status"], "open")
        sid = out["session_id"]
        guest = self._guest()
        self.assertIsNotNone(guest)
        self.uid = guest.id
        self.assertEqual(guest.role, "guest")

        # 映射只存 token 哈希，不存原文
        row = db.query(CsGuest).filter(CsGuest.user_id == guest.id).first()
        self.assertEqual(row.token_hash, hashlib.sha256(self.token.encode()).hexdigest())
        self.assertNotEqual(row.token_hash, self.token)

        # 2) 同一 token 再打开：接回同一段会话，不再新建影子用户
        out2 = cs_api.guest_session(
            request=self.req, x_cs_guest=self.token, db=db)
        self.assertEqual(out2["session_id"], sid)
        self.assertEqual(db.query(CsGuest).filter(
            CsGuest.user_id == guest.id).count(), 1)

        # 3) 发消息 → 历史里能读回（含欢迎语）
        cs_api.guest_message(
            cs_api.GuestMsgIn(content="你好，注册后登不上"), request=self.req,
            x_cs_guest=self.token, db=db)
        history = cs_api.guest_history(
            request=self.req, after_id=0, x_cs_guest=self.token, db=db)
        self.assertEqual([m["content"] for m in history][-1], "你好，注册后登不上")
        self.assertEqual(history[0]["sender"], "bot")

        # 4) 管理端回复：现有 user_id 流程直接可用
        admin = User(username="__cs_admin_test_" + uuid.uuid4().hex[:8],
                     password_hash="x", role="admin", is_active=True)
        db.add(admin)
        db.commit()
        db.refresh(admin)
        self.admin_uid = admin.id
        cs_api.send_message(
            cs_api.MsgIn(session_id=sid, content="客服已收到，请说明报错内容"),
            user=admin, db=db)
        history = cs_api.guest_history(
            request=self.req, after_id=0, x_cs_guest=self.token, db=db)
        self.assertEqual(history[-1]["sender"], "admin")
        self.assertEqual(history[-1]["content"], "客服已收到，请说明报错内容")

        # 5) 客服回复后访客侧未读计数
        unread = cs_api.guest_unread(
            request=self.req, after=history[-2]["id"],
            x_cs_guest=self.token, db=db)
        self.assertEqual(unread, {"count": 1})

        # 6) 影子账号不能当普通账号：Bearer 鉴权直接返回 None
        bearer = auth_api.create_token(guest.id)
        self.assertIsNone(auth_api.get_current_user(
            authorization=f"Bearer {bearer}", db=db))

        # 7) 伪造/过短的 token 被拒
        with self.assertRaises(HTTPException) as ctx:
            cs_api.guest_history(
                request=self.req, after_id=0, x_cs_guest="short", db=db)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_guest_login_looks_like_missing_user(self):
        db = self.db
        cs_api.guest_session(request=self.req, x_cs_guest=self.token, db=db)
        guest = self._guest()
        self.uid = guest.id
        body = auth_api.LoginIn(
            username=guest.username, password="Whatever123",
            captcha_id="x", captcha_code="x", privacy_agree=True)
        old = auth_api.verify_captcha
        auth_api.verify_captcha = lambda *a, **k: True
        try:
            with self.assertRaises(HTTPException) as ctx:
                auth_api.login(body=body, request=self.req, db=db)
        finally:
            auth_api.verify_captcha = old
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.detail, "当前用户名不存在")


if __name__ == "__main__":
    unittest.main()
