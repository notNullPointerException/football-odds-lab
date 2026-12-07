# -*- coding: utf-8 -*-
"""给 cs_sessions 表补客服已读位置（幂等）。

用法(cwd = backend):
  .venv/bin/python tools/migrate_cs_read.py

加一列：
  cs_sessions.admin_read_id INT NOT NULL DEFAULT 0
  —— 客服查看某个用户的历史时，记录该会话已读到的最大消息 id。
     0 表示未读；用户之后的新消息 id 更大，红点会重新亮。

为什么不用 Alembic：cs_sessions 没有 Alembic 血统，沿用 information_schema
+ ALTER 的幂等补列模式。ALTER 不会碰 updated_at，已有会话的未读状态保持原样。
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import text  # noqa: E402

from app.db.session import SessionLocal  # noqa: E402

_TABLE = "cs_sessions"
_COLUMN = "admin_read_id"
_SPEC = ("INT NOT NULL DEFAULT 0 "
         "COMMENT '客服已读到的最大消息id；0=未读' AFTER `status`")


def _table_exists(db) -> bool:
    return bool(db.execute(text(
        """SELECT COUNT(*) FROM information_schema.TABLES
           WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t"""),
        {"t": _TABLE}).scalar())


def _column_exists(db) -> bool:
    return bool(db.execute(text(
        """SELECT COUNT(*) FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA = DATABASE()
             AND TABLE_NAME = :t AND COLUMN_NAME = :c"""),
        {"t": _TABLE, "c": _COLUMN}).scalar())


def ensure_cs_read_schema(db) -> list[str]:
    """幂等补列，返回本次实际执行的变更说明。"""
    if not _table_exists(db):
        raise RuntimeError("cs_sessions 表不存在，请先建表/启动后端")
    applied = []
    if not _column_exists(db):
        # 表名/列名/类型全是本模块常量，不含外部输入
        db.execute(text(
            f"ALTER TABLE `{_TABLE}` ADD COLUMN `{_COLUMN}` {_SPEC}"))
        applied.append(f"column {_TABLE}.{_COLUMN}")
    db.commit()
    return applied


def main() -> int:
    db = SessionLocal()
    try:
        applied = ensure_cs_read_schema(db)
    finally:
        db.close()
    if applied:
        for item in applied:
            print("applied:", item)
    else:
        print("already up to date: cs_sessions.admin_read_id")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
