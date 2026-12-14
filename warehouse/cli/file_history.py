# SPDX-License-Identifier: Apache-2.0

import os

import click

from warehouse.cli import warehouse


@warehouse.group()
def file_history():
    """Verify a single historical upload for staff review."""


@file_history.command()
@click.option("--project-id", type=click.UUID, required=True)
@click.option("--requester-id", type=click.UUID, required=True)
@click.option("--filename", required=True)
@click.option(
    "--trusted-publisher",
    is_flag=True,
    help="Require a verified publish attestation and direct project ownership.",
)
@click.option(
    "--recorded-publisher",
    is_flag=True,
    help="Require a server-recorded upload binding and no provenance.",
)
@click.option("--hours", type=click.IntRange(1, 168), default=24, show_default=True)
@click.option("--commit", is_flag=True, help="Stage verified evidence for the owner.")
@click.pass_obj
def verify(
    config,
    project_id,
    requester_id,
    filename,
    hours,
    commit,
    trusted_publisher,
    recorded_publisher,
):
    """Read an isolated Warehouse snapshot. Dry run unless --commit is supplied."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.pool import NullPool

    from warehouse.db import Session
    from warehouse.packaging.removal_history import (
        eligible,
        resolve_upload,
        stage,
        staged_history,
    )

    if trusted_publisher and recorded_publisher:
        raise click.UsageError("Select exactly one publisher verification method.")
    registry = config.registry
    if registry.get("file_removal.history") is not staged_history:
        raise click.ClickException("Staged history is disabled.")
    try:
        url = make_url(os.environ["FILE_REMOVAL_SNAPSHOT_DSN"])
        if url.drivername != "postgresql+psycopg":
            raise ValueError
        engine = create_engine(
            url,
            poolclass=NullPool,
            hide_parameters=True,
            connect_args={"connect_timeout": 5},
        )
        with engine.begin() as snapshot:
            snapshot.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
            snapshot.execute(text("SET LOCAL statement_timeout = '10s'"))
            original = resolve_upload(
                snapshot,
                project_id,
                requester_id,
                filename,
                trusted_publisher=trusted_publisher,
                recorded=recorded_publisher,
            )
    except KeyError, ValueError, SQLAlchemyError:
        raise click.ClickException("Cannot verify the read-only snapshot.") from None

    with Session(bind=registry["sqlalchemy.engine"]) as session, session.begin():
        if original is None or (
            not commit and not eligible(session, original, requester_id)
        ):
            raise click.ClickException("No eligible verified upload.")
        if commit and not stage(session, original, requester_id, hours):
            raise click.ClickException("Evidence could not be staged.")
    status = "Staged" if commit else "Dry run"
    click.echo(f"{status} for original file ID {original.file_id}")


@file_history.command()
@click.pass_obj
def expire(config):
    """Remove expired evidence without modifying the review queue."""
    from sqlalchemy import delete

    from warehouse.db import Session
    from warehouse.packaging.removal_history import UploadEvidence
    from warehouse.utils import now

    with Session(bind=config.registry["sqlalchemy.engine"]) as session, session.begin():
        session.execute(delete(UploadEvidence).where(UploadEvidence.expires <= now()))
