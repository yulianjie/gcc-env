"""Create a relocatable application bundle with the GCC runtime libraries."""

from __future__ import annotations

import os
import shutil
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .envs import Environment
from .errors import CommandError, EnvError
from .runtime import BinaryInfo, inspect_binary
from .util import hint, info, rmtree, run_capture, step, success, warn, which

_SYSTEM_LIBS = {
    "libc.so.6",
    "libm.so.6",
    "libdl.so.2",
    "libpthread.so.0",
    "librt.so.1",
    "libresolv.so.2",
    "libutil.so.1",
    "libanl.so.1",
    "ld-linux-x86-64.so.2",
    "ld-linux-aarch64.so.1",
    "libSystem.B.dylib",
    "libc++.1.dylib",
    "libobjc.A.dylib",
}
_WINDOWS_SKIP = {
    "kernel32.dll",
    "user32.dll",
    "gdi32.dll",
    "advapi32.dll",
    "shell32.dll",
    "ole32.dll",
    "oleaut32.dll",
    "ws2_32.dll",
    "msvcrt.dll",
    "ucrtbase.dll",
    "ntdll.dll",
    "mpr.dll",
    "comdlg32.dll",
    "comctl32.dll",
    "bcrypt.dll",
    "crypt32.dll",
    "winmm.dll",
    "shlwapi.dll",
    "version.dll",
    "imm32.dll",
    "vcruntime140.dll",
    "msvcp140.dll",
}
# Mach-O dependencies whose install name lives below these prefixes belong to
# macOS itself and must never be copied out of the build machine.
_MACOS_SYSTEM_PREFIXES = ("/System/Library/", "/usr/lib/")
_DEST_HINT = "Bundle into a dedicated subdirectory such as ./dist or ./app-bundle."


def _library_search_dirs(env: Environment) -> list[Path]:
    dirs: list[Path] = []
    if env.config.platform.is_windows:
        dirs.extend(
            [
                env.conda_prefix / "Library" / "bin",
                env.conda_prefix / "Library" / "mingw-w64" / "bin",
                env.conda_prefix / "bin",
            ]
        )
    else:
        dirs.extend(
            [
                env.conda_prefix / "lib",
                env.conda_prefix / "lib64",
            ]
        )
    dirs.extend([env.conda_prefix / "Library" / "lib"])
    return [directory for directory in dirs if directory.is_dir()]


def find_runtime_library(env: Environment, filename: str) -> Path | None:
    dirs = _library_search_dirs(env)
    for directory in dirs:
        candidate = directory / filename
        if candidate.exists():
            return candidate.resolve()
    if env.config.platform.is_windows:
        # MinGW runtime DLLs sometimes live in Library/bin with a different
        # capitalization than the one reported in the import table.
        lowered = filename.lower()
        for directory in dirs:
            for candidate in directory.iterdir():
                if candidate.name.lower() == lowered:
                    return candidate.resolve()
    return None


def _copy_binary(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    if os.name != "nt":
        destination.chmod(destination.stat().st_mode | 0o755)


def _patchelf(env: Environment) -> str | None:
    candidate = env.conda_prefix / "bin" / "patchelf"
    if candidate.exists():
        return str(candidate)
    found = which("patchelf")
    return str(found) if found else None


def _layout_dirs(env: Environment) -> tuple[str, ...]:
    """The destination subdirectories that `ge bundle` owns."""
    return ("bin",) if env.config.platform.is_windows else ("bin", "lib")


def _is_system_library(env: Environment, filename: str, install_paths: list[str]) -> bool:
    """True for dependencies provided by the operating system, never by ge."""
    platform = env.config.platform
    if platform.is_windows:
        lowered = filename.lower()
        return lowered in _WINDOWS_SKIP or lowered.startswith("api-ms-win-")
    if platform.is_macos and any(path.startswith(_MACOS_SYSTEM_PREFIXES) for path in install_paths):
        return True
    return filename in _SYSTEM_LIBS or filename.startswith("ld-linux")


# ---------------------------------------------------------------------------
# Destination safety
# ---------------------------------------------------------------------------


def _contains_environment(destination: Path) -> bool:
    if (destination / "env.json").exists():
        return True
    try:
        children = list(destination.iterdir())
    except OSError:
        return False
    return any(child.is_dir() and (child / "env.json").exists() for child in children)


def _check_destination(destination: Path, binary: Path, config_root: Path | None = None) -> None:
    """Refuse destinations that replacing ``bin/`` and ``lib/`` would endanger."""
    protected: list[tuple[str, Path]] = [
        ("a filesystem root", Path(destination.anchor)),
        ("the current directory", Path.cwd()),
        ("the home directory", Path.home()),
        ("the directory containing the binary", binary.parent),
    ]
    if config_root is not None:
        protected.append(("the gcc-env root directory", config_root))
    for label, path in protected:
        resolved = path.resolve()
        if destination == resolved:
            raise EnvError(
                f"refusing to bundle into {destination}: it is {label}",
                hint=_DEST_HINT,
            )
        if resolved.is_relative_to(destination):
            raise EnvError(
                f"refusing to bundle into {destination}: it contains {label} ({resolved})",
                hint=_DEST_HINT,
            )
    if _contains_environment(destination):
        raise EnvError(
            f"refusing to bundle into {destination}: it holds a gcc-env environment "
            "(env.json); bundling there would replace its bin/ directory",
            hint=_DEST_HINT,
        )


def _prepare_destination(destination: Path, env: Environment, *, force: bool) -> None:
    if destination.exists() and not destination.is_dir():
        raise EnvError(f"destination is not a directory: {destination}")
    if destination.exists() and any(destination.iterdir()) and not force:
        raise EnvError(
            f"destination is not empty: {destination}",
            hint="Pass --force to replace the bundled bin/ and lib/ directories.",
        )
    destination.mkdir(parents=True, exist_ok=True)
    if force:
        # Only the directories this command owns are replaced; everything else
        # the user keeps in the destination is left untouched.
        for name in _layout_dirs(env):
            path = destination / name
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                rmtree(path)


# ---------------------------------------------------------------------------
# Dependency closure
# ---------------------------------------------------------------------------


@dataclass
class _Library:
    """A library copied into the bundle, with the metadata of the copy."""

    name: str
    source: Path
    target: Path
    info: BinaryInfo


def _collect_closure(
    env: Environment, info_obj: BinaryInfo, library_dir: Path
) -> tuple[list[_Library], list[str]]:
    """Copy the transitive closure of the dependencies of *info_obj*.

    Breadth-first over DT_NEEDED (ELF), LC_LOAD_DYLIB (Mach-O) or the import
    table (PE): each copied library is inspected again so that its own
    dependencies join the queue.  System libraries are the boundary and a
    visited set breaks cycles.  Returns the copies in discovery order together
    with the names that were not found in the environment.
    """
    fold_case = env.config.platform.is_windows
    copied: list[_Library] = []
    missing: list[str] = []
    visited: set[str] = set()
    queue: deque[tuple[str, BinaryInfo]] = deque((name, info_obj) for name in info_obj.needed)
    while queue:
        filename, parent = queue.popleft()
        key = filename.lower() if fold_case else filename
        if key in visited:
            continue
        visited.add(key)
        install_paths = [path for path in parent.needed_paths if Path(path).name == filename]
        if _is_system_library(env, filename, install_paths):
            continue
        source = find_runtime_library(env, filename)
        if source is None:
            missing.append(filename)
            continue
        target = library_dir / filename
        _copy_binary(source, target)
        lib_info = inspect_binary(target, env)
        copied.append(_Library(filename, source, target, lib_info))
        queue.extend((dependency, lib_info) for dependency in lib_info.needed)
    return copied, missing


def _rpath_residue(env: Environment, libraries: list[_Library]) -> list[str]:
    """Development paths under the gcc-env root that survived the rewrite."""
    prefixes = tuple(os.path.normcase(str(path)) for path in (env.config.root, env.conda_prefix))
    residue: set[str] = set()
    for library in libraries:
        info_obj = inspect_binary(library.target, env)
        for entry in [*info_obj.rpath, *info_obj.runpath, *info_obj.needed_paths]:
            if os.path.normcase(entry).startswith(prefixes):
                residue.add(f"{library.name}: {entry}")
    return sorted(residue)


def _report(
    env: Environment,
    destination: Path,
    target: Path,
    copied: list[_Library],
    missing: list[str],
    residue: list[str] | None = None,
) -> None:
    residue = residue or []
    windows = env.config.platform.is_windows
    success(f"bundle written to {destination}")
    if copied:
        label = "runtime DLLs" if windows else "runtime libraries"
        info(f"{label}: {', '.join(library.name for library in copied)}")
    else:
        noun = "DLLs" if windows else "libraries"
        info(f"no environment {noun} were required (fully/static runtime)")
    if missing:
        warn(
            "not found in the environment, so not bundled (the target system must "
            f"provide them): {', '.join(missing)}"
        )
    if residue:
        warn("development paths from the build environment are still embedded:")
        for item in residue:
            hint(item)
    info(f"run with: {target}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def bundle(
    env: Environment,
    binary: Path,
    destination: Path | None = None,
    *,
    force: bool = False,
) -> Path:
    """Copy *binary* and the transitive closure of its environment libraries.

    The destination is only ever written through its ``bin/`` and ``lib/``
    subdirectories; with ``force`` those are replaced while everything else the
    user keeps there is left alone.  Destinations that would take unrelated
    data with them (the home directory, the current directory, the binary's
    own directory, a filesystem root, a gcc-env root or environment) are
    refused before anything is deleted.
    """
    binary = binary.resolve()
    if not binary.is_file():
        raise EnvError(f"binary not found: {binary}")
    if destination is None:
        destination = (Path.cwd() / f"{binary.stem}-bundle").resolve()
    else:
        destination = destination.resolve()
    _check_destination(destination, binary, env.config.root)
    _prepare_destination(destination, env, force=force)

    info_obj = inspect_binary(binary, env)
    if env.config.platform.is_windows:
        return _bundle_windows(env, binary, destination, info_obj)
    if env.config.platform.is_macos:
        return _bundle_macos(env, binary, destination, info_obj)
    return _bundle_linux(env, binary, destination, info_obj)


def _bundle_linux(env: Environment, binary: Path, destination: Path, info_obj: BinaryInfo) -> Path:
    bin_dir = destination / "bin"
    lib_dir = destination / "lib"
    bin_dir.mkdir(parents=True, exist_ok=True)
    lib_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / binary.name
    _copy_binary(binary, target)

    patchelf = _patchelf(env)
    if patchelf:
        step("rewriting RPATH to $ORIGIN/../lib")
        run_capture([patchelf, "--set-rpath", "$ORIGIN/../lib", str(target)], timeout=60)
    else:
        warn("patchelf is not available; the binary keeps its development RPATH")
        warn("install patchelf in the environment or on PATH and rerun `ge bundle`")

    copied, missing = _collect_closure(env, info_obj, lib_dir)
    if patchelf and copied:
        # The libraries all sit in lib/ next to each other, so $ORIGIN suffices.
        step("rewriting the RPATH of the bundled libraries to $ORIGIN")
        for library in copied:
            run_capture([patchelf, "--set-rpath", "$ORIGIN", str(library.target)], timeout=60)
    _report(env, destination, target, copied, missing, _rpath_residue(env, copied))
    return destination


def _rewrite_install_names(
    tool: str, env: Environment, info_obj: BinaryInfo, target: Path, bundled: set[str]
) -> None:
    """Point every dependency of *target* that was bundled at @rpath/<name>."""
    paths_by_name: dict[str, list[str]] = {}
    for path in info_obj.needed_paths:
        paths_by_name.setdefault(Path(path).name, []).append(path)
    for filename in info_obj.needed:
        if filename not in bundled:
            continue
        old_paths = paths_by_name.get(filename) or [
            str(env.conda_prefix / "lib" / filename),
            filename,
        ]
        for old in dict.fromkeys(old_paths):
            if old.startswith("@rpath/"):
                continue
            try:
                run_capture(
                    [tool, "-change", old, f"@rpath/{filename}", str(target)],
                    timeout=60,
                    check=False,
                )
            except CommandError:
                pass


def _bundle_macos(env: Environment, binary: Path, destination: Path, info_obj: BinaryInfo) -> Path:
    bin_dir = destination / "bin"
    lib_dir = destination / "lib"
    bin_dir.mkdir(parents=True, exist_ok=True)
    lib_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / binary.name
    _copy_binary(binary, target)

    copied, missing = _collect_closure(env, info_obj, lib_dir)

    install_name_tool = which("install_name_tool")
    otool = which("otool")
    if install_name_tool:
        tool = str(install_name_tool)
        bundled = {library.name for library in copied}
        _rewrite_install_names(tool, env, info_obj, target, bundled)
        for library in copied:
            run_capture([tool, "-id", f"@rpath/{library.name}", str(library.target)], timeout=60)
            _rewrite_install_names(tool, env, library.info, library.target, bundled)
            # Drop build-machine LC_RPATH entries (ignored by older tools) and let
            # the library resolve its siblings even when loaded on its own.
            for old in library.info.rpath:
                if not old.startswith(("@loader_path", "@executable_path", "@rpath")):
                    run_capture(
                        [tool, "-delete_rpath", old, str(library.target)],
                        timeout=60,
                        check=False,
                    )
            run_capture(
                [tool, "-add_rpath", "@loader_path", str(library.target)],
                timeout=60,
                check=False,
            )
        try:
            current = (
                run_capture([str(otool), "-l", str(target)], timeout=60).stdout if otool else ""
            )
        except CommandError:
            current = ""
        if "@loader_path/../lib" not in current:
            run_capture(
                [
                    tool,
                    "-add_rpath",
                    "@loader_path/../lib",
                    str(target),
                ],
                timeout=60,
                check=False,
            )
        codesign = which("codesign")
        if codesign:
            run_capture(
                [str(codesign), "--force", "--sign", "-", str(target)],
                timeout=120,
                check=False,
            )
            for library in copied:
                run_capture(
                    [str(codesign), "--force", "--sign", "-", str(library.target)],
                    timeout=120,
                    check=False,
                )
    else:
        warn("install_name_tool is not available; use 'xcode-select --install'")
    _report(env, destination, target, copied, missing, _rpath_residue(env, copied))
    return destination


def _bundle_windows(
    env: Environment, binary: Path, destination: Path, info_obj: BinaryInfo
) -> Path:
    bin_dir = destination / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / binary.name
    _copy_binary(binary, target)

    # PE has no RPATH: the loader searches the executable's directory, so the
    # whole closure is placed next to it.
    copied, missing = _collect_closure(env, info_obj, bin_dir)
    _report(env, destination, target, copied, missing)
    return destination
