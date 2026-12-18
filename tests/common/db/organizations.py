# SPDX-License-Identifier: Apache-2.0

import datetime as dt

import factory
import faker

from warehouse.observations.models import ObservationKind
from warehouse.organizations.models import (
    Namespace,
    NamespaceGrant,
    OIDCIssuerType,
    Organization,
    OrganizationApplication,
    OrganizationApplicationStatus,
    OrganizationDeactivationNotice,
    OrganizationDeactivationSchedule,
    OrganizationInvitation,
    OrganizationManualActivation,
    OrganizationNameCatalog,
    OrganizationOIDCIssuer,
    OrganizationProject,
    OrganizationRole,
    OrganizationRoleType,
    OrganizationStripeCustomer,
    OrganizationStripeSubscription,
    Team,
    TeamProjectRole,
    TeamProjectRoleType,
    TeamRole,
    TeamRoleType,
)

from .accounts import UserFactory
from .base import WarehouseFactory
from .observations import ObserverFactory
from .packaging import ProjectFactory
from .subscriptions import StripeCustomerFactory, StripeSubscriptionFactory

fake = faker.Faker()


class OrganizationApplicationFactory(WarehouseFactory):
    class Meta:
        model = OrganizationApplication

    id = factory.Faker("uuid4", cast_to=None)
    name = factory.Faker("pystr", max_chars=12)
    display_name = factory.Faker("word")
    orgtype = "Community"
    link_url = factory.Faker("uri")
    description = factory.Faker("sentence")
    status = OrganizationApplicationStatus.Submitted
    submitted_by = factory.SubFactory(UserFactory)
    submitted = factory.Faker(
        "date_time_between_dates",
        datetime_start=dt.datetime(2020, 1, 1),
        datetime_end=dt.datetime(2022, 1, 1),
    )


class OrganizationApplicationObservationFactory(WarehouseFactory):
    class Meta:
        model = OrganizationApplication.Observation

    related = factory.SubFactory(OrganizationApplicationFactory)
    related_name = factory.LazyAttribute(lambda o: repr(o.related))
    observer = factory.SubFactory(ObserverFactory)

    created = factory.Faker(
        "date_time_between_dates",
        datetime_start=dt.datetime(2020, 1, 1),
        datetime_end=dt.datetime(2022, 1, 1),
    )
    kind = ObservationKind.InformationRequest.value[0]
    payload = factory.Faker("json")
    summary = factory.Faker("paragraph")


class OrganizationFactory(WarehouseFactory):
    class Meta:
        model = Organization

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        organization = super()._create(model_class, *args, **kwargs)
        OrganizationNameCatalogFactory.create(
            normalized_name=organization.normalized_name,
            organization_id=organization.id,
        )
        return organization

    id = factory.Faker("uuid4", cast_to=None)
    name = factory.Faker("pystr", max_chars=12)
    display_name = factory.Faker("word")
    orgtype = "Community"
    link_url = factory.Faker("uri")
    description = factory.Faker("sentence")
    is_active = True
    created = factory.Faker(
        "date_time_between_dates",
        datetime_start=dt.datetime(2020, 1, 1),
        datetime_end=dt.datetime(2022, 1, 1),
    )


class OrganizationEventFactory(WarehouseFactory):
    class Meta:
        model = Organization.Event

    source = factory.SubFactory(OrganizationFactory)


class OrganizationNameCatalogFactory(WarehouseFactory):
    class Meta:
        model = OrganizationNameCatalog

    normalized_name = factory.Faker("pystr", max_chars=12)
    organization_id = factory.Faker("uuid4", cast_to=None)


class OrganizationRoleFactory(WarehouseFactory):
    class Meta:
        model = OrganizationRole

    role_name = OrganizationRoleType.Owner
    user = factory.SubFactory(UserFactory)
    organization = factory.SubFactory(OrganizationFactory)


class OrganizationInvitationFactory(WarehouseFactory):
    class Meta:
        model = OrganizationInvitation

    invite_status = "pending"
    token = "test_token"
    user = factory.SubFactory(UserFactory)
    organization = factory.SubFactory(OrganizationFactory)


class OrganizationManualActivationFactory(WarehouseFactory):
    class Meta:
        model = OrganizationManualActivation

    organization_id = factory.SelfAttribute("organization.id")
    organization = factory.SubFactory(OrganizationFactory)
    seat_limit = 10
    expires = factory.LazyFunction(lambda: dt.date.today() + dt.timedelta(days=365))
    created_by_id = factory.SelfAttribute("created_by.id")
    created_by = factory.SubFactory(UserFactory)


class OrganizationDeactivationScheduleFactory(WarehouseFactory):
    class Meta:
        model = OrganizationDeactivationSchedule

    organization_id = factory.SelfAttribute("organization.id")
    organization = factory.SubFactory(OrganizationFactory)
    deactivate_on = factory.LazyFunction(
        lambda: dt.datetime.now(dt.UTC).date() + dt.timedelta(days=30)
    )
    last_notice_days = 30


class OrganizationDeactivationNoticeFactory(WarehouseFactory):
    class Meta:
        model = OrganizationDeactivationNotice

    organization = factory.SubFactory(OrganizationFactory)
    deactivated = False


class OrganizationProjectFactory(WarehouseFactory):
    class Meta:
        model = OrganizationProject

    id = factory.Faker("uuid4", cast_to=None)
    organization = factory.SubFactory(OrganizationFactory)
    project = factory.SubFactory(ProjectFactory)


class NamespaceFactory(WarehouseFactory):
    class Meta:
        model = Namespace

    name = factory.Faker("pystr", max_chars=12)
    is_open = False


class NamespaceGrantFactory(WarehouseFactory):
    class Meta:
        model = NamespaceGrant

    namespace = factory.SubFactory(NamespaceFactory)
    organization = factory.SubFactory(OrganizationFactory)
    is_owner = True


class OrganizationStripeSubscriptionFactory(WarehouseFactory):
    class Meta:
        model = OrganizationStripeSubscription

    id = factory.Faker("uuid4", cast_to=None)
    organization = factory.SubFactory(OrganizationFactory)
    subscription = factory.SubFactory(StripeSubscriptionFactory)


class OrganizationStripeCustomerFactory(WarehouseFactory):
    class Meta:
        model = OrganizationStripeCustomer

    id = factory.Faker("uuid4", cast_to=None)
    organization = factory.SubFactory(OrganizationFactory)
    customer = factory.SubFactory(StripeCustomerFactory)


class TeamFactory(WarehouseFactory):
    class Meta:
        model = Team

    id = factory.Faker("uuid4", cast_to=None)
    name = factory.Faker("pystr", max_chars=12)
    created = factory.Faker(
        "date_time_between_dates",
        datetime_start=dt.datetime(2020, 1, 1),
        datetime_end=dt.datetime(2022, 1, 1),
    )
    organization = factory.SubFactory(OrganizationFactory)


class TeamEventFactory(WarehouseFactory):
    class Meta:
        model = Team.Event

    source = factory.SubFactory(TeamFactory)


class TeamRoleFactory(WarehouseFactory):
    class Meta:
        model = TeamRole

    role_name = TeamRoleType.Member
    user = factory.SubFactory(UserFactory)
    team = factory.SubFactory(TeamFactory)


class TeamProjectRoleFactory(WarehouseFactory):
    class Meta:
        model = TeamProjectRole

    role_name = TeamProjectRoleType.Owner
    project = factory.SubFactory(ProjectFactory)
    team = factory.SubFactory(TeamFactory)


class OrganizationOIDCIssuerFactory(WarehouseFactory):
    class Meta:
        model = OrganizationOIDCIssuer

    organization_id = factory.SelfAttribute("organization.id")
    organization = factory.SubFactory(OrganizationFactory)
    issuer_type = factory.LazyFunction(
        lambda: fake.random_element(elements=[e.value for e in OIDCIssuerType])
    )
    issuer_url = factory.Faker("url", schemes=["https"])
    created_by_id = factory.SelfAttribute("created_by.id")
    created_by = factory.SubFactory(UserFactory)
