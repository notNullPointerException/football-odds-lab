# -*- coding: utf-8 -*-
"""客服已读：管理员打开历史后，待回复/客服消息红点应立刻消失。

回归场景：用户给 admin 发消息 → admin 查看过但没回复 → 联系人不应再
显示 waiting/未读；用户之后发的新消息才会重新亮红点。
"""
import unittest
import uuid
from datetime import datetime

from app.api import cs as cs_api
from app.db.session import SessionLocal
from app.models.cs_rating import CsRating
from app.models.cs_session import CsMessage, CsSession
from app.models.user import User


class CsAdminReadTest(unittest.TestCase):
    def setUp(self):
        self.db = SessionLocal()
        self.uid = None
        self.admin_uid = None
        self.sids = []

    def tearDown(self):
        db = self.db
        try:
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
                db.query(User).filter(User.id == self.uid).delete(
                    synchronize_session=False)
            if self.admin_uid is not None:
                db.query(User).filter(User.id == self.admin_uid).delete(
                    synchronize_session=False)
            db.commit()
        finally:
            db.close()

    def _contact(self, contacts):
        return next((c for c in contacts if c["user_id"] == self.uid), None)

    def _session(self, sid):
        return self.db.query(CsSession).filter(CsSession.id == sid).first()

    def test_admin_view_clears_waiting_and_unread(self):
        db = self.db
        user = User(username="__cs_read_user_" + uuid.uuid4().hex[:8],
                    password_hash="x", role="user", is_active=True)
        admin = User(username="__cs_read_admin_" + uuid.uuid4().hex[:8],
                     password_hash="x", role="admin", is_active=True)
        db.add_all([user, admin])
        db.commit()
        db.refresh(user)
        db.refresh(admin)
        self.uid, self.admin_uid = user.id, admin.id

        sess = CsSession(user_id=user.id, username=user.username, status="open")
        db.add(sess)
        db.commit()
        db.refresh(sess)
        sid = sess.id
        self.sids.append(sid)
        db.add(CsMessage(session_id=sid, sender="user", content="第一条"))
        db.commit()

        before = self._contact(cs_api.list_contacts(user=admin, db=db))
        self.assertIsNotNone(before)
        self.assertTrue(before["waiting"])
        self.assertEqual(before["unread"], 1)
        sess_before = self._session(sid)
        updated_before = sess_before.updated_at

        # 管理员打开历史 = 已读；red dot 应立即消失
        rows = cs_api.list_history(user_id=user.id, user=admin, db=db)
        self.assertEqual(rows[-1]["content"], "第一条")
        after = self._contact(cs_api.list_contacts(user=admin, db=db))
        self.assertFalse(after["waiting"])
        self.assertEqual(after["unread"], 0)
        self.assertFalse(next(s for s in cs_api.list_sessions(
            user=admin, db=db) if s["id"] == sid)["waiting"])

        # 只看历史不能碰 updated_at（否则会重置 24h 归档计时/联系人排序）
        sess_after = self._session(sid)
        self.assertEqual(sess_after.admin_read_id,
                         db.query(CsMessage.id).filter(
                             CsMessage.session_id == sid).order_by(
                             CsMessage.id.desc()).scalar())
        self.assertEqual(sess_after.updated_at, updated_before)

        # 用户再发一条新消息：重新待回复，未读只算新的一条
        db.add(CsMessage(session_id=sid, sender="user", content="第二条"))
        db.commit()
        again = self._contact(cs_api.list_contacts(user=admin, db=db))
        self.assertTrue(again["waiting"])
        self.assertEqual(again["unread"], 1)

        # 再次查看后清除
        cs_api.list_history(user_id=user.id, user=admin, db=db)
        cleared = self._contact(cs_api.list_contacts(user=admin, db=db))
        self.assertFalse(cleared["waiting"])
        self.assertEqual(cleared["unread"], 0)

    def test_view_marks_all_sessions_of_contact_read(self):
        db = self.db
        user = User(username="__cs_read_multi_" + uuid.uuid4().hex[:8],
                    password_hash="x", role="user", is_active=True)
        admin = User(username="__cs_read_admin_" + uuid.uuid4().hex[:8],
                     password_hash="x", role="admin", is_active=True)
        db.add_all([user, admin])
        db.commit()
        db.refresh(user)
        db.refresh(admin)
        self.uid, self.admin_uid = user.id, admin.id

        for i, content in enumerate(("旧会话留言", "新会话留言"), 1):
            sess = CsSession(user_id=user.id, username=user.username,
                             status="closed" if i == 1 else "open")
            db.add(sess)
            db.commit()
            db.refresh(sess)
            self.sids.append(sess.id)
            db.add(CsMessage(session_id=sess.id, sender="user", content=content))
            db.commit()

        before = self._contact(cs_api.list_contacts(user=admin, db=db))
        self.assertTrue(before["waiting"])
        self.assertEqual(before["unread"], 2)

        cs_api.list_history(user_id=user.id, user=admin, db=db)
        after = self._contact(cs_api.list_contacts(user=admin, db=db))
        self.assertFalse(after["waiting"])
        self.assertEqual(after["unread"], 0)
        self.assertTrue(all(s.admin_read_id > 0 for s in db.query(CsSession).filter(
            CsSession.user_id == user.id).all()))


if __name__ == "__main__":
    unittest.main()
