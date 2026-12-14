# SPDX-License-Identifier: Apache-2.0
"""Stage narrowly scoped verification for already deleted distributions."""

import sqlalchemy as sa

from alembic import op

revision = "326a817ef728"
down_revision = "8d8cfc8a1b24"


def upgrade():
    op.create_table(
        "file_removal_evidence",
        sa.Column("file_id", sa.UUID, primary_key=True),
        sa.Column("project_id", sa.UUID, nullable=False),
        sa.Column("requester_id", sa.UUID, nullable=False),
        sa.Column("filename", sa.String, nullable=False, unique=True),
        sa.Column("digest", sa.String, nullable=False),
        sa.Column("expires", sa.DateTime, nullable=False, index=True),
    )


def downgrade():
    op.drop_table("file_removal_evidence")
