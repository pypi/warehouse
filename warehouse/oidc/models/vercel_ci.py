# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
import typing

from fnmatch import fnmatchcase
from typing import Any, Self
from uuid import UUID

from sqlalchemy import ForeignKey, String, UniqueConstraint, and_, exists
from sqlalchemy.orm import Mapped, Query, mapped_column, validates

import warehouse.oidc.models._core as oidccore

from warehouse.oidc.errors import InvalidPublisherError
from warehouse.oidc.interfaces import SignedClaims
from warehouse.oidc.models._core import (
    CheckClaimCallable,
    OIDCPublisher,
    PendingOIDCPublisher,
)

if typing.TYPE_CHECKING:
    from sqlalchemy.orm import Session

VERCEL_CI_OIDC_ISSUER_URL = "https://oidc.vercel.com/~vercel-ci"


def _check_repository(
    ground_truth: str, signed_claim: str, _all_signed_claims: SignedClaims, **_kwargs
) -> bool:
    return bool(signed_claim) and ground_truth == signed_claim.lower()


def _ref_patterns(ref: str) -> list[str]:
    # The configured ref is one or more glob patterns separated by commas or
    # newlines, e.g. `refs/heads/main, refs/tags/v*`.
    return [pattern.strip() for pattern in re.split(r"[,\n]", ref) if pattern.strip()]


def _ref_match_rank(ref: str, signed_ref: str) -> tuple[bool, int] | None:
    # Lower is more specific: an exact pattern first, then the longest one.
    ranks = [
        (pattern != signed_ref, -len(pattern))
        for pattern in _ref_patterns(ref)
        if fnmatchcase(signed_ref, pattern)
    ]
    return min(ranks, default=None)


def _check_ref(
    ground_truth: str, signed_claim: str, _all_signed_claims: SignedClaims, **_kwargs
) -> bool:
    return (
        bool(signed_claim) and _ref_match_rank(ground_truth, signed_claim) is not None
    )


class VercelCIPublisherMixin:
    """
    Common functionality for both pending and concrete Vercel CI OIDC publishers.
    """

    # The Vercel team slug, e.g. `acme`.
    team_name: Mapped[str] = mapped_column(String, nullable=False)
    # The source repository in lowercase, e.g. `github.com/acme/widgets`.
    repository: Mapped[str] = mapped_column(String, nullable=False)
    # The Turborepo task, e.g. `widgets#publish`.
    task: Mapped[str] = mapped_column(String, nullable=False)
    # Glob patterns the Git ref must match, e.g. `refs/heads/main, refs/tags/v*`.
    ref: Mapped[str] = mapped_column(String, nullable=False)

    @validates("repository")
    def _lowercase_repository(self, _key: str, repository: str) -> str:
        # GitHub owner and repository names are case-insensitive.
        return repository.lower()

    __required_verifiable_claims__: dict[str, CheckClaimCallable[Any]] = {
        "team_name": oidccore.check_claim_binary(str.__eq__),
        "repository": _check_repository,
        "task": oidccore.check_claim_binary(str.__eq__),
        "ref": _check_ref,
    }

    __required_unverifiable_claims__: set[str] = {
        "sub",
        "owner_id",
        "team_id",
        "repository_id",
        "task_definition_id",
        "invocation_id",
        "invocation_attempt",
    }

    __unchecked_claims__ = {"client_id", "act"}

    @property
    def publisher_name(self) -> str:
        return "Vercel CI"

    @property
    def publisher_base_url(self) -> str:
        return f"https://{self.repository}"

    def publisher_url(self, claims: SignedClaims | None = None) -> str:
        return self.publisher_base_url

    def stored_claims(self, claims: SignedClaims | None = None) -> dict:
        claims_obj = claims or SignedClaims({})
        return {
            "invocation_id": claims_obj.get("invocation_id"),
            "invocation_attempt": claims_obj.get("invocation_attempt"),
        }

    def __str__(self) -> str:
        return f"{self.team_name}: {self.repository} {self.task} @ {self.ref}"

    def exists(self, session: Session) -> bool:
        return session.query(
            exists().where(
                and_(
                    self.__class__.team_name == self.team_name,
                    self.__class__.repository == self.repository,
                    self.__class__.task == self.task,
                    self.__class__.ref == self.ref,
                )
            )
        ).scalar()

    @property
    def admin_details(self) -> list[tuple[str, str]]:
        return [
            ("Team", self.team_name),
            ("Repository", self.repository),
            ("Task", self.task),
            ("Ref", self.ref),
        ]

    @classmethod
    def lookup_by_claims(cls, session: Session, signed_claims: SignedClaims) -> Self:
        candidates = (
            Query(cls)
            .filter(
                cls.team_name == signed_claims["team_name"],
                cls.repository == signed_claims["repository"].lower(),
                cls.task == signed_claims["task"],
            )
            .with_session(session)
            .all()
        )
        ranked = [
            (rank, publisher)
            for publisher in candidates
            if (rank := _ref_match_rank(publisher.ref, signed_claims["ref"]))
            is not None
        ]
        if ranked:
            return min(ranked, key=lambda ranked_publisher: ranked_publisher[0])[1]
        raise InvalidPublisherError("Publisher with matching claims was not found")


class VercelCIPublisher(VercelCIPublisherMixin, OIDCPublisher):
    __tablename__ = "vercel_ci_oidc_publishers"
    __mapper_args__ = {"polymorphic_identity": "vercel_ci_oidc_publishers"}
    __table_args__ = (
        UniqueConstraint(
            "team_name",
            "repository",
            "task",
            "ref",
            name="_vercel_ci_oidc_publisher_uc",
        ),
    )

    id: Mapped[UUID] = mapped_column(ForeignKey(OIDCPublisher.id), primary_key=True)


class PendingVercelCIPublisher(VercelCIPublisherMixin, PendingOIDCPublisher):
    __tablename__ = "pending_vercel_ci_oidc_publishers"
    __mapper_args__ = {"polymorphic_identity": "pending_vercel_ci_oidc_publishers"}
    __table_args__ = (  # type: ignore[assignment]
        UniqueConstraint(
            "team_name",
            "repository",
            "task",
            "ref",
            name="_pending_vercel_ci_oidc_publisher_uc",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        ForeignKey(PendingOIDCPublisher.id), primary_key=True
    )

    def reify(self, session: Session) -> VercelCIPublisher:
        """
        Returns a `VercelCIPublisher` for this `PendingVercelCIPublisher`,
        deleting the `PendingVercelCIPublisher` in the process.
        """
        maybe_publisher = (
            session.query(VercelCIPublisher)
            .filter(
                VercelCIPublisher.team_name == self.team_name,
                VercelCIPublisher.repository == self.repository,
                VercelCIPublisher.task == self.task,
                VercelCIPublisher.ref == self.ref,
            )
            .one_or_none()
        )

        publisher = maybe_publisher or VercelCIPublisher(
            team_name=self.team_name,
            repository=self.repository,
            task=self.task,
            ref=self.ref,
        )

        session.delete(self)
        return publisher
