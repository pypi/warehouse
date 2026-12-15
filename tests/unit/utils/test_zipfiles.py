# SPDX-License-Identifier: Apache-2.0

import io
import os
import pathlib
import struct
import tempfile
import zipfile
import zlib

import pytest

from warehouse.forklift.legacy import _is_valid_dist_file
from warehouse.utils import zipfiles

ZIPDATA_DIR = pathlib.Path(__file__).absolute().parent / "zipdata"


def zippath(filename: str):
    return str(ZIPDATA_DIR / filename)


@pytest.mark.parametrize(
    ("filename", "error"),
    [
        ("reject/8bitcomment.zip", "Filename not in central directory"),
        ("reject/cd_extra_entry.zip", "Duplicate filename in central directory"),
        ("reject/cd_missing_entry.zip", "Filename not in central directory"),
        ("reject/data_descriptor.zip", "ZIP contains a data descriptor"),
        ("reject/data_descriptor_bad_crc.zip", "ZIP contains a data descriptor"),
        ("reject/data_descriptor_bad_crc_0.zip", "ZIP contains a data descriptor"),
        ("reject/data_descriptor_bad_csize.zip", "ZIP contains a data descriptor"),
        ("reject/data_descriptor_bad_usize.zip", "ZIP contains a data descriptor"),
        (
            "reject/data_descriptor_bad_usize_no_sig.zip",
            "ZIP contains a data descriptor",
        ),
        ("reject/data_descriptor_zip64.zip", "ZIP contains a data descriptor"),
        ("reject/data_descriptor_zip64_csize.zip", "ZIP contains a data descriptor"),
        ("reject/data_descriptor_zip64_usize.zip", "ZIP contains a data descriptor"),
        ("reject/dupe_eocd.zip", "Truncated central directory"),
        (
            "reject/eocd64_locator_mismatch.zip",
            "Corrupt zip64 end of central directory locator",
        ),
        (
            "reject/eocd64_non_locator.zip",
            "Corrupt zip64 end of central directory record",
        ),
        (
            "reject/eocd64_without_eocd.zip",
            "Corrupt zip64 end of central directory record",
        ),
        ("reject/eocd64_without_locator.zip", "Malformed zip file"),
        ("reject/missing_local_file.zip", "Missing filename in local headers"),
        ("reject/extra3byte.zip", "Malformed zip file"),
        ("reject/non_ascii_original_name.zip", "Filename not unicode"),
        ("reject/not.zip", "File is not a zip file"),
        ("reject/prefix.zip", "Unknown record signature"),
        ("reject/second_unicode_extra.zip", "Invalid duplicate extra in local file"),
        ("reject/shortextra.zip", "Corrupt extra field 7075 (size=9)"),
        ("reject/suffix_not_comment.zip", "Trailing data"),
        ("reject/unicode_extra_chain.zip", "Invalid duplicate extra in local file"),
        ("reject/wheel-1.0-py3-none-any.whl", "Duplicate filename in local headers"),
        ("reject/zip64_eocd_confusion.zip", "ZIP64 extensible data not allowed"),
        ("reject/zip64_eocd_extensible_data.zip", "ZIP64 extensible data not allowed"),
        ("reject/zip64_extra_csize.zip", "Malformed zip file"),
        ("reject/zip64_extra_too_long.zip", "Mis-matched data size"),
        (
            "reject/zip64_extra_too_short.zip",
            "Corrupt zip64 extra field. Compress size not found.",
        ),
        ("reject/zip64_extra_usize.zip", "Malformed zip file"),
        ("reject/zipinzip.zip", "Filename not in central directory"),
    ],
)
def test_bad_zips(filename, error):
    result = zipfiles.validate_zipfile(zippath(filename))
    assert result[0] is False, error
    assert result[1] == error


def test_wheel_upload_rejects_duplicate_local_headers(metrics):
    filename = zippath("reject/wheel-1.0-py3-none-any.whl")
    assert _is_valid_dist_file(filename, "bdist_wheel", metrics) == (
        False,
        (
            "ZIP archive not accepted: Duplicate filename in local headers. "
            "See https://docs.pypi.org/archives for more information"
        ),
    )


@pytest.mark.parametrize("filename", list(os.listdir(ZIPDATA_DIR / "accept")))
def test_good_zips(filename):
    result = zipfiles.validate_zipfile(zippath(f"accept/{filename}"))
    assert result[0] is True, f"Expected no error, got {result[1]!r}"
    assert result[1] is None


@pytest.mark.parametrize(
    ("layout", "error"),
    [
        ("zip64", "Mismatched ZIP64 locator"),
        ("locator_only", "Mismatched ZIP64 locator"),
        ("locator_in_extra", "Mismatched central directory offset"),
    ],
)
def test_zip64_locator_points_into_member(monkeypatch, layout, error):
    # Force ZIP64 and reserve space in the member for a second central
    # directory (46 bytes plus the filename) and its ZIP64 end record.
    monkeypatch.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 0)
    fp = io.BytesIO()
    with zipfile.ZipFile(fp, "w") as archive:
        archive.writestr("a", bytes(47 + 56))

    data = bytearray(fp.getvalue())
    cd = data.index(zipfiles.RECORD_SIG_CENTRAL_DIRECTORY)
    eocd64 = data.index(zipfiles.RECORD_SIG_EOCD64)
    locator = data.index(zipfiles.RECORD_SIG_EOCD64_LOCATOR)
    inner_cd = 31  # Local file header plus the filename.
    inner_eocd64 = inner_cd + (eocd64 - cd)
    data[inner_cd:cd] = data[cd:locator]
    if layout != "zip64":
        del data[eocd64:locator]
        locator = eocd64
    if layout == "locator_in_extra":
        # Count the locator as part of the central directory's extra field.
        struct.pack_into("<H", data, cd + 30, 20)
        eocd = data.index(zipfiles.RECORD_SIG_EOCD)
        struct.pack_into("<I", data, eocd + 12, eocd - cd)

    # Update the inner end record's size and directory offset so zipfile
    # treats the bytes up to the locator as ZIP64 extensible data.
    struct.pack_into("<Q", data, inner_eocd64 + 4, locator - inner_eocd64 - 12)
    struct.pack_into("<Q", data, inner_eocd64 + 48, inner_cd)
    struct.pack_into("<Q", data, locator + 8, inner_eocd64)

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.start_dir == inner_cd
        assert zipfiles.validate_zipfile(archive) == (False, error)


def test_zip64_locator_must_immediately_precede_eocd():
    eocd64 = zipfiles.RECORD_SIG_EOCD64 + struct.pack("<Q44x", 44)
    locator = zipfiles.RECORD_SIG_EOCD64_LOCATOR + struct.pack("<IQI", 0, 0, 1)
    eocd = zipfiles.RECORD_SIG_EOCD + bytes(18)
    with zipfile.ZipFile(io.BytesIO(eocd64 + locator + b"junk" + eocd)) as archive:
        assert zipfiles.validate_zipfile(archive) == (False, "Malformed zip file")


def test_duplicate_unicode_filenames():
    fp = io.BytesIO()
    with zipfile.ZipFile(fp, "w") as archive:
        archive.writestr("a", b"first")
        entry = zipfile.ZipInfo("b")
        # The Unicode Path extra field makes zipfile expose "b" as "a".
        entry.extra = struct.pack("<HHBI", 0x7075, 6, 1, zlib.crc32(b"b")) + b"a"
        archive.writestr(entry, b"second")

    with zipfile.ZipFile(fp) as archive:
        assert archive.namelist() == ["a", "a"]
        assert zipfiles.validate_zipfile(archive) == (
            False,
            "Duplicate filename in central directory",
        )


def test_archive_comment_with_nested_eocd(tmp_path, metrics):
    wheel = tmp_path / "test-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("test-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0")
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.comment = wheel.read_bytes()

    with zipfile.ZipFile(wheel) as archive:
        # zipfile reads the EOCD of the copy inside the comment.
        assert archive.comment == b""
        assert zipfiles.validate_zipfile(archive) == (
            False,
            "EOCD signature in archive comment",
        )

    assert _is_valid_dist_file(str(wheel), "bdist_wheel", metrics) == (
        False,
        (
            "ZIP archive not accepted: EOCD signature in archive comment. "
            "See https://docs.pypi.org/archives for more information"
        ),
    )
    metrics.increment.assert_not_called()


@pytest.mark.parametrize(
    ("local_method", "cd_method"),
    [
        (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED),
        (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED),
    ],
)
def test_mismatched_compression_method(local_method, cd_method):
    fp = io.BytesIO()
    with zipfile.ZipFile(fp, "w", compression=cd_method) as archive:
        archive.writestr("a", b"hello")

    # The compression method is eight bytes into the local file header.
    fp.seek(8)
    fp.write(struct.pack("<H", local_method))
    with zipfile.ZipFile(fp) as archive:
        assert zipfiles.validate_zipfile(archive) == (
            False,
            "Mis-matched compression method",
        )


def _cd_entries(compress_size=0, file_size=0):
    entry = zipfile.ZipInfo("a")
    entry.compress_size = compress_size
    entry.file_size = file_size
    return {entry.orig_filename: entry}


def test_local_file_header():
    # Positive case!
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0, 0, 1, 0)
    fp = io.BytesIO(header + b"a")
    filename = zipfiles._handle_local_file_header(fp, _cd_entries())
    assert filename == b"a"


def test_local_file_header_long_filename():
    # Filename too long
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0, 0, 100, 0)
    fp = io.BytesIO(header + b"a")
    with pytest.raises(zipfiles.InvalidZipFileError):
        zipfiles._handle_local_file_header(fp, _cd_entries())


def test_local_file_header_compressed_length_mismatch_with_cd():
    # Mis-matched compressed data length
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0, 0, 1, 0)
    fp = io.BytesIO(header + b"a")
    with pytest.raises(zipfiles.InvalidZipFileError):
        zipfiles._handle_local_file_header(fp, _cd_entries(1, 0))


def test_local_file_header_short_extra():
    # Short extra
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0, 0, 1, 3)
    fp = io.BytesIO(header + b"aeee")
    with pytest.raises(zipfiles.InvalidZipFileError):
        zipfiles._handle_local_file_header(fp, _cd_entries())


def test_local_file_header_invalid_extra_length():
    # Bad extra length
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0, 0xFFFFFFFF, 1, 4)
    extra = struct.pack("<HH", 0x0001, 100)
    fp = io.BytesIO(header + b"a" + extra)
    with pytest.raises(zipfiles.InvalidZipFileError):
        zipfiles._handle_local_file_header(fp, _cd_entries())


def test_local_file_header_invalid_zip64_extra_data_length():
    # Bad extra data length
    extra = struct.pack("<HH", 0x0001, 1) + b"xxxxxxxx"
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0, 0xFFFFFFFF, 1, len(extra))
    fp = io.BytesIO(header + b"a" + extra)
    with pytest.raises(zipfiles.InvalidZipFileError):
        zipfiles._handle_local_file_header(fp, _cd_entries())


def test_local_file_header_zip64_extra_no_compressed_size():
    # ZIP64, but compressed size missing from extra
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0, 0xFFFFFFFF, 1, 4)
    extra = struct.pack("<HH", 0x0001, 0)
    fp = io.BytesIO(header + b"a" + extra)
    with pytest.raises(zipfiles.InvalidZipFileError):
        zipfiles._handle_local_file_header(fp, _cd_entries())


def test_local_file_header_zip64_extra_empty_file_size_sentinel():
    # ZIP64 extra with no data, but file_size is the 0xFFFFFFFF sentinel
    header = struct.pack("<xxHHxxxxxxxxLLHH", 0, 0, 0, 0xFFFFFFFF, 1, 4)
    extra = struct.pack("<HH", 0x0001, 0)
    fp = io.BytesIO(header + b"a" + extra)
    with pytest.raises(zipfiles.InvalidZipFileError) as e:
        zipfiles._handle_local_file_header(fp, _cd_entries())
    assert str(e.value) == "Malformed zip file"


def test_local_file_header_zip64_store_file_size_not_sentinel():
    # ZIP64 STORE with file_size below 0xFFFFFFFF — file_size stays as-is
    extra = struct.pack("<HHQ", 0x0001, 8, 1)
    header = struct.pack("<xxHHxxxxxxxxLLHH", 0, 0, 0xFFFFFFFF, 42, 1, len(extra))
    fp = io.BytesIO(header + b"a" + extra + b"a")
    filename = zipfiles._handle_local_file_header(fp, _cd_entries(1, 42))
    assert filename == b"a"


def test_local_file_header_zip64_extra_no_compressed_size_ok_using_store():
    # ZIP64 but without compressed size, but using 'STORE' compression
    # method. This means we can use 'uncompressed size' in extra.
    extra = struct.pack("<HHQ", 0x0001, 8, 1)
    header = struct.pack(
        "<xxHHxxxxxxxxLLHH", 0, 0, 0xFFFFFFFF, 0xFFFFFFFF, 1, len(extra)
    )
    fp = io.BytesIO(header + b"a" + extra + b"a")
    filename = zipfiles._handle_local_file_header(fp, _cd_entries(1, 1))
    assert filename == b"a"


def test_local_file_header_zip64_extra_no_compressed_size_nok_using_deflate():
    # ZIP64 but without compressed size, but using 'DEFLATE' compression
    # so we can't use uncompressed size: error!
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0x0009, 0xFFFFFFFF, 1, 12)
    extra = struct.pack("<HHQ", 0x0001, 0, 1)
    fp = io.BytesIO(header + b"a" + extra + b"a")
    with pytest.raises(zipfiles.InvalidZipFileError):
        zipfiles._handle_local_file_header(fp, _cd_entries())


def test_local_file_invalid_filename():
    header = struct.pack("<xxHHxxxxxxxxLxxxxHxx", 0, 0, 0xFFFFFFFF, 1)
    fp = io.BytesIO(header + b"\x7f")
    with pytest.raises(zipfiles.InvalidZipFileError) as e:
        zipfiles._handle_local_file_header(fp, _cd_entries())
    assert str(e.value) == "Invalid character in filename"


def test_local_file_invalid_filename_in_unicode_extra():
    extra = struct.pack("<HHxxxxxxxx", 0x7075, 8)
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0, 0, 1, len(extra))
    fp = io.BytesIO(header + b"a" + extra)
    with pytest.raises(zipfiles.InvalidZipFileError) as e:
        zipfiles._handle_local_file_header(fp, _cd_entries())
    assert str(e.value) == "Invalid character in filename"


def test_local_file_invalid_filename_utf8():
    extra = struct.pack("<HHxxxxx", 0x7075, 6) + b"\xf7"
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0, 0, 1, len(extra))
    fp = io.BytesIO(header + b"a" + extra)
    with pytest.raises(zipfiles.InvalidZipFileError) as e:
        zipfiles._handle_local_file_header(fp, _cd_entries())
    assert str(e.value) == "Filename not valid UTF-8"


def test_local_file_multiple_extras():
    extras = struct.pack("<HH", 0x7075, 1) + b"a" + struct.pack("<HHxxxx", 0x0002, 4)
    header = struct.pack("<xxHHxxxxxxxxLxxxxHH", 0, 0, 0, 1, len(extras))
    fp = io.BytesIO(header + b"a" + extras)
    filename = zipfiles._handle_local_file_header(fp, _cd_entries())
    assert filename == b"a"


def test_cd_with_comment_rejected():
    data = struct.pack("<xxxxxxxxxxxxxxxxLxxxxHHHxxxxxxxxL", 0, 1, 0, 1, 0)
    fp = io.BytesIO(data)
    with pytest.raises(zipfiles.InvalidZipFileError) as e:
        zipfiles._handle_central_directory_header(fp)
    assert str(e.value) == "Comment in central directory"


def test_cd_with_invalid_filename():
    data = struct.pack("<xxxxxxxxxxxxxxxxLxxxxHHHxxxxxxxxL", 0, 1, 0, 0, 0) + b"\x00"
    fp = io.BytesIO(data)
    with pytest.raises(zipfiles.InvalidZipFileError) as e:
        zipfiles._handle_central_directory_header(fp)
    assert str(e.value) == "Invalid character in filename"


def test_eocd_mismatched_records_on_disk():
    data = struct.pack("<xxxxHHLLH", 100, 1, 0, 0, 0)
    fp = io.BytesIO(data)
    with pytest.raises(zipfiles.InvalidZipFileError) as e:
        zipfiles._handle_eocd(fp)
    assert str(e.value) == "Malformed zip file"


def test_eocd64_mismatched_records_on_disk():
    data = struct.pack("<QxxxxxxxxxxxxQQQQ", 0, 100, 1, 0, 0)
    fp = io.BytesIO(data)
    with pytest.raises(zipfiles.InvalidZipFileError) as e:
        zipfiles._handle_eocd64(fp)
    assert str(e.value) == "Malformed zip file"


def test_cd_and_eocd_match():
    data_lf = (
        zipfiles.RECORD_SIG_LOCAL_FILE
        + struct.pack("<xxHHHxxxxxxLxxxxHH", 0, 0, 20, 0, 1, 0)
        + b"a"
    )
    data_cd = (
        zipfiles.RECORD_SIG_CENTRAL_DIRECTORY
        + struct.pack("<HHxxxxxxxxxxxxLxxxxHHHxxxxxxxxL", 20, 20, 0, 1, 0, 0, 0)
        + b"a"
    )
    cd_records = 1
    cd_offset = len(data_lf)
    cd_size = len(data_cd)
    data_eocd = zipfiles.RECORD_SIG_EOCD + struct.pack(
        "<xxxxHHLLH", cd_records, cd_records, cd_size, cd_offset, 0
    )
    data = data_lf + data_cd + data_eocd
    with tempfile.NamedTemporaryFile(mode="wb") as tmp:
        tmp.write(data)
        tmp.flush()
        assert zipfiles.validate_zipfile(tmp.name) == (True, None)


@pytest.mark.parametrize(
    ("cd_records", "error"),
    [
        (0, "Mismatched central directory records"),
        (2, "Mismatched central directory records"),
    ],
)
def test_cd_and_eocd_mismatch_records(cd_records, error):
    data_lf = (
        zipfiles.RECORD_SIG_LOCAL_FILE
        + struct.pack("<xxHHHxxxxxxLxxxxHH", 0, 0, 20, 0, 1, 0)
        + b"a"
    )
    data_cd = (
        zipfiles.RECORD_SIG_CENTRAL_DIRECTORY
        + struct.pack("<HHxxxxxxxxxxxxLxxxxHHHxxxxxxxxL", 20, 20, 0, 1, 0, 0, 0)
        + b"a"
    )
    cd_offset = len(data_lf)
    cd_size = len(data_cd)
    data_eocd = zipfiles.RECORD_SIG_EOCD + struct.pack(
        "<xxxxHHLLH", cd_records, cd_records, cd_size, cd_offset, 0
    )
    data = data_lf + data_cd + data_eocd
    with tempfile.NamedTemporaryFile(mode="wb") as tmp:
        tmp.write(data)
        tmp.flush()
        assert (False, error) == zipfiles.validate_zipfile(tmp.name)


def test_local_file_header_file_size_mismatch_with_cd():
    """Reject zips where local file_size differs from central directory file_size."""
    # Local header: compressed_size=0, file_size=10
    header = struct.pack("<xxHHxxxxxxxxLLHH", 0, 0, 0, 10, 1, 0)
    fp = io.BytesIO(header + b"a")
    # CD says compress_size=0, file_size=6000000 (spoofed)
    with pytest.raises(zipfiles.InvalidZipFileError) as e:
        zipfiles._handle_local_file_header(fp, _cd_entries(0, 6_000_000))
    assert str(e.value) == "Mis-matched file size"


def test_local_file_header_file_size_matches_cd():
    """Accept zips where local file_size matches central directory file_size."""
    header = struct.pack("<xxHHxxxxxxxxLLHH", 0, 0, 0, 42, 1, 0)
    fp = io.BytesIO(header + b"a")
    filename = zipfiles._handle_local_file_header(fp, _cd_entries(0, 42))
    assert filename == b"a"


def test_validate_zipfile_rejects_spoofed_file_size(tmp_path):
    """validate_zipfile should reject a zip with spoofed CD file_size."""
    whl_path = str(tmp_path / "test-1.0-py3-none-any.whl")
    with zipfile.ZipFile(whl_path, "w") as zfp:
        zfp.writestr("pkg/__init__.py", "x = 1")

    # Read the zip, find the CD entry via zipfile's _EndRecData, and patch
    # the file_size field (offset 24 from the CD entry signature).
    with open(whl_path, "rb") as fp:
        data = bytearray(fp.read())
    with zipfile.ZipFile(whl_path) as zfp:
        cd_offset = zfp.infolist()[0].header_offset
    # The CD starts after all local file entries. Find CD signature
    # starting from the EOCD's recorded offset. For a single-file zip
    # this is right after the local file data.
    cd_start = data.index(zipfiles.RECORD_SIG_CENTRAL_DIRECTORY, cd_offset)
    # Spoof uncompressed size (offset 24 from CD signature) to 6 MiB
    struct.pack_into("<L", data, cd_start + 24, 6 * 1024 * 1024)

    spoofed_path = str(tmp_path / "spoofed-1.0-py3-none-any.whl")
    with open(spoofed_path, "wb") as f:
        f.write(data)

    ok, error = zipfiles.validate_zipfile(spoofed_path)
    assert ok is False
    assert error == "Mis-matched file size"


@pytest.mark.parametrize(
    ("cd_offset_diff", "error"),
    [
        (-1, "Mismatched central directory offset"),
        (1, "Mismatched central directory offset"),
    ],
)
def test_cd_and_eocd_mismatch_offset(cd_offset_diff, error):
    data_lf = (
        zipfiles.RECORD_SIG_LOCAL_FILE
        + struct.pack("<xxHHHxxxxxxLxxxxHH", 0, 0, 20, 0, 1, 0)
        + b"a"
    )
    data_cd = (
        zipfiles.RECORD_SIG_CENTRAL_DIRECTORY
        + struct.pack("<HHxxxxxxxxxxxxLxxxxHHHxxxxxxxxL", 20, 20, 0, 1, 0, 0, 0)
        + b"a"
    )
    cd_records = 1
    cd_offset = len(data_lf) + cd_offset_diff
    cd_size = len(data_cd)
    data_eocd = zipfiles.RECORD_SIG_EOCD + struct.pack(
        "<xxxxHHLLH", cd_records, cd_records, cd_size, cd_offset, 0
    )
    data = data_lf + data_cd + data_eocd
    with tempfile.NamedTemporaryFile(mode="wb") as tmp:
        tmp.write(data)
        tmp.flush()
        assert (False, error) == zipfiles.validate_zipfile(tmp.name)


@pytest.mark.parametrize(
    ("cd_size_diff", "error"),
    [
        (-1, "Bad magic number for central directory"),
        (1, "Bad magic number for central directory"),
    ],
)
def test_cd_and_eocd_mismatch_size(cd_size_diff, error):
    data_lf = (
        zipfiles.RECORD_SIG_LOCAL_FILE
        + struct.pack("<xxHHHxxxxxxLxxxxHH", 0, 0, 20, 0, 1, 0)
        + b"a"
    )
    data_cd = (
        zipfiles.RECORD_SIG_CENTRAL_DIRECTORY
        + struct.pack("<HHxxxxxxxxxxxxLxxxxHHHxxxxxxxxL", 20, 20, 0, 1, 0, 0, 0)
        + b"a"
    )
    cd_records = 1
    cd_offset = len(data_lf)
    cd_size = len(data_cd) + cd_size_diff
    data_eocd = zipfiles.RECORD_SIG_EOCD + struct.pack(
        "<xxxxHHLLH", cd_records, cd_records, cd_size, cd_offset, 0
    )
    data = data_lf + data_cd + data_eocd
    with tempfile.NamedTemporaryFile(mode="wb") as tmp:
        tmp.write(data)
        tmp.flush()
        assert (False, error) == zipfiles.validate_zipfile(tmp.name)
