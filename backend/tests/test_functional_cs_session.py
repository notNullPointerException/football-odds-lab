# -*- coding: utf-8 -*-
"""客服会话功能测试：点开聊天框自动发欢迎语，同一用户 10 分钟内最多一条。"""
import unittest
import uuid
from datetime import datetime, timedelta

from app.api import cs as cs_api
from app.core.redis_client import get_redis
from app.db.session import SessionLocal
from app.models.user import User
from app.models.cs_session import CsSession, CsMessage


class CsSessionWelcomeTest(unittest.TestCase):
    def test_greeting_once_per_10min(self):
        db = SessionLocal()
        uid = None
        try:
            user = User(username="__cs_test_" + uuid.uuid4().hex[:10],
                        password_hash="x", role="user", is_active=True)
            db.add(user)
            db.commit()
            db.refresh(user)
            uid = user.id

            def history(sid):
                return [(m.sender, m.content) for m in
                        db.query(CsMessage).filter(CsMessage.session_id == sid)
                        .order_by(CsMessage.id).all()]

            # 1) 首次点开聊天框：自动发一条欢迎语
            r1 = cs_api.get_or_create_session(user=user, db=db)
            sid = r1["session_id"]
            self.assertEqual(r1["status"], "open")
            self.assertEqual(history(sid), [("bot", cs_api.WELCOME)])

            # 2) 10 分钟内再次点开：不重复发
            r2 = cs_api.get_or_create_session(user=user, db=db)
            self.assertEqual(r2["session_id"], sid)
            self.assertEqual(history(sid), [("bot", cs_api.WELCOME)])

            # 3) 会话断开（结束）后立刻再进：新会话，但还没超 10 分钟，不发
            cs_api.close_session(cs_api.CloseIn(session_id=sid), user=user, db=db)
            r3 = cs_api.get_or_create_session(user=user, db=db)
            sid2 = r3["session_id"]
            self.assertNotEqual(sid2, sid)
            self.assertEqual(history(sid2), [])

            # 4) 把上一条欢迎语拨回 11 分钟前：再点开，新会话补发
            #    （Redis 节流键同步清掉，模拟 10 分钟已经过去）
            r = get_redis()
            if r:
                r.delete(f"cs:greet:{uid}")
            old = datetime.utcnow() - timedelta(minutes=11)
            db.query(CsMessage).filter(
                CsMessage.sender == "bot", CsMessage.content == cs_api.WELCOME,
                CsMessage.session_id.in_(
                    db.query(CsSession.id).filter(CsSession.user_id == uid)),
            ).update({CsMessage.created_at: old}, synchronize_session=False)
            db.commit()
            r4 = cs_api.get_or_create_session(user=user, db=db)
            self.assertEqual(r4["session_id"], sid2)
            self.assertEqual(history(sid2), [("bot", cs_api.WELCOME)])

            # 5) 老会话只剩用户旧消息、欢迎语缺失（历史数据被清理）：再点开要补发
            if r:
                r.delete(f"cs:greet:{uid}")   # 同样模拟 10 分钟已过
            db.query(CsMessage).filter(
                CsMessage.session_id.in_(
                    db.query(CsSession.id).filter(CsSession.user_id == uid)),
                CsMessage.sender == "bot", CsMessage.content == cs_api.WELCOME,
            ).delete(synchronize_session=False)
            db.add(CsMessage(session_id=sid2, sender="user", content="11"))
            db.commit()
            r5 = cs_api.get_or_create_session(user=user, db=db)
            self.assertEqual(r5["session_id"], sid2)
            self.assertEqual(history(sid2), [("user", "11"), ("bot", cs_api.WELCOME)])
        finally:
            if uid is not None:
                rr = get_redis()
                if rr:
                    try:
                        rr.delete(f"cs:greet:{uid}")
                    except Exception:
                        pass
                sids = [row[0] for row in db.query(CsSession.id).filter(
                    CsSession.user_id == uid).all()]
                if sids:
                    db.query(CsMessage).filter(
                        CsMessage.session_id.in_(sids)).delete(synchronize_session=False)
                db.query(CsSession).filter(CsSession.user_id == uid).delete(
                    synchronize_session=False)
                db.query(User).filter(User.id == uid).delete(synchronize_session=False)
                db.commit()
            db.close()


if __name__ == "__main__":
    unittest.main()
