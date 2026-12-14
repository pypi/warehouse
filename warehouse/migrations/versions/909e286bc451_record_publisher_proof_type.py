# SPDX-License-Identifier: Apache-2.0
"""Distinguish upload records from signed attestations in staff review."""

import sqlalchemy as sa

from alembic import op

revision = "909e286bc451"
down_revision = "57f19c424edd"


def upgrade():
    for table in ("file_removal_evidence", "file_removals"):
        op.add_column(
            table,
            sa.Column(
                "recorded", sa.Boolean, nullable=False, server_default=sa.false()
            ),
        )
        op.create_check_constraint(
            f"{table}_recorded_publisher",
            table,
            "NOT recorded OR publisher_id IS NOT NULL",
        )


def downgrade():
    # Never reclassify unsigned evidence as attested in an older worker.
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM file_removal_evidence WHERE recorded) "
            "OR EXISTS (SELECT 1 FROM file_removals WHERE recorded)"
        )
    ):
        raise RuntimeError("Preserve recorded publisher cases before downgrade")
    for table in ("file_removal_evidence", "file_removals"):
        op.drop_constraint(f"{table}_recorded_publisher", table, type_="check")
        op.drop_column(table, "recorded")
