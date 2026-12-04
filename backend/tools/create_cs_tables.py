"""创建客服会话表"""
import sys
sys.path.insert(0, ".")
from app.db.base import Base
from app.db.session import engine
from app.models.cs_session import CsSession, CsMessage
·# 必须导入 User，否则 metadata 里没有 users 表，cs_sessions.user_id 的外键无法解析
from app.models.user import User  # noqa: F401

Base.metadata.create_all(bind=engine, tables=[CsSession.__table__, CsMessage.__table__])
print("cs_sessions / cs_messages tables created")
