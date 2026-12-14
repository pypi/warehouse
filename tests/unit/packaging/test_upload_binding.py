# SPDX-License-Identifier: Apache-2.0

import base64
import datetime as dt

from types import SimpleNamespace
from uuid import uuid4

import pytest

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pyasn1.codec.der.encoder import encode as der_encode
from pyasn1.type.char import UTF8String
from pypi_attestations import Attestation, AttestationType
from sigstore.verify import Verifier
from sqlalchemy import select

from tests.common.attestations import fake_provenance
from tests.common.db.oidc import (
    ActiveStatePublisherFactory,
    GitHubPublisherFactory,
    GitLabPublisherFactory,
    GooglePublisherFactory,
)
from tests.common.db.organizations import (
    OrganizationOIDCIssuerFactory,
    OrganizationProjectFactory,
)
from tests.common.db.packaging import FileFactory, RoleFactory
from warehouse.attestations.models import Provenance
from warehouse.cli.file_history import verify
from warehouse.events.tags import EventTag
from warehouse.packaging.models import File, JournalEntry
from warehouse.packaging.removal_history import resolve_upload, stage, staged_history
from warehouse.packaging.removals import FileRemoval, request_historical_removal
from warehouse.packaging.upload_binding import publisher_event_fields

ISSUER = "https://ci.example.invalid"
EMAIL = "builder@example.invalid"
COMMIT = "d" * 40


def upload(session, kind, *, attested=False):
    file = FileFactory.create(filename="example-1.0.tar.gz", upload_time=None)
    project = file.release.project
    role = RoleFactory.create(project=project)
    issuer = None
    if kind == "google":
        publisher = GooglePublisherFactory.create(email=EMAIL, sub="123456")
    elif kind == "active":
        publisher = ActiveStatePublisherFactory.create()
    else:
        org = OrganizationProjectFactory.create(project=project).organization
        issuer = OrganizationOIDCIssuerFactory.create(
            organization=org, issuer_type="gitlab", issuer_url=ISSUER
        )
        publisher = GitLabPublisherFactory.create(
            namespace="sample",
            project="example",
            issuer_url=ISSUER,
            namespace_id="123",
            workflow_filepath=".gitlab-ci.yml",
        )
    project.oidc_publishers.append(publisher)
    request = SimpleNamespace(
        registry=SimpleNamespace(settings={"file_removal.record_publisher": "1"}),
        user=None,
        oidc_publisher=publisher,
        oidc_claims={"sha": COMMIT},
    )
    fields = publisher_event_fields(request, project.id, file, attested=attested)
    assert list(fields) == ["publisher_binding_v1"]
    assert len(fields["publisher_binding_v1"]) == 64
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
            "publisher_url": publisher.publisher_url(request.oidc_claims),
            **fields,
        },
    )
    journal = JournalEntry(
        name=project.name,
        version=file.release.version,
        action=f"add {file.python_version} file {file.filename}",
        submitted_by=None,
    )
    session.add_all([journal, event])
    session.flush()
    return SimpleNamespace(
        file=file,
        event=event,
        publisher=publisher,
        project=project,
        owner=role.user,
        request=request,
        issuer=issuer,
        args=(project.id, role.user_id, file.filename),
    )


@pytest.mark.parametrize("kind", ["google", "active", "gitlab"])
def test_authenticated_binding(db_request, kind, monkeypatch):
    session = db_request.db
    case = upload(session, kind)
    assert resolve_upload(session, *case.args) is None
    assert resolve_upload(session, *case.args, trusted_publisher=True) is None
    original = resolve_upload(session, *case.args, recorded=True)
    assert original.recorded
    assert original.publisher_id == case.publisher.id
    session.delete(case.file)
    session.flush()
    assert stage(session, original, case.owner.id, 1)
    db_request.user = case.owner
    monkeypatch.setitem(db_request.registry, "file_removal.history", staged_history)
    assert request_historical_removal(db_request, case.project, original.file_id)
    row = session.scalars(select(FileRemoval)).one()
    assert row.original == original
    assert row.state == "pending"


def test_capture_controls(db_session):
    case = upload(db_session, "active")
    request = case.request
    request.registry.settings.clear()
    assert (
        publisher_event_fields(request, case.project.id, case.file, attested=False)
        == {}
    )
    request.registry.settings["file_removal.record_publisher"] = "1"
    request.user = case.owner
    assert (
        publisher_event_fields(request, case.project.id, case.file, attested=False)
        == {}
    )
    request.user = None
    request.oidc_publisher = GitHubPublisherFactory.create()
    assert (
        publisher_event_fields(request, case.project.id, case.file, attested=False)
        == {}
    )


@pytest.mark.parametrize(
    ("kind", "change"),
    [
        ("google", "subject"),
        ("google", "empty"),
        ("google", "email"),
        ("active", "actor"),
        ("active", "missing"),
        ("active", "tamper"),
        ("active", "project"),
        ("active", "digest"),
        ("active", "duplicate_method"),
        ("gitlab", "organization"),
        ("gitlab", "issuer"),
        ("gitlab", "commit"),
        ("gitlab", "namespace"),
        ("gitlab", "workflow"),
        ("gitlab", "late"),
    ],
)
def test_record_mismatch(db_session, kind, change):
    case = upload(db_session, kind)
    pub = case.publisher
    event = dict(case.event.additional)
    if change == "subject":
        pub.sub = "different"
    elif change == "empty":
        pub.sub = ""
    elif change == "email":
        pub.email = "other@example.invalid"
    elif change == "actor":
        pub.actor_id = str(uuid4())
    elif change == "missing":
        del event["publisher_binding_v1"]
    elif change == "tamper":
        event["publisher_binding_v1"] = "0" * 64
    elif change == "project":
        case.project.oidc_publishers.clear()
    elif change == "digest":
        case.file.sha256_digest = "0" * 64
    elif change == "organization":
        db_session.delete(case.issuer)
    elif change == "issuer":
        case.issuer.issuer_url = "https://other.invalid"
    elif change == "commit":
        event["publisher_url"] += "?extra"
    elif change == "namespace":
        pub.namespace_id = None
    elif change == "workflow":
        pub.workflow_filepath = "other.yml"
    elif change == "late":
        case.issuer.created += dt.timedelta(days=1)
    case.event.additional = event
    db_session.flush()
    assert (
        resolve_upload(
            db_session,
            *case.args,
            recorded=True,
            trusted_publisher=change == "duplicate_method",
        )
        is None
    )


def certificate(kind, change):
    # Local leaf only. Exercise the real certificate identity policy while
    # simulating the Sigstore chain and transparency log verification boundary.
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test only")])
    now = dt.datetime.now(dt.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(42)
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(minutes=1))
    )
    if kind == "google":
        email = EMAIL if change != "email" else "other@example.invalid"
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.RFC822Name(email)]), critical=False
        )
        fields = {1: "https://accounts.google.com" if change != "issuer" else ISSUER}
    else:
        repo = f"{ISSUER}/sample/example"
        fields = {
            8: ISSUER if change != "issuer" else "https://gitlab.com",
            12: repo,
            13: COMMIT,
            17: "123" if change != "owner" else "999",
            18: f"{repo}//.gitlab-ci.yml@{COMMIT}" if change != "workflow" else "wrong",
        }
    for n, value in fields.items():
        data = value.encode() if n == 1 else der_encode(UTF8String(value))
        builder = builder.add_extension(
            x509.UnrecognizedExtension(
                x509.ObjectIdentifier(f"1.3.6.1.4.1.57264.1.{n}"), data
            ),
            critical=False,
        )
    return builder.sign(key, hashes.SHA256())


@pytest.mark.parametrize(
    ("kind", "change", "valid"),
    [
        ("google", "ok", True),
        ("google", "issuer", False),
        ("google", "email", False),
        ("google", "unbound", False),
        ("google", "legacy", True),
        ("google", "url", False),
        ("google", "unsigned", False),
        ("gitlab", "ok", True),
        ("gitlab", "legacy", True),
        ("gitlab", "issuer", False),
        ("gitlab", "workflow", False),
        ("gitlab", "owner", False),
        ("gitlab", "digest", False),
        ("gitlab", "organization", False),
        ("gitlab", "missing_url", False),
        ("gitlab", "unsigned", False),
    ],
)
def test_attestation_policy(db_session, mocker, kind, change, valid):
    case = upload(db_session, kind, attested=True)
    # An incomplete snapshot without provenance cannot downgrade the proof.
    assert resolve_upload(db_session, *case.args, recorded=True) is None
    data = fake_provenance(
        case.file.filename,
        case.file.sha256_digest,
        [AttestationType.PYPI_PUBLISH_V1],
        "example",
        "release.yml",
        "1.0",
        publisher=case.publisher.attestation_identity,
    )
    cert = certificate(kind, change)
    material = data["attestation_bundles"][0]["attestations"][0][
        "verification_material"
    ]
    material["certificate"] = base64.b64encode(
        cert.public_bytes(serialization.Encoding.DER)
    ).decode()
    db_session.add(Provenance(file=case.file, provenance=data))
    if change in {"unbound", "legacy"}:
        event = dict(case.event.additional)
        del event["publisher_binding_v1"]
        case.event.additional = event
        if kind == "google" and change == "legacy":
            case.publisher.sub = ""
    if change == "url":
        case.event.additional = {**case.event.additional, "publisher_url": ISSUER}
    if change == "missing_url":
        case.event.additional = {**case.event.additional, "publisher_url": None}
    if change == "organization":
        db_session.delete(case.issuer)
    if change == "digest":
        case.file.sha256_digest = "1" * 64
    db_session.flush()
    assert resolve_upload(db_session, *case.args, recorded=True) is None

    if change != "unsigned":

        def check(attestation, policy):
            policy.verify(cert)
            return "application/vnd.in-toto+json", attestation.envelope.statement

        mocker.patch.object(Attestation, "to_bundle", lambda attestation: attestation)
        production = mocker.patch.object(Verifier, "production")
        production.return_value.verify_dsse.side_effect = check
    original = resolve_upload(db_session, *case.args, trusted_publisher=True)
    assert (original is not None) is valid
    if valid:
        production.assert_called_once_with(offline=True)
        assert not original.recorded
        assert original.publisher_id == case.publisher.id


def test_cli_exclusive(cli):
    result = cli.invoke(
        verify,
        [
            "--project-id",
            str(uuid4()),
            "--requester-id",
            str(uuid4()),
            "--filename",
            "example-1.0.tar.gz",
            "--trusted-publisher",
            "--recorded-publisher",
        ],
    )
    assert result.exit_code == 2
    assert "exactly one" in result.output
