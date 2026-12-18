# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import datetime as dt
import enum
import typing

from uuid import UUID

from pyramid.authorization import Allow
from pyramid.httpexceptions import HTTPPermanentRedirect
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    Enum,
    FetchedValue,
    ForeignKey,
    Index,
    UniqueConstraint,
    func,
    literal,
    or_,
    orm,
    text,
)
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import (
    Mapped,
    column_property,
    declared_attr,
    mapped_column,
    relationship,
)

from warehouse import db
from warehouse.accounts.models import TermsOfServiceEngagement, User
from warehouse.authnz import Permissions
from warehouse.constants import RateLimitPeriod
from warehouse.events.models import HasEvents
from warehouse.events.tags import EventTag
from warehouse.observations.models import HasObservations, Observation, ObservationKind
from warehouse.organizations.constants import REACTIVATE_BY_PAYING_WITHIN
from warehouse.utils.attrs import make_repr
from warehouse.utils.db import orm_session_from_obj
from warehouse.utils.db.types import TZDateTime, bool_false, datetime_now

if typing.TYPE_CHECKING:
    from pyramid.request import Request

    from warehouse.oidc.models import PendingOIDCPublisher
    from warehouse.packaging.models import Project
    from warehouse.subscriptions.models import StripeCustomer, StripeSubscription


class OrganizationRoleType(enum.StrEnum):
    Owner = "Owner"
    BillingManager = "Billing Manager"
    Manager = "Manager"
    Member = "Member"


class OrganizationRole(db.Model):
    __tablename__ = "organization_roles"
    __table_args__ = (
        Index("organization_roles_user_id_idx", "user_id"),
        Index("organization_roles_organization_id_idx", "organization_id"),
        UniqueConstraint(
            "user_id",
            "organization_id",
            name="_organization_roles_user_organization_uc",
        ),
    )

    __repr__ = make_repr("role_name")

    role_name: Mapped[OrganizationRoleType] = mapped_column(
        Enum(OrganizationRoleType, values_callable=lambda x: [e.value for e in x]),
    )
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", onupdate="CASCADE", ondelete="CASCADE"),
    )

    user: Mapped[User] = relationship(back_populates="organization_roles", lazy=False)
    organization: Mapped[Organization] = relationship(
        back_populates="roles", lazy=False
    )


class OrganizationProject(db.Model):
    __tablename__ = "organization_projects"
    __table_args__ = (
        Index("organization_projects_organization_id_idx", "organization_id"),
        Index("organization_projects_project_id_idx", "project_id"),
        UniqueConstraint(
            "organization_id",
            "project_id",
            name="_organization_projects_organization_project_uc",
        ),
    )

    __repr__ = make_repr("project_id", "organization_id")

    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", onupdate="CASCADE", ondelete="CASCADE"),
    )

    organization: Mapped[Organization] = relationship(lazy=False)
    project: Mapped[Project] = relationship(lazy=False)


def namespace_covers(prefix_column, normalized_name):
    """
    SQL predicate: ``prefix_column`` is a namespace prefix covering
    ``normalized_name``, meaning it is equal to it or its hyphen-component
    boundary ancestor. ``foo`` covers ``foo`` and ``foo-bar``, but not ``foobar``.
    """
    return or_(
        prefix_column == normalized_name,
        literal(normalized_name).like(prefix_column.concat("-%")),
    )


def covered_by_namespace(name_column, prefix):
    """
    SQL predicate: ``name_column`` falls under the namespace ``prefix``, meaning it
    is equal to it or one of its hyphen-component boundary descendants.
    """
    return or_(
        name_column == prefix,
        name_column.like(literal(prefix).concat("-%")),
    )


class Namespace(db.Model):
    """
    A reserved project name prefix, as described by PEP 752.

    A namespace covers the prefix itself and every project whose normalized name
    begins with ``<prefix>-``. Which organizations may create new projects under
    it is expressed by the :class:`NamespaceGrant` rows.
    """

    __tablename__ = "namespaces"
    __table_args__ = (
        CheckConstraint(
            "name ~* '^([A-Z0-9]|[A-Z0-9][A-Z0-9._-]*[A-Z0-9])$'::text",
            name="namespace_valid_name",
        ),
    )

    __repr__ = make_repr("normalized_name")

    name: Mapped[str]
    normalized_name: Mapped[str] = mapped_column(
        Computed("normalize_pep426_name(name)", persisted=True),
        unique=True,
    )
    is_open: Mapped[bool_false] = mapped_column(
        comment="When true, anyone may create matching projects",
    )
    created: Mapped[datetime_now]

    grants: Mapped[list[NamespaceGrant]] = relationship(
        back_populates="namespace",
        cascade="all, delete-orphan",
    )


class NamespaceGrant(db.Model):
    __tablename__ = "namespace_grants"
    __table_args__ = (
        Index("namespace_grants_namespace_id_idx", "namespace_id"),
        Index("namespace_grants_organization_id_idx", "organization_id"),
        UniqueConstraint(
            "namespace_id",
            "organization_id",
            name="_namespace_grants_namespace_organization_uc",
        ),
    )

    __repr__ = make_repr("namespace_id", "organization_id")

    namespace_id: Mapped[UUID] = mapped_column(
        ForeignKey("namespaces.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    is_owner: Mapped[bool_false] = mapped_column(
        comment="True for the grant of the reserving organization",
    )
    created: Mapped[datetime_now]

    namespace: Mapped[Namespace] = relationship(back_populates="grants", lazy=False)
    organization: Mapped[Organization] = relationship(
        back_populates="namespace_grants", lazy=False
    )


class OrganizationStripeSubscription(db.Model):
    __tablename__ = "organization_stripe_subscriptions"
    __table_args__ = (
        Index(
            "organization_stripe_subscriptions_organization_id_idx", "organization_id"
        ),
        Index(
            "organization_stripe_subscriptions_subscription_id_idx", "subscription_id"
        ),
        UniqueConstraint(
            "organization_id",
            "subscription_id",
            name="_organization_stripe_subscriptions_organization_subscription_uc",
        ),
    )

    __repr__ = make_repr("organization_id", "subscription_id")

    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    subscription_id: Mapped[UUID] = mapped_column(
        ForeignKey("stripe_subscriptions.id", onupdate="CASCADE", ondelete="CASCADE"),
    )

    organization: Mapped[Organization] = relationship(lazy=False)
    subscription: Mapped[StripeSubscription] = relationship(lazy=False)


class OrganizationTermsOfServiceEngagement(db.Model):
    __tablename__ = "organization_terms_of_service_engagements"
    __table_args__ = (
        Index(
            "organization_terms_of_service_engagements_org_id_revision_idx",
            "organization_id",
            "revision",
        ),
    )

    __repr__ = make_repr("organization_id")

    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    revision: Mapped[str]
    created: Mapped[dt.datetime] = mapped_column(TZDateTime)
    engagement: Mapped[TermsOfServiceEngagement]

    organization: Mapped[Organization] = relationship(
        lazy=False, back_populates="terms_of_service_engagements"
    )


class OrganizationStripeCustomer(db.Model):
    __tablename__ = "organization_stripe_customers"
    __table_args__ = (
        Index("organization_stripe_customers_organization_id_idx", "organization_id"),
        Index(
            "organization_stripe_customers_stripe_customer_id_idx", "stripe_customer_id"
        ),
        UniqueConstraint(
            "organization_id",
            "stripe_customer_id",
            name="_organization_stripe_customers_organization_customer_uc",
        ),
    )

    __repr__ = make_repr("organization_id", "stripe_customer_id")

    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    stripe_customer_id: Mapped[UUID] = mapped_column(
        ForeignKey("stripe_customers.id", onupdate="CASCADE", ondelete="CASCADE"),
    )

    organization: Mapped[Organization] = relationship(lazy=False)
    customer: Mapped[StripeCustomer] = relationship(lazy=False)


class OIDCIssuerType(enum.StrEnum):
    GitHub = "github"
    GitLab = "gitlab"
    Google = "google"
    ActiveState = "activestate"


class OrganizationOIDCIssuer(db.Model):
    __tablename__ = "organization_oidc_issuers"
    __table_args__ = (
        Index("organization_oidc_issuers_issuer_url_idx", "issuer_url"),
        Index("organization_oidc_issuers_organization_id_idx", "organization_id"),
        UniqueConstraint(
            "organization_id",
            "issuer_type",
            "issuer_url",
            name="_organization_oidc_issuers_org_type_url_uc",
        ),
    )

    __repr__ = make_repr("organization_id", "issuer_type", "issuer_url")

    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    issuer_type: Mapped[OIDCIssuerType] = mapped_column(
        Enum(OIDCIssuerType, values_callable=lambda x: [e.value for e in x]),
        comment="Type of OIDC issuer",
    )
    issuer_url: Mapped[str] = mapped_column(
        comment="Custom OIDC issuer URL (e.g., https://gitlab.company.com)",
    )
    created: Mapped[datetime_now] = mapped_column(
        comment="Datetime when the issuer was added",
    )
    created_by_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id"),
        comment="Admin user who created the issuer mapping",
    )

    organization: Mapped[Organization] = relationship(
        back_populates="oidc_issuers", lazy=False
    )
    created_by: Mapped[User] = relationship(lazy=False)


class OrganizationType(enum.StrEnum):
    Community = "Community"
    Company = "Company"


class OrganizationDeactivationReason(enum.StrEnum):
    NoPaidSeat = "no_paid_seat"
    OwnerRemoved = "owner_removed"


class OrganizationFactory:
    def __init__(self, request):
        self.request = request

    def __getitem__(self, organization):
        # Try returning organization with matching name.
        try:
            return (
                self.request.db.query(Organization)
                .filter(
                    Organization.normalized_name
                    == func.normalize_pep426_name(organization)
                )
                .one()
            )
        except NoResultFound:
            pass
        # Try redirecting to a renamed organization.
        try:
            organization = (
                self.request.db.query(Organization)
                .join(
                    OrganizationNameCatalog,
                    OrganizationNameCatalog.organization_id == Organization.id,
                )
                .filter(
                    OrganizationNameCatalog.normalized_name
                    == func.normalize_pep426_name(organization)
                )
                .one()
            )
            raise HTTPPermanentRedirect(
                self.request.matched_route.generate(
                    {
                        **self.request.matchdict,
                        # Organization routes call this placeholder either
                        # "organization" or "organization_name".
                        "organization": organization.normalized_name,
                        "organization_name": organization.normalized_name,
                    }
                )
            )
        except NoResultFound:
            raise KeyError from None


class OrganizationApplicationFactory:
    def __init__(self, request):
        self.request = request

    def __getitem__(self, organization_application_id: str) -> OrganizationApplication:
        # A segment that isn't a UUID fails in Postgres instead of finding no row.
        try:
            application_id = UUID(organization_application_id)
        except ValueError:
            raise KeyError from None
        # Try returning organization application with matching id.
        try:
            return (
                self.request.db.query(OrganizationApplication)
                .filter(OrganizationApplication.id == application_id)
                .filter(
                    OrganizationApplication.status
                    != OrganizationApplicationStatus.Withdrawn
                )
                .one()
            )
        except NoResultFound:
            raise KeyError from None


class OrganizationMixin:
    @declared_attr
    def __table_args__(cls):
        return (
            CheckConstraint(
                "name ~* '^([A-Z0-9]|[A-Z0-9][A-Z0-9._-]*[A-Z0-9])$'::text",
                name=f"{cls.__tablename__}_valid_name",
            ),
            CheckConstraint(
                "link_url ~* '^https?://.*'::text",
                name=f"{cls.__tablename__}_valid_link_url",
            ),
        )

    name: Mapped[str] = mapped_column(comment="The account name used in URLS")

    display_name: Mapped[str] = mapped_column(comment="Display name used in UI")
    orgtype: Mapped[enum.Enum] = mapped_column(
        Enum(OrganizationType, values_callable=lambda x: [e.value for e in x]),
        comment="What type of organization such as Community or Company",
    )
    link_url: Mapped[str] = mapped_column(
        comment="External URL associated with the organization"
    )
    description: Mapped[str] = mapped_column(
        comment="Description of the business or project the organization represents",
    )


# TODO: Determine if this should also utilize SitemapMixin
class Organization(OrganizationMixin, HasEvents, db.Model):
    __tablename__ = "organizations"

    @declared_attr
    def __table_args__(cls):
        return (
            *super().__table_args__,
            CheckConstraint(
                "(project_create_ratelimit_count IS NULL) = "
                "(project_create_ratelimit_period IS NULL)",
                name="organizations_project_create_ratelimit_complete",
            ),
        )

    __repr__ = make_repr("name")

    normalized_name: Mapped[str] = mapped_column(
        unique=True,
        server_default=FetchedValue(),
        server_onupdate=FetchedValue(),
    )
    is_active: Mapped[bool_false] = mapped_column(
        comment="When True, the organization is active and all features are available.",
    )
    deactivated: Mapped[dt.datetime | None] = mapped_column(
        TZDateTime,
        comment="Datetime the organization was deactivated. NULL while active.",
    )
    deactivated_reason: Mapped[OrganizationDeactivationReason | None] = mapped_column(
        Enum(
            OrganizationDeactivationReason,
            values_callable=lambda x: [e.value for e in x],
        ),
        comment="Why the organization was deactivated, if known.",
    )
    created: Mapped[datetime_now] = mapped_column(
        index=True,
        comment="Datetime the organization was created.",
    )
    upload_limit: Mapped[int | None] = mapped_column(
        comment="Maximum file size limit in bytes for projects in this organization",
    )
    total_size_limit: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="Maximum total size limit in bytes for projects in this organization",
    )
    project_create_ratelimit_count: Mapped[int | None] = mapped_column(
        comment=(
            "Project creation rate limit count, e.g. the 20 in '20 per hour'. "
            "NULL means no override: the configured default applies."
        ),
    )
    project_create_ratelimit_period: Mapped[RateLimitPeriod | None] = mapped_column(
        comment=(
            "Period the count is measured over. Must be NULL exactly when "
            "project_create_ratelimit_count is NULL."
        ),
    )
    application: Mapped[OrganizationApplication] = relationship(
        back_populates="organization"
    )

    users: Mapped[list[User]] = relationship(
        secondary=OrganizationRole.__table__,
        back_populates="organizations",
        viewonly=True,
    )
    roles: Mapped[list[OrganizationRole]] = relationship(back_populates="organization")
    invitations: Mapped[list[OrganizationInvitation]] = relationship(
        back_populates="organization"
    )
    teams: Mapped[list[Team]] = relationship(
        back_populates="organization",
        order_by=lambda: Team.name.asc(),  # noqa: PLW0108
    )
    projects: Mapped[list[Project]] = relationship(
        secondary=OrganizationProject.__table__,
        back_populates="organization",
        viewonly=True,
    )
    customer: Mapped[StripeCustomer] = relationship(
        secondary=OrganizationStripeCustomer.__table__,
        back_populates="organization",
        uselist=False,
        viewonly=True,
    )
    subscriptions: Mapped[list[StripeSubscription]] = relationship(
        secondary=OrganizationStripeSubscription.__table__,
        back_populates="organization",
        viewonly=True,
    )
    terms_of_service_engagements: Mapped[list[OrganizationTermsOfServiceEngagement]] = (
        relationship(
            back_populates="organization",
            viewonly=True,
        )
    )
    manual_activation: Mapped[OrganizationManualActivation | None] = relationship(
        back_populates="organization",
        uselist=False,
    )
    deactivation_schedule: Mapped[OrganizationDeactivationSchedule | None] = (
        relationship(
            back_populates="organization",
            uselist=False,
            cascade="all, delete-orphan",
            passive_deletes=True,
        )
    )
    oidc_issuers: Mapped[list[OrganizationOIDCIssuer]] = relationship(
        back_populates="organization",
    )
    pending_oidc_publishers: Mapped[list[PendingOIDCPublisher]] = relationship(
        back_populates="pypi_organization",
    )
    namespace_grants: Mapped[list[NamespaceGrant]] = relationship(
        back_populates="organization",
        passive_deletes="all",
    )

    @property
    def project_create_ratelimit_string(self) -> str | None:
        """Composed `limits`-syntax string, or None when no override is set."""
        count = self.project_create_ratelimit_count
        period = self.project_create_ratelimit_period
        if count is None and period is None:
            return None
        if count is None or period is None:
            raise ValueError(
                "Project creation rate limit requires both count and period"
            )
        return f"{count} per {period.value}"

    @property
    def owners(self):
        """Return all users who are owners of the organization."""
        session = orm_session_from_obj(self)
        owner_roles = (
            session.query(User.id)
            .join(OrganizationRole.user)
            .filter(
                OrganizationRole.role_name == OrganizationRoleType.Owner,
                OrganizationRole.organization == self,
            )
            .subquery()
        )
        return session.query(User).join(owner_roles, User.id == owner_roles.c.id).all()

    def record_event(self, *, tag, request: Request = None, additional=None):
        """Record organization name in events in case organization is ever deleted."""
        super().record_event(
            tag=tag,
            request=request,
            additional={"organization_name": self.name, **additional},
        )

    @property
    def good_standing(self):
        """Legacy property - use is_in_good_standing() for new code.

        Check if organization is in good standing and can perform actions.
        """
        return self.is_in_good_standing()

    def is_in_good_standing(self) -> bool:
        """Check if organization is in good standing and can perform actions.

        This is the canonical method for determining if an organization
        meets all requirements to operate (uploads, invitations, etc.).

        Returns True if:
        1. Organization is active (not deleted/deactivated)
        2. For Company organizations: Has active subscription OR active manual
           activation
        3. For Community organizations: Just needs to be active
        """
        if not self.is_active:
            return False

        # Community organizations only need to be active
        if self.orgtype != OrganizationType.Company:
            return True

        # Company organizations need active subscription OR manual activation
        return self.active_subscription is not None or (
            self.manual_activation is not None and self.manual_activation.is_active
        )

    @property
    def is_awaiting_initial_billing(self) -> bool:
        """Check if this Company organization has never activated billing."""
        if not self.is_active or self.orgtype != OrganizationType.Company:
            return False

        if bool(self.subscriptions) or self.manual_activation is not None:
            return False

        return (
            self.events.filter(
                self.Event.tag.in_(
                    (
                        EventTag.Organization.SubscriptionCreate,
                        EventTag.Organization.ManualActivationAdd,
                    )
                )
            ).first()
            is None
        )

    @property
    def lacks_paid_seat(self) -> bool:
        """Active Company organization without billing in good standing."""
        return self.is_active and not self.is_in_good_standing()

    def deactivate(self, reason: OrganizationDeactivationReason) -> None:
        """Deactivate once, preserving the original timestamp and reason."""
        if not self.is_active:
            return
        self.is_active = False
        self.deactivated = dt.datetime.now(dt.UTC)
        self.deactivated_reason = reason

    def reactivate(self) -> None:
        self.is_active = True
        self.deactivated = None
        self.deactivated_reason = None

    @property
    def reactivation_deadline(self) -> dt.date | None:
        """Last day (UTC) owners can reactivate by paying."""
        if (
            self.deactivated is None
            or self.deactivated_reason != OrganizationDeactivationReason.NoPaidSeat
        ):
            return None
        return (self.deactivated + REACTIVATE_BY_PAYING_WITHIN).date()

    @property
    def reactivates_on_payment(self) -> bool:
        deadline = self.reactivation_deadline
        return (
            deadline is not None
            and dt.datetime.now(dt.UTC).date() <= deadline
            and bool(self.owners)
        )

    def reactivate_after_payment(self, *, request: Request) -> None:
        # Lock and reload so a deactivation running right now can't be missed.
        request.db.get(
            Organization, self.id, with_for_update=True, populate_existing=True
        )
        if not self.reactivates_on_payment:
            return
        self.reactivate()
        self.record_event(
            tag=EventTag.Organization.OrganizationReactivate,
            request=request,
            additional={"reason": "paid_seat"},
        )

    def can_manage_members(self) -> bool:
        """Check if this organization may invite or remove members.

        Only for good standing orgs or active orgs needing to invite billing managers.
        """
        return self.is_in_good_standing() or self.lacks_paid_seat

    def get_billing_status_display(self) -> str:
        """Get a human-readable billing status for display in forms.

        Returns the organization name with billing status suffix if not in
        good standing.
        """
        if self.is_in_good_standing():
            return self.name
        return f"{self.name} (Billing inactive)"

    def __acl__(self):
        session = orm_session_from_obj(self)

        acls = [
            (
                Allow,
                "group:admins",
                (
                    Permissions.AdminOrganizationsRead,
                    Permissions.AdminOrganizationsWrite,
                    Permissions.AdminOrganizationsNameWrite,
                ),
            ),
            (Allow, "group:moderators", Permissions.AdminOrganizationsRead),
        ]

        # Get all of the users for this organization.
        query = session.query(OrganizationRole).filter(
            OrganizationRole.organization == self
        )
        query = query.options(orm.lazyload(OrganizationRole.organization))
        query = query.join(User).order_by(User.id.asc())
        for role in sorted(
            query.all(),
            key=lambda x: [e.value for e in OrganizationRoleType].index(x.role_name),
        ):
            # *** NOTE ***:
            # When updating these ACLS, please also update the matrix in
            # `warehouse/templates/manage/organization/roles.html` to ensure that
            # the UI is consistent with the actual ACLs.
            #
            # Allow all people in organization read access.
            # Allow write access depending on role.
            if role.role_name == OrganizationRoleType.Owner:
                # Allowed:
                # - View organization (Permissions.OrganizationsRead)
                # - View team (Permissions.OrganizationTeamsRead)
                # - Invite/remove organization member (Permissions.OrganizationsManage)
                # - Create/delete team and add/remove members (OrganizationTeamsManage)
                # - Manage billing (Permissions.OrganizationsBillingManage)
                # - Add project (Permissions.OrganizationProjectsAdd)
                # - Remove project (Permissions.OrganizationProjectsRemove)
                # Disallowed:
                # - (none)
                acls.append(
                    (
                        Allow,
                        f"user:{role.user.id}",
                        [
                            Permissions.OrganizationsRead,
                            Permissions.OrganizationsRoleRemove,
                            Permissions.OrganizationTeamsRead,
                            Permissions.OrganizationsManage,
                            Permissions.OrganizationTeamsManage,
                            Permissions.OrganizationsBillingManage,
                            Permissions.OrganizationProjectsAdd,
                            Permissions.OrganizationProjectsRemove,
                        ],
                    )
                )
            elif role.role_name == OrganizationRoleType.BillingManager:
                # Allowed:
                # - View organization (Permissions.OrganizationsRead)
                # - View team (Permissions.OrganizationTeamsRead)
                # - Manage billing (Permissions.OrganizationsBillingManage)
                # Disallowed:
                # - Invite/remove organization member (Permissions.OrganizationsManage)
                # - Remove own org/team role (Permissions.OrganizationsRoleRemove)
                # - Create/delete team and add/remove members (OrganizationTeamsManage)
                # - Add project (Permissions.OrganizationProjectsAdd)
                # - Remove project (Permissions.OrganizationProjectsRemove)
                acls.append(
                    (
                        Allow,
                        f"user:{role.user.id}",
                        [
                            Permissions.OrganizationsRead,
                            Permissions.OrganizationTeamsRead,
                            Permissions.OrganizationsBillingManage,
                        ],
                    )
                )
            elif role.role_name == OrganizationRoleType.Manager:
                # Allowed:
                # - View organization (Permissions.OrganizationsRead)
                # - View team (Permissions.OrganizationTeamsRead)
                # - Create/delete team and add/remove members (OrganizationTeamsManage)
                # - Add project (Permissions.OrganizationProjectsAdd)
                # Disallowed:
                # - Invite/remove organization member (Permissions.OrganizationsManage)
                # - Manage billing (Permissions.OrganizationsBillingManage)
                # - Remove project (Permissions.OrganizationProjectsRemove)
                acls.append(
                    (
                        Allow,
                        f"user:{role.user.id}",
                        [
                            Permissions.OrganizationsRead,
                            Permissions.OrganizationsRoleRemove,
                            Permissions.OrganizationTeamsRead,
                            Permissions.OrganizationTeamsManage,
                            Permissions.OrganizationProjectsAdd,
                        ],
                    )
                )
            else:
                # No member-specific write access needed for now.

                # Allowed:
                # - View organization (Permissions.OrganizationsRead)
                # - View team (Permissions.OrganizationTeamsRead)
                # Disallowed:
                # - Invite/remove organization member (Permissions.OrganizationsManage)
                # - Create/delete team and add/remove members (OrganizationTeamsManage)
                # - Manage billing (Permissions.OrganizationsBillingManage)
                # - Add project (Permissions.OrganizationProjectsAdd)
                # - Remove project (Permissions.OrganizationProjectsRemove)
                acls.append(
                    (
                        Allow,
                        f"user:{role.user.id}",
                        [
                            Permissions.OrganizationsRead,
                            Permissions.OrganizationsRoleRemove,
                            Permissions.OrganizationTeamsRead,
                        ],
                    )
                )
        return acls

    @property
    def active_subscription(self):
        for subscription in self.subscriptions:
            if not subscription.is_restricted:
                return subscription
        return None

    @property
    def manageable_subscription(self):
        for subscription in self.subscriptions:
            if subscription.is_manageable:
                return subscription
        return None

    def customer_name(self, site_name="PyPI"):
        return f"{site_name} Organization - {self.display_name} ({self.name})"


class OrganizationManualActivation(db.Model):
    __tablename__ = "organization_manual_activations"

    __repr__ = make_repr("organization_id", "seat_limit", "expires")

    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"),
        primary_key=True,
        comment="Foreign key to organization",
    )
    organization: Mapped[Organization] = relationship(
        back_populates="manual_activation"
    )

    seat_limit: Mapped[int] = mapped_column(
        comment="Maximum number of organization members allowed"
    )
    expires: Mapped[dt.date] = mapped_column(
        comment="Expiration date for the manual activation"
    )
    created: Mapped[datetime_now] = mapped_column(
        comment="Datetime when manual activation was created"
    )
    created_by_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id"),
        comment="Admin user who created the manual activation",
    )
    created_by: Mapped[User] = relationship()

    id: Mapped[UUID] = mapped_column(
        server_default=text("gen_random_uuid()"),
    )

    @property
    def is_active(self) -> bool:
        """Check if manual activation is currently active (not expired)."""
        return dt.date.today() < self.expires

    @property
    def current_member_count(self) -> int:
        """Get the current number of organization members."""
        # Use roles count instead of users relationship for more reliable counting
        return len([role for role in self.organization.roles if role.user_id])

    @property
    def has_available_seats(self) -> bool:
        """Check if there are available seats for new members."""
        return self.current_member_count < self.seat_limit

    @property
    def available_seats(self) -> int:
        """Get the number of available seats for new members."""
        return max(0, self.seat_limit - self.current_member_count)


class OrganizationDeactivationSchedule(db.ModelBase):
    """Deadline for an unpaid Company org. Deleted once it pays or is deactivated."""

    __tablename__ = "organization_deactivation_schedules"

    __repr__ = make_repr("organization_id", "deactivate_on", "last_notice_days")

    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"),
        primary_key=True,
        comment="Foreign key to organization",
    )
    organization: Mapped[Organization] = relationship(
        back_populates="deactivation_schedule"
    )

    created: Mapped[datetime_now] = mapped_column(
        comment="Datetime when the deactivation notice period started",
    )
    deactivate_on: Mapped[dt.date] = mapped_column(
        comment="Last day (UTC) to purchase a seat before deactivation",
    )
    last_notice_days: Mapped[int] = mapped_column(
        comment="Days-before-deactivation of the most recent notice",
    )


class OrganizationDeactivationNotice(db.Model):
    """An email owed to an org's owners, sent in their next daily batch."""

    __tablename__ = "organization_deactivation_notices"

    __repr__ = make_repr("organization_id", "deactivated")

    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"),
        index=True,
        comment="Foreign key to organization",
    )
    organization: Mapped[Organization] = relationship()

    deactivated: Mapped[bool] = mapped_column(
        comment="True if the org was deactivated, False for a reminder",
    )


class OrganizationApplicationStatus(enum.StrEnum):
    Submitted = "submitted"
    Declined = "declined"
    Deferred = "deferred"
    MoreInformationNeeded = "moreinformationneeded"
    Approved = "approved"
    Withdrawn = "withdrawn"


class OrganizationMembershipSize(enum.StrEnum):
    none = ""
    solo = "1"
    smol = "2-5"
    small = "6-10"
    mid = "11-25"
    medium = "26-50"
    lorge = "51-100"
    large = "100+"


class OrganizationApplication(OrganizationMixin, HasObservations, db.Model):
    __tablename__ = "organization_applications"
    __repr__ = make_repr("name")

    @declared_attr
    def normalized_name(cls):
        return column_property(func.normalize_pep426_name(cls.name))

    submitted_by_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            User.id,
            deferrable=True,
            initially="DEFERRED",
            ondelete="CASCADE",
        ),
        comment="ID of the User which submitted the request",
    )
    submitted: Mapped[datetime_now] = mapped_column(
        index=True,
        comment="Datetime the request was submitted",
    )
    updated: Mapped[dt.datetime | None] = mapped_column(
        onupdate=func.now(),
        comment="Datetime the request was last updated",
    )
    status: Mapped[enum.Enum] = mapped_column(
        Enum(
            OrganizationApplicationStatus,
            values_callable=lambda x: [e.value for e in x],
        ),
        server_default=OrganizationApplicationStatus.Submitted,
        comment="Status of the request",
    )

    usage: Mapped[str | None] = mapped_column(
        comment="Description of how the applicant plans to use Organizations",
    )
    membership_size: Mapped[enum.Enum | None] = mapped_column(
        Enum(
            OrganizationMembershipSize,
            values_callable=lambda x: [e.value for e in x],
        ),
        comment="Anticipated size of Organization Membership",
    )

    organization_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            Organization.id,
            deferrable=True,
            initially="DEFERRED",
            ondelete="CASCADE",
        ),
        comment="If the request was approved, ID of resulting Organization",
    )

    submitted_by: Mapped[User] = relationship(
        back_populates="organization_applications"
    )
    organization: Mapped[Organization] = relationship(
        back_populates="application", viewonly=True
    )

    def get_observations(self, kind: ObservationKind) -> list[Observation]:
        return [
            observation
            for observation in self.observations
            if observation.kind == kind.value[0]
        ]

    @property
    def information_requests(self):
        return self.get_observations(ObservationKind.InformationRequest)

    @property
    def notes(self):
        return self.get_observations(ObservationKind.AdminNote)

    @property
    def conversation(self):
        """
        Information requests and internal notes, merged into a single
        chronological (oldest first) thread for admin display.
        """
        return sorted(self.information_requests + self.notes, key=lambda x: x.created)

    def __lt__(self, other: OrganizationApplication) -> bool:
        return self.name < other.name

    def __acl__(self):
        return [
            (
                Allow,
                f"user:{self.submitted_by.id}",
                (Permissions.OrganizationApplicationsManage,),
            )
        ]


class OrganizationNameCatalog(db.Model):
    __tablename__ = "organization_name_catalog"
    __table_args__ = (
        Index("organization_name_catalog_normalized_name_idx", "normalized_name"),
        Index("organization_name_catalog_organization_id_idx", "organization_id"),
        UniqueConstraint(
            "normalized_name",
            "organization_id",
            name="_organization_name_catalog_normalized_name_organization_uc",
        ),
        UniqueConstraint(
            "normalized_name",
            name="_organization_name_catalog_normalized_name_uc",
        ),
    )

    __repr__ = make_repr("normalized_name", "organization_id")

    normalized_name: Mapped[str] = mapped_column(index=True)
    organization_id: Mapped[UUID | None] = mapped_column(index=True)


class OrganizationInvitationStatus(enum.Enum):
    Pending = "pending"
    Expired = "expired"


class OrganizationInvitation(db.Model):
    __tablename__ = "organization_invitations"
    __table_args__ = (
        Index("organization_invitations_user_id_idx", "user_id"),
        UniqueConstraint(
            "user_id",
            "organization_id",
            name="_organization_invitations_user_organization_uc",
        ),
    )

    __repr__ = make_repr("invite_status", "user", "organization")

    invite_status: Mapped[enum.Enum] = mapped_column(
        Enum(
            OrganizationInvitationStatus, values_callable=lambda x: [e.value for e in x]
        ),
    )
    token: Mapped[str]
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", onupdate="CASCADE", ondelete="CASCADE"),
        index=True,
    )
    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", onupdate="CASCADE", ondelete="CASCADE"),
        index=True,
    )

    user: Mapped[User] = relationship(
        back_populates="organization_invitations", lazy=False
    )
    organization: Mapped[Organization] = relationship(
        back_populates="invitations", lazy=False
    )


class TeamRoleType(enum.StrEnum):
    Member = "Member"


class TeamRole(db.Model):
    __tablename__ = "team_roles"
    __table_args__ = (
        Index("team_roles_user_id_idx", "user_id"),
        Index("team_roles_team_id_idx", "team_id"),
        UniqueConstraint(
            "user_id",
            "team_id",
            name="_team_roles_user_team_uc",
        ),
    )

    __repr__ = make_repr("role_name", "team", "user")

    role_name: Mapped[enum.Enum] = mapped_column(
        Enum(TeamRoleType, values_callable=lambda x: [e.value for e in x]),
    )
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    team_id: Mapped[UUID] = mapped_column(
        ForeignKey("teams.id", onupdate="CASCADE", ondelete="CASCADE"),
    )

    user: Mapped[User] = relationship(lazy=False)
    team: Mapped[Team] = relationship(lazy=False)


class TeamProjectRoleType(enum.StrEnum):
    Owner = "Owner"  # Granted "Administer" permissions.
    Maintainer = "Maintainer"  # Granted "Upload" permissions.


class TeamProjectRole(db.Model):
    __tablename__ = "team_project_roles"
    __table_args__ = (
        Index("team_project_roles_project_id_idx", "project_id"),
        Index("team_project_roles_team_id_idx", "team_id"),
        UniqueConstraint(
            "project_id",
            "team_id",
            name="_team_project_roles_project_team_uc",
        ),
    )

    __repr__ = make_repr("role_name", "team", "project")

    role_name: Mapped[enum.Enum] = mapped_column(
        Enum(TeamProjectRoleType, values_callable=lambda x: [e.value for e in x]),
    )
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    team_id: Mapped[UUID] = mapped_column(
        ForeignKey("teams.id", onupdate="CASCADE", ondelete="CASCADE"),
    )

    project: Mapped[Project] = relationship(
        lazy=False, back_populates="team_project_roles"
    )
    team: Mapped[Team] = relationship(lazy=False)


class TeamFactory:
    def __init__(self, request, organization=None):
        self.request = request
        self.organization = organization

    def __getitem__(self, name):
        if self.organization is None:
            organization = OrganizationFactory(self.request)[name]
            return TeamFactory(self.request, organization)
        try:
            return (
                self.request.db.query(Team)
                .filter(
                    Team.organization == self.organization,
                    Team.normalized_name == func.normalize_pep426_name(name),
                )
                .one()
            )
        except NoResultFound:
            raise KeyError from None


class Team(HasEvents, db.Model):
    __tablename__ = "teams"
    __table_args__ = (
        Index("teams_organization_id_idx", "organization_id"),
        CheckConstraint(
            r"name ~* '^([^\s/._-]|[^\s/._-].*[^\s/._-])$'::text",
            name="teams_valid_name",
        ),
    )

    __repr__ = make_repr("name", "organization")

    name: Mapped[str] = mapped_column()
    normalized_name: Mapped[str] = column_property(func.normalize_team_name(name))
    organization_id: Mapped[UUID] = mapped_column(
        ForeignKey("organizations.id", onupdate="CASCADE", ondelete="CASCADE"),
    )
    created: Mapped[datetime_now] = mapped_column(index=True)

    organization: Mapped[Organization] = relationship(
        lazy=False, back_populates="teams"
    )
    members: Mapped[list[User]] = relationship(
        secondary=TeamRole.__table__, back_populates="teams", viewonly=True
    )
    projects: Mapped[list[Project]] = relationship(
        secondary=TeamProjectRole.__table__, back_populates="team", viewonly=True
    )

    def record_event(self, *, tag, request: Request = None, additional=None):
        """Record org and team name in events in case they are ever deleted."""
        super().record_event(
            tag=tag,
            request=request,
            additional={
                "organization_name": self.organization.name,
                "team_name": self.name,
                **additional,
            },
        )

    def __acl__(self):
        return self.organization.__acl__()
