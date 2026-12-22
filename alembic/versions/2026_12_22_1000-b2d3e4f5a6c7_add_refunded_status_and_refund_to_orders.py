"""add refunded status and refund column to orders

Revision ID: b2d3e4f5a6c7
Revises: f0a1b2c3d4e5
Create Date: 2026-12-22 10:00:00.000000

Two changes for the platform refund flow:

1. A new terminal order status ``refunded`` — SHIPPED / RETURNING /
   RETURN_COMPLETED orders may transition to it via the platform refund
   API (訂單退款). The transition is driven by an internal management
   operation, not a QPMN event, so it never notifies OMS/VFS.

2. A nullable ``refund`` JSON column on ``orders`` storing the refund
   information submitted by the platform frontend (amount, reason,
   operator, etc.); non-NULL means the order has been refunded. Exposed
   through the platform order-details API and the parallel-card cancel
   confirmation flow.

Status values follow the no-underscore spelling used by ``printready`` /
``returncompleted`` (hence ``refunded``, which needs no change anyway).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b2d3e4f5a6c7'
down_revision: Union[str, Sequence[str], None] = 'f0a1b2c3d4e5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # MySQL requires modifying the ENUM column to add new values
    op.execute(
        "ALTER TABLE orders MODIFY COLUMN status "
        "ENUM('received','pending','validated','coolingoff','processing',"
        "'printready','printed','produced','cancelled','failed','errored',"
        "'shipped','returning','returncompleted','refunded') "
        "NOT NULL DEFAULT 'pending'"
    )
    op.add_column(
        'orders',
        sa.Column(
            'refund',
            sa.JSON(),
            nullable=True,
            comment=(
                "Refund information (JSON) recorded when the platform "
                "refund API is applied; non-NULL means the order has been "
                "refunded"
            ),
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    # Orders in 'refunded' should be resolved before running downgrade.
    op.drop_column('orders', 'refund')
    op.execute(
        "ALTER TABLE orders MODIFY COLUMN status "
        "ENUM('received','pending','validated','coolingoff','processing',"
        "'printready','printed','produced','cancelled','failed','errored',"
        "'shipped','returning','returncompleted') "
        "NOT NULL DEFAULT 'pending'"
    )
