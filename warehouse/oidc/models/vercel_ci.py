# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import typing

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

    from warehouse.oidc.services import OIDCPublisherService

VERCEL_CI_OIDC_ISSUER_URL = "https://oidc.vercel.com/~vercel-ci"


def _check_repository(
    ground_truth: str, signed_claim: str, _all_signed_claims: SignedClaims, **_kwargs
) -> bool:
    return bool(signed_claim) and ground_truth == signed_claim.lower()


def _check_ref(
    _ground_truth: str, signed_claim: str, _all_signed_claims: SignedClaims, **_kwargs
) -> bool:
    # Runs for fork pull requests have a `refs/pull/<number>/head` ref.
    if not signed_claim.startswith(("refs/heads/", "refs/tags/")):
        raise InvalidPublisherError(
            f"Publishing from {signed_claim!r} is not supported, only from "
            "branches and tags"
        )
    return True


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

    @validates("repository")
    def _lowercase_repository(self, _key: str, repository: str) -> str:
        # GitHub owner and repository names are case-insensitive.
        return repository.lower()

    __required_verifiable_claims__: dict[str, CheckClaimCallable[Any]] = {
        "team_name": oidccore.check_claim_binary(str.__eq__),
        "repository": _check_repository,
        "task": oidccore.check_claim_binary(str.__eq__),
        "ref": _check_ref,
        "jti": oidccore.check_existing_jti,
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
    def ref(self) -> str:
        """Placeholder value for ref (not used)."""
        return "placeholder"

    @property
    def jti(self) -> str:
        """Placeholder value for JTI."""
        return "placeholder"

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
            "ref": claims_obj.get("ref"),
            "invocation_id": claims_obj.get("invocation_id"),
            "invocation_attempt": claims_obj.get("invocation_attempt"),
        }

    def __str__(self) -> str:
        return f"{self.team_name}: {self.repository} {self.task}"

    def exists(self, session: Session) -> bool:
        return session.query(
            exists().where(
                and_(
                    self.__class__.team_name == self.team_name,
                    self.__class__.repository == self.repository,
                    self.__class__.task == self.task,
                )
            )
        ).scalar()

    @property
    def admin_details(self) -> list[tuple[str, str]]:
        return [
            ("Team", self.team_name),
            ("Repository", self.repository),
            ("Task", self.task),
        ]

    @classmethod
    def lookup_by_claims(cls, session: Session, signed_claims: SignedClaims) -> Self:
        query: Query = Query(cls).filter_by(
            team_name=signed_claims["team_name"],
            repository=signed_claims["repository"].lower(),
            task=signed_claims["task"],
        )
        if publisher := query.with_session(session).one_or_none():
            return publisher
        raise InvalidPublisherError("Publisher with matching claims was not found")


class VercelCIPublisher(VercelCIPublisherMixin, OIDCPublisher):
    __tablename__ = "vercel_ci_oidc_publishers"
    __mapper_args__ = {"polymorphic_identity": "vercel_ci_oidc_publishers"}
    __table_args__ = (
        UniqueConstraint(
            "team_name",
            "repository",
            "task",
            name="_vercel_ci_oidc_publisher_uc",
        ),
    )

    id: Mapped[UUID] = mapped_column(ForeignKey(OIDCPublisher.id), primary_key=True)
    team_id: Mapped[str | None] = mapped_column(
        comment="Vercel team ID, recorded from the first accepted token"
    )
    repository_id: Mapped[str | None] = mapped_column(
        comment="Source repository ID, recorded from the first accepted token"
    )

    def check_recorded_ids(self, signed_claims: SignedClaims) -> None:
        # Names can be released and claimed by someone else, so the IDs behind
        # them are recorded on first use and verified after that.
        for claim_name in ("team_id", "repository_id"):
            recorded_id = getattr(self, claim_name)
            if recorded_id and recorded_id != signed_claims[claim_name]:
                raise InvalidPublisherError(
                    f"The {claim_name} claim does not match the ID recorded for "
                    "this publisher"
                )

    def verify_claims(
        self, signed_claims: SignedClaims, publisher_service: OIDCPublisherService
    ) -> bool:
        super().verify_claims(signed_claims, publisher_service)
        self.check_recorded_ids(signed_claims)
        self.team_id = signed_claims["team_id"]
        self.repository_id = signed_claims["repository_id"]
        return True

    @property
    def admin_details(self) -> list[tuple[str, str]]:
        details = super().admin_details
        if self.team_id:
            details.append(("Team ID", self.team_id))
        if self.repository_id:
            details.append(("Repository ID", self.repository_id))
        return details

    def verify_url(self, url: str) -> bool:
        # The repository is stored in lowercase, but a project can link to it in
        # any case. `<repository>.git` redirects to the repository.
        base_url = self.publisher_base_url
        if url.lower().startswith(base_url):
            url = base_url + url[len(base_url) :]
        return super().verify_url(url.removesuffix("/").removesuffix(".git"))


class PendingVercelCIPublisher(VercelCIPublisherMixin, PendingOIDCPublisher):
    __tablename__ = "pending_vercel_ci_oidc_publishers"
    __mapper_args__ = {"polymorphic_identity": "pending_vercel_ci_oidc_publishers"}
    __table_args__ = (  # type: ignore[assignment]
        UniqueConstraint(
            "team_name",
            "repository",
            "task",
            name="_pending_vercel_ci_oidc_publisher_uc",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        ForeignKey(PendingOIDCPublisher.id), primary_key=True
    )

    def _existing_publisher(self, session: Session) -> VercelCIPublisher | None:
        return (
            session.query(VercelCIPublisher)
            .filter_by(
                team_name=self.team_name,
                repository=self.repository,
                task=self.task,
            )
            .one_or_none()
        )

    def verify_claims(
        self, signed_claims: SignedClaims, publisher_service: OIDCPublisherService
    ) -> bool:
        super().verify_claims(signed_claims, publisher_service)
        # A project is created once this returns, so first check the token against
        # the IDs recorded by the publisher this one would turn into.
        if publisher := self._existing_publisher(publisher_service.db):
            publisher.check_recorded_ids(signed_claims)
        return True

    def reify(self, session: Session) -> VercelCIPublisher:
        """
        Returns a `VercelCIPublisher` for this `PendingVercelCIPublisher`,
        deleting the `PendingVercelCIPublisher` in the process.
        """
        publisher = self._existing_publisher(session) or VercelCIPublisher(
            team_name=self.team_name,
            repository=self.repository,
            task=self.task,
        )

        session.delete(self)
        return publisher
