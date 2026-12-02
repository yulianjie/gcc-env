"""Environment creation, metadata, and selection."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .bootstrap import Bootstrap
from .compiler import Toolchain, compiler_specs, default_env_name, discover_toolchain
from .conda import Conda
from .config import Config
from .errors import CommandError, EnvError, GeError, UsageError
from .platforms import Platform
from .util import (
    FileLock,
    info,
    read_json,
    rmtree,
    safe_extract_tar,
    safe_extract_zip,
    step,
    success,
    warn,
    write_json,
)
from .uvtools import Uv

if TYPE_CHECKING:  # pack imports this module; the types are only annotations here
    from .pack import Bundle, PythonBundle

CURRENT_SCHEMA = 1
"""Metadata schema version written to env.json and understood by this ge."""

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WINDOWS_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
_GCC_SPEC_RE = re.compile(r"^(?:latest|\d+(?:\.\d+){0,2})$")
_SYSROOT_RE = re.compile(r"^\d+(?:\.\d+){1,2}$")

# Temporary directories used by the transactional ``create --force``.  ``list()``
# ignores dot-directories, so a half-built environment is never listed.
_STAGING_PREFIX = ".staging-"
_OLD_PREFIX = ".old-"
_TEMP_DIR_RE = re.compile(r"^\.(?P<kind>staging|old)-(?P<name>.+)-(?P<pid>\d+)$")

CondaFactory = Callable[[Config, Path], Conda]
UvFactory = Callable[[Config, Path], Uv]
Discover = Callable[[Path, Platform], Toolchain]


def validate_env_name(name: str) -> str:
    if not _NAME_RE.match(name):
        raise UsageError(
            f"invalid environment name: {name!r}",
            hint="Use letters, digits, '.', '_' and '-', starting with a letter or digit.",
        )
    if name.endswith((".", " ")):
        raise UsageError("environment names cannot end with a dot or space")
    if name.lower() in _WINDOWS_RESERVED:
        raise UsageError(f"{name!r} is a reserved name on Windows")
    return name


def normalize_gcc_spec(value: str) -> str:
    spec = value.strip()
    if spec.startswith("="):
        spec = spec[1:]
    if not _GCC_SPEC_RE.match(spec):
        raise UsageError(
            f"invalid GCC version {value!r}",
            hint="Examples: 13, 13.3, 13.3.0, latest.",
        )
    return spec


def normalize_sysroot(value: str | None, platform: Platform) -> str | None:
    """Validate a sysroot request for *platform*: None off Linux, ``2.17``-style on Linux."""
    if not platform.is_linux:
        if value not in (None, "", "none"):
            raise UsageError(
                "the --sysroot option only applies to Linux",
                hint="macOS and Windows use their native SDK / MinGW sysroot.",
            )
        return None
    if value in (None, "", "none"):
        return None
    if not _SYSROOT_RE.match(str(value)):
        raise UsageError(f"invalid glibc/sysroot version: {value!r}")
    return str(value)


@dataclass
class Environment:
    config: Config
    name: str
    root: Path
    meta: dict

    # -- paths --------------------------------------------------------
    @property
    def conda_prefix(self) -> Path:
        return self.root / "conda"

    @property
    def venv_dir(self) -> Path:
        return self.root / "venv"

    @property
    def meta_path(self) -> Path:
        return self.root / "env.json"

    @property
    def shim_dir(self) -> Path:
        return self.root / "bin"

    def _abs(self, value: str | None) -> Path | None:
        if not value:
            return None
        path = Path(value)
        return path if path.is_absolute() else self.root / path

    @property
    def cc(self) -> Path:
        path = self._abs(self.meta["gcc"]["cc"])
        assert path is not None
        return path

    @property
    def cxx(self) -> Path:
        path = self._abs(self.meta["gcc"]["cxx"])
        assert path is not None
        return path

    @property
    def gcc_version(self) -> str:
        return str(self.meta["gcc"]["version"])

    @property
    def gcc_target(self) -> str:
        return str(self.meta["gcc"].get("target", ""))

    @property
    def requested_gcc(self) -> str:
        return str(self.meta["gcc"].get("requested", ""))

    @property
    def sysroot_version(self) -> str | None:
        value = self.meta.get("sysroot", {}).get("version")
        return str(value) if value else None

    @property
    def sysroot(self) -> Path | None:
        return self._abs(self.meta.get("sysroot", {}).get("path"))

    @property
    def runtime(self) -> str:
        return str(self.meta.get("runtime", self.config.defaults.runtime))

    @property
    def python_enabled(self) -> bool:
        return bool(self.meta.get("python", {}).get("enabled"))

    @property
    def python_path(self) -> Path | None:
        if not self.python_enabled:
            return None
        return Uv.python(self.venv_dir)

    @property
    def python_version(self) -> str | None:
        if not self.python_enabled:
            return None
        value = self.meta.get("python", {}).get("version")
        return str(value) if value else None

    @property
    def tools(self) -> list[str]:
        value = self.meta.get("python", {}).get("tools", [])
        return [str(item) for item in value] if isinstance(value, list) else []

    @property
    def packages(self) -> dict[str, str]:
        value = self.meta.get("conda", {}).get("packages", {})
        return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}

    @property
    def explicit_packages(self) -> tuple[str, ...]:
        """``<url>#<sha256>`` per conda package: the reproducible lock (empty for old env.json)."""
        value = self.meta.get("conda", {}).get("explicit", [])
        return tuple(str(item) for item in value) if isinstance(value, list) else ()

    @property
    def gcc_tools(self) -> dict[str, Path]:
        raw = self.meta.get("gcc", {}).get("tools", {})
        tools: dict[str, Path] = {}
        if isinstance(raw, dict):
            for name, value in raw.items():
                path = self._abs(str(value))
                if path is not None:
                    tools[str(name)] = path
        return tools

    def toolchain(self) -> Toolchain:
        return Toolchain(
            cc=self.cc,
            cxx=self.cxx,
            version=self.gcc_version,
            target=self.gcc_target,
            sysroot=self.sysroot,
        )

    def venv_bin(self) -> Path | None:
        return Uv.bin_dir(self.venv_dir) if self.python_enabled else None

    def ensure_shims(self) -> Path:
        """Expose bare cc/gcc/c++/g++ commands for the active environment."""
        import shlex
        import stat

        self.shim_dir.mkdir(parents=True, exist_ok=True)
        commands = {
            "c": "cc",
            "cc": "cc",
            "gcc": "cc",
            "c++": "c++",
            "g++": "c++",
        }
        for name, kind in commands.items():
            posix = (
                "#!/bin/sh\n"
                "# Generated by gcc-env; delegates to the active toolchain.\n"
                f'exec ge {kind} --env {shlex.quote(self.name)} -- "$@"\n'
            )
            path = self.shim_dir / name
            path.write_text(posix, encoding="utf-8", newline="\n")
            if os.name != "nt":
                path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            if self.config.platform.is_windows:
                batch = (
                    f'@echo off\r\nge {kind} --env "{self.name}" -- %*\r\nexit /b %ERRORLEVEL%\r\n'
                )
                (self.shim_dir / f"{name}.cmd").write_text(batch, encoding="utf-8", newline="")
        return self.shim_dir

    def summary(self) -> dict:
        return {
            "name": self.name,
            "path": str(self.root),
            "platform": self.meta.get("platform"),
            "gcc": self.gcc_version,
            "gcc_requested": self.requested_gcc,
            "target": self.gcc_target,
            "sysroot": self.sysroot_version,
            "runtime": self.runtime,
            "python": self.python_version,
            "tools": self.tools,
            "created_at": self.meta.get("created_at"),
        }

    def to_json(self) -> dict:
        return self.summary()

    def __str__(self) -> str:
        return self.name


def check_meta(name: str, meta: dict) -> None:
    """Reject env.json files this ge cannot use, always with an actionable hint."""
    recreate = f"Recreate it with 'ge create {name} --force'."
    schema = meta.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema < 1:
        raise EnvError(
            f"environment {name!r} has an invalid metadata schema: {schema!r}",
            hint=recreate,
        )
    if schema > CURRENT_SCHEMA:
        raise EnvError(
            f"environment {name!r} was created by a newer ge "
            f"(metadata schema {schema}, this ge understands up to {CURRENT_SCHEMA})",
            hint="Upgrade gcc-env to use it.",
        )
    gcc = meta.get("gcc")
    if not isinstance(gcc, dict):
        raise EnvError(f"environment {name!r} has no compiler metadata in env.json", hint=recreate)
    for key in ("cc", "cxx", "version"):
        value = gcc.get(key)
        if not isinstance(value, str) or not value:
            raise EnvError(
                f"environment {name!r} has no usable gcc.{key} entry in env.json",
                hint=recreate,
            )


def _present(path: Path) -> bool:
    """Like ``Path.exists()`` but also True for dangling symlinks."""
    return path.is_symlink() or path.exists()


def _is_dangling_link(path: Path) -> bool:
    """True for a symlink (or Windows junction) whose target does not exist."""
    if path.exists():
        return False
    if path.is_symlink():
        return True
    return sys.version_info >= (3, 12) and path.is_junction()  # type: ignore[attr-defined]


def _cleanup(path: Path) -> None:
    """Remove a directory tree, downgrading failures to a warning.

    Every rollback and best-effort removal goes through here so that a locked
    file (common on Windows) never hides the exception that triggered it.
    """
    try:
        rmtree(path)
    except OSError as exc:
        warn(f"could not remove {path}: {exc}")


def _sweep_temporary_dirs(envs_dir: Path, name: str) -> None:
    """Handle leftovers of an interrupted ``create NAME --force``.

    Staging directories are unfinished builds and are dropped.  A leftover
    ``.old-*`` directory may hold the user's previous environment, so it is
    reported and left alone.
    """
    try:
        entries = list(envs_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        match = _TEMP_DIR_RE.match(entry.name)
        if match is None or match.group("name") != name:
            continue
        if match.group("kind") == "staging":
            _cleanup(entry)
        else:
            warn(f"an interrupted rebuild of {name!r} left its previous environment at {entry}")


class _Rebuild:
    """Directory bookkeeping for one transactional ``ge create``.

    ``staging`` is ``None`` for a plain create: the environment is built
    directly at ``env_root`` and removed again if anything fails.  With
    ``--force`` the conda prefix is built in ``staging`` and only moved into
    place (:meth:`switch`) once the slow, failure-prone steps have succeeded;
    the previous environment is restored if a later step fails.
    """

    def __init__(self, env_root: Path, staging: Path | None, old: Path | None) -> None:
        self.env_root = env_root
        self.staging = staging
        self.old = old
        self.old_moved = False
        self.switched = False

    @property
    def build_root(self) -> Path:
        """Directory the conda prefix is built in (``staging`` until the switch)."""
        return self.staging if self.staging is not None else self.env_root

    def switch(self) -> None:
        """Move the staged build to ``env_root``, parking the old one at ``old``."""
        if self.staging is None:
            return
        try:
            if self.old is not None:
                self.env_root.rename(self.old)
                self.old_moved = True
            self.staging.rename(self.env_root)
        except OSError as exc:
            raise EnvError(
                f"could not move the environment into place: {exc}",
                hint="Close programs that use the environment and retry.",
            ) from exc
        self.switched = True

    def rollback(self) -> None:
        """Undo whatever was done so far; never raises."""
        if self.switched:
            _cleanup(self.env_root)
        else:
            _cleanup(self.build_root)
        if self.old_moved and _present(self.old):
            try:
                self.old.rename(self.env_root)
            except OSError as exc:
                warn(f"could not restore the previous environment from {self.old}: {exc}")

    def commit(self) -> None:
        """Drop the previous environment once the new one is complete."""
        if self.old is not None and _present(self.old):
            _cleanup(self.old)


@dataclass(frozen=True)
class _CreateOptions:
    """Validated arguments for one :meth:`EnvManager.create` call."""

    name: str
    gcc: str
    sysroot: str | None
    python: str
    tools: tuple[str, ...]
    runtime: str
    with_python: bool
    use: bool
    force: bool


class EnvManager:
    def __init__(
        self,
        config: Config,
        *,
        bootstrap: Bootstrap | None = None,
        conda_factory: CondaFactory | None = None,
        uv_factory: UvFactory | None = None,
        discover: Discover | None = None,
    ) -> None:
        """``bootstrap``, ``conda_factory``, ``uv_factory`` and ``discover`` are
        injection points for tests; when omitted the real implementations are
        used, so ``EnvManager(config)`` behaves exactly as before.
        """
        self.config = config
        self.bootstrap = bootstrap if bootstrap is not None else Bootstrap(config)
        self.conda_factory: CondaFactory = conda_factory or Conda
        self.uv_factory: UvFactory = uv_factory or Uv
        self.discover: Discover = discover or discover_toolchain

    # -- discovery ----------------------------------------------------
    def env_root(self, name: str) -> Path:
        return self.config.env_dir(validate_env_name(name))

    def load(self, name: str) -> Environment:
        root = self.env_root(name)
        if not root.is_dir():
            raise EnvError(
                f"environment not found: {name}",
                hint="Run 'ge list' to see installed environments.",
            )
        meta = read_json(root / "env.json")
        check_meta(name, meta)
        env = Environment(self.config, name, root, meta)
        recorded_platform = meta.get("platform")
        if recorded_platform and recorded_platform != self.config.platform.conda_subdir:
            raise EnvError(
                f"environment {name!r} was created for {recorded_platform}, "
                f"but this is {self.config.platform.conda_subdir}",
                hint="Conda toolchains are platform-specific. Create a separate environment.",
            )
        return env

    def list(self) -> list[Environment]:
        envs: list[Environment] = []
        if not self.config.envs_dir.is_dir():
            return envs
        for root in sorted(self.config.envs_dir.iterdir(), key=lambda p: p.name.lower()):
            if not root.is_dir() or root.name.startswith("."):
                continue
            if not (root / "env.json").is_file():
                continue
            try:
                envs.append(self.load(root.name))
            except GeError as exc:
                warn(f"skipping broken environment directory {root.name}: {exc.message}")
        return envs

    # -- selection ----------------------------------------------------
    def current(self) -> Environment:
        name = ""
        try:
            name = self.config.current_path.read_text(encoding="utf-8").strip()
        except OSError:
            pass
        if name:
            try:
                return self.load(name)
            except UsageError as exc:
                self._discard_selector(self.config.current_path, exc)
            except GeError as exc:
                warn(f"ignoring current environment {name!r}: {exc.message}")
        envs = self.list()
        if len(envs) == 1:
            return envs[0]
        if not envs:
            raise EnvError(
                "no environment selected",
                hint="Run 'ge setup' or 'ge create gcc14 --use'.",
            )
        raise EnvError(
            "no environment selected",
            hint="Run 'ge use NAME' or pass an environment name.",
        )

    def _discard_selector(self, path: Path, exc: GeError) -> None:
        """Drop a ``current``/``active`` file whose content is not a valid name."""
        warn(f"ignoring invalid {path}: {exc.message}")
        try:
            path.unlink()
        except OSError:
            pass

    def use(self, name: str) -> None:
        env = self.load(name)
        self.config.ensure_layout()
        with FileLock(self.config.lock_path):
            self.config.current_path.write_text(env.name + "\n", encoding="utf-8")
        success(f"current environment: {env.name}")

    @property
    def active_lock(self) -> Path:
        """Lock that serialises read-clear-write cycles on ``active``.

        Deliberately not ``config.lock_path``: that lock is held for minutes by
        ``create``, and activating/deactivating must neither wait for a build
        nor make one fail.
        """
        return self.config.root / "active.lock"

    def active_name(self) -> str | None:
        if not _present(self.config.active_path):
            return None  # nothing to validate or clear: do not even create a lock file
        # Re-read under the lock: the unlocked check above may have raced with a
        # concurrent set_active()/clear_active() in another terminal.
        with FileLock(self.active_lock):
            return self._active_name_locked()

    def _active_name_locked(self) -> str | None:
        """Body of :meth:`active_name`; the caller holds ``active_lock``."""
        try:
            name = self.config.active_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not name:
            return None
        try:
            self.load(name)
        except UsageError as exc:
            self._discard_selector(self.config.active_path, exc)
            return None
        except GeError:
            self._unlink_active()
            return None
        return name

    def set_active(self, name: str) -> None:
        env = self.load(name)
        self.config.ensure_layout()
        with FileLock(self.active_lock):
            self.config.active_path.write_text(env.name + "\n", encoding="utf-8")

    def clear_active(self) -> None:
        """Delete ``active`` under ``active_lock``.

        A no-op that touches no disk when ``active`` is absent, so read-only
        commands such as ``ge status`` never create ``GE_ROOT``.
        """
        if not _present(self.config.active_path):
            return
        with FileLock(self.active_lock):
            self._unlink_active()

    def _unlink_active(self) -> None:
        """Remove ``active`` if present; the caller holds ``active_lock``."""
        try:
            self.config.active_path.unlink()
        except OSError:
            pass

    def clear_current(self, name: str) -> None:
        try:
            current = self.config.current_path.read_text(encoding="utf-8").strip()
        except OSError:
            return
        if current == name:
            try:
                self.config.current_path.unlink()
            except OSError:
                pass

    # -- creation -----------------------------------------------------
    def create(
        self,
        name: str | None = None,
        *,
        gcc: str | None = None,
        sysroot: str | None | object = ...,
        python: str | None = None,
        tools: tuple[str, ...] | None = None,
        runtime: str | None = None,
        with_python: bool = True,
        use: bool = False,
        force: bool = False,
    ) -> Environment:
        options = self._validate_options(
            name, gcc, sysroot, python, tools, runtime, with_python, use, force
        )
        self.config.ensure_layout()
        env_root = self.config.env_dir(options.name)
        with FileLock(self.config.lock_path):
            return self._build(env_root, options)

    def _validate_options(
        self,
        name: str | None,
        gcc: str | None,
        sysroot: str | None | object,
        python: str | None,
        tools: tuple[str, ...] | None,
        runtime: str | None,
        with_python: bool,
        use: bool,
        force: bool,
    ) -> _CreateOptions:
        gcc_spec = normalize_gcc_spec(gcc or self.config.defaults.gcc)
        env_name = validate_env_name(name or default_env_name(gcc_spec))
        runtime_value = runtime or self.config.defaults.runtime
        if runtime_value not in {"static", "shared", "bundle"}:
            raise UsageError("runtime must be static, shared, or bundle")
        python_value = python or self.config.defaults.python
        tools_value = tuple(tools) if tools is not None else self.config.defaults.tools

        sysroot_value = self.config.defaults.sysroot if sysroot is ... else sysroot
        sysroot_value = normalize_sysroot(sysroot_value, self.config.platform)

        return _CreateOptions(
            name=env_name,
            gcc=gcc_spec,
            sysroot=str(sysroot_value) if sysroot_value else None,
            python=python_value,
            tools=tools_value,
            runtime=runtime_value,
            with_python=with_python,
            use=use,
            force=force,
        )

    def _build(self, env_root: Path, options: _CreateOptions) -> Environment:
        """Create ``env_root``; transactional when ``options.force`` is set."""
        txn = self._transaction(env_root, options)

        try:
            # Phase 1: the slow, failure-prone steps, still outside env_root.
            conda = self._install_conda(txn.build_root / "conda", options.gcc, options.sysroot)
            toolchain = self._discover(txn.build_root / "conda")
            packages = conda.package_versions(txn.build_root / "conda")
            explicit = self._explicit(conda, txn.build_root / "conda")

            # Switch point: from here on the new environment owns env_root.
            txn.switch()

            # Phase 2: everything with absolute paths baked in is built in place.
            python_info = (
                self._install_python(env_root, options.python, options.tools)
                if options.with_python
                else {"enabled": False}
            )
            env = self._write_meta(
                env_root, txn.build_root, options, toolchain, packages, python_info, explicit
            )
            env.ensure_shims()
        except BaseException:
            txn.rollback()
            raise

        txn.commit()
        self._report(env, options, toolchain, python_info)
        return env

    def _transaction(self, env_root: Path, options: _CreateOptions) -> _Rebuild:
        """Refuse an existing environment without ``force`` and open the build directory.

        Shared by ``create`` and ``import``: with ``force`` the previous
        environment is parked and restored if the build fails
        (see :class:`_Rebuild`).
        """
        envs_dir = self.config.envs_dir
        envs_dir.mkdir(parents=True, exist_ok=True)
        if _is_dangling_link(env_root):
            raise EnvError(
                f"environment path is a dangling symlink: {env_root}",
                hint="Remove it manually.",
            )
        replacing = env_root.exists()
        if replacing and not options.force:
            raise EnvError(
                f"environment {options.name!r} already exists",
                hint=f"Use 'ge create {options.name} --force' to recreate it.",
            )

        staging = old = None
        if options.force:
            _sweep_temporary_dirs(envs_dir, options.name)
            staging = envs_dir / f"{_STAGING_PREFIX}{options.name}-{os.getpid()}"
            if replacing:
                old = envs_dir / f"{_OLD_PREFIX}{options.name}-{os.getpid()}"
                info(
                    f"building the new environment {options.name}; "
                    "the old one is kept until the new one is ready"
                )
        txn = _Rebuild(env_root, staging, old)

        try:
            txn.build_root.mkdir(parents=True)
        except OSError as exc:
            raise EnvError(
                f"could not create directory {txn.build_root}: {exc}",
                hint="Check the permissions of the environments directory.",
            ) from exc
        return txn

    def install_bundle(
        self,
        name: str,
        bundle_dir: Path,
        bundle: Bundle,
        *,
        with_python: bool = True,
        use: bool = False,
        force: bool = False,
    ) -> Environment:
        """Create ``name`` from a verified ``ge pack`` bundle, offline.

        *bundle_dir* holds the extracted ``pkgs/``, ``python/`` and ``wheels/``
        directories and *bundle* the parsed manifest (see :mod:`gcc_env.pack`).
        The conda prefix is installed with ``micromamba create --offline`` from
        the packaged archives, then discovered and recorded exactly like a
        created environment; the venv is built from the bundled interpreter
        and wheels without touching the network.
        """
        env_name = validate_env_name(name)
        options = _CreateOptions(
            name=env_name,
            gcc=normalize_gcc_spec(bundle.gcc),
            sysroot=normalize_sysroot(bundle.sysroot, self.config.platform),
            python=bundle.python.version or self.config.defaults.python,
            tools=tuple(bundle.python.tools),
            runtime=bundle.runtime,
            with_python=with_python,
            use=use,
            force=force,
        )
        self.config.ensure_layout()
        env_root = self.config.env_dir(env_name)
        with FileLock(self.config.lock_path):
            return self._build_from_bundle(env_root, options, bundle, bundle_dir)

    def _build_from_bundle(
        self, env_root: Path, options: _CreateOptions, bundle: Bundle, bundle_dir: Path
    ) -> Environment:
        """The import counterpart of :meth:`_build`, with the same transaction."""
        txn = self._transaction(env_root, options)
        try:
            conda = self.conda_factory(self.config, self.bootstrap.micromamba())
            conda.install_files(
                txn.build_root / "conda",
                [(bundle_dir / "pkgs" / package.fn, package.sha256) for package in bundle.packages],
            )
            toolchain = self._discover(txn.build_root / "conda")
            packages = conda.package_versions(txn.build_root / "conda")
            txn.switch()
            python_info = (
                self._install_python_offline(env_root, bundle_dir, bundle.python)
                if options.with_python and bundle.python.enabled
                else {"enabled": False}
            )
            env = self._write_meta(
                env_root,
                txn.build_root,
                options,
                toolchain,
                packages,
                python_info,
                [package.explicit for package in bundle.packages],
            )
            env.ensure_shims()
        except BaseException:
            txn.rollback()
            raise

        txn.commit()
        self._report(env, options, toolchain, python_info, verb="imported")
        return env

    def _install_python_offline(self, root: Path, bundle_dir: Path, python: PythonBundle) -> dict:
        """Unpack the bundled interpreter under ``root/python`` and build the venv from it."""
        if python.interpreter is None:
            raise EnvError("the bundle enables Python but carries no interpreter")
        uv = self.uv_factory(self.config, self.bootstrap.uv())
        archive = bundle_dir / "python" / python.interpreter.fn
        step("unpacking the bundled Python interpreter")
        if archive.name.lower().endswith(".zip"):
            safe_extract_zip(archive, root)
        else:
            # python-build-standalone archives contain relative symlinks
            # (bin/python -> python3.12); links staying inside the tree are fine.
            safe_extract_tar(archive, root, allow_links=True)
        interpreter = Uv.interpreter(root / "python")
        if not interpreter.exists():
            raise EnvError(
                f"no interpreter found in {archive.name}",
                hint="Pack the bundle again; the interpreter archive is incomplete.",
            )
        venv = root / "venv"
        uv.venv(venv, interpreter, seed=False)
        uv.pip_install_offline(venv, bundle_dir / "wheels", list(python.tools))
        return {
            "enabled": True,
            "requested": python.version,
            "version": uv.python_version(uv.python(venv)),
            "venv": "venv",
            "tools": list(python.tools),
            "uv": uv.version(),
        }

    def _install_conda(self, prefix: Path, gcc: str, sysroot: str | None) -> Conda:
        micromamba = self.bootstrap.micromamba()
        conda = self.conda_factory(self.config, micromamba)
        specs = compiler_specs(self.config.platform, gcc, sysroot)
        conda.create(prefix, specs)
        return conda

    def _discover(self, prefix: Path) -> Toolchain:
        step("discovering compiler...")
        toolchain = self.discover(prefix, self.config.platform)
        info(toolchain.describe())
        return toolchain

    def _explicit(self, conda: Conda, prefix: Path) -> list[str]:
        """Record the exact conda package URLs; a failure here must not cost the build.

        An injected conda wrapper without ``explicit()`` (older duck-typed
        implementations, test doubles) or a micromamba that cannot list is
        reported and yields an empty lock rather than a rollback.
        """
        listing = getattr(conda, "explicit", None)
        if listing is None:
            return []
        step("recording the exact conda package URLs")
        try:
            return list(listing(prefix))
        except CommandError as exc:
            warn(f"could not record the conda package URLs: {exc.message}")
            return []

    def _install_python(self, root: Path, python: str, tools: tuple[str, ...]) -> dict:
        uv_path = self.bootstrap.uv()
        uv = self.uv_factory(self.config, uv_path)
        venv = root / "venv"
        uv.venv(venv, python)
        uv.pip_install(venv, list(tools))
        return {
            "enabled": True,
            "requested": python,
            "version": uv.python_version(uv.python(venv)),
            "venv": "venv",
            "tools": list(tools),
            "uv": uv.version(),
        }

    def _write_meta(
        self,
        env_root: Path,
        build_root: Path,
        options: _CreateOptions,
        toolchain: Toolchain,
        packages: dict[str, str],
        python_info: dict,
        explicit: list[str] | None = None,
    ) -> Environment:
        """Write env.json.  Paths are stored relative to ``build_root`` so that a
        staged build resolves correctly once it has been renamed to ``env_root``.

        ``conda.explicit`` is the reproducible lock (see :meth:`Conda.explicit`);
        it is additive, so ``check_meta`` does not require it in older files.
        """
        sysroot_path = toolchain.sysroot
        meta = {
            "schema": CURRENT_SCHEMA,
            "name": options.name,
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "platform": self.config.platform.conda_subdir,
            "gcc": {
                "requested": options.gcc,
                "version": toolchain.version,
                "target": toolchain.target,
                "cc": _relative(toolchain.cc, build_root),
                "cxx": _relative(toolchain.cxx, build_root),
                "tools": {
                    name: _relative(path, build_root) for name, path in toolchain.tools.items()
                },
            },
            "sysroot": {
                "version": options.sysroot,
                "path": _relative(sysroot_path, build_root) if sysroot_path else None,
            },
            "conda": {
                "packages": packages,
                "channels": list(self.config.channels),
                "explicit": list(explicit) if explicit else [],
            },
            "python": python_info,
            "runtime": options.runtime,
        }
        write_json(env_root / "env.json", meta)
        return Environment(self.config, options.name, env_root, meta)

    def _report(
        self,
        env: Environment,
        options: _CreateOptions,
        toolchain: Toolchain,
        python_info: dict,
        *,
        verb: str = "created",
    ) -> None:
        if options.use:
            self.config.current_path.write_text(env.name + "\n", encoding="utf-8")
        success(
            f"{verb} {env.name}: {toolchain.describe()}"
            + (f", Python {python_info.get('version')}" if options.with_python else "")
        )
        if not options.use:
            info(f'activate it with: eval "$(ge activate {env.name})"')
            info(f"or make it default with: ge use {env.name}")

    # -- removal ------------------------------------------------------
    def remove(self, name: str, *, yes: bool = False) -> None:
        env = self.load(name)
        if not yes:
            stdin = sys.stdin
            if stdin is None or not stdin.isatty():
                raise UsageError(
                    f"refusing to remove environment {env.name!r} in a non-interactive session",
                    hint="Pass --yes to skip the confirmation.",
                )
            from .util import confirm

            if not confirm(f"Remove environment {env.name!r} ({env.root})?"):
                info("cancelled")
                return
        with FileLock(self.config.lock_path):
            rmtree(env.root)
            self.clear_current(env.name)
            if self.active_name() == env.name:
                self.clear_active()
        success(f"removed environment {env.name}")


def _relative(path: Path | None, root: Path) -> str | None:
    if path is None:
        return None
    try:
        return os.path.relpath(path, root).replace(os.sep, "/")
    except ValueError:
        return str(path)
