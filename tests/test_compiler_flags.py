"""Runtime-flag injection (compiler.py) and CMake toolchain rendering (cmake.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from gcc_env import compiler
from gcc_env.cmake import render_toolchain
from gcc_env.compiler import build_command, is_link_invocation, is_shared_target, runtime_flags
from gcc_env.config import Config, Defaults
from gcc_env.envs import Environment
from gcc_env.platforms import Platform

from .conftest import make_environment

LINUX = Platform("linux", "x86_64", "linux-64", "x86_64-unknown-linux-gnu", "")
MACOS = Platform("darwin", "arm64", "osx-arm64", "aarch64-apple-darwin", "")
WINDOWS = Platform("windows", "x86_64", "win-64", "x86_64-pc-windows-msvc", ".exe")

ALL_PLATFORMS = [
    pytest.param(LINUX, id="linux"),
    pytest.param(MACOS, id="macos"),
    pytest.param(WINDOWS, id="windows"),
]

SHARED_LINK_ARGS = ["-shared", "-fPIC", "a.cpp", "-o", "liba.so"]


def _fake_env(tmp_path: Path, platform: Platform) -> Environment:
    """A fake Environment bound to *platform*, whatever the host OS is."""
    defaults = Defaults(gcc="14", sysroot=None, python="3.12", runtime="static", tools=())
    config = Config(root=tmp_path / "ge", platform=platform, defaults=defaults)
    return make_environment(config)


def _linker_flags_init(text: str, kind: str) -> str:
    """Return the value of ``set(CMAKE_<kind>_LINKER_FLAGS_INIT "...")``."""
    marker = f'set(CMAKE_{kind}_LINKER_FLAGS_INIT "'
    assert marker in text, f"missing {marker!r} in toolchain file"
    return text.split(marker, 1)[1].split('"', 1)[0]


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the messages build_command() passes to util.warn().

    util.warn() writes to the sys.stderr object bound at import time, which
    pytest's capsys cannot observe, so the call is intercepted instead.
    """
    calls: list[str] = []
    monkeypatch.setattr(compiler, "warn", calls.append)
    return calls


# --- issue 5: an empty argv links nothing -----------------------------------


def test_empty_args_is_not_a_link_invocation() -> None:
    assert is_link_invocation([]) is False


# --- issue 2: driver and linker queries are not link steps ------------------


@pytest.mark.parametrize(
    "flag",
    [
        "-print-file-name=libstdc++.so",
        "-print-prog-name=ld",
        "-print-libgcc-file-name",
        "-print-multiarch",
        "-print-multi-directory",
        "-print-sysroot-headers-suffix",
        "-print-search-dirs",
        "-print-sysroot",
        "-dumpversion",
        "-dumpfullversion",
        "-dumpmachine",
        "-dumpspecs",
        "-Wl,--version",
        "-Wl,-v",
        "-r",
    ],
)
def test_query_flags_are_not_link_invocations(flag: str) -> None:
    assert is_link_invocation([flag]) is False
    assert is_link_invocation(["-O2", flag, "main.cpp"]) is False


@pytest.mark.parametrize(
    "flag", ["-c", "-S", "-E", "-M", "-MM", "-MD", "-fsyntax-only", "--version"]
)
def test_compile_only_flags_still_are_not_links(flag: str) -> None:
    assert is_link_invocation([flag, "main.cpp"]) is False


def test_plain_links_are_link_invocations() -> None:
    assert is_link_invocation(["a.cpp", "-o", "a"]) is True
    assert is_link_invocation(SHARED_LINK_ARGS) is True
    assert is_link_invocation(["-Wl,-rpath,/opt/lib", "a.cpp", "-o", "a"]) is True
    assert is_link_invocation(["-static-libgcc", "a.cpp", "-o", "a"]) is True


@pytest.mark.parametrize("platform", ALL_PLATFORMS)
def test_print_libgcc_file_name_gets_no_runtime_flags(tmp_path: Path, platform: Platform) -> None:
    # With -static-libgcc injected, -print-libgcc-file-name would answer
    # libgcc.a instead of libgcc_s.so and mislead every probe that uses it.
    env = _fake_env(tmp_path, platform)
    command = build_command(env, language="c++", args=["-print-libgcc-file-name"])
    assert command == [str(env.cxx), "-print-libgcc-file-name"]


def test_query_with_explicit_static_runtime_is_untouched(tmp_path: Path) -> None:
    env = _fake_env(tmp_path, LINUX)
    command = build_command(
        env,
        language="c++",
        args=["-print-file-name=libstdc++.so"],
        runtime="static",
    )
    assert command == [str(env.cxx), "-print-file-name=libstdc++.so"]


# --- issue 1: the static runtime must not leak into shared libraries --------


@pytest.mark.parametrize("platform", ALL_PLATFORMS)
def test_static_runtime_injects_nothing_for_shared_targets(platform: Platform) -> None:
    assert runtime_flags(platform, "static", shared=True) == []


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        pytest.param(LINUX, ["-static-libstdc++", "-static-libgcc"], id="linux"),
        pytest.param(WINDOWS, ["-static", "-static-libstdc++", "-static-libgcc"], id="windows"),
    ],
)
def test_static_runtime_executable_flags_are_unchanged(
    platform: Platform, expected: list[str]
) -> None:
    assert runtime_flags(platform, "static", shared=False) == expected
    assert runtime_flags(platform, "static") == expected


@pytest.mark.parametrize("platform", ALL_PLATFORMS)
def test_build_command_shared_link_has_no_static_flags(
    tmp_path: Path, platform: Platform, warnings: list[str]
) -> None:
    env = _fake_env(tmp_path, platform)
    command = build_command(env, language="c++", args=SHARED_LINK_ARGS, runtime="static")
    assert command == [str(env.cxx), *SHARED_LINK_ARGS]
    assert not any(flag.startswith("-static") for flag in command)
    assert len(warnings) == 1
    assert "static runtime is not applied to shared library targets" in warnings[0]
    assert "-shared" in warnings[0]


def test_build_command_implicit_static_runtime_is_silent(
    tmp_path: Path, warnings: list[str]
) -> None:
    env = _fake_env(tmp_path, LINUX)
    assert env.runtime == "static"
    command = build_command(env, language="c++", args=SHARED_LINK_ARGS)
    assert command == [str(env.cxx), *SHARED_LINK_ARGS]
    assert warnings == []


@pytest.mark.parametrize("runtime", ["shared", "bundle"])
def test_build_command_other_runtimes_are_silent_for_shared(
    tmp_path: Path, warnings: list[str], runtime: str
) -> None:
    env = _fake_env(tmp_path, LINUX)
    command = build_command(env, language="c++", args=SHARED_LINK_ARGS, runtime=runtime)
    assert not any(flag.startswith("-static") for flag in command)
    assert warnings == []


def test_build_command_explicit_static_executable_is_silent(
    tmp_path: Path, warnings: list[str]
) -> None:
    env = _fake_env(tmp_path, LINUX)
    args = ["a.cpp", "-o", "a"]
    command = build_command(env, language="c++", args=args, runtime="static")
    assert command == [str(env.cxx), "-static-libstdc++", "-static-libgcc", *args]
    assert warnings == []


def test_build_command_compile_only_with_shared_flag_is_silent(
    tmp_path: Path, warnings: list[str]
) -> None:
    # -shared next to -c compiles only: no policy applies, so nothing to warn about.
    env = _fake_env(tmp_path, LINUX)
    args = ["-shared", "-fPIC", "-c", "a.cpp"]
    command = build_command(env, language="c++", args=args, runtime="static")
    assert command == [str(env.cxx), *args]
    assert warnings == []


@pytest.mark.parametrize("flag", ["-shared", "-Wl,-shared", "-shared-libgcc"])
def test_shared_flag_variants_are_recognized(
    tmp_path: Path, warnings: list[str], flag: str
) -> None:
    assert is_shared_target([flag]) is True
    assert is_shared_target(["-fPIC", "a.cpp", "-o", "a"]) is False
    env = _fake_env(tmp_path, LINUX)
    args = [flag, "-fPIC", "a.cpp", "-o", "liba.so"]
    command = build_command(env, language="c++", args=args)
    assert command == [str(env.cxx), *args]
    assert warnings == []


# --- issue 4: macOS links libgcc only ---------------------------------------


def test_macos_static_runtime_links_only_libgcc_statically() -> None:
    # conda-forge's macOS GCC uses the system libc++; there is no libstdc++.a.
    assert runtime_flags(MACOS, "static") == ["-static-libgcc"]
    assert runtime_flags(MACOS, "static", shared=False) == ["-static-libgcc"]
    assert runtime_flags(MACOS, "static", shared=True) == []


# --- issue 3: CMake toolchain file ------------------------------------------


def test_toolchain_bundle_omits_linker_flags_init(tmp_path: Path) -> None:
    env = _fake_env(tmp_path, LINUX)
    text = render_toolchain(env, runtime="bundle")
    assert "LINKER_FLAGS_INIT" not in text
    assert "set(CMAKE_BUILD_RPATH_USE_ORIGIN TRUE)" in text
    assert 'set(CMAKE_INSTALL_RPATH "$ORIGIN/../lib")' in text
    assert "set(CMAKE_INSTALL_RPATH_USE_LINK_PATH FALSE)" in text


@pytest.mark.parametrize(
    ("platform", "exe_text"),
    [
        pytest.param(LINUX, "-static-libstdc++ -static-libgcc", id="linux"),
        pytest.param(WINDOWS, "-static -static-libstdc++ -static-libgcc", id="windows"),
    ],
)
def test_toolchain_static_keeps_exe_and_module_but_not_shared(
    tmp_path: Path, platform: Platform, exe_text: str
) -> None:
    env = _fake_env(tmp_path, platform)
    text = render_toolchain(env, runtime="static")
    assert _linker_flags_init(text, "EXE") == exe_text
    assert _linker_flags_init(text, "MODULE") == exe_text
    assert _linker_flags_init(text, "SHARED") == ""
    assert "CMAKE_INSTALL_RPATH" not in text


def test_toolchain_shared_policy_keeps_empty_linker_flags(tmp_path: Path) -> None:
    env = _fake_env(tmp_path, LINUX)
    text = render_toolchain(env, runtime="shared")
    for kind in ("EXE", "SHARED", "MODULE"):
        assert _linker_flags_init(text, kind) == ""


def test_toolchain_macos_bundle_uses_loader_path(tmp_path: Path) -> None:
    env = _fake_env(tmp_path, MACOS)
    text = render_toolchain(env, runtime="bundle")
    assert 'set(CMAKE_INSTALL_RPATH "@loader_path/../lib")' in text
    assert "LINKER_FLAGS_INIT" not in text


def test_toolchain_macos_static_has_no_static_libstdcxx(tmp_path: Path) -> None:
    env = _fake_env(tmp_path, MACOS)
    text = render_toolchain(env, runtime="static")
    assert _linker_flags_init(text, "EXE") == "-static-libgcc"
    assert "-static-libstdc++" not in text


def test_toolchain_implicit_runtime_comes_from_environment(tmp_path: Path) -> None:
    # make_environment records runtime="static" in env.json.
    env = _fake_env(tmp_path, WINDOWS)
    text = render_toolchain(env)
    assert _linker_flags_init(text, "EXE") == "-static -static-libstdc++ -static-libgcc"
    assert _linker_flags_init(text, "SHARED") == ""
