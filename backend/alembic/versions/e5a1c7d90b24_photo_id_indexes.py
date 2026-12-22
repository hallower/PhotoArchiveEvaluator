"""photo_id 외래 키 인덱스

사진을 지울 때마다 SQLite가 자식 테이블에서 photo_id를 찾는데, 인덱스가 없는 테이블은
사진 한 장마다 전체를 훑었다.

Revision ID: e5a1c7d90b24
Revises: d4f1c2a8b3e7
Create Date: 2026-12-22 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


revision: str = 'e5a1c7d90b24'
down_revision: Union[str, Sequence[str], None] = 'd4f1c2a8b3e7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ('eval_jobs', 'api_costs', 'portfolio_items')


def upgrade() -> None:
    for table in _TABLES:
        op.create_index(f'ix_{table}_photo_id', table, ['photo_id'])


def downgrade() -> None:
    for table in _TABLES:
        op.drop_index(f'ix_{table}_photo_id', table_name=table)
