"""Bootstrap the two external engines used by gcc-env: micromamba and uv.

Both engines come from *pinned* upstream releases and every archive is checked
against a SHA-256 digest before anything is extracted, so a truncated or tampered
download never reaches ``~/.ge/bin``.  ``GE_*_URL`` and ``GE_*_VERSION`` overrides
are honoured only together with a ``GE_*_SHA256`` (for mirrors and air-gapped
networks), and a non-HTTPS URL is refused unless explicitly allowed.  TLS
verification follows ``Config.ssl_verify``/``Config.ca_bundle`` (``GE_SSL_VERIFY``
and ``GE_CA_BUNDLE``), so a mirror behind a self-signed certificate works too.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .config import Config
from .errors import CommandError, DownloadError
from .platforms import Platform
from .util import (
    download,
    find_named_files,
    info,
    run_capture,
    safe_extract_tar,
    safe_extract_zip,
    sha256_file,
    success,
    warn,
    write_text,
)

# Upstream releases gcc-env installs by default, with the SHA-256 of the exact
# archive each platform downloads.  Bump version and hashes together.
#
#   uv:         https://github.com/astral-sh/uv/releases/download/<version>/sha256.sum
#   micromamba: https://api.anaconda.org/release/conda-forge/micromamba/<version>
#               (micro.mamba.pm/api/micromamba/<subdir>/<version> redirects to that
#               exact conda-forge tarball)
#
# ``None`` means there is no pin for that platform: the download is then accepted
# on TLS alone and a warning is printed.
_PINNED: dict[str, dict] = {
    "uv": {
        "version": "0.13.10",
        "sha256": {
            "x86_64-unknown-linux-gnu": (
                "bf65ac1a0af10f92c522d91ac096c7c0a39657647b155577e7836c2cbbb4526c"
            ),
            "aarch64-unknown-linux-gnu": (
                "14590f644805a6234ffe071154340669e38137f38e60aa9629690119704107d2"
            ),
            "x86_64-apple-darwin": (
                "153e03197588204c04fc4c81cc4bafbfa4280222a385e4ee36a87aeec0ae63b4"
            ),
            "aarch64-apple-darwin": (
                "e419bf07533bdbf48795fc793601c834dd79db57a8c49ce8e25cfe3a8639958d"
            ),
            "x86_64-pc-windows-msvc": (
                "297b3881fe1adfb922becc2c1613202abb41dc83ea5ff43d472aa087ca1f8683"
            ),
        },
    },
    "micromamba": {
        "version": "2.10.0",
        "sha256": {
            "linux-64": "9a97976244929bbae28fb1fae504e74a3e7e6d1932870e3a03321f01b7fbd07b",
            "linux-aarch64": "890bc4906e6ab17f1b393f0da21547f75e000078e573a156316ec925b92a4a4c",
            "osx-64": "17b20c4271d65c030a5c86788f5ca86eb575187209f626edabdb8c6a875c6838",
            "osx-arm64": "acef4eaab19ec2174ad5a449e5aad981ca326270db819502ff096a92fc31caa6",
            "win-64": "6283f25f8142606d86e81a43c7103b5d4f1d5c2027e3f9d7326eff23b33930d8",
        },
    },
}

_TOOLS = ("uv", "micromamba")
_OVERRIDE_VARS = (
    "GE_UV",
    "GE_UV_URL",
    "GE_UV_VERSION",
    "GE_UV_SHA256",
    "GE_MICROMAMBA",
    "GE_MICROMAMBA_URL",
    "GE_MICROMAMBA_VERSION",
    "GE_MICROMAMBA_SHA256",
    "GE_ALLOW_INSECURE_BOOTSTRAP_URL",
    "GE_SSL_VERIFY",
    "GE_CA_BUNDLE",
)
_MISSING_HINTS = {
    "uv": "Install uv from https://docs.astral.sh/uv/ or run 'ge setup'.",
    "micromamba": "Run 'ge setup' to download a private micromamba automatically.",
}
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_TRUTHY = {"1", "true", "yes"}


def _chmod_exec(path: Path) -> None:
    if os.name != "nt":
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _env(name: str) -> str | None:
    """Environment value without surrounding whitespace, or None when unset/blank."""
    return os.environ.get(name, "").strip() or None


def _platform_key(tool: str, platform: Platform) -> str:
    """The key the pinned table uses for *tool* on *platform*."""
    return platform.uv_target if tool == "uv" else platform.conda_subdir


def _pinned_version(tool: str) -> str:
    return str(_PINNED[tool]["version"])


def _pinned_sha256(tool: str, platform: Platform) -> str | None:
    table: dict[str, str | None] = _PINNED[tool]["sha256"]
    return table.get(_platform_key(tool, platform))


def _default_url(tool: str, platform: Platform, version: str) -> str:
    if tool == "uv":
        release = "latest/download" if version == "latest" else f"download/{version}"
        ext = ".zip" if platform.is_windows else ".tar.gz"
        return f"https://github.com/astral-sh/uv/releases/{release}/uv-{platform.uv_target}{ext}"
    return f"https://micro.mamba.pm/api/micromamba/{platform.conda_subdir}/{version}"


def _file_sha256(path: Path) -> str:
    return sha256_file(path)


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _redact(url: str) -> str:
    """Mask ``user:password@`` in a URL before it is echoed back to the terminal."""
    return re.sub(r"(?<=://)[^/@]+@", "***@", url)


@dataclass(frozen=True)
class DownloadPlan:
    """Where one engine comes from and what its archive must hash to."""

    tool: str
    version: str
    url: str
    archive: Path
    sha256: str | None  # None: no pin for this platform, TLS only


def describe(platform: Platform) -> dict:
    """Pins and user overrides for ``ge config``; reports what *would* be used, never raises."""
    overrides = {name: os.environ[name] for name in _OVERRIDE_VARS if _env(name)}
    for name in ("GE_UV_URL", "GE_MICROMAMBA_URL"):
        if name in overrides:
            overrides[name] = _redact(overrides[name])
    return {
        "uv_version": _env("GE_UV_VERSION") or _pinned_version("uv"),
        "micromamba_version": _env("GE_MICROMAMBA_VERSION") or _pinned_version("micromamba"),
        "uv_sha256": _env("GE_UV_SHA256") or _pinned_sha256("uv", platform),
        "micromamba_sha256": _env("GE_MICROMAMBA_SHA256") or _pinned_sha256("micromamba", platform),
        "overrides": overrides,
    }


@dataclass
class Bootstrap:
    config: Config

    @property
    def platform(self) -> Platform:
        return self.config.platform

    # -- lookup -------------------------------------------------------
    def uv(self, *, install: bool = True) -> Path:
        return self._locate("uv", install=install)

    def micromamba(self, *, install: bool = True) -> Path:
        return self._locate("micromamba", install=install)

    def locate(self, tool: str) -> Path | None:
        """A runnable *tool* without downloading anything, or None when absent."""
        try:
            return self._locate(tool, install=False)
        except DownloadError:
            return None

    def ensure(self) -> tuple[Path, Path]:
        self.config.ensure_layout()
        uv = self.uv()
        mamba = self.micromamba()
        return uv, mamba

    def _binary_path(self, tool: str) -> Path:
        return self.config.uv_path if tool == "uv" else self.config.micromamba_path

    def _locate(self, tool: str, *, install: bool) -> Path:
        explicit = _env(f"GE_{tool.upper()}")
        if explicit:
            path = Path(explicit).expanduser()
            self._validate(path, ["--version"], tool)
            return path

        private = self._binary_path(tool)
        if private.exists():
            if self._verified(private, tool):
                return private
            if install:
                return self._fetch_and_install(tool)  # replaces the broken copy

        found = shutil.which(tool)
        if found:
            return Path(found)

        if not install:
            raise DownloadError(f"{tool} was not found", hint=_MISSING_HINTS[tool])
        return self._fetch_and_install(tool)

    # -- validation ---------------------------------------------------
    def _validate(self, path: Path, args: list[str], label: str) -> str:
        if not path.exists():
            raise DownloadError(f"{label} was not found at {path}")
        try:
            result = run_capture([path, *args], timeout=30)
        except (CommandError, OSError) as exc:
            # OSError also covers a truncated or garbage binary ("Exec format
            # error", WinError 193), which run_capture does not translate.
            raise DownloadError(
                f"{label} at {path} is not runnable: {exc}",
                hint="Delete it and run 'ge bootstrap' again.",
            ) from exc
        return result.stdout.strip() or result.stderr.strip()

    def _marker_path(self, tool: str) -> Path:
        return self.config.bin_dir / f".{tool}.ok"

    @staticmethod
    def _fingerprint(path: Path) -> str:
        stat_result = path.stat()
        return f"{stat_result.st_size} {stat_result.st_mtime_ns}"

    def _verified(self, path: Path, tool: str) -> bool:
        """True when an existing private binary runs; validated once, then cached.

        The cache is a marker file holding the binary's size and mtime, so a
        replaced or rewritten binary is checked again.  A failure is reported as
        False (with a warning) and the caller decides whether to reinstall.
        """
        try:
            fingerprint = self._fingerprint(path)
        except OSError:
            return False
        marker = self._marker_path(tool)
        if marker.is_file():
            try:
                cached = marker.read_text(encoding="utf-8").strip()
            except OSError:
                cached = ""
            if cached == fingerprint:
                return True
        try:
            self._validate(path, ["--version"], tool)
        except DownloadError:
            warn(f"{tool} at {path} is not runnable; it needs to be reinstalled")
            return False
        write_text(marker, fingerprint + "\n")
        return True

    # -- downloads ----------------------------------------------------
    def plan(self, tool: str, platform: Platform | None = None) -> DownloadPlan:
        """Resolve URL, archive path and expected SHA-256 for *tool*.

        *platform* defaults to this machine.  ``ge pack --platform`` asks for
        another one, which always means the pinned release: the ``GE_*_URL`` /
        ``GE_*_VERSION`` / ``GE_*_SHA256`` overrides describe an archive for
        *this* machine and must not be applied to a different one.

        Raises DownloadError *before* any network access when an override lacks
        its checksum or the URL is not HTTPS.
        """
        if tool not in _TOOLS:
            raise ValueError(f"unknown bootstrap tool {tool!r}")
        prefix = f"GE_{tool.upper()}_"
        pinned_version = _pinned_version(tool)
        foreign = platform is not None and platform != self.platform
        platform = platform or self.platform
        if foreign:
            version = pinned_version
            url = _default_url(tool, platform, version)
            expected = _pinned_sha256(tool, platform)
        else:
            version = _env(prefix + "VERSION") or pinned_version
            url = _env(prefix + "URL") or _default_url(tool, platform, version)
            overridden = url != _default_url(tool, platform, pinned_version)
            expected = self._expected_sha256(tool, prefix, overridden, url, version)
        self._check_scheme(url, tool)
        if tool == "uv":
            suffix = ".zip" if url.endswith(".zip") else ".tar.gz"
            name = f"uv-{platform.uv_target}{suffix}"
        else:
            name = f"micromamba-{platform.conda_subdir}.tar.bz2"
        return DownloadPlan(tool, version, url, self.config.downloads_dir / name, expected)

    def _expected_sha256(
        self, tool: str, prefix: str, overridden: bool, url: str, version: str
    ) -> str | None:
        value = _env(prefix + "SHA256")
        if value:
            value = value.removeprefix("sha256:").lower()
            if not _SHA256_RE.fullmatch(value):
                raise DownloadError(
                    f"{prefix}SHA256 must be a 64-character hexadecimal digest, got {value!r}",
                    hint="It is the SHA-256 of the archive the download URL serves.",
                )
            return value
        if overridden:
            raise DownloadError(
                f"refusing to download {tool} {version} from {url} without a checksum",
                hint=f"Pass {prefix}SHA256=<sha256> when overriding the download URL or version.",
            )
        return _pinned_sha256(tool, self.platform)

    @staticmethod
    def _check_scheme(url: str, tool: str) -> None:
        scheme = urlsplit(url).scheme.lower()
        if scheme == "https":
            return
        allowed = (_env("GE_ALLOW_INSECURE_BOOTSTRAP_URL") or "").lower()
        if allowed in _TRUTHY:
            warn(
                f"allowing non-HTTPS {tool} download URL ({scheme or 'no scheme'}) because "
                "GE_ALLOW_INSECURE_BOOTSTRAP_URL is set"
            )
            return
        raise DownloadError(
            f"refusing to download {tool} from a non-HTTPS URL: {url}",
            hint="Use an https:// URL, or set GE_ALLOW_INSECURE_BOOTSTRAP_URL=1 "
            "on an isolated network.",
        )

    def _verify_checksum(self, plan: DownloadPlan, archive: Path | None = None) -> None:
        archive = archive or plan.archive
        if plan.sha256 is None:
            key = _platform_key(plan.tool, self.platform)
            warn(f"no pinned checksum for {plan.tool} on {key}; relying on TLS only")
            return
        actual = _file_sha256(archive)
        if actual == plan.sha256:
            return
        if archive == plan.archive:
            _remove_quietly(archive)
            _remove_quietly(archive.with_name(archive.name + ".part"))
        raise DownloadError(
            f"checksum mismatch for {archive.name}: expected {plan.sha256}, got {actual}",
            hint=f"The {plan.tool} {plan.version} download from {plan.url} is corrupt or was "
            f"tampered with. Retry, or pin a different archive with "
            f"GE_{plan.tool.upper()}_SHA256=<sha256>.",
        )

    def _install_binary(self, source: Path, destination: Path) -> None:
        """Copy *source* over *destination* atomically: a crash cannot leave a truncated binary."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp = destination.with_name(destination.name + ".tmp")
        try:
            shutil.copy2(source, temp)
            _chmod_exec(temp)
            os.replace(temp, destination)
        except OSError as exc:
            raise DownloadError(
                f"could not install {destination.name}: {exc}",
                hint="Close any process still using it (uv, micromamba, ge) and retry.",
            ) from exc
        finally:
            _remove_quietly(temp)  # no-op once os.replace() succeeded

    def download(self, plan: DownloadPlan, destination: Path | None = None) -> Path:
        """Fetch the archive *plan* describes, verify it, and return its path.

        *destination* overrides the cached location under ``cache/downloads``
        (``ge pack`` fetches into its staging directory instead).
        """
        archive = destination or plan.archive
        info(f"downloading {plan.tool} {plan.version} for {self.platform.label}...")
        download(
            plan.url,
            archive,
            label=plan.tool,
            timeout=self.config.download_timeout,
            ssl_verify=self.config.ssl_verify,
            ca_bundle=self.config.ca_bundle,
        )
        self._verify_checksum(plan, archive)
        return archive

    def install_archive(self, plan: DownloadPlan, archive: Path) -> Path:
        """Install *tool* from an already downloaded *archive*.

        The archive is verified against *plan* first, so a bundle produced by
        ``ge pack`` on another machine installs exactly like a fresh download.
        """
        self._verify_checksum(plan, archive)
        destination = self._binary_path(plan.tool)
        with tempfile.TemporaryDirectory(dir=self.config.downloads_dir) as temp:
            source = self._extract(plan, Path(temp), archive)
            self._install_binary(source, destination)
        return self._finish(plan.tool, destination)

    def _fetch_and_install(self, tool: str) -> Path:
        plan = self.plan(tool)
        archive = self.download(plan)
        return self.install_archive(plan, archive)

    def _extract(self, plan: DownloadPlan, temp_path: Path, archive: Path | None = None) -> Path:
        archive = archive or plan.archive
        if archive.name.endswith(".zip"):
            safe_extract_zip(archive, temp_path)
        else:
            safe_extract_tar(archive, temp_path)
        names = {f"{plan.tool}{self.platform.exe}"}
        matches = find_named_files(temp_path, names)
        if not matches:
            raise DownloadError(f"could not find the {plan.tool} binary in {archive.name}")
        # conda packages may nest a second copy deeper inside; prefer the shallowest.
        return sorted(matches, key=lambda p: len(p.parts))[0]

    def _finish(self, tool: str, destination: Path) -> Path:
        try:
            version_text = self._validate(destination, ["--version"], tool)
        except DownloadError:
            # A verified archive that still will not run is useless; drop it so the
            # next attempt starts clean instead of re-checking a known-bad file.
            _remove_quietly(destination)
            _remove_quietly(self._marker_path(tool))
            raise
        write_text(self._marker_path(tool), self._fingerprint(destination) + "\n")
        success(f"{tool} installed at {destination} ({version_text})")
        return destination

    def versions(self) -> dict[str, str]:
        uv = self.uv(install=False)
        mamba = self.micromamba(install=False)
        uv_version = self._validate(uv, ["--version"], "uv")
        mamba_version = self._validate(mamba, ["--version"], "micromamba")
        return {"uv": uv_version, "micromamba": mamba_version}
