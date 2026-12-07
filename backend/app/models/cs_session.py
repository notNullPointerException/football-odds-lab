"""客服会话模型"""
from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, Text, ForeignKey
from app.db.base import Base


class CsSession(Base):
    __tablename__ = "cs_sessions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    username = Column(String(64), nullable=False)
    status = Column(String(16), default="open")  # open / closed
    # 客服已读到的最大消息 id（0=未读）；管理员查看历史时更新，不能碰 updated_at
    admin_read_id = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class CsMessage(Base):
    __tablename__ = "cs_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, ForeignKey("cs_sessions.id"), nullable=False, index=True)
    sender = Column(String(16), nullable=False)  # user / admin
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
