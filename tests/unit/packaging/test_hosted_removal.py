# SPDX-License-Identifier: Apache-2.0

from dataclasses import replace
from hashlib import sha256
from unittest.mock import Mock, call
from uuid import uuid4

import boto3
import pytest
import requests
import responses

from b2sdk.v2 import B2Api, B2HttpApiConfig, InMemoryAccountInfo, RawSimulator
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from pyramid.config import Configurator
from pyramid.request import Request, apply_request_extensions

from warehouse.packaging.hosted_removal import HostedFileRemoval, RemovalClients
from warehouse.utils.file_removal import (
    DistributionFile,
    RemovalClaim,
    RemovalPendingError,
    process_removal,
)

FILE = DistributionFile(
    uuid4(), uuid4(), "sample-1.0+build-py3-none-any.whl", "aabb" + "c" * 60
)
PATHS = (FILE.path, FILE.path + ".metadata")
BUCKET = {"Bucket": "archive-example", "ExpectedBucketOwner": "123456789012"}
PUBLIC = "https://files.example.invalid/packages/"
API = "https://api.fastly.com/service/example/dictionary/test/item/"
GONE = {"X-PyPI-Withdrawn": "1"}


def hosted(clients):
    with Configurator() as config:
        config.include("pyramid_services")
        config.register_service_factory(
            lambda context, request: clients, name="file_removal.clients"
        )
        backend = config.maybe_dotted(
            "warehouse.packaging.hosted_removal.HostedFileRemoval"
        )
    request = Request.blank("/")
    request.registry = config.registry
    apply_request_extensions(request)
    assert backend is HostedFileRemoval
    return backend(request)


@pytest.fixture
def clients():
    return RemovalClients(
        archive=Mock(),
        archive_bucket=BUCKET["Bucket"],
        archive_owner=BUCKET["ExpectedBucketOwner"],
        cache=Mock(),
        host="files.example.invalid",
        service_id="example",
        dictionary_id="test",
        dictionary_token="fixture-update",
        purge_token="fixture-purge",
        confirm=Mock(return_value=True),
    )


@pytest.fixture
def edge():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
        for path in PATHS:
            digest = sha256(f"/packages/{path}".encode()).hexdigest()
            http.put(API + digest, json={"item_key": digest, "item_value": "1"})
            http.head(PUBLIC + path, status=410, headers=GONE)
            http.get(PUBLIC + path, status=410, headers=GONE)
            for variant in (path, path.replace("+", "%2B")):
                http.add("PURGE", PUBLIC + variant, json={"status": "ok"})
        yield http


def test_worker_with_provider_sdks(clients, edge):
    # The SDK simulator retains old B2 versions. Stubber checks every AWS
    # operation and its exact arguments, including the absence of VersionId.
    api = B2Api(
        InMemoryAccountInfo(), api_config=B2HttpApiConfig(_raw_api_class=RawSimulator)
    )
    api.authorize_account("production", *api.session.raw_api.create_account())
    cache = api.create_bucket("cache-example", "allPrivate")
    for path in PATHS:
        cache.upload_bytes(b"fixture", f"packages/{path}")
    archive = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="fixture",
        aws_secret_access_key="fixture",
    )
    worker = hosted(replace(clients, archive=archive, cache=cache))
    reviews = Mock()
    lease = uuid4()
    reviews.claim.return_value = RemovalClaim(lease, FILE, FILE)
    with Stubber(archive) as stub:
        for retry in (False, True):
            for check in (False, True):
                for path in PATHS:
                    params = {**BUCKET, "Key": f"packages/{path}"}
                    stub.add_response(
                        "get_bucket_versioning", {"Status": "Enabled"}, BUCKET
                    )
                    if retry or check:
                        stub.add_client_error(
                            "head_object",
                            "404",
                            http_status_code=404,
                            expected_params=params,
                        )
                    else:
                        stub.add_response("head_object", {"ETag": '"abc"'}, params)
                        stub.add_response(
                            "delete_object",
                            {"DeleteMarker": True},
                            {**params, "IfMatch": '"abc"'},
                        )
            job = uuid4()
            process_removal(job, reviews=reviews, hosting=worker)
            reviews.complete.assert_called_with(job, lease)
        stub.assert_no_pending_responses()
    for path in PATHS:
        versions = cache.list_file_versions(file_name=f"packages/{path}")
        assert [v.action for v in versions] == ["hide", "upload"]
    assert (
        clients.confirm.call_args_list
        == [call("deny", PATHS), call("purge", PATHS)] * 2
    )
    assert len(edge.calls) == 28
    for hit in edge.calls:
        request = hit.request
        assert hit.response.status_code in {200, 410}
        if request.method == "PUT":
            assert request.headers["Fastly-Key"] == "fixture-update"
            assert request.body == "item_value=1"
        elif request.method == "PURGE":
            assert request.headers["Fastly-Key"] == "fixture-purge"
            assert "Fastly-Soft-Purge" not in request.headers
        else:
            assert "Fastly-Key" not in request.headers
    assert (
        sum(hit.request.headers.get("Range") == "bytes=0-0" for hit in edge.calls) == 4
    )


@pytest.mark.parametrize(
    "change",
    [
        {"host": "files.example.invalid@other.invalid"},
        {"dictionary_id": "../other"},
        {"service_id": "other/"},
        {"archive_owner": ""},
        {"dictionary_token": ""},
        {"purge_token": ""},
    ],
)
def test_configuration(clients, change):
    assert "fixture-update" not in repr(clients)
    with pytest.raises(ValueError, match="Invalid file hosting configuration"):
        hosted(replace(clients, **change))


def test_scope(clients, edge):
    worker = hosted(clients)
    for paths in (("../anything", "../anything.metadata"), (FILE.path, FILE.path)):
        with pytest.raises(ValueError, match="Invalid file withdrawal scope"):
            worker.deny(paths)
    with pytest.raises(ValueError, match="Outside approved scope"):
        worker.remove("archive", FILE.path)
    worker.deny(PATHS)
    with pytest.raises(ValueError, match="Outside approved scope"):
        worker.remove("cache", FILE.path + ".asc")
    with pytest.raises(ValueError, match="Outside approved scope"):
        worker.purge(PATHS[::-1])
    with pytest.raises(ValueError, match="Outside approved scope"):
        worker.status(FILE.path, method="POST", byte_range=None)


@pytest.mark.parametrize(
    ("method", "args", "error"),
    [
        ("PUT", {"status": 403}, RemovalPendingError),
        ("PUT", {"json": {"item_key": "unknown"}}, RemovalPendingError),
        ("HEAD", {"status": 410}, RemovalPendingError),
        ("HEAD", {"status": 200}, RemovalPendingError),
        ("HEAD", {"status": 302, "headers": {"Location": PUBLIC}}, RemovalPendingError),
        ("HEAD", {"body": requests.Timeout()}, requests.Timeout),
        ("PURGE", {"json": {"status": "error"}}, RemovalPendingError),
        ("GET", {"status": 206}, RemovalPendingError),
    ],
)
def test_edge_uncertainty(clients, edge, method, args, error):
    address = PUBLIC + FILE.path
    if method == "PUT":
        address = API + sha256(f"/packages/{FILE.path}".encode()).hexdigest()
    edge.replace(method, address, **args)
    clients.archive.get_bucket_versioning.return_value = {"Status": "Enabled"}
    clients.archive.head_object.side_effect = ClientError(
        {"Error": {"Code": "404"}}, "HeadObject"
    )
    clients.cache.list_file_versions.return_value = []
    reviews = Mock()
    reviews.claim.return_value = RemovalClaim(uuid4(), FILE, FILE)
    with pytest.raises(error):
        process_removal(uuid4(), reviews=reviews, hosting=hosted(clients))
    reviews.complete.assert_not_called()
    if method in {"HEAD", "PUT"}:
        assert not clients.archive.mock_calls
        assert not clients.cache.mock_calls
        assert len(edge.calls) <= 3


def test_unconfirmed_propagation(clients, edge):
    clients.confirm.side_effect = [None, True, False]
    worker = hosted(clients)
    with pytest.raises(RemovalPendingError):
        worker.deny(PATHS)
    with pytest.raises(ValueError, match="Outside approved scope"):
        worker.remove("archive", FILE.path)
    worker.deny(PATHS)
    with pytest.raises(RemovalPendingError):
        worker.purge(PATHS)


def test_archive_safeguards(clients, edge):
    worker = hosted(clients)
    worker.deny(PATHS)
    archive = clients.archive
    archive.get_bucket_versioning.return_value = {"Status": "Suspended"}
    with pytest.raises(RemovalPendingError):
        worker.remove("archive", FILE.path)
    archive.get_bucket_versioning.return_value = {"Status": "Enabled"}
    archive.head_object.return_value = {}
    with pytest.raises(RemovalPendingError):
        worker.remove("archive", FILE.path)
    archive.head_object.side_effect = ClientError(
        {"Error": {"Code": "403"}}, "HeadObject"
    )
    with pytest.raises(ClientError):
        worker.absent("archive", FILE.path)
    archive.delete_object.assert_not_called()
    archive.head_object.side_effect = None
    archive.head_object.return_value = {"ETag": '"abc"'}
    archive.delete_object.return_value = {}
    with pytest.raises(RemovalPendingError):
        worker.remove("archive", FILE.path)
    assert not worker.absent("archive", FILE.path)


def test_cache_safeguards(clients, edge):
    worker = hosted(clients)
    worker.deny(PATHS)
    latest = Mock(file_name=f"packages/{FILE.path}", action="start")
    clients.cache.list_file_versions.return_value = [latest]
    with pytest.raises(RemovalPendingError):
        worker.remove("cache", FILE.path)
    clients.cache.hide_file.assert_not_called()
    latest.action = "upload"
    clients.cache.hide_file.return_value = latest
    with pytest.raises(RemovalPendingError):
        worker.remove("cache", FILE.path)
    assert not worker.absent("cache", FILE.path)
