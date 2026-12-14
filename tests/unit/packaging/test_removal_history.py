# SPDX-License-Identifier: Apache-2.0

import datetime as dt

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from sqlalchemy import select, text

from tests.common.db.accounts import UserFactory
from tests.common.db.packaging import FileFactory
from warehouse.cli.file_history import expire, verify
from warehouse.events.tags import EventTag
from warehouse.packaging import removal_history as history
from warehouse.packaging.models import File, JournalEntry
from warehouse.packaging.removal_history import (
    UploadEvidence,
    eligible,
    resolve_upload,
    stage,
    staged_history,
)
from warehouse.packaging.removals import FileRemoval, request_historical_removal
from warehouse.utils import now


@pytest.fixture
def uploaded(db_session):
    user = UserFactory.create()
    file = FileFactory.create(filename="example-1.0.tar.gz", upload_time=None)
    project = file.release.project
    event = File.Event(
        source=file,
        tag=EventTag.File.FileAdd,
        ip_address=None,
        additional={
            "submitted_by": user.username,
            "project_id": str(project.id),
            "canonical_version": file.release.canonical_version,
            "filename": file.filename,
            "uploaded_via_trusted_publisher": False,
            "publisher_url": None,
        },
    )
    journal = JournalEntry(
        name=project.name,
        version=file.release.version,
        action=f"add {file.python_version} file {file.filename}",
        submitted_by=user,
    )
    db_session.add_all([journal, event])
    db_session.flush()
    return SimpleNamespace(
        user=user,
        file=file,
        project=project,
        journal=journal,
        event=event,
        args=(project.id, user.id, file.filename),
        original=FileRemoval.capture(file, user).original,
    )


def test_snapshot_identity(db_session, uploaded):
    assert resolve_upload(db_session, *uploaded.args) == uploaded.original
    project, user, filename = uploaded.args
    assert resolve_upload(db_session, uuid4(), user, filename) is None
    assert resolve_upload(db_session, project, user, filename + "' OR true --") is None
    # The release uploader may differ from this individual file's uploader.
    assert (
        resolve_upload(db_session, project, uploaded.file.release.uploader_id, filename)
        is None
    )
    assert not eligible(db_session, uploaded.original, user)
    db_session.delete(uploaded.file)
    db_session.flush()
    assert resolve_upload(db_session, *uploaded.args) is None
    assert eligible(db_session, uploaded.original, user)


@pytest.mark.parametrize(
    "change",
    [
        {"submitted_by": "someone-else"},
        {"filename": "other.tar.gz"},
        {"uploaded_via_trusted_publisher": True},
        {"uploaded_via_trusted_publisher": None},
        {"publisher_url": "https://publisher.invalid"},
        {"project_id": str(uuid4())},
        {"canonical_version": "2.0"},
    ],
)
def test_event_mismatch(db_session, uploaded, change):
    uploaded.event.additional = {**uploaded.event.additional, **change}
    db_session.flush()
    assert resolve_upload(db_session, *uploaded.args) is None


@pytest.mark.parametrize("reason", ["path", "invalid", "journal", "duplicate", "time"])
def test_uncertain_history(db_session, uploaded, reason):
    if reason == "path":
        uploaded.file.path = "not-canonical"
    elif reason == "invalid":
        uploaded.file.filename = "example.invalid"
        uploaded.journal.action = "add source file example.invalid"
        uploaded.event.additional = {
            **uploaded.event.additional,
            "filename": "example.invalid",
        }
    elif reason == "journal":
        uploaded.journal.submitted_by = None
    elif reason == "duplicate":
        db_session.add(
            File.Event(
                source=uploaded.file,
                tag=EventTag.File.FileAdd,
                ip_address=None,
                additional=uploaded.event.additional,
            )
        )
    else:
        uploaded.journal.submitted_date = now() - dt.timedelta(days=1)
    db_session.flush()
    assert (
        resolve_upload(
            db_session, uploaded.project.id, uploaded.user.id, uploaded.file.filename
        )
        is None
    )


@pytest.fixture
def deleted(db_session, uploaded):
    assert resolve_upload(db_session, *uploaded.args) == uploaded.original
    db_session.delete(uploaded.file)
    db_session.flush()
    return uploaded


def test_staging(db_session, deleted):
    original, user = deleted.original, deleted.user.id
    assert not stage(db_session, original, user, 0)
    assert not stage(db_session, original, user, 169)
    assert not stage(db_session, replace(original, project_id=uuid4()), user, 1)
    assert not stage(db_session, replace(original, filename="unused.whl"), user, 1)
    assert not stage(db_session, original, uuid4(), 1)
    assert stage(db_session, original, user, 1)
    assert not stage(db_session, original, user, 1)
    assert (
        staged_history(db_session, original.project_id, user, original.file_id)
        == original
    )
    assert staged_history(db_session, uuid4(), user, original.file_id) is None
    assert (
        staged_history(db_session, original.project_id, uuid4(), original.file_id)
        is None
    )
    assert staged_history(db_session, original.project_id, user, uuid4()) is None
    row = db_session.get(UploadEvidence, original.file_id)
    row.expires = now() - dt.timedelta(seconds=1)
    db_session.flush()
    assert (
        staged_history(db_session, original.project_id, user, original.file_id) is None
    )


def test_submit_staged(db_request, deleted, monkeypatch):
    session = db_request.db
    db_request.user = deleted.user
    monkeypatch.setitem(db_request.registry, "file_removal.history", staged_history)
    assert stage(session, deleted.original, deleted.user.id, 24)
    assert request_historical_removal(db_request, deleted.project, deleted.file.id)
    assert not request_historical_removal(db_request, deleted.project, deleted.file.id)
    row = session.scalars(select(FileRemoval)).one()
    assert row.state == "pending"
    assert row.original == deleted.original
    assert not eligible(session, deleted.original, deleted.user.id)


def test_cli(cli, db_session, deleted, monkeypatch, database):
    config = SimpleNamespace(registry={"sqlalchemy.engine": db_session.connection()})
    args = [
        "--project-id",
        str(deleted.project.id),
        "--requester-id",
        str(deleted.user.id),
        "--filename",
        deleted.file.filename,
    ]
    assert "disabled" in cli.invoke(verify, args, obj=config).output
    config.registry["file_removal.history"] = staged_history
    monkeypatch.setenv("FILE_REMOVAL_SNAPSHOT_DSN", "sqlite://")
    assert "Cannot verify" in cli.invoke(verify, args, obj=config).output
    monkeypatch.setenv("FILE_REMOVAL_SNAPSHOT_DSN", database)
    assert "No eligible" in cli.invoke(verify, args, obj=config).output

    def snapshot(conn, *params, trusted_publisher, recorded):
        assert not recorded
        assert not trusted_publisher
        assert conn.scalar(text("SHOW transaction_read_only")) == "on"
        assert params == deleted.args
        return deleted.original

    monkeypatch.setattr(history, "resolve_upload", snapshot)
    dry = cli.invoke(verify, args, obj=config, catch_exceptions=False)
    assert "Dry run" in dry.output
    assert db_session.get(UploadEvidence, deleted.file.id) is None
    result = cli.invoke(verify, [*args, "--commit"], obj=config, catch_exceptions=False)
    assert f"Staged for original file ID {deleted.file.id}" in result.output
    assert (
        "could not be staged"
        in cli.invoke(verify, [*args, "--commit"], obj=config).output
    )
    assert cli.invoke(expire, obj=config).exit_code == 0
    row = db_session.get(UploadEvidence, deleted.file.id)
    row.expires = now() - dt.timedelta(seconds=1)
    db_session.flush()
    assert cli.invoke(expire, obj=config).exit_code == 0
    assert db_session.scalar(select(UploadEvidence)) is None
    assert db_session.scalar(select(FileRemoval)) is None
