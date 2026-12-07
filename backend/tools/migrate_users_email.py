# -*- coding: utf-8 -*-
"""给 users 表补邮箱相关列 / 唯一索引（幂等）。

用法(cwd = backend):
  .venv/bin/python tools/migrate_users_email.py

做的事（缺什么补什么，重复跑不会报错）：
  users.email             VARCHAR(254) NULL   —— 找回密码用
  users.privacy_agreed_at DATETIME NULL       —— 同意隐私政策时间(UTC)
  uq_users_email          UNIQUE(email)       —— 一个邮箱只能绑一个账号

为什么不用 Alembic：users 表没有 Alembic 血统（迁移链不包含它），
沿用 sfc_archive_service 的 information_schema + ALTER 幂等补列模式。
MySQL 唯一索引允许多个 NULL，老账号（email=NULL）不受影响。
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import text  # noqa: E402

from app.db.session import SessionLocal  # noqa: E402

_TABLE = "users"

_NEW_COLUMNS = [
    ("email", "VARCHAR(254) NULL COMMENT '找回密码邮箱，统一小写；老账号可 NULL' AFTER `username`"),
    ("privacy_agreed_at", "DATETIME NULL COMMENT '同意隐私政策时间(UTC)' AFTER `expires_at`"),
]

_NEW_INDEXES = [
    ("uq_users_email", "email", True),
]


def _table_exists(db) -> bool:
    return bool(db.execute(text(
        """SELECT COUNT(*) FROM information_schema.TABLES
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t"""),
        {"t": _TABLE}).scalar())


def _column_exists(db, column: str) -> bool:
    return bool(db.execute(text(
        """SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE()
             AND TABLE_NAME = :t AND COLUMN_NAME = :c"""),
        {"t": _TABLE, "c": column}).scalar())


def _index_exists(db, index: str) -> bool:
    return bool(db.execute(text(
        """SELECT COUNT(*) FROM information_schema.STATISTICS
           WHERE TABLE_SCHEMA = DATABASE()
             AND TABLE_NAME = :t AND INDEX_NAME = :i"""),
        {"t": _TABLE, "i": index}).scalar())


def ensure_users_email_schema(db) -> list[str]:
    """幂等补列/补索引，返回本次实际执行的变更说明。"""
    if not _table_exists(db):
        raise RuntimeError("users 表不存在，请先建库/建表")
    applied = []
    for column, spec in _NEW_COLUMNS:
        if not _column_exists(db, column):
            # 表名/列名/类型全是本模块常量，不含外部输入
            db.execute(text(f"ALTER TABLE `{_TABLE}` ADD COLUMN `{column}` {spec}"))
            applied.append(f"column {_TABLE}.{column}")
    for index, column, unique in _NEW_INDEXES:
        if not _index_exists(db, index):
            kind = "UNIQUE INDEX" if unique else "INDEX"
            db.execute(text(
                f"ALTER TABLE `{_TABLE}` ADD {kind} `{index}` (`{column}`)"))
            applied.append(f"index {_TABLE}.{index}")
    db.commit()
    return applied


def main() -> int:
    db = SessionLocal()
    try:
        applied = ensure_users_email_schema(db)
    finally:
        db.close()
    if applied:
        for item in applied:
            print("applied:", item)
    else:
        print("already up to date: users.email / users.privacy_agreed_at / uq_users_email")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
