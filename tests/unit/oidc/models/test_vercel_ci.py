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

    @pytest.mark.parametrize(
        ("url", "verified"),
        [
            ("https://github.com/acme/widgets", True),
            ("https://github.com/Acme/Widgets", True),
            ("https://github.com/Acme/Widgets/", True),
            ("https://github.com/Acme/Widgets.git", True),
            ("https://github.com/Acme/Widgets/issues", True),
            ("https://github.com/Acme/Widgets/../other", False),
            ("https://github.com/acme/widgets-fork", False),
            ("https://github.com/acme", False),
            ("https://example.com/acme/widgets", False),
        ],
    )
    def test_verify_url(self, url, verified):
        publisher = VercelCIPublisher(repository="github.com/Acme/Widgets")
        assert publisher.verify_url(url) is verified

    def test_stored_claims(self):
        publisher = VercelCIPublisher()
        assert publisher.stored_claims(new_signed_claims()) == {
            "ref": REF,
            "invocation_id": "inv_1",
            "invocation_attempt": 1,
        }
        assert publisher.stored_claims() == {
            "ref": None,
            "invocation_id": None,
            "invocation_attempt": None,
        }

    def test_str_and_admin_details(self):
        publisher = VercelCIPublisher(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
        )
        assert str(publisher) == ("acme: github.com/acme/widgets widgets#publish")
        assert publisher.admin_details == [
            ("Team", TEAM_NAME),
            ("Repository", REPOSITORY),
            ("Task", TASK),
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
            team_name=TEAM_NAME, repository="github.com/Acme/Widgets", task=TASK
        )
        assert publisher.verify_claims(new_signed_claims(), unused_jti_service)
        with pytest.raises(InvalidPublisherError):
            publisher.verify_claims(
                new_signed_claims(team_name="other"), unused_jti_service
            )

    @pytest.mark.parametrize(
        "publisher_class", [VercelCIPublisher, PendingVercelCIPublisher]
    )
    @pytest.mark.parametrize(
        ("ref", "valid"),
        [
            ("refs/heads/main", True),
            ("refs/heads/feature/x", True),
            ("refs/tags/v1.0.0", True),
            ("refs/pull/1/head", False),
            ("refs/pull/1/merge", False),
            ("main", False),
            ("", False),
        ],
    )
    def test_verify_claims_accepts_only_branches_and_tags(
        self, mocker, unused_jti_service, publisher_class, ref, valid
    ):
        publisher = publisher_class(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
        )
        mocker.patch.object(
            PendingVercelCIPublisher, "_existing_publisher", return_value=None
        )
        claims = new_signed_claims(ref=ref)
        if valid:
            assert publisher.verify_claims(claims, unused_jti_service)
        else:
            with pytest.raises(InvalidPublisherError, match="only from branches"):
                publisher.verify_claims(claims, unused_jti_service)

    @pytest.mark.parametrize(
        "publisher_class", [VercelCIPublisher, PendingVercelCIPublisher]
    )
    def test_verify_claims_rejects_reused_token(self, mocker, publisher_class):
        publisher = publisher_class(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
        )
        service = mocker.Mock(jwt_identifier_exists=mocker.Mock(return_value=True))
        claims = new_signed_claims()
        with pytest.raises(ReusedTokenError):
            publisher.verify_claims(claims, service)
        service.jwt_identifier_exists.assert_called_once_with(claims["jti"])

    def test_verify_claims_records_ids_on_first_use(self, unused_jti_service):
        publisher = VercelCIPublisher(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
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
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
        )
        with pytest.raises(InvalidPublisherError):
            publisher.verify_claims(
                new_signed_claims(ref="refs/pull/1/head"), unused_jti_service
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
            (REPOSITORY, REPOSITORY, True),
            (REPOSITORY, "github.com/Acme/Widgets", True),
            (REPOSITORY, "github.com/acme/other", False),
            (REPOSITORY, "", False),
            (REPOSITORY, None, False),
        ],
    )
    def test_check_repository(self, ground_truth, claim, valid):
        assert _check_repository(ground_truth, claim, SignedClaims({})) is valid

    @pytest.mark.parametrize("ref", [REF, "refs/heads/dev", "refs/tags/v1.0.0"])
    def test_lookup_by_claims(self, db_request, ref):
        publisher = VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
        )
        claims = new_signed_claims(repository="github.com/Acme/Widgets", ref=ref)
        assert VercelCIPublisher.lookup_by_claims(db_request.db, claims) == publisher

    def test_lookup_by_claims_not_found(self, db_request):
        VercelCIPublisherFactory(team_name=TEAM_NAME, repository=REPOSITORY, task=TASK)
        with pytest.raises(InvalidPublisherError):
            VercelCIPublisher.lookup_by_claims(
                db_request.db, new_signed_claims(task="widgets#test")
            )

    def test_find_publisher_by_issuer(self, db_request):
        publisher = VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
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
        VercelCIPublisherFactory(team_name=TEAM_NAME, repository=REPOSITORY, task=TASK)
        with pytest.raises(psycopg.errors.UniqueViolation):
            VercelCIPublisherFactory(
                team_name=TEAM_NAME,
                repository="github.com/Acme/Widgets",
                task=TASK,
            )

    def test_exists(self, db_request):
        publisher = VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
        )
        assert VercelCIPublisher(
            team_name=TEAM_NAME,
            repository="github.com/ACME/widgets",
            task=TASK,
        ).exists(db_request.db)
        assert not VercelCIPublisher(
            team_name=TEAM_NAME,
            repository=REPOSITORY,
            task="widgets#test",
        ).exists(db_request.db)
        assert publisher.exists(db_request.db)


class TestPendingVercelCIPublisher:
    def test_verify_claims_checks_ids_of_existing_publisher(
        self, unused_jti_service, db_request
    ):
        names = {
            "team_name": TEAM_NAME,
            "repository": REPOSITORY,
            "task": TASK,
        }
        pending = PendingVercelCIPublisherFactory(**names)
        unused_jti_service.db = db_request.db
        assert pending.verify_claims(new_signed_claims(), unused_jti_service)

        VercelCIPublisherFactory(**names, team_id=TEAM_ID)
        assert pending.verify_claims(new_signed_claims(), unused_jti_service)
        with pytest.raises(InvalidPublisherError, match="does not match the ID"):
            pending.verify_claims(
                new_signed_claims(team_id="team_other"), unused_jti_service
            )

    def test_reify_creates(self, db_request):
        pending = PendingVercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
        )
        publisher = pending.reify(db_request.db)

        assert isinstance(publisher, VercelCIPublisher)
        assert pending in db_request.db.deleted
        assert (publisher.team_name, publisher.repository, publisher.task) == (
            TEAM_NAME,
            REPOSITORY,
            TASK,
        )

    def test_reify_reuses_existing(self, db_request):
        existing = VercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
        )
        pending = PendingVercelCIPublisherFactory(
            team_name=TEAM_NAME, repository=REPOSITORY, task=TASK
        )
        assert pending.reify(db_request.db) == existing
        assert pending in db_request.db.deleted
