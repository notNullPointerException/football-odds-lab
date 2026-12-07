"""创建未登录访客客服身份表（幂等）。

本地：APP_ENV=test .venv/bin/python tools/create_cs_guests.py
生产：在香港服务器用 master 档跑一次（部署访客客服前必须先建表）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.base import Base
from app.db.session import engine
from app.models.cs_guest import CsGuest
from app.models.user import User  # noqa: F401  FK 解析需要 users 表在 metadata 里

Base.metadata.create_all(bind=engine, tables=[CsGuest.__table__], checkfirst=True)
print("cs_guests ready")
