# SPDX-License-Identifier: Apache-2.0
"""
Add namespaces and namespace_grants tables

Revision ID: 4df33acb4a91
Revises: 4d1c7a6bde9f
Create Date: 2026-12-03 06:10:41.318276
"""

import sqlalchemy as sa

from alembic import op

revision = "4df33acb4a91"
down_revision = "4d1c7a6bde9f"


def upgrade():
    op.create_table(
        "namespaces",
        sa.Column("name", sa.String(), nullable=False),
        sa.Column(
            "normalized_name",
            sa.String(),
            sa.Computed("normalize_pep426_name(name)", persisted=True),
            nullable=False,
        ),
        sa.Column(
            "is_open",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
            comment="When true, anyone may create matching projects",
        ),
        sa.Column(
            "created", sa.DateTime(), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.CheckConstraint(
            "name ~* '^([A-Z0-9]|[A-Z0-9][A-Z0-9._-]*[A-Z0-9])$'::text",
            name="namespace_valid_name",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("normalized_name"),
    )
    op.create_table(
        "namespace_grants",
        sa.Column("namespace_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column(
            "is_owner",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
            comment="True for the grant of the reserving organization",
        ),
        sa.Column(
            "created", sa.DateTime(), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["namespace_id"], ["namespaces.id"], onupdate="CASCADE", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            onupdate="CASCADE",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "namespace_id",
            "organization_id",
            name="_namespace_grants_namespace_organization_uc",
        ),
    )
    op.create_index(
        "namespace_grants_namespace_id_idx",
        "namespace_grants",
        ["namespace_id"],
        unique=False,
    )
    op.create_index(
        "namespace_grants_organization_id_idx",
        "namespace_grants",
        ["organization_id"],
        unique=False,
    )


def downgrade():
    op.drop_index("namespace_grants_organization_id_idx", table_name="namespace_grants")
    op.drop_index("namespace_grants_namespace_id_idx", table_name="namespace_grants")
    op.drop_table("namespace_grants")
    op.drop_table("namespaces")
