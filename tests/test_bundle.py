"""Unit tests for `ge bundle`: destination safety and the dependency closure.

Every external tool (readelf/objdump/otool, patchelf, install_name_tool,
codesign) is mocked; nothing here touches the real file system outside
``tmp_path``.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from gcc_env import bundle as bundle_module
from gcc_env.bundle import bundle, find_runtime_library
from gcc_env.config import Config, Defaults
from gcc_env.envs import Environment
from gcc_env.errors import EnvError
from gcc_env.platforms import Platform
from gcc_env.runtime import BinaryInfo

from .conftest import make_environment

LINUX = Platform("linux", "x86_64", "linux-64", "x86_64-unknown-linux-gnu", "")
MACOS = Platform("darwin", "aarch64", "osx-arm64", "aarch64-apple-darwin", "")
WINDOWS = Platform("windows", "x86_64", "win-64", "x86_64-pc-windows-msvc", ".exe")


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def _config(tmp_path: Path, platform: Platform) -> Config:
    defaults = Defaults(
        gcc="14",
        sysroot="2.17" if platform.is_linux else None,
        python="3.12",
        runtime="shared",
        tools=(),
    )
    config = Config(root=tmp_path / "ge", platform=platform, defaults=defaults)
    config.ensure_layout()
    return config


class _Runner:
    """Stands in for util.run_capture: records argv and reports success."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, command, **_kwargs) -> subprocess.CompletedProcess[str]:
        argv = [str(part) for part in command]
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def with_tool(self, name: str) -> list[list[str]]:
        return [call for call in self.calls if Path(call[0]).name == name]


@dataclass
class _Harness:
    """A fake environment plus mocked inspection and tooling."""

    env: Environment
    binary: Path
    runner: _Runner
    # Dependency metadata keyed by file name; consulted on every inspection.
    needed: dict[str, list[str]] = field(default_factory=dict)
    needed_paths: dict[str, list[str]] = field(default_factory=dict)
    rpaths: dict[str, list[str]] = field(default_factory=dict)
    messages: dict[str, list[str]] = field(default_factory=dict)

    def _key(self, path: Path) -> str:
        name = path.name
        if name in self.needed or name in self.needed_paths or name in self.rpaths:
            return name
        folded = name.lower()
        for table in (self.needed, self.needed_paths, self.rpaths):
            for key in table:
                if key.lower() == folded:
                    return key
        return name

    def inspect(self, path: Path, _env: Environment) -> BinaryInfo:
        """Mimic runtime.inspect_binary for the fake files.

        The metadata reflects what the rewrite tools have already done to the
        file: after ``patchelf --set-rpath`` its RPATH is the value patchelf
        wrote, and after ``install_name_tool -change`` the install name of the
        dependency is the new one.
        """
        key = self._key(path)
        rpath = list(self.rpaths.get(key, []))
        needed_paths = list(self.needed_paths.get(key, []))
        for call in self.runner.calls:
            if call[1] == "--set-rpath" and Path(call[3]) == path:
                rpath = [call[2]]
            elif call[1] == "-change" and Path(call[4]) == path:
                needed_paths = [call[3] if old == call[2] else old for old in needed_paths]
            elif call[1] == "-delete_rpath" and Path(call[3]) == path:
                rpath = [old for old in rpath if old != call[2]]
            elif call[1] == "-add_rpath" and Path(call[3]) == path and call[2] not in rpath:
                rpath = [*rpath, call[2]]
        return BinaryInfo(
            path=path,
            format="elf" if self.env.config.platform.is_linux else "pe",
            dynamic=True,
            needed=list(self.needed.get(key, [])),
            needed_paths=needed_paths,
            rpath=rpath,
        )

    @property
    def lib_dir(self) -> Path:
        if self.env.config.platform.is_windows:
            return self.env.conda_prefix / "Library" / "bin"
        return self.env.conda_prefix / "lib"

    def said(self, kind: str) -> str:
        return "\n".join(self.messages.get(kind, []))


def _harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: Platform,
    libraries: list[str],
    *,
    tools: set[str] = frozenset(),
) -> _Harness:
    config = _config(tmp_path, platform)
    env = make_environment(config, "gcc14")
    harness = _Harness(env=env, binary=tmp_path / "src" / f"app{platform.exe}", runner=_Runner())
    for name in libraries:
        (harness.lib_dir / name).write_bytes(b"\x7fELF fake library")
    harness.binary.parent.mkdir()
    harness.binary.write_bytes(b"\x7fELF fake executable")
    if "patchelf" in tools:
        (env.conda_prefix / "bin" / "patchelf").write_bytes(b"#!/bin/sh\n")

    for kind in ("info", "warn", "success", "step", "hint"):
        harness.messages[kind] = []
        monkeypatch.setattr(
            bundle_module, kind, lambda message, kind=kind: harness.messages[kind].append(message)
        )
    monkeypatch.setattr(bundle_module, "inspect_binary", harness.inspect)
    monkeypatch.setattr(bundle_module, "run_capture", harness.runner)
    monkeypatch.setattr(
        bundle_module, "which", lambda name: Path("/usr/bin") / name if name in tools else None
    )
    return harness


@pytest.fixture
def no_rmtree(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Safety net: record instead of delete, whatever path bundle decides to clear."""
    calls: list[Path] = []
    record = lambda path: calls.append(Path(path))  # noqa: E731
    monkeypatch.setattr(bundle_module, "rmtree", record)
    monkeypatch.setattr("gcc_env.util.rmtree", record)
    monkeypatch.setattr(shutil, "rmtree", record)
    return calls


# ---------------------------------------------------------------------------
# 1. --force must never clear an unrelated directory
# ---------------------------------------------------------------------------

_OTHER_CWD = "cwd-outside"
_OTHER_HOME = "home-outside"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("cwd", "it is the current directory"),
        ("home", "it is the home directory"),
        ("binary_parent", "it is the directory containing the binary"),
        ("filesystem_root", "it is a filesystem root"),
        ("ancestor", "it contains the directory containing the binary"),
        ("ge_root", "it is the gcc-env root directory"),
        ("environment", "gcc-env environment"),
    ],
)
def test_bundle_refuses_dangerous_destinations(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    no_rmtree: list[Path],
    kind: str,
    expected: str,
) -> None:
    cwd = tmp_path_factory.mktemp(_OTHER_CWD)
    home = tmp_path_factory.mktemp(_OTHER_HOME)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    harness = _harness(tmp_path, monkeypatch, LINUX, [])
    binary = harness.binary
    if kind == "ancestor":
        binary = tmp_path / "sub" / "app"
        binary.parent.mkdir()
        binary.write_bytes(b"\x7fELF fake")

    dest = {
        "cwd": cwd,
        "home": home,
        "binary_parent": binary.parent,
        "filesystem_root": Path(binary.anchor),
        "ancestor": tmp_path,
        "ge_root": harness.env.config.root,
        "environment": harness.env.root,
    }[kind]
    sentinel = dest / "sentinel.txt"
    if kind != "filesystem_root":
        sentinel.write_text("precious", encoding="utf-8")
    before = sorted(path.name for path in dest.iterdir()) if kind != "filesystem_root" else []

    with pytest.raises(EnvError) as exc:
        bundle(harness.env, binary, dest, force=True)

    assert expected in exc.value.message
    assert exc.value.hint
    assert no_rmtree == [], "nothing may be deleted for a refused destination"
    if kind != "filesystem_root":
        assert sentinel.read_text(encoding="utf-8") == "precious"
        assert sorted(path.name for path in dest.iterdir()) == before


def test_bundle_refuses_home_ancestor_before_any_deletion(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    no_rmtree: list[Path],
) -> None:
    home = tmp_path_factory.mktemp(_OTHER_HOME)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    harness = _harness(tmp_path, monkeypatch, LINUX, [])
    ancestor = home.parent
    sentinel = ancestor / "sentinel.txt"
    sentinel.write_text("precious", encoding="utf-8")

    with pytest.raises(EnvError, match="it contains the home directory"):
        bundle(harness.env, harness.binary, ancestor, force=True)

    assert no_rmtree == []
    assert sentinel.read_text(encoding="utf-8") == "precious"


def test_bundle_without_force_refuses_a_non_empty_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, monkeypatch, LINUX, [], tools=set())
    dest = tmp_path / "dist"
    (dest / "bin").mkdir(parents=True)
    stale = dest / "bin" / "stale"
    stale.write_text("old", encoding="utf-8")

    with pytest.raises(EnvError) as exc:
        bundle(harness.env, harness.binary, dest)

    assert "not empty" in exc.value.message
    assert "--force" in (exc.value.hint or "")
    assert stale.read_text(encoding="utf-8") == "old"
    assert harness.runner.calls == []


def test_bundle_force_replaces_only_bin_and_lib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, monkeypatch, LINUX, ["liba.so"], tools={"patchelf"})
    harness.needed["app"] = ["liba.so"]
    dest = tmp_path / "dist"
    (dest / "bin").mkdir(parents=True)
    (dest / "lib").mkdir()
    stale = dest / "bin" / "stale"
    stale.write_text("old", encoding="utf-8")
    (dest / "lib" / "libold.so").write_text("old", encoding="utf-8")
    keep = dest / "README.txt"
    keep.write_text("keep", encoding="utf-8")

    assert bundle(harness.env, harness.binary, dest, force=True) == dest

    assert keep.read_text(encoding="utf-8") == "keep"
    assert not stale.exists()
    assert not (dest / "lib" / "libold.so").exists()
    assert (dest / "bin" / "app").is_file()
    assert (dest / "lib" / "liba.so").is_file()


def test_bundle_force_into_fresh_subdirectory_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, monkeypatch, LINUX, ["liba.so"], tools={"patchelf"})
    harness.needed["app"] = ["liba.so"]
    dest = tmp_path / "out" / "app-bundle"

    assert bundle(harness.env, harness.binary, dest, force=True) == dest

    assert (dest / "bin" / "app").is_file()
    assert (dest / "lib" / "liba.so").is_file()
    assert "bundle written to" in harness.said("success")
    assert harness.said("warn") == ""


def test_bundle_refuses_a_file_as_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, monkeypatch, LINUX, [])
    target = tmp_path / "not-a-dir"
    target.write_text("x", encoding="utf-8")

    with pytest.raises(EnvError, match="not a directory"):
        bundle(harness.env, harness.binary, target, force=True)

    assert target.read_text(encoding="utf-8") == "x"


def test_bundle_default_destination_is_a_sibling_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, monkeypatch, LINUX, [], tools=set())
    monkeypatch.chdir(tmp_path)

    result = bundle(harness.env, harness.binary)

    assert result == tmp_path / "app-bundle"
    assert (result / "bin" / "app").is_file()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["app-bundle", "ge", "src"]


# ---------------------------------------------------------------------------
# 2. Transitive dependency closure
# ---------------------------------------------------------------------------


def test_bundle_linux_copies_transitive_closure_and_rewrites_rpaths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(
        tmp_path, monkeypatch, LINUX, ["liba.so", "libb.so", "libstdc++.so.6"], tools={"patchelf"}
    )
    harness.needed.update(
        {
            "app": ["liba.so", "libc.so.6", "ld-linux-x86-64.so.2"],
            "liba.so": ["libb.so"],
            "libb.so": ["libstdc++.so.6", "liba.so"],  # liba <-> libb cycle
            "libstdc++.so.6": [],
        }
    )
    conda_lib = harness.env.conda_prefix / "lib"
    harness.rpaths.update(
        {
            "app": [str(conda_lib)],
            "liba.so": [str(conda_lib)],
            "libb.so": [str(conda_lib)],
            "libstdc++.so.6": [str(conda_lib)],
        }
    )
    dest = tmp_path / "dist"

    assert bundle(harness.env, harness.binary, dest, force=True) == dest

    lib = dest / "lib"
    assert sorted(path.name for path in lib.iterdir()) == [
        "liba.so",
        "libb.so",
        "libstdc++.so.6",
    ]
    assert (dest / "bin" / "app").is_file()
    # libc / ld-linux are system libraries and must stay out of the bundle.
    assert not (lib / "libc.so.6").exists()

    patchelf_calls = harness.runner.with_tool("patchelf")
    assert all(call[1:2] == ["--set-rpath"] for call in patchelf_calls)
    rpath_by_target = {Path(call[3]).name: call[2] for call in patchelf_calls}
    assert rpath_by_target == {
        "app": "$ORIGIN/../lib",
        "liba.so": "$ORIGIN",
        "libb.so": "$ORIGIN",
        "libstdc++.so.6": "$ORIGIN",
    }
    assert len(patchelf_calls) == 4, "each file is patched exactly once despite the cycle"

    assert "runtime libraries: liba.so, libb.so, libstdc++.so.6" in harness.said("info")
    assert harness.said("warn") == "", "patched RPATHs leave no development residue"


def test_bundle_linux_without_patchelf_warns_about_residue_and_missing_libraries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, monkeypatch, LINUX, ["liba.so"], tools=set())
    conda_lib = harness.env.conda_prefix / "lib"
    harness.needed.update({"app": ["liba.so", "libmissing.so"], "liba.so": []})
    harness.rpaths["liba.so"] = [str(conda_lib)]
    dest = tmp_path / "dist"

    assert bundle(harness.env, harness.binary, dest) == dest

    assert (dest / "lib" / "liba.so").is_file()
    assert not (dest / "lib" / "libmissing.so").exists()
    assert harness.runner.with_tool("patchelf") == []
    warnings = harness.said("warn")
    assert "patchelf is not available" in warnings
    assert "still embedded" in warnings
    assert f"liba.so: {conda_lib}" in harness.said("hint")
    missing_warning = next(line for line in warnings.splitlines() if "not found" in line)
    assert "libmissing.so" in missing_warning
    assert "liba.so" not in missing_warning, "libraries that were found are not reported missing"


def test_bundle_linux_with_patchelf_leaves_no_rpath_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, monkeypatch, LINUX, ["liba.so"], tools={"patchelf"})
    conda_lib = harness.env.conda_prefix / "lib"
    harness.needed.update({"app": ["liba.so"], "liba.so": []})
    harness.rpaths.update({"app": [str(conda_lib)], "liba.so": [str(conda_lib)]})

    bundle(harness.env, harness.binary, tmp_path / "dist")

    assert "still embedded" not in harness.said("warn")
    assert harness.said("hint") == ""


def test_bundle_macos_rewrites_install_names_for_the_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(
        tmp_path,
        monkeypatch,
        MACOS,
        ["liba.dylib", "libb.dylib", "libstdc++.6.dylib"],
        tools={"install_name_tool", "otool", "codesign"},
    )
    conda_lib = harness.env.conda_prefix / "lib"
    harness.needed.update(
        {
            "app": ["liba.dylib", "libSystem.B.dylib"],
            "liba.dylib": ["libb.dylib", "libc++.1.dylib"],
            "libb.dylib": ["libstdc++.6.dylib"],
            "libstdc++.6.dylib": ["libSystem.B.dylib", "CoreFoundation"],
        }
    )
    harness.needed_paths.update(
        {
            "app": [str(conda_lib / "liba.dylib"), "/usr/lib/libSystem.B.dylib"],
            "liba.dylib": [str(conda_lib / "libb.dylib"), "/usr/lib/libc++.1.dylib"],
            "libb.dylib": [str(conda_lib / "libstdc++.6.dylib")],
            "libstdc++.6.dylib": [
                "/usr/lib/libSystem.B.dylib",
                "/System/Library/Frameworks/CoreFoundation.framework/Versions/A/CoreFoundation",
            ],
        }
    )
    # conda libraries carry the build machine's lib dir as an LC_RPATH entry.
    harness.rpaths["liba.dylib"] = [str(conda_lib), "@loader_path"]
    dest = tmp_path / "dist"
    lib = dest / "lib"

    assert bundle(harness.env, harness.binary, dest) == dest

    assert sorted(path.name for path in lib.iterdir()) == [
        "liba.dylib",
        "libb.dylib",
        "libstdc++.6.dylib",
    ]
    tool = harness.runner.with_tool("install_name_tool")
    ids = {Path(call[3]).name: call[2] for call in tool if call[1] == "-id"}
    assert ids == {
        "liba.dylib": "@rpath/liba.dylib",
        "libb.dylib": "@rpath/libb.dylib",
        "libstdc++.6.dylib": "@rpath/libstdc++.6.dylib",
    }
    changes = [tuple(call[1:4]) for call in tool if call[1] == "-change"]
    assert ("-change", str(conda_lib / "liba.dylib"), "@rpath/liba.dylib") in changes
    assert ("-change", str(conda_lib / "libb.dylib"), "@rpath/libb.dylib") in changes
    assert ("-change", str(conda_lib / "libstdc++.6.dylib"), "@rpath/libstdc++.6.dylib") in changes
    # Build-machine LC_RPATH entries are removed; relative ones are kept.
    deleted = [(call[2], Path(call[3]).name) for call in tool if call[1] == "-delete_rpath"]
    assert deleted == [(str(conda_lib), "liba.dylib")]
    # System libraries are never rewritten or copied.
    assert all("libSystem" not in " ".join(change) for change in changes)
    assert all("CoreFoundation" not in " ".join(change) for change in changes)
    targets = [Path(call[4]).name for call in tool if call[1] == "-change"]
    assert targets.count("liba.dylib") == 1
    assert targets.count("libb.dylib") == 1
    assert targets.count("app") == 1
    # The executable learns where lib/ is; each library can resolve its siblings.
    rpaths = [(Path(call[3]).name, call[2]) for call in tool if call[1] == "-add_rpath"]
    assert rpaths.count(("app", "@loader_path/../lib")) == 1
    assert rpaths.count(("liba.dylib", "@loader_path")) == 1
    assert rpaths.count(("libb.dylib", "@loader_path")) == 1
    signed = [Path(call[-1]).name for call in harness.runner.with_tool("codesign")]
    assert sorted(signed) == ["app", "liba.dylib", "libb.dylib", "libstdc++.6.dylib"]
    assert "runtime libraries: liba.dylib, libb.dylib, libstdc++.6.dylib" in harness.said("info")
    assert harness.said("warn") == ""


def test_bundle_macos_without_install_name_tool_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, monkeypatch, MACOS, ["liba.dylib"], tools=set())
    conda_lib = harness.env.conda_prefix / "lib"
    harness.needed.update({"app": ["liba.dylib"], "liba.dylib": []})
    harness.needed_paths["app"] = [str(conda_lib / "liba.dylib")]
    harness.rpaths["liba.dylib"] = [str(conda_lib)]

    bundle(harness.env, harness.binary, tmp_path / "dist")

    assert (tmp_path / "dist" / "lib" / "liba.dylib").is_file()
    warnings = harness.said("warn")
    assert "install_name_tool is not available" in warnings
    assert "still embedded" in warnings
    assert f"liba.dylib: {conda_lib}" in harness.said("hint")
    assert harness.runner.calls == []


def test_bundle_windows_copies_transitive_dlls_next_to_the_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(
        tmp_path, monkeypatch, WINDOWS, ["libfoo.dll", "libbar.dll", "libstdc++-6.dll"]
    )
    harness.needed.update(
        {
            "app.exe": ["LIBFOO.DLL", "KERNEL32.dll", "api-ms-win-crt-runtime-l1-1-0.dll"],
            "libfoo.dll": ["libbar.dll"],
            "libbar.dll": ["libstdc++-6.dll"],
            "libstdc++-6.dll": [],
        }
    )
    dest = tmp_path / "dist"

    assert bundle(harness.env, harness.binary, dest) == dest

    bin_dir = dest / "bin"
    assert sorted(path.name.lower() for path in bin_dir.iterdir()) == [
        "app.exe",
        "libbar.dll",
        "libfoo.dll",
        "libstdc++-6.dll",
    ]
    assert harness.runner.calls == [], "PE needs no RPATH or install-name rewriting"
    assert "runtime DLLs: LIBFOO.DLL, libbar.dll, libstdc++-6.dll" in harness.said("info")
    assert harness.said("warn") == ""


def test_find_runtime_library_is_case_insensitive_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, monkeypatch, WINDOWS, ["libstdc++-6.dll"])

    found = find_runtime_library(harness.env, "LIBSTDC++-6.DLL")

    assert found is not None
    assert found.parent.resolve() == harness.lib_dir.resolve()
    # On Linux/Windows the on-disk spelling is returned; on a case-insensitive
    # filesystem (macOS) ``resolve()`` keeps the requested spelling instead.
    assert found.name.lower() == "libstdc++-6.dll"
    assert find_runtime_library(harness.env, "missing.dll") is None


def test_bundle_reports_a_fully_static_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, monkeypatch, LINUX, [], tools={"patchelf"})

    bundle(harness.env, harness.binary, tmp_path / "dist")

    assert list((tmp_path / "dist" / "lib").iterdir()) == []
    assert "no environment libraries were required" in harness.said("info")
    assert harness.said("warn") == ""
