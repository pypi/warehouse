# SPDX-License-Identifier: Apache-2.0

import datetime as dt

from dataclasses import replace
from uuid import uuid4

import pytest

from pyramid.httpexceptions import HTTPBadRequest, HTTPNotFound
from sqlalchemy.orm import sessionmaker

from tests.common.db.accounts import UserFactory
from tests.common.db.packaging import FileFactory
from warehouse import packaging
from warehouse.admin.flags import AdminFlag, AdminFlagValue
from warehouse.admin.views.file_removals import file_removals, review_removal
from warehouse.manage.views import request_deleted_file_removal
from warehouse.packaging.removals import (
    MAX_ATTEMPTS,
    DatabaseReviews,
    FileRemoval,
    queue_removals,
    remove_distribution,
    request_historical_removal,
)
from warehouse.utils import now


@pytest.mark.parametrize("with_history", [False, True])
def test_backend_configuration(pyramid_config, mocker, with_history):
    registry = pyramid_config.registry
    registry.settings.update(
        {
            "files.backend": "warehouse.packaging.services.LocalFileStorage",
            "archive_files.backend": (
                "warehouse.packaging.services.LocalArchiveFileStorage"
            ),
            "simple.backend": "warehouse.packaging.services.LocalSimpleStorage",
            "docs.backend": "warehouse.packaging.services.LocalDocsStorage",
            "file_removal.backend": (
                "warehouse.packaging.local_removal.LocalFileRemoval"
            ),
        }
    )
    if with_history:
        registry.settings["file_removal.history"] = "warehouse.utils.now"
    config = mocker.Mock(registry=registry, maybe_dotted=pyramid_config.maybe_dotted)
    packaging.includeme(config)
    assert registry["file_removal.factory"].__name__ == "LocalFileRemoval"
    assert registry.get("file_removal.history") is (now if with_history else None)
    assert queue_removals in [
        call.args[1] for call in config.add_periodic_task.call_args_list
    ]


@pytest.fixture
def submitted(db_request, monkeypatch):
    file = FileFactory.create(filename="example-1.0.tar.gz")
    row = FileRemoval.capture(file, UserFactory.create())
    db_request.db.add(row)
    db_request.db.delete(file)
    db_request.db.flush()
    db_request.user = UserFactory.create()
    db_request.method = "POST"
    db_request.POST.update(
        request_id=str(row.id),
        filename=row.filename,
        decision="approve",
        verified="yes",
    )
    monkeypatch.setitem(db_request.registry, "file_removal.factory", object())
    return row


@pytest.fixture
def reviews(db_request):
    return DatabaseReviews(
        sessionmaker(
            bind=db_request.db.connection(), join_transaction_mode="create_savepoint"
        )
    )


def test_lease_and_completion(db_request, submitted, reviews):
    row = submitted
    assert reviews.claim(row.id) is None
    row.decide(db_request.user, approve=True)
    db_request.db.flush()
    queue_removals(db_request)
    db_request.task.assert_called_once_with(remove_distribution)
    db_request.task.return_value.delay.assert_called_once_with(str(row.id))
    first = reviews.claim(row.id)
    assert first.original == first.approved == row.original
    assert reviews.claim(row.id) is None
    db_request.db.refresh(row)
    row.retry_at = now() - dt.timedelta(seconds=1)
    db_request.db.flush()
    second = reviews.claim(row.id)
    assert second.lease_id != first.lease_id
    with pytest.raises(ValueError, match="Expired"):
        reviews.complete(row.id, first.lease_id)
    reviews.complete(row.id, second.lease_id)
    db_request.db.refresh(row)
    assert row.completed
    assert row.attempts == 2
    assert row.state == "complete"
    assert reviews.claim(row.id) is None


def test_disabled_and_rejected(db_request, submitted, reviews, monkeypatch):
    monkeypatch.delitem(db_request.registry, "file_removal.factory")
    with pytest.raises(HTTPNotFound):
        file_removals(db_request)
    with pytest.raises(HTTPNotFound):
        review_removal(db_request)
    remove_distribution(db_request, str(submitted.id))
    submitted.decide(db_request.user, approve=False)
    db_request.db.flush()
    assert reviews.claim(submitted.id) is None
    with pytest.raises(ValueError, match="Independent"):
        submitted.decide(db_request.user, approve=True)


@pytest.mark.parametrize("page", ["-1", "unknown"])
def test_invalid_page(db_request, submitted, page):
    db_request.GET["page"] = page
    with pytest.raises(HTTPBadRequest):
        file_removals(db_request)


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [
        ("request_id", "bogus", HTTPNotFound),
        ("decision", "other", HTTPBadRequest),
        ("verified", "no", HTTPBadRequest),
        ("filename", "wrong", HTTPBadRequest),
    ],
)
def test_invalid_review(db_request, submitted, key, value, error):
    db_request.POST[key] = value
    with pytest.raises(error):
        review_removal(db_request)
    assert submitted.state == "pending"


def test_reviewer_cannot_be_requester(db_request, submitted):
    submitted.requester_id = db_request.user.id
    with pytest.raises(HTTPBadRequest):
        review_removal(db_request)
    assert submitted.state == "pending"


def test_noncanonical_path(db_request):
    file = FileFactory.create(filename="example-1.0.tar.gz", path="unexpected")
    with pytest.raises(ValueError, match="Noncanonical"):
        FileRemoval.capture(file, UserFactory.create())


def test_history_requires_matching_verified_records(db_request, monkeypatch, mocker):
    file = FileFactory.create(filename="example-1.0.tar.gz")
    project = file.release.project
    db_request.user = UserFactory.create()
    original = FileRemoval.capture(file, db_request.user).original
    with pytest.raises(HTTPNotFound):
        request_deleted_file_removal(project, db_request)
    lookup = mocker.Mock()
    monkeypatch.setitem(db_request.registry, "file_removal.history", lookup)
    for candidate in (
        None,
        replace(original, project_id=uuid4()),
        replace(original, file_id=uuid4()),
        replace(original, filename="../wrong.whl"),
        replace(original, filename="unregistered-1.0.tar.gz"),
        original,
    ):
        lookup.return_value = candidate
        assert not request_historical_removal(db_request, project, file.id)
    assert db_request.db.query(FileRemoval).count() == 0


def test_stop_switch(db_request, submitted, reviews):
    submitted.decide(db_request.user, approve=True)
    db_request.db.get(AdminFlag, AdminFlagValue.DISALLOW_DELETION.value).enabled = True
    db_request.db.flush()
    assert reviews.claim(submitted.id) is None


def test_lease_attempt_limit(db_request, submitted, reviews):
    submitted.decide(db_request.user, approve=True)
    submitted.attempts = MAX_ATTEMPTS
    db_request.db.flush()
    assert reviews.claim(submitted.id) is None


@pytest.mark.parametrize(
    ("attr", "value"),
    [
        ("reviewer_id", None),
        ("reviewer_id", uuid4()),
        ("requester_id", uuid4()),
        ("file_id", uuid4()),
        ("approved_scope", {"recorded": False}),
        ("approved_scope", None),
    ],
)
def test_incomplete_approval(db_request, submitted, reviews, attr, value):
    submitted.decide(db_request.user, approve=True)
    setattr(submitted, attr, value)
    db_request.db.flush()
    assert reviews.claim(submitted.id) is None
    db_request.db.refresh(submitted)
    assert submitted.state == "blocked"


def test_invalid_path_blocks_work(db_request, submitted, reviews):
    submitted.digest = "invalid"
    submitted.decide(db_request.user, approve=True)
    db_request.db.flush()
    assert reviews.claim(submitted.id) is None
    db_request.db.refresh(submitted)
    assert submitted.state == "blocked"


def test_refuse_live_file(db_request, reviews):
    file = FileFactory.create(filename="example-1.0.tar.gz")
    row = FileRemoval.capture(file, UserFactory.create())
    db_request.db.add(row)
    db_request.db.flush()
    row.decide(UserFactory.create(), approve=True)
    db_request.db.flush()
    assert reviews.claim(row.id) is None
    db_request.db.refresh(row)
    assert row.state == "blocked"


def test_task_uses_configured_hosting(db_request, submitted, monkeypatch, mocker):
    submitted.decide(db_request.user, approve=True)
    db_request.db.flush()
    hosting = mocker.Mock()
    hosting.absent.return_value = True
    hosting.status.return_value = 410
    monkeypatch.setitem(db_request.registry, "file_removal.factory", lambda r: hosting)
    monkeypatch.setitem(
        db_request.registry, "sqlalchemy.engine", db_request.db.connection()
    )
    remove_distribution(db_request, str(submitted.id))
    db_request.db.refresh(submitted)
    assert submitted.state == "complete"
    assert hosting.remove.call_count == 4
    assert hosting.status.call_count == 6
    remove_distribution(db_request, str(uuid4()))
    assert hosting.remove.call_count == 4
