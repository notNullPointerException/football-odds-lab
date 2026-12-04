"""客服会话接口"""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.auth import require_login, require_admin
from app.db.session import get_db
from app.models.user import User
from app.models.cs_session import CsSession, CsMessage

router = APIRouter()


class MsgIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000)
    session_id: Optional[int] = None


@router.post("/cs/session")
def get_or_create_session(user: User = Depends(require_login), db: Session = Depends(get_db)):
    """获取或创建当前用户的客服会话"""
    sess = db.query(CsSession).filter(
        CsSession.user_id == user.id,
        CsSession.status == "open"
    ).order_by(CsSession.created_at.desc()).first()
    if not sess:
        sess = CsSession(user_id=user.id, username=user.username)
        db.add(sess)
        db.commit()
        db.refresh(sess)
    return {"session_id": sess.id, "username": sess.username, "status": sess.status}


@router.get("/cs/messages")
def list_messages(session_id: int, user: User = Depends(require_login), db: Session = Depends(get_db)):
    """获取会话消息"""
    sess = db.query(CsSession).filter(CsSession.id == session_id).first()
    if not sess:
        raise HTTPException(404, "会话不存在")
    if user.role != "admin" and sess.user_id != user.id:
        raise HTTPException(403, "无权查看")
    msgs = db.query(CsMessage).filter(CsMessage.session_id == session_id).order_by(CsMessage.created_at).all()
    return [{"id": m.id, "sender": m.sender, "content": m.content, "created_at": m.created_at.isoformat()} for m in msgs]


@router.post("/cs/message")
def send_message(body: MsgIn, user: User = Depends(require_login), db: Session = Depends(get_db)):
    """发送消息"""
    if body.session_id:
        sess = db.query(CsSession).filter(CsSession.id == body.session_id).first()
        if not sess:
            raise HTTPException(404, "会话不存在")
        if user.role != "admin" and sess.user_id != user.id:
            raise HTTPException(403, "无权发送")
    else:
        sess = db.query(CsSession).filter(
            CsSession.user_id == user.id,
            CsSession.status == "open"
        ).order_by(CsSession.created_at.desc()).first()
        if not sess:
            sess = CsSession(user_id=user.id, username=user.username)
            db.add(sess)
            db.commit()
            db.refresh(sess)
    sender = "admin" if user.role == "admin" else "user"
    msg = CsMessage(session_id=sess.id, sender=sender, content=body.content)
    db.add(msg)
    sess.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "message_id": msg.id, "session_id": sess.id}


@router.get("/cs/sessions")
def list_sessions(user: User = Depends(require_admin), db: Session = Depends(get_db)):
    """管理员查看所有会话"""
    sessions = db.query(CsSession).order_by(CsSession.updated_at.desc()).limit(100).all()
    return [{"id": s.id, "username": s.username, "status": s.status, "updated_at": s.updated_at.isoformat()} for s in sessions]
