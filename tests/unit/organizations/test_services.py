# SPDX-License-Identifier: Apache-2.0

import types
import uuid

import pytest

from zope.interface.verify import verifyClass

from warehouse.accounts.models import User
from warehouse.constants import RateLimitPeriod
from warehouse.events.tags import EventTag
from warehouse.observations.models import ObservationKind
from warehouse.oidc.models import PendingGitHubPublisher
from warehouse.organizations import services
from warehouse.organizations.interfaces import IOrganizationService
from warehouse.organizations.models import (
    Namespace,
    NamespaceGrant,
    Organization,
    OrganizationApplicationStatus,
    OrganizationDeactivationNotice,
    OrganizationDeactivationSchedule,
    OrganizationInvitation,
    OrganizationNameCatalog,
    OrganizationProject,
    OrganizationRole,
    OrganizationRoleType,
    OrganizationStripeCustomer,
    OrganizationStripeSubscription,
    OrganizationTermsOfServiceEngagement,
    OrganizationType,
    Team,
    TeamProjectRole,
    TeamRole,
    TermsOfServiceEngagement,
)
from warehouse.subscriptions.models import StripeSubscription

from ...common.db.accounts import EmailFactory
from ...common.db.oidc import PendingGitHubPublisherFactory
from ...common.db.organizations import (
    NamespaceFactory,
    NamespaceGrantFactory,
    OrganizationApplicationFactory,
    OrganizationDeactivationNoticeFactory,
    OrganizationDeactivationScheduleFactory,
    OrganizationFactory,
    OrganizationInvitationFactory,
    OrganizationProjectFactory,
    OrganizationRoleFactory,
    OrganizationStripeCustomerFactory,
    OrganizationStripeSubscriptionFactory,
    TeamFactory,
    TeamProjectRoleFactory,
    TeamRoleFactory,
    UserFactory,
)
from ...common.db.packaging import ProjectFactory
from ...common.db.subscriptions import StripeCustomerFactory, StripeSubscriptionFactory


def test_database_organizations_factory(mocker):
    request = types.SimpleNamespace(db=mocker.sentinel.db)
    service = services.database_organization_factory(None, request)
    assert service.db is mocker.sentinel.db


class TestDatabaseOrganizationService:
    def test_verify_service(self):
        assert verifyClass(IOrganizationService, services.DatabaseOrganizationService)

    def test_service_creation(self, mocker):
        service = services.DatabaseOrganizationService(mocker.sentinel.session)

        assert service.db is mocker.sentinel.session

    def test_get_organization(self, organization_service):
        organization = OrganizationFactory.create()
        assert organization_service.get_organization(organization.id) == organization

    def test_get_organization_application(self, organization_service):
        organization_application = OrganizationApplicationFactory.create()
        assert (
            organization_service.get_organization_application(
                organization_application.id
            )
            == organization_application
        )

    def test_get_organization_by_name(self, organization_service):
        organization = OrganizationFactory.create()
        assert (
            organization_service.get_organization_by_name(organization.name)
            == organization
        )

    def test_get_organization_applications_by_name(self, organization_service):
        app0 = OrganizationApplicationFactory.create(name="pypi")
        app1 = OrganizationApplicationFactory.create(name="PyPI")
        assert sorted(
            organization_service.get_organization_applications_by_name("pypi")
        ) == sorted(
            [
                app0,
                app1,
            ]
        )

    def test_get_organization_applications_by_name_and_submitter(
        self, organization_service
    ):
        app = OrganizationApplicationFactory.create()
        assert organization_service.get_organization_applications_by_name(
            app.name, submitted_by=app.submitted_by
        ) == [app]

    def test_approve_organization_application(
        self, db_request, organization_service, mocker
    ):
        send_approved = mocker.patch.object(
            services, "send_new_organization_approved_email"
        )
        send_declined = mocker.patch.object(
            services, "send_new_organization_declined_email"
        )

        admin = UserFactory(username="admin", is_superuser=True)
        db_request.user = admin
        db_request.params["message"] = "Approved, you were first"

        organization_application = OrganizationApplicationFactory.create()
        competing_organization_application = OrganizationApplicationFactory.create(
            name=organization_application.name.lower()
        )

        assert (
            organization_application.status == OrganizationApplicationStatus.Submitted
        )
        assert (
            competing_organization_application.status
            == OrganizationApplicationStatus.Submitted
        )

        assert sorted(
            organization_service.get_organization_applications_by_name(
                organization_application.name
            )
        ) == sorted([organization_application, competing_organization_application])
        assert sorted(
            organization_service.get_organization_applications_by_name(
                organization_application.name, undecided=True
            )
        ) == sorted([organization_application, competing_organization_application])

        assert (
            organization_service.get_organization_by_name(organization_application.name)
            is None
        )
        organization_service.approve_organization_application(
            organization_application.id, db_request
        )

        organization = organization_service.get_organization_by_name(
            organization_application.name
        )

        assert organization is not None
        assert organization.is_active is True

        assert (
            organization_service.get_organization_applications_by_name(
                organization_application.name, undecided=True
            )
            == []
        )

        create_event = (
            db_request.db.query(Organization.Event)
            .filter_by(
                tag=EventTag.Organization.OrganizationCreate, source_id=organization.id
            )
            .one()
        )
        assert create_event.additional["created_by_user_id"] == str(
            organization_application.submitted_by_id
        )
        assert create_event.additional["redact_ip"] is True

        assert organization_application.status == OrganizationApplicationStatus.Approved
        assert organization_application.organization == organization
        assert (
            competing_organization_application.status
            == OrganizationApplicationStatus.Declined
        )
        assert competing_organization_application.organization is None

        send_approved.assert_called_once_with(
            db_request,
            (organization_application.submitted_by, None),
            organization_name=organization.name,
            organization_type=organization.orgtype,
            message="Approved, you were first",
        )
        # The approval message must not leak into competitors' decline emails.
        send_declined.assert_called_once_with(
            db_request,
            (competing_organization_application.submitted_by, None),
            organization_name=competing_organization_application.name,
            message="",
        )

        catalog_entry = (
            db_request.db.query(OrganizationNameCatalog)
            .filter_by(normalized_name=organization_application.normalized_name)
            .one()
        )
        assert catalog_entry.organization_id == organization.id

        roles = organization.users
        assert len(roles) == 1
        assert organization.owners == [organization_application.submitted_by]

        org_role_add_event = (
            db_request.db.query(Organization.Event)
            .filter_by(
                tag=EventTag.Organization.OrganizationRoleAdd, source_id=organization.id
            )
            .one()
        )
        assert org_role_add_event.additional == {
            "submitted_by_user_id": str(organization_application.submitted_by.id),
            "organization_name": organization.name,
            "role_name": "Owner",
            "target_user_id": str(organization_application.submitted_by.id),
            "redact_ip": True,
        }

        account_role_add_event = (
            db_request.db.query(User.Event)
            .filter_by(
                tag=EventTag.Account.OrganizationRoleAdd,
                source_id=organization_application.submitted_by_id,
            )
            .one()
        )
        assert account_role_add_event.additional == {
            "submitted_by_user_id": str(organization_application.submitted_by.id),
            "organization_name": organization.name,
            "role_name": "Owner",
            "redact_ip": True,
        }

    @pytest.mark.parametrize(
        ("competing_status", "expected_status"),
        [
            (
                OrganizationApplicationStatus.Deferred,
                OrganizationApplicationStatus.Declined,
            ),
            (
                OrganizationApplicationStatus.MoreInformationNeeded,
                OrganizationApplicationStatus.MoreInformationNeeded,
            ),
        ],
    )
    def test_approve_organization_application_competing_status(
        self,
        db_request,
        organization_service,
        mocker,
        competing_status,
        expected_status,
    ):
        mocker.patch.object(services, "send_new_organization_approved_email")
        mocker.patch.object(services, "send_new_organization_declined_email")
        db_request.user = UserFactory(username="admin", is_superuser=True)
        organization_application = OrganizationApplicationFactory.create()
        competing_organization_application = OrganizationApplicationFactory.create(
            name=organization_application.name, status=competing_status
        )

        organization_service.approve_organization_application(
            organization_application.id, db_request
        )

        assert competing_organization_application.status == expected_status

    @pytest.mark.parametrize(
        "competing_status",
        [
            OrganizationApplicationStatus.Submitted,
            OrganizationApplicationStatus.Deferred,
        ],
    )
    def test_approve_organization_application_same_submitter_not_emailed(
        self, db_request, organization_service, mocker, competing_status
    ):
        send_approved = mocker.patch.object(
            services, "send_new_organization_approved_email"
        )
        send_declined = mocker.patch.object(
            services, "send_new_organization_declined_email"
        )
        db_request.user = UserFactory(username="admin", is_superuser=True)
        organization_application = OrganizationApplicationFactory.create()
        own_application = OrganizationApplicationFactory.create(
            name=organization_application.name,
            submitted_by=organization_application.submitted_by,
            status=competing_status,
        )

        organization_service.approve_organization_application(
            organization_application.id, db_request
        )

        assert own_application.status == OrganizationApplicationStatus.Declined
        send_approved.assert_called_once()
        send_declined.assert_not_called()

    def test_defer_organization_application(self, db_request, organization_service):
        admin = UserFactory(username="admin", is_superuser=True)
        db_request.user = admin

        organization_application = OrganizationApplicationFactory.create()
        organization_service.defer_organization_application(
            organization_application.id, db_request
        )

        assert organization_application.status == OrganizationApplicationStatus.Deferred

    def test_request_more_information_organization_application(
        self, db_request, organization_service, mocker
    ):
        send_email = mocker.patch.object(
            services, "send_new_organization_moreinformationneeded_email"
        )

        admin = UserFactory(username="admin", is_superuser=True)
        db_request.user = admin
        db_request.params["message"] = "some message"

        organization_application = OrganizationApplicationFactory.create()
        # An unverified primary falls back to the applicant's verified address.
        applicant = organization_application.submitted_by
        EmailFactory.create(user=applicant, verified=False)
        fallback = EmailFactory.create(user=applicant, verified=True, primary=False)
        organization_service.request_more_information(
            organization_application.id, db_request
        )

        assert len(organization_application.observations) == 1
        assert (
            organization_application.status
            == OrganizationApplicationStatus.MoreInformationNeeded
        )
        send_email.assert_called_once_with(
            db_request,
            (applicant, fallback),
            organization_name=organization_application.name,
            organization_application_id=organization_application.id,
            message="some message",
        )

    def test_request_more_information_organization_application_no_message(
        self, db_request, organization_service, mocker
    ):
        send_email = mocker.patch.object(
            services, "send_new_organization_moreinformationneeded_email"
        )

        admin = UserFactory(username="admin", is_superuser=True)
        db_request.user = admin

        organization_application = OrganizationApplicationFactory.create()
        with pytest.raises(ValueError):  # noqa: PT011
            organization_service.request_more_information(
                organization_application.id, db_request
            )

        assert len(organization_application.observations) == 0
        send_email.assert_not_called()
        assert (
            organization_application.status == OrganizationApplicationStatus.Submitted
        )

    def test_add_organization_application_note(self, db_request, organization_service):
        admin = UserFactory(username="admin", is_superuser=True)
        db_request.user = admin
        db_request.params["message"] = "some note"

        organization_application = OrganizationApplicationFactory.create()
        organization_service.add_organization_application_note(
            organization_application.id, db_request
        )

        assert len(organization_application.observations) == 1
        observation = organization_application.observations[0]
        assert observation.kind == ObservationKind.AdminNote.value[0]
        assert observation.payload == {"message": "some note"}
        assert (
            organization_application.status == OrganizationApplicationStatus.Submitted
        )

    def test_add_organization_application_note_no_message(
        self, db_request, organization_service
    ):
        admin = UserFactory(username="admin", is_superuser=True)
        db_request.user = admin

        organization_application = OrganizationApplicationFactory.create()
        with pytest.raises(ValueError):  # noqa: PT011
            organization_service.add_organization_application_note(
                organization_application.id, db_request
            )

        assert len(organization_application.observations) == 0

    def test_decline_organization_application(
        self, db_request, organization_service, mocker
    ):
        send_email = mocker.patch.object(
            services, "send_new_organization_declined_email"
        )

        admin = UserFactory(username="admin", is_superuser=True)
        db_request.user = admin

        organization_application = OrganizationApplicationFactory.create()
        organization_service.decline_organization_application(
            organization_application.id, db_request
        )

        assert organization_application.status == OrganizationApplicationStatus.Declined
        send_email.assert_called_once_with(
            db_request,
            (organization_application.submitted_by, None),
            organization_name=organization_application.name,
            message="",
        )

    def test_find_organizationid(self, organization_service):
        organization = OrganizationFactory.create()
        assert (
            organization_service.find_organizationid(organization.name)
            == organization.id
        )

    def test_find_organizationid_nonexistent_org(self, organization_service):
        assert organization_service.find_organizationid("a_spoon_in_the_matrix") is None

    def test_get_organizations(self, organization_service):
        organization = OrganizationFactory.create(name="org")
        another_organization = OrganizationFactory.create(name="another_org")
        orgs = organization_service.get_organizations()

        assert organization in orgs
        assert another_organization in orgs

    def test_get_organizations_by_user(self, organization_service, user_service):
        user_organization = OrganizationFactory.create()
        user = UserFactory.create()
        organization_service.add_organization_role(
            user_organization.id,
            user.id,
            OrganizationRoleType.Owner.value,
        )

        another_user_organization = OrganizationFactory.create()
        another_user = UserFactory.create()
        organization_service.add_organization_role(
            another_user_organization.id,
            another_user.id,
            OrganizationRoleType.Owner.value,
        )

        user_orgs = organization_service.get_organizations_by_user(user.id)
        another_user_orgs = organization_service.get_organizations_by_user(
            another_user.id
        )

        assert user_organization in user_orgs
        assert user_organization not in another_user_orgs
        assert another_user_organization in another_user_orgs
        assert another_user_organization not in user_orgs

    def test_get_organization_role(self, organization_service, user_service):
        organization_role = OrganizationRoleFactory.create()

        assert (
            organization_service.get_organization_role(organization_role.id)
            == organization_role
        )

    def test_get_organization_role_by_user(self, organization_service, user_service):
        organization_role = OrganizationRoleFactory.create()

        assert (
            organization_service.get_organization_role_by_user(
                organization_role.organization_id,
                organization_role.user_id,
            )
            == organization_role
        )

    def test_get_organization_role_by_user_nonexistent_role(self, organization_service):
        user = UserFactory.create()
        organization = OrganizationFactory.create()

        assert (
            organization_service.get_organization_role_by_user(organization.id, user.id)
            is None
        )

    def test_get_organization_roles(self, organization_service, user_service):
        organization = OrganizationFactory.create()
        user = UserFactory.create()
        another_user = UserFactory.create()

        added_owner = organization_service.add_organization_role(
            organization.id,
            user.id,
            OrganizationRoleType.Owner.value,
        )
        added_member = organization_service.add_organization_role(
            organization.id,
            another_user.id,
            OrganizationRoleType.Member.value,
        )

        org_roles = organization_service.get_organization_roles(organization.id)

        assert added_owner in org_roles
        assert added_member in org_roles

    def test_add_organization_role(self, organization_service, user_service):
        user = UserFactory.create()
        organization = OrganizationFactory.create()

        added_role = organization_service.add_organization_role(
            organization.id,
            user.id,
            OrganizationRoleType.Owner.value,
        )
        assert added_role.role_name == OrganizationRoleType.Owner.value
        assert added_role.user_id == user.id
        assert added_role.organization_id == organization.id

    @pytest.mark.parametrize(
        ("initial_role", "new_role"),
        [
            (OrganizationRoleType.Owner, OrganizationRoleType.Manager),
            (OrganizationRoleType.Member, OrganizationRoleType.Owner),
        ],
    )
    def test_update_organization_role(
        self, db_request, organization_service, initial_role, new_role
    ):
        db_request.user = UserFactory.create()
        user = UserFactory.create()
        organization = OrganizationFactory.create()
        organization_role = OrganizationRoleFactory.create(
            organization=organization,
            user=user,
            role_name=initial_role,
        )
        org_publisher = PendingGitHubPublisherFactory.create(
            organization_id=organization.id,
            added_by=user,
        )
        personal_publisher = PendingGitHubPublisherFactory.create(
            organization_id=None,
            added_by=user,
        )

        updated_role = organization_service.update_organization_role(
            organization_role.id, new_role, db_request
        )

        assert updated_role.role_name == new_role
        if new_role == OrganizationRoleType.Owner:
            assert set(organization_service.db.query(PendingGitHubPublisher).all()) == {
                org_publisher,
                personal_publisher,
            }
            assert organization.events.all() == []
            assert user.events.all() == []
        else:
            assert organization_service.db.query(PendingGitHubPublisher).all() == [
                personal_publisher
            ]
            org_event = organization.events.one()
            assert org_event.tag == EventTag.Organization.PendingOIDCPublisherRemoved
            assert org_event.additional == {
                "organization_name": organization.name,
                "project": org_publisher.project_name,
                "publisher": org_publisher.publisher_name,
                "id": str(org_publisher.id),
                "specifier": str(org_publisher),
                "url": org_publisher.publisher_url(),
                "submitted_by": db_request.user.username,
            }
            user_event = user.events.one()
            assert user_event.tag == EventTag.Account.PendingOIDCPublisherRemoved
            assert user_event.additional == {
                "project": org_publisher.project_name,
                "publisher": org_publisher.publisher_name,
                "id": str(org_publisher.id),
                "specifier": str(org_publisher),
                "url": org_publisher.publisher_url(),
                "submitted_by": db_request.user.username,
            }

    def test_delete_organization_role(
        self, db_request, organization_service, user_service
    ):
        organization_role = OrganizationRoleFactory.create()

        organization_service.delete_organization_role(organization_role.id, db_request)

        assert (
            organization_service.get_organization_role_by_user(
                organization_role.organization_id,
                organization_role.user_id,
            )
            is None
        )

    def test_delete_organization_role_deletes_team_roles(
        self, db_request, organization_service, user_service
    ):
        user = UserFactory.create()
        organization = OrganizationFactory.create()
        organization_role = OrganizationRoleFactory.create(
            organization=organization, user=user
        )
        team = TeamFactory.create(organization=organization)
        TeamRoleFactory.create(team=team, user=user)

        organization_service.delete_organization_role(organization_role.id, db_request)

        assert (
            organization_service.get_organization_role_by_user(
                organization_role.organization_id,
                user.id,
            )
            is None
        )

        assert (
            organization_service.get_organization_team_roles_by_user(
                organization.id,
                user.id,
            )
            == []
        )

    def test_delete_organization_role_deletes_pending_oidc_publishers(
        self, db_request, organization_service
    ):
        db_request.user = UserFactory.create()
        user = UserFactory.create()
        organization = OrganizationFactory.create()
        organization_role = OrganizationRoleFactory.create(
            organization=organization,
            user=user,
            role_name=OrganizationRoleType.Owner,
        )
        org_publisher = PendingGitHubPublisherFactory.create(
            organization_id=organization.id,
            added_by=user,
        )
        personal_publisher = PendingGitHubPublisherFactory.create(
            organization_id=None,
            added_by=user,
        )

        organization_service.delete_organization_role(organization_role.id, db_request)

        assert organization_service.db.query(PendingGitHubPublisher).all() == [
            personal_publisher
        ]
        org_event = organization.events.one()
        assert org_event.tag == EventTag.Organization.PendingOIDCPublisherRemoved
        assert org_event.additional == {
            "organization_name": organization.name,
            "project": org_publisher.project_name,
            "publisher": org_publisher.publisher_name,
            "id": str(org_publisher.id),
            "specifier": str(org_publisher),
            "url": org_publisher.publisher_url(),
            "submitted_by": db_request.user.username,
        }
        user_event = user.events.one()
        assert user_event.tag == EventTag.Account.PendingOIDCPublisherRemoved
        assert user_event.additional == {
            "project": org_publisher.project_name,
            "publisher": org_publisher.publisher_name,
            "id": str(org_publisher.id),
            "specifier": str(org_publisher),
            "url": org_publisher.publisher_url(),
            "submitted_by": db_request.user.username,
        }

    def test_get_organization_invite(self, organization_service):
        organization_invite = OrganizationInvitationFactory.create()

        assert (
            organization_service.get_organization_invite(organization_invite.id)
            is not None
        )

    def test_get_organization_invite_by_user(self, organization_service):
        organization_invite = OrganizationInvitationFactory.create()

        assert (
            organization_service.get_organization_invite_by_user(
                organization_invite.organization_id, organization_invite.user_id
            )
            is not None
        )

    def test_get_organization_invite_by_user_nonexistent_invite(
        self, organization_service
    ):
        user = UserFactory.create()
        organization = OrganizationFactory.create()

        assert (
            organization_service.get_organization_invite_by_user(
                organization.id, user.id
            )
            is None
        )

    def test_get_organization_invites(self, organization_service, user_service):
        user = UserFactory.create()
        organization = OrganizationFactory.create()
        another_organization = OrganizationFactory.create()

        invite = organization_service.add_organization_invite(
            organization.id,
            user.id,
            "some_token",
        )
        another_invite = organization_service.add_organization_invite(
            another_organization.id,
            user.id,
            "some_token",
        )

        invites = organization_service.get_organization_invites_by_user(user.id)

        assert invite in invites
        assert another_invite in invites

    def test_add_organization_invite(self, organization_service, user_service):
        user = UserFactory.create()
        organization = OrganizationFactory.create()

        added_invite = organization_service.add_organization_invite(
            organization.id,
            user.id,
            "some_token",
        )

        assert added_invite.user_id == user.id
        assert added_invite.organization_id == organization.id
        assert added_invite.token == "some_token"

    def test_delete_organization_invite(self, organization_service):
        organization_invite = OrganizationInvitationFactory.create()

        organization_service.delete_organization_invite(organization_invite.id)
        organization_service.db.flush()

        assert (
            organization_service.get_organization_invite(organization_invite.id) is None
        )

    def test_delete_organization(self, organization_service, db_request):
        organization = OrganizationFactory.create()
        stripe_customer = StripeCustomerFactory.create()
        OrganizationStripeCustomerFactory.create(
            organization=organization, customer=stripe_customer
        )
        subscription = StripeSubscriptionFactory.create(customer=stripe_customer)
        OrganizationStripeSubscriptionFactory.create(
            organization=organization, subscription=subscription
        )
        TeamFactory.create(organization=organization)

        organization_service.delete_organization(organization.id)

        assert not (
            db_request.db.query(OrganizationInvitation)
            .filter_by(organization=organization)
            .count()
        )
        assert not (
            db_request.db.query(OrganizationNameCatalog)
            .filter(OrganizationNameCatalog.organization_id == organization.id)
            .count()
        )
        assert not (
            db_request.db.query(OrganizationProject)
            .filter_by(organization=organization)
            .count()
        )
        assert not (
            db_request.db.query(OrganizationRole)
            .filter_by(organization=organization)
            .count()
        )
        assert not (
            db_request.db.query(OrganizationStripeSubscription)
            .filter_by(organization=organization, subscription=subscription)
            .count()
        )
        assert not (
            db_request.db.query(OrganizationStripeCustomer)
            .filter_by(organization=organization, customer=stripe_customer)
            .count()
        )
        assert not (
            db_request.db.query(StripeSubscription)
            .filter(StripeSubscription.id == subscription.id)
            .count()
        )
        assert not (
            db_request.db.query(Team).filter_by(organization=organization).count()
        )
        assert organization_service.get_organization(organization.id) is None

    def test_delete_organization_without_subscription(
        self, organization_service, db_request
    ):
        organization = OrganizationFactory.create()
        TeamFactory.create(organization=organization)

        organization_service.delete_organization(organization.id)

        assert not (
            db_request.db.query(OrganizationInvitation)
            .filter_by(organization=organization)
            .count()
        )
        assert not (
            db_request.db.query(OrganizationNameCatalog)
            .filter(OrganizationNameCatalog.organization_id == organization.id)
            .count()
        )
        assert not (
            db_request.db.query(OrganizationProject)
            .filter_by(organization=organization)
            .count()
        )
        assert not (
            db_request.db.query(OrganizationRole)
            .filter_by(organization=organization)
            .count()
        )
        assert not (
            db_request.db.query(OrganizationStripeSubscription)
            .filter_by(organization=organization)
            .count()
        )
        assert not (
            db_request.db.query(Team).filter_by(organization=organization).count()
        )
        assert organization_service.get_organization(organization.id) is None

    def test_delete_organization_with_deactivation_schedule(
        self, organization_service, db_request
    ):
        schedule = OrganizationDeactivationScheduleFactory.create()
        organization = schedule.organization
        OrganizationDeactivationNoticeFactory.create(organization=organization)
        assert organization.deactivation_schedule is schedule

        organization_service.delete_organization(organization.id)
        db_request.db.flush()

        assert organization_service.get_organization(organization.id) is None
        assert not db_request.db.query(OrganizationDeactivationSchedule).count()
        assert not db_request.db.query(OrganizationDeactivationNotice).count()

    def test_rename_organization(self, organization_service, db_request):
        organization = OrganizationFactory.create()

        organization_service.rename_organization(organization.id, "some_new_name")
        assert organization.name == "some_new_name"

        db_organization = organization_service.get_organization(organization.id)
        assert db_organization.name == "some_new_name"

        organization_service.db.flush()
        assert (
            db_request.db.query(OrganizationNameCatalog)
            .filter(
                OrganizationNameCatalog.normalized_name == organization.normalized_name
            )
            .count()
        )

    def test_rename_organization_back(self, organization_service, db_request):
        organization = OrganizationFactory.create()
        original_name = organization.name

        organization_service.rename_organization(organization.id, "some_new_name")
        assert organization.name == "some_new_name"

        db_organization = organization_service.get_organization(organization.id)
        assert db_organization.name == "some_new_name"

        organization_service.db.flush()
        assert (
            db_request.db.query(OrganizationNameCatalog)
            .filter(
                OrganizationNameCatalog.normalized_name == organization.normalized_name
            )
            .count()
        ) == 1

        organization_service.rename_organization(organization.id, original_name)
        assert organization.name == original_name

        db_organization = organization_service.get_organization(organization.id)
        assert db_organization.name == original_name

        organization_service.db.flush()
        assert (
            db_request.db.query(OrganizationNameCatalog)
            .filter(
                OrganizationNameCatalog.normalized_name == organization.normalized_name
            )
            .count()
        ) == 1

    def test_rename_fails_if_organization_name_in_use(
        self, organization_service, db_request
    ):
        conflicting_org = OrganizationFactory.create()
        organization = OrganizationFactory.create()

        with pytest.raises(ValueError):  # noqa: PT011
            organization_service.rename_organization(
                organization.id, conflicting_org.name
            )

    def test_rename_fails_if_organization_name_previously_used(
        self, organization_service, db_request
    ):
        conflicting_org = OrganizationFactory.create()
        original_name = conflicting_org.name
        organization_service.rename_organization(conflicting_org.id, "some_new_name")
        organization = OrganizationFactory.create()

        with pytest.raises(ValueError):  # noqa: PT011
            organization_service.rename_organization(organization.id, original_name)

    def test_update_organization(self, organization_service, db_request):
        organization = OrganizationFactory.create()

        organization_service.update_organization(
            organization.id,
            name="some_new_name",
            display_name="Some New Name",
            orgtype=OrganizationType.Company.value,
        )
        assert organization.name == "some_new_name"
        assert organization.display_name == "Some New Name"
        assert organization.orgtype == OrganizationType.Company

        db_organization = organization_service.get_organization(organization.id)
        assert db_organization.name == "some_new_name"
        assert db_organization.display_name == "Some New Name"
        assert db_organization.orgtype == OrganizationType.Company

        organization_service.db.flush()
        assert (
            db_request.db.query(OrganizationNameCatalog)
            .filter(
                OrganizationNameCatalog.normalized_name
                == db_organization.normalized_name
            )
            .count()
        )

    def test_get_organization_project(self, organization_service):
        organization = OrganizationFactory.create()
        project = ProjectFactory.create()
        organization_project = OrganizationProjectFactory.create(
            organization=organization, project=project
        )

        assert (
            organization_service.get_organization_project(organization.id, project.id)
            == organization_project
        )

    def test_set_project_create_ratelimit(self, organization_service, db_request):
        organization = OrganizationFactory.create()
        db_request.user = UserFactory.create()

        limit = organization_service.set_project_create_ratelimit(
            organization.id, db_request, 25, RateLimitPeriod.Day
        )

        assert limit == "25 per day"
        assert organization.project_create_ratelimit_count == 25
        assert organization.project_create_ratelimit_period is RateLimitPeriod.Day
        event = organization.events.one()
        assert event.tag == "organization:project_create_ratelimit:change"
        assert event.additional == {
            "organization_name": organization.name,
            "old_project_create_ratelimit_string": None,
            "new_project_create_ratelimit_string": "25 per day",
            "actor": db_request.user.username,
        }

    def test_set_project_create_ratelimit_clears_override(
        self, organization_service, db_request
    ):
        """A None count clears the override and records what it replaced."""
        organization = OrganizationFactory.create(
            project_create_ratelimit_count=25,
            project_create_ratelimit_period=RateLimitPeriod.Day,
        )
        db_request.user = UserFactory.create()

        limit = organization_service.set_project_create_ratelimit(
            organization.id, db_request, None, RateLimitPeriod.Hour
        )

        assert limit is None
        assert organization.project_create_ratelimit_string is None
        event = organization.events.one()
        assert event.additional["old_project_create_ratelimit_string"] == "25 per day"
        assert event.additional["new_project_create_ratelimit_string"] is None

    def test_add_organization_project(self, organization_service, db_request):
        organization = OrganizationFactory.create()
        project = ProjectFactory.create()

        organization_service.add_organization_project(organization.id, project.id)
        assert (
            db_request.db.query(OrganizationProject)
            .filter(
                OrganizationProject.organization_id == organization.id,
                OrganizationProject.project_id == project.id,
            )
            .count()
        )

    def test_delete_organization_project(self, organization_service, db_request):
        organization = OrganizationFactory.create()
        project = ProjectFactory.create()
        OrganizationProjectFactory.create(organization=organization, project=project)

        organization_service.delete_organization_project(organization.id, project.id)
        assert not (
            db_request.db.query(OrganizationProject)
            .filter(
                OrganizationProject.organization_id == organization.id,
                OrganizationProject.project_id == project.id,
            )
            .count()
        )

    def test_get_namespace(self, organization_service):
        namespace = NamespaceFactory.create()

        assert organization_service.get_namespace(namespace.id) == namespace
        assert organization_service.get_namespace(uuid.uuid4()) is None

    def test_get_namespace_by_name(self, organization_service):
        namespace = NamespaceFactory.create(name="Foo_Bar")

        assert organization_service.get_namespace_by_name("foo-bar") == namespace
        assert organization_service.get_namespace_by_name("foo") is None

    @pytest.mark.parametrize(
        ("name", "covered"),
        [
            ("foo", True),
            ("foo-bar", True),
            ("foo-bar-baz", True),
            ("foobar", False),
            ("f", False),
            ("bar-foo", False),
        ],
    )
    def test_find_covering_namespace(self, organization_service, name, covered):
        namespace = NamespaceFactory.create(name="foo")

        found = organization_service.find_covering_namespace(name)

        assert found == (namespace if covered else None)

    def test_add_namespace(self, organization_service, db_request):
        namespace = organization_service.add_namespace("Foo_Bar", is_open=True)

        assert namespace.name == "Foo_Bar"
        assert namespace.normalized_name == "foo-bar"
        assert namespace.is_open
        assert db_request.db.get(Namespace, namespace.id) == namespace

    @pytest.mark.parametrize("existing", ["foo", "foo-bar", "foo-bar-baz"])
    def test_add_namespace_overlap(self, organization_service, existing):
        NamespaceFactory.create(name=existing)

        with pytest.raises(services.NamespaceConflictError):
            organization_service.add_namespace("foo-bar")

    def test_add_namespace_sibling_does_not_overlap(self, organization_service):
        NamespaceFactory.create(name="foo")

        assert organization_service.add_namespace("foobar").normalized_name == "foobar"

    def test_delete_namespace(self, organization_service, db_request):
        namespace = NamespaceFactory.create()
        grant = NamespaceGrantFactory.create(namespace=namespace)

        organization_service.delete_namespace(namespace.id)
        db_request.db.flush()

        assert db_request.db.get(Namespace, namespace.id) is None
        assert db_request.db.get(NamespaceGrant, grant.id) is None

    def test_get_namespace_grant(self, organization_service):
        grant = NamespaceGrantFactory.create()

        assert organization_service.get_namespace_grant(grant.id) == grant
        assert organization_service.get_namespace_grant(uuid.uuid4()) is None

    def test_add_namespace_grant(self, organization_service, db_request):
        namespace = NamespaceFactory.create()
        organization = OrganizationFactory.create()

        grant = organization_service.add_namespace_grant(
            namespace.id, organization.id, is_owner=True
        )
        db_request.db.flush()

        assert grant.namespace == namespace
        assert grant.organization == organization
        assert grant.is_owner

    def test_delete_namespace_grant(self, organization_service, db_request):
        namespace = NamespaceFactory.create()
        NamespaceGrantFactory.create(namespace=namespace, is_owner=True)
        grant = NamespaceGrantFactory.create(namespace=namespace, is_owner=False)

        organization_service.delete_namespace_grant(grant.id)
        db_request.db.flush()

        assert db_request.db.get(NamespaceGrant, grant.id) is None

    def test_delete_namespace_grant_with_other_owner(
        self, organization_service, db_request
    ):
        namespace = NamespaceFactory.create()
        NamespaceGrantFactory.create(namespace=namespace, is_owner=True)
        grant = NamespaceGrantFactory.create(namespace=namespace, is_owner=True)

        organization_service.delete_namespace_grant(grant.id)
        db_request.db.flush()

        assert db_request.db.get(NamespaceGrant, grant.id) is None

    def test_delete_namespace_grant_last_owner(self, organization_service, db_request):
        grant = NamespaceGrantFactory.create(is_owner=True)

        with pytest.raises(services.NamespaceConflictError):
            organization_service.delete_namespace_grant(grant.id)

        assert db_request.db.get(NamespaceGrant, grant.id) == grant

    def test_get_organization_namespace_grants(self, organization_service):
        organization = OrganizationFactory.create()
        grants = NamespaceGrantFactory.create_batch(2, organization=organization)
        NamespaceGrantFactory.create()

        assert set(
            organization_service.get_organization_namespace_grants(organization.id)
        ) == set(grants)

    def test_delete_organization_releases_owned_namespaces(
        self, organization_service, db_request
    ):
        organization = OrganizationFactory.create()
        owned = NamespaceGrantFactory.create(organization=organization, is_owner=True)
        delegated = NamespaceGrantFactory.create(
            organization=organization, is_owner=False
        )
        owned_namespace = owned.namespace
        delegated_namespace = delegated.namespace

        organization_service.delete_organization(organization.id)
        db_request.db.flush()

        assert db_request.db.get(Namespace, owned_namespace.id) is None
        assert db_request.db.get(Namespace, delegated_namespace.id) is not None
        assert not (
            db_request.db.query(NamespaceGrant)
            .filter(NamespaceGrant.id == delegated.id)
            .count()
        )

    def test_record_tos_engagement_invalid_engagement(
        self, organization_service, db_request
    ):
        organization = OrganizationFactory.create()
        assert organization.terms_of_service_engagements == []
        with pytest.raises(ValueError):  # noqa: PT011
            organization_service.record_tos_engagement(
                organization.id,
                "initial",
                None,
            )

    @pytest.mark.parametrize(
        "engagement",
        [
            TermsOfServiceEngagement.Flashed,
            TermsOfServiceEngagement.Notified,
            TermsOfServiceEngagement.Viewed,
            TermsOfServiceEngagement.Agreed,
        ],
    )
    def test_record_tos_engagement(self, organization_service, db_request, engagement):
        organization = OrganizationFactory.create()
        assert organization.terms_of_service_engagements == []
        organization_service.record_tos_engagement(
            organization.id,
            "initial",
            engagement=engagement,
        )
        assert (
            db_request.db.query(OrganizationTermsOfServiceEngagement)
            .filter(
                OrganizationTermsOfServiceEngagement.organization_id == organization.id,
                OrganizationTermsOfServiceEngagement.revision == "initial",
                OrganizationTermsOfServiceEngagement.engagement == engagement,
            )
            .count()
        ) == 1

    def test_add_organization_subscription(self, organization_service, db_request):
        organization = OrganizationFactory.create()
        stripe_customer = StripeCustomerFactory.create()
        OrganizationStripeCustomerFactory.create(
            organization=organization, customer=stripe_customer
        )
        subscription = StripeSubscriptionFactory.create(customer=stripe_customer)

        organization_service.add_organization_subscription(
            organization.id, subscription.id
        )
        assert (
            db_request.db.query(OrganizationStripeSubscription)
            .filter(
                OrganizationStripeSubscription.organization_id == organization.id,
                OrganizationStripeSubscription.subscription_id == subscription.id,
            )
            .count()
        )

    def test_delete_organization_subscription(self, organization_service, db_request):
        organization = OrganizationFactory.create()
        stripe_customer = StripeCustomerFactory.create()
        OrganizationStripeCustomerFactory.create(
            organization=organization, customer=stripe_customer
        )
        subscription = StripeSubscriptionFactory.create(customer=stripe_customer)
        OrganizationStripeSubscriptionFactory.create(
            organization=organization, subscription=subscription
        )

        organization_service.delete_organization_subscription(
            organization.id, subscription.id
        )
        assert not (
            db_request.db.query(OrganizationStripeSubscription)
            .filter(
                OrganizationStripeSubscription.organization_id == organization.id,
                OrganizationStripeSubscription.subscription_id == subscription.id,
            )
            .count()
        )

    def test_get_organization_stripe_customer(self, organization_service):
        organization = OrganizationFactory.create()
        organization_stripe_customer = OrganizationStripeCustomerFactory.create(
            organization=organization
        )

        assert (
            organization_service.get_organization_stripe_customer(organization.id)
            == organization_stripe_customer
        )

    def test_add_organization_stripe_customer(self, organization_service, db_request):
        organization = OrganizationFactory.create()
        stripe_customer = StripeCustomerFactory.create()
        organization_service.add_organization_stripe_customer(
            organization.id, stripe_customer.id
        )
        assert (
            db_request.db.query(OrganizationStripeCustomer)
            .filter(
                OrganizationStripeCustomer.organization_id == organization.id,
                OrganizationStripeCustomer.stripe_customer_id == stripe_customer.id,
            )
            .count()
        )

    def test_get_teams_by_organization(self, organization_service):
        organization = OrganizationFactory.create()

        team = TeamFactory.create(organization=organization)
        teams = organization_service.get_teams_by_organization(organization.id)
        assert len(teams) == 1
        assert team in teams

        team2 = TeamFactory.create(organization=organization)
        teams = organization_service.get_teams_by_organization(organization.id)

        assert len(teams) == 2
        assert team in teams
        assert team2 in teams

    def test_get_team(self, organization_service):
        team = TeamFactory.create()
        assert organization_service.get_team(team.id) == team

    def test_find_teamid(self, organization_service):
        organization = OrganizationFactory.create()
        team = TeamFactory.create(organization=organization)
        assert organization_service.find_teamid(organization.id, team.name) == team.id

    def test_find_teamid_nonexistent_org(self, organization_service):
        organization = OrganizationFactory.create()
        assert (
            organization_service.find_teamid(organization.id, "a_spoon_in_the_matrix")
            is None
        )

    def test_get_teams_by_user(self, organization_service):
        team = TeamFactory.create()
        user = UserFactory.create()
        TeamRoleFactory.create(team=team, user=user)

        teams = organization_service.get_teams_by_user(user.id)
        assert team in teams

        team2 = TeamFactory.create()
        TeamRoleFactory.create(team=team2, user=user)

        teams = organization_service.get_teams_by_user(user.id)
        assert team in teams
        assert team2 in teams

    def test_test_add_team(self, organization_service):
        team = TeamFactory.create()
        new_team = organization_service.add_team(
            name=team.name,
            organization_id=team.organization.id,
        )
        assert new_team.organization == team.organization
        team_from_db = organization_service.get_team(new_team.id)

        assert team_from_db.name == team.name
        assert team_from_db.organization_id == team.organization_id

    def test_rename_team(self, organization_service):
        team = TeamFactory.create()

        organization_service.rename_team(team.id, "some_new_name")
        assert team.name == "some_new_name"

        db_team = organization_service.get_team(team.id)
        assert db_team.name == "some_new_name"

    def test_delete_team(self, organization_service):
        team = TeamFactory.create()
        user = UserFactory.create()
        project = ProjectFactory.create()
        team_role = TeamRoleFactory.create(team=team, user=user)
        team_project_role = TeamProjectRoleFactory.create(team=team, project=project)

        assert organization_service.get_team_role(team_role.id) is not None
        assert (
            organization_service.get_team_project_role(team_project_role.id) is not None
        )

        team_role_id = team_role.id
        team_project_role_id = team_project_role.id

        organization_service.delete_team(team.id)

        assert organization_service.get_team_role(team_role_id) is None
        assert organization_service.get_team_project_role(team_project_role_id) is None
        assert organization_service.get_team(team.id) is None

    def test_delete_teams_by_organization(self, organization_service):
        organization = OrganizationFactory.create()

        team = TeamFactory.create(organization=organization)
        team2 = TeamFactory.create(organization=organization)

        teams = organization_service.get_teams_by_organization(organization.id)
        assert len(teams) == 2
        assert team in teams
        assert team2 in teams

        organization_service.delete_teams_by_organization(organization.id)

        teams = organization_service.get_teams_by_organization(organization.id)
        assert len(teams) == 0
        assert team not in teams
        assert team2 not in teams

    def test_get_team_role(self, organization_service):
        team = TeamFactory.create()
        user = UserFactory.create()
        team_role = TeamRoleFactory.create(team=team, user=user)

        assert organization_service.get_team_role(team_role.id) == team_role

    def test_add_team_role(self, organization_service, db_request):
        team = TeamFactory.create()
        user = UserFactory.create()

        role = organization_service.add_team_role(team.id, user.id, "Member")
        assert role.user == user
        assert role.team == team
        assert (
            db_request.db.query(TeamRole)
            .filter(
                TeamRole.team_id == team.id,
                TeamRole.user_id == user.id,
                TeamRole.role_name == "Member",
            )
            .count()
        )

    def test_delete_team_role(self, organization_service):
        team = TeamFactory.create()
        user = UserFactory.create()
        team_role = TeamRoleFactory.create(team=team, user=user)
        team_role_id = team_role.id

        organization_service.delete_team_role(team_role.id)
        organization_service.db.flush()
        assert organization_service.get_team_role(team_role_id) is None

    def test_get_team_project_role(self, organization_service):
        team = TeamFactory.create()
        project = ProjectFactory.create()
        team_project_role = TeamProjectRoleFactory.create(team=team, project=project)

        assert (
            organization_service.get_team_project_role(team_project_role.id)
            == team_project_role
        )

    def test_add_team_project_role(self, organization_service, db_request):
        team = TeamFactory.create()
        project = ProjectFactory.create()

        organization_service.add_team_project_role(team.id, project.id, "Owner")
        assert (
            db_request.db.query(TeamProjectRole)
            .filter(
                TeamProjectRole.team_id == team.id,
                TeamProjectRole.project_id == project.id,
                TeamProjectRole.role_name == "Owner",
            )
            .count()
        )

    def test_delete_team_project_role(self, organization_service):
        team = TeamFactory.create()
        project = ProjectFactory.create()
        team_project_role = TeamProjectRoleFactory.create(team=team, project=project)
        team_project_role_id = team_project_role.id

        organization_service.delete_team_project_role(team_project_role.id)
        assert organization_service.get_team_role(team_project_role_id) is None
