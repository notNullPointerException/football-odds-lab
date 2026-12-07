"""未登录访客客服身份。

浏览器生成一个随机 token 存在 localStorage；服务端只存 SHA-256，
通过这张表映射到一个 role=guest 的影子用户，从而复用现有客服会话、
管理端联系人/回复/删除逻辑。访客不能被登录、也不能用 Bearer token
访问用户接口（见 auth.py 的 guest 拦截）。
"""
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

from app.db.base import Base


class CsGuest(Base):
    __tablename__ = "cs_guests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    token_hash = Column(String(64), unique=True, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    last_seen_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", lazy="joined")
