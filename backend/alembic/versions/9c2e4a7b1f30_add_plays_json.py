"""add_plays_json

Revision ID: 9c2e4a7b1f30
Revises: f3a7c21d9e04
Create Date: 2026-12-09 12:00:00.000000

五项玩法（胜平负/让球/总进球/波胆/半全场）以前只存在于 `/api/predict` 的响应里，
预测写完就丢。T-30 定版任务需要拿到「当时那张卡」，历史预测列表也应该能回看，
所以把完整 plays 原文冻在 predictions 上。

不改任何概率算法；只是把已经算出来、原来丢弃的 JSON 存下来。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '9c2e4a7b1f30'
down_revision: Union[str, None] = 'f3a7c21d9e04'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('predictions', sa.Column('plays_json', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('predictions', 'plays_json')
