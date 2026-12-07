"""add category to notification email logs

Revision ID: f0a1b2c3d4e5
Revises: d8e9f0a1b2c3
Create Date: 2026-12-07 10:00:00.000000

Adds a nullable ``category`` VARCHAR(32) column to
``notification_email_logs`` for the "return_rework" notification type:
type-based rows carry the routing key (recipients resolved from
``clients.notification_config.return_rework``), NULL keeps the standard
level-based routing. Existing rows are level-based, so the column
backfills as NULL — no data migration needed.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f0a1b2c3d4e5'
down_revision: Union[str, Sequence[str], None] = 'd8e9f0a1b2c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'notification_email_logs',
        sa.Column(
            'category',
            sa.String(length=32),
            nullable=True,
            comment=(
                "Notification type routing key this row belongs to "
                "(e.g. 'return_rework'); NULL = the standard level-based email"
            ),
        ),
    )
    op.create_index(
        'ix_notification_email_logs_category',
        'notification_email_logs',
        ['category'],
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        'ix_notification_email_logs_category',
        table_name='notification_email_logs',
    )
    op.drop_column('notification_email_logs', 'category')
