"""创建客服会话表"""
import sys
sys.path.insert(0, ".")
from app.db.base import Base
from app.db.session import engine
from app.models.cs_session import CsSession, CsMessage

Base.metadata.create_all(bind=engine, tables=[CsSession.__table__, CsMessage.__table__])
print("cs_sessions / cs_messages tables created")
