# SPDX-License-Identifier: Apache-2.0

import io
import zipfile

from pathlib import Path

import pytest

from warehouse.utils import wheel
from warehouse.utils.wheel import InvalidWheelEntryPointsError


def _build(**kwargs):
    grouped_labels = {
        "interpreter": {},
        "abi": {},
        "platform": {},
        "other": {},
    }
    for key, value in kwargs.items():
        if key.startswith("interp_"):
            grouped_labels["interpreter"][key.removeprefix("interp_")] = value
        elif key.startswith("abi_"):
            grouped_labels["abi"][key.removeprefix("abi_")] = value
        elif key.startswith("plat_"):
            grouped_labels["platform"][key.removeprefix("plat_")] = value
        else:
            grouped_labels["other"][key.removeprefix("other_")] = value
    return grouped_labels


def _synthesize_entrypoints_wheel(ini_contents: bytes, tmp_path: Path) -> Path:
    """
    Synthesize a temporary (partial) wheel file containing the given
    entry point contents.
    """

    wheel_path = tmp_path / "test-0.0.1-py3-none-any.whl"

    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(
            "test-0.0.1.dist-info/entry_points.txt",
            ini_contents,
        )

    return wheel_path


def test_validate_record_opens_wheel(tmp_path, monkeypatch):
    wheel_path = _synthesize_entrypoints_wheel(b"", tmp_path)
    monkeypatch.setattr(wheel, "_validate_record", lambda archive: True)
    assert wheel.validate_record(str(wheel_path)) is True


def test_wheel_filename_requires_named_archive():
    with (
        zipfile.ZipFile(io.BytesIO(), "w") as archive,
        pytest.raises(ValueError, match="must be backed by a named file"),
    ):
        wheel._wheel_filename(archive)


@pytest.mark.parametrize("section_name", ["console_scripts", "gui_scripts"])
@pytest.mark.parametrize(
    ("entrypoint_name", "valid"),
    [
        # Valid names.
        ("foo", True),
        ("foo.bar", True),
        ("foo_bar", True),
        ("foo-bar", True),
        ("foo123", True),
        ("123foo", True),
        ("_foo", True),
        ("foo_", True),
        ("foo.", True),
        (".foo", True),
        ("foo..bar", True),
        ("_", True),
        ("-_-", True),
        # Invalid names.
        ("' '", False),
        ("''", False),
        ("foo bar", False),
        ("foo\tbar", False),
        ("foo\rbar", False),
        ("foo/bar", False),
        ("foo\\bar", False),
        ("foo:bar", False),
        ("'foo:bar'", False),
        ("C:\\foo", False),
        ("'C:\\foo'", False),
        ("..\\..\\foo", False),
        ("/foo", False),
        ("../../../../foo", False),
        (".", False),
        ("./", False),
        (".\\", False),
        ("..", False),
        ("..\\", False),
        ("...", False),
    ],
)
def test_validate_entrypoints_names(section_name, entrypoint_name, valid, tmp_path):
    ini_contents = f"[{section_name}]\n{entrypoint_name}=foo:main\n"
    wheel_path = _synthesize_entrypoints_wheel(ini_contents.encode(), tmp_path)

    if valid:
        # Should not raise an exception.
        wheel.validate_entrypoints(str(wheel_path))
    else:
        with pytest.raises(
            InvalidWheelEntryPointsError,
            match="Invalid entry point name",
        ):
            wheel.validate_entrypoints(str(wheel_path))


@pytest.mark.parametrize(
    ("contents", "error"),
    [
        # Not valid UTF-8.
        (b"\xff\xfe\xfd", "not decodable as UTF-8"),
        # Uses : instead of = as the delimiter.
        (b"[console_scripts]\nfoo:main\n", "is not a valid INI file"),
    ],
)
def test_validate_entrypoints_invalid_syntax(contents, error, tmp_path):
    wheel_path = _synthesize_entrypoints_wheel(contents, tmp_path)
    with pytest.raises(
        InvalidWheelEntryPointsError,
        match=error,
    ):
        wheel.validate_entrypoints(str(wheel_path))


def test_validate_entrypoints_duplicate_key(tmp_path):
    ini_contents = """
[console_scripts]
foo = foomod:main
foo = barmod:main
"""

    wheel_path = _synthesize_entrypoints_wheel(ini_contents.encode(), tmp_path)
    with pytest.raises(
        InvalidWheelEntryPointsError,
        match=r"option 'foo' in section 'console_scripts' already exists",
    ):
        wheel.validate_entrypoints(str(wheel_path))

    # Entry points are case-sensitive, so this is OK.
    ini_contents = """
[console_scripts]
foo = foomod:main
FOO = barmod:main
"""

    wheel_path = _synthesize_entrypoints_wheel(ini_contents.encode(), tmp_path)
    wheel.validate_entrypoints(str(wheel_path))


def test_validate_entrypoints_duplicate_group(tmp_path):
    ini_contents = """
[console_scripts]
foo = foomod:main

[console_scripts]
bar = barmod:main
"""

    wheel_path = _synthesize_entrypoints_wheel(ini_contents.encode(), tmp_path)
    with pytest.raises(
        InvalidWheelEntryPointsError,
        match=r"section 'console_scripts' already exists",
    ):
        wheel.validate_entrypoints(str(wheel_path))


def test_validate_entrypoints_default_group(tmp_path):
    ini_contents = """
[DEFAULT]
foo = foomod:main

[console_scripts]
bar = barmod:main
"""

    wheel_path = _synthesize_entrypoints_wheel(ini_contents.encode(), tmp_path)
    with pytest.raises(
        InvalidWheelEntryPointsError,
        match=r"not allowed to contain a 'DEFAULT' group",
    ):
        wheel.validate_entrypoints(str(wheel_path))


def test_validate_entrypoints_no_console_scripts(tmp_path):
    ini_contents = b"[not_console_scripts]\n/foo/ = bar:main\n"
    wheel_path = _synthesize_entrypoints_wheel(ini_contents, tmp_path)

    # Should not raise an exception since there are no console scripts to validate.
    assert wheel.validate_entrypoints(str(wheel_path)) is True


def test_validate_entrypoints_ok(tmp_path):
    # Example taken directly from the Entry Points specification.
    ini_contents = """
[console_scripts]
foo = foomod:main
# One which depends on extras:
foobar = foomod:main_bar [bar,baz]

# pytest plugins refer to a module, so there is no ':obj'
[pytest11]
nbval = nbval.plugin
"""

    wheel_path = _synthesize_entrypoints_wheel(ini_contents.encode(), tmp_path)
    assert wheel.validate_entrypoints(str(wheel_path)) is True


@pytest.mark.parametrize(
    ("filename", "expected_tags"),
    [
        ("cryptography-42.0.5.tar.gz", _build(other_source="Source")),
        ("Pillow-2.5.0-py3.4-win-amd64.egg", _build(other_egg="Egg")),
        ("Pillow-2.5.0-py3.4-win32.egg", _build(other_egg="Egg")),
        (
            "cryptography-42.0.5-pp310-pypy310_pp73-win_amd64.whl",
            _build(
                interp_pp310="PyPy 3.10",
                abi_pypy310_pp73="PyPy 3.10 7.3",
                plat_win_amd64="Windows x86-64",
            ),
        ),
        (
            "cryptography-42.0.5-pp310-pypy310_pp73-manylinux_2_28_x86_64.whl",
            _build(
                interp_pp310="PyPy 3.10",
                abi_pypy310_pp73="PyPy 3.10 7.3",
                plat_manylinux_2_28_x86_64="Linux glibc 2.28+ x86-64",
            ),
        ),
        (
            "cryptography-42.0.5-cp37-abi3-musllinux_1_2_x86_64.whl",
            _build(
                interp_cp37="CPython 3.7",
                abi_abi3="abi3",
                plat_musllinux_1_2_x86_64="Linux musl 1.2+ x86-64",
            ),
        ),
        (
            "cryptography-42.0.5-cp37-abi3-macosx_10_5_intel.whl",
            _build(
                interp_cp37="CPython 3.7",
                abi_abi3="abi3",
                plat_macosx_10_5_intel="macOS 10.5+ Intel (x86-64, i386)",
            ),
        ),
        (
            "cryptography-42.0.5-cp37-abi3-macosx_10_5_fat.whl",
            _build(
                interp_cp37="CPython 3.7",
                abi_abi3="abi3",
                plat_macosx_10_5_fat="macOS 10.5+ fat (i386, PPC)",
            ),
        ),
        (
            "cryptography-42.0.5-cp37-abi3-macosx_10_5_fat3.whl",
            _build(
                interp_cp37="CPython 3.7",
                abi_abi3="abi3",
                plat_macosx_10_5_fat3="macOS 10.5+ fat3 (x86-64, i386, PPC)",
            ),
        ),
        (
            "cryptography-42.0.5-cp37-abi3-macosx_10_5_fat64.whl",
            _build(
                interp_cp37="CPython 3.7",
                abi_abi3="abi3",
                plat_macosx_10_5_fat64="macOS 10.5+ fat64 (x86-64, PPC64)",
            ),
        ),
        (
            "cryptography-42.0.5-cp37-abi3-macosx_10_5_universal.whl",
            _build(
                interp_cp37="CPython 3.7",
                abi_abi3="abi3",
                plat_macosx_10_5_universal="macOS 10.5+ "
                "universal (x86-64, i386, PPC64, PPC)",
            ),
        ),
        (
            "cryptography-42.0.5-cp37-abi3-macosx_10_12_universal2.whl",
            _build(
                interp_cp37="CPython 3.7",
                abi_abi3="abi3",
                plat_macosx_10_12_universal2="macOS 10.12+ universal2 (ARM64, x86-64)",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-cp313-android_27_armeabi_v7a.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_cp313="CPython 3.13",
                plat_android_27_armeabi_v7a="Android API level 27+ ARM EABI v7a",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-cp313-android_27_arm64_v8a.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_cp313="CPython 3.13",
                plat_android_27_arm64_v8a="Android API level 27+ ARM64 v8a",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-cp313-android_27_x86.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_cp313="CPython 3.13",
                plat_android_27_x86="Android API level 27+ x86-32",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-cp313-android_27_x86_64.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_cp313="CPython 3.13",
                plat_android_27_x86_64="Android API level 27+ x86-64",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-abi3-android_16_armeabi_v7a.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_abi3="abi3",
                plat_android_16_armeabi_v7a="Android API level 16+ ARM EABI v7a",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-cp313-iOS_15_6_arm64_iphoneos.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_cp313="CPython 3.13",
                plat_ios_15_6_arm64_iphoneos="iOS 15.6+ ARM64 Device",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-cp313-iOS_15_6_arm64_iphonesimulator.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_cp313="CPython 3.13",
                plat_ios_15_6_arm64_iphonesimulator="iOS 15.6+ ARM64 Simulator",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-cp313-iOS_15_6_x86_64_iphonesimulator.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_cp313="CPython 3.13",
                plat_ios_15_6_x86_64_iphonesimulator="iOS 15.6+ x86-64 Simulator",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-abi3-iOS_13_0_arm64_iphoneos.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_abi3="abi3",
                plat_ios_13_0_arm64_iphoneos="iOS 13.0+ ARM64 Device",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-abi3-iOS_13_0_arm64_iphonesimulator.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_abi3="abi3",
                plat_ios_13_0_arm64_iphonesimulator="iOS 13.0+ ARM64 Simulator",
            ),
        ),
        (
            "cryptography-42.0.5-cp313-abi3-pyemscripten_2026_0_wasm32.whl",
            _build(
                interp_cp313="CPython 3.13",
                abi_abi3="abi3",
                plat_pyemscripten_2026_0_wasm32="PyEmscripten 2026.0+ WebAssembly",
            ),
        ),
        # PyPy seems to have a variety of filename patterns
        (
            "pgf-1.0-pp27-pypy_73-manylinux2010_x86_64.whl",
            _build(
                interp_pp27="PyPy 2.7",
                abi_pypy_73="PyPy 7.3",
                plat_manylinux2010_x86_64="Linux glibc 2.12+ x86-64",
            ),
        ),
        (
            "pgf-1.0-pp27-pypy73-manylinux2010_x86_64.whl",
            _build(
                interp_pp27="PyPy 2.7",
                abi_pypy73="PyPy 7.3",
                plat_manylinux2010_x86_64="Linux glibc 2.12+ x86-64",
            ),
        ),
        (
            "pgf-1.0-pp27-pypy_pp73-manylinux2010_x86_64.whl",
            _build(
                interp_pp27="PyPy 2.7",
                abi_pypy_pp73="PyPy 7.3",
                plat_manylinux2010_x86_64="Linux glibc 2.12+ x86-64",
            ),
        ),
        # Cannot parse 'pdfcomparator-0_2_0-py2-none-any.whl' - invalid version?
        (
            "pdfcomparator-0_2_0-py2-none-any.whl",
            # _build(interp_py2="Python 2", abi_none="none", plat_any="any")),
            _build(),
        ),
        (
            "mclbn256-0.6.0-py3-abi3-macosx_12_0_arm64.whl",
            _build(
                interp_py3="Python 3",
                abi_abi3="abi3",
                plat_macosx_12_0_arm64="macOS 12.0+ ARM64",
            ),
        ),
        (
            "pep272_encryption-0.4-py2.pp35.pp36.pp37.pp38.pp39-none-any.whl",
            _build(
                interp_py2="Python 2",
                interp_pp35="PyPy 3.5",
                interp_pp36="PyPy 3.6",
                interp_pp37="PyPy 3.7",
                interp_pp38="PyPy 3.8",
                interp_pp39="PyPy 3.9",
                abi_none="none",
                plat_any="any",
            ),
        ),
        (
            "ruff-0.3.2-py3-none-musllinux_1_2_armv7l.whl",
            _build(
                interp_py3="Python 3",
                abi_none="none",
                plat_musllinux_1_2_armv7l="Linux musl 1.2+ ARMv7l",
            ),
        ),
        (
            "numpy-1.26.4-cp312-cp312-musllinux_1_1_x86_64.whl",
            _build(
                interp_cp312="CPython 3.12",
                abi_cp312="CPython 3.12",
                plat_musllinux_1_1_x86_64="Linux musl 1.1+ x86-64",
            ),
        ),
        (
            "numpy-1.26.4-lolinterpreter-lolabi-lolplatform.whl",
            _build(
                interp_lolinterpreter="lolinterpreter",
                abi_lolabi="lolabi",
                plat_lolplatform="lolplatform",
            ),
        ),
        (
            (
                "pydantic_core-2.16.2-pp39-pypy39_pp73-"
                "manylinux_2_17_aarch64.manylinux2014_aarch64.whl"
            ),
            _build(
                interp_pp39="PyPy 3.9",
                abi_pypy39_pp73="PyPy 3.9 7.3",
                plat_manylinux_2_17_aarch64="Linux glibc 2.17+ ARM64",
                plat_manylinux2014_aarch64="Linux glibc 2.17+ ARM64",
            ),
        ),
        (
            "numpy-1.13.1-cp36-none-win_amd64.whl",
            _build(
                interp_cp36="CPython 3.6",
                abi_none="none",
                plat_win_amd64="Windows x86-64",
            ),
        ),
        (
            "cryptography-38.0.2-cp36-abi3-win32.whl",
            _build(
                interp_cp36="CPython 3.6",
                abi_abi3="abi3",
                plat_win32="Windows x86-32",
            ),
        ),
        (
            "plato_learn-0.4.7-py36.py37.py38.py39-none-any.whl",
            _build(
                interp_py36="Python 3.6",
                interp_py37="Python 3.7",
                interp_py38="Python 3.8",
                interp_py39="Python 3.9",
                abi_none="none",
                plat_any="any",
            ),
        ),
        (
            "juriscraper-1.1.11-py27-none-any.whl",
            _build(interp_py27="Python 2.7", abi_none="none", plat_any="any"),
        ),
        (
            "OZI-0.0.291-py312-none-any.whl",
            _build(interp_py312="Python 3.12", abi_none="none", plat_any="any"),
        ),
        (
            "foo-0.0.0-ip27-none-any.whl",
            _build(interp_ip27="IronPython 2.7", abi_none="none", plat_any="any"),
        ),
        (
            "foo-0.0.0-jy38-none-any.whl",
            _build(interp_jy38="Jython 3.8", abi_none="none", plat_any="any"),
        ),
        (
            "foo-0.0.0-garbage-none-any.whl",
            _build(interp_garbage="garbage", abi_none="none", plat_any="any"),
        ),
        # packaging accepts an interpreter without a version.
        (
            "foo-0.0.0-py-none-any.whl",
            _build(interp_py="Python ", abi_none="none", plat_any="any"),
        ),
        (
            "foo-0.0.0-pypy-none-any.whl",
            _build(interp_pypy="pypy", abi_none="none", plat_any="any"),
        ),
        # A "cp" tag without a version is not a CPython tag.
        (
            "thundersvm-0.0.2-py3-cpu-any.whl",
            _build(interp_py3="Python 3", abi_cpu="cpu", plat_any="any"),
        ),
        (
            "pyplasm-3.0.13-cp-none-macosx_11_0_universal2.whl",
            _build(
                interp_cp="cp",
                abi_none="none",
                plat_macosx_11_0_universal2="macOS 11.0+ universal2 (ARM64, x86-64)",
            ),
        ),
        # Underscores are valid in tags but normalize to spaces in labels.
        (
            "foo-0.0.0-_-none-any.whl",
            _build(abi_none="none", plat_any="any"),
        ),
        (
            "foo-0.0.0-_69-none-any.whl",
            _build(abi_none="none", plat_any="any"),
        ),
        (
            "foo-0.0.0-69-none-any.whl",
            # packaging rejects tag components starting with a digit.
            _build(),
        ),
        (
            (
                "aiohttp-3.13.2-cp314-cp314udmtz-"
                "manylinux_2_31_riscv64.manylinux_2_39_riscv64.whl"
            ),
            _build(
                interp_cp314="CPython 3.14",
                abi_cp314udmtz="CPython 3.14 "
                "debug free-threading pymalloc wide-unicode z",
                plat_manylinux_2_31_riscv64="Linux glibc 2.31+ RISC-V 64",
                plat_manylinux_2_39_riscv64="Linux glibc 2.39+ RISC-V 64",
            ),
        ),
        (
            (
                "aiohttp-3.13.2-cp314-cp314t-"
                "manylinux2014_s390x.manylinux_2_17_s390x.manylinux_2_28_s390x.whl"
            ),
            _build(
                interp_cp314="CPython 3.14",
                abi_cp314t="CPython 3.14 free-threading",
                plat_manylinux2014_s390x="Linux glibc 2.17+ IBM System/390x",
                plat_manylinux_2_17_s390x="Linux glibc 2.17+ IBM System/390x",
                plat_manylinux_2_28_s390x="Linux glibc 2.28+ IBM System/390x",
            ),
        ),
        (
            (
                "aiohttp-3.13.2-cp39-cp39-"
                "manylinux2014_ppc64le.manylinux_2_17_ppc64le.manylinux_2_28_ppc64le.whl"
            ),
            _build(
                interp_cp39="CPython 3.9",
                abi_cp39="CPython 3.9",
                plat_manylinux2014_ppc64le="Linux glibc 2.17+ PowerPC 64-le",
                plat_manylinux_2_17_ppc64le="Linux glibc 2.17+ PowerPC 64-le",
                plat_manylinux_2_28_ppc64le="Linux glibc 2.28+ PowerPC 64-le",
            ),
        ),
        (
            (
                "numpy-2.3.4-pp311-pypy311_pp73-"
                "manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl"
            ),
            _build(
                interp_pp311="PyPy 3.11",
                abi_pypy311_pp73="PyPy 3.11 7.3",
                plat_manylinux_2_27_aarch64="Linux glibc 2.27+ ARM64",
                plat_manylinux_2_28_aarch64="Linux glibc 2.28+ ARM64",
            ),
        ),
        (
            (
                "numpy-2.3.4-pp311-pp73_pypy311-"
                "manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl"
            ),
            _build(
                interp_pp311="PyPy 3.11",
                abi_pp73_pypy311="PyPy 3.11 7.3",
                plat_manylinux_2_27_aarch64="Linux glibc 2.27+ ARM64",
                plat_manylinux_2_28_aarch64="Linux glibc 2.28+ ARM64",
            ),
        ),
        (
            "numpy-2.3.4-pp311-ip27-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl",
            _build(
                interp_pp311="PyPy 3.11",
                abi_ip27="IronPython 2.7",
                plat_manylinux_2_27_aarch64="Linux glibc 2.27+ ARM64",
                plat_manylinux_2_28_aarch64="Linux glibc 2.28+ ARM64",
            ),
        ),
        (
            "numpy-2.3.4-pp311-jy38-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl",
            _build(
                interp_pp311="PyPy 3.11",
                abi_jy38="Jython 3.8",
                plat_manylinux_2_27_aarch64="Linux glibc 2.27+ ARM64",
                plat_manylinux_2_28_aarch64="Linux glibc 2.28+ ARM64",
            ),
        ),
    ],
)
def test_wheel_to_groups_labels(filename, expected_tags):
    assert wheel.filename_to_grouped_labels(filename) == expected_tags

    excluded_pretty_tags = ["any", "none"]
    expected_pretty_tags = sorted(
        {
            i
            for k, v in expected_tags.items()
            for i in v.values()
            if i and i not in excluded_pretty_tags
        }
    )
    assert wheel.filename_to_pretty_tags(filename) == expected_pretty_tags


def test_filter_options_match_every_tag_sharing_a_label():
    filenames = [
        "foo-1.0-cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
        "foo-1.0-cp313-cp313-manylinux_2_17_x86_64.whl",
        "foo-1.0-cp312-cp312-manylinux2014_x86_64.whl",
        "foo-1.0-cp313-cp313-manylinux_2_28_x86_64.whl",
    ]
    tags_by_label = wheel.group_tags_by_label(
        wheel.filenames_to_grouped_labels(filenames)
    )

    assert wheel.filter_options(tags_by_label)["platform"] == [
        ("manylinux2014_x86_64", "Linux glibc 2.17+ x86-64"),
        ("manylinux_2_28_x86_64", "Linux glibc 2.28+ x86-64"),
    ]

    both_aliases = ["manylinux2014_x86_64", "manylinux_2_17_x86_64"]
    assert [
        wheel.expand_filter_tags(
            wheel.filename_to_grouped_labels(filename), tags_by_label
        )["platform"]
        for filename in filenames
    ] == [both_aliases, both_aliases, both_aliases, ["manylinux_2_28_x86_64"]]
