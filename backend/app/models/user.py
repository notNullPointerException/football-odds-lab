"""用户模型"""
from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, Boolean
from app.db.base import Base


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(64), unique=True, nullable=False, index=True)
    # 找回密码用；老账号/内置 admin 可为 NULL。唯一索引允许多个 NULL。
    # 表是 utf8mb4_unicode_ci，大小写不敏感；写入前统一 normalize 成小写。
    email = Column(String(254), unique=True, nullable=True)
    password_hash = Column(String(128), nullable=False)
    role = Column(String(20), default="user", index=True)  # admin / user
    is_active = Column(Boolean, default=True)
    expires_at = Column(DateTime, nullable=True)  # 订阅到期时间，admin 可为空
    # 同意隐私政策的时间（UTC）。老账号为 NULL，下次勾选登录时补写。
    privacy_agreed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
