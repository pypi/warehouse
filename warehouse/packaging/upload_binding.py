# SPDX-License-Identifier: Apache-2.0

"""Corroborate an authenticated upload using an operator-controlled restore."""

import hashlib
import json
import re

from sqlalchemy import text


# Include only identifiers the authenticated Warehouse publisher checks.
# Never retain a token or add raw account identifiers to file events.
def _fingerprint(project_id, file, url, publisher, *, attested):
    match publisher.discriminator:
        case "google_oidc_publishers":
            identity = [publisher.email, publisher.sub]
        case "activestate_oidc_publishers":
            identity = [
                publisher.organization,
                publisher.activestate_project_name,
                publisher.actor_id,
            ]
        case "gitlab_oidc_publishers" if publisher.issuer_url != "https://gitlab.com":
            identity = [
                publisher.issuer_url,
                publisher.namespace,
                publisher.project,
                publisher.namespace_id,
                publisher.workflow_filepath,
                publisher.environment,
            ]
        case _:
            return None
    data = [
        "warehouse.publisher.v1",
        str(project_id),
        str(publisher.id),
        publisher.discriminator,
        identity,
        file.filename,
        file.sha256_digest,
        file.blake2_256_digest,
        url,
        attested,
    ]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def publisher_event_fields(request, project_id, file, *, attested):
    """Called only by the authenticated upload handler, never from form input."""
    if request.registry.settings.get("file_removal.record_publisher") != "1":
        return {}
    publisher = request.oidc_publisher
    if publisher is None or request.user is not None:
        return {}
    url = publisher.publisher_url(request.oidc_claims)
    marker = _fingerprint(project_id, file, url, publisher, attested=attested)
    return {"publisher_binding_v1": marker} if marker else {}


# Restrict every identity to the original project. For a custom GitLab issuer
# also require its registration on the organization owning that project.
_GOOGLE = text("""
    SELECT p.id, p.discriminator, g.email, g.sub
    FROM public.oidc_publisher_project_association a
    JOIN public.oidc_publishers p ON p.id = a.oidc_publisher_id
    JOIN public.google_oidc_publishers g ON g.id = p.id
    WHERE a.project_id = :project_id AND p.discriminator = 'google_oidc_publishers'
""")

_ACTIVE = text("""
    SELECT p.id, p.discriminator, g.organization, g.activestate_project_name, g.actor_id
    FROM public.oidc_publisher_project_association a
    JOIN public.oidc_publishers p ON p.id = a.oidc_publisher_id
    JOIN public.activestate_oidc_publishers g ON g.id = p.id
    WHERE a.project_id = :project_id
      AND p.discriminator = 'activestate_oidc_publishers'
""")

_GITLAB = text("""
    SELECT p.id, p.discriminator, g.issuer_url, g.namespace, g.project,
           g.namespace_id, g.workflow_filepath, g.environment
    FROM public.oidc_publisher_project_association a
    JOIN public.oidc_publishers p ON p.id = a.oidc_publisher_id
    JOIN public.gitlab_oidc_publishers g ON g.id = p.id
    JOIN public.organization_projects op ON op.project_id = a.project_id
    JOIN public.organization_oidc_issuers oi ON oi.organization_id = op.organization_id
       AND oi.issuer_type = 'gitlab' AND oi.issuer_url = g.issuer_url
    WHERE a.project_id = :project_id AND p.discriminator = 'gitlab_oidc_publishers'
      AND g.issuer_url <> 'https://gitlab.com' AND oi.created <= :upload_time
""")


def google_binding(snapshot, project_id, row, email):
    # A Google attestation establishes the email. A pinned subject requires
    # independent corroboration from the authenticated file event.
    if row.publisher_url is not None:
        return None
    matches = [
        g
        for g in snapshot.execute(_GOOGLE, {"project_id": project_id})
        if g.email == email and g.email
    ]
    if row.has_binding:
        matches = [
            g
            for g in matches
            if row.binding == _fingerprint(project_id, row, None, g, attested=True)
        ]
    elif any(g.sub != "" for g in matches):
        return None
    return matches[0].id if len(matches) == 1 else None


def custom_gitlab(snapshot, project_id, row):
    matches = []
    for g in snapshot.execute(
        _GITLAB, {"project_id": project_id, "upload_time": row.upload_time}
    ):
        if not g.namespace_id or not re.fullmatch(
            r"https://[A-Za-z0-9.-]+(?::[0-9]+)?", g.issuer_url
        ):
            continue
        base = f"{g.issuer_url}/{g.namespace}/{g.project}/commit/"
        if not row.publisher_url.startswith(base) or not re.fullmatch(
            "[0-9a-f]{40}", row.publisher_url[len(base) :]
        ):
            continue
        matches.append(g)
    return matches


def recorded_publisher(snapshot, project_id, row):
    """Match only an upload-time binding. Never downgrade a signed case."""
    if (
        not row.has_binding
        or not row.binding
        or snapshot.scalar(
            text("SELECT EXISTS (SELECT 1 FROM public.provenance WHERE file_id = :id)"),
            {"id": row.id},
        )
    ):
        return None
    url = row.publisher_url
    if url is None:
        candidates = [
            g
            for g in snapshot.execute(_GOOGLE, {"project_id": project_id})
            if g.email and g.sub
        ]
    elif url.startswith("https://platform.activestate.com/"):
        candidates = [
            g
            for g in snapshot.execute(_ACTIVE, {"project_id": project_id})
            if g.actor_id
            and g.organization
            and g.activestate_project_name
            and url
            == f"https://platform.activestate.com/{g.organization}/{g.activestate_project_name}"
        ]
    else:
        candidates = custom_gitlab(snapshot, project_id, row)
    ids = [
        g.id
        for g in candidates
        if row.binding == _fingerprint(project_id, row, url, g, attested=False)
    ]
    return ids[0] if len(ids) == 1 else None
