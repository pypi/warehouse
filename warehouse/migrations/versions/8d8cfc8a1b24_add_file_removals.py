# SPDX-License-Identifier: Apache-2.0
"""Store private distribution removal requests and worker leases."""

import sqlalchemy as sa

from alembic import op
from sqlalchemy.dialects import postgresql

revision = "8d8cfc8a1b24"
down_revision = "4d1c7a6bde9f"


def upgrade():
    op.create_table(
        "file_removals",
        sa.Column(
            "id", sa.UUID, primary_key=True, server_default=sa.func.gen_random_uuid()
        ),
        sa.Column("project_id", sa.UUID, nullable=False),
        sa.Column("project_name", sa.String, nullable=False),
        sa.Column("file_id", sa.UUID, nullable=False, unique=True),
        sa.Column("filename", sa.String, nullable=False),
        sa.Column("digest", sa.String, nullable=False),
        sa.Column("requester_id", sa.UUID, nullable=False),
        sa.Column("created", sa.DateTime, nullable=False, server_default=sa.func.now()),
        sa.Column("state", sa.String, nullable=False),
        sa.Column("reviewer_id", sa.UUID),
        sa.Column("reviewed", sa.DateTime),
        sa.Column("approved_scope", postgresql.JSONB),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("lease_id", sa.UUID),
        sa.Column("retry_at", sa.DateTime),
        sa.Column("completed", sa.DateTime),
        sa.CheckConstraint(
            "state IN ('pending', 'declined', 'approved', 'running', "
            "'complete', 'blocked')"
        ),
    )
    op.create_index("file_removals_queue", "file_removals", ["state", "retry_at"])
    op.create_index("file_removals_project", "file_removals", ["project_id", "created"])


def downgrade():
    op.drop_table("file_removals")
