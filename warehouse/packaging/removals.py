# SPDX-License-Identifier: Apache-2.0

"""Private, per-distribution requests. Keep the snapshot across index deletion."""

import datetime as dt

from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, Index, or_, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from warehouse import db, tasks
from warehouse.admin.flags import AdminFlag, AdminFlagValue
from warehouse.packaging.models import File, Filename, Role
from warehouse.utils import now
from warehouse.utils.db.types import bool_false, datetime_now
from warehouse.utils.file_removal import (
    DistributionFile,
    RemovalClaim,
    process_removal,
)

MAX_ATTEMPTS = 5


def direct_owner(session, project_id: UUID, requester_id: UUID) -> bool:
    return (
        session.scalar(
            select(Role.id).filter_by(
                project_id=project_id, user_id=requester_id, role_name="Owner"
            )
        )
        is not None
    )


class FileRemoval(db.Model):
    __tablename__ = "file_removals"
    __table_args__ = (
        CheckConstraint(
            "state IN ('pending', 'declined', 'approved', 'running', "
            "'complete', 'blocked')"
        ),
        Index("file_removals_queue", "state", "retry_at"),
        CheckConstraint(
            "NOT recorded OR publisher_id IS NOT NULL",
            name="file_removals_recorded_publisher",
        ),
        Index("file_removals_project", "project_id", "created"),
    )

    # These are historical identities. In particular, deleting a File must
    # never cascade to the approved scope or make a reused project name match.
    project_id: Mapped[UUID]
    project_name: Mapped[str]
    file_id: Mapped[UUID] = mapped_column(unique=True)
    filename: Mapped[str]
    digest: Mapped[str]
    requester_id: Mapped[UUID]
    publisher_id: Mapped[UUID | None]
    recorded: Mapped[bool_false]
    created: Mapped[datetime_now]
    state: Mapped[str] = mapped_column(default="pending")
    reviewer_id: Mapped[UUID | None]
    reviewed: Mapped[dt.datetime | None]
    approved_scope: Mapped[dict | None] = mapped_column(JSONB)
    attempts: Mapped[int] = mapped_column(default=0)
    lease_id: Mapped[UUID | None]
    retry_at: Mapped[dt.datetime | None]
    completed: Mapped[dt.datetime | None]

    @property
    def original(self):
        return DistributionFile(
            self.project_id,
            self.file_id,
            self.filename,
            self.digest,
            self.publisher_id,
            bool(self.recorded),
        )

    @classmethod
    def capture(cls, file, user):
        project = file.release.project
        row = cls(
            project_id=project.id,
            project_name=project.name,
            file_id=file.id,
            filename=file.filename,
            digest=file.blake2_256_digest,
            requester_id=user.id,
        )
        if row.original.path != file.path:
            raise ValueError("Noncanonical distribution path")
        return row

    @property
    def review_scope(self):
        return {
            "project_id": str(self.project_id),
            "file_id": str(self.file_id),
            "requester_id": str(self.requester_id),
            "reviewer_id": str(self.reviewer_id),
            "filename": self.filename,
            "digest": self.digest,
            "publisher_id": str(self.publisher_id) if self.publisher_id else None,
            "recorded": bool(self.recorded),
        }

    def decide(self, reviewer, *, approve):
        if self.state != "pending" or self.requester_id == reviewer.id:
            raise ValueError("Independent review required")
        self.reviewer_id = reviewer.id
        self.reviewed = now()
        self.state = "approved" if approve else "declined"
        if approve:
            self.approved_scope = self.review_scope
            self.retry_at = self.reviewed


def request_historical_removal(request, project, file_id):
    """Only operator-verified records can establish historical ownership."""
    lookup = request.registry["file_removal.history"]
    original = lookup(request.db, project.id, request.user.id, file_id)
    if not original or original.project_id != project.id or original.file_id != file_id:
        return False
    if original.publisher_id and not direct_owner(
        request.db, project.id, request.user.id
    ):
        return False
    try:
        path = original.path
    except ValueError:
        return False
    if not request.db.scalar(
        select(Filename.id).filter_by(filename=original.filename)
    ) or request.db.scalar(
        select(File.id).where(
            or_(
                File.id == file_id,
                File.filename == original.filename,
                File.path == path,
            )
        )
    ):
        return False
    return (
        request.db.scalar(
            insert(FileRemoval)
            .values(
                project_id=project.id,
                project_name=project.name,
                requester_id=request.user.id,
                publisher_id=original.publisher_id,
                recorded=original.recorded,
                file_id=file_id,
                filename=original.filename,
                digest=original.blake2_256_digest,
            )
            .on_conflict_do_nothing(index_elements=[FileRemoval.file_id])
            .returning(FileRemoval.id)
        )
        is not None
    )


def due():
    return select(FileRemoval).where(
        FileRemoval.state.in_(("approved", "running")),
        FileRemoval.retry_at <= now(),
        FileRemoval.attempts < MAX_ATTEMPTS,
    )


class DatabaseReviews:
    """Commit a bounded lease before I/O. Only its current holder may finish."""

    def __init__(self, sessions):
        self.sessions = sessions

    def claim(self, request_id):
        with self.sessions.begin() as session:
            row = session.scalar(
                due().filter_by(id=request_id).with_for_update(skip_locked=True)
            )
            if row is None:
                return None
            if session.scalar(
                select(AdminFlag.id).where(
                    AdminFlag.id.in_(
                        [
                            AdminFlagValue.DISALLOW_DELETION.value,
                            AdminFlagValue.READ_ONLY.value,
                        ]
                    ),
                    AdminFlag.enabled.is_(True),
                )
            ):
                return None
            try:
                path = row.original.path
            except ValueError:
                path = None
            scope = row.approved_scope
            if (
                not path
                or scope != row.review_scope
                or not row.reviewer_id
                or row.reviewer_id == row.requester_id
                or scope["recorded"] is not row.recorded
                or (row.recorded and not row.publisher_id)
                or session.scalar(
                    select(File.id).where(
                        or_(
                            File.id == row.file_id,
                            File.filename == row.filename,
                            File.path == path,
                        )
                    )
                )
                or (
                    row.publisher_id
                    and not direct_owner(session, row.project_id, row.requester_id)
                )
            ):
                # Do not keep re-queueing a permanently invalid approval.
                row.state = "blocked"
                row.retry_at = row.lease_id = None
                return None
            approved = DistributionFile(
                UUID(scope["project_id"]),
                UUID(scope["file_id"]),
                scope["filename"],
                scope["digest"],
                row.publisher_id,
                row.recorded,
            )
            row.state = "running"
            row.attempts += 1
            row.lease_id = uuid4()
            # A crashed worker's lease expires after its hard time limit.
            row.retry_at = now() + dt.timedelta(minutes=5 * 2 ** (row.attempts - 1))
            return RemovalClaim(row.lease_id, approved, row.original)

    def complete(self, request_id, lease_id):
        with self.sessions.begin() as session:
            row = session.scalar(
                select(FileRemoval)
                .filter_by(id=request_id, state="running", lease_id=lease_id)
                .with_for_update()
            )
            if row is None or row.retry_at <= now():
                raise ValueError("Expired removal lease")
            row.completed = now()
            row.state = "complete"
            row.lease_id = row.retry_at = None


@tasks.task(ignore_result=True, time_limit=240, acks_late=True)
def remove_distribution(request, request_id):
    factory = request.registry.get("file_removal.factory")
    if factory is None:
        return
    reviews = DatabaseReviews(sessionmaker(bind=request.registry["sqlalchemy.engine"]))
    process_removal(UUID(request_id), reviews=reviews, hosting=factory(request))


@tasks.task(ignore_result=True)
def queue_removals(request):
    # The database is the durable queue, including after a lost broker message.
    for row in request.db.scalars(due().order_by(FileRemoval.retry_at).limit(25)):
        request.task(remove_distribution).delay(str(row.id))
