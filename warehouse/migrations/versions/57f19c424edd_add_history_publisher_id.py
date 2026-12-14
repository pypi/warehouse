# SPDX-License-Identifier: Apache-2.0
"""Keep the verified publisher UUID separate from the human requester."""

import sqlalchemy as sa

from alembic import op

revision = "57f19c424edd"
down_revision = "326a817ef728"


def upgrade():
    for table in ("file_removal_evidence", "file_removals"):
        op.add_column(table, sa.Column("publisher_id", sa.UUID, nullable=True))


def downgrade():
    for table in ("file_removal_evidence", "file_removals"):
        op.drop_column(table, "publisher_id")
