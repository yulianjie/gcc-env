"""Offline bundles: ``ge pack`` gathers everything an environment needs into one
archive and ``ge import`` installs it on another machine without network access.

A bundle is a ``.tar.gz`` (or ``.zip``) holding one directory::

    gcc-14-linux-64/
    ├── bundle.json     # the manifest: target platform, specs, every file + SHA-256
    ├── explicit.txt    # micromamba explicit lock (<url>#<sha256>) for reference
    ├── pkgs/           # conda package archives, exactly as conda-forge serves them
    ├── python/         # the standalone CPython build for the target platform
    ├── wheels/         # cmake/ninja/... wheels for the target platform
    └── engines/        # micromamba and uv archives for the target platform

``ge pack`` resolves the *target* platform's toolchain with ``micromamba
create --dry-run --json --platform`` (or reads the lock of an installed
environment), downloads every archive with its SHA-256 verified, and adds the
Python interpreter, the tool wheels and the bootstrap engines, so that ``ge
import`` needs nothing but ``ge`` itself on the target machine.  Nothing is
extracted while packing: a Windows machine can therefore pack a Linux
toolchain it could never run.

``ge import`` verifies every file against the manifest, installs the engines
into ``~/.ge/bin`` when missing, builds the conda prefix with ``micromamba
create --offline`` from the packaged archives (named as percent-encoded
``file:///`` URLs) and creates the venv from the bundled interpreter and
wheels with ``uv pip install --no-index``.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import tarfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from . import __version__
from .compiler import compiler_specs, default_env_name
from .config import Config, platform_defaults
from .envs import Environment, EnvManager, normalize_gcc_spec, normalize_sysroot, validate_env_name
from .errors import DownloadError, EnvError, UsageError
from .platforms import KNOWN_SUBDIRS, Platform, platform_from_subdir
from .util import (
    download,
    download_hint,
    format_bytes,
    info,
    read_json,
    rmtree,
    safe_extract_tar,
    safe_extract_zip,
    safe_open_tar,
    safe_open_zip,
    sha256_file,
    ssl_context,
    step,
    success,
    warn,
    write_json,
    write_text,
)

BUNDLE_SCHEMA = 1
"""Manifest schema written by ``ge pack`` and understood by this ``ge import``."""

KIND = "gcc-env-bundle"
MANIFEST = "bundle.json"
EXPLICIT = "explicit.txt"
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".zip")
ENGINES = ("micromamba", "uv")
_PYPI = "https://pypi.org"

Fetcher = Callable[[str, Path, "str | None"], Path]
"""``fetch(url, destination, sha256)``: make *destination* hold the archive at *url*."""

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
# Archive file names inside the bundle: conda packages may start with an
# underscore (_openmp_mutex), wheels carry ``+``; path separators, leading
# dots and anything else that could steer the extraction are refused.
_FILENAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._+~-]*$")
_WHEEL_RE = re.compile(
    r"^(?P<dist>[^-]+)-(?P<version>[^-]+)(?:-(?P<build>\d[^-]*))?"
    r"-(?P<py>[^-]+)-(?P<abi>[^-]+)-(?P<plat>[^-]+(?:\.[^-]+)*)\.whl$"
)
_REQUIREMENT_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


@dataclass
class Package:
    """One archive inside the bundle and where it came from."""

    fn: str
    url: str
    sha256: str
    size: int | None = None
    name: str = ""
    version: str = ""
    build: str = ""
    subdir: str = ""

    @classmethod
    def from_record(cls, record: dict) -> Package:
        """From a micromamba solution entry or a conda-meta record."""
        url = str(record.get("url") or "")
        fn = str(record.get("fn") or "")
        if not url or not fn:
            raise EnvError("micromamba listed a package without a URL or file name")
        sha256 = str(record.get("sha256") or "").lower()
        size = record.get("size")
        return cls(
            fn=fn,
            url=url,
            sha256=sha256,
            size=int(size) if isinstance(size, int | float) and size > 0 else None,
            name=str(record.get("name") or ""),
            version=str(record.get("version") or ""),
            build=str(record.get("build") or ""),
            subdir=str(record.get("subdir") or ""),
        )

    @classmethod
    def from_json(cls, data: dict) -> Package:
        if not isinstance(data, dict):
            raise EnvError("bundle.json has a package entry that is not an object")
        fn = str(data.get("fn") or "")
        if not _FILENAME_RE.match(fn):
            raise EnvError(f"bundle.json has an unsafe or missing file name: {fn!r}")
        url = str(data.get("url") or "")
        sha256 = str(data.get("sha256") or "").lower()
        if not url:
            raise EnvError(f"bundle.json package {fn} has no url")
        if sha256 and not _SHA256_RE.fullmatch(sha256):
            raise EnvError(f"bundle.json package {fn} has a malformed sha256")
        return cls(
            fn=fn,
            url=url,
            sha256=sha256,
            size=data.get("size") if isinstance(data.get("size"), int) else None,
            name=str(data.get("name") or ""),
            version=str(data.get("version") or ""),
            build=str(data.get("build") or ""),
            subdir=str(data.get("subdir") or ""),
        )

    def to_json(self) -> dict:
        return {entry.name: getattr(self, entry.name) for entry in fields(self)}

    @property
    def explicit(self) -> str:
        """The ``micromamba list --explicit`` line of this package."""
        return f"{self.url}#{self.sha256}" if self.sha256 else self.url


@dataclass
class PythonBundle:
    """The interpreter and wheels the bundle carries, or ``enabled=False``."""

    enabled: bool
    version: str = ""
    tools: list[str] = field(default_factory=list)
    interpreter: Package | None = None
    wheels: list[Package] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "enabled": self.enabled,
            "version": self.version,
            "tools": list(self.tools),
            "interpreter": self.interpreter.to_json() if self.interpreter else None,
            "wheels": [wheel.to_json() for wheel in self.wheels],
        }

    @classmethod
    def from_json(cls, data: object) -> PythonBundle:
        if not isinstance(data, dict):
            raise EnvError("bundle.json has no python section")
        interpreter = data.get("interpreter")
        if interpreter is not None and not isinstance(interpreter, dict):
            raise EnvError("bundle.json python.interpreter is not an object")
        wheels = data.get("wheels") or []
        if not isinstance(wheels, list):
            raise EnvError("bundle.json python.wheels is not a list")
        tools = data.get("tools") or []
        if not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
            raise EnvError("bundle.json python.tools is not a list of names")
        return cls(
            enabled=bool(data.get("enabled")),
            version=str(data.get("version") or ""),
            tools=[str(tool) for tool in tools],
            interpreter=Package.from_json(interpreter) if interpreter else None,
            wheels=[Package.from_json(wheel) for wheel in wheels],
        )

    @property
    def files(self) -> list[tuple[str, Package]]:
        """``(directory, package)`` for every interpreter/wheel archive."""
        items: list[tuple[str, Package]] = []
        if self.interpreter is not None:
            items.append(("python", self.interpreter))
        items.extend(("wheels", wheel) for wheel in self.wheels)
        return items


@dataclass
class Bundle:
    """The parsed ``bundle.json``: what to install and where every file came from."""

    name: str
    platform: str
    gcc: str
    sysroot: str | None
    runtime: str
    channels: list[str]
    packages: list[Package]
    python: PythonBundle
    engines: dict[str, Package]
    created_at: str = ""
    ge_version: str = ""

    def to_json(self) -> dict:
        return {
            "schema": BUNDLE_SCHEMA,
            "kind": KIND,
            "ge_version": self.ge_version,
            "created_at": self.created_at,
            "name": self.name,
            "platform": self.platform,
            "gcc": self.gcc,
            "sysroot": self.sysroot,
            "runtime": self.runtime,
            "channels": list(self.channels),
            "packages": [package.to_json() for package in self.packages],
            "python": self.python.to_json(),
            "engines": {tool: package.to_json() for tool, package in self.engines.items()},
        }

    @classmethod
    def from_json(cls, data: dict) -> Bundle:
        if data.get("kind") != KIND:
            raise EnvError(
                f"not a gcc-env bundle (kind {data.get('kind')!r})",
                hint="Use an archive written by 'ge pack'.",
            )
        schema = data.get("schema")
        if isinstance(schema, bool) or not isinstance(schema, int) or schema < 1:
            raise EnvError(f"bundle has an invalid schema: {schema!r}")
        if schema > BUNDLE_SCHEMA:
            newer = (
                f"bundle was written by a newer ge (schema {schema}, this ge reads {BUNDLE_SCHEMA})"
            )
            raise EnvError(newer, hint="Upgrade gcc-env to import it.")
        try:
            name = validate_env_name(str(data.get("name") or ""))
            gcc = normalize_gcc_spec(str(data.get("gcc") or ""))
        except UsageError as exc:
            raise EnvError(f"invalid bundle: {exc.message}", hint=exc.hint) from exc
        platform = str(data.get("platform") or "")
        if platform not in KNOWN_SUBDIRS:
            raise EnvError(f"invalid bundle: unknown platform {platform!r}")
        runtime = str(data.get("runtime") or "")
        if runtime not in {"static", "shared", "bundle"}:
            raise EnvError("invalid bundle: runtime must be static, shared, or bundle")
        raw_packages = data.get("packages")
        if not isinstance(raw_packages, list) or not raw_packages:
            raise EnvError("invalid bundle: it lists no conda packages")
        raw_engines = data.get("engines") or {}
        if not isinstance(raw_engines, dict):
            raise EnvError("invalid bundle: engines is not an object")
        channels = data.get("channels") or ["conda-forge"]
        if not isinstance(channels, list):
            raise EnvError("invalid bundle: channels is not a list")
        sysroot = data.get("sysroot")
        return cls(
            name=name,
            platform=platform,
            gcc=gcc,
            sysroot=str(sysroot) if sysroot else None,
            runtime=runtime,
            channels=[str(channel) for channel in channels],
            packages=[Package.from_json(entry) for entry in raw_packages],
            python=PythonBundle.from_json(data.get("python")),
            engines={str(tool): Package.from_json(entry) for tool, entry in raw_engines.items()},
            created_at=str(data.get("created_at") or ""),
            ge_version=str(data.get("ge_version") or ""),
        )

    @property
    def files(self) -> list[tuple[str, Package]]:
        """``(directory, package)`` for every archive the bundle must hold."""
        items = [("pkgs", package) for package in self.packages]
        items.extend(self.python.files)
        items.extend(("engines", package) for package in self.engines.values())
        return items

    @property
    def label(self) -> str:
        return f"{self.name} ({self.platform})"


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def fetch_verified(url: str, destination: Path, sha256: str | None, *, config: Config) -> Path:
    """Download *url* to *destination* unless a matching copy is already there.

    A digest mismatch deletes the file and raises, so a truncated or tampered
    archive never reaches the bundle.
    """
    if destination.is_file() and sha256 and sha256_file(destination) == sha256:
        return destination
    download(
        url,
        destination,
        label=destination.name,
        timeout=config.download_timeout,
        ssl_verify=config.ssl_verify,
        ca_bundle=config.ca_bundle,
    )
    actual = sha256_file(destination)
    if sha256 and actual != sha256:
        destination.unlink(missing_ok=True)
        raise DownloadError(
            f"checksum mismatch for {destination.name}: expected {sha256}, got {actual}",
            hint=f"The archive served by {url} is corrupt or was tampered with; "
            "run 'ge pack' again.",
        )
    return destination


def _fetch_json(url: str, *, config: Config) -> dict:
    headers = {"User-Agent": f"gcc-env/{__version__}", "Accept": "application/json"}
    request = Request(url, headers=headers)
    try:
        context = ssl_context(verify=config.ssl_verify, ca_bundle=config.ca_bundle)
    except (OSError, ValueError) as exc:
        raise DownloadError(
            f"cannot load the CA bundle {config.ca_bundle}: {exc}",
            hint="GE_CA_BUNDLE must be a PEM file with the CA certificates to trust.",
        ) from exc
    try:
        with urlopen(request, timeout=config.download_timeout, context=context) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise DownloadError(
            f"failed to fetch {url}: {exc}",
            hint=download_hint(
                exc,
                ssl_verify=config.ssl_verify,
                hint="Check your network connection, or pass --no-python to skip the "
                "Python tooling.",
            ),
        ) from exc
    if not isinstance(data, dict):
        raise DownloadError(f"{url} did not return a JSON object")
    return data


# ---------------------------------------------------------------------------
# Wheels
# ---------------------------------------------------------------------------


def _python_minor(version: str) -> int:
    parts = version.split(".")
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 12


def _platform_tag_score(tag: str, platform: Platform) -> tuple[int, int, int] | None:
    """Lower runs on more machines: native < manylinux (by glibc) < any."""
    tag = tag.lower()
    arch = platform.machine
    if tag == "any":
        return (9, 0, 0)
    if platform.is_linux:
        match = re.fullmatch(r"manylinux_2_(\d+)_(\w+)", tag)
        if match and match.group(2) == arch:
            return (1, int(match.group(1)), 0)
        legacy = {"manylinux2014": 17, "manylinux2010": 10, "manylinux1": 5}
        if tag in {f"{name}_{arch}" for name in legacy}:
            return (2, legacy[tag.removesuffix(f"_{arch}")], 0)
        if tag == f"linux_{arch}":
            return (0, 0, 0)
    elif platform.is_macos:
        match = re.fullmatch(r"macosx_(\d+)_(\d+)_(\w+)", tag)
        if match and match.group(3) in {arch, "universal2"}:
            return (1, int(match.group(1)), int(match.group(2)))
    elif platform.is_windows and tag == "win_amd64" and arch == "x86_64":
        return (0, 0, 0)
    return None


def _python_tag_ok(tag: str, abi: str, minor: int) -> bool:
    """Whether a wheel's python/abi tag combination is satisfied by CPython 3.<minor>."""
    if tag == "py3":
        return abi == "none"
    family, number = tag[:3], tag[3:]
    if not number.isdigit():
        return False
    level = int(number)
    if family == "py3":
        return abi == "none" and level <= minor
    if family == "cp3":
        if level == minor:
            return abi in {f"cp3{level}", "none"}
        return level <= minor and abi == "abi3"
    return False


def wheel_score(
    filename: str, platform: Platform, python_version: str
) -> tuple[int, int, int] | None:
    """Sort key of wheel *filename* for *platform* (lower is better), or None.

    Pure (``py3``) wheels and ABI-specific ``cp3N``/``abi3`` wheels accepted by
    the bundled interpreter qualify; the best platform tag of the filename
    decides, so ``manylinux_2_17_x86_64.manylinux2014_x86_64`` is ranked by
    its glibc 2.17 tag.
    """
    match = _WHEEL_RE.match(filename)
    if match is None:
        return None
    minor = _python_minor(python_version)
    abi = match.group("abi")
    tags = match.group("py").split(".")
    if not any(_python_tag_ok(tag, abi, minor) for tag in tags):
        return None
    best: tuple[int, int, int] | None = None
    for tag in match.group("plat").split("."):
        score = _platform_tag_score(tag, platform)
        if score is not None and (best is None or score < best):
            best = score
    return best


def pypi_wheel(
    name: str, version: str, platform: Platform, python_version: str, *, config: Config
) -> Package:
    """The PyPI wheel of ``name==version`` that runs on *platform*.

    uv resolved the version (``Uv.resolve_tools``); the wheel file is picked
    here through PyPI's JSON API because uv only reports versions, not files.
    """
    data = _fetch_json(f"{_PYPI}/pypi/{name}/{version}/json", config=config)
    best: tuple[tuple[int, int, int], dict] | None = None
    for entry in data.get("urls") or []:
        if not isinstance(entry, dict) or entry.get("packagetype") != "bdist_wheel":
            continue
        filename = str(entry.get("filename") or "")
        score = wheel_score(filename, platform, python_version)
        if score is not None and (best is None or score < best[0]):
            best = (score, entry)
    if best is None:
        raise EnvError(
            f"no wheel for {name}=={version} on {platform.label}",
            hint="An offline import cannot build a source distribution; drop the tool "
            "with --tools or pass --no-python.",
        )
    entry = best[1]
    digests = entry.get("digests") or {}
    size = entry.get("size")
    return Package(
        fn=str(entry["filename"]),
        url=str(entry["url"]),
        sha256=str(digests.get("sha256") or ""),
        size=int(size) if isinstance(size, int) else None,
        name=name,
        version=version,
        subdir=platform.conda_subdir,
    )


# ---------------------------------------------------------------------------
# Packing
# ---------------------------------------------------------------------------


@dataclass
class _Plan:
    """What one ``ge pack`` run bundles."""

    name: str
    platform: Platform
    gcc: str
    sysroot: str | None
    runtime: str
    python: str
    tools: tuple[str, ...]
    with_python: bool
    installed: Environment | None = None  # set: pack this environment as-is


def _plan(
    config: Config,
    manager: EnvManager,
    *,
    env_name: str | None,
    platform: str | None,
    name: str | None,
    gcc: str | None,
    sysroot: str | None | object,
    python: str | None,
    tools: tuple[str, ...] | None,
    runtime: str | None,
    with_python: bool,
) -> _Plan:
    target = platform_from_subdir(platform) if platform else config.platform
    if env_name is not None:
        env = manager.load(env_name)
        recorded = str(env.meta.get("platform") or target.conda_subdir)
        if recorded != target.conda_subdir:
            raise UsageError(
                f"{env_name} was created for {recorded}, not {target.conda_subdir}",
                hint="An installed environment can only be packed for its own platform. "
                "Omit NAME and pass --gcc to resolve a new environment for another one.",
            )
        changed = [
            flag
            for flag, value in (
                ("--gcc", gcc),
                ("--sysroot", sysroot if sysroot is not ... else None),
                ("--python", python),
                ("--tools", tools),
                ("--runtime", runtime),
            )
            if value is not None
        ]
        if changed:
            raise UsageError(
                f"{', '.join(changed)} cannot change an installed environment",
                hint="Omit NAME to resolve a new environment with those options.",
            )
        if name is not None and name != env.name:
            raise UsageError("--name cannot rename an installed environment")
        return _Plan(
            name=env.name,
            platform=target,
            gcc=env.requested_gcc or env.gcc_version,
            sysroot=env.sysroot_version,
            runtime=env.runtime,
            python=env.python_version or config.defaults.python,
            tools=tuple(env.tools),
            with_python=with_python and env.python_enabled,
            installed=env,
        )

    # For this machine `ge pack` resolves what `ge create` would: the user's
    # configured defaults.  For another platform those (written for this
    # machine) do not apply, so the target's built-in defaults stand in.
    defaults = config.defaults if target == config.platform else platform_defaults(target)
    gcc_spec = normalize_gcc_spec(gcc or defaults.gcc)
    runtime_value = runtime or config.defaults.runtime
    if runtime_value not in {"static", "shared", "bundle"}:
        raise UsageError("runtime must be static, shared, or bundle")
    sysroot_value = defaults.sysroot if sysroot is ... else sysroot
    return _Plan(
        name=validate_env_name(name or default_env_name(gcc_spec)),
        platform=target,
        gcc=gcc_spec,
        sysroot=normalize_sysroot(sysroot_value, target),
        runtime=runtime_value,
        python=python or config.defaults.python,
        tools=tuple(tools) if tools is not None else tuple(config.defaults.tools),
        with_python=with_python,
    )


def output_path(output: Path | None, name: str, subdir: str, *, force: bool) -> Path:
    """Where the archive goes: ``-o`` wins (a directory receives the default
    name), otherwise ``./<name>-<subdir>.tar.gz``; an existing file needs ``force``."""
    default = f"{name}-{subdir}.tar.gz"
    if output is None:
        destination = Path.cwd() / default
    elif output.is_dir():
        destination = output / default
    elif output.name.lower().endswith(ARCHIVE_SUFFIXES):
        destination = output
    else:
        destination = output.with_name(output.name + ".tar.gz")
    if destination.exists() and not force:
        raise EnvError(
            f"output already exists: {destination}",
            hint="Pass --force to overwrite it.",
        )
    return destination


def _stage(
    fetcher: Fetcher, package: Package, destination: Path, cached: list[Path] | None = None
) -> bool:
    """Put the archive at *destination*; True when a verified cached copy was reused."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    for candidate in cached or []:
        if package.sha256 and candidate.is_file() and sha256_file(candidate) == package.sha256:
            shutil.copyfile(candidate, destination)
            return True
    fetcher(package.url, destination, package.sha256 or None)
    return False


def _cache_candidates(config: Config, package: Package, record: dict) -> list[Path]:
    """Where micromamba may keep the tarball of a conda-meta *record*.

    micromamba 2 mirrors the URL under ``pkgs/<scheme>/<host>/<path>/`` and
    records that path; micromamba 1 stored ``pkgs/<fn>``.  Either way the
    digest decides whether a copy is reused.
    """
    candidates: list[str] = []
    tarball = record.get("package_tarball_full_path")
    if isinstance(tarball, str) and tarball:
        candidates.append(tarball)
    pkgs = Path(config.mamba_root or config.root / "mamba") / "pkgs"
    candidates.append(str(pkgs / package.fn))
    parts = urlsplit(package.url)
    if parts.scheme and parts.netloc:
        candidates.append(str(pkgs / parts.scheme / parts.netloc / unquote(parts.path).lstrip("/")))
    seen: list[Path] = []
    for candidate in candidates:
        path = Path(candidate)
        if path not in seen:
            seen.append(path)
    return seen


def _resolve_packages(
    config: Config, manager: EnvManager, plan: _Plan, work: Path
) -> tuple[list[Package], dict[str, dict]]:
    """The conda packages to bundle, with their conda-meta records when known.

    An installed environment is packed from its own lock (``conda-meta``);
    otherwise micromamba solves the toolchain for the target platform in a
    dry run, which installs nothing here.
    """
    conda = manager.conda_factory(config, manager.bootstrap.micromamba())
    if plan.installed is not None:
        records = conda.lock_records(plan.installed.conda_prefix)
        if not records:
            raise EnvError(
                f"{plan.installed.name} has no conda-meta records to pack",
                hint="Recreate it with 'ge create NAME --force'.",
            )
        return [Package.from_record(record) for record in records], {
            str(record.get("fn")): record for record in records
        }
    specs = compiler_specs(plan.platform, plan.gcc, plan.sysroot)
    foreign = None if plan.platform == config.platform else plan.platform
    records = conda.solve(work / "conda", specs, platform=foreign)
    return [Package.from_record(record) for record in records], {}


def _pack_python(
    config: Config, manager: EnvManager, plan: _Plan, bundle_dir: Path, fetcher: Fetcher
) -> PythonBundle:
    """Interpreter + tool wheels for the target platform."""
    if not plan.with_python:
        return PythonBundle(enabled=False)
    uv = manager.uv_factory(config, manager.bootstrap.uv())
    url, key, version = uv.python_download(plan.platform, plan.python)
    suffix = ".zip" if urlsplit(url).path.lower().endswith(".zip") else ".tar.gz"
    interpreter = Package(
        fn=f"python-{key}{suffix}",
        url=url,
        sha256="",  # uv's manifest is not exposed; the digest is recorded below
        name="cpython",
        version=version,
        build=key,
        subdir=plan.platform.conda_subdir,
    )
    step(f"fetching Python {version} for {plan.platform.label}")
    path = fetcher(url, bundle_dir / "python" / interpreter.fn, None)
    interpreter.sha256 = sha256_file(path)
    interpreter.size = path.stat().st_size

    wheels: list[Package] = []
    tools = list(plan.tools)
    # The requested spec (``3.12``), not the exact patch release: an exact
    # --python-version would make uv download that interpreter for *this*
    # machine, which the resolution does not need.
    versions = uv.resolve_tools(plan.platform, plan.python, tools) if tools else {}
    for tool in tools:
        match = _REQUIREMENT_NAME_RE.match(tool)
        base = match.group(1) if match else tool
        resolved = versions.get(base.lower())
        if not resolved:
            raise EnvError(f"uv did not resolve {tool!r}", hint="Check the --tools value.")
        wheel = pypi_wheel(base, resolved, plan.platform, version, config=config)
        step(f"fetching wheel {wheel.fn}")
        path = fetcher(wheel.url, bundle_dir / "wheels" / wheel.fn, wheel.sha256 or None)
        if not wheel.sha256:
            wheel.sha256 = sha256_file(path)
        wheel.size = path.stat().st_size
        wheels.append(wheel)
    return PythonBundle(
        enabled=True, version=plan.python, tools=tools, interpreter=interpreter, wheels=wheels
    )


def _pack_engines(
    config: Config, manager: EnvManager, plan: _Plan, bundle_dir: Path, fetcher: Fetcher
) -> dict[str, Package]:
    """micromamba and uv for the target platform, checked against the pinned digests."""
    boot = manager.bootstrap
    engines: dict[str, Package] = {}
    for tool in ENGINES:
        download_plan = boot.plan(tool, plan.platform)
        name = download_plan.archive.name
        package = Package(
            fn=name,
            url=download_plan.url,
            sha256=download_plan.sha256 or "",
            name=tool,
            version=download_plan.version,
            subdir=plan.platform.conda_subdir,
        )
        path = fetcher(download_plan.url, bundle_dir / "engines" / name, package.sha256 or None)
        if not package.sha256:
            warn(
                f"no pinned checksum for {tool} on {plan.platform.label}; "
                "the downloaded digest was recorded instead"
            )
            package.sha256 = sha256_file(path)
        package.size = path.stat().st_size
        engines[tool] = package
    return engines


def write_archive(destination: Path, root: Path, top: str) -> None:
    """Archive ``root/top`` into *destination*: zip by suffix, ``.tar.gz`` otherwise.

    The package archives are already compressed, so gzip runs at its lowest
    level; the file is written to ``<name>.part`` and renamed when complete.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_name(destination.name + ".part")
    try:
        if destination.name.lower().endswith(".zip"):
            with zipfile.ZipFile(
                temp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
            ) as zf:
                for path in sorted((root / top).rglob("*")):
                    if path.is_file():
                        zf.write(path, path.relative_to(root).as_posix())
        else:
            with tarfile.open(temp, "w:gz", compresslevel=1) as tar:
                tar.add(root / top, arcname=top)
        os.replace(temp, destination)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def pack(
    config: Config,
    manager: EnvManager,
    *,
    name: str | None = None,
    output: Path | None = None,
    platform: str | None = None,
    bundle_name: str | None = None,
    gcc: str | None = None,
    sysroot: str | None | object = ...,
    python: str | None = None,
    tools: tuple[str, ...] | None = None,
    runtime: str | None = None,
    with_python: bool = True,
    with_engines: bool = True,
    force: bool = False,
    fetcher: Fetcher | None = None,
) -> Path:
    """Download everything *name* (or a new ``--gcc`` environment) needs for
    *platform* into one archive and return its path.

    Nothing is installed or extracted on this machine; ``name`` names an
    installed environment, which is then packed from its own lock, reusing the
    package cache.  ``fetcher`` is an injection point for tests.
    """
    plan = _plan(
        config,
        manager,
        env_name=name,
        platform=platform,
        name=bundle_name,
        gcc=gcc,
        sysroot=sysroot,
        python=python,
        tools=tools,
        runtime=runtime,
        with_python=with_python,
    )
    destination = output_path(output, plan.name, plan.platform.conda_subdir, force=force)
    fetch = fetcher or (lambda url, path, digest: fetch_verified(url, path, digest, config=config))
    config.ensure_layout()
    staging = config.cache_dir / f"pack-{os.getpid()}"
    rmtree(staging)
    bundle_dir = staging / f"{plan.name}-{plan.platform.conda_subdir}"
    try:
        packages, records = _resolve_packages(config, manager, plan, bundle_dir)
        step(f"fetching {len(packages)} conda packages for {plan.platform.label}")
        reused = 0
        for package in packages:
            record = records.get(package.fn)
            cached = _cache_candidates(config, package, record) if record else None
            path = bundle_dir / "pkgs" / package.fn
            if _stage(fetch, package, path, cached):
                reused += 1
            if not package.sha256:
                package.sha256 = sha256_file(path)
            package.size = path.stat().st_size
        if reused:
            info(f"{reused} of {len(packages)} packages reused from the package cache")
        python_bundle = _pack_python(config, manager, plan, bundle_dir, fetch)
        engines = _pack_engines(config, manager, plan, bundle_dir, fetch) if with_engines else {}
        bundle = Bundle(
            name=plan.name,
            platform=plan.platform.conda_subdir,
            gcc=plan.gcc,
            sysroot=plan.sysroot,
            runtime=plan.runtime,
            channels=list(config.channels),
            packages=packages,
            python=python_bundle,
            engines=engines,
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
            ge_version=__version__,
        )
        write_json(bundle_dir / MANIFEST, bundle.to_json())
        write_text(
            bundle_dir / EXPLICIT,
            "\n".join(["@EXPLICIT", *(package.explicit for package in packages)]) + "\n",
        )
        step(f"writing {destination.name}")
        write_archive(destination, staging, bundle_dir.name)
    finally:
        rmtree(staging)
    _report_pack(bundle, destination)
    return destination


def _report_pack(bundle: Bundle, destination: Path) -> None:
    size = sum(package.size or 0 for _directory, package in bundle.files)
    details = [f"{len(bundle.packages)} conda packages"]
    if bundle.python.enabled:
        version = bundle.python.interpreter.version if bundle.python.interpreter else "?"
        details.append(f"Python {version} + {len(bundle.python.wheels)} wheel(s)")
    if bundle.engines:
        details.append("micromamba + uv" if len(bundle.engines) == 2 else ", ".join(bundle.engines))
    success(
        f"packed {bundle.label} for offline import: {', '.join(details)} ({format_bytes(size)})"
    )
    info(f"archive: {destination}")
    info(f"on the target machine: ge import {destination.name}")


# ---------------------------------------------------------------------------
# Importing
# ---------------------------------------------------------------------------


def _not_readable(source: Path, exc: BaseException) -> EnvError:
    return EnvError(
        f"{source} is not a readable bundle archive: {exc}",
        hint="Use an archive written by 'ge pack'; re-copy it if it was truncated.",
    )


def read_manifest(source: Path) -> Bundle:
    """Parse ``bundle.json`` from *source* without extracting the archives.

    Lets ``ge import`` refuse a bundle for another platform before writing
    anything; *source* may be an archive or a directory holding one.
    """
    if source.is_dir():
        return Bundle.from_json(read_json(_bundle_root(source, source) / MANIFEST))
    if not source.is_file():
        raise EnvError(f"bundle not found: {source}", hint="Pass an archive written by 'ge pack'.")
    try:
        if source.name.lower().endswith(".zip"):
            with safe_open_zip(source) as zf:
                names = [
                    name
                    for name in zf.namelist()
                    if name == MANIFEST or name.endswith("/" + MANIFEST)
                ]
                if not names:
                    raise EnvError(f"{source} has no {MANIFEST}")
                data = json.loads(zf.read(names[0]))
        else:
            with safe_open_tar(source) as tar:
                data = None
                # The manifest is the first member ge writes, so this stops
                # after a few KiB even for a gzip stream.
                for member in tar:
                    if member.name == MANIFEST or member.name.endswith("/" + MANIFEST):
                        handle = tar.extractfile(member)
                        data = json.loads(handle.read() if handle else b"")
                        break
                if data is None:
                    raise EnvError(f"{source} has no {MANIFEST}")
    except (
        DownloadError,
        tarfile.TarError,
        zipfile.BadZipFile,
        OSError,
        EOFError,
        ValueError,
    ) as exc:
        raise _not_readable(source, exc) from exc
    return Bundle.from_json(data)


def extract_bundle(source: Path, destination: Path) -> Path:
    """Extract *source* under *destination* and return the directory holding
    ``bundle.json``.

    *source* is an archive, or a directory that already holds one (either the
    bundle directory itself or the directory an archive was unpacked into).
    """
    if source.is_dir():
        return _bundle_root(source, source)
    if not source.is_file():
        raise EnvError(f"bundle not found: {source}", hint="Pass an archive written by 'ge pack'.")
    destination.mkdir(parents=True, exist_ok=True)
    try:
        if source.name.lower().endswith(".zip"):
            safe_extract_zip(source, destination)
        else:
            safe_extract_tar(source, destination)
    except DownloadError as exc:
        raise _not_readable(source, exc) from exc
    return _bundle_root(destination, source)


def open_bundle(source: Path, destination: Path) -> tuple[Bundle, Path]:
    """Extract *source*, parse the manifest and verify every file's SHA-256.

    Returns the bundle and the directory holding ``bundle.json``.
    """
    root = extract_bundle(source, destination)
    bundle = Bundle.from_json(read_json(root / MANIFEST))
    verify_files(bundle, root)
    return bundle, root


def _bundle_root(destination: Path, source: Path) -> Path:
    if (destination / MANIFEST).is_file():
        return destination
    children = [child for child in destination.iterdir() if child.is_dir()]
    if len(children) == 1 and (children[0] / MANIFEST).is_file():
        return children[0]
    raise EnvError(
        f"{source} is not a gcc-env bundle (no {MANIFEST})",
        hint="Use an archive written by 'ge pack'.",
    )


def verify_files(bundle: Bundle, root: Path) -> None:
    """Check that every archive the manifest lists is present with its digest.

    Digests the manifest leaves empty are filled in from the file, so the
    import still records them in ``env.json``.
    """
    files = bundle.files
    step(f"verifying {len(files)} bundle files (sha256)")
    problems: list[str] = []
    for directory, package in files:
        path = root / directory / package.fn
        if not path.is_file():
            problems.append(f"missing: {directory}/{package.fn}")
            continue
        actual = sha256_file(path)
        if package.sha256 and actual != package.sha256:
            expected, got = package.sha256[:12], actual[:12]
            problems.append(
                f"corrupt: {directory}/{package.fn} (expected {expected}..., got {got}...)"
            )
            continue
        package.sha256 = actual
        package.size = package.size or path.stat().st_size
    if problems:
        raise EnvError(
            "bundle is incomplete or damaged:\n  " + "\n  ".join(problems),
            hint="Re-copy the archive, or run 'ge pack' again on a machine with network access.",
        )


def _ensure_engines(config: Config, manager: EnvManager, bundle: Bundle, root: Path) -> list[str]:
    """Install micromamba/uv from the bundle when this machine has neither.

    Returns the tools that were installed.  Each archive is checked against
    the pinned digest of *this* ge before anything is extracted.
    """
    boot = manager.bootstrap
    installed: list[str] = []
    for tool in ENGINES:
        if boot.locate(tool) is not None:
            continue
        package = bundle.engines.get(tool)
        if package is None:
            raise DownloadError(
                f"{tool} is not available and the bundle carries no {tool} archive",
                hint="Run 'ge bootstrap' with network access, or pack without --no-engines.",
            )
        plan = boot.plan(tool)
        if plan.sha256 is None:
            plan = replace(plan, sha256=package.sha256 or None)
        info(f"installing {tool} {package.version} from the bundle")
        boot.install_archive(plan, root / "engines" / package.fn)
        installed.append(tool)
    return installed


def import_bundle(
    config: Config,
    manager: EnvManager,
    source: Path,
    *,
    name: str | None = None,
    with_python: bool = True,
    use: bool = False,
    force: bool = False,
) -> Environment:
    """Install the bundle at *source* (an archive or an extracted directory).

    Works without network access: every archive is verified against the
    manifest, missing engines come from the bundle, the conda prefix is built
    by ``micromamba create --offline`` and the venv from the bundled
    interpreter and wheels.  *name* overrides the environment name recorded
    in the bundle; ``with_python`` False skips the venv.
    """
    config.ensure_layout()
    staging = config.cache_dir / f"import-{os.getpid()}"
    rmtree(staging)
    try:
        # The platform decides first, from the manifest alone: a bundle for
        # another machine is useless however intact it is, and there is no
        # point in extracting 200 MB to say so.
        bundle = read_manifest(source)
        if bundle.platform != config.platform.conda_subdir:
            here = config.platform.conda_subdir
            raise EnvError(
                f"bundle was packed for {bundle.platform}, but this is {here}",
                hint="Conda toolchains are platform-specific; pack with "
                f"'ge pack --platform {here}' for this machine.",
            )
        root = extract_bundle(source, staging)
        verify_files(bundle, root)
        for tool in _ensure_engines(config, manager, bundle, root):
            success(f"{tool} installed from the bundle")
        env_name = validate_env_name(name or bundle.name)
        return manager.install_bundle(
            env_name,
            root,
            bundle,
            with_python=with_python and bundle.python.enabled,
            use=use,
            force=force,
        )
    finally:
        rmtree(staging)
