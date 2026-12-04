# SPDX-License-Identifier: Apache-2.0

import datetime as dt
import typing

from uuid import UUID

from packaging.utils import canonicalize_name
from psycopg.errors import UniqueViolation
from sqlalchemy import delete, func, literal, or_, orm, select
from sqlalchemy.exc import NoResultFound
from zope.interface import implementer

from warehouse.accounts.models import TermsOfServiceEngagement, User
from warehouse.constants import RateLimitPeriod
from warehouse.email import (
    send_new_organization_approved_email,
    send_new_organization_declined_email,
    send_new_organization_moreinformationneeded_email,
)
from warehouse.events.tags import EventTag
from warehouse.observations.models import ObservationKind
from warehouse.organizations.checks import reachable_email
from warehouse.organizations.interfaces import IOrganizationService
from warehouse.organizations.models import (
    Namespace,
    NamespaceGrant,
    Organization,
    OrganizationApplication,
    OrganizationApplicationStatus,
    OrganizationInvitation,
    OrganizationInvitationStatus,
    OrganizationNameCatalog,
    OrganizationProject,
    OrganizationRole,
    OrganizationRoleType,
    OrganizationStripeCustomer,
    OrganizationStripeSubscription,
    OrganizationTermsOfServiceEngagement,
    Team,
    TeamProjectRole,
    TeamRole,
    covered_by_namespace,
    namespace_covers,
)
from warehouse.subscriptions.models import StripeSubscription, StripeSubscriptionItem

NAME_FIELD = "name"


class NamespaceConflictError(Exception):
    """
    Raised when a namespace overlaps an existing one, or when deleting a grant
    would leave a namespace without an owner.
    """


# Competing applications declined when another application for the name is approved.
DECLINED_ON_APPROVAL_STATUSES = frozenset(
    {OrganizationApplicationStatus.Submitted, OrganizationApplicationStatus.Deferred}
)


if typing.TYPE_CHECKING:
    from pyramid.request import Request


@implementer(IOrganizationService)
class DatabaseOrganizationService:
    def __init__(self, db_session):
        self.db = db_session

    def get_organization(self, organization_id):
        """
        Return the organization object that represents the given organizationid,
        or None if there is no organization for that ID.
        """
        return self.db.get(Organization, organization_id)

    def get_organization_application(self, organization_application_id):
        """
        Return the organization application object that represents the given
        organization_application_id, or None if there is no application for that ID.
        """
        return self.db.get(OrganizationApplication, organization_application_id)

    def get_organization_by_name(self, name):
        """
        Return the organization object corresponding with the given organization name,
        or None if there is no organization with that name.
        """
        organization_id = self.find_organizationid(name)
        return (
            None if organization_id is None else self.get_organization(organization_id)
        )

    def get_organization_applications_by_name(
        self, name, submitted_by=None, undecided=False
    ):
        """
        Return the organization object corresponding with the given organization name,
        or None if there is no organization with that name.
        """
        normalized_name = func.normalize_pep426_name(name)
        query = self.db.query(OrganizationApplication).filter(
            OrganizationApplication.normalized_name == normalized_name
        )
        if submitted_by is not None:
            query = query.filter(OrganizationApplication.submitted_by == submitted_by)
        if undecided is True:
            query = query.filter(
                OrganizationApplication.status
                == (OrganizationApplicationStatus.Submitted)
            )
        return query.order_by(OrganizationApplication.normalized_name).all()

    def find_organizationid(self, name):
        """
        Find the unique organization identifier for the given normalized name or None
        if there is no organization with the given name.
        """
        normalized_name = func.normalize_pep426_name(name)
        try:
            (organization_id,) = (
                self.db.query(OrganizationNameCatalog.organization_id)
                .filter(OrganizationNameCatalog.normalized_name == normalized_name)
                .one()
            )
        except NoResultFound:
            return None

        return organization_id

    def get_organizations(self):
        """
        Return a list of all organization objects, or None if there are none.
        """
        return self.db.scalars(select(Organization).order_by(Organization.name)).all()

    def get_organizations_by_user(self, user_id):
        """
        Return a list of all organization objects associated with a given user id.
        """
        return (
            self.db.query(Organization)
            .join(OrganizationRole, OrganizationRole.organization_id == Organization.id)
            .filter(OrganizationRole.user_id == user_id)
            .order_by(Organization.name)
            .all()
        )

    def add_organization_application(
        self,
        name,
        display_name,
        orgtype,
        link_url,
        description,
        usage,
        membership_size,
        submitted_by,
    ):
        """
        Accepts organization application details, creates an OrganizationApplication
        with those attributes.
        """
        organization_application = OrganizationApplication(
            name=name,
            display_name=display_name,
            orgtype=orgtype,
            link_url=link_url,
            description=description,
            usage=usage,
            membership_size=membership_size,
            submitted_by=submitted_by,
        )
        self.db.add(organization_application)

        return organization_application

    def approve_organization_application(
        self, organization_application_id, request, claim_orphaned_name=False
    ):
        """
        Performs operations necessary to approve an OrganizationApplication
        """
        organization_application = self.get_organization_application(
            organization_application_id
        )

        organization = Organization(
            name=organization_application.name,
            display_name=organization_application.display_name,
            orgtype=organization_application.orgtype,
            link_url=organization_application.link_url,
            description=organization_application.description,
            is_active=True,
        )
        self.db.add(organization)
        organization.record_event(
            tag=EventTag.Organization.OrganizationCreate,
            request=request,
            additional={
                "created_by_user_id": str(organization_application.submitted_by.id),
                "redact_ip": True,
            },
        )
        self.db.flush()  # ast-grep-ignore: db-flush -- generate organization.id

        organization_application.status = OrganizationApplicationStatus.Approved
        organization_application.organization = organization

        self.add_catalog_entry(organization.id, claim_orphaned_name=claim_orphaned_name)
        organization.record_event(
            tag=EventTag.Organization.CatalogEntryAdd,
            request=request,
            additional={
                "submitted_by_user_id": str(organization_application.submitted_by.id),
                "redact_ip": True,
            },
        )

        self.add_organization_role(
            organization.id,
            organization_application.submitted_by.id,
            OrganizationRoleType.Owner,
        )
        organization.record_event(
            tag=EventTag.Organization.OrganizationRoleAdd,
            request=request,
            additional={
                "submitted_by_user_id": str(organization_application.submitted_by.id),
                "role_name": "Owner",
                "target_user_id": str(organization_application.submitted_by.id),
                "redact_ip": True,
            },
        )
        organization_application.submitted_by.record_event(
            tag=EventTag.Account.OrganizationRoleAdd,
            request=request,
            additional={
                "submitted_by_user_id": str(organization_application.submitted_by.id),
                "organization_name": organization.name,
                "role_name": "Owner",
                "redact_ip": True,
            },
        )
        organization.record_event(
            tag=EventTag.Organization.OrganizationApprove,
            request=request,
            additional={"approved_by_user_id": str(request.user.id)},
        )

        message = request.params.get("message", "")
        applicant = organization_application.submitted_by
        send_new_organization_approved_email(
            request,
            (applicant, reachable_email(applicant)),
            organization_name=organization.name,
            organization_type=organization.orgtype,
            message=message,
        )

        for competing_application in self.get_organization_applications_by_name(
            organization_application.name
        ):
            if competing_application.status not in DECLINED_ON_APPROVAL_STATUSES:
                continue
            if competing_application.submitted_by_id == (
                organization_application.submitted_by_id
            ):
                # The applicant already got the approval email; don't also send
                # them a decline for their own duplicate application.
                competing_application.status = OrganizationApplicationStatus.Declined
            else:
                # The reviewer's message was written for the approved applicant;
                # competitors get the bare decline.
                self.decline_organization_application(competing_application.id, request)

        return organization

    def defer_organization_application(self, organization_application_id, request):
        """
        Performs operations necessary to defer an OrganizationApplication
        """
        organization_application = self.get_organization_application(
            organization_application_id
        )
        organization_application.status = OrganizationApplicationStatus.Deferred

        # The note is optional; the recorder rejects an empty one.
        if request.params.get("message", ""):
            self.add_organization_application_note(organization_application_id, request)

        return organization_application

    def request_more_information(self, organization_application_id, request):
        """
        Performs operations necessary to request more information of an
        OrganizationApplication
        """
        organization_application = self.get_organization_application(
            organization_application_id
        )

        if message := request.params.get("message", ""):
            organization_application.status = (
                OrganizationApplicationStatus.MoreInformationNeeded
            )
            organization_application.record_observation(
                request=request,
                actor=request.user,
                summary="Organization request needs more information",
                kind=ObservationKind.InformationRequest,
                payload={"message": message},
            )
            applicant = organization_application.submitted_by
            send_new_organization_moreinformationneeded_email(
                request,
                (applicant, reachable_email(applicant)),
                organization_name=organization_application.name,
                organization_application_id=organization_application.id,
                message=message,
            )
            return organization_application
        raise ValueError

    def add_organization_application_note(self, organization_application_id, request):
        """
        Records an internal admin note on an OrganizationApplication
        """
        organization_application = self.get_organization_application(
            organization_application_id
        )

        if message := request.params.get("message", ""):
            organization_application.record_observation(
                request=request,
                actor=request.user,
                summary="Admin note added",
                kind=ObservationKind.AdminNote,
                payload={"message": message},
            )
            return organization_application
        raise ValueError

    def decline_organization_application(
        self, organization_application_id, request, message=""
    ):
        """
        Performs operations necessary to decline an OrganizationApplication
        """
        organization_application = self.get_organization_application(
            organization_application_id
        )
        organization_application.status = OrganizationApplicationStatus.Declined

        send_new_organization_declined_email(
            request,
            (
                organization_application.submitted_by,
                reachable_email(organization_application.submitted_by),
            ),
            organization_name=organization_application.name,
            message=message,
        )

        return organization_application

    def add_catalog_entry(self, organization_id, claim_orphaned_name=False):
        """
        Adds the organization name to the organization name catalog
        """
        organization = self.get_organization(organization_id)
        catalog_entry = OrganizationNameCatalog(
            normalized_name=organization.normalized_name,
            organization_id=organization.id,
        )

        try:
            # Check if this organization name has already been used
            catalog_entry = (
                self.db.query(OrganizationNameCatalog)
                .filter(
                    OrganizationNameCatalog.normalized_name
                    == organization.normalized_name,
                )
                .one()
            )
            if catalog_entry.organization_id is None and claim_orphaned_name:
                # Name held by a deleted organization: hand it to this one.
                catalog_entry.organization_id = organization.id
            elif catalog_entry.organization_id != organization.id:
                raise ValueError(
                    f'Organization name "{organization.normalized_name}" has been used'
                )
        except NoResultFound:
            self.db.add(catalog_entry)

        return catalog_entry

    def get_organization_role(self, organization_role_id):
        """
        Return the org role object that represents the given org role id,
        or None if there is no organization role for that ID.
        """
        return self.db.get(OrganizationRole, organization_role_id)

    def get_organization_role_by_user(self, organization_id, user_id):
        """
        Gets an organization role for a specified org and user
        """
        try:
            organization_role = (
                self.db.query(OrganizationRole)
                .filter(
                    OrganizationRole.organization_id == organization_id,
                    OrganizationRole.user_id == user_id,
                )
                .one()
            )
        except NoResultFound:
            return None

        return organization_role

    def get_organization_roles(self, organization_id):
        """
        Gets a list of organization roles for a specified org
        """
        return (
            self.db.query(OrganizationRole)
            .join(User)
            .filter(OrganizationRole.organization_id == organization_id)
            .all()
        )

    def add_organization_role(self, organization_id, user_id, role_name):
        """
        Adds an organization role for the specified org and user
        """
        role = OrganizationRole(
            organization_id=organization_id,
            user_id=user_id,
            role_name=role_name,
        )

        self.db.add(role)

        return role

    def _delete_pending_oidc_publishers(self, role, request):
        for pending_publisher in list(role.user.pending_oidc_publishers):
            if pending_publisher.organization_id == role.organization_id:
                additional = {
                    "project": pending_publisher.project_name,
                    "publisher": pending_publisher.publisher_name,
                    "id": str(pending_publisher.id),
                    "specifier": str(pending_publisher),
                    "url": pending_publisher.publisher_url(),
                    "submitted_by": request.user.username,
                }
                role.organization.record_event(
                    tag=EventTag.Organization.PendingOIDCPublisherRemoved,
                    request=request,
                    additional=additional.copy(),
                )
                role.user.record_event(
                    tag=EventTag.Account.PendingOIDCPublisherRemoved,
                    request=request,
                    additional=additional.copy(),
                )
                self.db.delete(pending_publisher)

    def update_organization_role(self, organization_role_id, role_name, request):
        """
        Update an organization role for a specified organization role id
        """
        role = self.get_organization_role(organization_role_id)
        role.role_name = OrganizationRoleType(role_name)

        if role.role_name != OrganizationRoleType.Owner:
            self._delete_pending_oidc_publishers(role, request)

        return role

    def delete_organization_role(self, organization_role_id, request):
        """
        Delete an organization role for a specified organization role id
        """
        role = self.get_organization_role(organization_role_id)

        for team_role in self.get_organization_team_roles_by_user(
            role.organization.id, role.user_id
        ):
            self.db.delete(team_role)

        self._delete_pending_oidc_publishers(role, request)

        self.db.delete(role)

    def get_organization_invite(self, organization_invite_id):
        """
        Return the org invite object that represents the given org invite id,
        or None if there is no organization invite for that ID.
        """
        return self.db.get(OrganizationInvitation, organization_invite_id)

    def get_organization_invite_by_user(self, organization_id, user_id):
        """
        Gets an organization invite for a specified org and user
        """
        try:
            organization_invite = (
                self.db.query(OrganizationInvitation)
                .filter(
                    OrganizationInvitation.organization_id == organization_id,
                    OrganizationInvitation.user_id == user_id,
                )
                .one()
            )
        except NoResultFound:
            return None

        return organization_invite

    def get_organization_invites(self, organization_id):
        """
        Gets a list of organization invites for a specified org
        """
        return (
            self.db.query(OrganizationInvitation)
            .join(User)
            .filter(OrganizationInvitation.organization_id == organization_id)
            .all()
        )

    def get_organization_invites_by_user(self, user_id):
        """
        Gets a list of organization invites for a specified user
        """
        return (
            self.db.query(OrganizationInvitation)
            .filter(
                OrganizationInvitation.invite_status
                == OrganizationInvitationStatus.Pending,
                OrganizationInvitation.user_id == user_id,
            )
            .all()
        )

    def add_organization_invite(self, organization_id, user_id, invite_token):
        """
        Adds an organization invitation for the specified user and org
        """
        # organization = self.get_organization(organization_id)
        organization_invite = OrganizationInvitation(
            organization_id=organization_id,
            user_id=user_id,
            token=invite_token,
            invite_status=OrganizationInvitationStatus.Pending,
        )

        self.db.add(organization_invite)

        return organization_invite

    def delete_organization_invite(self, organization_invite_id):
        """
        Delete an organization invite for the specified org invite id
        """
        organization_invite = self.get_organization_invite(organization_invite_id)

        self.db.delete(organization_invite)

    def delete_organization(self, organization_id):
        """
        Delete an organization for the specified organization id
        """
        organization = self.get_organization(organization_id)

        # Delete invitations
        self.db.query(OrganizationInvitation).filter_by(
            organization=organization
        ).delete()
        # Null out organization id for all name catalog entries
        self.db.query(OrganizationNameCatalog).filter(
            OrganizationNameCatalog.organization_id == organization_id
        ).update({OrganizationNameCatalog.organization_id: None})
        # Delete projects
        self.db.query(OrganizationProject).filter_by(organization=organization).delete()
        # Delete roles
        self.db.query(OrganizationRole).filter_by(organization=organization).delete()
        # Delete billing data if it exists
        if organization.subscriptions:
            for subscription in organization.subscriptions:
                # Delete subscription items
                self.db.query(StripeSubscriptionItem).filter_by(
                    subscription=subscription
                ).delete()
                # Delete link to organization
                self.db.query(OrganizationStripeSubscription).filter_by(
                    subscription=subscription
                ).delete()
                # Delete customer link to organization
                self.db.query(OrganizationStripeCustomer).filter_by(
                    organization=organization
                ).delete()
                # Delete subscription object
                self.db.query(StripeSubscription).filter(
                    StripeSubscription.id == subscription.id
                ).delete()
        # Release namespaces owned by the organization
        for grant in organization.namespace_grants:
            if grant.is_owner:
                self.db.delete(grant.namespace)
        # Delete teams (and related data)
        self.delete_teams_by_organization(organization_id)
        # Delete organization
        self.db.delete(organization)

    def rename_organization(self, organization_id, name):
        """
        Performs operations necessary to rename an Organization
        """
        organization = self.get_organization(organization_id)
        organization.name = name

        try:
            self.db.flush()  # ast-grep-ignore: db-flush -- organization.normalized_name
            self.add_catalog_entry(organization_id)
        except UniqueViolation:
            raise ValueError(f'Organization name "{name}" has been used')

        return organization

    def update_organization(self, organization_id, **changes):
        """
        Accepts a organization object and attempts to update an organization with those
        attributes
        """
        organization = self.get_organization(organization_id)
        for attr, value in changes.items():
            if attr == NAME_FIELD:
                # Call rename function to ensure name catalag entry is added
                self.rename_organization(organization_id, value)
            setattr(organization, attr, value)

        return organization

    def get_organization_project(self, organization_id, project_id):
        """
        Return the organization project object that represents the given
        organization project id or None
        """
        return (
            self.db.query(OrganizationProject)
            .filter(
                OrganizationProject.organization_id == organization_id,
                OrganizationProject.project_id == project_id,
            )
            .first()
        )

    def set_project_create_ratelimit(
        self,
        organization_id: UUID,
        request: Request,
        count: int | None,
        period: RateLimitPeriod | None,
    ) -> str | None:
        organization = self.get_organization(organization_id)
        previous = organization.project_create_ratelimit_string
        organization.project_create_ratelimit_count = count
        organization.project_create_ratelimit_period = (
            period if count is not None else None
        )

        organization.record_event(
            tag=EventTag.Organization.OrganizationProjectCreateRateLimitChange,
            request=request,
            additional={
                "old_project_create_ratelimit_string": previous,
                "new_project_create_ratelimit_string": (
                    organization.project_create_ratelimit_string
                ),
                "actor": request.user.username,
            },
        )
        return organization.project_create_ratelimit_string

    def add_organization_project(self, organization_id, project_id):
        """
        Adds an association between the specified organization and project
        """
        organization_project = OrganizationProject(
            organization_id=organization_id,
            project_id=project_id,
        )

        self.db.add(organization_project)
        self.db.flush()  # ast-grep-ignore: db-flush -- generate server ids

        # Mark Organization as dirty, so purges will happen
        orm.attributes.flag_dirty(organization_project.organization)

        return organization_project

    def delete_organization_project(self, organization_id, project_id):
        """
        Delete association between specified organization and project,
        including team project roles and OIDC publisher associations
        that were scoped to the departing organization.

        """
        organization_project = self.get_organization_project(
            organization_id, project_id
        )

        # Delete team project roles for teams belonging to the departing org.
        self.db.execute(
            delete(TeamProjectRole).where(
                TeamProjectRole.project_id == project_id,
                TeamProjectRole.team_id.in_(
                    select(Team.id).where(Team.organization_id == organization_id)
                ),
            )
        )

        # Delete OIDC publisher associations for this project.
        # TODO: Import here to avoid circular import:
        #  organizations.services -> oidc.models._core -> packaging.models
        #    -> organizations.models -> organizations.services
        #  Figure out circular imports and move to top of module,
        #  or better, cascade https://github.com/pypi/warehouse/issues/19748
        from warehouse.oidc.models._core import OIDCPublisherProjectAssociation  # noqa: PLC0415

        self.db.execute(
            delete(OIDCPublisherProjectAssociation).where(
                OIDCPublisherProjectAssociation.project_id == project_id,
            )
        )

        self.db.delete(organization_project)

    def get_namespace(self, namespace_id):
        """
        Return the namespace for the given id, or None.
        """
        return self.db.get(Namespace, namespace_id)

    def get_namespace_by_name(self, name):
        """
        Return the namespace whose normalized name matches ``name``, or None.
        """
        return self.db.scalars(
            select(Namespace).where(
                Namespace.normalized_name == canonicalize_name(name)
            )
        ).one_or_none()

    def find_covering_namespace(self, normalized_name):
        """
        Return the namespace covering ``normalized_name`` at a hyphen-component
        boundary, or None. Namespaces never overlap, so there is at most one.
        """
        return self.db.scalars(
            select(Namespace).where(
                namespace_covers(Namespace.normalized_name, normalized_name)
            )
        ).first()

    def add_namespace(self, name, *, is_open=False):
        """
        Reserve a new namespace. Raises ``NamespaceConflictError`` if it overlaps
        any existing namespace, since PEP 752 forbids nested namespaces.
        """
        # Serialize reservations so that two concurrent overlapping ones, such
        # as ``foo`` and ``foo-bar``, cannot both pass the overlap check.
        self.db.execute(select(func.pg_advisory_xact_lock(literal(752))))
        normalized_name = canonicalize_name(name)
        conflict = self.db.scalars(
            select(Namespace).where(
                or_(
                    covered_by_namespace(Namespace.normalized_name, normalized_name),
                    namespace_covers(Namespace.normalized_name, normalized_name),
                )
            )
        ).first()
        if conflict is not None:
            raise NamespaceConflictError(
                f"Namespace {name!r} overlaps existing namespace "
                f"{conflict.normalized_name!r}"
            )

        namespace = Namespace(name=name, is_open=is_open)
        self.db.add(namespace)
        self.db.flush()  # ast-grep-ignore: db-flush -- namespace.normalized_name
        return namespace

    def delete_namespace(self, namespace_id):
        """
        Delete a namespace along with all of its grants.
        """
        self.db.delete(self.get_namespace(namespace_id))

    def get_namespace_grant(self, grant_id):
        """
        Return the namespace grant for the given id, or None.
        """
        return self.db.get(NamespaceGrant, grant_id)

    def add_namespace_grant(self, namespace_id, organization_id, *, is_owner=False):
        """
        Grant an organization a claim on a namespace.
        """
        grant = NamespaceGrant(
            namespace_id=namespace_id,
            organization_id=organization_id,
            is_owner=is_owner,
        )
        self.db.add(grant)
        return grant

    def delete_namespace_grant(self, grant_id):
        """
        Delete a namespace grant. Raises ``NamespaceConflictError`` for the last
        owner grant, as that would leave the namespace without an owner.
        """
        grant = self.get_namespace_grant(grant_id)
        if grant.is_owner:
            other_owners = self.db.scalar(
                select(func.count())
                .select_from(NamespaceGrant)
                .where(
                    NamespaceGrant.namespace_id == grant.namespace_id,
                    NamespaceGrant.is_owner.is_(True),
                    NamespaceGrant.id != grant.id,
                )
            )
            if not other_owners:
                raise NamespaceConflictError(
                    "Cannot delete the last owner grant of a namespace"
                )

        self.db.delete(grant)

    def get_organization_namespace_grants(self, organization_id):
        """
        Return all namespace grants held by the given organization.
        """
        return self.db.scalars(
            select(NamespaceGrant).where(
                NamespaceGrant.organization_id == organization_id
            )
        ).all()

    def record_tos_engagement(
        self,
        organization_id,
        revision: str,
        engagement: TermsOfServiceEngagement,
    ) -> None:
        """
        Add a record of end user being flashed about, notified of, viewing, or agreeing
        to a terms of service change on behalf of an organization.
        """
        if not isinstance(engagement, TermsOfServiceEngagement):
            raise ValueError(f"{engagement} is not a TermsOfServiceEngagement")
        self.db.add(
            OrganizationTermsOfServiceEngagement(
                organization_id=organization_id,
                revision=revision,
                created=dt.datetime.now(dt.UTC),
                engagement=engagement,
            )
        )

    def get_organization_subscription(self, organization_id, subscription_id):
        """
        Return the organization subscription object that represents the given
        organization subscription id or None
        """
        return (
            self.db.query(OrganizationStripeSubscription)
            .filter(
                OrganizationStripeSubscription.organization_id == organization_id,
                OrganizationStripeSubscription.subscription_id == subscription_id,
            )
            .first()
        )

    def add_organization_subscription(self, organization_id, subscription_id):
        """
        Adds an association between the specified organization and subscription
        """
        organization_subscription = OrganizationStripeSubscription(
            organization_id=organization_id,
            subscription_id=subscription_id,
        )

        self.db.add(organization_subscription)

        return organization_subscription

    def delete_organization_subscription(self, organization_id, subscription_id):
        """
        Delete association between specified organization and subscription
        """
        organization_subscription = self.get_organization_subscription(
            organization_id, subscription_id
        )

        self.db.delete(organization_subscription)

    def get_organization_stripe_customer(self, organization_id):
        """
        Return the organization stripe customer object that is
        associated to the given organization id or None
        """
        return (
            self.db.query(OrganizationStripeCustomer)
            .filter(
                OrganizationStripeCustomer.organization_id == organization_id,
            )
            .first()
        )

    def add_organization_stripe_customer(self, organization_id, stripe_customer_id):
        """
        Adds an association between the specified organization and customer
        """
        organization_stripe_customer = OrganizationStripeCustomer(
            organization_id=organization_id,
            stripe_customer_id=stripe_customer_id,
        )

        self.db.add(organization_stripe_customer)

        return organization_stripe_customer

    def get_teams_by_organization(self, organization_id):
        """
        Return a list of all team objects for the specified organization,
        or None if there are none.
        """
        return (
            self.db.execute(select(Team).where(Team.organization_id == organization_id))
            .scalars()
            .all()
        )

    def get_team(self, team_id):
        """
        Return a team object for the specified identifier,
        """
        return self.db.get(Team, team_id)

    def find_teamid(self, organization_id, team_name):
        """
        Find the unique team identifier for the given organization and
        team name or None if there is no such team.
        """
        normalized_name = func.normalize_team_name(team_name)
        try:
            (team_id,) = (
                self.db.query(Team.id)
                .filter(
                    Team.organization_id == organization_id,
                    Team.normalized_name == normalized_name,
                )
                .one()
            )
        except NoResultFound:
            return None

        return team_id

    def get_teams_by_user(self, user_id):
        """
        Return a list of all team objects associated with a given user id.
        """
        return (
            self.db.query(Team)
            .join(TeamRole, TeamRole.team_id == Team.id)
            .filter(TeamRole.user_id == user_id)
            .order_by(Team.name)
            .all()
        )

    def get_organization_team_roles_by_user(self, organization_id, user_id):
        return (
            self.db.query(TeamRole)
            .join(Team, Team.id == TeamRole.team_id)
            .filter(
                TeamRole.user_id == user_id, Team.organization_id == organization_id
            )
            .all()
        )

    def add_team(self, organization_id, name):
        """
        Attempts to create a team with the specified name in an organization
        """
        team = Team(
            name=name,
            organization_id=organization_id,
        )
        self.db.add(team)
        self.db.flush()  # ast-grep-ignore: db-flush -- load team organization

        return team

    def rename_team(self, team_id, name):
        """
        Performs operations necessary to rename a Team
        """
        team = self.get_team(team_id)

        team.name = name

        return team

    def delete_team(self, team_id):
        """
        Delete team for the specified team id and all associated objects
        """
        team = self.get_team(team_id)
        # Delete team members
        self.db.execute(delete(TeamRole).filter_by(team=team))
        # Delete projects
        self.db.execute(delete(TeamProjectRole).filter_by(team=team))
        # Delete team
        self.db.execute(delete(Team).where(Team.id == team_id))

    def delete_teams_by_organization(self, organization_id):
        """
        Delete all teams for the specified organization id
        """
        teams = self.get_teams_by_organization(organization_id)
        for team in teams:
            self.delete_team(team.id)

    def get_team_role(self, team_role_id):
        """
        Return the team role object that represents the given team role id,
        """
        return self.db.get(TeamRole, team_role_id)

    def get_team_roles(self, team_id):
        """
        Gets a list of organization roles for a specified org
        """
        return (
            self.db.query(TeamRole).join(User).filter(TeamRole.team_id == team_id).all()
        )

    def add_team_role(self, team_id, user_id, role_name):
        """
        Add the team role object to a team for a specified team id and user id
        """
        member = TeamRole(
            team_id=team_id,
            user_id=user_id,
            role_name=role_name,
        )

        self.db.add(member)
        self.db.flush()  # ast-grep-ignore: db-flush -- load team role relationships

        return member

    def delete_team_role(self, team_role_id):
        """
        Remove the team role for a specified team id and user id
        """
        member = self.get_team_role(team_role_id)

        self.db.delete(member)

    def get_team_project_role(self, team_project_role_id):
        """
        Return the team project role object that
        represents the given team project role id,
        """
        return self.db.get(TeamProjectRole, team_project_role_id)

    def add_team_project_role(self, team_id, project_id, role_name):
        """
        Adds a team project role for the specified team and project
        """
        team_project_role = TeamProjectRole(
            team_id=team_id,
            project_id=project_id,
            role_name=role_name,
        )

        self.db.add(team_project_role)

        return team_project_role

    def delete_team_project_role(self, team_project_role_id):
        """
        Remove a team project role for a specified team project role id
        """
        team_project_role = self.get_team_project_role(team_project_role_id)

        self.db.delete(team_project_role)


def database_organization_factory(context, request):
    return DatabaseOrganizationService(request.db)
