# SPDX-License-Identifier: Apache-2.0

import psycopg
import pytest

from tests.common.db.oidc import (
    PendingVercelCIPublisherFactory,
    VercelCIPublisherFactory,
)
from warehouse.oidc import utils
from warehouse.oidc.errors import InvalidPublisherError, ReusedTokenError
from warehouse.oidc.interfaces import SignedClaims
from warehouse.oidc.models.vercel_ci import (
    PendingVercelCIPublisher,
    VercelCIPublisher,
    _check_ref,
    _check_repository,
)

TEAM_NAME = "acme"
REPOSITORY = "github.com/acme/widgets"
TASK = "widgets#publish"
REF = "refs/heads/main"
TEAM_ID = "team_123"
REPOSITORY_ID = "github:456"


def new_signed_claims(
    team_name: str = TEAM_NAME,
    repository: str = REPOSITORY,
    task: str = TASK,
    ref: str = REF,
    team_id: str = TEAM_ID,
    repository_id: str = REPOSITORY_ID,
) -> SignedClaims:
    return SignedClaims(
        {
            "iss": "https://oidc.vercel.com/~vercel-ci",
            "aud": "pypi",
            "iat": 0,
            "nbf": 0,
            "exp": 0,
            "sub": ("team:team_123:repo:github:456:ref:refs/heads/main:task:tskd1_789"),
            "owner_id": team_id,
            "team_id": team_id,
            "team_name": team_name,
            "repository_id": repository_id,
            "repository": repository,
            "task_definition_id": "tskd1_789",
            "task": task,
            "ref": ref,
            "client_id": "vercel-ci",
            "invocation_id": "inv_1",
            "invocation_attempt": 1,
            "jti": "6ec5b1c0-7f0e-4d5c-9d3a-1f2b3c4d5e6f",
            "act": {"aud": "https://oidc.vercel.com/~token", "iat": 0},
        }
    )


@pytest.fixture
def unused_jti_service(mocker):
    return mocker.Mock(jwt_identifier_exists=mocker.Mock(return_value=False))


class TestVercelCIPublisher:
    def test_publisher_name(self):
        assert VercelCIPublisher().publisher_name == "Vercel CI"

    def test_publisher_urls(self):
        publisher = VercelCIPublisher(repository=REPOSITORY)
        assert publisher.publisher_base_url == "https://github.com/acme/widgets"
        assert publisher.publisher_url() == "https://github.com/acme/widgets"
        assert publisher.publisher_url(new_signed_claims()) == (
            "https://github.com/acme/widgets"
        )

    def test_stored_claims(self):
        publisher = VercelCIPublisher()
        assert publisher.stored_claims(new_signed_claims()) == {
            "invocation_id": "inv_1",
            "invocation_attempt": 1,
        }
        assert publisher.stored_claims() == {
            "invocation_id": None,
            "invocation_attempt": None,
        }

    def test_str_and_admin_details(self):
        publisher = VercelCIPublisher(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        assert str(publisher) == (
            "acme: github.com/acme/widgets widgets#publish @ refs/heads/main"
        )
        assert publisher.admin_details == [
            ("Team", TEAM_NAME),
            ("Repository", REPOSITORY),
            ("Task", TASK),
            ("Ref", REF),
        ]

    def test_all_claims_accounted_for(self):
        assert set(new_signed_claims()) == VercelCIPublisher.all_known_claims()

    def test_check_claims_existence_missing(self):
        claims = new_signed_claims()
        del claims["repository_id"]
        with pytest.raises(InvalidPublisherError):
            VercelCIPublisher.check_claims_existence(claims)

    def test_verify_claims(self, unused_jti_service):
        publisher = VercelCIPublisher(
            team_name=TEAM_NAME,
            repository="github.com/Acme/Widgets",
            task=TASK,
            ref="refs/heads/release/*",
        )
        service = unused_jti_service
        assert publisher.verify_claims(
            new_signed_claims(ref="refs/heads/release/v1"), service
        )
        with pytest.raises(InvalidPublisherError):
            publisher.verify_claims(new_signed_claims(ref=REF), service)
        with pytest.raises(InvalidPublisherError):
            publisher.verify_claims(new_signed_claims(team_name="other"), service)

    @pytest.mark.parametrize(
        "publisher_class", [VercelCIPublisher, PendingVercelCIPublisher]
    )
    def test_verify_claims_rejects_reused_token(self, mocker, publisher_class):
        publisher = publisher_class(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        service = mocker.Mock(jwt_identifier_exists=mocker.Mock(return_value=True))
        claims = new_signed_claims()
        with pytest.raises(ReusedTokenError):
            publisher.verify_claims(claims, service)
        service.jwt_identifier_exists.assert_called_once_with(claims["jti"])

    def test_verify_claims_records_ids_on_first_use(self, unused_jti_service):
        publisher = VercelCIPublisher(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        assert publisher.team_id is None
        assert publisher.repository_id is None

        assert publisher.verify_claims(new_signed_claims(), unused_jti_service)
        assert publisher.team_id == TEAM_ID
        assert publisher.repository_id == REPOSITORY_ID
        assert publisher.admin_details[-2:] == [
            ("Team ID", TEAM_ID),
            ("Repository ID", REPOSITORY_ID),
        ]
        assert publisher.verify_claims(new_signed_claims(), unused_jti_service)

    def test_verify_claims_does_not_record_ids_of_rejected_token(
        self, unused_jti_service
    ):
        publisher = VercelCIPublisher(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        with pytest.raises(InvalidPublisherError):
            publisher.verify_claims(
                new_signed_claims(ref="refs/heads/dev"), unused_jti_service
            )
        assert publisher.team_id is None
        assert publisher.repository_id is None

    @pytest.mark.parametrize(
        "reclaimed",
        [{"team_id": "team_other"}, {"repository_id": "github:other"}],
    )
    def test_verify_claims_rejects_reclaimed_names(self, unused_jti_service, reclaimed):
        publisher = VercelCIPublisher(
            team_name=TEAM_NAME,
            repository=REPOSITORY,
            task=TASK,
            ref=REF,
            team_id=TEAM_ID,
            repository_id=REPOSITORY_ID,
        )
        with pytest.raises(InvalidPublisherError, match="does not match the ID"):
            publisher.verify_claims(new_signed_claims(**reclaimed), unused_jti_service)
        assert publisher.team_id == TEAM_ID
        assert publisher.repository_id == REPOSITORY_ID

    @pytest.mark.parametrize(
        ("ground_truth", "claim", "valid"),
        [
            (REF, REF, True),
            (REF, "refs/heads/main2", False),
            ("refs/heads/*", "refs/heads/feature/x", True),
            ("refs/tags/v*", "refs/tags/v1.2.3", True),
            ("refs/tags/v*", "refs/heads/v1", False),
            ("refs/heads/*", "refs/pull/1/head", False),
            ("refs/heads/*", "", False),
            ("refs/heads/*", None, False),
            ("refs/heads/main, refs/pull/*/head", "refs/pull/3/head", True),
            ("refs/heads/main,refs/pull/*/head", REF, True),
            ("refs/heads/main\nrefs/tags/v*", "refs/tags/v1", True),
            ("refs/heads/main, refs/tags/v*", "refs/heads/dev", False),
            (" , ", REF, False),
        ],
    )
    def test_check_ref(self, ground_truth, claim, valid):
        assert _check_ref(ground_truth, claim, SignedClaims({})) is valid

    @pytest.mark.parametrize(
        ("ground_truth", "claim", "valid"),
        [
            (REPOSITORY, REPOSITORY, True),
            (REPOSITORY, "github.com/Acme/Widgets", True),
            (REPOSITORY, "github.com/acme/other", False),
            (REPOSITORY, "", False),
            (REPOSITORY, None, False),
        ],
    )
    def test_check_repository(self, ground_truth, claim, valid):
        assert _check_repository(ground_truth, claim, SignedClaims({})) is valid

    def test_lookup_by_claims_prefers_exact_then_longest_pattern(self, db_request):
        VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref="refs/*"
        )
        longest = VercelCIPublisherFactory(
            team_name=TEAM_NAME,
            repository=REPOSITORY,
            task=TASK,
            ref="refs/heads/*",
        )
        exact = VercelCIPublisherFactory(
            team_name=TEAM_NAME,
            repository="github.com/Acme/Widgets",
            task=TASK,
            ref=REF,
        )
        VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task="other#publish", ref=REF
        )

        assert (
            VercelCIPublisher.lookup_by_claims(db_request.db, new_signed_claims())
            == exact
        )
        assert (
            VercelCIPublisher.lookup_by_claims(
                db_request.db, new_signed_claims(ref="refs/heads/dev")
            )
            == longest
        )

    def test_lookup_by_claims_ranks_each_pattern_in_a_list(self, db_request):
        exact_in_list = VercelCIPublisherFactory(
            team_name=TEAM_NAME,
            repository=REPOSITORY,
            task=TASK,
            ref="refs/tags/*, refs/heads/main",
        )
        VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref="refs/heads/*"
        )
        longer = VercelCIPublisherFactory(
            team_name=TEAM_NAME,
            repository=REPOSITORY,
            task=TASK,
            ref="refs/pull/*/head, refs/heads/d*",
        )

        assert (
            VercelCIPublisher.lookup_by_claims(db_request.db, new_signed_claims())
            == exact_in_list
        )
        assert (
            VercelCIPublisher.lookup_by_claims(
                db_request.db, new_signed_claims(ref="refs/heads/dev")
            )
            == longer
        )
        assert (
            VercelCIPublisher.lookup_by_claims(
                db_request.db, new_signed_claims(ref="refs/pull/7/head")
            )
            == longer
        )

    def test_lookup_by_claims_not_found(self, db_request):
        VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        with pytest.raises(InvalidPublisherError):
            VercelCIPublisher.lookup_by_claims(
                db_request.db, new_signed_claims(ref="refs/pull/1/head")
            )

    def test_find_publisher_by_issuer(self, db_request):
        publisher = VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        assert (
            utils.find_publisher_by_issuer(
                db_request.db, utils.VERCEL_CI_OIDC_ISSUER_URL, new_signed_claims()
            )
            == publisher
        )

    @pytest.mark.parametrize(
        "publisher_class", [VercelCIPublisher, PendingVercelCIPublisher]
    )
    def test_repository_is_stored_lowercase(self, publisher_class):
        publisher = publisher_class(repository="github.com/Acme/Widgets")
        assert publisher.repository == REPOSITORY

    def test_repository_case_does_not_allow_duplicates(self, db_request):
        VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            VercelCIPublisherFactory(
                team_name=TEAM_NAME,
                repository="github.com/Acme/Widgets",
                task=TASK,
                ref=REF,
            )

    def test_exists(self, db_request):
        publisher = VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        assert VercelCIPublisher(
            team_name=TEAM_NAME,
            repository="github.com/ACME/widgets",
            task=TASK,
            ref=REF,
        ).exists(db_request.db)
        assert not VercelCIPublisher(
            team_name=TEAM_NAME,
            repository=REPOSITORY,
            task=TASK,
            ref="refs/heads/*",
        ).exists(db_request.db)
        assert publisher.exists(db_request.db)


class TestPendingVercelCIPublisher:
    # The second publisher is shadowed by the first, but would be reused by a
    # pending publisher with the same ref.
    @pytest.mark.parametrize("recorded_ref", [REF, "refs/heads/*"])
    def test_verify_claims_checks_ids_of_existing_publishers(
        self, mocker, db_request, recorded_ref
    ):
        for ref in (REF, "refs/heads/*"):
            VercelCIPublisherFactory(
                team_name=TEAM_NAME,
                repository=REPOSITORY,
                task=TASK,
                ref=ref,
                team_id=TEAM_ID if ref == recorded_ref else None,
            )
        pending = PendingVercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref="refs/heads/*"
        )
        service = mocker.Mock(
            db=db_request.db, jwt_identifier_exists=mocker.Mock(return_value=False)
        )

        assert pending.verify_claims(new_signed_claims(), service)
        with pytest.raises(InvalidPublisherError, match="does not match the ID"):
            pending.verify_claims(new_signed_claims(team_id="team_other"), service)

    def test_reify_creates(self, db_request):
        pending = PendingVercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        publisher = pending.reify(db_request.db)

        assert isinstance(publisher, VercelCIPublisher)
        assert pending in db_request.db.deleted
        assert (publisher.team_name, publisher.repository, publisher.task) == (
            TEAM_NAME,
            REPOSITORY,
            TASK,
        )
        assert publisher.ref == REF

    def test_reify_reuses_existing(self, db_request):
        existing = VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        pending = PendingVercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK, ref=REF
        )
        assert pending.reify(db_request.db) == existing
        assert pending in db_request.db.deleted
