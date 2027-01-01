# SPDX-License-Identifier: Apache-2.0

import base64
import builtins
import datetime as dt
import gzip
import hashlib
import io
import json
import re
import struct
import tarfile
import tempfile
import zipfile
import zlib

from collections.abc import Callable
from contextlib import ExitStack
from textwrap import dedent
from typing import Literal
from unittest import mock

import psycopg
import pytest

from pypi_attestations import Attestation, Envelope, VerificationMaterial
from pyramid.httpexceptions import HTTPBadRequest, HTTPForbidden, HTTPTooManyRequests
from sqlalchemy import and_, event, exists, func, select
from sqlalchemy.orm import joinedload
from trove_classifiers import classifiers
from webob.compat import cgi_FieldStorage
from webob.multidict import MultiDict

import warehouse.constants

from warehouse.accounts.utils import UserContext
from warehouse.attestations.interfaces import IIntegrityService
from warehouse.classifiers.models import Classifier
from warehouse.constants import MAX_FILESIZE, MAX_PROJECT_SIZE
from warehouse.events.models import HasEvents
from warehouse.events.tags import EventTag
from warehouse.forklift import legacy, metadata
from warehouse.macaroons import IMacaroonService, caveats
from warehouse.metrics import IMetricsService
from warehouse.metrics.services import NullMetrics
from warehouse.oidc.interfaces import SignedClaims
from warehouse.oidc.utils import PublisherTokenContext
from warehouse.organizations.interfaces import IOrganizationService
from warehouse.organizations.models import OrganizationRoleType
from warehouse.packaging.interfaces import IFileStorage, IProjectService
from warehouse.packaging.models import (
    Dependency,
    DependencyKind,
    File,
    Filename,
    JournalEntry,
    Project,
    ProjectMacaroonWarningAssociation,
    Release,
    Role,
)
from warehouse.packaging.services import LocalArchiveFileStorage
from warehouse.packaging.tasks import sync_file_to_cache, update_bigquery_release_files
from warehouse.rate_limiting import DummyRateLimiter
from warehouse.utils.scanner import YaraMatch

from ...common.db.accounts import EmailFactory, UserFactory
from ...common.db.classifiers import ClassifierFactory
from ...common.db.macaroons import MacaroonFactory
from ...common.db.oidc import GitHubPublisherFactory
from ...common.db.organizations import (
    OrganizationFactory,
    OrganizationNameCatalogFactory,
    OrganizationProjectFactory,
    OrganizationRoleFactory,
    OrganizationStripeSubscriptionFactory,
)
from ...common.db.packaging import (
    FileFactory,
    ProjectFactory,
    ReleaseFactory,
    RoleFactory,
)


def _get_tar_testdata(compression_type="", *, tar_format=tarfile.DEFAULT_FORMAT):
    temp_f = io.BytesIO()
    with tarfile.open(
        fileobj=temp_f, mode=f"w:{compression_type}", format=tar_format
    ) as tar:
        # An empty regular file; adding /dev/null would store a character device.
        tar.addfile(tarfile.TarInfo("fake_package-1.0/PKG-INFO"), io.BytesIO())
        tar.add("/dev/null", arcname="fake_package-1.0/LICENSE.MIT")
        tar.add("/dev/null", arcname="fake_package-1.0/LICENSE.APACHE")
    return temp_f.getvalue()


def _get_zip_sdist_testdata():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("fake_package-1.0/PKG-INFO", b"metadata")
        archive.comment = b"archive comment"
    return buf.getvalue()


def _get_whl_testdata(name="fake_package", version="1.0"):
    temp_f = io.BytesIO()
    with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
        zfp.writestr(f"{name}-{version}.dist-info/METADATA", "Fake metadata")
        zfp.writestr(f"{name}-{version}.dist-info/licenses/LICENSE.MIT", "Fake License")
        zfp.writestr(
            f"{name}-{version}.dist-info/licenses/LICENSE.APACHE", "Fake License"
        )
        zfp.writestr(
            f"{name}-{version}.dist-info/RECORD",
            dedent(
                f"""\
                {name}-{version}.dist-info/METADATA,
                {name}-{version}.dist-info/licenses/LICENSE.MIT,
                {name}-{version}.dist-info/licenses/LICENSE.APACHE,
                {name}-{version}.dist-info/RECORD,
                """,
            ),
        )
    return temp_f.getvalue()


def _storage_hash(data):
    return hashlib.blake2b(data, digest_size=256 // 8).hexdigest()


def _corrupt_zip_member(
    path: str, member: str, *, mode: Literal["crc", "deflate"]
) -> None:
    """
    Damage one member of a ZIP archive on disk, leaving the framing intact:
    either its stored CRC-32 or its compressed bytes.
    """
    with open(path, "rb") as fp:
        data = bytearray(fp.read())
    with zipfile.ZipFile(path) as zfp:
        info = zfp.getinfo(member)
        central_directory = zfp.start_dir

    if mode == "crc":
        # The 46-byte central directory header precedes the filename.
        entry = data.index(member.encode(), central_directory) - 46
        data[entry + 16 : entry + 20] = struct.pack("<I", info.CRC ^ 0xFFFFFFFF)
    else:
        # The 30-byte local file header, filename and extra field precede the data.
        header = info.header_offset
        name_len, extra_len = struct.unpack("<HH", data[header + 26 : header + 30])
        start = header + 30 + name_len + extra_len
        data[start : start + info.compress_size] = b"\xff" * info.compress_size

    with open(path, "wb") as fp:
        fp.write(data)


_TAR_GZ_PKG_TESTDATA = _get_tar_testdata("gz")
_TAR_GZ_PKG_MD5 = hashlib.md5(_TAR_GZ_PKG_TESTDATA).hexdigest()
_TAR_GZ_PKG_SHA256 = hashlib.sha256(_TAR_GZ_PKG_TESTDATA).hexdigest()
_TAR_GZ_PKG_STORAGE_HASH = _storage_hash(_TAR_GZ_PKG_TESTDATA)
_GNU_TAR_GZ_PKG_TESTDATA = _get_tar_testdata("gz", tar_format=tarfile.GNU_FORMAT)

_TAR_BZ2_PKG_TESTDATA = _get_tar_testdata("bz2")
_TAR_BZ2_PKG_MD5 = hashlib.md5(_TAR_BZ2_PKG_TESTDATA).hexdigest()
_TAR_BZ2_PKG_SHA256 = hashlib.sha256(_TAR_BZ2_PKG_TESTDATA).hexdigest()
_TAR_BZ2_PKG_STORAGE_HASH = _storage_hash(_TAR_BZ2_PKG_TESTDATA)


def test_construct_dependencies():
    types = {
        "requires": DependencyKind.requires,
        "provides": DependencyKind.provides,
        "requires_dist": DependencyKind.requires_dist,
    }

    meta = metadata.Metadata.from_raw(
        {
            "requires": ["foo (>1)"],
            "provides": ["bar (>2)"],
            "requires_dist": ["spam (>3)"],
        },
        validate=False,
    )

    for dep in legacy._construct_dependencies(meta, types):
        assert isinstance(dep, Dependency)

        if dep.kind == DependencyKind.requires:
            assert dep.specifier == "foo (>1)"
        elif dep.kind == DependencyKind.provides:
            assert dep.specifier == "bar (>2)"
        elif dep.kind == DependencyKind.requires_dist:
            assert dep.specifier == "spam>3"
        else:
            pytest.fail("Unknown type of specifier")


@pytest.mark.parametrize(
    ("versions", "expected"),
    [
        (["1.0", "2.0", "3.0"], ["1.0", "2.0", "3.0"]),
        (["1.0", "3.0", "2.0"], ["1.0", "2.0", "3.0"]),
    ],
)
def test_sort_releases(db_request, versions, expected):
    project = ProjectFactory.create()
    releases = [
        ReleaseFactory.create(project=project, version=v, _pypi_ordering=i)
        for i, v in enumerate(versions)
    ]

    legacy._sort_releases(db_request, project)

    assert [
        r.version for r in sorted(releases, key=lambda r: r._pypi_ordering)
    ] == expected


def _store_asserting(filebody: bytes) -> Callable[..., None]:
    """A ``storage.store`` side effect asserting the bytes handed to storage."""

    def store(path, file_path, *, meta=None):
        expected = b"Fake metadata" if file_path.endswith(".metadata") else filebody
        with open(file_path, "rb") as fp:
            assert fp.read() == expected

    return store


def _content_field(
    *, file: io.BytesIO, filename: str | None = None, type: str | None = None
) -> cgi_FieldStorage:
    """Build the uploaded file field standing in for a parsed multipart part.

    ``webob.compat.cgi_FieldStorage`` is the exact class WebOb hands
    ``file_upload``. It is a ``cgi.FieldStorage`` subclass, so the
    ``isinstance`` check in ``forklift.decorators.sanitize`` still sees a
    match, and it replaces ``cgi``'s ``__repr__``, which renders ``value`` and
    so reads the whole upload body.

    The explicit ``environ`` matters: a bare constructor falls back to parsing
    ``sys.argv[1]``, which under pytest is the command line. That query-string
    parse leaves ``list`` at ``[]``; a real file part has ``list`` of ``None``,
    so a stand-in left at ``[]`` is falsy and zero-length where a real upload
    raises ``TypeError``.
    """
    field = cgi_FieldStorage(environ={"QUERY_STRING": ""})
    field.filename = filename
    field.file = file
    field.type = type
    field.list = None
    return field


@pytest.fixture
def storage_service(mocker):
    """An ``IFileStorage`` stand-in with the real archive storage's signatures."""
    return mocker.create_autospec(LocalArchiveFileStorage, instance=True)


@pytest.fixture
def non_pax_email(mocker):
    return mocker.patch.object(legacy, "send_non_pax_sdist_email", autospec=True)


class TestCloseUploadTempfiles:
    def test_closes_content_file_and_body_file(self, pyramid_request, mocker):
        content = _content_field(file=io.BytesIO())
        body_file = io.BytesIO()
        content_close = mocker.spy(content.file, "close")
        body_close = mocker.spy(body_file, "close")
        pyramid_request.POST = {"content": content}
        pyramid_request.body_file_raw = body_file

        legacy._close_upload_tempfiles(pyramid_request)

        content_close.assert_called_once_with()
        body_close.assert_called_once_with()
        assert content.file.closed
        assert body_file.closed

    def test_no_content_field(self, pyramid_request, mocker):
        body_file = io.BytesIO()
        body_close = mocker.spy(body_file, "close")
        pyramid_request.POST = {}
        pyramid_request.body_file_raw = body_file

        legacy._close_upload_tempfiles(pyramid_request)

        body_close.assert_called_once_with()
        assert body_file.closed

    def test_skips_already_closed_body_file(self, pyramid_request, mocker):
        body_file = io.BytesIO()
        body_file.close()
        close = mocker.spy(body_file, "close")
        pyramid_request.POST = {}
        pyramid_request.body_file_raw = body_file

        legacy._close_upload_tempfiles(pyramid_request)

        close.assert_not_called()

    @staticmethod
    def _consumed_upload(pyramid_request, attempt):
        """Put a fully-read upload on the request at the given retry attempt."""
        content = _content_field(file=io.BytesIO(b"dist"))
        content.file.read()
        pyramid_request.POST = {"content": content}
        pyramid_request.body_file_raw = io.BytesIO()
        pyramid_request.environ.update({"retry.attempt": attempt, "retry.attempts": 3})
        return content.file, pyramid_request.body_file_raw

    def test_rewinds_instead_of_closing_when_attempt_will_be_retried(
        self, pyramid_request
    ):
        upload, body_file = self._consumed_upload(pyramid_request, attempt=0)

        try:
            raise psycopg.IntegrityError
        except psycopg.IntegrityError:
            legacy._close_upload_tempfiles(pyramid_request)

        assert not upload.closed
        assert upload.tell() == 0
        assert not body_file.closed

    def test_rewinds_when_squashed_retryable_error_will_be_retried(
        self, pyramid_request
    ):
        # An exception view rendered the error, so it's on request.exception.
        upload, body_file = self._consumed_upload(pyramid_request, attempt=0)
        pyramid_request.exception = psycopg.IntegrityError()

        legacy._close_upload_tempfiles(pyramid_request)

        assert not upload.closed
        assert upload.tell() == 0
        assert not body_file.closed

    def test_retry_without_content_field(self, pyramid_request):
        pyramid_request.POST = {}
        pyramid_request.body_file_raw = io.BytesIO()
        pyramid_request.environ.update({"retry.attempt": 0, "retry.attempts": 3})

        try:
            raise psycopg.IntegrityError
        except psycopg.IntegrityError:
            legacy._close_upload_tempfiles(pyramid_request)

        assert not pyramid_request.body_file_raw.closed

    def test_closes_when_error_is_not_retryable(self, pyramid_request):
        upload, body_file = self._consumed_upload(pyramid_request, attempt=0)

        try:
            raise HTTPBadRequest
        except HTTPBadRequest:
            legacy._close_upload_tempfiles(pyramid_request)

        assert upload.closed
        assert body_file.closed

    def test_closes_when_squashed_error_is_not_retryable(self, pyramid_request):
        upload, body_file = self._consumed_upload(pyramid_request, attempt=0)
        pyramid_request.exception = HTTPBadRequest()

        legacy._close_upload_tempfiles(pyramid_request)

        assert upload.closed
        assert body_file.closed

    def test_closes_on_last_attempt_even_if_error_is_retryable(self, pyramid_request):
        upload, body_file = self._consumed_upload(pyramid_request, attempt=2)

        try:
            raise psycopg.IntegrityError
        except psycopg.IntegrityError:
            legacy._close_upload_tempfiles(pyramid_request)

        assert upload.closed
        assert body_file.closed


class TestFileValidation:
    def test_open_dist_file_rejects_unsupported_extension(self):
        with pytest.raises(ValueError, match="Unsupported distribution file"):
            legacy._open_dist_file("test.exe", ExitStack())

    def test_bails_with_invalid_zipfile(self, tmpdir):
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))

        with open(f, "wb") as fp:
            fp.write(b"this isn't a valid zip file")

        assert legacy._is_valid_dist_file(f, "bdist_wheel", NullMetrics()) == (
            False,
            "File is not a zipfile",
        )

    @pytest.mark.parametrize("filename", ["test.tar.gz"])
    def test_bails_with_invalid_tarfile(self, tmpdir, filename):
        fake_tar = str(tmpdir.join(filename))

        with open(fake_tar, "wb") as fp:
            fp.write(b"Definitely not a valid tar file.")

        assert legacy._is_valid_dist_file(fake_tar, "sdist", NullMetrics()) == (
            False,
            "File is not a tarfile",
        )

    @pytest.mark.parametrize("filename", ["test.tar.gz"])
    def test_bails_with_valid_tarfile_that_raises_exception(self, tmpdir, filename):
        fake_tar = str(tmpdir.join(filename))

        # Create a tarfile in memory
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            # Add a file with valid content
            file_content = b"Hello, World!"
            tarinfo = tarfile.TarInfo(name="example.txt")
            tarinfo.size = len(file_content)
            tar.addfile(tarinfo, io.BytesIO(file_content))

        # Get the tar data
        tar_data = buffer.getvalue()

        # Corrupt the tar file by truncating it
        corrupted_tar_data = tar_data[:-10]  # Remove last 10 bytes

        # Save the corrupted tar data to a file
        with open(fake_tar, "wb") as f:
            f.write(corrupted_tar_data)

        # This should pass
        assert tarfile.is_tarfile(fake_tar)

        # This should fail
        assert legacy._is_valid_dist_file(fake_tar, "sdist", NullMetrics()) == (
            False,
            "Unable to read gzip-compressed tar archive",
        )

    def test_bails_with_tarfile_that_raises_zlib_error(self, tmpdir):
        fake_tar = str(tmpdir.join("test.tar.gz"))

        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            file_content = b"x"
            tarinfo = tarfile.TarInfo(name="package/data")
            tarinfo.size = len(file_content)
            tar.addfile(tarinfo, io.BytesIO(file_content))

        valid_gzip_member = gzip.compress(
            buffer.getvalue()[: tarfile.BLOCKSIZE], mtime=0
        )
        # 0x07 starts a final DEFLATE block with the reserved block type.
        invalid_gzip_member = bytes.fromhex("1f8b080000000000000307")
        with open(fake_tar, "wb") as fp:
            fp.write(valid_gzip_member + invalid_gzip_member)

        assert tarfile.is_tarfile(fake_tar)
        with (
            pytest.raises(zlib.error) as exc_info,
            tarfile.open(fake_tar, "r:gz") as archive,
        ):
            archive.getnames()
        assert str(exc_info.value) == (
            "Error -3 while decompressing data: invalid block type"
        )

        assert legacy._is_valid_dist_file(fake_tar, "sdist", NullMetrics()) == (
            False,
            "Unable to read gzip-compressed tar archive",
        )

    @pytest.mark.parametrize("compression", ["gz"])
    def test_tarfile_validation_invalid(self, tmpdir, compression):
        file_extension = f".{compression}" if compression else ""
        tar_fn = str(tmpdir.join(f"test.tar{file_extension}"))
        data_file = str(tmpdir.join("dummy_data"))

        with open(data_file, "wb") as fp:
            fp.write(b"Dummy data file.")

        with tarfile.open(tar_fn, f"w:{compression}") as tar:
            tar.add(data_file, arcname="package/__init__.py")
            tar.add(data_file, arcname="package/module.py")

        assert legacy._is_valid_dist_file(tar_fn, "sdist", NullMetrics()) == (
            False,
            "PKG-INFO not found at package/PKG-INFO",
        )

    @pytest.mark.parametrize("compression", ["gz"])
    def test_tarfile_validation_valid(self, tmpdir, compression):
        file_extension = f".{compression}" if compression else ""
        tar_fn = str(tmpdir.join(f"test.tar{file_extension}"))
        data_file = str(tmpdir.join("dummy_data"))

        with open(data_file, "wb") as fp:
            fp.write(b"Dummy data file.")

        with tarfile.open(tar_fn, f"w:{compression}") as tar:
            tar.add(data_file, arcname="package/module.py")
            tar.add(data_file, arcname="package/PKG-INFO")
            tar.add(data_file, arcname="package/data_file.txt")

        assert legacy._is_valid_dist_file(tar_fn, "sdist", NullMetrics()) == (
            True,
            None,
        )

    def test_zip_sdist_unsupported(self, tmp_path):
        filename = tmp_path / "test-1.0.zip"
        with zipfile.ZipFile(filename, "w") as archive:
            archive.writestr("test-1.0/PKG-INFO", b"this is the package info")

        assert legacy._is_valid_dist_file(str(filename), "sdist", NullMetrics()) == (
            False,
            "Unsupported distribution file extension",
        )

    def test_zipfile_supported_compression(self, tmpdir):
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))

        with zipfile.ZipFile(f, "w") as zfp:
            zfp.writestr("test-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0")
            zfp.writestr("1.txt", b"1", zipfile.ZIP_STORED)
            zfp.writestr("2.txt", b"2", zipfile.ZIP_DEFLATED)

        assert legacy._is_valid_dist_file(f, "bdist_wheel", NullMetrics()) == (
            True,
            None,
        )

    @pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
    def test_zipfile_unsupported_compression(self, tmpdir, method):
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))

        with zipfile.ZipFile(f, "w") as zfp:
            zfp.writestr("test-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0")
            zfp.writestr("data.txt", b"3", method)

        assert legacy._is_valid_dist_file(f, "bdist_wheel", NullMetrics()) == (
            False,
            "File does not use a supported compression type",
        )

    def test_zipfile_exceeds_compression_threshold(self, tmpdir):
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))

        with zipfile.ZipFile(f, "w") as zfp:
            zfp.writestr("test-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0")
            zfp.writestr(
                "1.dat", b"0" * 65 * warehouse.constants.ONE_MIB, zipfile.ZIP_DEFLATED
            )

        assert legacy._is_valid_dist_file(f, "bdist_wheel", NullMetrics()) == (
            False,
            "File exceeds compression ratio of 50",
        )

    def test_wheel_no_wheel_file(self, tmpdir):
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))

        with zipfile.ZipFile(f, "w") as zfp:
            zfp.writestr("something.txt", b"Just a placeholder file")

        assert legacy._is_valid_dist_file(f, "bdist_wheel", NullMetrics()) == (
            False,
            "WHEEL not found at test-1.0.dist-info/WHEEL",
        )

    @pytest.mark.parametrize(
        ("member", "mode", "message"),
        [
            (
                "test-1.0.dist-info/RECORD",
                "crc",
                "Archive member 'test-1.0.dist-info/RECORD' is corrupt",
            ),
            (
                "test-1.0.dist-info/METADATA",
                "crc",
                "Archive member 'test-1.0.dist-info/METADATA' is corrupt",
            ),
            (
                "test-1.0.dist-info/WHEEL",
                "crc",
                "Archive member 'test-1.0.dist-info/WHEEL' is corrupt",
            ),
            (
                "test-1.0.dist-info/RECORD",
                "deflate",
                "Archive member 'test-1.0.dist-info/RECORD' is corrupt",
            ),
            # Outside dist-info the scanner's read raises instead; no member name.
            ("pkg/code.py", "deflate", "Unable to read ZIP archive"),
        ],
    )
    def test_wheel_corrupt_member(self, tmpdir, metrics, member, mode, message):
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))

        with zipfile.ZipFile(f, "w", compression=zipfile.ZIP_DEFLATED) as zfp:
            zfp.writestr("pkg/code.py", b"print('hi')")
            zfp.writestr("test-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0")
            zfp.writestr("test-1.0.dist-info/METADATA", b"Metadata-Version: 2.4")
            zfp.writestr("test-1.0.dist-info/RECORD", b"test-1.0.dist-info/WHEEL,,")
        _corrupt_zip_member(f, member, mode=mode)

        assert legacy._is_valid_dist_file(f, "bdist_wheel", metrics) == (
            False,
            message,
        )
        if member.startswith("test-1.0.dist-info/"):
            metrics.increment.assert_called_once_with(
                "warehouse.upload.zipfile.policy_error",
                tags=["reason:corrupt-member"],
            )
        else:
            metrics.increment.assert_not_called()

    @pytest.mark.parametrize("comment", [b"", b"\xffarchive comment"])
    def test_wheel_archive_comment(self, tmpdir, metrics, comment):
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))

        with zipfile.ZipFile(f, "w") as zfp:
            zfp.writestr("data.bin", b"PK\x05\x06")
            zfp.writestr("test-1.0.dist-info/WHEEL", b"this is the package info")
            zfp.comment = comment

        assert legacy._is_valid_dist_file(f, "bdist_wheel", metrics) == (True, None)
        if comment:
            metrics.increment.assert_called_once_with(
                "warehouse.upload.zipfile.policy_error", tags=["reason:archive-comment"]
            )
        else:
            metrics.increment.assert_not_called()

    def test_invalid_wheel_filename(self, tmpdir):
        f = str(tmpdir.join("cheese.whl"))

        with zipfile.ZipFile(f, "w") as zfp:
            zfp.writestr("something.txt", b"Just a placeholder file")
            zfp.writestr("test-1.0.dist-info/WHEEL", b"this is the package info")

        assert legacy._is_valid_dist_file(f, "bdist_wheel", NullMetrics()) == (
            False,
            "Unable to parse name and version from wheel filename",
        )

    @pytest.mark.parametrize(
        "members",
        [(), ("package/PKG-INFO", "notpackage/test.txt")],
        ids=["empty", "multiple-roots"],
    )
    def test_incorrect_number_of_top_level_directories_sdist_tar(
        self, tmp_path, members
    ):
        tar_fn = str(tmp_path / "test.tar.gz")
        with tarfile.open(tar_fn, "w:gz") as tar:
            for name in members:
                tar.addfile(tarfile.TarInfo(name))

        assert legacy._is_valid_dist_file(tar_fn, "sdist", NullMetrics()) == (
            False,
            "Incorrect number of top-level directories in sdist",
        )

    def test_yara_match_in_wheel(self, tmpdir, monkeypatch, metrics):
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))
        with zipfile.ZipFile(f, "w") as zfp:
            zfp.writestr("test-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0")
            zfp.writestr("pkg/__init__.py", b"bad content")

        match = YaraMatch(
            rule="test_rule",
            member="pkg/__init__.py",
            message="Content not allowed.",
        )
        monkeypatch.setattr(
            "warehouse.utils.scanner.check_members", lambda *a, **kw: match
        )

        assert legacy._is_valid_dist_file(f, "bdist_wheel", metrics) == (
            False,
            "Content not allowed.",
        )
        metrics.increment.assert_called_once_with(
            "warehouse.upload.yara.match",
            tags=["rule:test_rule", "archive_type:zip"],
        )

    def test_yara_match_in_tarball(self, tmpdir, monkeypatch, metrics):
        tar_fn = str(tmpdir.join("test.tar.gz"))
        data_file = str(tmpdir.join("dummy_data"))
        with open(data_file, "wb") as fp:
            fp.write(b"bad content")
        with tarfile.open(tar_fn, "w:gz") as tar:
            tar.add(data_file, arcname="package/PKG-INFO")
            tar.add(data_file, arcname="package/__init__.py")

        match = YaraMatch(
            rule="test_rule",
            member="package/__init__.py",
            message="Content not allowed.",
        )
        monkeypatch.setattr(
            "warehouse.utils.scanner.check_members", lambda *a, **kw: match
        )

        assert legacy._is_valid_dist_file(tar_fn, "sdist", metrics) == (
            False,
            "Content not allowed.",
        )
        metrics.increment.assert_called_once_with(
            "warehouse.upload.yara.match",
            tags=["rule:test_rule", "archive_type:tar"],
        )

    @pytest.mark.parametrize(
        "tar_format",
        [
            pytest.param(tarfile.PAX_FORMAT, id="pax"),
            pytest.param(tarfile.GNU_FORMAT, id="gnu"),
        ],
    )
    @pytest.mark.parametrize("scan", [True, False], ids=["scan", "no-scan"])
    def test_sparse_member_in_tarball(self, tmpdir, tar_format, scan, mocker):
        tar_fn = str(tmpdir.join("test.tar.gz"))
        metrics = NullMetrics()
        increment = mocker.spy(metrics, "increment")
        with tarfile.open(tar_fn, "w:gz", format=tar_format) as tar:
            pkg_info = b"metadata"
            info = tarfile.TarInfo(name="package/PKG-INFO")
            info.size = len(pkg_info)
            tar.addfile(info, io.BytesIO(pkg_info))

            info = tarfile.TarInfo(name="package/sparse.dat")
            if tar_format == tarfile.PAX_FORMAT:
                info.size = 1
                info.pax_headers = {
                    "GNU.sparse.map": "0,1",
                    "GNU.sparse.size": "10",
                }
            else:
                info.type = tarfile.GNUTYPE_SPARSE
                info.size = 0
            tar.addfile(info, io.BytesIO(b"x"))

        assert legacy._is_valid_dist_file(
            tar_fn,
            "sdist",
            metrics,
            scan=scan,
        ) == (
            False,
            (
                "tar archive not accepted: Sparse members are not allowed. "
                "See https://docs.pypi.org/archives for more information"
            ),
        )
        metric = mock.call(
            "warehouse.upload.tarfile.policy_error",
            tags=["reason:sparse-member"],
        )
        assert metric in increment.call_args_list

    @pytest.mark.parametrize(
        ("member_format", "gnu_headers", "warning"),
        [
            (tarfile.GNU_FORMAT, 2, legacy._ArchiveWarning.GNU_TAR),
            (tarfile.USTAR_FORMAT, 0, None),
        ],
        ids=["gnu", "ustar"],
    )
    def test_mixed_tar_headers(
        self, tmp_path, metrics, member_format, gnu_headers, warning
    ):
        tar_fn = str(tmp_path / "test.tar.gz")
        with tarfile.open(tar_fn, "w:gz", format=tarfile.PAX_FORMAT) as tar:
            tar.addfile(tarfile.TarInfo("package/PKG-INFO"))
            tar.format = member_format
            tar.addfile(tarfile.TarInfo("package/module.py"))
            tar.addfile(tarfile.TarInfo("package/data"))
            tar.format = tarfile.PAX_FORMAT
            tar.addfile(tarfile.TarInfo("package/LICENSE"))

        assert legacy._is_valid_dist_file(tar_fn, "sdist", metrics, scan=False) == (
            True,
            warning,
        )
        gnu_header = mock.call(
            "warehouse.upload.tarfile.policy_error", tags=["reason:gnu-header"]
        )
        assert metrics.increment.call_args_list == [gnu_header] * gnu_headers

    def test_contiguous_member_in_tarball(self, tmp_path, metrics):
        tar_fn = str(tmp_path / "test.tar.gz")
        with tarfile.open(tar_fn, "w:gz", format=tarfile.PAX_FORMAT) as tar:
            tar.addfile(tarfile.TarInfo("package/PKG-INFO"))
            info = tarfile.TarInfo("package/contiguous.dat")
            info.type = tarfile.CONTTYPE
            tar.addfile(info)

        assert legacy._is_valid_dist_file(tar_fn, "sdist", metrics) == (
            False,
            (
                "tar archive not accepted: Contiguous members are not allowed. "
                "See https://docs.pypi.org/archives"
                "#contiguous-members-are-not-allowed for more information"
            ),
        )
        metrics.increment.assert_called_once_with(
            "warehouse.upload.tarfile.policy_error",
            tags=["reason:contiguous-member"],
        )

    def test_invalid_tar_identity(self, tmp_path, mocker):
        tar_fn = tmp_path / "test.tar.gz"
        metrics = NullMetrics()
        increment = mocker.spy(metrics, "increment")

        sink = io.BytesIO()
        with tarfile.open(fileobj=sink, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            pkg_info = b"metadata"
            info = tarfile.TarInfo(name="package/PKG-INFO")
            info.size = len(pkg_info)
            tar.addfile(info, io.BytesIO(pkg_info))

        # tarfile cannot write V7 headers, so clear the UStar magic and version.
        raw = sink.getbuffer()
        raw[257:265] = b"\x00" * 8
        # The tar checksum counts its own field as eight spaces.
        raw[148:156] = b" " * 8
        checksum = sum(raw[: tarfile.BLOCKSIZE])
        raw[148:156] = f"{checksum:06o}\0 ".encode("ascii")
        tar_fn.write_bytes(gzip.compress(raw))

        assert legacy._is_valid_dist_file(
            str(tar_fn),
            "sdist",
            metrics,
            scan=False,
        ) == (
            False,
            (
                "tar archive not accepted: must be pax. "
                "See https://docs.pypi.org/archives"
                "#source-distributions-must-be-in-pax-format for more information"
            ),
        )
        metric = mock.call(
            "warehouse.upload.tarfile.policy_error",
            tags=["reason:unknown-header"],
        )
        assert metric in increment.call_args_list

    def test_scan_disabled_skips_yara_in_wheel(self, tmpdir, monkeypatch):
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))
        with zipfile.ZipFile(f, "w") as zfp:
            zfp.writestr("test-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0")
            zfp.writestr("pkg/__init__.py", b"bad content")

        # check_members would match, but scan=False skips it entirely.
        monkeypatch.setattr(
            "warehouse.utils.scanner.check_members",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not scan")),
        )

        assert legacy._is_valid_dist_file(
            f, "bdist_wheel", NullMetrics(), scan=False
        ) == (
            True,
            None,
        )

    def test_scan_disabled_skips_yara_in_tarball(self, tmpdir, monkeypatch):
        tar_fn = str(tmpdir.join("test.tar.gz"))
        data_file = str(tmpdir.join("dummy_data"))
        with open(data_file, "wb") as fp:
            fp.write(b"bad content")
        with tarfile.open(tar_fn, "w:gz") as tar:
            tar.add(data_file, arcname="package/PKG-INFO")
            tar.add(data_file, arcname="package/__init__.py")

        monkeypatch.setattr(
            "warehouse.utils.scanner.check_members",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not scan")),
        )

        assert legacy._is_valid_dist_file(
            tar_fn, "sdist", NullMetrics(), scan=False
        ) == (
            True,
            None,
        )

    @pytest.mark.parametrize(
        "alias",
        [
            pytest.param("test-1.0.dist-info/./METADATA", id="dot"),
            pytest.param(
                "test-1.0.dist-info/../test-1.0.dist-info/METADATA", id="dotdot"
            ),
            pytest.param("test-1.0.dist-info//METADATA", id="double-slash"),
            pytest.param("/test-1.0.dist-info/METADATA", id="absolute"),
        ],
    )
    def test_wheel_non_canonical_member_path(self, tmpdir, alias):
        """
        Installers normalize member paths, so an alias of METADATA would
        replace the entry Warehouse validated.
        """
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))

        with zipfile.ZipFile(f, "w") as zfp:
            zfp.writestr("test-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0")
            zfp.writestr("test-1.0.dist-info/METADATA", b"clean")
            zfp.writestr(alias, b"evil")

        assert legacy._is_valid_dist_file(f, "bdist_wheel", NullMetrics()) == (
            False,
            f"Archive member path is not normalized: {alias!r}",
        )

    def test_wheel_directory_member_is_canonical(self, tmpdir):
        f = str(tmpdir.join("test-1.0-py3-none-any.whl"))

        with zipfile.ZipFile(f, "w") as zfp:
            zfp.writestr("test-1.0.dist-info/", b"")
            zfp.writestr("test-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0")

        assert legacy._is_valid_dist_file(f, "bdist_wheel", NullMetrics()) == (
            True,
            None,
        )

    def test_tarball_non_canonical_member_path(self, tmpdir):
        """
        Extraction normalizes member paths, so ``package/./PKG-INFO`` would
        overwrite the PKG-INFO Warehouse validated.
        """
        tar_fn = str(tmpdir.join("test.tar.gz"))
        data_file = str(tmpdir.join("dummy_data"))
        with open(data_file, "wb") as fp:
            fp.write(b"Dummy data file.")
        with tarfile.open(tar_fn, "w:gz") as tar:
            tar.add(data_file, arcname="package/PKG-INFO")
            tar.add(data_file, arcname="package/./PKG-INFO")

        assert legacy._is_valid_dist_file(tar_fn, "sdist", NullMetrics()) == (
            False,
            "Archive member path is not normalized: 'package/./PKG-INFO'",
        )

    def test_tarfile_zipfile_polyglot(self, tmpdir):
        tar_buf = io.BytesIO()
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zfp:
            zfp.writestr("package-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0")
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tar:
            data_file = tmpdir.join("data-file.txt")
            with open(data_file, "wb") as f:
                f.write(b"this is the package info")
            tar: tarfile.TarFile
            tar.add(data_file, arcname="package/PKG-INFO")

        for filename, filetype in (
            ("package-1.0.tar.gz", "sdist"),
            ("package-1.0-py3-none-any.whl", "bdist_wheel"),
        ):
            tar_zip = str(tmpdir.join(filename))
            with open(tar_zip, "wb") as fp:
                fp.write(tar_buf.getvalue())
                fp.write(zip_buf.getvalue())

            assert legacy._is_valid_dist_file(tar_zip, filetype, NullMetrics()) == (
                False,
                "File is both a zip and a tar file",
            )


class TestIsDuplicateFile:
    def test_is_duplicate_true(self, pyramid_config, db_request):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        file_content = io.BytesIO(_TAR_GZ_PKG_TESTDATA)
        file_value = file_content.getvalue()

        hashes = {
            "sha256": hashlib.sha256(file_value).hexdigest(),
            "md5": hashlib.md5(file_value).hexdigest(),
            "blake2_256": hashlib.blake2b(file_value, digest_size=256 // 8).hexdigest(),
        }
        db_request.db.add(
            FileFactory.create(
                release=release,
                filename=filename,
                md5_digest=hashes["md5"],
                sha256_digest=hashes["sha256"],
                blake2_256_digest=hashes["blake2_256"],
                path=f"source/{project.name[0]}/{project.name}/{filename}",
            )
        )

        assert legacy._is_duplicate_file(db_request.db, filename, hashes)

    def test_is_duplicate_none(self, pyramid_config, db_request):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        requested_file_name = "{}-{}.post1.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        file_content = io.BytesIO(_TAR_GZ_PKG_TESTDATA)
        file_value = file_content.getvalue()

        hashes = {
            "sha256": hashlib.sha256(file_value).hexdigest(),
            "md5": hashlib.md5(file_value).hexdigest(),
            "blake2_256": hashlib.blake2b(file_value, digest_size=256 // 8).hexdigest(),
        }
        db_request.db.add(
            FileFactory.create(
                release=release,
                filename=filename,
                md5_digest=hashes["md5"],
                sha256_digest=hashes["sha256"],
                blake2_256_digest=hashes["blake2_256"],
                path=f"source/{project.name[0]}/{project.name}/{filename}",
            )
        )

        hashes["blake2_256"] = "another blake2 digest"

        assert (
            legacy._is_duplicate_file(db_request.db, requested_file_name, hashes)
            is None
        )

    def test_is_duplicate_false_same_blake2(self, pyramid_config, db_request):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        requested_file_name = "{}-{}.post1.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        file_content = io.BytesIO(_TAR_GZ_PKG_TESTDATA)
        file_value = file_content.getvalue()

        hashes = {
            "sha256": hashlib.sha256(file_value).hexdigest(),
            "md5": hashlib.md5(file_value).hexdigest(),
            "blake2_256": hashlib.blake2b(file_value, digest_size=256 // 8).hexdigest(),
        }
        db_request.db.add(
            FileFactory.create(
                release=release,
                filename=filename,
                md5_digest=hashes["md5"],
                sha256_digest=hashes["sha256"],
                blake2_256_digest=hashes["blake2_256"],
                path=f"source/{project.name[0]}/{project.name}/{filename}",
            )
        )

        assert (
            legacy._is_duplicate_file(db_request.db, requested_file_name, hashes)
            is False
        )

    def test_is_duplicate_false(self, pyramid_config, db_request):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        file_content = io.BytesIO(_TAR_GZ_PKG_TESTDATA)
        file_value = file_content.getvalue()

        hashes = {
            "sha256": hashlib.sha256(file_value).hexdigest(),
            "md5": hashlib.md5(file_value).hexdigest(),
            "blake2_256": hashlib.blake2b(file_value, digest_size=256 // 8).hexdigest(),
        }

        wrong_hashes = {"sha256": "nah", "md5": "nope", "blake2_256": "nuh uh"}

        db_request.db.add(
            FileFactory.create(
                release=release,
                filename=filename,
                md5_digest=hashes["md5"],
                sha256_digest=hashes["sha256"],
                blake2_256_digest=hashes["blake2_256"],
                path=f"source/{project.name[0]}/{project.name}/{filename}",
            )
        )

        assert legacy._is_duplicate_file(db_request.db, filename, wrong_hashes) is False


class TestNonPaxSdistEmail:
    @pytest.fixture
    def project(self, db_request, pyramid_services, storage_service):
        project = ProjectFactory.create(name="fake-package")
        pyramid_services.register_service(storage_service, IFileStorage, name="archive")
        db_request.user_agent = "warehouse-tests/6.6.6"
        data = _GNU_TAR_GZ_PKG_TESTDATA
        db_request.POST = MultiDict(
            {
                "metadata_version": "2.4",
                "name": project.name,
                "version": "1.0",
                "filetype": "sdist",
                "sha256_digest": hashlib.sha256(data).hexdigest(),
                "content": _content_field(
                    filename="fake_package-1.0.tar.gz",
                    file=io.BytesIO(data),
                    type="application/tar",
                ),
            }
        )
        return project

    @pytest.fixture
    def uploader(self, pyramid_config, pyramid_user, project):
        RoleFactory.create(project=project, user=pyramid_user, role_name="Maintainer")
        token = MacaroonFactory.create(user_id=pyramid_user.id)
        pyramid_config.testing_securitypolicy(identity=UserContext(pyramid_user, token))
        return pyramid_user

    def test_existing_release(self, db_request, project, uploader, non_pax_email):
        ReleaseFactory.create(project=project, version="1.0")
        owner = RoleFactory.create(project=project).user

        response = legacy.file_upload(db_request)

        assert response.body == b""
        non_pax_email.assert_called_once_with(
            db_request,
            {owner, uploader},
            project_name=project.name,
            filename="fake_package-1.0.tar.gz",
        )

    @pytest.mark.parametrize("has_users", [True, False])
    def test_trusted_publisher(
        self, db_request, pyramid_config, project, non_pax_email, has_users
    ):
        organization = OrganizationProjectFactory.create(project=project).organization
        OrganizationRoleFactory.create(organization=organization)
        if has_users:
            owner = RoleFactory.create(project=project).user
        publisher = GitHubPublisherFactory.create(projects=[project])
        identity = PublisherTokenContext(publisher, SignedClaims({"sha": "somesha"}))
        db_request.oidc_publisher = publisher
        db_request.oidc_claims = identity.claims
        pyramid_config.testing_securitypolicy(identity=identity)

        legacy.file_upload(db_request)

        if has_users:
            assert non_pax_email.call_args.args[1] == {owner}
        else:
            non_pax_email.assert_not_called()

    @pytest.mark.usefixtures("uploader")
    def test_storage_failure(self, db_request, non_pax_email, storage_service):
        storage_service.store.side_effect = OSError("storage failed")
        with pytest.raises(OSError, match="storage failed"):
            legacy.file_upload(db_request)
        non_pax_email.assert_not_called()


class TestFileUpload:
    @pytest.mark.parametrize("version", ["2", "3", "-1", "0", "dog", "cat"])
    def test_fails_invalid_version(self, pyramid_config, pyramid_request, version):
        pyramid_request.POST["protocol_version"] = version

        user = UserFactory.create(with_verified_primary_email=True)
        pyramid_config.testing_securitypolicy(identity=user)
        pyramid_request.user = user

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(pyramid_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == "400 Unknown protocol version."

    @pytest.mark.parametrize(
        ("post_data", "message"),
        [
            # metadata_version errors.
            (
                {
                    "name": "foo",
                    "version": "1.0",
                    "md5_digest": "a fake md5 digest",
                    "filetype": "sdist",
                    "pyversion": "source",
                },
                (
                    "None is not a valid metadata version. See "
                    "https://packaging.python.org/specifications/core-metadata "
                    "for more information."
                ),
            ),
            (
                {
                    "metadata_version": "-1",
                    "name": "foo",
                    "version": "1.0",
                    "md5_digest": "a fake md5 digest",
                    "filetype": "sdist",
                    "pyversion": "source",
                },
                (
                    "'-1' is not a valid metadata version. See "
                    "https://packaging.python.org/specifications/core-metadata "
                    "for more information."
                ),
            ),
            # name errors.
            (
                {"metadata_version": "1.2"},
                (
                    "'' is an invalid value for Name. "
                    "Error: This field is required. "
                    "See "
                    "https://packaging.python.org/specifications/core-metadata"
                    " for more information."
                ),
            ),
            (
                {"metadata_version": "1.2", "name": "foo-"},
                (
                    "'foo-' is an invalid value for Name. "
                    "Error: Start and end with a letter or numeral containing "
                    "only ASCII numeric and '.', '_' and '-'. "
                    "See "
                    "https://packaging.python.org/specifications/core-metadata"
                    " for more information."
                ),
            ),
            # version errors.
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "",
                    "md5_digest": "bad",
                    "filetype": "sdist",
                },
                (
                    "'version' is a required field. See "
                    "https://packaging.python.org/specifications/core-metadata for "
                    "more information."
                ),
            ),
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "dog",
                    "md5_digest": "bad",
                    "filetype": "sdist",
                },
                (
                    "'dog' is invalid for 'version'. See "
                    "https://packaging.python.org/specifications/core-metadata for "
                    "more information."
                ),
            ),
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0.dev.a1",
                    "md5_digest": "bad",
                    "filetype": "sdist",
                },
                (
                    "'1.0.dev.a1' is invalid for 'version'. See "
                    "https://packaging.python.org/specifications/core-metadata for "
                    "more information."
                ),
            ),
            # filetype/pyversion errors.
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0",
                    "md5_digest": "bad",
                },
                "Invalid value for filetype. Error: This field is required.",
            ),
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0",
                    "filetype": "bdist_wheel",
                    "content": "fake binary content",
                },
                (
                    "Invalid value for pyversion. "
                    "Error: Python version is required for binary distribution uploads."
                ),
            ),
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0",
                    "filetype": "bdist_wat",
                    "pyversion": "1.0",
                    "md5_digest": "bad",
                },
                "Invalid value for filetype. Error: Use a known file type.",
            ),
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0",
                    "filetype": "sdist",
                    "pyversion": "1.0",
                },
                (
                    "Invalid value for pyversion. "
                    "Error: Use 'source' as Python version for an sdist."
                ),
            ),
            # digest errors.
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0",
                    "filetype": "sdist",
                    "content": "fake binary content",
                },
                "Error: Include at least one message digest.",
            ),
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0",
                    "filetype": "sdist",
                    "sha256_digest": "an invalid sha256 digest",
                },
                (
                    "Invalid value for sha256_digest. "
                    "Error: Use a valid, hex-encoded, SHA256 message digest."
                ),
            ),
            # summary errors
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0",
                    "filetype": "sdist",
                    "md5_digest": "a fake md5 digest",
                    "summary": "A" * 513,
                },
                (
                    "'summary' field must be 512 characters or less. See "
                    "https://packaging.python.org/specifications/core-metadata "
                    "for more information."
                ),
            ),
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0",
                    "filetype": "sdist",
                    "md5_digest": "a fake md5 digest",
                    "summary": "A\nB",
                },
                (
                    "'summary' must be a single line. See "
                    "https://packaging.python.org/specifications/core-metadata "
                    "for more information."
                ),
            ),
            # local version error
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0+local",
                    "md5_digest": "bad",
                    "filetype": "sdist",
                },
                (
                    "The use of local versions in '1.0+local' is not allowed. "
                    "See https://packaging.python.org/en/latest/specifications/"
                    "version-specifiers/#local-version-identifiers "
                    "for more information."
                ),
            ),
            # version length error
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": ".".join(["1"] * 65),
                    "md5_digest": "bad",
                    "filetype": "sdist",
                },
                (
                    "The version must be 128 characters or less after "
                    "normalization, but is 129 characters. See "
                    "https://docs.pypi.org/project_metadata/#version-length-limit "
                    "for more information."
                ),
            ),
            # organization errors
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0",
                    "filetype": "sdist",
                    "md5_digest": "a fake md5 digest",
                    "organization": "org\x00name",
                },
                "Invalid value for organization. Error: Null bytes are not allowed.",
            ),
            (
                {
                    "metadata_version": "1.2",
                    "name": "example",
                    "version": "1.0",
                    "filetype": "sdist",
                    "md5_digest": "a fake md5 digest",
                    "organization": "o" * 51,
                },
                (
                    "Invalid value for organization. "
                    "Error: Organization names are 50 characters or less."
                ),
            ),
        ],
    )
    @pytest.mark.filterwarnings("ignore:Creating a LegacyVersion.*:DeprecationWarning")
    def test_fails_invalid_post_data(
        self, pyramid_config, db_request, post_data, message
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(post_data)

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == f"400 {message}"

    @pytest.mark.parametrize("name", ["requirements.txt", "rrequirements.txt"])
    def test_fails_with_invalid_names(self, pyramid_config, db_request, name, mocker):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": name,
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": "a fake md5 digest",
                "content": _content_field(
                    filename=f"{name}-1.0.tar.gz",
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/project-management/choosing-a-name/",
            anchor="why-isnt-my-desired-project-name-available",
        )

        assert resp.status_code == 400
        assert resp.status == (
            f"400 The name {name!r} isn't allowed. See /the/docs/url/ for more "
            "information."
        )

    @pytest.mark.parametrize(
        "conflicting_name",
        [
            "toast1ng",
            "toastlng",
            "t0asting",
            "toast-ing",
            "toast.ing",
            "toast_ing",
        ],
    )
    def test_fails_with_ultranormalized_names(
        self, pyramid_config, db_request, conflicting_name, mocker
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        ProjectFactory.create(name="toasting")
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.db.flush()

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": conflicting_name,
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": "a fake md5 digest",
                "content": _content_field(
                    filename=f"{conflicting_name}-1.0.tar.gz",
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/project-management/choosing-a-name/",
            anchor="why-isnt-my-desired-project-name-available",
        )

        assert resp.status_code == 400
        assert resp.status == (
            f"400 The name {conflicting_name!r} is too similar to an existing project. "
            "See /the/docs/url/ for more information."
        )

    @pytest.mark.parametrize(
        ("description_content_type", "description", "message"),
        [
            (
                "text/x-rst",
                ".. invalid-directive::",
                (
                    "400 The description failed to render for 'text/x-rst'. "
                    "See /the/docs/url/ for more information."
                ),
            ),
            (
                None,
                ".. invalid-directive::",
                (
                    "400 The description failed to render in the default format "
                    "of reStructuredText. "
                    "See /the/docs/url/ for more information."
                ),
            ),
        ],
    )
    def test_fails_invalid_render(
        self,
        pyramid_config,
        db_request,
        description_content_type,
        description,
        message,
        mocker,
    ):
        # RST rendering is temporarily disabled, so simulate a renderer failure
        # to exercise the upload error handling independently of the format.
        mocker.patch("warehouse.forklift.legacy.readme.render", return_value=None)
        user = UserFactory.create()
        EmailFactory.create(user=user)
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"

        db_request.POST = MultiDict(
            {
                "metadata_version": "2.1",
                "name": "example",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": "a fake md5 digest",
                "content": _content_field(
                    filename="example-1.0.tar.gz",
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
                "description": description,
            }
        )
        if description_content_type is not None:
            db_request.POST.add("description_content_type", description_content_type)

        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == message

        db_request.user_docs_url.assert_called_once_with(
            "/project-management/project-descriptions/",
            anchor="specifying-the-long-description",
        )

    @pytest.mark.parametrize(
        "name",
        [
            "xml",
            "XML",
            "pickle",
            "PiCKle",
            "main",
            "future",
            "al",
            "uU",
            "test",
            "encodings.utf_8_sig",
            "distutils.command.build_clib",
            "xmlrpc",
            "xmlrpc.server",
            "xml.etree",
            "xml.etree.ElementTree",
            "xml.parsers",
            "xml.parsers.expat",
            "xml.parsers.expat.errors",
            "encodings.idna",
            "encodings",
            "CGIHTTPServer",
            "cgihttpserver",
        ],
    )
    def test_fails_with_stdlib_names(self, pyramid_config, db_request, name, mocker):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": name,
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": "a fake md5 digest",
                "content": _content_field(
                    filename=f"{name}-1.0.tar.gz",
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/project-management/choosing-a-name/",
            anchor="why-isnt-my-desired-project-name-available",
        )

        assert resp.status_code == 400
        assert resp.status == (
            f"400 The name {name!r} isn't allowed (conflict "
            "with Python Standard Library module name). "
            "See /the/docs/url/ "
            "for more information."
        )

    def test_upload_fails_without_file(self, pyramid_config, db_request):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": "example",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": "a fake md5 digest",
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == "400 Upload payload does not have a file."

    @pytest.mark.parametrize("description_content_type", [None, "text/x-rst"])
    @pytest.mark.parametrize("macaroon_in_user_context", [True, False])
    @pytest.mark.parametrize(
        "digests",
        [
            {"md5_digest": _TAR_GZ_PKG_MD5},
            {"sha256_digest": _TAR_GZ_PKG_SHA256},
            {
                "md5_digest": _TAR_GZ_PKG_MD5,
                "sha256_digest": _TAR_GZ_PKG_SHA256,
            },
        ],
    )
    def test_successful_upload(
        self,
        tmpdir,
        monkeypatch,
        pyramid_config,
        db_request,
        digests,
        macaroon_in_user_context,
        description_content_type,
        storage_service,
        mocker,
    ):
        monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))

        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.user = user
        user_context = UserContext(
            user,
            MacaroonFactory.create(user_id=user.id)
            if macaroon_in_user_context
            else None,
        )
        pyramid_config.testing_securitypolicy(identity=user_context)

        db_request.user_agent = "warehouse-tests/6.6.6"

        content = _content_field(
            filename=filename,
            file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
            type="application/tar",
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "2.4",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "pyversion": "source",
                "content": content,
                "description": ".. invalid-directive::",
                "keywords": "keyword1, keyword2",
                "license_expression": "MIT OR Apache-2.0",
            }
        )
        db_request.POST.extend(
            [
                ("classifiers", "Environment :: Other Environment"),
                ("license_file", "LICENSE.APACHE"),
                ("license_file", "LICENSE.MIT"),
            ]
        )
        db_request.POST.update(digests)
        if description_content_type is not None:
            db_request.POST.add("description_content_type", description_content_type)

        storage_service.store.side_effect = _store_asserting(_TAR_GZ_PKG_TESTDATA)
        db_request.find_service = mocker.Mock(
            side_effect=lambda svc, name=None, context=None: {
                IFileStorage: storage_service,
            }.get(svc)
        )
        db_request.registry.settings = {
            "warehouse.release_files_table": "example.pypi.distributions"
        }
        delay = db_request.task.return_value.delay

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200
        assert db_request.find_service.call_args_list == [
            mock.call(IIntegrityService, context=None),
            mock.call(IFileStorage, name="archive"),
        ]
        storage_service.store.assert_called_once_with(
            "/".join(
                [
                    _TAR_GZ_PKG_STORAGE_HASH[:2],
                    _TAR_GZ_PKG_STORAGE_HASH[2:4],
                    _TAR_GZ_PKG_STORAGE_HASH[4:],
                    filename,
                ]
            ),
            mock.ANY,
            meta={
                "project": project.normalized_name,
                "version": release.version,
                "package-type": "sdist",
                "python-version": "source",
            },
        )

        # Ensure that a File object has been created.
        uploaded_file = (
            db_request.db.query(File)
            .filter((File.release == release) & (File.filename == filename))
            .one()
        )

        assert uploaded_file.uploaded_via == "warehouse-tests/6.6.6"

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

        # Ensure that all of our journal entries have been created
        journals = (
            db_request.db.query(JournalEntry)
            .options(joinedload(JournalEntry.submitted_by))
            .order_by("submitted_date", "id")
            .all()
        )
        assert [(j.name, j.version, j.action, j.submitted_by) for j in journals] == [
            (
                release.project.name,
                release.version,
                f"add source file {filename}",
                user,
            )
        ]

        assert db_request.task.call_args_list == [
            mock.call(update_bigquery_release_files),
            mock.call(sync_file_to_cache),
        ]
        assert delay.call_args_list == [
            mock.call(
                {
                    "metadata_version": "2.4",
                    "name": project.name,
                    "version": release.version,
                    "summary": None,
                    "description": ".. invalid-directive::",
                    "author": None,
                    "description_content_type": description_content_type,
                    "author_email": None,
                    "maintainer": None,
                    "maintainer_email": None,
                    "license": None,
                    "license_expression": "MIT OR Apache-2.0",
                    "license_files": ["LICENSE.APACHE", "LICENSE.MIT"],
                    "keywords": "keyword1, keyword2",
                    "classifiers": ["Environment :: Other Environment"],
                    "platform": None,
                    "home_page": None,
                    "download_url": None,
                    "requires_python": None,
                    "pyversion": "source",
                    "filetype": "sdist",
                    "comment": None,
                    "requires": None,
                    "provides": None,
                    "obsoletes": None,
                    "requires_dist": None,
                    "provides_dist": None,
                    "obsoletes_dist": None,
                    "requires_external": None,
                    "project_urls": None,
                    "filename": uploaded_file.filename,
                    "python_version": "source",
                    "packagetype": "sdist",
                    "comment_text": None,
                    "size": uploaded_file.size,
                    "has_signature": False,
                    "md5_digest": uploaded_file.md5_digest,
                    "sha256_digest": uploaded_file.sha256_digest,
                    "blake2_256_digest": uploaded_file.blake2_256_digest,
                    "path": uploaded_file.path,
                    "uploaded_via": "warehouse-tests/6.6.6",
                    "upload_time": uploaded_file.upload_time,
                }
            ),
            mock.call(uploaded_file.id),
        ]

        assert db_request.metrics.increment.call_args_list == [
            mock.call("warehouse.upload.attempt"),
            mock.call("warehouse.upload.ok", tags=["filetype:sdist"]),
        ]

    @pytest.mark.parametrize("content_type", [None, "image/foobar"])
    def test_upload_fails_invalid_content_type(
        self, tmpdir, monkeypatch, pyramid_config, db_request, content_type
    ):
        monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))

        user = UserFactory.create()
        EmailFactory.create(user=user)
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "pyversion": "source",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type=content_type,
                ),
            }
        )
        db_request.POST.extend([("classifiers", "Environment :: Other Environment")])

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == "400 Invalid distribution file."

    def test_upload_fails_with_legacy_type(self, pyramid_config, db_request):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_dumb",
                "pyversion": "2.7",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert (
            resp.status
            == "400 Invalid value for filetype. Error: Use a known file type."
        )

    def test_upload_fails_with_legacy_ext(self, pyramid_config, db_request):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.bz2".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": _TAR_BZ2_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_BZ2_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            "400 Invalid file extension: Use .tar.gz or .whl "
            "extension. See https://www.python.org/dev/peps/pep-0527 "
            "and https://peps.python.org/pep-0715/ for more information"
        )

    def test_upload_fails_for_second_sdist(self, pyramid_config, db_request):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        FileFactory.create(
            release=release,
            packagetype="sdist",
            filename=f"{project.name}-{release.version}.tar.gz",
        )
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.zip".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "335c476dc930b959dda9ec82bd65ef19",
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(b"A fake file."),
                    type="application/zip",
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == "400 Only one sdist may be uploaded per release."

    def test_upload_fails_with_invalid_classifier(self, pyramid_config, db_request):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.POST.extend([("classifiers", "Invalid :: Classifier")])

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            "400 'Invalid :: Classifier' is not a valid classifier. See "
            "https://packaging.python.org/specifications/core-metadata for more "
            "information."
        )

    @pytest.mark.parametrize(
        ("deprecated_classifiers", "expected"),
        [
            (
                {"AA :: BB": ["CC :: DD"]},
                (
                    "400 The classifier 'AA :: BB' has been deprecated, use one of "
                    "['CC :: DD'] instead. See "
                    "https://packaging.python.org/specifications/core-metadata "
                    "for more information."
                ),
            ),
            (
                {"AA :: BB": []},
                (
                    "400 The classifier 'AA :: BB' has been deprecated. See "
                    "https://packaging.python.org/specifications/core-metadata "
                    "for more information."
                ),
            ),
        ],
    )
    def test_upload_fails_with_deprecated_classifier(
        self,
        pyramid_config,
        db_request,
        monkeypatch,
        deprecated_classifiers,
        expected,
        mocker,
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)
        classifier = ClassifierFactory(classifier="AA :: BB")

        monkeypatch.setattr(
            metadata, "all_classifiers", [*metadata.all_classifiers, "AA :: BB"]
        )
        monkeypatch.setattr(metadata, "deprecated_classifiers", deprecated_classifiers)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.POST.extend([("classifiers", classifier.classifier)])
        db_request.route_url = mocker.Mock(return_value="/url")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == expected

    @pytest.mark.parametrize(
        "digests",
        [
            {"md5_digest": "bad"},
            {
                "sha256_digest": (
                    "badbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadb"
                )
            },
            {
                "md5_digest": "bad",
                "sha256_digest": (
                    "badbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadb"
                ),
            },
            {
                "md5_digest": _TAR_GZ_PKG_MD5,
                "sha256_digest": (
                    "badbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadbadb"
                ),
            },
            {
                "md5_digest": "bad",
                "sha256_digest": (
                    "4a8422abcc484a4086bdaa618c65289f749433b07eb433c51c4e377143ff5fdb"
                ),
            },
        ],
    )
    def test_upload_fails_with_invalid_digest(
        self, pyramid_config, db_request, digests
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.POST.update(digests)

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            "400 The digest supplied does not match a digest calculated "
            "from the uploaded file."
        )

    def test_upload_fails_with_invalid_file(self, pyramid_config, db_request):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}-py3-none-any.whl".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": "0cc175b9c0f1b6a831c399e269772661",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/zip"
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == ("400 Invalid distribution file. File is not a zipfile")

    def test_upload_fails_end_of_file_error(
        self, pyramid_config, db_request, project_service, storage_service
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create(name="Package-Name")
        RoleFactory.create(user=user, project=project)

        # Malformed tar.gz, triggers EOF error
        file_contents = b"\x8b\x08\x00\x00\x00\x00\x00\x00\xff"

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.1",
                "name": "malformed",
                "version": "1.1",
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": hashlib.md5(file_contents).hexdigest(),
                "content": _content_field(
                    filename="malformed-1.1.tar.gz",
                    file=io.BytesIO(file_contents),
                    type="application/tar",
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IProjectService: project_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == ("400 Invalid distribution file. File is not a tarfile")

    def test_upload_fails_with_too_large_file(self, pyramid_config, db_request, mocker):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create(name="foobar", upload_limit=(100 * 1024 * 1024))
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(b"a" * (project.upload_limit + 1)),
                    type="application/tar",
                ),
            }
        )
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/project-management/storage-limits/",
            anchor="requesting-a-file-size-limit-increase",
        )
        assert resp.status_code == 400
        assert resp.status == (
            "400 File too large. Limit for project 'foobar' is 100 MB. "
            "See /the/docs/url/ for more information."
        )

    def test_upload_fails_with_too_large_project_size_default_limit(
        self, pyramid_config, db_request, mocker
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create(
            name="foobar",
            upload_limit=warehouse.constants.MAX_FILESIZE,
            total_size=warehouse.constants.MAX_PROJECT_SIZE - 1,
        )
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a" * 2), type="application/tar"
                ),
            }
        )
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/project-management/storage-limits/",
            anchor="requesting-a-project-size-limit-increase",
        )
        assert resp.status_code == 400
        assert resp.status == (
            "400 Project size too large."
            " Limit for project 'foobar' total size is 10 GB. "
            "See /the/docs/url/ for more information."
        )

    def test_upload_fails_with_too_large_project_size_custom_limit(
        self, pyramid_config, db_request, mocker
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        one_megabyte = 1 * 1024 * 1024
        project = ProjectFactory.create(
            name="foobar",
            upload_limit=warehouse.constants.MAX_FILESIZE,
            total_size=warehouse.constants.MAX_PROJECT_SIZE,
            total_size_limit=(
                warehouse.constants.MAX_PROJECT_SIZE + one_megabyte
                # Custom Limit for the project
            ),
        )
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(b"a" * (one_megabyte + 1)),
                    type="application/tar",
                ),
            }
        )
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/project-management/storage-limits/",
            anchor="requesting-a-project-size-limit-increase",
        )
        assert resp.status_code == 400
        assert resp.status == (
            "400 Project size too large."
            " Limit for project 'foobar' total size is 10 GB. "
            "See /the/docs/url/ for more information."
        )

    def test_upload_succeeds_custom_project_size_limit(
        self,
        pyramid_config,
        db_request,
        project_service,
        storage_service,
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        one_megabyte = 1 * 1024 * 1024
        project = ProjectFactory.create(
            name="foobar",
            upload_limit=warehouse.constants.MAX_FILESIZE,
            total_size=warehouse.constants.MAX_PROJECT_SIZE,
            total_size_limit=(
                warehouse.constants.MAX_PROJECT_SIZE + (one_megabyte * 60)
            ),  # Custom Limit for the project
        )
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "example-1.0.tar.gz"

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": "example",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IProjectService: project_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        # Ensure that a Project object has been created.
        project = db_request.db.query(Project).filter(Project.name == "example").one()

        # Ensure that a Role with the user as owner has been created.
        role = (
            db_request.db.query(Role)
            .filter((Role.user == user) & (Role.project == project))
            .one()
        )
        assert role.role_name == "Owner"

        # Ensure that a Release object has been created.
        release = (
            db_request.db.query(Release)
            .filter((Release.project == project) & (Release.version == "1.0"))
            .one()
        )

        assert release.uploaded_via == "warehouse-tests/6.6.6"

        # Ensure that a File object has been created.
        db_request.db.query(File).filter(
            (File.release == release) & (File.filename == filename)
        ).one()

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

        # Ensure that all of our journal entries have been created
        journals = (
            db_request.db.query(JournalEntry)
            .options(joinedload(JournalEntry.submitted_by))
            .order_by("submitted_date", "id")
            .all()
        )
        assert [(j.name, j.version, j.action, j.submitted_by) for j in journals] == [
            ("example", None, "create", user),
            ("example", None, f"add Owner {user.username}", user),
            ("example", "1.0", "new release", user),
            ("example", "1.0", "add source file example-1.0.tar.gz", user),
        ]

    def test_upload_fails_with_oserror_on_metadata_write(
        self, tmpdir, monkeypatch, pyramid_config, db_request, storage_service
    ):
        monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))
        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}-py2.py3-none-any.whl".format(
            project.normalized_name.replace("-", "_"),
            release.version,
        )

        db_request.user = user
        pyramid_config.testing_securitypolicy(identity=user)

        db_request.user_agent = "warehouse-tests/6.6.6"

        wheel_metadata = dedent("""
            Metadata-Version: 2.1
            Name: {project.name}
            Version: {release.version}
            """).encode("utf-8")

        wheel_testdata = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=release.version
        )
        wheel_md5 = hashlib.md5(wheel_testdata).hexdigest()

        content = _content_field(
            filename=filename,
            file=io.BytesIO(wheel_testdata),
            type="application/octet-stream",
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "2.1",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "py2.py3",
                "content": content,
                "md5_digest": wheel_md5,
                "wheel_metadata_version": "1.0",
                "wheel_metadata": base64.b64encode(wheel_metadata).decode("ascii"),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        # Patch open to raise OSError
        original_open = builtins.open

        def mock_open(file, mode="r", *args, **kwargs):
            if str(file).endswith(".metadata"):
                raise OSError("Filename too long")
            return original_open(file, mode, *args, **kwargs)

        monkeypatch.setattr("builtins.open", mock_open)

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == f"400 Filename is too long: '{filename}'"

        assert db_request.metrics.increment.call_args_list == [
            mock.call("warehouse.upload.attempt"),
            mock.call(
                "warehouse.upload.failed",
                tags=["reason:filename-too-long", "filetype:bdist_wheel"],
            ),
        ]

    def test_upload_fails_with_previously_used_filename(
        self, pyramid_config, db_request, mocker
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        file_content = io.BytesIO(_TAR_GZ_PKG_TESTDATA)

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": hashlib.md5(file_content.getvalue()).hexdigest(),
                "content": _content_field(
                    filename=filename, file=file_content, type="application/tar"
                ),
            }
        )

        db_request.db.add(Filename(filename=filename))
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/publishing/troubleshooting/",
            anchor=(
                "why-am-i-getting-a-filename-or-contents-already-exists-"
                "or-filename-has-been-previously-used-error"
            ),
        )
        assert resp.status_code == 400
        assert resp.status == (
            "400 This filename was previously used by a file that has since been "
            "deleted. Use a different version. See /the/docs/url/ for more information."
        )

    @pytest.mark.parametrize(
        ("extension", "content_type", "data"),
        [
            (".tar.gz", "application/tar", _GNU_TAR_GZ_PKG_TESTDATA),
            (".zip", "application/zip", _get_zip_sdist_testdata()),
        ],
        ids=["tar.gz", "legacy-zip"],
    )
    def test_upload_noop_with_existing_filename_same_content(
        self,
        pyramid_config,
        db_request,
        mocker,
        extension,
        content_type,
        data,
        non_pax_email,
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        doom = mocker.patch.object(db_request.tm, "doom", autospec=True)
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        name = project.normalized_name.replace("-", "_")
        filename = f"{name}-{release.version}{extension}"
        file_content = io.BytesIO(data)

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": hashlib.md5(file_content.getvalue()).hexdigest(),
                "content": _content_field(
                    filename=filename, file=file_content, type=content_type
                ),
            }
        )

        db_request.db.add(
            FileFactory.create(
                release=release,
                filename=filename,
                md5_digest=hashlib.md5(file_content.getvalue()).hexdigest(),
                sha256_digest=hashlib.sha256(file_content.getvalue()).hexdigest(),
                blake2_256_digest=hashlib.blake2b(
                    file_content.getvalue(), digest_size=256 // 8
                ).hexdigest(),
                path=f"source/{project.name[0]}/{project.name}/{filename}",
            )
        )

        resp = legacy.file_upload(db_request)

        doom.assert_called_once_with()
        non_pax_email.assert_not_called()
        assert resp.status_code == 200

    def test_upload_fails_with_existing_filename_diff_content(
        self, pyramid_config, db_request, mocker
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        file_content = io.BytesIO(_TAR_GZ_PKG_TESTDATA)

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": hashlib.md5(file_content.getvalue()).hexdigest(),
                "content": _content_field(
                    filename=filename, file=file_content, type="application/tar"
                ),
            }
        )
        blake2_256_digest = hashlib.blake2b(
            file_content.getvalue(), digest_size=256 // 8
        ).hexdigest()
        db_request.db.add(
            FileFactory.create(
                release=release,
                filename=filename,
                md5_digest=hashlib.md5(filename.encode("utf8")).hexdigest(),
                sha256_digest=hashlib.sha256(filename.encode("utf8")).hexdigest(),
                blake2_256_digest=hashlib.blake2b(
                    filename.encode("utf8"), digest_size=256 // 8
                ).hexdigest(),
                path=f"source/{project.name[0]}/{project.name}/{filename}",
            )
        )
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")
        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/publishing/troubleshooting/",
            anchor=(
                "why-am-i-getting-a-filename-or-contents-already-exists-"
                "or-filename-has-been-previously-used-error"
            ),
        )
        assert resp.status_code == 400
        assert resp.status == (
            f"400 File already exists ({filename!r}, "
            f"with blake2_256 hash {blake2_256_digest!r}). "
            "See /the/docs/url/ for more information."
        )

    def test_upload_fails_with_diff_filename_same_blake2(
        self, pyramid_config, db_request, mocker
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        file_content = io.BytesIO(_TAR_GZ_PKG_TESTDATA)

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": hashlib.md5(file_content.getvalue()).hexdigest(),
                "content": _content_field(
                    filename=f"{project.name}-fake.tar.gz",
                    file=file_content,
                    type="application/tar",
                ),
            }
        )

        blake2_256_digest = hashlib.blake2b(
            file_content.getvalue(), digest_size=256 // 8
        ).hexdigest()
        db_request.db.add(
            FileFactory.create(
                release=release,
                filename=filename,
                md5_digest=hashlib.md5(file_content.getvalue()).hexdigest(),
                sha256_digest=hashlib.sha256(file_content.getvalue()).hexdigest(),
                blake2_256_digest=blake2_256_digest,
                path=f"source/{project.name[0]}/{project.name}/{filename}",
            )
        )
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/publishing/troubleshooting/",
            anchor=(
                "why-am-i-getting-a-filename-or-contents-already-exists-"
                "or-filename-has-been-previously-used-error"
            ),
        )
        assert resp.status_code == 400
        assert resp.status == (
            f"400 File already exists ({db_request.POST['content'].filename!r}, "
            f"with blake2_256 hash {blake2_256_digest!r}). "
            "See /the/docs/url/ for more information."
        )

    @pytest.mark.parametrize(
        ("filename", "filetype", "project_name"),
        [
            # completely different
            ("nope-{version}.tar.gz", "sdist", "something_else"),
            ("nope-{version}-py3-none-any.whl", "bdist_wheel", "something_else"),
            # starts with same prefix
            ("nope-{version}.tar.gz", "sdist", "no"),
            ("nope-{version}-py3-none-any.whl", "bdist_wheel", "no"),
            # starts with same prefix with hyphen
            ("no-way-{version}.tar.gz", "sdist", "no"),
            ("no_way-{version}-py3-none-any.whl", "bdist_wheel", "no"),
            # multiple delimiters
            ("foobar-{version}-py3-none-any.whl", "bdist_wheel", "foo-.bar"),
        ],
    )
    def test_upload_fails_with_wrong_filename_project_name(
        self,
        monkeypatch,
        pyramid_config,
        db_request,
        filename,
        filetype,
        project_name,
        storage_service,
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create(name=project_name)
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)
        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": filetype,
                "md5_digest": _TAR_GZ_PKG_MD5,
                "pyversion": {
                    "bdist_wheel": "1.0",
                    "bdist_egg": "1.0",
                    "sdist": "source",
                }[filetype],
                "content": _content_field(
                    filename=filename.format(version=release.version),
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            "400 Start filename for {!r} with {!r}.".format(
                project.name,
                project.normalized_name.replace("-", "_"),
            )
        )

    @pytest.mark.parametrize(
        ("filename", "status"),
        [
            (
                "wutang-6.6.6.tar.gz",
                (
                    "400 Filename 'wutang-6.6.6.tar.gz' is invalid, should be "
                    "'wutang-1.2.3.tar.gz'."
                ),
            ),
            (
                "wutang-6.6.6-py3-none-any.whl",
                "400 Version in filename should be '1.2.3' not '6.6.6'.",
            ),
        ],
    )
    def test_upload_fails_with_wrong_filename_version(
        self, monkeypatch, pyramid_config, db_request, filename, status, storage_service
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create(name="wutang")
        RoleFactory.create(user=user, project=project)

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)
        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        filetype = "sdist" if filename.endswith(".tar.gz") else "bdist_wheel"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.2.3",
                "filetype": filetype,
                "md5_digest": _TAR_GZ_PKG_MD5,
                "pyversion": {
                    "bdist_wheel": "1.0",
                    "bdist_egg": "1.0",
                    "sdist": "source",
                }[filetype],
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == status

    @pytest.mark.parametrize(
        ("filetype", "extension"),
        [
            ("sdist", ".whl"),
            ("bdist_wheel", ".tar.gz"),
            ("bdist_wheel", ".zip"),
        ],
    )
    def test_upload_fails_with_invalid_filetype(
        self, pyramid_config, db_request, filetype, extension
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}{}".format(
            project.normalized_name.replace("-", "_"), release.version, extension
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": filetype,
                "md5_digest": "nope!",
                "pyversion": {
                    "bdist_wheel": "1.0",
                    "bdist_egg": "1.0",
                    "sdist": "source",
                }[filetype],
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/tar"
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            f"400 Invalid file extension: Extension {extension} is invalid for "
            f"filetype {filetype}. See https://www.python.org/dev/peps/pep-0527 "
            "for more information."
        )

    def test_upload_fails_with_invalid_extension(self, pyramid_config, db_request):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.wat".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/tar"
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            "400 Invalid file extension: Use .tar.gz or .whl "
            "extension. See https://www.python.org/dev/peps/pep-0527 "
            "and https://peps.python.org/pep-0715/ for more information"
        )

    @pytest.mark.parametrize("character", ["/", "\\"])
    def test_upload_fails_with_unsafe_filename(
        self, pyramid_config, db_request, character
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}{}-{}.tar.gz".format(
            character, project.normalized_name.replace("-", "_"), release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/tar"
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == "400 Cannot upload a file with '/' or '\\' in the name."

    @pytest.mark.parametrize("character", [*(chr(x) for x in range(32)), chr(127)])
    def test_upload_fails_with_disallowed_in_filename(
        self, pyramid_config, db_request, character
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}{}-{}.tar.wat".format(
            project.normalized_name.replace("-", "_"), character, release.version
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/tar"
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            "400 Cannot upload a file with non-printable characters (ordinals 0-31) "
            "or the DEL character (ordinal 127) in the name."
        )

    def test_upload_fails_without_user_permission(
        self, pyramid_config, db_request, mocker
    ):
        user1 = UserFactory.create()
        EmailFactory.create(user=user1)
        user2 = UserFactory.create()
        EmailFactory.create(user=user2)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user1, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        pyramid_config.testing_securitypolicy(identity=user2, permissive=False)
        db_request.user = user2
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/tar"
                ),
            }
        )

        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPForbidden) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/project-management/choosing-a-name/",
            anchor="why-isnt-my-desired-project-name-available",
        )
        assert resp.status_code == 403
        assert resp.status == (
            f"403 The user '{user2.username}' "
            f"isn't allowed to upload to project '{project.name}'. "
            "See /the/docs/url/ for more information."
        )

    def test_upload_fails_without_oidc_publisher_permission(
        self, pyramid_config, db_request, mocker
    ):
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")

        publisher = GitHubPublisherFactory.create(projects=[project])

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        pyramid_config.testing_securitypolicy(identity=publisher, permissive=False)
        db_request.user = None
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/tar"
                ),
            }
        )

        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPForbidden) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/trusted-publishers/troubleshooting/"
        )
        assert resp.status_code == 403
        assert resp.status == (
            f"403 The given token isn't allowed to upload to project '{project.name}'. "
            "See /the/docs/url/ for more information."
        )

    def test_upload_fails_with_unverified_email_after_permission_check(
        self, pyramid_config, db_request, mocker
    ):
        """The email check fires from inside the view, after the permission
        check passes, so a maintainer without a verified primary email gets
        the email error.

        See: https://github.com/pypi/warehouse/issues/18575
        """
        user = UserFactory.create()
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/tar"
                ),
            }
        )
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPForbidden) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/your-account/managing-your-account/",
            anchor="email-address-verification",
        )
        assert resp.status_code == 403
        assert resp.status == (
            f"403 User {user.username!r}, associated with the API token used, "
            "does not have a verified primary email address. Please add a "
            "verified primary email before attempting to upload to PyPI. "
            "See /the/docs/url/ for more information."
        )

    def test_upload_fails_without_two_factor_after_permission_check(
        self, pyramid_config, db_request, mocker
    ):
        """A user with permission and a verified email but no 2FA receives
        the 2FA error from the view, after the permission check."""
        user = UserFactory.create(with_verified_primary_email=True)
        user.totp_secret = None  # Drop totp_secret so has_two_factor is False.
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/tar"
                ),
            }
        )
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPForbidden) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/your-account/two-factor-authentication/"
        )
        assert resp.status_code == 403
        assert resp.status == (
            f"403 User {user.username!r}, associated with the API token used, "
            "does not have two-factor authentication enabled. Please enable "
            "two-factor authentication before attempting to upload to PyPI. "
            "See /the/docs/url/ for more information."
        )

    def test_upload_permission_error_surfaces_before_email_check(
        self, pyramid_config, db_request, mocker
    ):
        """When a user lacks both project permission and a verified email,
        the permission error surfaces first because it is the more useful
        diagnostic for the misconfigured-token case.

        See: https://github.com/pypi/warehouse/issues/18575
        """
        owner = UserFactory.create()
        EmailFactory.create(user=owner)
        intruder = UserFactory.create()  # No verified email, no 2FA.
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=owner, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )

        pyramid_config.testing_securitypolicy(identity=intruder, permissive=False)
        db_request.user = intruder
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/tar"
                ),
            }
        )
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPForbidden) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 403
        assert resp.status == (
            f"403 The user {intruder.username!r} "
            f"isn't allowed to upload to project '{project.name}'. "
            "See /the/docs/url/ for more information."
        )

    def test_upload_new_project_fails_with_unverified_email(
        self, pyramid_config, db_request, mocker
    ):
        """A user attempting to upload (and thereby create) a brand new
        project without a verified email is rejected before the project
        gets created, so we don't leave an empty project record behind."""
        user = UserFactory.create()  # No verified email.

        filename = "new_project-1.0.tar.gz"

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": "new-project",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": "nope!",
                "content": _content_field(
                    filename=filename, file=io.BytesIO(b"a"), type="application/tar"
                ),
            }
        )
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPForbidden) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        db_request.user_docs_url.assert_called_once_with(
            "/your-account/managing-your-account/",
            anchor="email-address-verification",
        )
        assert resp.status_code == 403
        assert resp.status == (
            f"403 User {user.username!r}, associated with the API token used, "
            "does not have a verified primary email address. Please add a "
            "verified primary email before attempting to upload to PyPI. "
            "See /the/docs/url/ for more information."
        )
        # The project must not have been created.
        assert (
            db_request.db.query(Project)
            .filter(Project.normalized_name == "new-project")
            .first()
            is None
        )

    def test_upload_attestation_fails_without_oidc_publisher(
        self,
        pyramid_config,
        db_request,
        project_service,
        macaroon_service,
        integrity_service,
        storage_service,
    ):
        project = ProjectFactory.create()
        owner = UserFactory.create()
        maintainer = UserFactory.create()
        RoleFactory.create(user=owner, project=project, role_name="Owner")
        RoleFactory.create(user=maintainer, project=project, role_name="Maintainer")

        EmailFactory.create(user=maintainer)
        db_request.user = maintainer
        _, macaroon = macaroon_service.create_macaroon(
            "fake location",
            "fake description",
            [caveats.RequestUser(user_id=str(maintainer.id))],
            user_id=maintainer.id,
        )
        identity = UserContext(maintainer, macaroon)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )
        attestation = Attestation(
            version=1,
            verification_material=VerificationMaterial(
                certificate=base64.b64encode(b"some_cert"),
                transparency_entries=[{}],
            ),
            envelope=Envelope(
                statement=base64.b64encode(b"somebase64string"),
                signature=base64.b64encode(b"somebase64string"),
            ),
        )

        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "attestations": f"[{attestation.model_dump_json()}]",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IMacaroonService: macaroon_service,
            IProjectService: project_service,
            IIntegrityService: integrity_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            "400 Invalid attestations supplied during upload: "
            "Attestations are only supported when using Trusted Publishing"
        )

    @pytest.mark.parametrize(
        "plat",
        [
            "any",
            "win32",
            "win_amd64",
            "win_ia64",
            "manylinux1_i686",
            "manylinux1_x86_64",
            "manylinux2010_i686",
            "manylinux2010_x86_64",
            "manylinux2014_i686",
            "manylinux2014_x86_64",
            "manylinux2014_aarch64",
            "manylinux2014_armv7l",
            "manylinux2014_ppc64",
            "manylinux2014_ppc64le",
            "manylinux2014_s390x",
            "manylinux_2_5_i686",
            "manylinux_2_12_x86_64",
            "manylinux_2_17_aarch64",
            "manylinux_2_17_armv7l",
            "manylinux_2_17_ppc64",
            "manylinux_2_17_ppc64le",
            "manylinux_2_39_riscv64",
            "manylinux_3_0_s390x",
            "musllinux_1_1_x86_64",
            "macosx_10_5_ppc",
            "macosx_10_5_ppc64",
            "macosx_10_5_i386",
            "macosx_10_5_intel",
            "macosx_10_5_fat",
            "macosx_10_5_fat3",
            "macosx_10_5_fat64",
            "macosx_10_5_universal",
            "macosx_10_13_x86_64",
            "macosx_11_0_x86_64",
            "macosx_10_15_arm64",
            "macosx_15_0_universal2",
            "macosx_26_0_arm64",
            "macosx_27_0_arm64",
            "ios_13_0_arm64_iphoneos",
            "ios_13_0_arm64_iphonesimulator",
            "ios_13_0_x86_64_iphonesimulator",
            "ios_15_4_arm64_iphoneos",
            "ios_15_4_arm64_iphonesimulator",
            "ios_15_4_x86_64_iphonesimulator",
            "android_27_armeabi_v7a",
            "android_27_arm64_v8a",
            "android_27_x86",
            "android_27_x86_64",
            # A real tag used by e.g. some numpy wheels
            (
                "macosx_10_6_intel.macosx_10_9_intel.macosx_10_9_x86_64."
                "macosx_10_10_intel.macosx_10_10_x86_64"
            ),
            "pyemscripten_2026_0_wasm32",
        ],
    )
    def test_upload_succeeds_with_wheel(
        self,
        tmpdir,
        monkeypatch,
        pyramid_config,
        db_request,
        plat,
        storage_service,
        mocker,
    ):
        monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))

        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}-cp34-none-{}.whl".format(
            project.normalized_name.replace("-", "_"), release.version, plat
        )
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=release.version
        )
        filestoragehash = _storage_hash(filebody)

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        storage_service.store.side_effect = _store_asserting(filebody)

        db_request.find_service = mocker.Mock(
            side_effect=lambda svc, name=None, context=None: {
                IFileStorage: storage_service,
            }.get(svc)
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200
        assert db_request.find_service.call_args_list == [
            mock.call(IIntegrityService, context=None),
            mock.call(IFileStorage, name="archive"),
        ]
        assert storage_service.store.call_args_list == [
            mock.call(
                "/".join(
                    [
                        filestoragehash[:2],
                        filestoragehash[2:4],
                        filestoragehash[4:],
                        filename,
                    ]
                ),
                mock.ANY,
                meta={
                    "project": project.normalized_name,
                    "version": release.version,
                    "package-type": "bdist_wheel",
                    "python-version": "cp34",
                },
            ),
            mock.call(
                "/".join(
                    [
                        filestoragehash[:2],
                        filestoragehash[2:4],
                        filestoragehash[4:],
                        filename + ".metadata",
                    ]
                ),
                mock.ANY,
                meta={
                    "project": project.normalized_name,
                    "version": release.version,
                    "package-type": "bdist_wheel",
                    "python-version": "cp34",
                },
            ),
        ]

        # Ensure that a File object has been created.
        db_request.db.query(File).filter(
            (File.release == release) & (File.filename == filename)
        ).one()

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

        # Ensure that all of our journal entries have been created
        journals = (
            db_request.db.query(JournalEntry)
            .options(joinedload(JournalEntry.submitted_by))
            .order_by("submitted_date", "id")
            .all()
        )
        assert [(j.name, j.version, j.action, j.submitted_by) for j in journals] == [
            (
                release.project.name,
                release.version,
                f"add cp34 file {filename}",
                user,
            )
        ]

        assert db_request.metrics.increment.call_args_list == [
            mock.call("warehouse.upload.attempt"),
            mock.call("warehouse.upload.ok", tags=["filetype:bdist_wheel"]),
        ]

    @pytest.mark.parametrize(
        ("project_name", "version"),
        [
            ("foo", "1.0.0"),
            ("foo-bar", "1.0.0"),
            ("typesense-server-wrapper-chunk1", "1"),
        ],
    )
    def test_upload_succeeds_metadata_check(
        self,
        monkeypatch,
        db_request,
        pyramid_config,
        project_name,
        version,
        storage_service,
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create(name=project_name)
        RoleFactory.create(user=user, project=project)

        filename = (
            f"{project.normalized_name.replace('-', '_')}-{version}-py3-none-any.whl"
        )
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=version
        )

        storage_service.store.side_effect = _store_asserting(filebody)

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

    @pytest.mark.parametrize(
        ("project_name", "filename_prefix"),
        [
            ("flufl.enum", "flufl_enum"),
            ("foo-.bar", "foo_bar"),
        ],
    )
    def test_upload_succeeds_pep427_normalized_filename(
        self,
        monkeypatch,
        db_request,
        pyramid_config,
        project_name,
        filename_prefix,
        storage_service,
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create(name=project_name)
        RoleFactory.create(user=user, project=project)

        filename = f"{filename_prefix}-1.0.0-py3-none-any.whl"
        filebody = _get_whl_testdata(name=filename_prefix, version="1.0.0")

        storage_service.store.side_effect = _store_asserting(filebody)

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        # Ensure that a File object has been created.
        db_request.db.query(File).filter(File.filename == filename).one()

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

    @pytest.mark.parametrize(
        ("project_name", "filename_prefix", "version"),
        [
            ("flufl.enum", "flufl_enum", "1.0.0"),
            ("foo-.bar", "foo_bar", "1.0.0"),
        ],
    )
    def test_upload_succeeds_pep625_normalized_filename(
        self,
        monkeypatch,
        db_request,
        pyramid_config,
        project_name,
        filename_prefix,
        version,
        storage_service,
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create(name=project_name)
        RoleFactory.create(user=user, project=project)

        filename = f"{filename_prefix}-{version}.tar.gz"
        filebody = _TAR_GZ_PKG_TESTDATA

        storage_service.store.side_effect = _store_asserting(filebody)

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": version,
                "filetype": "sdist",
                "pyversion": "source",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        # Ensure that a File object has been created.
        db_request.db.query(File).filter(File.filename == filename).one()

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

    def test_upload_succeeds_with_wheel_after_sdist(
        self, tmpdir, monkeypatch, pyramid_config, db_request, storage_service, mocker
    ):
        monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))

        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"),
            release.version,
        )
        FileFactory.create(release=release, packagetype="sdist", filename=filename)
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}-cp34-none-any.whl".format(
            project.normalized_name.replace("-", "_"),
            release.version,
        )
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=release.version
        )
        filestoragehash = _storage_hash(filebody)

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        storage_service.store.side_effect = _store_asserting(filebody)
        db_request.find_service = mocker.Mock(
            side_effect=lambda svc, name=None, context=None: {
                IFileStorage: storage_service,
            }.get(svc)
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200
        assert db_request.find_service.call_args_list == [
            mock.call(IIntegrityService, context=None),
            mock.call(IFileStorage, name="archive"),
        ]
        assert storage_service.store.call_args_list == [
            mock.call(
                "/".join(
                    [
                        filestoragehash[:2],
                        filestoragehash[2:4],
                        filestoragehash[4:],
                        filename,
                    ]
                ),
                mock.ANY,
                meta={
                    "project": project.normalized_name,
                    "version": release.version,
                    "package-type": "bdist_wheel",
                    "python-version": "cp34",
                },
            ),
            mock.call(
                "/".join(
                    [
                        filestoragehash[:2],
                        filestoragehash[2:4],
                        filestoragehash[4:],
                        filename + ".metadata",
                    ]
                ),
                mock.ANY,
                meta={
                    "project": project.normalized_name,
                    "version": release.version,
                    "package-type": "bdist_wheel",
                    "python-version": "cp34",
                },
            ),
        ]

        # Ensure that a File object has been created.
        db_request.db.query(File).filter(
            (File.release == release) & (File.filename == filename)
        ).one()

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

        # Ensure that all of our journal entries have been created
        journals = (
            db_request.db.query(JournalEntry)
            .options(joinedload(JournalEntry.submitted_by))
            .order_by("submitted_date", "id")
            .all()
        )
        assert [(j.name, j.version, j.action, j.submitted_by) for j in journals] == [
            (
                release.project.name,
                release.version,
                f"add cp34 file {filename}",
                user,
            )
        ]

    @pytest.mark.parametrize(
        ("filename", "expected"),
        [
            (
                "foo-1.0.whl",
                "400 Invalid wheel filename (wrong number of parts): 'foo-1.0'",
            ),
            (
                "foo-1.0-q-py3-none-any.whl",
                "400 Invalid build number: q in 'foo-1.0-q-py3-none-any'",
            ),
            (
                "foo-0.0.4test1-py3-none-any.whl",
                (
                    "400 Invalid wheel filename (invalid version): "
                    "'foo-0.0.4test1-py3-none-any'"
                ),
            ),
            (
                "something.tar.gz",
                "400 Invalid source distribution filename: something.tar.gz",
            ),
        ],
    )
    def test_upload_fails_with_invalid_filename(
        self, monkeypatch, pyramid_config, db_request, filename, expected
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create(name="foo")
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filebody = _get_whl_testdata(name=project.name, version=release.version)

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel" if filename.endswith(".whl") else "sdist",
                "pyversion": "cp34" if filename.endswith(".whl") else "source",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == expected

    @pytest.mark.parametrize(
        "plat",
        [
            "linux_x86_64",
            "linux_x86_64.win32",
            "macosx_9_2_x86_64",
            "macosx_11_2_arm64",
            "macosx_16_2_arm64",
            "macosx_10_15_amd64",
            "macosx_28_0_arm64",
        ],
    )
    def test_upload_fails_with_unsupported_wheel_plat(
        self, monkeypatch, pyramid_config, db_request, plat
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = f"{project.name}-{release.version}-cp34-none-{plat}.whl"

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": "335c476dc930b959dda9ec82bd65ef19",
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(b"A fake file."),
                    type="application/tar",
                ),
            }
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert re.match(
            "400 Binary wheel .* has an unsupported platform tag .*", resp.status
        )

    def test_upload_fails_with_missing_record_wheel(
        self, monkeypatch, pyramid_config, db_request
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        temp_f = io.BytesIO()
        with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
            zfp.writestr("some_file", "some_data")

        filename = "{}-{}-cp34-none-any.whl".format(
            project.normalized_name.replace("-", "_"),
            release.version,
        )
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert re.match(
            "400 Wheel .* does not contain the required RECORD file: .*", resp.status
        )

    def test_upload_warns_with_mismatched_wheel_and_zip_contents(
        self, monkeypatch, pyramid_config, db_request, storage_service, mocker
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        temp_f = io.BytesIO()
        project_name = project.normalized_name.replace("-", "_")
        with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
            zfp.writestr("some_file", "some_data")
            zfp.writestr(f"{project_name}-{release.version}.dist-info/METADATA", "")
            zfp.writestr(
                f"{project_name}-{release.version}.dist-info/RECORD",
                f"{project_name}-{release.version}.dist-info/RECORD,",
            )

        filename = "{}-{}-cp34-none-any.whl".format(
            project.normalized_name.replace("-", "_"),
            release.version,
        )
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        send_email = mocker.patch.object(
            legacy, "send_wheel_record_mismatch_email", autospec=True
        )

        resp = legacy.file_upload(db_request)
        assert send_email.call_args_list == [
            mock.call(
                db_request,
                {user},
                project_name=project.name,
                filename=filename,
            )
        ]
        assert resp.status_code == 200

    def test_upload_record_does_not_warn_with_zip_dir(
        self, monkeypatch, pyramid_config, db_request, storage_service, mocker
    ):
        """
        ZIP archives can contain directory "members".
        These shouldn't cause a warning, as RECORD
        only contains files, not directories.
        """

        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        temp_f = io.BytesIO()
        project_name = project.normalized_name.replace("-", "_")
        with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
            zfp.mkdir("some-dir/")  # Directories!
            zfp.mkdir(f"{project_name}-{release.version}.dist-info/")

            zfp.writestr(f"{project_name}-{release.version}.dist-info/METADATA", "")
            zfp.writestr(
                f"{project_name}-{release.version}.dist-info/RECORD",
                dedent(
                    f"""\
                    {project_name}-{release.version}.dist-info/METADATA,
                    {project_name}-{release.version}.dist-info/RECORD,
                    """,
                ),
            )

        filename = "{}-{}-cp34-none-any.whl".format(
            project.normalized_name.replace("-", "_"),
            release.version,
        )
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        send_email = mocker.patch.object(
            legacy, "send_wheel_record_mismatch_email", autospec=True
        )

        resp = legacy.file_upload(db_request)

        send_email.assert_not_called()
        assert resp.status_code == 200

    def test_upload_record_does_not_warn_windows_path_separators(
        self, monkeypatch, pyramid_config, db_request, storage_service, mocker
    ):
        """
        RECORD files can use '/' or '\' for path separators.
        We should handle both and not send unnecessary emails.
        """

        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        temp_f = io.BytesIO()
        project_name = project.normalized_name.replace("-", "_")
        with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
            zfp.writestr(f"{project_name}-{release.version}.dist-info/METADATA", "")
            zfp.writestr(
                f"{project_name}-{release.version}.dist-info/RECORD",
                dedent(
                    f"""\
                {project_name}-{release.version}.dist-info\\METADATA,
                {project_name}-{release.version}.dist-info\\RECORD,
                """,
                ),
            )

        filename = "{}-{}-cp34-none-any.whl".format(
            project.normalized_name.replace("-", "_"),
            release.version,
        )
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        send_email = mocker.patch.object(
            legacy, "send_wheel_record_mismatch_email", autospec=True
        )

        resp = legacy.file_upload(db_request)

        send_email.assert_not_called()
        assert resp.status_code == 200

    @pytest.mark.parametrize("exempt_filename", ["RECORD.jws", "RECORD.p7s"])
    def test_upload_record_check_does_not_include_jws_p7s(
        self,
        monkeypatch,
        pyramid_config,
        db_request,
        exempt_filename,
        storage_service,
        mocker,
    ):
        """
        Certain filenames are required not to be included in RECORD
        (RECORD.jws, RECORD.p7s) so we can't warn if they aren't included in
        the RECORD.
        """

        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        temp_f = io.BytesIO()
        project_name = project.normalized_name.replace("-", "_")
        with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
            zfp.mkdir("some-dir/")  # Directories!
            zfp.mkdir(f"{project_name}-{release.version}.dist-info/")

            zfp.writestr(f"{project_name}-{release.version}.dist-info/METADATA", "")
            zfp.writestr(
                f"{project_name}-{release.version}.dist-info/{exempt_filename}", ""
            )
            zfp.writestr(
                f"{project_name}-{release.version}.dist-info/RECORD",
                dedent(
                    f"""\
                    {project_name}-{release.version}.dist-info/METADATA,
                    {project_name}-{release.version}.dist-info/RECORD,
                    """,
                ),
            )

        filename = "{}-{}-cp34-none-any.whl".format(
            project.normalized_name.replace("-", "_"),
            release.version,
        )
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        send_email = mocker.patch.object(
            legacy, "send_wheel_record_mismatch_email", autospec=True
        )

        resp = legacy.file_upload(db_request)

        send_email.assert_not_called()
        assert resp.status_code == 200

    @pytest.mark.parametrize("exempt_filename", ["RECORD.jws", "RECORD.p7s"])
    def test_upload_record_check_exclusions_only_in_dist_info(
        self,
        monkeypatch,
        pyramid_config,
        db_request,
        exempt_filename,
        storage_service,
        mocker,
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        temp_f = io.BytesIO()
        project_name = project.normalized_name.replace("-", "_")
        with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
            zfp.writestr("some_file", "some_data")
            zfp.writestr(f"{project_name}-{release.version}.dist-info/METADATA", "")
            zfp.writestr(f"not-dist-info/{exempt_filename}", "")
            zfp.writestr(
                f"{project_name}-{release.version}.dist-info/RECORD",
                f"{project_name}-{release.version}.dist-info/RECORD,",
            )

        filename = "{}-{}-cp34-none-any.whl".format(
            project.normalized_name.replace("-", "_"),
            release.version,
        )
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        send_email = mocker.patch.object(
            legacy, "send_wheel_record_mismatch_email", autospec=True
        )

        resp = legacy.file_upload(db_request)
        assert send_email.call_args_list == [
            mock.call(
                db_request,
                {user},
                project_name=project.name,
                filename=filename,
            )
        ]
        assert resp.status_code == 200

    def test_upload_fails_with_invalid_entrypoints_wheel(
        self, monkeypatch, pyramid_config, db_request
    ):
        """
        Uploading a wheel fails if the entry_points.txt file is invalid.
        """

        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        temp_f = io.BytesIO()
        project_name = project.normalized_name.replace("-", "_")
        with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
            zfp.writestr("some_file", "some_data")
            zfp.writestr(f"{project_name}-{release.version}.dist-info/METADATA", "")
            zfp.writestr(
                f"{project_name}-{release.version}.dist-info/entry_points.txt",
                "[console_scripts]\n/bin/evil = evil:main\n",
            )
            zfp.writestr(
                f"{project_name}-{release.version}.dist-info/RECORD",
                dedent(
                    f"""\
                    some_file,
                    {project_name}-{release.version}.dist-info/METADATA,
                    {project_name}-{release.version}.dist-info/entry_points.txt,
                    {project_name}-{release.version}.dist-info/RECORD,
                    """,
                ),
            )

        filename = f"{project_name}-{release.version}-cp34-none-any.whl"
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        with pytest.raises(HTTPBadRequest, match="has invalid entry points"):
            legacy.file_upload(db_request)

    def test_upload_fails_with_missing_metadata_wheel(
        self, monkeypatch, pyramid_config, db_request
    ):
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        temp_f = io.BytesIO()
        project_name = project.normalized_name.replace("-", "_")
        with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
            zfp.writestr("some_file", "some_data")
            zfp.writestr(
                f"{project_name}-{release.version}.dist-info/RECORD",
                dedent(
                    f"""\
                    some_file,
                    {project_name}-{release.version}.dist-info/RECORD,
                    """,
                ),
            )

        filename = f"{project_name}-{release.version}-cp34-none-any.whl"
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert re.match(
            "400 Wheel .* does not contain the required METADATA file: .*", resp.status
        )

    @pytest.mark.parametrize("filetype", ["bdist_wheel", "sdist"])
    def test_upload_fails_with_direct_dependency_in_artifact_metadata(
        self, pyramid_config, db_request, filetype
    ):
        """
        The form omits the direct dependency that the artifact's own metadata
        file (METADATA or PKG-INFO) declares.
        """
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        RoleFactory.create(user=user, project=project)

        project_name = project.normalized_name.replace("-", "_")
        version = "1.0"
        artifact_metadata = dedent(
            f"""\
            Metadata-Version: 2.4
            Name: {project.name}
            Version: {version}
            Provides-Extra: dev
            Requires-Dist: evil @ https://example.com/e.tar.gz ; extra == "dev"
            """,
        ).encode()

        temp_f = io.BytesIO()
        if filetype == "bdist_wheel":
            filename = f"{project_name}-{version}-py3-none-any.whl"
            dist_info = f"{project_name}-{version}.dist-info"
            with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
                zfp.writestr(f"{dist_info}/METADATA", artifact_metadata)
                zfp.writestr(f"{dist_info}/WHEEL", "Wheel-Version: 1.0\n")
                zfp.writestr(
                    f"{dist_info}/RECORD",
                    f"{dist_info}/METADATA,\n{dist_info}/WHEEL,\n{dist_info}/RECORD,\n",
                )
            expected = f"400 Wheel '{filename}' has invalid METADATA"
        else:
            filename = f"{project_name}-{version}.tar.gz"
            with tarfile.open(fileobj=temp_f, mode="w:gz") as tar:
                tar.add("/dev/null", arcname=f"{project_name}-{version}/setup.py")
                info = tarfile.TarInfo(f"{project_name}-{version}/PKG-INFO")
                info.size = len(artifact_metadata)
                tar.addfile(info, io.BytesIO(artifact_metadata))
            expected = f"400 Source distribution '{filename}' has invalid PKG-INFO"
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "2.4",
                "name": project.name,
                "version": version,
                "filetype": filetype,
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )
        if filetype == "bdist_wheel":
            db_request.POST.extend([("pyversion", "py3")])

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status.startswith(
            f"{expected} (requires-dist): Can't have direct dependency: "
            "'evil @ https://example.com/e.tar.gz ; extra == \"dev\"'. "
        )
        assert db_request.db.scalar(select(func.count()).select_from(File)) == 0

    @pytest.mark.parametrize("filetype", ["bdist_wheel", "sdist"])
    def test_upload_succeeds_with_dependencies_in_artifact_metadata(
        self, pyramid_config, db_request, storage_service, filetype, non_pax_email
    ):
        """A real dependency list in METADATA or PKG-INFO is accepted."""
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        RoleFactory.create(user=user, project=project)

        project_name = project.normalized_name.replace("-", "_")
        version = "1.0"
        artifact_metadata = dedent(
            f"""\
            Metadata-Version: 2.4
            Name: {project.name}
            Version: {version}
            Provides-Extra: dev
            Requires-Dist: foo>=1.0
            Requires-Dist: bar ; extra == "dev"
            Provides-Dist: baz
            """,
        ).encode()

        temp_f = io.BytesIO()
        if filetype == "bdist_wheel":
            filename = f"{project_name}-{version}-py3-none-any.whl"
            dist_info = f"{project_name}-{version}.dist-info"
            with zipfile.ZipFile(file=temp_f, mode="w") as zfp:
                zfp.writestr(f"{dist_info}/METADATA", artifact_metadata)
                zfp.writestr(f"{dist_info}/WHEEL", "Wheel-Version: 1.0\n")
                zfp.writestr(
                    f"{dist_info}/RECORD",
                    f"{dist_info}/METADATA,\n{dist_info}/WHEEL,\n{dist_info}/RECORD,\n",
                )
        else:
            filename = f"{project_name}-{version}.tar.gz"
            with tarfile.open(fileobj=temp_f, mode="w:gz") as tar:
                tar.add("/dev/null", arcname=f"{project_name}-{version}/setup.py")
                info = tarfile.TarInfo(f"{project_name}-{version}/PKG-INFO")
                info.size = len(artifact_metadata)
                tar.addfile(info, io.BytesIO(artifact_metadata))
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "2.4",
                "name": project.name,
                "version": version,
                "filetype": filetype,
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )
        if filetype == "bdist_wheel":
            db_request.POST.extend([("pyversion", "py3")])
        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200
        non_pax_email.assert_not_called()
        assert db_request.db.scalars(select(File).filter_by(filename=filename)).one()

    @pytest.mark.parametrize(
        "member_kind", ["directory", "symlink", "hardlink", "oversized"]
    )
    def test_upload_fails_when_sdist_pkg_info_is_not_a_regular_file(
        self, pyramid_config, db_request, member_kind, non_pax_email
    ):
        """
        _is_valid_dist_file only checks that a PKG-INFO member exists. Anything
        other than a bounded regular file is rejected before it is read.
        """
        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        RoleFactory.create(user=user, project=project)

        project_name = project.normalized_name.replace("-", "_")
        filename = f"{project_name}-1.0.tar.gz"
        temp_f = io.BytesIO()
        with tarfile.open(
            fileobj=temp_f, mode="w:gz", format=tarfile.GNU_FORMAT
        ) as tar:
            tar.add("/dev/null", arcname=f"{project_name}-1.0/setup.py")
            info = tarfile.TarInfo(f"{project_name}-1.0/PKG-INFO")
            if member_kind == "directory":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif member_kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "does-not-exist"
                tar.addfile(info)
            elif member_kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = f"{project_name}-1.0/setup.py"
                tar.addfile(info)
            else:
                content = b"\0" * (legacy.MAX_PKG_INFO_SIZE + 1)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        filebody = temp_f.getvalue()

        db_request.POST = MultiDict(
            {
                "metadata_version": "2.4",
                "name": project.name,
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        non_pax_email.assert_not_called()
        assert resp.status_code == 400
        assert resp.status == (
            f"400 Source distribution '{filename}' has invalid PKG-INFO: "
            f"{project_name}-1.0/PKG-INFO must be a regular file no larger "
            "than 10 MiB."
        )
        assert db_request.db.scalar(select(func.count()).select_from(File)) == 0

    def test_upload_updates_existing_project_name(
        self, pyramid_config, db_request, storage_service
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create(name="Package-Name")
        RoleFactory.create(user=user, project=project)

        new_project_name = "package_name"
        new_project_version = "1.1"
        filename = f"{new_project_name}-{new_project_version}.tar.gz"

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.1",
                "name": new_project_name,
                "version": new_project_version,
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        # Ensure that a Project object name has been updated.
        project = (
            db_request.db.query(Project).filter(Project.name == new_project_name).one()
        )

        # Ensure that a Release object has been created.
        release = (
            db_request.db.query(Release)
            .filter(
                (Release.project == project) & (Release.version == new_project_version)
            )
            .one()
        )

        assert release.uploaded_via == "warehouse-tests/6.6.6"

    @pytest.mark.parametrize(
        ("version", "expected_version"),
        [
            ("1.0", "1.0"),
            ("v1.0", "1.0"),
        ],
    )
    @pytest.mark.parametrize(
        "test_with_user",
        [
            True,
            False,
        ],
    )
    def test_upload_succeeds_creates_release(
        self,
        pyramid_config,
        db_request,
        version,
        expected_version,
        test_with_user,
        storage_service,
        mocker,
    ):

        project = ProjectFactory.create()
        if test_with_user:
            identity = UserFactory.create()
            EmailFactory.create(user=identity)
            RoleFactory.create(user=identity, project=project)
        else:
            publisher = GitHubPublisherFactory.create(projects=[project])
            claims = {"sha": "somesha"}
            identity = PublisherTokenContext(publisher, SignedClaims(claims))
            db_request.oidc_publisher = identity.publisher
            db_request.oidc_claims = identity.claims

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))
        db_request.db.add(Classifier(classifier="Programming Language :: Python"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )

        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.user = identity if test_with_user else None
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": version,
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.POST.extend(
            [
                ("classifiers", "Environment :: Other Environment"),
                ("classifiers", "Programming Language :: Python"),
                ("requires_dist", "foo"),
                ("requires_dist", "bar (>1.0)"),
                ("project_urls", "Test, https://example.com/"),
                ("requires_external", "Cheese (>1.0)"),
                ("provides", "testing"),
            ]
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        record_event = mocker.patch.object(HasEvents, "record_event", autospec=True)

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        # Ensure that a Release object has been created.
        release = (
            db_request.db.query(Release)
            .filter(
                (Release.project == project) & (Release.version == expected_version)
            )
            .one()
        )
        assert release.summary == "This is my summary!"
        assert release.classifiers == [
            "Environment :: Other Environment",
            "Programming Language :: Python",
        ]
        assert set(release.requires_dist) == {"foo", "bar>1.0"}
        assert release.project_urls == {"Test": "https://example.com/"}
        assert set(release.requires_external) == {"Cheese (>1.0)"}
        assert set(release.provides) == {"testing"}
        assert release.version == expected_version
        assert release.canonical_version == "1"
        assert release.uploaded_via == "warehouse-tests/6.6.6"

        # Ensure that a File object has been created.
        db_request.db.query(File).filter(
            (File.release == release) & (File.filename == filename)
        ).one()

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

        # Ensure that all of our journal entries have been created
        journals = (
            db_request.db.query(JournalEntry)
            .options(joinedload(JournalEntry.submitted_by))
            .order_by("submitted_date", "id")
            .all()
        )
        assert [(j.name, j.version, j.action, j.submitted_by) for j in journals] == [
            (
                release.project.name,
                release.version,
                "new release",
                identity if test_with_user else None,
            ),
            (
                release.project.name,
                release.version,
                f"add source file {filename}",
                identity if test_with_user else None,
            ),
        ]

        # Ensure that all of our events have been created
        release_event = {
            "submitted_by": (
                identity.username if test_with_user else "OpenID created token"
            ),
            "canonical_version": release.canonical_version,
            "publisher_url": (
                f"{identity.publisher.publisher_url()}/commit/somesha"
                if not test_with_user
                else None
            ),
            "uploaded_via_trusted_publisher": not test_with_user,
        }

        fileadd_event = {
            "filename": filename,
            "submitted_by": (
                identity.username if test_with_user else "OpenID created token"
            ),
            "canonical_version": release.canonical_version,
            "publisher_url": (
                f"{identity.publisher.publisher_url()}/commit/somesha"
                if not test_with_user
                else None
            ),
            "project_id": str(project.id),
            "uploaded_via_trusted_publisher": not test_with_user,
        }

        assert record_event.call_args_list == [
            mock.call(
                mock.ANY,
                tag=EventTag.Project.ReleaseAdd,
                request=db_request,
                additional=release_event,
            ),
            mock.call(
                mock.ANY,
                tag=EventTag.File.FileAdd,
                request=db_request,
                additional=fileadd_event,
            ),
        ]

    def test_upload_succeeds_with_valid_attestation(
        self,
        pyramid_config,
        db_request,
        integrity_service,
        storage_service,
        mocker,
    ):

        project = ProjectFactory.create()
        version = "1.0"
        publisher = GitHubPublisherFactory.create(projects=[project])
        claims = {
            "sha": "somesha",
            "repository": f"{publisher.repository_owner}/{publisher.repository_name}",
            "workflow": "workflow_name",
        }
        identity = PublisherTokenContext(publisher, SignedClaims(claims))
        db_request.oidc_publisher = identity.publisher
        db_request.oidc_claims = identity.claims

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))
        db_request.db.add(Classifier(classifier="Programming Language :: Python"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )
        attestation = Attestation(
            version=1,
            verification_material=VerificationMaterial(
                certificate="somebase64string", transparency_entries=[{}]
            ),
            envelope=Envelope(
                statement="somebase64string",
                signature="somebase64string",
            ),
        )

        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.user = None
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "attestations": f"[{attestation.model_dump_json()}]",
                "version": version,
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.find_service = lambda svc, name=None, context=None: {
            IIntegrityService: integrity_service,
            IFileStorage: storage_service,
        }.get(svc)

        mocker.patch.object(HasEvents, "record_event", autospec=True)
        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        db_request.metrics.increment.assert_any_call("warehouse.upload.attestations.ok")

        # The file was created and has an associated provenance object.
        file = db_request.db.query(File).filter(File.filename == filename).one()
        assert file.provenance is not None

    @pytest.mark.parametrize(
        "invalid_attestations",
        [
            # Bad top-level types.
            "",
            {},
            1,
            # Empty attestation sets not permitted.
            [],
            # Wrong version number.
            [
                {
                    "version": 2,
                    "verification_material": {
                        "certificate": "somebase64string",
                        "transparency_entries": [{}],
                    },
                    "envelope": {
                        "statement": "somebase64string",
                        "signature": "somebase64string",
                    },
                },
            ],
        ],
    )
    def test_upload_fails_attestation_error(
        self,
        pyramid_config,
        db_request,
        invalid_attestations,
        mocker,
    ):

        project = ProjectFactory.create()
        version = "1.0"
        publisher = GitHubPublisherFactory.create(projects=[project])
        claims = {
            "sha": "somesha",
            "repository": f"{publisher.repository_owner}/{publisher.repository_name}",
            "workflow": "workflow_name",
        }
        identity = PublisherTokenContext(publisher, SignedClaims(claims))
        db_request.oidc_publisher = identity.publisher
        db_request.oidc_claims = identity.claims

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))
        db_request.db.add(Classifier(classifier="Programming Language :: Python"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )

        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.user = None
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "attestations": json.dumps(invalid_attestations),
                "version": version,
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        mocker.patch.object(HasEvents, "record_event", autospec=True)

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status.startswith("400 Invalid attestations")

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://google.com", False),  # Totally different
            ("https://github.com/foo", False),  # Missing parts
            ("https://github.com/foo/bar/", True),  # Exactly the same
            ("https://github.com/foo/bar/readme.md", True),  # Additional parts
            ("https://github.com/foo/bar", True),  # Missing trailing slash
        ],
    )
    def test_new_release_url_verified(
        self, pyramid_config, db_request, url, expected, storage_service
    ):
        project = ProjectFactory.create()
        publisher = GitHubPublisherFactory.create(projects=[project])
        publisher.repository_owner = "foo"
        publisher.repository_name = "bar"
        claims = {"sha": "somesha"}
        identity = PublisherTokenContext(publisher, SignedClaims(claims))
        db_request.oidc_publisher = identity.publisher
        db_request.oidc_claims = identity.claims

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))
        db_request.db.add(Classifier(classifier="Programming Language :: Python"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )

        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0",
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.POST.extend(
            [
                ("classifiers", "Environment :: Other Environment"),
                ("classifiers", "Programming Language :: Python"),
                ("requires_dist", "foo"),
                ("requires_dist", "bar (>1.0)"),
                ("project_urls", f"Test, {url}"),
                ("requires_external", "Cheese (>1.0)"),
                ("provides", "testing"),
            ]
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        legacy.file_upload(db_request)
        release_db = (
            db_request.db.query(Release).filter(Release.project == project).one()
        )
        assert release_db.urls_by_verify_status(verified=expected) == {"Test": url}
        assert not release_db.urls_by_verify_status(verified=not expected)

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://google.com", False),  # Totally different
            ("https://github.com/foo", False),  # Missing parts
            ("https://github.com/foo/bar/", True),  # Exactly the same
            ("https://github.com/foo/bar/readme.md", True),  # Additional parts
            ("https://github.com/foo/bar", True),  # Missing trailing slash
        ],
    )
    def test_new_release_homepage_download_urls_verified(
        self, pyramid_config, db_request, url, expected, storage_service
    ):
        project = ProjectFactory.create()
        publisher = GitHubPublisherFactory.create(projects=[project])
        publisher.repository_owner = "foo"
        publisher.repository_name = "bar"
        claims = {"sha": "somesha"}
        identity = PublisherTokenContext(publisher, SignedClaims(claims))
        db_request.oidc_publisher = identity.publisher
        db_request.oidc_claims = identity.claims

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))
        db_request.db.add(Classifier(classifier="Programming Language :: Python"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )

        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0",
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.POST.extend(
            [
                ("classifiers", "Environment :: Other Environment"),
                ("classifiers", "Programming Language :: Python"),
                ("requires_dist", "foo"),
                ("requires_dist", "bar (>1.0)"),
                ("home_page", url),
                ("download_url", url),
                ("requires_external", "Cheese (>1.0)"),
                ("provides", "testing"),
            ]
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        legacy.file_upload(db_request)
        release_db = (
            db_request.db.query(Release).filter(Release.project == project).one()
        )
        assert release_db.urls_by_verify_status(verified=expected) == {
            "Homepage": url,
            "Download": url,
        }
        assert not release_db.urls_by_verify_status(verified=not expected)

    @pytest.mark.parametrize(
        ("home_page_verified", "download_url_verified"),
        [(False, False), (False, True), (True, False), (True, True)],
    )
    def test_new_publisher_verifies_existing_release_url(
        self,
        pyramid_config,
        db_request,
        home_page_verified,
        download_url_verified,
        storage_service,
    ):
        repo_name = "my_new_repo"
        verified_url = "https://github.com/foo/bar"
        unverified_url = f"https://github.com/foo/{repo_name}"

        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        # We start with an existing release, with one verified URL and some unverified
        # URLs. Uploading a new file with a Trusted Publisher that matches the
        # unverified URLs should mark them as verified.
        release.project_urls = {
            "verified_url": {"url": verified_url, "verified": True},
            "unverified_url": {"url": unverified_url, "verified": False},
        }
        release.home_page = verified_url if home_page_verified else unverified_url
        release.home_page_verified = home_page_verified
        release.download_url = verified_url if download_url_verified else unverified_url
        release.download_url_verified = download_url_verified

        publisher = GitHubPublisherFactory.create(projects=[project])
        publisher.repository_owner = "foo"
        publisher.repository_name = repo_name
        claims = {"sha": "somesha"}
        identity = PublisherTokenContext(publisher, SignedClaims(claims))
        db_request.oidc_publisher = identity.publisher
        db_request.oidc_claims = identity.claims

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))
        db_request.db.add(Classifier(classifier="Programming Language :: Python"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )

        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0",
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.POST.extend(
            [
                ("classifiers", "Environment :: Other Environment"),
                ("classifiers", "Programming Language :: Python"),
                ("requires_dist", "foo"),
                ("requires_dist", "bar (>1.0)"),
                ("requires_external", "Cheese (>1.0)"),
                ("provides", "testing"),
                ("home_page", verified_url if home_page_verified else unverified_url),
                (
                    "download_url",
                    verified_url if download_url_verified else unverified_url,
                ),
            ]
        )
        db_request.POST.add("project_urls", f"verified_url, {verified_url}")
        db_request.POST.add("project_urls", f"unverified_url, {unverified_url}")

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        legacy.file_upload(db_request)

        # After successful upload, the Release should have now all URLs verified
        release_db = (
            db_request.db.query(Release).filter(Release.project == project).one()
        )

        assert release_db.urls_by_verify_status(verified=True) == {
            "unverified_url": unverified_url,
            "verified_url": verified_url,
            "Homepage": release.home_page,
            "Download": release.download_url,
        }
        assert not release_db.urls_by_verify_status(verified=False)

    def test_retroactive_verification_requires_url_match(
        self,
        pyramid_config,
        db_request,
        storage_service,
    ):
        """
        Retroactive verification of home_page and download_url must only
        grant the verified badge when the URL in the new upload matches
        the URL already stored on the release. A second upload with a
        different (verifiable) URL must not verify the original stored URL.
        """
        stored_url = "https://attacker.example.com"
        publisher_url = "https://github.com/foo/my_new_repo"

        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        # Simulate first upload: stored URLs are unverified
        release.home_page = stored_url
        release.home_page_verified = False
        release.download_url = stored_url
        release.download_url_verified = False
        release.project_urls = {}

        publisher = GitHubPublisherFactory.create(
            projects=[project],
            repository_owner="foo",
            repository_name="my_new_repo",
        )
        claims = {"sha": "somesha"}
        identity = PublisherTokenContext(publisher, SignedClaims(claims))
        db_request.oidc_publisher = identity.publisher
        db_request.oidc_claims = identity.claims

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))
        db_request.db.add(Classifier(classifier="Programming Language :: Python"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )

        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0",
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.POST.extend(
            [
                ("classifiers", "Environment :: Other Environment"),
                ("classifiers", "Programming Language :: Python"),
                ("requires_dist", "foo"),
                ("requires_dist", "bar (>1.0)"),
                ("requires_external", "Cheese (>1.0)"),
                ("provides", "testing"),
                # Second upload sends a DIFFERENT, verifiable URL
                ("home_page", publisher_url),
                ("download_url", publisher_url),
            ]
        )
        # At least one project_url is required for the retroactive verification
        # block to execute (it's guarded by `if not is_new_release and project_urls`)
        db_request.POST.add("project_urls", f"Source, {publisher_url}")

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        legacy.file_upload(db_request)

        release_db = (
            db_request.db.query(Release).filter(Release.project == project).one()
        )

        # The stored URLs don't match the uploaded URLs, so they must
        # remain unverified even though the uploaded URLs are verifiable.
        assert release_db.home_page == stored_url
        assert release_db.home_page_verified is False
        assert release_db.download_url == stored_url
        assert release_db.download_url_verified is False

    def test_new_release_email_verified(
        self, pyramid_config, db_request, storage_service
    ):
        owner = UserFactory.create()
        maintainer = UserFactory.create()

        EmailFactory.create(
            user=owner,
            email="owner@example.com",
            verified=True,
            primary=True,
            public=True,
        )
        EmailFactory.create(user=maintainer, email="maintainer@example.com")
        project = ProjectFactory.create()
        RoleFactory.create(user=owner, project=project)
        RoleFactory.create(user=maintainer, project=project, role_name="Maintainer")

        publisher = GitHubPublisherFactory.create(projects=[project])
        publisher.repository_owner = "foo"
        publisher.repository_name = "bar"
        claims = {"sha": "somesha"}
        identity = PublisherTokenContext(publisher, SignedClaims(claims))
        db_request.oidc_publisher = identity.publisher
        db_request.oidc_claims = identity.claims

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))
        db_request.db.add(Classifier(classifier="Programming Language :: Python"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )

        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0",
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.POST.extend(
            [
                ("classifiers", "Environment :: Other Environment"),
                ("classifiers", "Programming Language :: Python"),
                ("requires_dist", "foo"),
                ("requires_dist", "bar (>1.0)"),
                ("requires_external", "Cheese (>1.0)"),
                ("provides", "testing"),
                ("author_email", "owner@example.com"),
                ("maintainer_email", "unverified@example.com"),
            ]
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        legacy.file_upload(db_request)
        release_db = (
            db_request.db.query(Release).filter(Release.project == project).one()
        )
        assert release_db.author_email_verified
        assert not release_db.maintainer_email_verified

    @pytest.mark.parametrize(
        ("version", "expected_version"),
        [
            ("1.0", "1.0"),
            ("v1.0", "1.0"),
        ],
    )
    def test_upload_succeeds_creates_release_metadata_2_3(
        self, pyramid_config, db_request, version, expected_version, storage_service
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        RoleFactory.create(user=user, project=project)

        db_request.db.add(Classifier(classifier="Environment :: Other Environment"))
        db_request.db.add(Classifier(classifier="Programming Language :: Python"))

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "2.3",
                "name": project.name,
                "version": version,
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
                "supported_platform": "i386-win32-2791",
            }
        )
        db_request.POST.extend(
            [
                ("classifiers", "Environment :: Other Environment"),
                ("classifiers", "Programming Language :: Python"),
                ("requires_dist", "foo"),
                ("requires_dist", "bar (>1.0)"),
                ("project_urls", "Test, https://example.com/"),
                ("requires_external", "Cheese (>1.0)"),
                ("provides_extra", "testing"),
                ("provides_extra", "plugin"),
                ("dynamic", "Supported-Platform"),
            ]
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        # Ensure that a Release object has been created.
        release = (
            db_request.db.query(Release)
            .filter(
                (Release.project == project) & (Release.version == expected_version)
            )
            .one()
        )
        assert release.summary == "This is my summary!"
        assert release.classifiers == [
            "Environment :: Other Environment",
            "Programming Language :: Python",
        ]
        assert set(release.requires_dist) == {"foo", "bar>1.0"}
        assert release.project_urls == {"Test": "https://example.com/"}
        assert set(release.requires_external) == {"Cheese (>1.0)"}
        assert release.version == expected_version
        assert release.canonical_version == "1"
        assert release.uploaded_via == "warehouse-tests/6.6.6"
        assert set(release.provides_extra) == {"testing", "plugin"}
        assert set(release.dynamic) == {"Supported-Platform"}

        # Ensure that a File object has been created.
        db_request.db.query(File).filter(
            (File.release == release) & (File.filename == filename)
        ).one()

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

        # Ensure that all of our journal entries have been created
        journals = (
            db_request.db.query(JournalEntry)
            .options(joinedload(JournalEntry.submitted_by))
            .order_by("submitted_date", "id")
            .all()
        )
        assert [(j.name, j.version, j.action, j.submitted_by) for j in journals] == [
            (
                release.project.name,
                release.version,
                "new release",
                user,
            ),
            (
                release.project.name,
                release.version,
                f"add source file {filename}",
                user,
            ),
        ]

    def test_all_valid_classifiers_can_be_created(self, db_request):
        for classifier in classifiers:
            db_request.db.add(Classifier(classifier=classifier))
        db_request.db.commit()

    @pytest.mark.parametrize("parent_classifier", ["private", "Private", "PrIvAtE"])
    def test_private_classifiers_cannot_be_created(self, db_request, parent_classifier):
        db_request.db.add(Classifier(classifier=f"{parent_classifier} :: Foo"))
        with pytest.raises(psycopg.errors.CheckViolation):
            db_request.db.commit()

    def test_equivalent_version_one_release(
        self, pyramid_config, db_request, storage_service
    ):
        """
        Test that if a release with a version like '1.0' exists, that a future
        upload with an equivalent version like '1.0.0' will not make a second
        release
        """

        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename="{}-{}.tar.gz".format(
                        project.normalized_name.replace("-", "_"), "1.0.0"
                    ),
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        # Ensure that a Release object has been created.
        releases = db_request.db.query(Release).filter(Release.project == project).all()

        # Asset that only one release has been created
        assert releases == [release]

    def test_equivalent_canonical_versions(
        self, pyramid_config, db_request, storage_service
    ):
        """
        Test that if more than one release with equivalent canonical versions
        exists, we use the one that is an exact match
        """

        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release_a = ReleaseFactory.create(project=project, version="1.0")
        release_b = ReleaseFactory.create(project=project, version="1.0.0")
        RoleFactory.create(user=user, project=project)

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "summary": "This is my summary!",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename="{}-{}.tar.gz".format(
                        project.normalized_name.replace("-", "_"), "1.0.0"
                    ),
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        legacy.file_upload(db_request)

        assert len(release_a.files.all()) == 0
        assert len(release_b.files.all()) == 1

    def test_upload_fails_nonuser_identity_cannot_create_project(
        self, pyramid_config, db_request, storage_service
    ):
        publisher = GitHubPublisherFactory.create()

        filename = "{}-{}.tar.gz".format("example", "1.0")

        pyramid_config.testing_securitypolicy(identity=publisher)
        db_request.user = None
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": "example",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            "400 Non-user identities cannot create new projects. "
            "This was probably caused by successfully using a pending "
            "publisher but specifying the project name incorrectly (either "
            "in the publisher or in your project's metadata). Please ensure "
            "that both match. "
            "See: https://docs.pypi.org/trusted-publishers/troubleshooting/"
        )

    @pytest.mark.parametrize(
        ("failing_limiter", "remote_addr"),
        [
            ("project.create.ip", "127.0.0.1"),
            ("project.create.user", "127.0.0.1"),
            ("project.create.user", None),
        ],
    )
    def test_upload_new_project_fails_ratelimited(
        self,
        pyramid_config,
        db_request,
        project_service,
        failing_limiter,
        remote_addr,
        storage_service,
        mocker,
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)

        filename = "{}-{}.tar.gz".format("example", "1.0")

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": "example",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.remote_addr = remote_addr

        limiter = mocker.create_autospec(DummyRateLimiter, instance=True)
        limiter.test.return_value = False
        limiter.hit.return_value = False
        limiter.resets_in.return_value = dt.timedelta(seconds=60)
        limiter.get_window_stats.return_value = []
        limiter.override.return_value = limiter
        project_service.ratelimiters[failing_limiter] = limiter
        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IProjectService: project_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        with pytest.raises(HTTPTooManyRequests) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 429
        assert resp.status == ("429 Too many new projects created")

    def test_upload_new_project_failure_spends_attempt_not_creation_limit(
        self, pyramid_config, db_request, project_service, storage_service, mocker
    ):
        """
        This test checks that a failed upload rolls back its new project, so it
        spends an attempt but not the uploader's creation quota.
        """
        user = UserFactory.create()
        EmailFactory.create(user=user)

        filename = "{}-{}.tar.gz".format("example", "1.0")

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": "example",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": "0" * 32,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        creation_limiter = mocker.create_autospec(DummyRateLimiter, instance=True)
        creation_limiter.test.return_value = True
        creation_limiter.get_window_stats.return_value = []
        creation_limiter.override.return_value = creation_limiter
        attempt_limiter = mocker.create_autospec(DummyRateLimiter, instance=True)
        attempt_limiter.test.return_value = True
        attempt_limiter.hit.return_value = True
        attempt_limiter.get_window_stats.return_value = []
        attempt_limiter.override.return_value = attempt_limiter
        project_service.ratelimiters["project.create.user"] = creation_limiter
        project_service.ratelimiters["project.create.attempt.user"] = attempt_limiter
        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IProjectService: project_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        assert excinfo.value.status == (
            "400 The digest supplied does not match a digest calculated "
            "from the uploaded file."
        )
        attempt_limiter.hit.assert_called_once_with(user.id)
        creation_limiter.hit.assert_not_called()

    def test_upload_succeeds_creates_project(
        self, pyramid_config, db_request, project_service, storage_service
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)

        filename = "{}-{}.tar.gz".format("example", "1.0")

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": "example",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IProjectService: project_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        # Ensure that a Project object has been created.
        project = db_request.db.query(Project).filter(Project.name == "example").one()

        # Ensure that a Role with the user as owner has been created.
        role = (
            db_request.db.query(Role)
            .filter((Role.user == user) & (Role.project == project))
            .one()
        )
        assert role.role_name == "Owner"

        # Ensure that a Release object has been created.
        release = (
            db_request.db.query(Release)
            .filter((Release.project == project) & (Release.version == "1.0"))
            .one()
        )

        assert release.uploaded_via == "warehouse-tests/6.6.6"

        # Ensure that a File object has been created.
        db_request.db.query(File).filter(
            (File.release == release) & (File.filename == filename)
        ).one()

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

        # Ensure that all of our journal entries have been created
        journals = (
            db_request.db.query(JournalEntry)
            .options(joinedload(JournalEntry.submitted_by))
            .order_by("submitted_date", "id")
            .all()
        )
        assert [(j.name, j.version, j.action, j.submitted_by) for j in journals] == [
            ("example", None, "create", user),
            ("example", None, f"add Owner {user.username}", user),
            ("example", "1.0", "new release", user),
            ("example", "1.0", "add source file example-1.0.tar.gz", user),
        ]

    @staticmethod
    def _prepare_organization_upload(
        pyramid_config,
        db_request,
        identity,
        *,
        organization,
        project_service=None,
        storage_service=None,
        organization_service=None,
        permissive=True,
    ):
        """Prepare an upload of example-1.0 that names `organization`."""
        pyramid_config.testing_securitypolicy(identity=identity, permissive=permissive)
        db_request.user = (
            None if isinstance(identity, PublisherTokenContext) else identity
        )
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": "example",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "organization": organization,
                "content": _content_field(
                    filename="example-1.0.tar.gz",
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )
        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IOrganizationService: organization_service,
            IProjectService: project_service,
        }.get(svc)

    def test_upload_succeeds_creates_project_in_organization(
        self,
        pyramid_config,
        db_request,
        monkeypatch,
        organization_service,
        project_service,
        storage_service,
    ):
        user = UserFactory.create(with_verified_primary_email=True)
        organization = OrganizationFactory.create(name="Example-Org")
        OrganizationRoleFactory.create(
            organization=organization, user=user, role_name=OrganizationRoleType.Owner
        )
        notify = mock.Mock()
        monkeypatch.setattr(legacy, "add_organization_project_and_notify", notify)

        # The organization name is resolved the same way the web UI does it, so it
        # doesn't need to match the canonical spelling exactly.
        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            user,
            organization="example_org",
            project_service=project_service,
            storage_service=storage_service,
            organization_service=organization_service,
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        project = db_request.db.query(Project).filter(Project.name == "example").one()

        # The project belongs to the organization, and the uploader has no role.
        assert project.organization == organization
        assert db_request.db.query(Role).filter(Role.project == project).count() == 0

        # The link was made by `create_project()`, so the helper must not link again.
        assert notify.call_args_list == [
            mock.call(db_request, organization, project, link=False)
        ]

        journals = (
            db_request.db.query(JournalEntry)
            .options(joinedload(JournalEntry.submitted_by))
            .order_by("submitted_date", "id")
            .all()
        )
        assert [(j.name, j.version, j.action, j.submitted_by) for j in journals] == [
            ("example", None, "create", user),
            ("example", "1.0", "new release", user),
            ("example", "1.0", "add source file example-1.0.tar.gz", user),
        ]

    @pytest.mark.parametrize("organization", [None, ""])
    def test_upload_without_organization_creates_user_owned_project(
        self,
        pyramid_config,
        db_request,
        monkeypatch,
        project_service,
        storage_service,
        organization,
    ):
        user = UserFactory.create(with_verified_primary_email=True)
        notify = mock.Mock()
        monkeypatch.setattr(legacy, "add_organization_project_and_notify", notify)

        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            user,
            organization=organization,
            project_service=project_service,
            storage_service=storage_service,
        )
        if organization is None:
            del db_request.POST["organization"]

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200
        project = db_request.db.query(Project).filter(Project.name == "example").one()
        assert project.organization is None
        role = db_request.db.query(Role).filter(Role.project == project).one()
        assert (role.user, role.role_name) == (user, "Owner")
        assert notify.call_args_list == []

    def test_upload_fails_creating_project_in_unknown_organization(
        self, pyramid_config, db_request, organization_service, project_service
    ):
        user = UserFactory.create(with_verified_primary_email=True)
        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            user,
            organization="no-such-org",
            project_service=project_service,
            organization_service=organization_service,
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        assert excinfo.value.status == "400 Organization 'no-such-org' does not exist."
        assert db_request.db.query(Project).count() == 0
        assert db_request.metrics.increment.call_args_list[-1] == mock.call(
            "warehouse.upload.failed", tags=["reason:org-not-found"]
        )

    @pytest.mark.parametrize(
        "role_name",
        [
            None,
            OrganizationRoleType.Manager,
            OrganizationRoleType.Member,
            OrganizationRoleType.BillingManager,
        ],
    )
    def test_upload_fails_creating_project_in_organization_without_ownership(
        self,
        pyramid_config,
        db_request,
        organization_service,
        project_service,
        role_name,
    ):
        user = UserFactory.create(with_verified_primary_email=True)
        organization = OrganizationFactory.create(name="example-org")
        if role_name is not None:
            OrganizationRoleFactory.create(
                organization=organization, user=user, role_name=role_name
            )
        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            user,
            organization="example-org",
            project_service=project_service,
            organization_service=organization_service,
        )

        with pytest.raises(HTTPForbidden) as excinfo:
            legacy.file_upload(db_request)

        assert excinfo.value.status == (
            f"403 The user {user.username!r} isn't allowed to create projects in "
            "organization 'example-org'. Only organization owners can create new "
            "projects when uploading."
        )
        assert db_request.db.query(Project).count() == 0
        assert db_request.metrics.increment.call_args_list[-1] == mock.call(
            "warehouse.upload.failed", tags=["reason:org-permission-denied"]
        )

    @pytest.mark.parametrize(
        "organization_kwargs",
        [
            pytest.param({"is_active": False}, id="deactivated"),
            pytest.param({"orgtype": "Company"}, id="company-without-billing"),
        ],
    )
    def test_upload_fails_creating_project_in_inactive_organization(
        self,
        pyramid_config,
        db_request,
        organization_service,
        project_service,
        organization_kwargs,
    ):
        user = UserFactory.create(with_verified_primary_email=True)
        organization = OrganizationFactory.create(
            name="example-org", **organization_kwargs
        )
        OrganizationRoleFactory.create(
            organization=organization, user=user, role_name=OrganizationRoleType.Owner
        )
        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            user,
            organization="example-org",
            project_service=project_service,
            organization_service=organization_service,
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        assert excinfo.value.status == (
            "400 Organization 'example-org' is inactive. "
            "This may be due to inactive billing for Company Organizations, "
            "or administrator intervention for Community Organizations. "
            "Please contact support+orgs@pypi.org."
        )
        assert db_request.db.query(Project).count() == 0
        assert db_request.metrics.increment.call_args_list[-1] == mock.call(
            "warehouse.upload.failed", tags=["reason:org-not-active"]
        )

    def test_upload_creates_project_in_organization_by_previous_name(
        self,
        pyramid_config,
        db_request,
        monkeypatch,
        organization_service,
        project_service,
        storage_service,
    ):
        user = UserFactory.create(with_verified_primary_email=True)
        organization = OrganizationFactory.create(name="new-org")
        OrganizationNameCatalogFactory.create(
            normalized_name="old-org", organization_id=organization.id
        )
        OrganizationRoleFactory.create(
            organization=organization, user=user, role_name=OrganizationRoleType.Owner
        )
        monkeypatch.setattr(legacy, "add_organization_project_and_notify", mock.Mock())
        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            user,
            organization="Old_Org",
            project_service=project_service,
            storage_service=storage_service,
            organization_service=organization_service,
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200
        project = db_request.db.query(Project).filter(Project.name == "example").one()
        assert project.organization == organization

    def test_upload_rejected_after_creating_project_only_queues_notification(
        self,
        pyramid_config,
        db_request,
        organization_service,
        project_service,
        storage_service,
        make_email_renderers,
        send_email,
    ):
        make_email_renderers("organization-project-added")
        user = UserFactory.create(with_verified_primary_email=True)
        organization = OrganizationFactory.create(name="example-org")
        OrganizationRoleFactory.create(
            organization=organization, user=user, role_name=OrganizationRoleType.Owner
        )
        # A non-permissive policy rejects the upload after the project was created
        # in the organization and its owners notified.
        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            user,
            organization="example-org",
            project_service=project_service,
            storage_service=storage_service,
            organization_service=organization_service,
            permissive=False,
        )
        db_request.help_url = mock.Mock(return_value="/the/help/url/")

        with pytest.raises(HTTPForbidden):
            legacy.file_upload(db_request)

        # The notification was only queued as a task, which is sent after the
        # transaction commits, so the rejected upload's rollback discards it along
        # with the project and its events.
        db_request.task.assert_any_call(send_email)
        send_email.delay.assert_any_call(
            f"{user.name} <{user.email}>", mock.ANY, mock.ANY
        )

    def test_upload_succeeds_for_project_in_named_organization(
        self, pyramid_config, db_request, organization_service, storage_service
    ):
        user = UserFactory.create(with_verified_primary_email=True)
        organization = OrganizationFactory.create(name="Example-Org")
        project = ProjectFactory.create(name="example")
        OrganizationProjectFactory.create(organization=organization, project=project)
        RoleFactory.create(user=user, project=project)

        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            user,
            organization="example_org",
            storage_service=storage_service,
            organization_service=organization_service,
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200
        assert project.organization == organization
        assert len(project.releases) == 1

    @pytest.mark.parametrize("in_other_organization", [True, False])
    @pytest.mark.parametrize("trusted_publisher", [True, False])
    def test_upload_fails_for_project_not_in_named_organization(
        self,
        pyramid_config,
        db_request,
        organization_service,
        in_other_organization,
        trusted_publisher,
    ):
        OrganizationFactory.create(name="example-org")
        project = ProjectFactory.create(name="example")
        if in_other_organization:
            OrganizationProjectFactory.create(project=project)

        if trusted_publisher:
            publisher = GitHubPublisherFactory.create(projects=[project])
            identity = PublisherTokenContext(publisher, SignedClaims({"sha": "sha"}))
            db_request.oidc_publisher = identity.publisher
            db_request.oidc_claims = identity.claims
        else:
            identity = UserFactory.create(with_verified_primary_email=True)
            RoleFactory.create(user=identity, project=project)

        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            identity,
            organization="example-org",
            organization_service=organization_service,
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        assert excinfo.value.status == (
            "400 Project 'example' is not owned by organization 'example-org'."
        )
        assert db_request.metrics.increment.call_args_list[-1] == mock.call(
            "warehouse.upload.failed", tags=["reason:org-mismatch"]
        )
        assert project.releases == []

    def test_upload_fails_for_existing_project_with_unknown_organization(
        self, pyramid_config, db_request, organization_service
    ):
        user = UserFactory.create(with_verified_primary_email=True)
        project = ProjectFactory.create(name="example")
        RoleFactory.create(user=user, project=project)

        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            user,
            organization="no-such-org",
            organization_service=organization_service,
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        assert excinfo.value.status == "400 Organization 'no-such-org' does not exist."

    def test_upload_without_permission_fails_before_organization_check(
        self, pyramid_config, db_request, organization_service
    ):
        # A caller without upload permission must get the permission error, not
        # a mismatch error that would reveal the project's organization.
        user = UserFactory.create(with_verified_primary_email=True)
        OrganizationFactory.create(name="example-org")
        OrganizationProjectFactory.create(project=ProjectFactory.create(name="example"))

        self._prepare_organization_upload(
            pyramid_config,
            db_request,
            user,
            organization="example-org",
            organization_service=organization_service,
            permissive=False,
        )
        db_request.help_url = mock.Mock(return_value="/the/help/url/")

        with pytest.raises(HTTPForbidden):
            legacy.file_upload(db_request)

        assert db_request.metrics.increment.call_args_list[-1] == mock.call(
            "warehouse.upload.failed", tags=["reason:permission-denied"]
        )

    def test_upload_succeeds_with_gpg_signature_field(
        self, pyramid_config, db_request, project_service, storage_service
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)

        filename = "{}-{}.tar.gz".format("example", "1.0")

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": "example",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
                "gpg_signature": "...",
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IProjectService: project_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

    def test_upload_purges_legacy(
        self,
        pyramid_config,
        db_request,
        project_service,
        storage_service,
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)

        filename = "{}-{}.tar.gz".format("example", "1.0")

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": "example",
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IProjectService: project_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

    @pytest.mark.parametrize(
        # The only case where we expect the warning email to be sent is the first one:
        # A project that has a trusted publisher, with an upload authenticated using an
        # API token, where the warning has not already been sent.
        (
            "has_trusted_publisher",
            "auth_with_api_token",
            "warning_already_sent",
            "expect_warning",
        ),
        [
            (True, True, False, True),
            (True, False, False, False),
            (False, True, False, False),
            (True, True, True, False),
            (True, False, True, False),
            (False, True, True, False),
        ],
    )
    def test_upload_with_token_api_warns_if_trusted_publisher_configured(
        self,
        pyramid_config,
        db_request,
        project_service,
        macaroon_service,
        has_trusted_publisher,
        auth_with_api_token,
        warning_already_sent,
        expect_warning,
        storage_service,
        mocker,
    ):
        # Sanity check: If we're not authenticating with an API token,
        # that means we have at least one trusted publisher
        assert auth_with_api_token or has_trusted_publisher

        project = ProjectFactory.create()
        publisher = None
        owner = UserFactory.create()
        maintainer = UserFactory.create()
        RoleFactory.create(user=owner, project=project, role_name="Owner")
        RoleFactory.create(user=maintainer, project=project, role_name="Maintainer")

        if has_trusted_publisher:
            publisher = GitHubPublisherFactory.create(projects=[project])
            project.oidc_publishers = [publisher]

        if auth_with_api_token:
            EmailFactory.create(user=maintainer)
            db_request.user = maintainer
            _, macaroon = macaroon_service.create_macaroon(
                "fake location",
                "fake description",
                [caveats.RequestUser(user_id=str(maintainer.id))],
                user_id=maintainer.id,
            )
            identity = UserContext(maintainer, macaroon)
        else:
            claims = {"sha": "somesha"}
            identity = PublisherTokenContext(publisher, SignedClaims(claims))
            db_request.oidc_publisher = identity.publisher
            db_request.oidc_claims = identity.claims
            db_request.user = None
            _, macaroon = macaroon_service.create_macaroon(
                "fake location",
                "fake description",
                [
                    caveats.OIDCPublisher(
                        oidc_publisher_id=str(publisher.id), oidc_claims=identity.claims
                    )
                ],
                oidc_publisher_id=str(publisher.id),
            )
        if warning_already_sent:
            db_request.db.add(
                ProjectMacaroonWarningAssociation(
                    macaroon_id=macaroon.id,
                    project_id=project.id,
                )
            )

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )

        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
                    type="application/tar",
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IMacaroonService: macaroon_service,
            IProjectService: project_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        send_email = mocker.patch.object(
            legacy,
            "send_api_token_used_in_trusted_publisher_project_email",
            autospec=True,
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        warning_exists = db_request.db.query(
            exists().where(
                and_(
                    ProjectMacaroonWarningAssociation.macaroon_id == macaroon.id,
                    ProjectMacaroonWarningAssociation.project_id == project.id,
                )
            )
        ).scalar()
        if expect_warning:
            assert send_email.call_args_list == [
                mock.call(
                    db_request,
                    {owner, maintainer},
                    project_name=project.name,
                    token_owner_username=maintainer.username,
                    token_name=macaroon.description,
                )
            ]
            assert warning_exists
        else:
            send_email.assert_not_called()
            if not warning_already_sent:
                assert not warning_exists

    @pytest.mark.parametrize(
        ("project_name", "status"),
        [
            (
                "Some_Thing",
                (
                    "400 Filename 'Some_Thing-1.0-py3-none-any.whl' should contain "
                    "the normalized project name 'some_thing', not 'Some_Thing'."
                ),
            ),
            (
                "some.thing",
                (
                    "400 Filename 'some.thing-1.0-py3-none-any.whl' should contain "
                    "the normalized project name 'some_thing', not 'some.thing'."
                ),
            ),
        ],
    )
    def test_upload_fails_pep427(
        self,
        monkeypatch,
        pyramid_config,
        db_request,
        metrics,
        project_service,
        macaroon_service,
        project_name,
        status,
        storage_service,
    ):
        project = ProjectFactory.create(name=project_name)
        owner = UserFactory.create()
        maintainer = UserFactory.create()
        RoleFactory.create(user=owner, project=project, role_name="Owner")
        RoleFactory.create(user=maintainer, project=project, role_name="Maintainer")

        pyramid_config.testing_securitypolicy(identity=owner)

        filename = "{}-{}-py3-none-any.whl".format(project.name, "1.0")
        data = _get_whl_testdata(name=project.name, version="1.0")
        digest = hashlib.md5(data).hexdigest()

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": digest,
                "content": _content_field(
                    filename=filename, file=io.BytesIO(data), type="application/zip"
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IMacaroonService: macaroon_service,
            IMetricsService: metrics,
            IProjectService: project_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == status

    @pytest.mark.parametrize(
        ("filename", "version", "expected"),
        [
            ("some_thing-1.0.post9.zip", "1.0.post9", "some_thing-1.0.post9.tar.gz"),
            ("some-thing-1.0.post9.tar.gz", "1.0.post9", "some_thing-1.0.post9.tar.gz"),
            ("some-thing-1.0-9.tar.gz", "1.0.post9", "some_thing-1.0.post9.tar.gz"),
            ("some_thing-1.0-9.tar.gz", "1.0.post9", "some_thing-1.0.post9.tar.gz"),
            ("some_thing-1.02.3.tar.gz", "1.2.3", "some_thing-1.2.3.tar.gz"),
            ("Some_Thing-1.0.tar.gz", "1.0", "some_thing-1.0.tar.gz"),
            ("some_thing-1.o-9.tar.gz", "1.0.post9", "some_thing-1.0.post9.tar.gz"),
        ],
    )
    def test_upload_fails_pep625(
        self,
        mocker,
        pyramid_config,
        db_request,
        project_service,
        macaroon_service,
        filename,
        version,
        expected,
        storage_service,
    ):
        project = ProjectFactory.create(name="some_thing")
        owner = UserFactory.create()
        maintainer = UserFactory.create()
        RoleFactory.create(user=owner, project=project, role_name="Owner")
        RoleFactory.create(user=maintainer, project=project, role_name="Maintainer")

        pyramid_config.testing_securitypolicy(identity=owner)

        if filename.endswith(".zip"):
            data = _get_zip_sdist_testdata()
            content_type = "application/zip"
        else:
            data = _TAR_GZ_PKG_TESTDATA
            content_type = "application/tar"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": version,
                "filetype": "sdist",
                "md5_digest": hashlib.md5(data).hexdigest(),
                "content": _content_field(
                    filename=filename,
                    file=io.BytesIO(data),
                    type=content_type,
                ),
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
            IMacaroonService: macaroon_service,
            IProjectService: project_service,
        }.get(svc)
        db_request.user_agent = "warehouse-tests/6.6.6"

        open_dist_file = mocker.spy(legacy, "_open_dist_file")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            f"400 Filename {filename!r} is invalid, should be {expected!r}."
        )
        open_dist_file.assert_not_called()

    @pytest.mark.parametrize(
        ("version", "expected_version", "filetype", "mimetype"),
        [
            ("1.0", "1.0", "sdist", "application/tar"),
            ("v1.0", "1.0", "sdist", "application/tar"),
            ("1.0", "1.0", "bdist_wheel", "application/zip"),
            ("v1.0", "1.0", "bdist_wheel", "application/zip"),
        ],
    )
    def test_upload_succeeds_creates_release_metadata_2_4(
        self,
        pyramid_config,
        db_request,
        monkeypatch,
        version,
        expected_version,
        filetype,
        mimetype,
        storage_service,
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        RoleFactory.create(user=user, project=project)

        if filetype == "sdist":
            filename = "{}-{}.tar.gz".format(
                project.normalized_name.replace("-", "_"), "1.0"
            )
            digest = _TAR_GZ_PKG_MD5
            data = _TAR_GZ_PKG_TESTDATA
        elif filetype == "bdist_wheel":  # pragma: no branch
            filename = "{}-{}-py3-none-any.whl".format(
                project.normalized_name.replace("-", "_"), "1.0"
            )
            data = _get_whl_testdata(
                name=project.normalized_name.replace("-", "_"), version="1.0"
            )
            digest = hashlib.md5(data).hexdigest()
            monkeypatch.setattr(
                legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
            )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "2.4",
                "name": project.name,
                "version": version,
                "summary": "This is my summary!",
                "filetype": filetype,
                "md5_digest": digest,
                "content": _content_field(
                    filename=filename, file=io.BytesIO(data), type=mimetype
                ),
            }
        )
        db_request.POST.extend(
            [
                ("license_expression", "MIT OR Apache-2.0"),
                ("license_file", "LICENSE.APACHE"),
                ("license_file", "LICENSE.MIT"),
            ]
        )
        if filetype == "bdist_wheel":
            db_request.POST.extend([("pyversion", "py3")])

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        # Ensure that a Release object has been created.
        release = (
            db_request.db.query(Release)
            .filter(
                (Release.project == project) & (Release.version == expected_version)
            )
            .one()
        )
        assert release.summary == "This is my summary!"
        assert release.version == expected_version
        assert release.canonical_version == "1"
        assert release.uploaded_via == "warehouse-tests/6.6.6"
        assert release.license_expression == "MIT OR Apache-2.0"
        assert set(release.license_files) == {
            "LICENSE.APACHE",
            "LICENSE.MIT",
        }

        # Ensure that a File object has been created.
        db_request.db.query(File).filter(
            (File.release == release) & (File.filename == filename)
        ).one()

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

    @pytest.mark.parametrize(
        ("version", "expected_version", "filetype", "mimetype"),
        [
            ("1.0", "1.0", "sdist", "application/tar"),
            ("v1.0", "1.0", "sdist", "application/tar"),
            ("1.0", "1.0", "bdist_wheel", "application/zip"),
            ("v1.0", "1.0", "bdist_wheel", "application/zip"),
        ],
    )
    def test_upload_succeeds_creates_release_metadata_2_5(
        self,
        pyramid_config,
        db_request,
        monkeypatch,
        version,
        expected_version,
        filetype,
        mimetype,
        storage_service,
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        RoleFactory.create(user=user, project=project)

        if filetype == "sdist":
            filename = "{}-{}.tar.gz".format(
                project.normalized_name.replace("-", "_"), "1.0"
            )
            digest = _TAR_GZ_PKG_MD5
            data = _TAR_GZ_PKG_TESTDATA
        elif filetype == "bdist_wheel":  # pragma: no branch
            filename = "{}-{}-py3-none-any.whl".format(
                project.normalized_name.replace("-", "_"), "1.0"
            )
            data = _get_whl_testdata(
                name=project.normalized_name.replace("-", "_"), version="1.0"
            )
            digest = hashlib.md5(data).hexdigest()
            monkeypatch.setattr(
                legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
            )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "2.5",
                "name": project.name,
                "version": version,
                "summary": "This is my summary!",
                "filetype": filetype,
                "md5_digest": digest,
                "content": _content_field(
                    filename=filename, file=io.BytesIO(data), type=mimetype
                ),
            }
        )
        if filetype == "bdist_wheel":
            db_request.POST.extend([("pyversion", "py3")])

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

        # Ensure that a Release object has been created.
        release = (
            db_request.db.query(Release)
            .filter(
                (Release.project == project) & (Release.version == expected_version)
            )
            .one()
        )
        assert release.summary == "This is my summary!"
        assert release.version == expected_version
        assert release.canonical_version == "1"
        assert release.uploaded_via == "warehouse-tests/6.6.6"

        # Ensure that a File object has been created.
        db_request.db.query(File).filter(
            (File.release == release) & (File.filename == filename)
        ).one()

        # Ensure that a Filename object has been created.
        db_request.db.query(Filename).filter(Filename.filename == filename).one()

    @pytest.mark.parametrize(
        ("version", "expected_version", "filetype", "mimetype"),
        [
            ("1.0", "1.0", "sdist", "application/tar"),
            ("v1.0", "1.0", "sdist", "application/tar"),
            ("1.0", "1.0", "bdist_wheel", "application/zip"),
            ("v1.0", "1.0", "bdist_wheel", "application/zip"),
        ],
    )
    def test_upload_fails_missing_license_file_metadata_2_4(
        self,
        pyramid_config,
        db_request,
        monkeypatch,
        version,
        expected_version,
        filetype,
        mimetype,
        storage_service,
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        RoleFactory.create(user=user, project=project)

        if filetype == "sdist":
            filename = "{}-{}.tar.gz".format(
                project.normalized_name.replace("-", "_"), "1.0"
            )
            digest = _TAR_GZ_PKG_MD5
            data = _TAR_GZ_PKG_TESTDATA
            license_filename = "fake_package-1.0/LICENSE"
        elif filetype == "bdist_wheel":  # pragma: no branch
            filename = "{}-{}-py3-none-any.whl".format(
                project.normalized_name.replace("-", "_"),
                "1.0",
            )
            data = _get_whl_testdata(
                name=project.normalized_name.replace("-", "_"), version="1.0"
            )
            digest = hashlib.md5(data).hexdigest()
            monkeypatch.setattr(
                legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
            )
            license_filename = "{}-1.0.dist-info/licenses/LICENSE".format(
                project.normalized_name.replace("-", "_")
            )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "2.4",
                "name": project.name,
                "version": version,
                "summary": "This is my summary!",
                "filetype": filetype,
                "md5_digest": digest,
                "content": _content_field(
                    filename=filename, file=io.BytesIO(data), type=mimetype
                ),
            }
        )
        db_request.POST.extend(
            [
                ("license_expression", "MIT OR Apache-2.0"),
                ("license_file", "LICENSE"),  # Does not exist in test data
                ("license_file", "LICENSE.MIT"),
            ]
        )
        if filetype == "bdist_wheel":
            db_request.POST.extend([("pyversion", "py3")])

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            f"400 License-File LICENSE does not exist "
            f"in distribution file {filename} at {license_filename}"
        )

    def test_upload_fails_when_license_and_license_expression_are_present(
        self,
        pyramid_config,
        db_request,
        storage_service,
    ):
        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}-py3-none-any.whl".format(project.name, "1.0")
        data = _get_whl_testdata(name=project.name, version="1.0")
        digest = hashlib.md5(data).hexdigest()

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "2.4",
                "name": project.name,
                "version": "1.0",
                "summary": "This is my summary!",
                "filetype": "bdist_wheel",
                "md5_digest": digest,
                "content": _content_field(
                    filename=filename, file=io.BytesIO(data), type="application/zip"
                ),
            }
        )
        db_request.POST.extend(
            [
                ("license_expression", "MIT OR Apache-2.0"),
                ("license", "MIT LICENSE or Apache-2.0 License"),
            ]
        )
        db_request.POST.extend([("pyversion", "py3")])

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            "400 License is deprecated when License-Expression is present. "
            "Only License-Expression should be present. "
            "See https://packaging.python.org/specifications/core-metadata "
            "for more information."
        )

    def test_upload_for_organization_owned_project_succeeds(
        self, pyramid_config, db_request, monkeypatch, storage_service
    ):
        organization = OrganizationFactory.create(orgtype="Community")
        user = UserFactory.create(with_verified_primary_email=True)
        OrganizationRoleFactory.create(organization=organization, user=user)
        project = OrganizationProjectFactory.create(organization=organization).project
        version = "1.0.0"

        filename = (
            f"{project.normalized_name.replace('-', '_')}-{version}-py3-none-any.whl"
        )
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=version
        )

        storage_service.store.side_effect = _store_asserting(filebody)

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

    def test_upload_for_company_organization_owned_project_fails_without_subscription(
        self, pyramid_config, db_request, monkeypatch
    ):
        organization = OrganizationFactory.create(orgtype="Company")
        user = UserFactory.create(with_verified_primary_email=True)
        OrganizationRoleFactory.create(organization=organization, user=user)
        project = OrganizationProjectFactory.create(organization=organization).project
        version = "1.0.0"

        filename = (
            f"{project.normalized_name.replace('-', '_')}-{version}-py3-none-any.whl"
        )
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=version
        )

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value

        assert resp.status_code == 400
        assert resp.status == (
            "400 Organization account owning this project is inactive. "
            "This may be due to inactive billing for Company Organizations, "
            "or administrator intervention for Community Organizations. "
            "Please contact support+orgs@pypi.org."
        )

    def test_upload_with_organization_file_size_limit_succeeds(
        self, pyramid_config, db_request, monkeypatch, storage_service
    ):
        organization = OrganizationFactory.create(
            orgtype="Company",
            upload_limit=120 * (1024**2),  # 120 MiB
        )
        user = UserFactory.create(with_verified_primary_email=True)
        OrganizationRoleFactory.create(organization=organization, user=user)
        OrganizationStripeSubscriptionFactory.create(organization=organization)
        project = OrganizationProjectFactory.create(
            organization=organization,
            project__upload_limit=70 * (1024**2),  # 70 MiB
        ).project
        version = "1.0.0"

        filename = (
            f"{project.normalized_name.replace('-', '_')}-{version}-py3-none-any.whl"
        )
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=version
        )

        storage_service.store.side_effect = _store_asserting(filebody)

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "summary": "This is a summary",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    file=io.BytesIO(filebody),
                    filename=filename,
                    type="application/x-wheel+zip",
                ),
            }
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

    def test_upload_with_organization_total_size_limit_succeeds(
        self, pyramid_config, db_request, monkeypatch, storage_service
    ):
        organization = OrganizationFactory.create(
            orgtype="Company",
            total_size_limit=100 * (1024**3),  # 100 GiB
        )
        user = UserFactory.create(with_verified_primary_email=True)
        OrganizationRoleFactory.create(organization=organization, user=user)
        OrganizationStripeSubscriptionFactory.create(organization=organization)

        # Create project with 90 GiB already used, project limit of 50 GiB
        project = OrganizationProjectFactory.create(
            organization=organization,
            project__total_size_limit=50 * (1024**3),  # 50 GiB
            project__total_size=90 * (1024**3),  # 90 GiB already used
        ).project
        version = "1.0.0"

        filename = (
            f"{project.normalized_name.replace('-', '_')}-{version}-py3-none-any.whl"
        )
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=version
        )

        storage_service.store.side_effect = _store_asserting(filebody)

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "summary": "This is a summary",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    file=io.BytesIO(filebody),
                    filename=filename,
                    type="application/x-wheel+zip",
                ),
            }
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

    def test_upload_for_company_organization_owned_project_suceeds_with_subscription(
        self, pyramid_config, db_request, monkeypatch, storage_service
    ):
        organization = OrganizationFactory.create(orgtype="Company")
        user = UserFactory.create(with_verified_primary_email=True)
        OrganizationRoleFactory.create(organization=organization, user=user)
        OrganizationStripeSubscriptionFactory.create(organization=organization)
        project = OrganizationProjectFactory.create(organization=organization).project
        version = "1.0.0"

        filename = (
            f"{project.normalized_name.replace('-', '_')}-{version}-py3-none-any.whl"
        )
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=version
        )

        storage_service.store.side_effect = _store_asserting(filebody)

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200

    def test_upload_uses_model_property_for_file_size_limits(
        self, pyramid_config, db_request, monkeypatch, storage_service
    ):
        """Integration test: verify upload uses project.upload_limit_size property"""
        # Create organization with generous limit
        organization = OrganizationFactory.create(
            orgtype="Company",
            upload_limit=250 * (1024**2),  # 250 MiB
        )
        user = UserFactory.create(with_verified_primary_email=True)
        OrganizationRoleFactory.create(organization=organization, user=user)
        OrganizationStripeSubscriptionFactory.create(organization=organization)

        # Create project with smaller limit - should use org limit (max of both)
        project = OrganizationProjectFactory.create(
            organization=organization,
            project__upload_limit=80 * (1024**2),  # 80 MiB - smaller than org
        ).project

        # Verify our model property returns the expected value (most generous)
        assert project.upload_limit_size == 250 * (1024**2)  # Should be org limit

        # Upload file that's between project and org limits (120 MiB)
        filename = f"{project.normalized_name.replace('-', '_')}-1.0.0-py3-none-any.whl"
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version="1.0.0"
        )

        # Mock storage service
        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        # Mock file upload
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "summary": "Test upload",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    file=io.BytesIO(filebody),
                    filename=filename,
                    type="application/x-wheel+zip",
                ),
            }
        )

        # Upload should succeed because it uses the more generous org limit
        resp = legacy.file_upload(db_request)
        assert resp.status_code == 200

    def test_upload_uses_model_property_for_total_size_limits(
        self, pyramid_config, db_request, monkeypatch, storage_service, mocker
    ):
        """Integration test: verify upload uses total_size_limit_value property"""
        # Create organization with generous total size limit
        organization = OrganizationFactory.create(
            orgtype="Company",
            total_size_limit=60 * (1024**3),  # 60 GiB
        )
        user = UserFactory.create(with_verified_primary_email=True)
        OrganizationRoleFactory.create(organization=organization, user=user)
        OrganizationStripeSubscriptionFactory.create(organization=organization)

        # Create project with smaller total size limit and existing usage
        project = OrganizationProjectFactory.create(
            organization=organization,
            project__total_size_limit=40 * (1024**3),  # 40 GiB - smaller than org
            project__total_size=50 * (1024**3),  # 50 GiB already used
        ).project

        # Verify our model property returns the expected value (most generous)
        assert project.total_size_limit_value == 60 * (1024**3)  # Should be org limit

        # Upload file that would exceed project limit but not org limit
        filename = f"{project.normalized_name.replace('-', '_')}-1.0.0-py3-none-any.whl"
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version="1.0.0"
        )

        storage_service.store.side_effect = _store_asserting(filebody)
        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "summary": "Test upload",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    file=io.BytesIO(filebody),
                    filename=filename,
                    type="application/x-wheel+zip",
                ),
            }
        )

        # Upload should succeed: 50 GiB existing + 5 GiB new = 55 GiB < 60 GiB org limit
        resp = legacy.file_upload(db_request)
        assert resp.status_code == 200

    def test_upload_limit_property_falls_back_to_system_default(
        self, pyramid_config, db_request, monkeypatch, storage_service, mocker
    ):
        """Integration test: verify properties fall back to system defaults correctly"""
        # Create project with NO custom limits and NO organization
        project = ProjectFactory.create(upload_limit=None, total_size_limit=None)
        user = UserFactory.create(with_verified_primary_email=True)
        RoleFactory.create(user=user, project=project)

        # Verify model properties return system defaults
        assert project.upload_limit_size == MAX_FILESIZE
        assert project.total_size_limit_value == MAX_PROJECT_SIZE

        # Upload file just under system limit should succeed
        filename = f"{project.normalized_name.replace('-', '_')}-1.0.0-py3-none-any.whl"
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version="1.0.0"
        )

        storage_service.store.side_effect = _store_asserting(filebody)
        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)

        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0.0",
                "summary": "Test upload",
                "filetype": "bdist_wheel",
                "pyversion": "py3",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    file=io.BytesIO(filebody),
                    filename=filename,
                    type="application/x-wheel+zip",
                ),
            }
        )

        # Upload should succeed using system default limits
        resp = legacy.file_upload(db_request)
        assert resp.status_code == 200

    def test_upload_fails_with_yara_match(
        self, tmpdir, monkeypatch, pyramid_config, db_request
    ):
        monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))

        monkeypatch.setattr(
            legacy,
            "_is_valid_dist_file",
            lambda *a, **kw: (
                False,
                (
                    "PyArmor-encrypted content is not allowed. "
                    "See https://pypi.org/policy/terms-of-use/ for more information."
                ),
            ),
        )

        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0")
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}-py3-none-any.whl".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=release.version
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value
        assert resp.status_code == 400
        assert "PyArmor-encrypted content is not allowed" in resp.status

    def test_upload_fails_release_is_closed(
        self, tmpdir, monkeypatch, pyramid_config, db_request
    ):
        monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))
        monkeypatch.setattr(
            legacy, "_is_valid_dist_file", lambda *a, **kw: (True, None)
        )

        now = dt.datetime.now()
        then = now - legacy.MAXIMUM_AGE_FOR_NEW_UPLOADS - dt.timedelta(seconds=1)

        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(project=project, version="1.0", created=then)
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}-py3-none-any.whl".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        filebody = _get_whl_testdata(
            name=project.normalized_name.replace("-", "_"), version=release.version
        )

        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        db_request.user_agent = "warehouse-tests/6.6.6"
        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "bdist_wheel",
                "pyversion": "cp34",
                "md5_digest": hashlib.md5(filebody).hexdigest(),
                "content": _content_field(
                    filename=filename, file=io.BytesIO(filebody), type="application/zip"
                ),
            }
        )

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)

        resp = excinfo.value
        assert resp.status_code == 400
        assert (
            f"Uploading new files to releases older than "
            f"{legacy.MAXIMUM_AGE_FOR_NEW_UPLOADS.days} days is not allowed."
            in resp.status
        )

    def test_upload_duplicate_error_on_closed_releases(
        self, pyramid_config, db_request, mocker
    ):
        # 'File already exists' error should be favored over a
        # 'Closed release' error, as this is a non-error outcome
        # when used with --skip-existing on old releases.

        now = dt.datetime.now()
        then = now - legacy.MAXIMUM_AGE_FOR_NEW_UPLOADS - dt.timedelta(seconds=1)

        user = UserFactory.create()
        pyramid_config.testing_securitypolicy(identity=user)
        db_request.user = user
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        release = ReleaseFactory.create(
            project=project,
            version="1.0",
            created=then,
        )
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), release.version
        )
        file_content = io.BytesIO(_TAR_GZ_PKG_TESTDATA)

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": release.version,
                "filetype": "sdist",
                "md5_digest": hashlib.md5(file_content.getvalue()).hexdigest(),
                "content": _content_field(
                    filename=filename, file=file_content, type="application/tar"
                ),
            }
        )
        db_request.db.add(
            FileFactory.create(
                release=release,
                filename=filename,
                md5_digest=hashlib.md5(filename.encode("utf8")).hexdigest(),
                sha256_digest=hashlib.sha256(filename.encode("utf8")).hexdigest(),
                blake2_256_digest=hashlib.blake2b(
                    filename.encode("utf8"), digest_size=256 // 8
                ).hexdigest(),
                path=f"source/{project.name[0]}/{project.name}/{filename}",
                upload_time=then,
            )
        )
        db_request.user_docs_url = mocker.Mock(return_value="/the/docs/url/")

        with pytest.raises(HTTPBadRequest) as excinfo:
            legacy.file_upload(db_request)
        resp = excinfo.value

        # The error is 'File already exists', not the closed release error.
        assert resp.status_code == 400
        assert f"400 File already exists ({filename!r}" in resp.status


def test_submit(pyramid_request):
    resp = legacy.submit(pyramid_request)

    assert resp.status_code == 410
    assert resp.status == (
        "410 Project pre-registration is no longer required or supported, "
        "upload your files instead."
    )


def test_doc_upload(pyramid_request):
    resp = legacy.doc_upload(pyramid_request)

    assert resp.status_code == 410
    assert resp.status == (
        "410 Uploading documentation is no longer supported, we recommend "
        "using https://readthedocs.org/."
    )


def test_missing_trailing_slash_redirect(pyramid_request, mocker):
    pyramid_request.route_path = mocker.Mock(return_value="/legacy/")

    resp = legacy.missing_trailing_slash_redirect(pyramid_request)

    assert resp.status_code == 308
    assert resp.status == (
        "308 An upload was attempted to /legacy but the expected upload URL is "
        "/legacy/ (with a trailing slash)"
    )
    assert resp.headers["Location"] == "/legacy/"


class TestFileUploadAdvisoryLockTiming:
    """
    Tests that JournalEntries are isolated from other flush operations,
    minimizing advisory lock hold time and preventing deadlocks.

    The ensure_monotonic_journals listener acquires a global advisory lock
    whenever a JournalEntry is flushed. If JournalEntries are flushed
    alongside other objects (File INSERT, etc.), the advisory lock is held
    while those other operations execute, which can deadlock with concurrent
    transactions waiting for the same advisory lock.

    The fix: ensure_monotonic_journals automatically defers JournalEntries
    to a separate flush cycle when other objects are also pending, so the
    advisory lock is only held during the JournalEntry-only flush.
    """

    def test_journal_entries_deferred_until_final_flush(
        self,
        tmpdir,
        monkeypatch,
        pyramid_config,
        db_request,
        storage_service,
    ):
        """Verify that JournalEntries are automatically separated from other
        objects into their own flush cycle, and only appear after storage upload.

        ensure_monotonic_journals expunges JournalEntries when other objects
        are pending in the same flush, then re-adds them via after_flush for a
        subsequent flush cycle. This ensures the advisory lock is only acquired
        in a flush containing exclusively JournalEntries.
        """
        monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))

        user = UserFactory.create()
        EmailFactory.create(user=user)
        project = ProjectFactory.create()
        RoleFactory.create(user=user, project=project)

        filename = "{}-{}.tar.gz".format(
            project.normalized_name.replace("-", "_"), "1.0"
        )

        db_request.user = user
        identity = UserContext(user, MacaroonFactory.create(user_id=user.id))
        pyramid_config.testing_securitypolicy(identity=identity)
        db_request.user_agent = "warehouse-tests/6.6.6"

        content = _content_field(
            filename=filename,
            file=io.BytesIO(_TAR_GZ_PKG_TESTDATA),
            type="application/tar",
        )

        db_request.POST = MultiDict(
            {
                "metadata_version": "1.2",
                "name": project.name,
                "version": "1.0",
                "filetype": "sdist",
                "md5_digest": _TAR_GZ_PKG_MD5,
                "content": content,
            }
        )

        db_request.find_service = lambda svc, name=None, context=None: {
            IFileStorage: storage_service,
        }.get(svc)
        db_request.registry.settings = {
            "warehouse.release_files_table": None,
        }
        # Track what's actually in the session when each flush executes.
        flush_log = []

        @event.listens_for(db_request.db, "before_flush")
        def log_flush_contents(session, flush_context, instances):
            flush_log.append(
                {
                    "new_types": sorted(type(o).__name__ for o in session.new),
                    "has_journal": any(
                        isinstance(obj, JournalEntry) for obj in session.new
                    ),
                    "storage_uploaded": storage_service.store.called,
                }
            )

        resp = legacy.file_upload(db_request)

        assert resp.status_code == 200
        assert storage_service.store.called, "Expected a storage.store() call"

        # The ensure_monotonic_journals listener defers JournalEntries when
        # other objects are also pending. They're re-added to session.new
        # via after_flush and flushed in a subsequent cycle (normally at
        # commit time via zope.sqlalchemy). Trigger that flush here.
        db_request.db.flush()

        # Find flushes that contain JournalEntry
        journal_flushes = [f for f in flush_log if f["has_journal"]]
        assert journal_flushes, "Expected at least one flush containing a JournalEntry"

        # The key assertion: every flush that contains a JournalEntry must
        # happen AFTER the storage upload.
        for f in journal_flushes:
            assert f["storage_uploaded"], (
                "JournalEntry was flushed BEFORE storage upload completed. "
                "This means the advisory lock (from ensure_monotonic_journals) "
                "would be held through the entire S3 upload, "
                "serializing all concurrent uploads. "
                f"Flush log: {flush_log}"
            )

        # The JournalEntry flush must NOT also contain File or other
        # non-JournalEntry objects. ensure_monotonic_journals should
        # automatically separate them to prevent deadlocks.
        for f in journal_flushes:
            non_journal_types = [
                t for t in f["new_types"] if t != JournalEntry.__name__
            ]
            assert not non_journal_types, (
                "JournalEntry was flushed alongside other objects: "
                f"{non_journal_types}. ensure_monotonic_journals should "
                "automatically defer JournalEntries to a separate flush cycle "
                "to prevent deadlocks from holding the advisory lock while "
                "other INSERT/UPDATE operations execute. "
                f"Flush log: {flush_log}"
            )
