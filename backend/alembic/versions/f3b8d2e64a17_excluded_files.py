"""excluded_files table

사용자가 라이브러리에서 지운 파일의 목록. 재스캔이 다시 등록하지 않게 한다.

Revision ID: f3b8d2e64a17
Revises: e5a1c7d90b24
Create Date: 2026-12-22 11:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f3b8d2e64a17'
down_revision: Union[str, Sequence[str], None] = 'e5a1c7d90b24'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'excluded_files',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('nas_id', sa.String(), nullable=False),
        sa.Column('path', sa.Text(), nullable=False),
        sa.Column('size_bytes', sa.BigInteger(), nullable=False),
        sa.Column('mtime', sa.DateTime(), nullable=False),
        sa.Column('sha256', sa.String(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('nas_id', 'path', name='uq_excluded_nas_path'),
    )
    op.create_index('ix_excluded_files_sha256', 'excluded_files', ['sha256'])


def downgrade() -> None:
    op.drop_index('ix_excluded_files_sha256', table_name='excluded_files')
    op.drop_table('excluded_files')
