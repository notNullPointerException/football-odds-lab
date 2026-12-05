"""客服会话评价"""
from datetime import datetime

from sqlalchemy import Column, Integer, String, DateTime, Text
from app.db.base import Base


class CsRating(Base):
    __tablename__ = "cs_ratings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, unique=True, nullable=False, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    username = Column(String(64), nullable=False)
    rating = Column(Integer, nullable=False)  # 1~5 星
    comment = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
