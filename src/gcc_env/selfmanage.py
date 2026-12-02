"""``ge update`` and ``ge uninstall``: gcc-env managing its own installation.

``ge`` reaches a machine in four ways, each updated and removed differently,
so :func:`detect_install_method` first works out which one is running:

``standalone``
    install.sh / install.ps1: a private CPython under ``~/.ge/standalone``
    -- recognised by the ``install.json`` receipt the installer writes next
    to the runtime -- plus a launcher in ``~/.local/bin``.  ``ge update``
    fetches the release wheel exactly as the installer does, from the
    release's ``SHA256SUMS`` and verified against that digest before anything
    is installed, and installs it into the runtime with pip; ``ge uninstall``
    deletes the runtime and the launcher.
``uv-tool`` / ``pipx``
    ``uv tool install gcc-env`` / ``pipx install gcc-env``: the package lives
    in a tool venv (``sys.prefix``) that ``uv tool upgrade``/``uninstall`` and
    ``pipx upgrade``/``uninstall`` own.
``pip``
    any other Python environment: ``python -m pip install --upgrade``.

The ``GE_WHEEL``, ``GE_WHEEL_URL`` and ``GE_WHEEL_SHA256`` overrides the
installer honours steer the standalone update the same way (local wheel,
mirror).  Windows keeps the files of a running program locked, so a
standalone ``ge`` cannot delete its own interpreter or launcher: such paths
are handed to a detached PowerShell that removes them right after ``ge``
exits (:func:`_schedule_removal`).
"""

from __future__ import annotations

import base64
import importlib.metadata
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .bootstrap import Bootstrap
from .config import Config
from .errors import CommandError, DownloadError, GeError, UsageError
from .shellinit import START, default_profiles
from .shellinit import uninstall as remove_hook
from .util import (
    FileLock,
    check_url_scheme,
    compare_versions,
    download,
    info,
    read_json,
    rmtree,
    run_capture,
    run_stream,
    sha256_file,
    step,
    success,
    warn,
    write_json,
)

RELEASES_URL = "https://github.com/yulianjie/gcc-env/releases"
"""Where releases and their ``SHA256SUMS`` live (the installers' ``$GeReleases``)."""

STANDALONE = "standalone"
UV_TOOL = "uv-tool"
PIPX = "pipx"
PIP = "pip"
SOURCE = "source"

_LABELS = {
    STANDALONE: "standalone installer",
    UV_TOOL: "uv tool",
    PIPX: "pipx",
    PIP: "pip",
    SOURCE: "source checkout",
}

# gcc_env-0.3.3-py3-none-any.whl (the version may carry a pre-release suffix).
_WHEEL_NAME = re.compile(r"^gcc_env-([0-9][A-Za-z0-9.]*)-py3-none-any\.whl$")
# "<sha256>  <filename>" (sha256sum output; shasum adds a "*" after the digest).
_SUMS_LINE = re.compile(r"^\s*([0-9a-fA-F]{64})\s+\*?(\S+)\s*$")
_SHA256 = re.compile(r"[0-9a-f]{64}")

Runner = Callable[..., int]
"""Signature of :func:`gcc_env.util.run_stream`; injectable for tests."""

Fetcher = Callable[..., Path]
"""Signature of :func:`gcc_env.util.download`; injectable for tests."""

_LOCK_HINT = (
    "Windows keeps the files of a running program locked. Run this command again "
    "from a shell in which no ge is running:"
)

# Only defined by CPython on Windows; the value is the Win32 constant.
_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


def _is_windows() -> bool:
    return os.name == "nt"


def _exe() -> str:
    return ".exe" if _is_windows() else ""


def _env(environ: Mapping[str, str], name: str) -> str | None:
    """Environment value without surrounding whitespace, or None when unset/blank."""
    return (environ.get(name) or "").strip() or None


def _same_path(left: Path, right: Path) -> bool:
    def key(path: Path) -> str:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        return os.path.normcase(str(resolved))

    return key(left) == key(right)


def _distribution_version() -> str | None:
    """Version of the gcc-env distribution installed in this interpreter, if any."""
    try:
        return importlib.metadata.version("gcc-env")
    except importlib.metadata.PackageNotFoundError:
        return None


def _launcher_path() -> Path | None:
    """The ``ge`` executable as it was invoked, else the first one on PATH.

    Symlinks are deliberately not resolved: uv tool and pipx put a trampoline
    in their bin directory and the real script in the tool venv, and the
    trampoline is the file to delete.
    """
    argv0 = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if argv0 is not None and argv0.name.lower() in {"ge", "ge.exe"} and argv0.is_file():
        return argv0
    found = shutil.which("ge")
    return Path(found) if found else None


def _describe(command: Sequence[str]) -> str:
    return shlex.join(str(part) for part in command)


# ---------------------------------------------------------------------------
# Install method detection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InstallMethod:
    """How the running ``ge`` was installed and where its files are."""

    kind: str
    python: Path
    standalone_dir: Path | None = None  # standalone: holds install.json and the runtime
    install_dir: Path | None = None  # standalone: directory of the launcher
    env_dir: Path | None = None  # uv-tool / pipx: the tool venv (sys.prefix)

    @property
    def label(self) -> str:
        return _LABELS.get(self.kind, self.kind)

    @property
    def launcher(self) -> Path | None:
        """The ``ge`` launcher this installation put on PATH, if it can be found."""
        if self.kind == STANDALONE:
            return (self.install_dir / f"ge{_exe()}") if self.install_dir else None
        return _launcher_path()


def _standalone_dir_of(python: Path) -> Path | None:
    """The ``standalone/`` directory whose receipt describes *python*, if any.

    The installer puts the receipt next to the runtime directory, so it is
    found by walking up from the interpreter: ``standalone/<runtime>/bin/python3``
    on Unix, ``standalone/<runtime>/python.exe`` on Windows.
    """
    for parent in list(python.parents)[:3]:
        receipt = parent / "install.json"
        if not receipt.is_file():
            continue
        try:
            record = read_json(receipt)
        except GeError:
            continue
        runtime = record.get("python")
        if isinstance(runtime, str) and runtime and (parent / runtime).is_dir():
            return parent
    return None


def _uv_tool_dir(uv: Path | None, environ: Mapping[str, str]) -> Path | None:
    """Where uv keeps tool environments: ``UV_TOOL_DIR`` or ``uv tool dir``."""
    configured = _env(environ, "UV_TOOL_DIR")
    if configured:
        return Path(configured).expanduser()
    if uv is None:
        return None
    try:
        result = run_capture([uv, "tool", "dir"], timeout=30)
    except (GeError, OSError):
        return None
    lines = result.stdout.strip().splitlines()
    return Path(lines[0].strip()) if lines else None


def _pipx_venv_dir(environ: Mapping[str, str]) -> Path:
    """pipx's ``venvs/`` directory (``PIPX_HOME``, else its default)."""
    home = _env(environ, "PIPX_HOME")
    if home:
        return Path(home).expanduser() / "venvs"
    return Path.home() / ".local" / "pipx" / "venvs"


def detect_install_method(
    *,
    python: Path | None = None,
    prefix: Path | None = None,
    uv: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> InstallMethod:
    """Work out how the running ``ge`` was installed.

    *python* and *prefix* default to ``sys.executable`` and ``sys.prefix`` of
    the running interpreter; *uv* is a uv executable to ask for its tool
    directory (``None`` skips the question); *environ* defaults to
    ``os.environ``.
    """
    environ = os.environ if environ is None else environ
    python = Path(python or sys.executable).resolve()
    prefix = Path(prefix or sys.prefix).resolve()

    standalone_dir = _standalone_dir_of(python)
    if standalone_dir is not None:
        record = read_json(standalone_dir / "install.json")
        install_dir = record.get("install_dir")
        return InstallMethod(
            STANDALONE,
            python,
            standalone_dir=standalone_dir,
            install_dir=Path(install_dir).expanduser() if install_dir else None,
        )

    # uv tool and pipx both install the package into a venv named after it.
    if prefix.name == "gcc-env":
        tool_dir = _uv_tool_dir(uv, environ)
        if tool_dir is not None and _same_path(prefix.parent, tool_dir):
            return InstallMethod(UV_TOOL, python, env_dir=prefix)
        if _same_path(prefix, _pipx_venv_dir(environ) / "gcc-env"):
            return InstallMethod(PIPX, python, env_dir=prefix)
        # Without uv at hand (or with a non-default tool directory), fall back
        # to the layout both tools use.
        if prefix.parent.name == "tools" and prefix.parent.parent.name == "uv":
            return InstallMethod(UV_TOOL, python, env_dir=prefix)
        if prefix.parent.name == "venvs" and prefix.parent.parent.name == "pipx":
            return InstallMethod(PIPX, python, env_dir=prefix)

    if _distribution_version() is None:
        return InstallMethod(SOURCE, python)
    return InstallMethod(PIP, python)


# ---------------------------------------------------------------------------
# Release resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Release:
    """The wheel ``ge update`` installs: where it comes from and what it must hash to."""

    version: str
    filename: str
    archive: Path  # the local wheel, or where the download lands
    url: str | None = None  # None: a local wheel named by GE_WHEEL
    sha256: str | None = None


def _release_base(version: str | None) -> str:
    if version is None:
        return f"{RELEASES_URL}/latest/download"
    tag = version if version.startswith("v") else f"v{version}"
    return f"{RELEASES_URL}/download/{tag}"


def _expected_sha256(
    environ: Mapping[str, str], name: str, *, required: bool, what: str
) -> str | None:
    value = _env(environ, name)
    if value is None:
        if required:
            raise DownloadError(f"{what} requires {name} (the digest of the wheel it serves)")
        return None
    value = value.removeprefix("sha256:").lower()
    if not _SHA256.fullmatch(value):
        raise DownloadError(
            f"{name} must be a 64-character hexadecimal digest, got {value!r}",
            hint="It is the SHA-256 of the gcc-env wheel the source provides.",
        )
    return value


def parse_checksums(text: str, version: str | None = None) -> tuple[str, str, str]:
    """(version, filename, sha256) of the gcc-env wheel listed in a ``SHA256SUMS``.

    With *version*, the listed wheel must carry exactly that version, so a tag
    whose release was built from another version is refused instead of
    silently installing something else.
    """
    wanted = version.removeprefix("v") if version else None
    for line in text.splitlines():
        match = _SUMS_LINE.match(line)
        if not match:
            continue
        digest, name = match.groups()
        name = name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        wheel = _WHEEL_NAME.match(name)
        if not wheel:
            continue
        if wanted is not None and wheel.group(1) != wanted:
            raise DownloadError(
                f"the release lists gcc_env {wheel.group(1)}, not {wanted}",
                hint="Pick the release tag that was built from that version.",
            )
        return wheel.group(1), name, digest.lower()
    raise DownloadError(
        "no gcc_env wheel is listed in the release checksums",
        hint=f"The release assets are incomplete; see {RELEASES_URL}.",
    )


def resolve_release(
    config: Config,
    version: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    fetch: Fetcher | None = None,
) -> Release:
    """The wheel ``ge update`` should install for *version* (default: latest).

    Resolution follows the installer: ``GE_WHEEL`` is a local wheel (checked
    against ``GE_WHEEL_SHA256`` when set), ``GE_WHEEL_URL`` is a mirror that
    must come with ``GE_WHEEL_SHA256``, and otherwise the release's
    ``SHA256SUMS`` names the wheel and its digest.  A non-HTTPS URL and a
    malformed or missing checksum are refused before any network access.
    """
    environ = os.environ if environ is None else environ
    fetch = download if fetch is None else fetch
    version = version.strip() if version else None

    local = _env(environ, "GE_WHEEL")
    if local:
        path = Path(local).expanduser()
        if not path.is_file():
            raise DownloadError(f"GE_WHEEL does not exist: {path}")
        wheel = _WHEEL_NAME.match(path.name)
        if not wheel:
            raise DownloadError(
                f"GE_WHEEL must be a gcc-env wheel, got {path.name!r}",
                hint="Wheels are named gcc_env-<version>-py3-none-any.whl.",
            )
        return Release(
            wheel.group(1),
            path.name,
            path,
            None,
            _expected_sha256(environ, "GE_WHEEL_SHA256", required=False, what="GE_WHEEL"),
        )

    url = _env(environ, "GE_WHEEL_URL")
    if url:
        digest = _expected_sha256(environ, "GE_WHEEL_SHA256", required=True, what="GE_WHEEL_URL")
        check_url_scheme(url, "gcc-env wheel")
        name = urlsplit(url).path.rsplit("/", 1)[-1]
        wheel = _WHEEL_NAME.match(name)
        if not wheel:
            raise DownloadError(
                f"GE_WHEEL_URL must point at a gcc-env wheel, got {name!r}",
                hint="Wheels are named gcc_env-<version>-py3-none-any.whl.",
            )
        return Release(wheel.group(1), name, config.downloads_dir / name, url, digest)

    base = _release_base(version)
    try:
        sums = fetch(
            f"{base}/SHA256SUMS",
            config.downloads_dir / "SHA256SUMS",
            "SHA256SUMS",
            timeout=config.download_timeout,
            ssl_verify=config.ssl_verify,
            ca_bundle=config.ca_bundle,
        )
    except DownloadError as exc:
        raise DownloadError(
            f"could not fetch the checksums of {base}: {exc.message}",
            hint=f"Releases are listed at {RELEASES_URL}; pass an existing version "
            "such as 0.3.3, or none for the latest one.",
        ) from exc
    wheel_version, name, digest = parse_checksums(
        sums.read_text(encoding="utf-8", errors="replace"), version
    )
    return Release(wheel_version, name, config.downloads_dir / name, f"{base}/{name}", digest)


def _verify_wheel(archive: Path, expected: str | None, *, delete: bool) -> None:
    actual = sha256_file(archive)
    if expected == actual:
        return
    if delete:
        archive.unlink(missing_ok=True)
    raise DownloadError(
        f"checksum mismatch for {archive.name}: expected {expected}, got {actual}",
        hint="The file is corrupt or was tampered with; "
        + ("download it again." if delete else "update GE_WHEEL_SHA256, or unset it."),
    )


def _fetch_wheel(config: Config, release: Release, fetch: Fetcher) -> Path:
    """Return the verified wheel *release* describes, downloading it when needed."""
    archive = release.archive
    if release.url is None:
        if release.sha256 is None:
            warn(f"{archive.name} is a local file (GE_WHEEL): installing it without a checksum")
        else:
            _verify_wheel(archive, release.sha256, delete=False)
        return archive
    if archive.is_file() and release.sha256 and sha256_file(archive) == release.sha256:
        info(f"{release.filename} cached and verified (sha256 {release.sha256})")
        return archive
    info(f"downloading {release.filename}")
    fetch(
        release.url,
        archive,
        release.filename,
        timeout=config.download_timeout,
        ssl_verify=config.ssl_verify,
        ca_bundle=config.ca_bundle,
    )
    _verify_wheel(archive, release.sha256, delete=True)
    return archive


# ---------------------------------------------------------------------------
# ge update
# ---------------------------------------------------------------------------


def _pip_env() -> dict[str, str]:
    return {**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1"}


def _run(
    command: Sequence[str], *, runner: Runner, hint: str | None = None, pip: bool = False
) -> None:
    """Run *command* through *runner*, attaching *hint* to a failure."""
    try:
        runner([str(part) for part in command], env=_pip_env() if pip else None)
    except CommandError as exc:
        raise CommandError(exc.command, exc.returncode, exc.output, hint=hint) from exc


def _runtime_version(python: Path) -> str:
    result = run_capture(
        [python, "-I", "-c", "import gcc_env; print(gcc_env.__version__)"], timeout=120
    )
    return result.stdout.strip()


def _write_receipt(method: InstallMethod, version: str) -> None:
    if method.standalone_dir is None:
        return
    receipt = method.standalone_dir / "install.json"
    if not receipt.is_file():
        return
    record = read_json(receipt)
    record["version"] = version
    record["installed_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_json(receipt, record)


def _refresh_launcher(method: InstallMethod) -> None:
    """After a standalone update, make the installed launcher match pip's new one.

    pip regenerates ``Scripts/ge.exe`` inside the runtime; the copy in the
    install directory keeps working (its shebang only names the interpreter),
    so it is replaced only when its bytes differ.  A running ``.exe`` cannot be
    overwritten on Windows but may be renamed, which is how it is swapped.
    """
    generated = method.python.parent / "Scripts" / "ge.exe"
    launcher = method.launcher
    if launcher is None or not generated.is_file() or not launcher.is_file():
        return
    if generated.read_bytes() == launcher.read_bytes():
        return
    old = launcher.with_name(launcher.name + ".old")
    try:
        os.replace(launcher, old)
        shutil.copy2(generated, launcher)
    except OSError as exc:
        warn(f"could not refresh the launcher {launcher}: {exc}")
        info("it keeps working; only its bytes differ from the one pip generated")
        return
    if _remove_paths([old])[1]:
        info(f"{old.name} is still in use; it is deleted right after ge exits")
        _schedule_removal([old])


def _update_standalone(
    config: Config, method: InstallMethod, release: Release, *, runner: Runner, fetch: Fetcher
) -> str:
    archive = _fetch_wheel(config, release, fetch)
    step(f"installing {release.filename} into the standalone runtime")
    _run(
        [
            method.python,
            "-I",
            "-m",
            "pip",
            "install",
            "--quiet",
            "--no-index",
            "--no-deps",
            "--force-reinstall",
            "--no-warn-script-location",
            str(archive),
        ],
        runner=runner,
        pip=True,
        hint="Run the installer again to repair the runtime.",
    )
    installed = _runtime_version(method.python)
    if installed != release.version:
        raise DownloadError(
            f"the runtime reports gcc-env {installed} after installing {release.filename}",
            hint="Run the installer again to repair the runtime.",
        )
    if _is_windows():
        _refresh_launcher(method)
    _write_receipt(method, installed)
    return installed


def _locate_uv(config: Config, uv: Path | None) -> Path:
    if uv is None:
        uv = Bootstrap(config).locate("uv")
    if uv is None:
        raise DownloadError(
            "uv was not found, so the uv tool installation cannot be managed",
            hint="Run 'uv tool upgrade gcc-env' (or 'uv tool uninstall gcc-env') yourself.",
        )
    return uv


def _manager_spec(release: Release | None) -> str:
    return "gcc-env" if release is None else f"gcc-env=={release.version}"


def _update_tool(
    config: Config,
    method: InstallMethod,
    release: Release | None,
    *,
    version: str | None,
    force: bool,
    uv: Path | None,
    runner: Runner,
) -> str | None:
    """Upgrade a ``uv tool`` or pipx installation with the tool that owns it."""
    reinstall = version is not None or force
    if method.kind == UV_TOOL:
        uv = _locate_uv(config, uv)
        command = (
            [uv, "tool", "upgrade", "gcc-env"]
            if not reinstall
            else [uv, "tool", "install", "--force", _manager_spec(release)]
        )
    else:
        pipx = shutil.which("pipx")
        if pipx is None:
            raise DownloadError(
                "pipx was not found, so the pipx installation cannot be managed",
                hint="Run 'pipx upgrade gcc-env' (or 'pipx uninstall gcc-env') yourself.",
            )
        command = (
            [pipx, "upgrade", "gcc-env"]
            if not reinstall
            else [pipx, "install", "--force", _manager_spec(release)]
        )
    step(f"running {_describe(command)}")
    hint = f"{_LOCK_HINT} {_describe(command)}" if _is_windows() else None
    _run(command, runner=runner, hint=hint)
    return _result_version(release)


def _result_version(release: Release | None) -> str | None:
    installed = _distribution_version()
    if release is not None and installed is not None and installed != release.version:
        warn(
            f"the package manager finished, but this interpreter still reports gcc-env "
            f"{installed}; is {release.version} published to the index it uses?"
        )
    return installed or (release.version if release else None)


def _update_pip(
    method: InstallMethod, release: Release | None, *, force: bool, runner: Runner
) -> str | None:
    command = [method.python, "-m", "pip", "install", "--upgrade"]
    if force:
        command.append("--force-reinstall")
    command.append(_manager_spec(release))
    step(f"running {_describe(command)}")
    _run(
        command,
        runner=runner,
        pip=True,
        hint="If this is a system Python that refuses pip installs, install gcc-env "
        "with 'uv tool install gcc-env' or 'pipx install gcc-env' instead.",
    )
    return _result_version(release)


def update(
    config: Config,
    *,
    version: str | None = None,
    check: bool = False,
    force: bool = False,
    method: InstallMethod | None = None,
    uv: Path | None = None,
    runner: Runner | None = None,
    fetch: Fetcher | None = None,
) -> dict:
    """Update the gcc-env installation in place; ``check`` only reports.

    Returns ``{"current", "latest", "install_method", "update_available"}``
    plus ``installed`` once an update ran.  The latest release is looked up
    first so an up-to-date installation runs no package manager at all; when
    the lookup itself fails (no GitHub access, say), the package managers
    still get to try, since they resolve releases on their own.
    """
    if method is None:
        method = detect_install_method(uv=uv if uv is not None else Bootstrap(config).locate("uv"))
    if method.kind == SOURCE:
        raise UsageError(
            "this ge runs from a source checkout, so there is nothing to update",
            hint="Update the checkout with git pull instead.",
        )
    runner = run_stream if runner is None else runner
    fetch = download if fetch is None else fetch
    step(f"looking up gcc-env {version}" if version else "checking for the latest gcc-env release")
    try:
        release = resolve_release(config, version, fetch=fetch)
    except DownloadError as exc:
        if check:
            raise
        warn(f"could not look up the release ({exc.message}); letting {method.label} decide")
        release = None

    current = __version__
    different = release is None or release.version != current
    result: dict = {
        "current": current,
        "latest": release.version if release else None,
        "install_method": method.kind,
        "update_available": different,
    }
    if release is not None and not different:
        if not force:
            success(f"gcc-env {current} is up to date ({method.label})")
            return result
        if check:
            return result
        info(f"reinstalling gcc-env {current} ({method.label})")
    elif release is not None and check:
        if compare_versions(release.version, current) > 0:
            info(f"gcc-env {release.version} is available (installed {current}, {method.label})")
        else:
            info(f"gcc-env {release.version} requested, installed {current} ({method.label})")
        return result
    elif release is not None and compare_versions(release.version, current) < 0:
        info(f"downgrading gcc-env {current} -> {release.version} ({method.label})")
    elif release is not None:
        info(f"updating gcc-env {current} -> {release.version} ({method.label})")
    else:
        info(f"upgrading gcc-env {current} with the {method.label}")

    if method.kind == STANDALONE:
        assert release is not None, "a standalone update needs a wheel"
        installed = _update_standalone(config, method, release, runner=runner, fetch=fetch)
    elif method.kind in {UV_TOOL, PIPX}:
        installed = _update_tool(
            config, method, release, version=version, force=force, uv=uv, runner=runner
        )
    else:
        installed = _update_pip(method, release, force=force, runner=runner)
    result["installed"] = installed
    return result


# ---------------------------------------------------------------------------
# ge uninstall
# ---------------------------------------------------------------------------


def remove_shell_hooks(profiles: Sequence[Path] | None = None) -> list[Path]:
    """Remove the gcc-env block from every profile ge knows how to edit.

    *profiles* limits the edit to those files (``ge uninstall --profile``),
    for a hook installed into a non-default profile.
    """
    candidates: list[tuple[str, Path]] = []
    if profiles is not None:
        candidates = [("bash", profile) for profile in profiles]
    else:
        for shell in ("bash", "zsh", "fish", "powershell"):
            try:
                candidates.extend((shell, profile) for profile in default_profiles(shell))
            except GeError:
                continue
    changed: list[Path] = []
    for shell, profile in candidates:
        try:
            if not profile.is_file():
                continue
            if START not in profile.read_text(encoding="utf-8", errors="replace"):
                continue
            remove_hook(shell, profile)
        except (GeError, OSError) as exc:
            warn(f"could not remove the shell integration from {profile}: {exc}")
            continue
        changed.append(profile)
    return changed


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        rmtree(path)
    else:
        path.unlink()


def _remove_paths(paths: Sequence[Path]) -> tuple[list[Path], list[Path]]:
    """Delete *paths* now; return (removed, still present).

    A failure (permissions, a file in use on Windows) is reported and the path
    is returned as still present so the caller can decide what to do with it.
    """
    removed: list[Path] = []
    present: list[Path] = []
    for path in paths:
        if not path.exists() and not path.is_symlink():
            continue
        try:
            _remove_path(path)
        except OSError as exc:
            warn(f"could not remove {path}: {exc}")
            present.append(path)
        else:
            removed.append(path)
    return removed, present


def _uninstall_command(manager: Path) -> list[str]:
    if manager.name.lower().startswith("uv"):
        return [manager, "tool", "uninstall", "gcc-env"]
    return [manager, "uninstall", "gcc-env"]


def _remove_program(
    config: Config, method: InstallMethod, *, uv: Path | None, runner: Runner
) -> tuple[list[Path], list[Path]]:
    """Remove the ``ge`` program itself; return (removed, deferred).

    ``deferred`` holds paths the running ge keeps open on Windows.  They must
    not be deleted piecemeal -- removing the interpreter's ``Lib/`` under a
    running process breaks its lazy imports -- so the whole directory is left
    for :func:`_schedule_removal`.
    """
    if method.kind == STANDALONE:
        targets = [path for path in (method.standalone_dir, method.launcher) if path is not None]
        if _is_windows():
            return [], [path for path in targets if path.exists()]
        return _remove_paths(targets)

    if method.kind in {UV_TOOL, PIPX}:
        try:
            if method.kind == UV_TOOL:
                manager: Path | None = _locate_uv(config, uv)
            else:
                pipx = shutil.which("pipx")
                if pipx is None:
                    raise DownloadError("pipx was not found")
                manager = Path(pipx)
        except DownloadError as exc:
            warn(f"{exc.message}; removing the files directly")
            manager = None
        if manager is not None:
            command = _uninstall_command(manager)
            step(f"running {_describe(command)}")
            try:
                _run(
                    command,
                    runner=runner,
                    hint=f"{_LOCK_HINT} {_describe(command)}" if _is_windows() else None,
                )
            except CommandError as exc:
                warn(f"{_describe(command)} failed ({exc.message}); removing the files directly")
        leftovers = [path for path in (method.env_dir, method.launcher) if path and path.exists()]
        if _is_windows() and leftovers:
            return [], leftovers  # the running launcher and interpreter live here
        return _remove_paths(leftovers)

    # plain pip: the package is uninstalled; the launcher it generated goes with it.
    _run(
        [method.python, "-m", "pip", "uninstall", "-y", "gcc-env"],
        runner=runner,
        pip=True,
        hint="Remove the package by hand: python -m pip uninstall gcc-env",
    )
    if _is_windows():
        # pip moves a launcher it cannot delete aside as "~ge.exe" and leaves it there.
        launcher = method.launcher
        return [], sorted(launcher.parent.glob("~ge*")) if launcher else []
    return [], []


def _purge_root(
    config: Config, *, skip: Sequence[Path] = ()
) -> tuple[list[Path], list[str], list[str]]:
    """Delete everything gcc-env keeps under ``GE_ROOT``; return (removed, kept, leftover).

    Only the entries ge itself creates go, so a ``GE_ROOT`` that holds foreign
    files loses nothing else; such leftovers (and the directory itself) are
    reported instead of being removed.
    """
    root = config.root.resolve()
    for label, path in (
        ("a filesystem root", Path(root.anchor)),
        ("the current directory", Path.cwd()),
        ("the home directory", Path.home()),
    ):
        resolved = path.resolve()
        if root == resolved:
            raise UsageError(
                f"refusing to delete {root}: it is {label}",
                hint="GE_ROOT must name gcc-env's own data directory.",
            )
        if resolved.is_relative_to(root) and resolved != root:
            raise UsageError(
                f"refusing to delete {root}: it contains {label} ({resolved})",
                hint="Point GE_ROOT at gcc-env's own data directory, or change "
                "directory out of it and retry.",
            )
    entries = [
        config.bin_dir,
        config.cache_dir,
        config.envs_dir,
        config.uv_python_dir,
        config.state_dir,
        config.config_path,
        config.current_path,
        config.active_path,
        root / "mamba",  # the default micromamba root, even if configured elsewhere now
        root / "standalone",
    ]
    kept: list[str] = []
    mamba_root = Path(config.mamba_root).resolve() if config.mamba_root else None
    if mamba_root is not None:
        if mamba_root.is_relative_to(root):
            entries.append(Path(config.mamba_root))
        else:
            kept.append(
                f"the micromamba root {config.mamba_root} lies outside GE_ROOT and was kept"
            )
    skipped = {os.path.normcase(str(Path(path).resolve())) for path in skip}
    with FileLock(config.lock_path):
        removed, present = _remove_paths(
            entry for entry in entries if os.path.normcase(str(entry.resolve())) not in skipped
        )
    kept.extend(f"{path} could not be removed" for path in present)
    try:
        root.rmdir()
    except OSError:
        pass
    leftover = sorted(entry.name for entry in root.iterdir()) if root.is_dir() else []
    return removed, kept, leftover


def _powershell() -> Path | None:
    """Windows PowerShell 5.1, which every supported Windows has."""
    system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    builtin = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if builtin.is_file():
        return builtin
    found = shutil.which("powershell")
    return Path(found) if found else None


def _removal_script(paths: Sequence[Path], empty_dirs: Sequence[Path] = ()) -> str:
    """A PowerShell script that deletes *paths* once ge has exited.

    It waits two seconds for ge to exit, tries twice a second apart, and then
    removes *empty_dirs* only if nothing else is left in them
    (``Directory.Delete`` without recursion refuses a non-empty directory).
    """
    targets = ", ".join("'" + str(path).replace("'", "''") + "'" for path in paths)
    empties = ", ".join("'" + str(path).replace("'", "''") + "'" for path in empty_dirs)
    return (
        "Start-Sleep -Seconds 2\n"
        f"$targets = @({targets})\n"
        "foreach ($round in 1..2) {\n"
        "    foreach ($path in $targets) {\n"
        "        Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction SilentlyContinue\n"
        "    }\n"
        "    if ($round -eq 1) { Start-Sleep -Seconds 1 }\n"
        "}\n"
        f"foreach ($directory in @({empties})) {{\n"
        "    try { [System.IO.Directory]::Delete($directory, $false) } catch { }\n"
        "}\n"
    )


def _schedule_removal(paths: Sequence[Path], empty_dirs: Sequence[Path] = ()) -> bool:
    """Hand *paths* to a detached PowerShell that deletes them after ge exits.

    Windows refuses to delete the executable image of a running process (and
    its DLLs), so a standalone ``ge`` cannot remove its own interpreter or the
    launcher it was started from.  The script travels base64-encoded in
    ``-EncodedCommand``, so no quoting rule can mangle a path on its way to
    the helper.  The helper gets a process group of its own (a Ctrl+C in the
    shell must not kill it) but keeps the shell's console: PowerShell 5.1
    exits at once when started with ``DETACHED_PROCESS`` or
    ``-WindowStyle Hidden`` and nothing to attach a window to.
    """
    if not paths:
        return False
    powershell = _powershell()
    if powershell is None:
        warn("powershell.exe was not found; these files must be deleted by hand:")
        for path in paths:
            warn(f"  {path}")
        return False
    encoded = base64.b64encode(_removal_script(paths, empty_dirs).encode("utf-16-le")).decode(
        "ascii"
    )
    try:
        subprocess.Popen(
            [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_NEW_PROCESS_GROUP,
            close_fds=True,
        )
    except OSError as exc:
        warn(f"could not schedule the removal of {paths[0]}: {exc}")
        return False
    return True


def uninstall(
    config: Config,
    *,
    purge: bool = False,
    profile: Path | None = None,
    method: InstallMethod | None = None,
    uv: Path | None = None,
    runner: Runner | None = None,
) -> dict:
    """Remove gcc-env itself, its shell integration and, with ``purge``, ``GE_ROOT``.

    *profile* restricts the hook removal to that file instead of every default
    profile.  Returns ``{"install_method", "removed", "profiles", "deferred",
    "purged", "kept", "leftover"}``; ``deferred`` lists paths Windows deletes
    right after this process exits.
    """
    if method is None:
        method = detect_install_method(uv=uv if uv is not None else Bootstrap(config).locate("uv"))
    if method.kind == SOURCE:
        raise UsageError(
            "this ge runs from a source checkout; there is no installation to remove",
            hint="Delete the checkout (and its virtual environment) by hand.",
        )
    runner = run_stream if runner is None else runner

    step("removing the shell integration")
    profiles = remove_shell_hooks([profile] if profile is not None else None)
    for profile in profiles:
        info(f"removed gcc-env shell integration from {profile}")
    if not profiles:
        info("no shell profile holds the gcc-env hook")

    step(f"uninstalling the {method.label}")
    removed, deferred = _remove_program(config, method, uv=uv, runner=runner)
    for path in removed:
        info(f"removed {path}")

    result: dict = {
        "install_method": method.kind,
        "removed": [str(path) for path in removed],
        "profiles": [str(path) for path in profiles],
        "deferred": [],
        "purged": None,
        "kept": [],
        "leftover": [],
    }
    if purge:
        step(f"removing everything under {config.root}")
        purged, kept, leftover = _purge_root(config, skip=deferred)
        for path in purged:
            info(f"removed {path}")
        result["purged"] = str(config.root)
        result["kept"] = kept
        # A directory still waiting for the Windows helper is not a stray file.
        result["leftover"] = [name for name in leftover if name not in {p.name for p in deferred}]
    if deferred:
        if _schedule_removal(deferred, [config.root] if purge else []):
            result["deferred"] = [str(path) for path in deferred]
            info(
                "Windows keeps the files of a running program locked; "
                "these are deleted right after ge exits:"
            )
            for path in deferred:
                info(f"  {path}")
        else:
            result["kept"].extend(
                f"{path} is still in use; delete it after closing ge" for path in deferred
            )
    return result
