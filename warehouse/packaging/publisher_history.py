# SPDX-License-Identifier: Apache-2.0

"""Verify historical Trusted Publisher evidence without contacting the issuer."""

import re

from uuid import UUID

from pypi_attestations import (
    AttestationType,
    Distribution,
    GitHubPublisher,
    GitLabPublisher,
    GooglePublisher,
    Provenance,
    Publisher,
)
from sigstore.verify import policy
from sqlalchemy import text

from warehouse.packaging.upload_binding import (
    _fingerprint,
    custom_gitlab,
    google_binding,
)

# Compare the signed workflow to an independent project binding in the restore.
# A publisher URL or a project-wide short-lived token event alone is insufficient.
_BINDING = text("""
    SELECT p.id, g.repository_owner_id AS owner_id
    FROM public.oidc_publisher_project_association a
    JOIN public.oidc_publishers p ON p.id = a.oidc_publisher_id
    JOIN public.github_oidc_publishers g ON g.id = p.id
    WHERE a.project_id = :project_id
      AND p.discriminator = 'github_oidc_publishers'
      AND :kind = 'GitHub'
      AND g.repository_owner || '/' || g.repository_name = :repository
      AND g.workflow_filename = :workflow AND g.environment = :environment
    UNION ALL
    SELECT p.id, g.namespace_id AS owner_id
    FROM public.oidc_publisher_project_association a
    JOIN public.oidc_publishers p ON p.id = a.oidc_publisher_id
    JOIN public.gitlab_oidc_publishers g ON g.id = p.id
    WHERE a.project_id = :project_id
      AND p.discriminator = 'gitlab_oidc_publishers'
      AND :kind = 'GitLab' AND g.issuer_url = 'https://gitlab.com'
      AND g.namespace || '/' || g.project = :repository
      AND g.workflow_filepath = :workflow AND g.environment = :environment
    LIMIT 2
""")

# Fulcio Source Repository Digest and Source Repository Owner Identifier.
_COMMIT = "1.3.6.1.4.1.57264.1.13"
_OWNER = "1.3.6.1.4.1.57264.1.17"
_REF = "1.3.6.1.4.1.57264.1.14"
_CONFIG = "1.3.6.1.4.1.57264.1.18"


def _custom_binding(snapshot, project_id, row, publisher):
    matches = [
        g
        for g in custom_gitlab(snapshot, project_id, row)
        if f"{g.namespace}/{g.project}" == publisher.repository
        and g.workflow_filepath == publisher.workflow_filepath
        and g.environment == (publisher.environment or "")
        and (
            not row.has_binding
            or row.binding
            == _fingerprint(project_id, row, row.publisher_url, g, attested=True)
        )
    ]
    return matches[0] if len(matches) == 1 else None


def verified_publisher(snapshot, project_id: UUID, row) -> UUID | None:
    records = (
        snapshot.execute(
            text(
                "SELECT provenance FROM public.provenance WHERE file_id = :id LIMIT 2"
            ),
            {"id": row.id},
        )
        .scalars()
        .all()
    )
    if len(records) != 1:
        return None
    try:
        (bundle,) = Provenance.model_validate(records[0]).attestation_bundles
        publisher = bundle.publisher
        if not 1 <= len(bundle.attestations) <= 2:
            return None
        distribution = Distribution(name=row.filename, digest=row.sha256_digest)
    except ValueError:
        return None

    identity: Publisher | policy.VerificationPolicy = publisher
    custom = None
    if isinstance(publisher, GooglePublisher):
        publisher_id = google_binding(snapshot, project_id, row, publisher.email)
        if publisher_id is None:
            return None
    elif isinstance(publisher, GitLabPublisher) and not (
        row.publisher_url or ""
    ).startswith("https://gitlab.com/"):
        if not row.publisher_url:
            return None
        custom = _custom_binding(snapshot, project_id, row, publisher)
        if custom is None:
            return None
        publisher_id, owner_id, base = custom.id, custom.namespace_id, custom.issuer_url
        # The library's standard GitLab policy fixes the issuer to gitlab.com.
        # Trust only the restored project organization's registered issuer.
        identity = policy.AllOf(
            [
                policy.OIDCIssuerV2(base),
                policy.OIDCSourceRepositoryURI(f"{base}/{publisher.repository}"),
                policy.OIDCSourceRepositoryOwnerIdentifier(owner_id),
            ]
        )
    else:
        if row.has_binding:
            return None
        if isinstance(publisher, GitHubPublisher):
            base, workflow = "https://github.com", publisher.workflow
        else:
            base, workflow = "https://gitlab.com", publisher.workflow_filepath
        bindings = snapshot.execute(
            _BINDING,
            {
                "project_id": project_id,
                "kind": publisher.kind,
                "repository": publisher.repository,
                "workflow": workflow,
                "environment": publisher.environment or "",
            },
        ).all()
        if len(bindings) != 1 or not bindings[0].owner_id:
            return None
        publisher_id, owner_id = bindings[0].id, bindings[0].owner_id
    seen = set()
    for attestation in bundle.attestations:
        try:
            predicate, _ = attestation.verify(identity, distribution, offline=True)
            claims = attestation.certificate_claims
        except Exception:  # noqa: BLE001
            # Invalid signatures, malformed claims and unavailable offline
            # trust material must never fall back to a URL-only match.
            return None
        if predicate in seen or predicate not in {
            AttestationType.PYPI_PUBLISH_V1,
            AttestationType.SLSA_PROVENANCE_V1,
        }:
            return None
        seen.add(predicate)
        if isinstance(publisher, GooglePublisher):
            continue
        commit = claims.get(_COMMIT, "")
        if (
            claims.get(_OWNER) != owner_id
            or not re.fullmatch("[0-9a-f]{40}", commit)
            or row.publisher_url != f"{base}/{publisher.repository}/commit/{commit}"
        ):
            return None
        if custom:
            config = f"{base}/{publisher.repository}//{custom.workflow_filepath}"
            if claims.get(_CONFIG) not in {
                f"{config}@{suffix}" for suffix in (commit, claims.get(_REF)) if suffix
            }:
                return None
    if AttestationType.PYPI_PUBLISH_V1 not in seen:
        return None
    return publisher_id
