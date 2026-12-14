# SPDX-License-Identifier: Apache-2.0

"""Case-specific historical upload evidence. Never query a backup from the web."""

import datetime as dt

from uuid import UUID

from sqlalchemy import CheckConstraint, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Mapped, mapped_column

from warehouse import db
from warehouse.accounts.models import User
from warehouse.packaging.models import File, Filename, Project
from warehouse.packaging.publisher_history import verified_publisher
from warehouse.packaging.removals import FileRemoval, direct_owner
from warehouse.packaging.upload_binding import recorded_publisher
from warehouse.utils import now
from warehouse.utils.db.types import bool_false
from warehouse.utils.file_removal import DistributionFile

# Read a restored, trusted Warehouse database at a point before index deletion.
# Bind the submitter to the file, not just to the release. All three timestamps
# are transaction defaults. Reject older formats and ambiguous matches.
_UPLOAD = text("""
    SELECT f.id, f.filename, f.blake2_256_digest, f.path, f.sha256_digest,
           f.upload_time, e.additional ? 'publisher_binding_v1' AS has_binding,
           e.additional->>'publisher_binding_v1' AS binding,
           e.additional->>'publisher_url' AS publisher_url,
           j.submitted_date = f.upload_time
           AND e.time = f.upload_time
           AND e.additional->>'filename' = f.filename
           AND e.additional->>'project_id' = p.id::text
           AND e.additional->>'canonical_version' = r.canonical_version
           AS consistent,
           j.submitted_by = u.username
           AND e.additional->>'submitted_by' = u.username::text
           AND e.additional->'uploaded_via_trusted_publisher' = 'false'::jsonb
           AND NOT (e.additional ? 'publisher_binding_v1')
           AND e.additional->>'publisher_url' IS NULL AS personal,
           j.submitted_by IS NULL
           AND e.additional->>'submitted_by' = 'OpenID created token'
           AND e.additional->'uploaded_via_trusted_publisher' = 'true'::jsonb
           AND e.additional ? 'publisher_url'
           AND EXISTS (
               SELECT 1 FROM public.roles
               WHERE project_id = p.id AND user_id = u.id AND role_name = 'Owner'
           ) AS published
    FROM public.release_files f
    JOIN public.releases r ON r.id = f.release_id
    JOIN public.projects p ON p.id = r.project_id
    JOIN public.file_events e ON e.source_id = f.id AND e.tag = 'file:add'
    JOIN public.journals j ON j.name = p.name AND j.version = r.version
        AND j.action = 'add ' || f.python_version || ' file ' || f.filename
    JOIN public.users u ON u.id = :requester_id
    WHERE p.id = :project_id AND f.filename = :filename
    LIMIT 2
""")


def resolve_upload(
    snapshot,
    project_id: UUID,
    requester_id: UUID,
    filename: str,
    *,
    trusted_publisher: bool = False,
    recorded: bool = False,
) -> DistributionFile | None:
    rows = snapshot.execute(
        _UPLOAD,
        {"project_id": project_id, "requester_id": requester_id, "filename": filename},
    ).all()
    if len(rows) != 1 or rows[0].consistent is not True:
        return None
    row = rows[0]
    publisher_id = None
    if trusted_publisher or recorded:
        if row.published is not True or (trusted_publisher and recorded):
            return None
        verifier = recorded_publisher if recorded else verified_publisher
        publisher_id = verifier(snapshot, project_id, row)
        if publisher_id is None:
            return None
    elif row.personal is not True:
        return None
    original = DistributionFile(
        project_id, row.id, row.filename, row.blake2_256_digest, publisher_id, recorded
    )
    try:
        if original.path == row.path:
            return original
    except ValueError:
        pass
    return None


class UploadEvidence(db.ModelBase):
    """Short-lived, operator-staged records for a single verified requester."""

    __tablename__ = "file_removal_evidence"
    __table_args__ = (
        CheckConstraint(
            "NOT recorded OR publisher_id IS NOT NULL",
            name="file_removal_evidence_recorded_publisher",
        ),
    )

    file_id: Mapped[UUID] = mapped_column(primary_key=True)
    project_id: Mapped[UUID]
    requester_id: Mapped[UUID]
    publisher_id: Mapped[UUID | None]
    recorded: Mapped[bool_false]
    filename: Mapped[str] = mapped_column(unique=True)
    digest: Mapped[str]
    expires: Mapped[dt.datetime] = mapped_column(index=True)


def eligible(session, original: DistributionFile, requester_id: UUID) -> bool:
    return bool(
        session.scalar(select(Project.id).where(Project.id == original.project_id))
        and session.scalar(select(User.id).where(User.id == requester_id))
        and (
            original.publisher_id is None
            or direct_owner(session, original.project_id, requester_id)
        )
        and session.scalar(select(Filename.id).filter_by(filename=original.filename))
        and not session.scalar(
            select(File.id).where(
                or_(
                    File.id == original.file_id,
                    File.filename == original.filename,
                    File.path == original.path,
                )
            )
        )
        and not session.scalar(
            select(FileRemoval.id).filter_by(file_id=original.file_id)
        )
    )


def stage(session, original: DistributionFile, requester_id: UUID, hours: int) -> bool:
    if not 1 <= hours <= 168 or not eligible(session, original, requester_id):
        return False
    return (
        session.scalar(
            insert(UploadEvidence)
            .values(
                project_id=original.project_id,
                file_id=original.file_id,
                requester_id=requester_id,
                publisher_id=original.publisher_id,
                recorded=original.recorded,
                filename=original.filename,
                digest=original.blake2_256_digest,
                expires=now() + dt.timedelta(hours=hours),
            )
            .on_conflict_do_nothing()
            .returning(UploadEvidence.file_id)
        )
        is not None
    )


def staged_history(
    session, project_id: UUID, requester_id: UUID, file_id: UUID
) -> DistributionFile | None:
    row = session.scalar(
        select(UploadEvidence)
        .filter_by(project_id=project_id, requester_id=requester_id, file_id=file_id)
        .where(UploadEvidence.expires > now())
    )
    if row is None:
        return None
    return DistributionFile(
        row.project_id,
        row.file_id,
        row.filename,
        row.digest,
        row.publisher_id,
        row.recorded,
    )
