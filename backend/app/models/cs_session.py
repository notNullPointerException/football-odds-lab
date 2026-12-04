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
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class CsMessage(Base):
    __tablename__ = "cs_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, ForeignKey("cs_sessions.id"), nullable=False, index=True)
    sender = Column(String(16), nullable=False)  # user / admin
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
