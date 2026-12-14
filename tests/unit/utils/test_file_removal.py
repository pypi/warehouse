# SPDX-License-Identifier: Apache-2.0

import base64
import hashlib
import io
import zipfile

from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from warehouse.utils.file_removal import (
    DistributionFile,
    RemovalClaim,
    RemovalPendingError,
    process_removal,
)


def wheel(name, version, *, project_id=None):
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode()
    info = f"{name}-{version}.dist-info"
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        entries = {
            f"{info}/METADATA": metadata,
            f"{info}/WHEEL": (
                b"Wheel-Version: 1.0\nGenerator: test\n"
                b"Root-Is-Purelib: true\nTag: py3-none-any\n"
            ),
        }
        records = []
        for path, content in entries.items():
            archive.writestr(path, content)
            digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest())
            records.append(
                f"{path},sha256={digest.decode().rstrip('=')},{len(content)}\n"
            )
        records.append(f"{info}/RECORD,,\n")
        archive.writestr(f"{info}/RECORD", "".join(records))
    data = stream.getvalue()
    file = DistributionFile(
        project_id=project_id or uuid4(),
        file_id=uuid4(),
        filename=f"{name}-{version}-py3-none-any.whl",
        blake2_256_digest=hashlib.blake2b(data, digest_size=32).hexdigest(),
    )
    return file, {file.path: data, file.path + ".metadata": metadata}


class Hosting:
    """Simulate a warm edge, a storage cache and an archive fallback."""

    def __init__(self, objects):
        self.edge = objects.copy()
        self.cache = objects.copy()
        self.archive = objects.copy()
        self.denied = set()

    def deny(self, paths):
        self.denied.update(paths)

    def remove(self, store, path):
        assert path in self.denied
        origin = {"cache": self.cache, "archive": self.archive}[store]
        origin.pop(path, None)

    def purge(self, paths):
        for path in paths:
            self.edge.pop(path, None)

    def absent(self, store, path):
        return path not in {"cache": self.cache, "archive": self.archive}[store]

    def read(self, path, *, method="GET", byte_range=None):
        if path in self.denied:
            return 410, b""
        for layer in (self.edge, self.cache, self.archive):
            if path in layer:
                body = layer[path]
                if byte_range == "bytes=0-0":
                    return 206, body[:1]
                return 200, b"" if method == "HEAD" else body
        return 404, b""

    def status(self, path, *, method, byte_range):
        return self.read(path, method=method, byte_range=byte_range)[0]


@pytest.fixture
def target():
    return wheel("example", "1.0")


def approved(file):
    reviews = Mock()
    reviews.claim.return_value = RemovalClaim(uuid4(), file, file)
    return reviews


@pytest.mark.parametrize("source", ["edge", "cache", "archive"])
def test_remove_only_approved_distribution(target, source):
    file, old = target
    _, replacement = wheel("example", "1.1", project_id=file.project_id)
    _, unrelated = wheel("other", "1.0")
    keep = replacement | unrelated
    hosting = Hosting(old | keep)
    assert hosting.read("missing") == (404, b"")
    if source != "edge":
        hosting.edge.clear()
    if source == "archive":
        hosting.cache.clear()
    for path, data in old.items():
        assert hosting.read(path) == (200, data)
        assert hosting.read(path, byte_range="bytes=0-0") == (206, data[:1])

    request_id = uuid4()
    reviews = approved(file)
    process_removal(request_id, reviews=reviews, hosting=hosting)

    reviews.claim.assert_called_once_with(request_id)
    reviews.complete.assert_called_once_with(
        request_id, reviews.claim.return_value.lease_id
    )
    assert hosting.denied == set(old)
    for path in old:
        assert all(path not in layer for layer in (hosting.cache, hosting.archive))
        assert path not in hosting.edge
        assert hosting.read(path) == (410, b"")
        assert hosting.read(path, byte_range="bytes=0-0") == (410, b"")
    for path, data in keep.items():
        assert hosting.read(path) == (200, data)

    # A late cache write must not reopen the withdrawn URL.
    hosting.edge.update(old)
    assert hosting.read(file.path) == (410, b"")


def test_no_claim_has_no_side_effects():
    reviews = Mock()
    reviews.claim.return_value = None
    hosting = Mock()
    process_removal(uuid4(), reviews=reviews, hosting=hosting)
    assert not hosting.mock_calls
    reviews.complete.assert_not_called()


def test_forklift_path_and_absent_sidecar(target):
    file = replace(
        target[0], filename="example-1.0.tar.gz", blake2_256_digest="abcd" + "0" * 60
    )
    reviews = approved(file)
    hosting = Mock()
    hosting.absent.return_value = True
    hosting.status.return_value = 404
    process_removal(uuid4(), reviews=reviews, hosting=hosting)
    path = "ab/cd/" + "0" * 60 + "/example-1.0.tar.gz"
    hosting.deny.assert_called_once_with((path, path + ".metadata"))
    hosting.purge.assert_called_once_with((path, path + ".metadata"))
    reviews.complete.assert_called_once()


@pytest.mark.parametrize(
    "change",
    [
        {"filename": "../example.whl"},
        {"filename": "example%2Fname.whl"},
        {"filename": "example.whl.metadata"},
        {"filename": "example.whl?key"},
        {"blake2_256_digest": "0" * 63},
        {"blake2_256_digest": "z" * 64},
    ],
)
def test_invalid_scope_cannot_reach_hosting(target, change):
    reviews = approved(replace(target[0], **change))
    hosting = Mock()
    with pytest.raises(ValueError, match="distribution"):
        process_removal(uuid4(), reviews=reviews, hosting=hosting)
    assert not hosting.mock_calls
    reviews.complete.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"project_id": uuid4()},
        {"file_id": uuid4()},
        {"filename": "other-1.0.tar.gz"},
        {"blake2_256_digest": "0" * 64},
    ],
)
def test_changed_identity_requires_new_review(target, change):
    file, _ = target
    reviews = Mock()
    reviews.claim.return_value = RemovalClaim(uuid4(), replace(file, **change), file)
    hosting = Mock()
    with pytest.raises(ValueError, match="scope"):
        process_removal(uuid4(), reviews=reviews, hosting=hosting)
    assert not hosting.mock_calls
    reviews.complete.assert_not_called()


def test_block_must_succeed_before_any_removal(target):
    file, _ = target
    reviews = approved(file)
    hosting = Mock()
    hosting.deny.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        process_removal(uuid4(), reviews=reviews, hosting=hosting)
    hosting.remove.assert_not_called()
    hosting.purge.assert_not_called()
    reviews.complete.assert_not_called()


def test_source_archive_without_metadata_is_retryable(target, monkeypatch):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("example-1.0/PKG-INFO", "Name: example\nVersion: 1.0\n")
    data = stream.getvalue()
    digest = hashlib.blake2b(data, digest_size=32).hexdigest()
    file = replace(target[0], filename="example-1.0.zip", blake2_256_digest=digest)
    hosting = Hosting({file.path: data})
    reviews = approved(file)
    request_id = uuid4()
    with monkeypatch.context() as patch:
        patch.setattr(hosting, "purge", Mock(side_effect=TimeoutError))
        with pytest.raises(TimeoutError):
            process_removal(request_id, reviews=reviews, hosting=hosting)
    reviews.complete.assert_not_called()
    assert file.path in hosting.edge
    assert hosting.read(file.path) == (410, b"")
    reviews.claim.return_value = RemovalClaim(uuid4(), file, file)
    process_removal(request_id, reviews=reviews, hosting=hosting)
    assert not hosting.edge
    reviews.complete.assert_called_once_with(
        request_id, reviews.claim.return_value.lease_id
    )


@pytest.mark.parametrize("store", ["cache", "archive"])
def test_denial_cannot_mask_failed_storage_removal(target, store, monkeypatch):
    file, old = target
    reviews = approved(file)
    hosting = Hosting(old)
    remove = hosting.remove

    def skip_one(origin, path):
        if (origin, path) != (store, file.path + ".metadata"):
            remove(origin, path)

    monkeypatch.setattr(hosting, "remove", skip_one)
    with pytest.raises(RemovalPendingError, match="storage"):
        process_removal(uuid4(), reviews=reviews, hosting=hosting)
    reviews.complete.assert_not_called()


@pytest.mark.parametrize(
    ("method", "byte_range", "status"),
    [
        ("HEAD", None, 200),
        ("GET", None, 302),
        ("GET", "bytes=0-0", 206),
        ("GET", None, 503),
        ("GET", None, 403),
    ],
)
def test_unconfirmed_public_removal_stays_pending(target, method, byte_range, status):
    file, _ = target
    reviews = approved(file)
    hosting = Mock()
    hosting.absent.return_value = True

    def probe(path, **kwargs):
        if path == file.path + ".metadata" and kwargs == {
            "method": method,
            "byte_range": byte_range,
        }:
            return status
        return 404

    hosting.status.side_effect = probe
    with pytest.raises(RemovalPendingError, match="public"):
        process_removal(uuid4(), reviews=reviews, hosting=hosting)
    reviews.complete.assert_not_called()
