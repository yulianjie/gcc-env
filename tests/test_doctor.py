"""Tests for `ge doctor` (gcc_env.runtime): version extraction and platform checks.

No test here spawns a real process: `run_capture`, `which`, `inspect_binary` and
`system_libstdcxx` are replaced with fakes, so the readelf/otool code paths are
exercised through canned outputs.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from gcc_env import runtime
from gcc_env.config import Config, Defaults
from gcc_env.envs import Environment
from gcc_env.errors import CommandError, EnvError
from gcc_env.platforms import Platform
from gcc_env.runtime import BinaryInfo, inspect_binary, library_versions

from .conftest import make_environment

ELF_HEADER = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8
MACHO_MAGIC = b"\xfe\xed\xfa\xce" + b"\x00" * 8

# Modern binutils wording, with blank lines between the sections. The definition
# block (exports) and the symbol table deliberately mention versions the binary
# does *not* require.
VERINFO = """\
Version definition section '.gnu.version_d' contains 3 entries:
 Addr: 0x00000000000001b9c  Offset: 0x001b9c  Link: 6 (.dynstr)
 000000: Rev: 1  Flags: BASE  Index: 1  Cnt: 1  Name: libstdc++.so.6
 00005c: Rev: 1  Flags: none  Index: 2  Cnt: 1  Name: GLIBCXX_3.4.32
 0000b8: Rev: 1  Flags: none  Index: 3  Cnt: 1  Name: GLIBC_2.34

Version needs section '.gnu.version_r' contains 2 entries:
 Addr: 0x0000000000001f34  Offset: 0x001f34  Link: 6 (.dynstr)
 000000: Version: 1  File: libc.so.6  Cnt: 1
 000010:   Name: GLIBC_2.17  Flags: none  Version: 4
 000028: Version: 1  File: libstdc++.so.6  Cnt: 1
 000038:   Name: GLIBCXX_3.4.30  Flags: none  Version: 5

Version symbols section '.gnu.version' contains 4 entries:
 Addr: 0x0000000000000d2e2  Offset: 0x00d2e2  Link: 6 (.dynstr)
 000000:   0 (*local*)     1 (*global*)     4 (GLIBC_2.17)   5 (GLIBCXX_3.4.30)
 000008:   5 (GLIBCXX_3.4.30)
"""

# Older binutils wording ("Version references") with no blank lines between the
# blocks: the needs block must still stop at the next section heading.
VERINFO_OLD = """\
Version references section '.gnu.version_r' contains 1 entry:
  Offset: 0x0001f34  Link: 6 (.dynstr)
 000000: Version: 1  File: libstdc++.so.6  Cnt: 1
 000010:   Name: GLIBCXX_3.4.30  Flags: none  Version: 3
Version symbols section '.gnu.version' contains 3 entries:
  Offset: 0x0000d2e2  Link: 6 (.dynstr)
 000000:   0 (*local*)     2 (GLIBCXX_3.4.32)   3 (GLIBCXX_3.4.30)
"""

DYNAMIC_LIBSTDCXX = """\
Dynamic section at offset 0x2d8 contains 12 entries:
  0x0000000000000001 (NEEDED)             Shared library: [libstdc++.so.6]
  0x0000000000000001 (NEEDED)             Shared library: [libc.so.6]
"""

OTOOL_L = """\
/tmp/probe:
\t/usr/lib/libc++.1.dylib (compatibility version 1.0.0, current version 1500.100.0)
\t/opt/homebrew/opt/gcc/lib/libgcc_s.1.dylib (compatibility version 1.0.0, current version 1.0.0)
\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1345.100.2)
"""

OTOOL_LC = """\
/tmp/probe:
    cmd LC_RPATH
cmdsize 48
   path /opt/homebrew/opt/gcc/lib (offset 12)
Load command 5
          cmd LC_VERSION_MIN_MACOSX
"""


class _FakeCapture:
    """Stand-in for gcc_env.runtime.run_capture that never spawns a process."""

    def __init__(self, outputs: dict[str, str] | None = None, error: Exception | None = None):
        self.outputs = outputs or {}
        self.error = error
        self.commands: list[list[str]] = []

    def __call__(
        self, command: Sequence[object], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        args = [str(item) for item in command]
        self.commands.append(args)
        if self.error is not None:
            raise self.error
        for flag, text in self.outputs.items():
            if flag in args:
                return subprocess.CompletedProcess(args, 0, stdout=text, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


@pytest.fixture
def linux_config(tmp_path: Path) -> Config:
    platform = Platform("linux", "x86_64", "linux-64", "x86_64-unknown-linux-gnu", "")
    return Config(
        root=tmp_path / "ge",
        platform=platform,
        defaults=Defaults(gcc="14", sysroot="2.17", python="3.12", runtime="static", tools=()),
    )


@pytest.fixture
def macos_config(tmp_path: Path) -> Config:
    platform = Platform("darwin", "aarch64", "osx-arm64", "aarch64-apple-darwin", "")
    return Config(
        root=tmp_path / "ge",
        platform=platform,
        defaults=Defaults(gcc="15", sysroot=None, python="3.12", runtime="static", tools=()),
    )


def _elf(tmp_path: Path, payload: bytes = b"") -> Path:
    path = tmp_path / "app"
    path.write_bytes(ELF_HEADER + payload)
    return path


def _with_tool(env: Environment, name: str) -> Environment:
    # Any existing file works: the tool is never executed because run_capture
    # is faked.
    env.meta["gcc"]["tools"][name] = str(env.cc)
    return env


def _no_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "which", lambda _name: None)


# ---------------------------------------------------------------------------
# 1. GLIBC / GLIBCXX / CXXABI extraction: requirements vs. incidental strings
# ---------------------------------------------------------------------------


def test_binary_info_version_source_defaults_and_dict() -> None:
    info = BinaryInfo(path=Path("x"), format="elf", dynamic=True)
    assert info.version_source == "none"
    assert not info.versions_are_heuristic
    assert info.as_dict()["version_source"] == "none"
    heuristic = BinaryInfo(path=Path("x"), format="elf", dynamic=True, version_source="raw-scan")
    assert heuristic.versions_are_heuristic
    assert heuristic.as_dict()["version_source"] == "raw-scan"


def test_readelf_versions_come_only_from_the_needs_section(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _with_tool(make_environment(config), "readelf")
    fake = _FakeCapture({"-dW": DYNAMIC_LIBSTDCXX, "--version-info": VERINFO})
    monkeypatch.setattr(runtime, "run_capture", fake)
    path = _elf(tmp_path, b"\x00GLIBC_2.99\x00GLIBCXX_3.4.99\x00")  # must be ignored

    info = inspect_binary(path, env)

    assert info.glibc == ["GLIBC_2.17"]
    assert info.glibcxx == ["GLIBCXX_3.4.30"]
    assert info.cxxabi == []
    assert info.max_glibc == "GLIBC_2.17"
    assert info.version_source == "readelf"
    assert any("--version-info" in command for command in fake.commands)


def test_readelf_needs_block_ends_at_the_next_heading_without_blank_line(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _with_tool(make_environment(config), "readelf")
    monkeypatch.setattr(runtime, "run_capture", _FakeCapture({"--version-info": VERINFO_OLD}))
    info = inspect_binary(_elf(tmp_path), env)
    assert info.glibcxx == ["GLIBCXX_3.4.30"]
    assert info.glibc == []
    assert info.version_source == "readelf"


def test_readelf_needs_section_is_authoritative_even_when_empty(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A needs section that only mentions GCC_3.0 is exact: no GLIBC requirement,
    # and the raw GLIBC string elsewhere in the file must not be picked up.
    text = (
        "Version needs section '.gnu.version_r' contains 1 entry:\n"
        " 000000: Version: 1  File: libgcc_s.so.1  Cnt: 1\n"
        " 000010:   Name: GCC_3.0  Flags: none  Version: 3\n"
    )
    env = _with_tool(make_environment(config), "readelf")
    monkeypatch.setattr(runtime, "run_capture", _FakeCapture({"--version-info": text}))
    info = inspect_binary(_elf(tmp_path, b"\x00GLIBC_2.99\x00"), env)
    assert info.glibc == []
    assert info.version_source == "readelf"
    assert not info.versions_are_heuristic


@pytest.mark.parametrize(
    "fake",
    [
        _FakeCapture(error=CommandError(["readelf"], 127, "not found")),
        _FakeCapture(),  # readelf ran but printed nothing (no .gnu.version_r)
    ],
    ids=["readelf-error", "readelf-empty"],
)
def test_raw_scan_fallback_marks_versions_heuristic(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: _FakeCapture
) -> None:
    env = _with_tool(make_environment(config), "readelf")
    monkeypatch.setattr(runtime, "run_capture", fake)
    path = _elf(tmp_path, b"\x00" + b"GLIBC_2.99" + b"\x00GLIBCXX_3.4.33\x00")
    info = inspect_binary(path, env)
    assert info.glibc == ["GLIBC_2.99"]
    assert info.glibcxx == ["GLIBCXX_3.4.33"]
    assert info.version_source == "raw-scan"
    assert info.versions_are_heuristic


def test_raw_scan_ignores_embedded_and_truncated_names(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_tools(monkeypatch)
    payload = b"XGLIBC_2.99\x00GLIBCXX_3.4.32.5\x00GLIBC_2.17.\x00GLIBC_2.2.5\x00"
    info = inspect_binary(_elf(tmp_path, payload), make_environment(config))
    # "XGLIBC_2.99" is not a version name, "GLIBCXX_3.4.32.5" is not a real
    # GLIBCXX version (and must not be truncated to 3.4.32), prose dots are fine.
    assert info.glibc == ["GLIBC_2.17", "GLIBC_2.2.5"]
    assert info.glibcxx == []
    assert info.version_source == "raw-scan"


def test_version_source_is_none_when_nothing_is_found(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_tools(monkeypatch)
    info = inspect_binary(_elf(tmp_path, b"just some code"), make_environment(config))
    assert info.glibc == [] and info.glibcxx == [] and info.cxxabi == []
    assert info.version_source == "none"
    assert not info.versions_are_heuristic


def test_raw_scan_streams_the_file_in_chunks(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_tools(monkeypatch)
    monkeypatch.setattr(runtime, "_SCAN_CHUNK", 6)
    monkeypatch.setattr(runtime, "_SCAN_OVERLAP", 24)
    # Names straddle the 6-byte chunk boundaries deliberately.
    payload = (
        b"\x00" * 25 + b"GLIBC_2.99\x00" + b"\x00" * 3 + b"GLIBCXX_3.4.320\x00CXXABI_1.3.15\x00"
    )
    info = inspect_binary(_elf(tmp_path, payload), make_environment(config))
    assert info.glibc == ["GLIBC_2.99"]
    assert info.glibcxx == ["GLIBCXX_3.4.320"]
    assert info.cxxabi == ["CXXABI_1.3.15"]
    assert info.version_source == "raw-scan"


def test_doctor_warns_instead_of_ok_for_heuristic_versions(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_environment(config)
    monkeypatch.setattr(
        runtime, "run_capture", _FakeCapture(error=CommandError(["readelf"], 127, "not found"))
    )
    monkeypatch.setattr(runtime, "system_libstdcxx", lambda: None)
    path = _elf(tmp_path, b"\x00GLIBC_2.99\x00GLIBCXX_3.4.33\x00")

    result = runtime.doctor(env, binary=path)

    assert result["binary_info"]["version_source"] == "raw-scan"
    assert result["version_source"] == "raw-scan"
    version_checks = [c for c in result["checks"] if "symbol:" in c["message"]]
    assert [c["message"] for c in version_checks] == [
        "maximum GLIBC symbol: GLIBC_2.99",
        "maximum GLIBCXX symbol: GLIBCXX_3.4.33",
    ]
    assert all(c["status"] == "warn" for c in version_checks)
    explanation = [c for c in result["checks"] if "heuristic" in c["message"]]
    assert len(explanation) == 1 and explanation[0]["status"] == "warn"
    assert "readelf unavailable" in explanation[0]["message"]
    assert not any(c["status"] == "ok" and "GLIBC" in c["message"] for c in result["checks"])
    assert result["warnings"] >= 3
    assert result["errors"] == 0


def test_doctor_reports_readelf_versions_as_ok_on_linux(
    linux_config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _with_tool(make_environment(linux_config), "readelf")
    monkeypatch.setattr(
        runtime,
        "run_capture",
        _FakeCapture({"-dW": DYNAMIC_LIBSTDCXX, "--version-info": VERINFO}),
    )
    system = {
        "path": "/usr/lib/x86_64-linux-gnu/libstdc++.so.6",
        "max_glibcxx": "GLIBCXX_3.4.33",
        "max_cxxabi": "CXXABI_1.3.15",
    }
    monkeypatch.setattr(runtime, "system_libstdcxx", lambda: system)

    result = runtime.doctor(env, binary=_elf(tmp_path))

    assert result["version_source"] == "readelf"
    by_message = {c["message"]: c for c in result["checks"]}
    assert by_message["maximum GLIBC symbol: GLIBC_2.17"]["status"] == "ok"
    assert by_message["maximum GLIBCXX symbol: GLIBCXX_3.4.30"]["status"] == "ok"
    assert not any("heuristic" in c["message"] for c in result["checks"])
    fit = by_message["GLIBC requirements fit the target (2.17)"]
    assert fit["status"] == "ok" and "hint" not in fit
    assert by_message["system libstdc++ provides GLIBCXX_3.4.33 (binary needs GLIBCXX_3.4.30)"]
    assert result["system_libstdcxx"] == system
    assert result["ok"] is True


def test_doctor_heuristic_versions_do_not_get_a_clean_target_check(
    linux_config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_environment(linux_config)
    monkeypatch.setattr(
        runtime, "run_capture", _FakeCapture(error=CommandError(["readelf"], 127, "not found"))
    )
    monkeypatch.setattr(runtime, "system_libstdcxx", lambda: None)

    fits = runtime.doctor(env, binary=_elf(tmp_path, b"\x00GLIBC_2.17\x00"))
    fit = next(c for c in fits["checks"] if "fit the target" in c["message"])
    assert fit["status"] == "warn"
    assert any("heuristic" in c["message"] and c["status"] == "warn" for c in fits["checks"])

    exceeds = runtime.doctor(env, binary=_elf(tmp_path, b"\x00GLIBC_2.99\x00"))
    # An upper bound from a heuristic scan must not fail ``ge doctor``: a false
    # positive would break CI, so the mismatch is reported as a warning.
    warning = next(c for c in exceeds["checks"] if "may need GLIBC_2.99" in c["message"])
    assert warning["status"] == "warn"
    assert "readelf" in warning["hint"]
    assert not any(c["status"] == "error" for c in exceeds["checks"])
    assert exceeds["ok"] is True


def test_doctor_still_emits_json_when_binary_is_missing(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "system_libstdcxx", lambda: None)
    missing = config.root / "missing" / "app.exe"
    result = runtime.doctor(make_environment(config), binary=missing)
    assert result["ok"] is False
    failed = [c for c in result["checks"] if c["status"] == "error"]
    assert len(failed) == 1
    assert "cannot inspect binary" in failed[0]["message"]
    assert str(missing) in failed[0]["message"]
    assert result["binary_info"] is None
    assert result["version_source"] is None


def test_library_versions_right_boundary(tmp_path: Path) -> None:
    lib = tmp_path / "libstdc++.so.6"
    lib.write_bytes(b"GLIBCXX_3.4.320\x00CXXABI_1.3.150\x00")
    glibcxx, cxxabi = library_versions(lib)
    assert glibcxx == {"GLIBCXX_3.4.320"}
    assert cxxabi == {"CXXABI_1.3.150"}

    # A four-component number is not a GLIBCXX/CXXABI version: never truncate it.
    lib.write_bytes(b"GLIBCXX_3.4.32.5\x00CXXABI_1.3.15.2\x00")
    assert library_versions(lib) == (set(), set())


# ---------------------------------------------------------------------------
# 2. macOS: libc++ is the system C++ runtime, only libstdc++ dylibs are a problem
# ---------------------------------------------------------------------------


def _macos_doctor(
    monkeypatch: pytest.MonkeyPatch,
    env: Environment,
    path: Path,
    **info_kwargs: object,
) -> dict:
    def fake_inspect(target: Path, _env: Environment) -> BinaryInfo:
        return BinaryInfo(path=target, format="macho", dynamic=True, **info_kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(runtime, "inspect_binary", fake_inspect)
    monkeypatch.setattr(runtime, "system_libstdcxx", lambda: None)
    return runtime.doctor(env, binary=path)


def test_macos_libcxx_dependency_is_not_a_libstdcxx_warning(
    macos_config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _macos_doctor(
        monkeypatch, make_environment(macos_config), tmp_path / "app", needed=["libc++.1.dylib"]
    )
    checks = result["checks"]
    assert not any("libstdc++" in c["message"] and c["status"] != "ok" for c in checks)
    libcxx = [c for c in checks if "libc++" in c["message"]]
    assert libcxx and all(c["status"] == "ok" for c in libcxx)
    assert "libc++.1.dylib" in libcxx[0]["message"]
    assert result["errors"] == 0


def test_macos_libstdcxx_dylib_warns_and_explains_libcxx(
    macos_config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _macos_doctor(
        monkeypatch,
        make_environment(macos_config),
        tmp_path / "app",
        needed=["libc++.1.dylib", "libstdc++.6.dylib"],
    )
    warnings = [
        c for c in result["checks"] if c["status"] == "warn" and "libstdc++" in c["message"]
    ]
    assert len(warnings) == 1
    assert "libstdc++.6.dylib" in warnings[0]["message"]
    assert "libc++" in warnings[0]["message"]
    assert "ge bundle" in warnings[0]["hint"]
    assert not any(c["status"] == "ok" and "libstdc++" in c["message"] for c in result["checks"])


@pytest.mark.parametrize(
    "needed",
    [["libgcc_s.1.dylib", "libc++.1.dylib"], ["libgomp.1.dylib"]],
    ids=["libgcc_s", "libgomp"],
)
def test_macos_dynamic_gcc_runtime_dylibs_are_a_warning(
    macos_config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    needed: list[str],
) -> None:
    result = _macos_doctor(
        monkeypatch, make_environment(macos_config), tmp_path / "app", needed=needed
    )
    warnings = [c for c in result["checks"] if c["status"] == "warn" and "libc++" in c["message"]]
    assert len(warnings) == 1
    assert needed[0] in warnings[0]["message"]
    assert "static" in warnings[0]["hint"] or "bundle" in warnings[0]["hint"]
    assert not any(
        c["status"] == "ok" and "static runtime" in c["message"] for c in result["checks"]
    )


def test_macos_static_runtime_reports_ok(
    macos_config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_environment(macos_config)
    for needed in ([], ["libSystem.B.dylib"]):
        result = _macos_doctor(monkeypatch, env, tmp_path / "app", needed=needed)
        static = [c for c in result["checks"] if "static runtime" in c["message"]]
        assert len(static) == 1 and static[0]["status"] == "ok"
        assert "libstdc++.6.dylib" in static[0]["message"]


def test_macho_inspection_and_doctor_through_otool(
    macos_config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "probe"
    path.write_bytes(MACHO_MAGIC)
    monkeypatch.setattr(
        runtime, "which", lambda name: Path("/usr/bin/otool") if name == "otool" else None
    )
    fake = _FakeCapture({"-L": OTOOL_L, "-l": OTOOL_LC})
    monkeypatch.setattr(runtime, "run_capture", fake)
    monkeypatch.setattr(runtime, "system_libstdcxx", lambda: None)
    env = make_environment(macos_config)

    info = inspect_binary(path, env)
    assert info.format == "macho"
    assert info.dynamic
    assert info.needed == ["libSystem.B.dylib", "libc++.1.dylib", "libgcc_s.1.dylib"]
    assert info.needed_paths == [
        "/usr/lib/libc++.1.dylib",
        "/opt/homebrew/opt/gcc/lib/libgcc_s.1.dylib",
        "/usr/lib/libSystem.B.dylib",
    ]
    assert info.rpath == ["/opt/homebrew/opt/gcc/lib"]
    assert info.version_source == "none"
    assert [command[1] for command in fake.commands] == ["-L", "-l"]

    result = runtime.doctor(env, binary=path)
    warning = next(
        c for c in result["checks"] if c["status"] == "warn" and "libc++" in c["message"]
    )
    assert "libgcc_s.1.dylib" in warning["message"]
    assert result["binary_info"]["version_source"] == "none"


# ---------------------------------------------------------------------------
# 3. Reading the binary: error type and memory behaviour
# ---------------------------------------------------------------------------


def test_inspect_binary_missing_file_raises_env_error(config: Config) -> None:
    env = make_environment(config)
    missing = config.root / "does-not-exist" / "app.exe"
    with pytest.raises(EnvError) as exc_info:
        inspect_binary(missing, env)
    assert not isinstance(exc_info.value, CommandError)
    assert str(missing) in str(exc_info.value)
    assert exc_info.value.hint

    with pytest.raises(EnvError):
        inspect_binary(config.root, env)  # a directory is not a binary either


def test_inspect_binary_reads_only_the_magic_bytes(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _with_tool(make_environment(config), "readelf")
    monkeypatch.setattr(
        runtime,
        "run_capture",
        _FakeCapture({"-dW": DYNAMIC_LIBSTDCXX, "--version-info": VERINFO}),
    )

    def no_full_read(self: Path) -> bytes:
        raise AssertionError("Path.read_bytes() loads the whole file")

    monkeypatch.setattr(Path, "read_bytes", no_full_read)
    info = inspect_binary(_elf(tmp_path, b"\x00" * 4096), env)
    assert info.version_source == "readelf"
    assert info.glibc == ["GLIBC_2.17"]
    assert info.needed == ["libc.so.6", "libstdc++.so.6"]


def test_inspect_binary_unknown_format(config: Config, tmp_path: Path) -> None:
    path = tmp_path / "data.bin"
    path.write_bytes(b"not a binary at all")
    info = inspect_binary(path, make_environment(config))
    assert info.format == "unknown"
    assert info.version_source == "none"


# ---------------------------------------------------------------------------
# 4. system_libstdcxx() is probed at most once per doctor run
# ---------------------------------------------------------------------------


def test_doctor_calls_system_libstdcxx_once(
    linux_config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _with_tool(make_environment(linux_config), "readelf")
    monkeypatch.setattr(
        runtime,
        "run_capture",
        _FakeCapture({"-dW": DYNAMIC_LIBSTDCXX, "--version-info": VERINFO}),
    )
    calls: list[int] = []
    system = {
        "path": "/usr/lib/x86_64-linux-gnu/libstdc++.so.6",
        "max_glibcxx": "GLIBCXX_3.4.33",
        "max_cxxabi": "CXXABI_1.3.15",
    }

    def counting_system() -> dict:
        calls.append(1)
        return system

    monkeypatch.setattr(runtime, "system_libstdcxx", counting_system)

    result = runtime.doctor(env, binary=_elf(tmp_path))

    assert len(calls) == 1
    assert result["system_libstdcxx"] is system
    assert any("system libstdc++ provides" in c["message"] for c in result["checks"])
