# SPDX-License-Identifier: Apache-2.0

import json

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from pypi_attestations import Attestation, AttestationType
from pyramid.httpexceptions import HTTPBadRequest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tests.common.db.accounts import UserFactory
from tests.common.db.oidc import GitHubPublisherFactory, GitLabPublisherFactory
from tests.common.db.packaging import FileFactory, RoleFactory
from warehouse.admin.views.file_removals import review_removal
from warehouse.attestations.models import Provenance
from warehouse.events.tags import EventTag
from warehouse.packaging.models import File, JournalEntry
from warehouse.packaging.removal_history import resolve_upload, stage, staged_history
from warehouse.packaging.removals import (
    DatabaseReviews,
    FileRemoval,
    request_historical_removal,
)


@pytest.fixture
def published(request, db_session, github_provenance, gitlab_provenance):
    if getattr(request, "param", "github") == "github":
        provenance = github_provenance
        publisher = GitHubPublisherFactory.create(
            repository_owner="pypa",
            repository_name="sampleproject",
            repository_owner_id="647025",
            workflow_filename="release.yml",
            environment="",
        )
    else:
        provenance = gitlab_provenance
        publisher = GitLabPublisherFactory.create(
            namespace="pep740-example",
            project="sampleproject",
            namespace_id="98134409",
            workflow_filepath=".gitlab-ci.yml",
            environment="",
        )
    attestation = provenance.attestation_bundles[0].attestations[0]
    subject = json.loads(attestation.envelope.statement)["subject"][0]
    commit = attestation.certificate_claims["1.3.6.1.4.1.57264.1.13"]
    file = FileFactory.create(
        filename=subject["name"],
        sha256_digest=subject["digest"]["sha256"],
        upload_time=None,
    )
    project = file.release.project
    role = RoleFactory.create(project=project)
    project.oidc_publishers.append(publisher)
    event = File.Event(
        source=file,
        tag=EventTag.File.FileAdd,
        ip_address=None,
        additional={
            "submitted_by": "OpenID created token",
            "project_id": str(project.id),
            "canonical_version": file.release.canonical_version,
            "filename": file.filename,
            "uploaded_via_trusted_publisher": True,
            "publisher_url": publisher.publisher_url({"sha": commit}),
        },
    )
    journal = JournalEntry(
        name=project.name,
        version=file.release.version,
        action=f"add {file.python_version} file {file.filename}",
        submitted_by=None,
    )
    record = Provenance(file=file, provenance=provenance.model_dump(mode="json"))
    db_session.add_all([journal, event, record])
    db_session.flush()
    return SimpleNamespace(
        args=(project.id, role.user_id, file.filename),
        file=file,
        role=role,
        project=project,
        publisher=publisher,
        journal=journal,
        event=event,
        record=record,
    )


@pytest.mark.parametrize("published", ["github", "gitlab"], indirect=True)
def test_signed_publishers(db_session, published):
    assert resolve_upload(db_session, *published.args) is None
    original = resolve_upload(db_session, *published.args, trusted_publisher=True)
    assert original.publisher_id == published.publisher.id
    assert original.path == published.file.path
    assert original.file_id == published.file.id


@pytest.mark.parametrize(
    "change",
    [
        "maintainer",
        "uploader",
        "event",
        "commit",
        "sha256",
        "owner_id",
        "workflow",
        "environment",
        "association",
        "missing",
        "ambiguous",
        "malformed",
        "different_provider",
        "unexpected_binding",
        "empty",
        "duplicate",
        "signature",
    ],
)
def test_insufficient_evidence(db_session, published, change):
    case = published
    if change == "maintainer":
        case.role.role_name = "Maintainer"
    elif change == "uploader":
        case.journal.submitted_by = case.role.user
    elif change == "event":
        case.event.additional = {
            **case.event.additional,
            "submitted_by": case.role.user.username,
        }
    elif change == "commit":
        case.event.additional = {
            **case.event.additional,
            "publisher_url": case.publisher.publisher_url(),
        }
    elif change == "sha256":
        case.file.sha256_digest = "0" * 64
    elif change == "owner_id":
        case.publisher.repository_owner_id = "1234"
    elif change == "workflow":
        case.publisher.workflow_filename = "other.yml"
    elif change == "environment":
        case.publisher.environment = "other"
    elif change == "association":
        case.project.oidc_publishers.clear()
    elif change == "missing":
        db_session.delete(case.record)
    elif change == "ambiguous":
        db_session.add(
            Provenance(file_id=case.file.id, provenance=case.record.provenance)
        )
    elif change == "unexpected_binding":
        case.event.additional = {**case.event.additional, "publisher_binding_v1": "bad"}
    elif change == "malformed":
        case.record.provenance = {}
    else:
        data = deepcopy(case.record.provenance)
        bundle = data["attestation_bundles"][0]
        if change == "different_provider":
            bundle["publisher"] = {"kind": "Google", "email": "test@example.invalid"}
        elif change == "empty":
            bundle["attestations"] = []
        elif change == "duplicate":
            bundle["attestations"] *= 2
        else:
            bundle["attestations"][0]["envelope"]["signature"] = "AAAA"
        case.record.provenance = data
    db_session.flush()
    assert resolve_upload(db_session, *case.args, trusted_publisher=True) is None


def test_slsa_alone_is_insufficient(db_session, published, mocker):
    verify = mocker.patch.object(
        Attestation, "verify", return_value=(AttestationType.SLSA_PROVENANCE_V1, None)
    )
    assert resolve_upload(db_session, *published.args, trusted_publisher=True) is None
    assert verify.call_args.kwargs == {"offline": True}


@pytest.mark.parametrize("change", ["none", "approval", "worker", "scope"])
def test_owner_and_approval(db_request, published, monkeypatch, change):
    session = db_request.db
    case = published
    original = resolve_upload(session, *case.args, trusted_publisher=True)
    owner = case.role.user
    reviewer = UserFactory.create()
    session.delete(case.file)
    session.flush()
    monkeypatch.setitem(db_request.registry, "file_removal.history", staged_history)
    monkeypatch.setitem(db_request.registry, "file_removal.factory", object())
    db_request.user = owner

    def role(name):
        case.role.role_name = name
        session.flush()

    role("Maintainer")
    assert not stage(session, original, owner.id, 1)
    role("Owner")
    assert stage(session, original, owner.id, 1)
    role("Maintainer")
    assert not request_historical_removal(db_request, case.project, original.file_id)
    role("Owner")
    assert request_historical_removal(db_request, case.project, original.file_id)
    row = session.scalars(select(FileRemoval)).one()
    assert row.original == original
    db_request.user = reviewer
    monkeypatch.setattr(db_request, "route_path", lambda name: "/admin/file-removals/")
    db_request.method = "POST"
    db_request.POST.update(
        request_id=str(row.id),
        filename=row.filename,
        decision="approve",
        verified="yes",
    )
    if change == "approval":
        role("Maintainer")
        with pytest.raises(HTTPBadRequest):
            review_removal(db_request)
        assert row.state == "pending"
        return
    review_removal(db_request)
    if change == "worker":
        role("Maintainer")
    if change == "scope":
        row.publisher_id = uuid4()
    session.flush()
    reviews = DatabaseReviews(
        sessionmaker(
            bind=session.connection(), join_transaction_mode="create_savepoint"
        )
    )
    claim = reviews.claim(row.id)
    if change == "none":
        assert claim.original == claim.approved == original
    else:
        assert claim is None
        session.refresh(row)
        assert row.state == "blocked"
