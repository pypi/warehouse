# SPDX-License-Identifier: Apache-2.0
import datetime as dt
import enum
import hashlib
import hmac
import io
import os.path
import posixpath
import re
import sys
import tarfile
import tempfile
import zipfile
import zlib

from collections.abc import Iterable
from contextlib import ExitStack, nullcontext
from typing import Literal

import packaging.requirements
import packaging.specifiers
import packaging.utils
import packaging.version
import packaging_legacy.version
import pyramid_retry
import sentry_sdk
import wtforms
import wtforms.validators

from pypi_attestations import Attestation, Distribution
from pyramid.httpexceptions import (
    HTTPBadRequest,
    HTTPException,
    HTTPForbidden,
    HTTPGone,
    HTTPOk,
    HTTPPermanentRedirect,
    HTTPTooManyRequests,
)
from pyramid.request import Request
from pyramid.view import view_config
from sqlalchemy import and_, exists, func, orm, text
from sqlalchemy.exc import MultipleResultsFound, NoResultFound

from warehouse.admin.flags import AdminFlagValue
from warehouse.attestations.errors import AttestationUploadError
from warehouse.attestations.interfaces import IIntegrityService
from warehouse.authnz import Permissions
from warehouse.classifiers.models import Classifier
from warehouse.constants import MAXIMUM_AGE_FOR_NEW_UPLOADS, ONE_GIB, ONE_MIB
from warehouse.email import (
    send_api_token_used_in_trusted_publisher_project_email,
    send_non_pax_sdist_email,
    send_wheel_record_mismatch_email,
)
from warehouse.events.tags import EventTag
from warehouse.forklift import metadata
from warehouse.forklift.decorators import ensure_uploads_allowed, sanitize
from warehouse.forklift.forms import UploadForm, _filetype_extension_mapping
from warehouse.forklift.utils import _exc_with_message
from warehouse.macaroons.models import Macaroon
from warehouse.manage.views.view_helpers import add_organization_project_and_notify
from warehouse.organizations.interfaces import IOrganizationService
from warehouse.organizations.models import Organization, OrganizationRoleType
from warehouse.packaging.interfaces import IFileStorage, IProjectService
from warehouse.packaging.metadata_verification import verify_email, verify_url
from warehouse.packaging.models import (
    Dependency,
    DependencyKind,
    Description,
    File,
    Filename,
    JournalEntry,
    Project,
    ProjectMacaroonWarningAssociation,
    Release,
    added_late,
)
from warehouse.packaging.tasks import sync_file_to_cache, update_bigquery_release_files
from warehouse.rate_limiting.interfaces import RateLimiterException
from warehouse.utils import readme, scanner, zipfiles
from warehouse.utils.release import strip_keywords
from warehouse.utils.wheel import (
    InvalidWheelEntryPointsError,
    InvalidWheelRecordError,
    MissingWheelRecordError,
    is_valid_platform_tag,
    validate_entrypoints,
    validate_record,
)

PATH_HASHER = "blake2_256"

COMPRESSION_RATIO_MIN_SIZE = 64 * ONE_MIB
# Upper bound on an sdist's PKG-INFO, which is read into memory to validate it.
MAX_PKG_INFO_SIZE = 10 * ONE_MIB

# If the zip file decompressed to 50x more space
# than it is uncompressed, consider it a ZIP bomb.
# Note that packages containing interface descriptions, JSON,
# such resources can compress really well.
# See discussion here: https://github.com/pypi/warehouse/issues/13962
COMPRESSION_RATIO_THRESHOLD = 50

# SQS has a maximum total message length of 262144 bytes. In order to stay
# under this when enqueuing a job to store BigQuery metadata, we truncate the
# Description field to 40K bytes, which captures up to the 95th percentile of
# existing descriptions.
MAX_DESCRIPTION_LENGTH_TO_BIGQUERY_IN_BYTES = 40000

# The identity for a pax-style tar. This covers both UStar and pax archives.
TAR_PAX_IDENTITY = b"ustar\x0000"

# The identity for a GNU-style tar. This covers GNU archives.
TAR_GNU_IDENTITY = b"ustar  \x00"


def _valid_platform_tag(platform_tag):
    return is_valid_platform_tag(platform_tag)


_error_message_order = ["metadata-version", "name", "version"]

_dist_file_re = re.compile(r".+?(?P<extension>\.(tar\.gz|zip|whl))$", re.IGNORECASE)


def _construct_dependencies(meta: metadata.Metadata, types):
    for name, kind in types.items():
        for item in getattr(meta, name) or []:
            yield Dependency(kind=kind.value, specifier=str(item))


def _validate_filename(filename, filetype):
    # Our object storage does not tolerate some specific characters
    # ref: https://www.backblaze.com/b2/docs/files.html#file-names
    #
    # Also, its hard to imagine a usecase for them that isn't ✨malicious✨
    # or completely by mistake.
    disallowed = [*(chr(x) for x in range(32)), chr(127)]
    if [char for char in filename if char in disallowed]:
        raise _exc_with_message(
            HTTPBadRequest,
            (
                "Cannot upload a file with "
                "non-printable characters (ordinals 0-31) "
                "or the DEL character (ordinal 127) "
                "in the name."
            ),
        )

    # Make sure that the filename does not contain any path separators.
    if "/" in filename or "\\" in filename:
        raise _exc_with_message(
            HTTPBadRequest, "Cannot upload a file with '/' or '\\' in the name."
        )

    # Make sure the filename ends with an allowed extension.
    if m := _dist_file_re.match(filename):
        extension = m.group("extension")
        if extension not in _filetype_extension_mapping[filetype]:
            raise _exc_with_message(
                HTTPBadRequest,
                f"Invalid file extension: Extension {extension} is invalid for "
                f"filetype {filetype}. See https://www.python.org/dev/peps/pep-0527 "
                "for more information.",
            )
    else:
        raise _exc_with_message(
            HTTPBadRequest,
            "Invalid file extension: Use .tar.gz or .whl "
            "extension. See https://www.python.org/dev/peps/pep-0527 "
            "and https://peps.python.org/pep-0715/ for more information",
        )


def _open_dist_file(filename, stack: ExitStack):
    if filename.endswith(".whl"):
        return stack.enter_context(zipfile.ZipFile(filename))
    if filename.endswith(".tar.gz"):
        return stack.enter_context(tarfile.open(filename, mode="r:gz"))
    raise ValueError(f"Unsupported distribution file: {filename}")


class _ArchiveWarning(enum.Enum):
    GNU_TAR = enum.auto()


type _ArchiveValidation = (
    tuple[Literal[True], _ArchiveWarning | None] | tuple[Literal[False], str]
)


def _is_valid_sdist_tar(tar: tarfile.TarFile, metrics) -> _ArchiveValidation:
    """
    Check whether a given tar is valid as a source distribution.
    """

    warning = None
    for member in tar:
        # Sparse members rely on GNU extensions, including when stored
        # in a pax header, and are not valid in PEP 625 sdists.
        if member.issparse():
            metrics.increment(
                "warehouse.upload.tarfile.policy_error",
                tags=["reason:sparse-member"],
            )
            return (
                False,
                (
                    "tar archive not accepted: Sparse members are not allowed. "
                    "See https://docs.pypi.org/archives for more information"
                ),
            )

        # Contiguous (typeflag '7') members are underspecified in pax,
        # and as such are entirely unused by real tar writers.
        if member.type == tarfile.CONTTYPE:
            metrics.increment(
                "warehouse.upload.tarfile.policy_error",
                tags=["reason:contiguous-member"],
            )
            return (
                False,
                (
                    "tar archive not accepted: Contiguous members are not allowed. "
                    "See https://docs.pypi.org/archives"
                    "#contiguous-members-are-not-allowed for more information"
                ),
            )

        # PEP 625 requires sdists to be pax, not GNU or V7.
        # We can't ban GNU tar sdists yet because they're too common.
        # `tarfile` does not provide a magic API, so we need to do it
        # manually.

        # To get the header, we take the offset to the member's data and
        # seek + read one block back from it.
        where = member.offset_data
        tar.fileobj.seek(where - tarfile.BLOCKSIZE)
        raw_header = tar.fileobj.read(512)

        # The "identity" of a tar file is the combined 8 bytes from
        # its magic and version fields.
        identity = raw_header[257:265]
        if identity == TAR_GNU_IDENTITY:
            warning = _ArchiveWarning.GNU_TAR
            metrics.increment(
                "warehouse.upload.tarfile.policy_error", tags=["reason:gnu-header"]
            )
        elif identity != TAR_PAX_IDENTITY:
            metrics.increment(
                "warehouse.upload.tarfile.policy_error",
                tags=["reason:unknown-header"],
            )
            return (
                False,
                (
                    "tar archive not accepted: must be pax. "
                    "See https://docs.pypi.org/archives"
                    "#source-distributions-must-be-in-pax-format for more information"
                ),
            )

    return True, warning


def _is_valid_dist_file(
    filename,
    filetype,
    metrics,
    *,
    scan=True,
    archive=None,
) -> _ArchiveValidation:
    """
    Perform some basic checks to see whether the indicated file could be
    a valid distribution file.

    Runs a YARA scan on archive members while the archive is already open.
    Returns ``(True, warning)`` on success or ``(False, message)`` on failure.

    ``metrics`` counts wheels with accepted archive comments and sdists with nonstandard
    tar headers. It also times the YARA scan and tarfile name enumeration.

    If ``archive`` is provided, it is retained by the caller for subsequent checks.
    """
    is_zipfile = bool(filename and zipfile.is_zipfile(filename))
    is_tarfile = bool(filename and tarfile.is_tarfile(filename))

    if is_zipfile and is_tarfile:
        return False, "File is both a zip and a tar file"

    if filename.endswith(".whl"):
        if not is_zipfile:
            return False, "File is not a zipfile"

        # Ensure that this is a valid zip file and that it has a WHEEL file.
        try:
            zip_context = (
                zipfile.ZipFile(filename) if archive is None else nullcontext(archive)
            )
            with zip_context as zfp:
                # Ensure that the compression ratio is not absurd
                # (decompression bomb)
                compressed_size = os.stat(filename).st_size
                decompressed_size = sum(e.file_size for e in zfp.infolist())
                if (
                    decompressed_size > COMPRESSION_RATIO_MIN_SIZE
                    and decompressed_size / compressed_size
                    > COMPRESSION_RATIO_THRESHOLD
                ):
                    sentry_sdk.capture_message(
                        f"File {filename} ({filetype}) exceeds compression ratio "
                        f"of {COMPRESSION_RATIO_THRESHOLD} "
                        f"({decompressed_size}/{compressed_size})"
                    )
                    return (
                        False,
                        (
                            "File exceeds compression ratio of "
                            f"{COMPRESSION_RATIO_THRESHOLD}"
                        ),
                    )

                # Check that the compression type is valid
                for zinfo in zfp.infolist():
                    if zinfo.compress_type not in {
                        zipfile.ZIP_STORED,
                        zipfile.ZIP_DEFLATED,
                    }:
                        return (
                            False,
                            "File does not use a supported compression type",
                        )

                if (alias := _non_canonical_member_path(zfp.namelist())) is not None:
                    return False, f"Archive member path is not normalized: {alias!r}"

                try:
                    name, version, _ = os.path.basename(filename).split("-", 2)
                except ValueError:
                    return False, "Unable to parse name and version from wheel filename"
                target_file = os.path.join(f"{name}-{version}.dist-info", "WHEEL")
                try:
                    zfp.getinfo(target_file)
                except KeyError:
                    return False, f"WHEEL not found at {target_file}"

                # Check the ZIP file record framing
                # to avoid parser differentials.
                zip_ok, zip_error = zipfiles.validate_zipfile(zfp, metrics=metrics)
                if not zip_ok:
                    return False, (
                        f"ZIP archive not accepted: {zip_error}. "
                        f"See https://docs.pypi.org/archives for more information"
                    )

                # The upload reads several dist-info members later (METADATA,
                # RECORD, entry_points.txt, licenses); check that every dist-info
                # member decompresses and passes its CRC-32 here, so corruption
                # is reported as a 400 rather than a 500.
                dist_info_prefix = f"{name}-{version}.dist-info/"
                for zinfo in zfp.infolist():
                    if not zinfo.filename.startswith(dist_info_prefix):
                        continue
                    try:
                        with zfp.open(zinfo) as member:
                            while member.read(io.DEFAULT_BUFFER_SIZE):
                                pass
                    except zipfile.BadZipFile, zlib.error:
                        metrics.increment(
                            "warehouse.upload.zipfile.policy_error",
                            tags=["reason:corrupt-member"],
                        )
                        return False, f"Archive member {zinfo.filename!r} is corrupt"

                # Scan archive members for YARA rule matches while open.
                # This has to run after verifying the ZIP archive, otherwise
                # the scanner can throw an exception and hide the contextual
                # information about the corrupted file.
                if scan:
                    yara_match = scanner.check_members(
                        scanner.iter_zip_members(zfp),
                        archive_name=os.path.basename(filename),
                        archive_type="zip",
                        metrics=metrics,
                    )
                    if yara_match is not None:
                        metrics.increment(
                            "warehouse.upload.yara.match",
                            tags=[f"rule:{yara_match.rule}", "archive_type:zip"],
                        )
                        sentry_sdk.capture_message(
                            f"YARA rule {yara_match.rule!r} matched "
                            f"{yara_match.member!r} in {os.path.basename(filename)}"
                        )
                        return False, yara_match.message

        except zipfile.BadZipFile, zlib.error:
            return False, "Unable to read ZIP archive"

    elif filename.endswith(".tar.gz"):
        if not is_tarfile:
            return False, "File is not a tarfile"

        # Ensure that this is a valid tar file, and that it contains PKG-INFO.
        # TODO: Ideally Ensure the compression ratio is not absurd
        # (decompression bomb), like we do for wheels above.
        try:
            # Ignore SIM115: the returned TarFile is managed by the context below.
            tar_context = (
                tarfile.open(filename, "r:gz")  # noqa: SIM115
                if archive is None
                else nullcontext(archive)
            )
            with tar_context as tar:
                # This decompresses the entire stream to validate it and the
                # tar within.  Easy CPU DoS attack. :/
                with metrics.timed("warehouse.upload.tarfile.getnames"):
                    top_level = _commonpath(tar.getnames())

                tar_result = _is_valid_sdist_tar(tar, metrics)
                if not tar_result[0]:
                    return tar_result

                if (alias := _non_canonical_member_path(tar.getnames())) is not None:
                    return False, f"Archive member path is not normalized: {alias!r}"
                if top_level in [".", "/", ""]:
                    return (
                        False,
                        "Incorrect number of top-level directories in sdist",
                    )
                target_file = os.path.join(top_level, "PKG-INFO")
                try:
                    tar.getmember(target_file)
                except KeyError:
                    return False, f"PKG-INFO not found at {target_file}"

                # Scan archive members for YARA rule matches while open
                if scan:
                    yara_match = scanner.check_members(
                        scanner.iter_tar_members(tar),
                        archive_name=os.path.basename(filename),
                        archive_type="tar",
                        metrics=metrics,
                    )
                    if yara_match is not None:
                        metrics.increment(
                            "warehouse.upload.yara.match",
                            tags=[f"rule:{yara_match.rule}", "archive_type:tar"],
                        )
                        sentry_sdk.capture_message(
                            f"YARA rule {yara_match.rule!r} matched "
                            f"{yara_match.member!r} in {os.path.basename(filename)}"
                        )
                        return False, yara_match.message

                return tar_result

        except tarfile.ReadError, EOFError, zlib.error:
            return False, "Unable to read gzip-compressed tar archive"

    else:
        return False, "Unsupported distribution file extension"

    return True, None


def _is_duplicate_file(db_session, filename, hashes):
    """
    Check to see if file already exists, and if it's content matches.
    A file is considered to exist if its filename *or* blake2 digest are
    present in a file row in the database.

    Returns:
    - True: This file is a duplicate and all further processing should halt.
    - False: This file exists, but it is not a duplicate.
    - None: This file does not exist.
    """

    file_ = (
        db_session.query(File)
        .filter(
            (File.filename == filename)
            | (File.blake2_256_digest == hashes["blake2_256"])
        )
        .first()
    )

    if file_ is not None:
        return (
            file_.filename == filename
            and file_.sha256_digest == hashes["sha256"]
            and file_.blake2_256_digest == hashes["blake2_256"]
        )

    return None


def _sort_releases(request: Request, project: Project):
    releases = (
        request.db.query(Release)
        .filter(Release.project == project)
        .options(
            orm.load_only(
                Release.project_id,
                Release.version,
                Release._pypi_ordering,
            )
        )
        # Acquire row locks in a deterministic order (by PK) to prevent deadlocks
        # when concurrent uploads to the same project both run _sort_releases.
        .with_for_update()
        .order_by(Release.id)
        .all()
    )
    for i, r in enumerate(
        sorted(releases, key=lambda x: packaging_legacy.version.parse(x.version))
    ):
        # NOTE: If we set r._pypi_ordering, even to the same value it was
        #       previously, then SQLAlchemy will decide that it needs to load
        #       Release.description (with N+1 queries) for some reason that I
        #       can't possibly fathom why. The SQLAlchemy docs say that
        #       raisedload doesn't prevent SQLAlchemy for doing queries that it
        #       needs to do for the Unit of Work pattern, so I guess since each
        #       Release object was modified it feels the need to load each of
        #       them... but I haven no idea why that means it feels the need to
        #       load the Release.description relationship as well.
        #
        #       Technically, we can still execute a query for every release if
        #       someone goes back and releases a version "0" or something that
        #       would cause most or all of the releases to need to "shift" and
        #       get updated.
        #
        #       We maybe want to convert this away from using the ORM and build up
        #       a mapping of Release.id -> new _pypi_ordering and do a single bulk
        #       update query to eliminate the possibility we trigger this again.
        if r._pypi_ordering != i:
            r._pypi_ordering = i


def _commonpath(values):
    # Handles empty lists, which os.path.commonpath()
    # rejects where os.path.commonprefix() would return
    # an empty string.
    if not values:
        return ""
    return os.path.commonpath(values)


def _non_canonical_member_path(names: Iterable[str]) -> str | None:
    """
    Return the first archive member path that an installer would normalize to
    a different path, or ``None`` if every path is already canonical.

    pip maps wheel members through ``PurePosixPath`` and tar extraction
    normalizes too, so ``x.dist-info/./METADATA`` lands on ``METADATA`` and
    replaces the entry Warehouse validated.
    """
    for name in names:
        if name.startswith("/") or posixpath.normpath(name) != name.rstrip("/"):
            return name
    return None


def _validate_artifact_dependencies(
    request: Request, filetype: str, description: str, content: bytes
) -> None:
    """
    Reject an artifact whose own metadata file declares a direct dependency.

    ``description`` names the artifact and file for the error message, e.g.
    ``"Wheel 'foo.whl' has invalid METADATA"``.
    """
    try:
        metadata.validate_artifact_dependencies(content)
    except metadata.InvalidMetadata as error:
        request.metrics.increment(
            "warehouse.upload.failed",
            tags=["reason:invalid-artifact-metadata", f"filetype:{filetype}"],
        )
        raise _exc_with_message(
            HTTPBadRequest,
            f"{description} ({error.field}): {error}. "
            "See https://packaging.python.org/specifications/core-metadata "
            "for more information.",
        )


def _ensure_user_can_upload(request: Request) -> None:
    """Enforce per-user upload prerequisites: a verified primary email and 2FA.

    Called from the upload view after the project permission check (and
    before new-project creation) so that a user who lacks permission to a
    project sees the permission error rather than a confusing email or 2FA
    error.

    See: https://github.com/pypi/warehouse/issues/18575
    """
    # These checks only make sense when our authenticated identity is a user,
    # not a project identity (like OIDC-minted tokens.)
    if not request.user:
        return

    if not (request.user.primary_email and request.user.primary_email.verified):
        request.metrics.increment(
            "warehouse.upload.failed", tags=["reason:unverified-email"]
        )
        raise _exc_with_message(
            HTTPForbidden,
            (
                "User {!r}, associated with the API token used, does not "
                "have a verified primary email address. Please add a "
                "verified primary email before attempting to upload to "
                "PyPI. See {project_help} for more information."
            ).format(
                request.user.username,
                project_help=request.user_docs_url(
                    "/your-account/managing-your-account/",
                    anchor="email-address-verification",
                ),
            ),
        ) from None

    if not request.user.has_two_factor:
        request.metrics.increment("warehouse.upload.failed", tags=["reason:no-2fa"])
        raise _exc_with_message(
            HTTPForbidden,
            (
                "User {!r}, associated with the API token used, does not "
                "have two-factor authentication enabled. Please enable "
                "two-factor authentication before attempting to upload to "
                "PyPI. See {project_help} for more information."
            ).format(
                request.user.username,
                project_help=request.user_docs_url(
                    "/your-account/two-factor-authentication/"
                ),
            ),
        ) from None


def _get_organization_by_name(request: Request, organization_name: str) -> Organization:
    """Look up an organization named in an upload, by any of its current or past names.

    Organization names are public, so saying that one doesn't exist discloses nothing.
    """
    organization_service = request.find_service(IOrganizationService, context=None)
    organization = organization_service.get_organization_by_name(organization_name)

    if organization is None:
        request.metrics.increment(
            "warehouse.upload.failed", tags=["reason:org-not-found"]
        )
        raise _exc_with_message(
            HTTPBadRequest, f"Organization {organization_name!r} does not exist."
        )

    return organization


def _get_organization_for_new_project(
    request: Request, organization_name: str
) -> Organization:
    """Resolve and authorize the organization a new project will be created in.

    Only organization Owners may create projects this way: a project created in
    an organization has no user roles, and the Project ACL grants organization
    Owners (but not Managers) access to it, so anyone else would be locked out of
    the project they just created. We check the role directly rather than via
    ``request.has_permission()``, since upload tokens can only ever grant
    ``ProjectsUpload``.

    The role check comes before the standing check, so that the standing of an
    organization isn't disclosed to non-owners.
    """
    organization = _get_organization_by_name(request, organization_name)

    organization_service = request.find_service(IOrganizationService, context=None)
    role = organization_service.get_organization_role_by_user(
        organization.id, request.user.id
    )
    if role is None or role.role_name != OrganizationRoleType.Owner:
        request.metrics.increment(
            "warehouse.upload.failed", tags=["reason:org-permission-denied"]
        )
        raise _exc_with_message(
            HTTPForbidden,
            (
                f"The user {request.user.username!r} isn't allowed to create "
                f"projects in organization {organization.name!r}. Only "
                "organization owners can create new projects when uploading."
            ),
        )

    if not organization.is_in_good_standing():
        request.metrics.increment(
            "warehouse.upload.failed", tags=["reason:org-not-active"]
        )
        raise _exc_with_message(
            HTTPBadRequest,
            (
                f"Organization {organization.name!r} is inactive. "
                "This may be due to inactive billing for Company Organizations, "
                "or administrator intervention for Community Organizations. "
                "Please contact support+orgs@pypi.org."
            ),
        )

    return organization


def _close_upload_tempfiles(request):
    # WebOb's multipart parsing creates two tempfiles when the body is large
    # enough to exceed ``request_body_tempfile_limit``: one buffering the raw
    # request body (``body_file_raw``) and one per file field on the parsed
    # FieldStorage. Neither is closed by WebOb on its own — without explicit
    # cleanup the OS file descriptors are only reclaimed when the request is
    # garbage collected, triggering ResourceWarning under -W error.
    #
    # This runs once per pyramid_retry attempt, and a retried attempt reuses
    # the same parsed POST, so if this attempt is about to be retried, rewind
    # the upload instead of closing it. The error is still in flight here
    # (we're in ``invoke_request``'s ``finally``) unless an exception view
    # already rendered it, in which case it's on ``request.exception``.
    upload = getattr(request.POST.get("content"), "file", None)
    exc = sys.exception() or getattr(request, "exception", None)
    if exc is not None and pyramid_retry.is_error_retryable(request, exc):
        if upload is not None:
            upload.seek(0)
        return
    if upload is not None:
        upload.close()
    body_file = request.body_file_raw
    if hasattr(body_file, "close") and not getattr(body_file, "closed", True):
        body_file.close()


@view_config(
    route_name="forklift.legacy.file_upload",
    uses_session=True,
    require_csrf=False,
    require_methods=["POST"],
    has_translations=True,
    permit_duplicate_post_keys=True,
    decorator=[sanitize, ensure_uploads_allowed],
)
def file_upload(request):
    # Log an attempt to upload
    request.metrics.increment("warehouse.upload.attempt")

    # WebOb's multipart parser backs the request body and uploaded "content"
    # field with tempfiles; ensure they're closed at request teardown
    # regardless of which exit path this view takes, so the fds aren't
    # reclaimed by GC later (which would surface as a ResourceWarning). An
    # attempt that pyramid_retry is about to retry keeps them open instead.
    request.add_finished_callback(_close_upload_tempfiles)

    # This is a list of warnings that we'll emit *IF* the request is successful.
    warnings: list[str] = []

    # We require protocol_version 1, it's the only supported version however
    # passing a different version should raise an error.
    if request.POST.get("protocol_version", "1") != "1":
        request.metrics.increment(
            "warehouse.upload.failed", tags=["reason:unsupported-protocol-version"]
        )
        raise _exc_with_message(HTTPBadRequest, "Unknown protocol version.")

    # Validate and process the incoming file data.
    form = UploadForm(request.POST)

    if not form.validate():
        for field_name in _error_message_order:
            if field_name in form.errors:
                break
        else:
            field_name = min(form.errors.keys())

        if field_name in form:
            field = form[field_name]
            if field.description and isinstance(field, wtforms.StringField):
                error_message = (
                    "{value!r} is an invalid value for {field}. ".format(
                        value=(
                            field.data[:30] + "..." + field.data[-30:]
                            if field.data and len(field.data) > 60
                            else field.data or ""
                        ),
                        field=field.description,
                    )
                    + f"Error: {form.errors[field_name][0]} "
                    + "See "
                    "https://packaging.python.org/specifications/core-metadata"
                    + " for more information."
                )
            else:
                error_message = (
                    f"Invalid value for {field_name}. Error: "
                    f"{form.errors[field_name][0]}"
                )
        else:
            error_message = f"Error: {form.errors[field_name][0]}"

        request.metrics.increment(
            "warehouse.upload.failed", tags=["reason:invalid-form-data"]
        )
        raise _exc_with_message(HTTPBadRequest, error_message)

    # Get a validated Metadata object from the form data.
    # TODO: We should eventually extract this data out of the artifact and use that,
    #       but for now we'll continue to use the form data. Until then, only the
    #       artifact's dependency fields are checked, further down.
    #       See: https://github.com/pypi/warehouse/issues/8090
    try:
        meta = metadata.parse(None, form_data=request.POST)
    except* metadata.InvalidMetadata as exc:
        # Turn our list of errors into a mapping of errors, keyed by the field
        errors: dict = {}
        for error in exc.exceptions:
            errors.setdefault(error.field, []).append(error)

        # These errors are most important, because they tend to influence all of
        # the other errors.
        for field_name in _error_message_order:
            if field_name in errors:
                break
        else:
            field_name = min(errors.keys())

        # Return an error for the field, using the first error that we can find
        # for that field
        error = errors[field_name][0]
        error_msg = str(error)
        request.metrics.increment(
            "warehouse.upload.failed", tags=["reason:invalid-metadata"]
        )
        _see_url = "https://packaging.python.org/specifications/core-metadata"
        if field_name == "version":
            if any("use of local versions" in str(e) for e in errors["version"]):
                _see_url = (
                    "https://packaging.python.org/en/latest/specifications/"
                    "version-specifiers/#local-version-identifiers"
                )
            elif any("after normalization" in str(e) for e in errors["version"]):
                _see_url = request.user_docs_url(
                    "/project_metadata/", anchor="version-length-limit"
                )
        raise _exc_with_message(
            HTTPBadRequest,
            " ".join(
                [
                    error_msg + ("." if not error_msg.endswith(".") else ""),
                    f"See {_see_url} for more information.",
                ]
            ),
        )

    # Ensure that we have file data in the request.
    if "content" not in request.POST:
        request.metrics.increment("warehouse.upload.failed", tags=["reason:no-file"])
        raise _exc_with_message(HTTPBadRequest, "Upload payload does not have a file.")

    # Set a statement timeout for this connection to prevent long-running
    # transactions from holding database locks indefinitely. The upload
    # operation holds a global advisory lock for journal monotonicity,
    # so limiting transaction duration prevents lock pile-up.
    # 600 seconds (10 minutes) allows for large file uploads while
    # providing an upper bound on lock duration.
    request.db.execute(text("SET statement_timeout = '600s'"))

    # Look up the project first before doing anything else, this is so we can
    # automatically register it if we need to and can check permissions before
    # going any further.
    project = (
        request.db.query(Project)
        .filter(Project.normalized_name == func.normalize_pep426_name(form.name.data))
        .first()
    )

    if project is None:
        # Another sanity check: we should be preventing non-user identities
        # from creating projects in the first place with scoped tokens,
        # but double-check anyways.
        # This can happen if a user mismatches between the project name in
        # their pending publisher (1) and the project name in their metadata (2):
        # the pending publisher will create an empty project named (1) and will
        # produce a valid API token, but the project lookup above uses (2)
        # and will fail because (1) != (2).
        if not request.user:
            request.metrics.increment(
                "warehouse.upload.failed", tags=["reason:non-user-identity"]
            )
            raise _exc_with_message(
                HTTPBadRequest,
                (
                    "Non-user identities cannot create new projects. "
                    "This was probably caused by successfully using a pending "
                    "publisher but specifying the project name incorrectly (either "
                    "in the publisher or in your project's metadata). Please ensure "
                    "that both match. "
                    "See: https://docs.pypi.org/trusted-publishers/troubleshooting/"
                ),
            )

        # Enforce email/2FA prerequisites before creating a brand new project,
        # so we don't leave an empty project record behind on rejection.
        _ensure_user_can_upload(request)

        # If an organization was named, the new project is created in it, is
        # metered against the organization's rate limit, and gets no user roles.
        organization = (
            _get_organization_for_new_project(request, form.organization.data)
            if form.organization.data
            else None
        )

        # We attempt to create the project.
        project_service = request.find_service(IProjectService)
        try:
            project = project_service.create_project(
                form.name.data,
                request.user,
                request,
                creator_is_owner=organization is None,
                organization_id=None if organization is None else organization.id,
            )
        except HTTPException as exc:
            request.metrics.increment(
                "warehouse.upload.failed", tags=["reason:project-creation-failed"]
            )
            raise _exc_with_message(exc.__class__, exc.detail) from None
        except RateLimiterException:
            request.metrics.increment(
                "warehouse.upload.failed", tags=["reason:rate-limited"]
            )
            msg = "Too many new projects created"
            raise _exc_with_message(HTTPTooManyRequests, msg)

        # `create_project()` already linked the project to the organization, so
        # only record the events and notify the owners here.
        if organization is not None:
            add_organization_project_and_notify(
                request, organization, project, link=False
            )

    # Check that the identity has permission to do things to this project. If this
    # is a new project, this also acts as a sanity check on the access we just set
    # up: the Owner role added for the uploader, or for a project created in an
    # organization, the uploader's Owner role in that organization.
    allowed = request.has_permission(Permissions.ProjectsUpload, project)
    if not allowed:
        reason = getattr(allowed, "reason", None)
        if request.user:
            msg = (
                (
                    "The user '{}' isn't allowed to upload to project '{}'. "
                    "See {} for more information."
                ).format(
                    request.user.username,
                    project.name,
                    request.user_docs_url(
                        "/project-management/choosing-a-name/",
                        anchor="why-isnt-my-desired-project-name-available",
                    ),
                )
                if reason is None
                else allowed.msg
            )
        else:
            msg = (
                (
                    "The given token isn't allowed to upload to project '{}'. "
                    "See {} for more information."
                ).format(
                    project.name,
                    request.user_docs_url("/trusted-publishers/troubleshooting/"),
                )
                if reason is None
                else allowed.msg
            )
        request.metrics.increment(
            "warehouse.upload.failed", tags=["reason:permission-denied"]
        )
        raise _exc_with_message(HTTPForbidden, msg)

    _ensure_user_can_upload(request)

    # Naming an organization asserts that the project belongs to it; it never moves
    # the project. This comes after the permission check, so that it can't be used
    # to probe which organization owns a project. A project created above passes.
    if form.organization.data:
        organization = _get_organization_by_name(request, form.organization.data)
        if project.organization is None or project.organization.id != organization.id:
            request.metrics.increment(
                "warehouse.upload.failed", tags=["reason:org-mismatch"]
            )
            raise _exc_with_message(
                HTTPBadRequest,
                (
                    f"Project {project.name!r} is not owned by organization "
                    f"{organization.name!r}."
                ),
            )

    # If organization owned project, check if the organization is active.
    # Inactive organizations cannot upload new releases to their projects.
    if project.organization and not project.organization.is_in_good_standing():
        request.metrics.increment(
            "warehouse.upload.failed", tags=["reason:org-not-active"]
        )
        raise _exc_with_message(
            HTTPBadRequest,
            (
                "Organization account owning this project is inactive. "
                "This may be due to inactive billing for Company Organizations, "
                "or administrator intervention for Community Organizations. "
                "Please contact support+orgs@pypi.org."
            ),
        )

    # If this is a user identity (i.e: API token) but there exists
    # a trusted publisher for this project, send an email warning that an
    # API token was used to upload a project where Trusted Publishing is configured.
    # Only do this once per (API token, project) combination.
    if request.user and project.oidc_publishers:
        macaroon: Macaroon = request.identity.macaroon
        # If we haven't warned about use of this particular API token and project
        # combination, send the warning email
        warning_exists = request.db.query(
            exists().where(
                and_(
                    ProjectMacaroonWarningAssociation.macaroon_id == macaroon.id,
                    ProjectMacaroonWarningAssociation.project_id == project.id,
                )
            )
        ).scalar()
        if not warning_exists:
            send_api_token_used_in_trusted_publisher_project_email(
                request,
                set(project.users),
                project_name=project.name,
                token_owner_username=request.user.username,
                token_name=macaroon.description,
            )
            request.db.add(
                ProjectMacaroonWarningAssociation(
                    macaroon_id=macaroon.id,
                    project_id=project.id,
                )
            )
    # Update name if it differs but is still equivalent. We don't need to check if
    # they are equivalent when normalized because that's already been done when we
    # queried for the project.
    if project.name != meta.name:
        project.name = meta.name

    # Render our description so we can save from having to render this data every time
    # we load a project description page.
    rendered = None
    if meta.description:
        description_content_type = meta.description_content_type or "text/x-rst"

        rendered = readme.render(
            meta.description, description_content_type, use_fallback=False
        )

        # Uploading should prevent broken rendered descriptions.
        if rendered is None:
            if meta.description_content_type:
                message = (
                    "The description failed to render for "
                    f"'{description_content_type}'."
                )
            else:
                message = (
                    "The description failed to render "
                    "in the default format of reStructuredText."
                )
            request.metrics.increment(
                "warehouse.upload.failed", tags=["reason:invalid-description"]
            )
            raise _exc_with_message(
                HTTPBadRequest,
                "{message} See {projecthelp} for more information.".format(
                    message=message,
                    projecthelp=request.user_docs_url(
                        "/project-management/project-descriptions/",
                        anchor="specifying-the-long-description",
                    ),
                ),
            ) from None

    # Verify any verifiable URLs
    project_urls = (
        {}
        if not meta.project_urls
        else {
            name: {
                "url": url,
                "verified": verify_url(
                    url=url,
                    publisher=request.oidc_publisher,
                    project_name=project.name,
                    project_normalized_name=project.normalized_name,
                ),
            }
            for name, url in meta.project_urls.items()
        }
    )
    home_page = meta.home_page
    home_page_verified = (
        False
        if home_page is None
        else verify_url(
            url=home_page,
            publisher=request.oidc_publisher,
            project_name=project.name,
            project_normalized_name=project.normalized_name,
        )
    )

    download_url = meta.download_url
    download_url_verified = (
        False
        if download_url is None
        else verify_url(
            url=download_url,
            publisher=request.oidc_publisher,
            project_name=project.name,
            project_normalized_name=project.normalized_name,
        )
    )

    author_email = meta.author_email
    author_email_verified = (
        False
        if author_email is None
        else verify_email(email=author_email, project=project)
    )
    maintainer_email = meta.maintainer_email
    maintainer_email_verified = (
        False
        if maintainer_email is None
        else verify_email(email=maintainer_email, project=project)
    )

    try:
        is_new_release = False
        canonical_version = packaging.utils.canonicalize_version(meta.version)
        release = (
            request.db.query(Release)
            .filter(
                (Release.project == project)
                & (Release.canonical_version == canonical_version)
            )
            .one()
        )
    except MultipleResultsFound:
        # There are multiple releases of this project which have the same
        # canonical version that were uploaded before we checked for
        # canonical version equivalence, so return the exact match instead
        release = (
            request.db.query(Release)
            .filter(
                (Release.project == project) & (Release.version == str(meta.version))
            )
            .one()
        )
    except NoResultFound:
        # Get all the classifiers for this release
        release_classifiers = (
            request.db.query(Classifier)
            .filter(Classifier.classifier.in_(meta.classifiers or []))
            .all()
        )

        release = Release(
            project=project,
            _classifiers=release_classifiers,
            dependencies=list(
                _construct_dependencies(
                    meta,
                    {
                        "requires": DependencyKind.requires,
                        "provides": DependencyKind.provides,
                        "obsoletes": DependencyKind.obsoletes,
                        "requires_dist": DependencyKind.requires_dist,
                        "provides_dist": DependencyKind.provides_dist,
                        "obsoletes_dist": DependencyKind.obsoletes_dist,
                        "requires_external": DependencyKind.requires_external,
                    },
                )
            ),
            version=str(meta.version),
            canonical_version=canonical_version,
            description=Description(
                content_type=meta.description_content_type,
                raw=meta.description or "",
                html=rendered or "",
                rendered_by=readme.renderer_version(),
            ),
            home_page=home_page,
            home_page_verified=home_page_verified,
            download_url=download_url,
            download_url_verified=download_url_verified,
            project_urls=project_urls,
            author_email=author_email,
            author_email_verified=author_email_verified,
            maintainer_email=maintainer_email,
            maintainer_email_verified=maintainer_email_verified,
            # TODO: Fix this, we currently treat platform as if it is a single
            #       use field, but in reality it is a multi-use field, which the
            #       packaging.metadata library handles correctly.
            #
            #       For now, we'll simulate the old behavior by picking the first
            #       value, if there is a value.
            platform=meta.platforms[0] if meta.platforms else None,
            # TODO: packaging.metadata has already parsed this into a list for us,
            #       which we now go and turn it back into a string, we should fix
            #       this and store this as a list.
            keywords=", ".join(meta.keywords) if meta.keywords else None,
            keywords_array=(strip_keywords(meta.keywords) if meta.keywords else None),
            requires_python=str(meta.requires_python) if meta.requires_python else None,
            # Since dynamic field values are RFC 822 email headers, which are
            # case-insensitive, normalize them to title-case so we don't have
            # to store every possible variation, and can use an enum to restrict them
            # in the database
            dynamic=[x.title() for x in meta.dynamic] if meta.dynamic else None,
            **{
                k: getattr(meta, k)
                for k in (
                    # This is a list of all the fields in the form that we
                    # should pull off and insert into our new release.
                    "summary",
                    "license",
                    "license_expression",
                    "license_files",
                    "author",
                    "maintainer",
                    "provides_extra",
                )
            },
            uploader=request.user or None,
            uploaded_via=request.user_agent,
        )
        request.db.add(release)
        is_new_release = True

        project.record_event(
            tag=EventTag.Project.ReleaseAdd,
            request=request,
            additional={
                "submitted_by": (
                    request.user.username if request.user else "OpenID created token"
                ),
                "canonical_version": release.canonical_version,
                "publisher_url": (
                    request.oidc_publisher.publisher_url(request.oidc_claims)
                    if request.oidc_publisher
                    else None
                ),
                "uploaded_via_trusted_publisher": bool(request.oidc_publisher),
            },
        )

        # TODO: We need a better solution to this than to just do it inline inside
        #       this method. Ideally the version field would just be sortable, but
        #       at least this should be some sort of hook or trigger.
        _sort_releases(request, project)

    # Pull the filename out of our POST data.
    filename = request.POST["content"].filename

    # Ensure the filename doesn't contain any characters that are too 🌶️spicy🥵
    # TODO: refactor to accept `request` and emit metrics, or return a list of errors
    #  and handle them here and emit metrics.
    _validate_filename(filename, filetype=form.filetype.data)

    # Check the content type of what is being uploaded
    if not request.POST["content"].type or request.POST["content"].type.startswith(
        "image/"
    ):
        request.metrics.increment(
            "warehouse.upload.failed", tags=["reason:invalid-content-type"]
        )
        raise _exc_with_message(HTTPBadRequest, "Invalid distribution file.")

    # The project may or may not have a file size specified on the project, if
    # it does then it may or may not be smaller or larger than our global file
    # size limits. Additionally, if the project belongs to an organization,
    # we also consider the organization's limits and use the most generous one.
    file_size_limit = project.upload_limit_size
    project_size_limit = project.total_size_limit_value

    file_data = None
    with tempfile.TemporaryDirectory() as tmpdir, ExitStack() as archive_stack:
        temporary_filename = os.path.join(tmpdir, filename)

        # Buffer the entire file onto disk, checking the hash of the file as we
        # go along.
        with open(temporary_filename, "wb") as fp:
            file_size = 0
            file_hashes = {
                "md5": hashlib.md5(usedforsecurity=False),
                "sha256": hashlib.sha256(),
                "blake2_256": hashlib.blake2b(digest_size=256 // 8),
            }
            metadata_file_hashes = {}
            for chunk in iter(lambda: request.POST["content"].file.read(8096), b""):
                file_size += len(chunk)
                if file_size > file_size_limit:
                    raise _exc_with_message(
                        HTTPBadRequest,
                        "File too large. "
                        f"Limit for project {project.name!r} is "
                        f"{file_size_limit // ONE_MIB} MB. "
                        "See "
                        + request.user_docs_url(
                            "/project-management/storage-limits/",
                            anchor="requesting-a-file-size-limit-increase",
                        )
                        + " for more information.",
                    )
                if file_size + project.total_size > project_size_limit:
                    raise _exc_with_message(
                        HTTPBadRequest,
                        "Project size too large. Limit for "
                        f"project {project.name!r} total size is "
                        f"{project_size_limit // ONE_GIB} GB. "
                        "See "
                        + request.user_docs_url(
                            "/project-management/storage-limits/",
                            anchor="requesting-a-project-size-limit-increase",
                        )
                        + " for more information.",
                    )
                fp.write(chunk)
                for hasher in file_hashes.values():
                    hasher.update(chunk)

        # Take our hash functions and compute the final hashes for them now.
        file_hashes = {k: h.hexdigest().lower() for k, h in file_hashes.items()}

        # Actually verify the digests that we've gotten. We're going to use
        # hmac.compare_digest even though we probably don't actually need to
        # because it's better safe than sorry. In the case of multiple digests
        # we expect them all to be given.
        if not all(
            hmac.compare_digest(
                getattr(form, f"{digest_name}_digest").data.lower(),
                digest_value,
            )
            for digest_name, digest_value in file_hashes.items()
            if getattr(form, f"{digest_name}_digest").data
        ):
            request.metrics.increment(
                "warehouse.upload.failed", tags=["reason:digest-mismatch"]
            )
            raise _exc_with_message(
                HTTPBadRequest,
                "The digest supplied does not match a digest calculated "
                "from the uploaded file.",
            )

        # Check to see if the file that was uploaded exists already or not.
        is_duplicate = _is_duplicate_file(request.db, filename, file_hashes)
        if is_duplicate:
            request.tm.doom()
            return HTTPOk()
        if is_duplicate is not None:
            request.metrics.increment(
                "warehouse.upload.failed", tags=["reason:duplicate-file"]
            )
            raise _exc_with_message(
                HTTPBadRequest,
                # Note: Changing this error message to something that doesn't
                # start with "File already exists" will break the
                # --skip-existing functionality in twine
                # ref: https://github.com/pypi/warehouse/issues/3482
                # ref: https://github.com/pypa/twine/issues/332
                "File already exists "
                f"({filename!r}, with blake2_256 hash {file_hashes['blake2_256']!r})."
                " See "
                + request.user_docs_url(
                    "/publishing/troubleshooting/",
                    anchor=(
                        "why-am-i-getting-a-filename-or-contents-already-exists-"
                        "or-filename-has-been-previously-used-error"
                    ),
                )
                + " for more information.",
            )

        # Check to see if the file that was uploaded exists in our filename log
        if request.db.query(
            request.db.query(Filename).filter(Filename.filename == filename).exists()
        ).scalar():
            request.metrics.increment(
                "warehouse.upload.failed", tags=["reason:filename-reuse"]
            )
            raise _exc_with_message(
                HTTPBadRequest,
                "This filename was previously used by a file that has since been "
                "deleted. Use a different version. See "
                + request.user_docs_url(
                    "/publishing/troubleshooting/",
                    anchor=(
                        "why-am-i-getting-a-filename-or-contents-already-exists-"
                        "or-filename-has-been-previously-used-error"
                    ),
                )
                + " for more information.",
            )

        # Check that the release is either new or that the release
        # is still within the window allowing new files to be published.
        # Note that this feature explicitly doesn't protect against
        # users deleting and recreating releases in the UI, only
        # against uploads through compromised API tokens or workflows.
        if added_late(dt.datetime.now(), release.created):
            request.metrics.increment(
                "warehouse.upload.failed", tags=["reason:closed-release"]
            )
            raise _exc_with_message(
                HTTPBadRequest,
                f"Uploading new files to releases older than "
                f"{MAXIMUM_AGE_FOR_NEW_UPLOADS.days} days is not allowed.",
            )

        if form.filetype.data == "sdist":
            # Only one sdist may be uploaded per release.
            if request.db.query(
                request.db.query(File)
                .filter((File.release == release) & (File.packagetype == "sdist"))
                .exists()
            ).scalar():
                request.metrics.increment(
                    "warehouse.upload.failed", tags=["reason:duplicate-sdist"]
                )
                raise _exc_with_message(
                    HTTPBadRequest, "Only one sdist may be uploaded per release."
                )

            # Extract the project name and version from the filename and check it.
            try:
                name_from_filename, _version_from_filename = (
                    packaging.utils.parse_sdist_filename(filename)
                )
            except packaging.utils.InvalidSdistFilename:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=["reason:invalid-filename", f"filetype:{form.filetype.data}"],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Invalid source distribution filename: {filename}",
                )

            # The previous function fails to accommodate the edge case where
            # versions may contain hyphens, so we handle that here based on
            # what we were expecting. This requires there to be at least two
            # hyphens in the filename: one between the project name & version
            # and one inside the version
            if (
                meta.version.is_postrelease
                and name_from_filename != packaging.utils.canonicalize_name(meta.name)
                and filename.count("-") >= 2
            ):
                try:
                    # The distribution is a source distribution, the version is a
                    # postrelease, and the project name doesn't match, so
                    # there may be a hyphen in the version. Split the filename on the
                    # second to last hyphen instead.
                    name_from_filename = filename.rpartition("-")[0].rpartition("-")[0]
                    version_string_from_filename = filename[
                        len(name_from_filename) + 1 : -len(".tar.gz")
                    ]
                    packaging.version.Version(version_string_from_filename)
                except packaging.version.InvalidVersion:
                    # If the version isn't valid, we're not on this edge case.
                    pass

            # Check if the file corresponds to the project by comparing the
            # canonicalized name in the filename to the project name. This does
            # not enforce normalization.
            if (
                packaging.utils.canonicalize_name(name_from_filename)
                != project.normalized_name
            ):
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=[
                        "reason:invalid-filename-normalized",
                        f"filetype:{form.filetype.data}",
                    ],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Start filename for {project.name!r} with "
                    f"{project.normalized_name.replace('-', '_')!r}.",
                )

            # PEP 625: Enforcement of source distribution filename
            # normalization.
            expected_name = project.normalized_name.replace("-", "_")
            expected_version = str(meta.version)
            expected_filename = f"{expected_name}-{expected_version}.tar.gz"

            if filename != expected_filename:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=["reason:invalid-sdist-filename-normalization"],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Filename {filename!r} is invalid, should be "
                    f"{expected_filename!r}.",
                )

        # Check the file to make sure it is a valid distribution file.
        _scan = not request.flags.enabled(AdminFlagValue.DISABLE_UPLOAD_SCANNING)
        with request.metrics.timed(
            "warehouse.upload.validate",
            tags=[f"filetype:{form.filetype.data}"],
        ):
            try:
                upload_archive = _open_dist_file(
                    temporary_filename,
                    archive_stack,
                )
            except zipfile.BadZipFile, tarfile.ReadError, EOFError:
                upload_archive = None
            valid, detail = _is_valid_dist_file(
                temporary_filename,
                form.filetype.data,
                request.metrics,
                scan=_scan,
                archive=upload_archive,
            )
        if not valid:
            request.metrics.increment(
                "warehouse.upload.failed",
                tags=[
                    "reason:invalid-distribution-file",
                    f"filetype:{form.filetype.data}",
                    f"message:{detail}",
                ],
            )
            raise _exc_with_message(
                HTTPBadRequest, f"Invalid distribution file. {detail}"
            )

        if form.filetype.data == "sdist":
            filename = os.path.basename(temporary_filename)

            # _is_valid_dist_file above checked that this is a tarfile with a
            # member named PKG-INFO, but not what kind of member it is.
            tar = upload_archive
            assert isinstance(tar, tarfile.TarFile)
            top_level = _commonpath(tar.getnames())
            pkg_info_name = os.path.join(top_level, "PKG-INFO")
            pkg_info_member = tar.getmember(pkg_info_name)
            if not pkg_info_member.isfile() or pkg_info_member.size > MAX_PKG_INFO_SIZE:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=[
                        "reason:invalid-pkg-info",
                        f"filetype:{form.filetype.data}",
                    ],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Source distribution '{filename}' has invalid PKG-INFO: "
                    f"{pkg_info_name} must be a regular file no larger than "
                    f"{MAX_PKG_INFO_SIZE // ONE_MIB} MiB.",
                )
            # Reading a member re-inflates the stream from wherever the
            # validation scan left it, so time it like getnames above.
            with request.metrics.timed("warehouse.upload.tarfile.read_pkg_info"):
                pkg_info = tar.extractfile(pkg_info_member)
                assert pkg_info is not None  # isfile() above guarantees this
                pkg_info_content = pkg_info.read()
            _validate_artifact_dependencies(
                request,
                form.filetype.data,
                f"Source distribution '{filename}' has invalid PKG-INFO",
                pkg_info_content,
            )

            if meta.license_files:
                """
                Ensure all License-File keys exist in the sdist
                See https://peps.python.org/pep-0639/#add-license-file-field
                """
                for license_file in meta.license_files:
                    target_file = os.path.join(top_level, license_file)
                    try:
                        tar.getmember(target_file)
                    except KeyError:
                        request.metrics.increment(
                            "warehouse.upload.failed",
                            tags=[
                                "reason:missing-license-file",
                                f"filetype:{form.filetype.data}",
                            ],
                        )
                        raise _exc_with_message(
                            HTTPBadRequest,
                            f"License-File {license_file} does not exist in "
                            f"distribution file {filename} at {target_file}",
                        )

        # Check that if it's a binary wheel, it's on a supported platform
        if filename.endswith(".whl"):
            try:
                name, version, ___, tags = packaging.utils.parse_wheel_filename(
                    filename
                )
            except packaging.utils.InvalidWheelFilename as e:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=["reason:invalid-filename", f"filetype:{form.filetype.data}"],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    str(e),
                )

            for tag in tags:
                if not _valid_platform_tag(tag.platform):
                    request.metrics.increment(
                        "warehouse.upload.failed",
                        tags=["reason:unsupported-platform-tag"],
                    )
                    raise _exc_with_message(
                        HTTPBadRequest,
                        f"Binary wheel '{filename}' has an unsupported "
                        f"platform tag '{tag.platform}'.",
                    )

            if (canonical_name := packaging.utils.canonicalize_name(meta.name)) != name:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=[
                        "reason:invalid-filename-normalized",
                        f"filetype:{form.filetype.data}",
                    ],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Start filename for {project.name!r} with "
                    f"{canonical_name.replace('-', '_')!r}.",
                )

            # The parse_wheel_filename function does not enforce lowercasing,
            # and also returns a normalized name, so we must get the original
            # distribution name from the filename manually
            name_from_filename, _ = filename.split("-", 1)

            # PEP 427 / PEP 503: Enforcement of project name normalization.
            # Filenames that do not start with the fully normalized project name
            # are not be permitted.
            # https://packaging.python.org/en/latest/specifications/binary-distribution-format/#escaping-and-unicode
            normalized_name = project.normalized_name.replace("-", "_")
            if name_from_filename != normalized_name:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=[
                        "reason:invalid-filename-projectname",
                        f"filetype:{form.filetype.data}",
                    ],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Filename {filename!r} should contain the normalized "
                    f"project name {normalized_name!r}, not "
                    f"{name_from_filename!r}.",
                )

            if meta.version != version:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=[
                        "reason:invalid-filename-version",
                        f"filetype:{form.filetype.data}",
                    ],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Version in filename should be {str(meta.version)!r} not "
                    f"{str(version)!r}.",
                )

            filename = os.path.basename(temporary_filename)
            # Get the name and version from the original filename. Eventually this
            # should use packaging.utils.parse_wheel_filename(filename), but until then
            # we can't use this as it adds additional normalization to the project name
            # and version.
            name, version, _ = filename.split("-", 2)

            zfp = upload_archive
            assert isinstance(zfp, zipfile.ZipFile)

            if meta.license_files:
                """
                Ensure all License-File keys exist in the wheel
                See https://peps.python.org/pep-0639/#add-license-file-field
                """
                for license_file in meta.license_files:
                    license_filename = (
                        f"{name}-{version}.dist-info/licenses/{license_file}"
                    )
                    try:
                        zfp.read(license_filename)
                    except KeyError:
                        request.metrics.increment(
                            "warehouse.upload.failed",
                            tags=[
                                "reason:missing-license-file",
                                f"filetype:{form.filetype.data}",
                            ],
                        )
                        raise _exc_with_message(
                            HTTPBadRequest,
                            f"License-File {license_file} does not exist in "
                            f"distribution file {filename} at {license_filename}",
                        )

            try:
                validate_record(zfp)
            except MissingWheelRecordError:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=[
                        "reason:missing-record-file",
                        f"filetype:{form.filetype.data}",
                    ],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    "Wheel '{filename}' does not contain the required "
                    "RECORD file: {record_filename}".format(
                        filename=filename,
                        record_filename=f"{name}-{version}.dist-info/RECORD",
                    ),
                )
            except InvalidWheelRecordError:
                send_wheel_record_mismatch_email(
                    request,
                    set(project.users),
                    project_name=project.name,
                    filename=filename,
                )

            try:
                validate_entrypoints(zfp)
            except InvalidWheelEntryPointsError:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=[
                        "reason:invalid-entrypoints",
                        f"filetype:{form.filetype.data}",
                    ],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Wheel '{filename}' has invalid entry points defined in "
                    "the entry_points.txt file",
                )

            """
            Extract METADATA file from a wheel and return it as a content.
            The name of the .whl file is used to find the corresponding .dist-info dir.
            See https://peps.python.org/pep-0491/#file-contents
            """
            metadata_filename = f"{name}-{version}.dist-info/METADATA"
            try:
                wheel_metadata_contents = zfp.read(metadata_filename)
            except KeyError:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=[
                        "reason:missing-metadata-file",
                        f"filetype:{form.filetype.data}",
                    ],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Wheel '{filename}' does not contain the required "
                    f"METADATA file: {metadata_filename}",
                )
            _validate_artifact_dependencies(
                request,
                form.filetype.data,
                f"Wheel '{filename}' has invalid METADATA",
                wheel_metadata_contents,
            )
            try:
                with open(temporary_filename + ".metadata", "wb") as fp:
                    fp.write(wheel_metadata_contents)
            except OSError:
                request.metrics.increment(
                    "warehouse.upload.failed",
                    tags=[
                        "reason:filename-too-long",
                        f"filetype:{form.filetype.data}",
                    ],
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Filename is too long: '{filename}'",
                )

            metadata_file_hashes = {
                "sha256": hashlib.sha256(),
                "blake2_256": hashlib.blake2b(digest_size=256 // 8),
            }
            for hasher in metadata_file_hashes.values():
                hasher.update(wheel_metadata_contents)
            metadata_file_hashes = {
                k: h.hexdigest().lower() for k, h in metadata_file_hashes.items()
            }

        # If the user provided attestations, verify them
        # We persist these attestations subsequently, only after the
        # release file is persisted.
        integrity_service: IIntegrityService = request.find_service(
            IIntegrityService, context=None
        )
        attestations: list[Attestation] = []
        if "attestations" in request.POST and not request.flags.enabled(
            AdminFlagValue.DISABLE_PEP740
        ):
            try:
                attestations = integrity_service.parse_attestations(
                    request,
                    Distribution(name=filename, digest=file_hashes["sha256"]),
                )
            except AttestationUploadError as e:
                request.metrics.increment(
                    "warehouse.upload.failed", tags=["reason:invalid-attestations"]
                )
                raise _exc_with_message(
                    HTTPBadRequest,
                    f"Invalid attestations supplied during upload: {e}",
                )

        # Store the information about the file in the database.
        file_ = File(
            release=release,
            filename=filename,
            python_version=form.pyversion.data,
            packagetype=form.filetype.data,
            comment_text=form.comment.data,
            size=file_size,
            md5_digest=file_hashes["md5"],
            sha256_digest=file_hashes["sha256"],
            blake2_256_digest=file_hashes["blake2_256"],
            metadata_file_sha256_digest=metadata_file_hashes.get("sha256"),
            metadata_file_blake2_256_digest=metadata_file_hashes.get("blake2_256"),
            # Figure out what our filepath is going to be, we're going to use a
            # directory structure based on the hash of the file contents. This
            # will ensure that the contents of the file cannot change without
            # it also changing the path that the file is saved too.
            path="/".join(
                [
                    file_hashes[PATH_HASHER][:2],
                    file_hashes[PATH_HASHER][2:4],
                    file_hashes[PATH_HASHER][4:],
                    filename,
                ]
            ),
            uploaded_via=request.user_agent,
        )
        file_data = file_
        request.db.add(file_)

        file_.record_event(
            tag=EventTag.File.FileAdd,
            request=request,
            additional={
                "filename": file_.filename,
                "submitted_by": (
                    request.user.username if request.user else "OpenID created token"
                ),
                "canonical_version": release.canonical_version,
                "publisher_url": (
                    request.oidc_publisher.publisher_url(request.oidc_claims)
                    if request.oidc_publisher
                    else None
                ),
                "project_id": str(project.id),
                "uploaded_via_trusted_publisher": bool(request.oidc_publisher),
            },
        )

        # If we have attestations from above, persist them.
        if attestations:
            request.db.add(
                integrity_service.build_provenance(request, file_, attestations)
            )

            # Log successful attestation upload
            request.metrics.increment("warehouse.upload.attestations.ok")

        # TODO: We need a better answer about how to make this transactional so
        #       this won't take affect until after a commit has happened, for
        #       now we'll just ignore it and save it before the transaction is
        #       committed.
        storage = request.find_service(IFileStorage, name="archive")
        storage.store(
            file_.path,
            os.path.join(tmpdir, filename),
            meta={
                "project": file_.release.project.normalized_name,
                "version": file_.release.version,
                "package-type": file_.packagetype,
                "python-version": file_.python_version,
            },
        )

        if metadata_file_hashes:
            storage.store(
                file_.metadata_path,
                os.path.join(tmpdir, filename + ".metadata"),
                meta={
                    "project": file_.release.project.normalized_name,
                    "version": file_.release.version,
                    "package-type": file_.packagetype,
                    "python-version": file_.python_version,
                },
            )

    if detail is _ArchiveWarning.GNU_TAR and project.users:
        send_non_pax_sdist_email(
            request,
            set(project.users),
            project_name=project.name,
            filename=filename,
        )

    # For existing releases, we check if any of the existing project URLs are unverified
    # and have been verified in the current upload. In that case, we mark them as
    # verified.
    if not is_new_release and project_urls:
        for name, release_url in release._project_urls.items():
            if (
                not release_url.verified
                and name in project_urls
                and project_urls[name]["url"] == release_url.url
                and project_urls[name]["verified"]
            ):
                release_url.verified = True

        if (
            home_page_verified
            and not release.home_page_verified
            and release.home_page == home_page
        ):
            release.home_page_verified = True
        if (
            download_url_verified
            and not release.download_url_verified
            and release.download_url == download_url
        ):
            release.download_url_verified = True

    # TODO: This should be handled by some sort of database trigger or
    #       a SQLAlchemy hook or the like instead of doing it inline in
    #       this view.
    # NOTE: JournalEntries are intentionally deferred until here (after storage
    #       upload) to minimize advisory lock hold time. ensure_monotonic_journals
    #       acquires a global advisory lock whenever a JournalEntry is flushed.
    #       Keeping them near the final flush prevents the lock from being held
    #       through the S3 upload, reducing contention between concurrent uploads.
    if is_new_release:
        request.db.add(
            JournalEntry(
                name=release.project.name,
                version=release.version,
                action="new release",
                submitted_by=request.user or None,
            )
        )
    request.db.add(
        JournalEntry(
            name=release.project.name,
            version=release.version,
            action=f"add {file_.python_version} file {file_.filename}",
            submitted_by=request.user or None,
        )
    )

    request.db.flush()  # ast-grep-ignore: db-flush -- server default columns for celery

    # Push updates to BigQuery
    dist_metadata = {
        "metadata_version": meta.metadata_version,
        "name": meta.name,
        "version": str(meta.version),
        "summary": meta.summary,
        "description": (
            # Truncate the description by bytes and not characters if it is too long
            meta.description.encode()[
                :MAX_DESCRIPTION_LENGTH_TO_BIGQUERY_IN_BYTES
            ].decode("utf-8", "ignore")
            if meta.description is not None
            else None
        ),
        "author": meta.author,
        "description_content_type": meta.description_content_type,
        "author_email": meta.author_email,
        "maintainer": meta.maintainer,
        "maintainer_email": meta.maintainer_email,
        "license": meta.license,
        "license_expression": meta.license_expression,
        "license_files": meta.license_files,
        "keywords": ", ".join(meta.keywords) if meta.keywords else None,
        "classifiers": meta.classifiers,
        "platform": meta.platforms[0] if meta.platforms else None,
        "home_page": meta.home_page,
        "download_url": meta.download_url,
        "requires_python": (
            str(meta.requires_python) if meta.requires_python is not None else None
        ),
        "pyversion": form["pyversion"].data,
        "filetype": form["filetype"].data,
        "comment": form["comment"].data,
        "requires": meta.requires,
        "provides": meta.provides,
        "obsoletes": meta.obsoletes,
        "requires_dist": (
            [str(r) for r in meta.requires_dist] if meta.requires_dist else None
        ),
        "provides_dist": meta.provides_dist,
        "obsoletes_dist": meta.obsoletes_dist,
        "requires_external": meta.requires_external,
        "project_urls": (
            [f"{k}, {v}" for k, v in meta.project_urls.items()]
            if meta.project_urls is not None
            else None
        ),
        "filename": file_data.filename,
        "python_version": file_data.python_version,
        "packagetype": file_data.packagetype,
        "comment_text": file_data.comment_text,
        "size": file_data.size,
        "has_signature": False,
        "md5_digest": file_data.md5_digest,
        "sha256_digest": file_data.sha256_digest,
        "blake2_256_digest": file_data.blake2_256_digest,
        "path": file_data.path,
        "uploaded_via": file_data.uploaded_via,
        "upload_time": file_data.upload_time,
    }
    if request.registry.settings.get("warehouse.release_files_table") is not None:
        request.task(update_bigquery_release_files).delay(dist_metadata)

    # Log a successful upload
    request.metrics.increment(
        "warehouse.upload.ok", tags=[f"filetype:{form.filetype.data}"]
    )

    # Dispatch our task to sync this to cache as soon as possible
    request.task(sync_file_to_cache).delay(file_.id)

    # Return any warnings that we've accumulated as the response body.
    return HTTPOk(body="\n".join(warnings))


@view_config(
    route_name="forklift.legacy.submit", require_csrf=False, require_methods=["POST"]
)
@view_config(
    route_name="forklift.legacy.submit_pkg_info",
    require_csrf=False,
    require_methods=["POST"],
)
def submit(request):
    return _exc_with_message(
        HTTPGone,
        (
            "Project pre-registration is no longer required or supported, "
            "upload your files instead."
        ),
    )


@view_config(
    route_name="forklift.legacy.doc_upload",
    require_csrf=False,
    require_methods=["POST"],
)
def doc_upload(request):
    return _exc_with_message(
        HTTPGone,
        "Uploading documentation is no longer supported, we recommend using "
        "https://readthedocs.org/.",
    )


@view_config(
    route_name="forklift.legacy.missing_trailing_slash",
    require_csrf=False,
    require_methods=["POST"],
)
def missing_trailing_slash_redirect(request):
    """
    Redirect requests to /legacy to the correct /legacy/ route with a
    HTTP-308 Permanent Redirect
    """
    return _exc_with_message(
        HTTPPermanentRedirect,
        "An upload was attempted to /legacy but the expected upload URL is "
        "/legacy/ (with a trailing slash)",
        location=request.route_path("forklift.legacy.file_upload"),
    )
