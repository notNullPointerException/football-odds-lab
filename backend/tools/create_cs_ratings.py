"""创建客服评价表（幂等）。

本地：APP_ENV=test .venv/bin/python tools/create_cs_ratings.py
生产：在香港服务器用 master 档跑一次。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.base import Base
from app.db.session import engine
from app.models.cs_rating import CsRating

Base.metadata.create_all(bind=engine, tables=[CsRating.__table__], checkfirst=True)
print("cs_ratings ready")
