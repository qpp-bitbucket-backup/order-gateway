"""add rework to ordertype enum

Revision ID: c3d4e5f6a7b8
Revises: b1c2d3e4f5a9
Create Date: 2026-12-04 10:00:00.000000

Adds ``rework`` to the ``ordertype`` ENUM on ``orders`` for the platform
rework API (POST /api/platform/orders/{order_id}/reorder): a rework is a
new production order derived from a produced/shipped parent, reusing the
parent's QPMN file-library design files and shipping address, and never
notifying VFS/OMS of status changes.

Note: the wire value was originally ``reorder``; it was renamed to
``rework`` before release. Databases that already applied the earlier
form (ENUM containing ``reorder``) should run
app/tmp/fix_reorder_ordertype.py, which migrates any ``reorder`` rows and
aligns the ENUM to this migration's final state.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c3d4e5f6a7b8'
down_revision: Union[str, Sequence[str], None] = 'b1c2d3e4f5a9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # MySQL requires modifying the ENUM column to add a new value
    op.execute(
        "ALTER TABLE orders MODIFY COLUMN type "
        "ENUM('base_card','parallel_card','rework') "
        "NOT NULL DEFAULT 'base_card'"
    )


def downgrade() -> None:
    """Downgrade schema."""
    # Resolve/delete rework rows before downgrading — the two-value ENUM
    # cannot hold them.
    op.execute(
        "ALTER TABLE orders MODIFY COLUMN type "
        "ENUM('base_card','parallel_card') "
        "NOT NULL DEFAULT 'base_card'"
    )
