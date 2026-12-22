# SPDX-License-Identifier: Apache-2.0
"""
Add Vercel CI OIDC publishers

Revision ID: c3a9e1d7b2f4
Revises: 4d1c7a6bde9f
Create Date: 2026-12-21 00:00:00.000000
"""

import sqlalchemy as sa

from alembic import op

revision = "c3a9e1d7b2f4"
down_revision = "4d1c7a6bde9f"


def _publisher_columns():
    return [
        sa.Column("team_name", sa.String(), nullable=False),
        sa.Column("repository", sa.String(), nullable=False),
        sa.Column("task", sa.String(), nullable=False),
        sa.Column("ref", sa.String(), nullable=False),
    ]


def upgrade():
    op.create_table(
        "vercel_ci_oidc_publishers",
        sa.Column("id", sa.UUID(), nullable=False),
        *_publisher_columns(),
        sa.Column(
            "team_id",
            sa.String(),
            nullable=True,
            comment="Vercel team ID, recorded from the first accepted token",
        ),
        sa.Column(
            "repository_id",
            sa.String(),
            nullable=True,
            comment="Source repository ID, recorded from the first accepted token",
        ),
        sa.ForeignKeyConstraint(["id"], ["oidc_publishers.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "team_name",
            "repository",
            "task",
            "ref",
            name="_vercel_ci_oidc_publisher_uc",
        ),
    )
    op.create_table(
        "pending_vercel_ci_oidc_publishers",
        sa.Column("id", sa.UUID(), nullable=False),
        *_publisher_columns(),
        sa.ForeignKeyConstraint(["id"], ["pending_oidc_publishers.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "team_name",
            "repository",
            "task",
            "ref",
            name="_pending_vercel_ci_oidc_publisher_uc",
        ),
    )
    op.execute("""
        INSERT INTO admin_flags(id, description, enabled, notify)
        VALUES (
            'disallow-vercel-ci-oidc',
            'Disallow the Vercel CI OIDC publisher',
            TRUE,
            FALSE
        )
        """)


def downgrade():
    op.execute("DELETE FROM admin_flags WHERE id = 'disallow-vercel-ci-oidc'")
    op.execute("""
        DELETE FROM macaroons
        WHERE oidc_publisher_id IN (SELECT id FROM vercel_ci_oidc_publishers)
        """)
    op.execute("""
        DELETE FROM oidc_publisher_project_association
        WHERE oidc_publisher_id IN (SELECT id FROM vercel_ci_oidc_publishers)
        """)
    op.drop_table("pending_vercel_ci_oidc_publishers")
    op.execute("""
        DELETE FROM pending_oidc_publishers
        WHERE discriminator = 'pending_vercel_ci_oidc_publishers'
        """)
    op.drop_table("vercel_ci_oidc_publishers")
    op.execute("""
        DELETE FROM oidc_publishers
        WHERE discriminator = 'vercel_ci_oidc_publishers'
        """)
