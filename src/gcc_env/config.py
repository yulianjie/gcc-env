"""Filesystem layout and user configuration for gcc-env."""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .errors import UsageError
from .platforms import Platform, current_platform
from .util import warn

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


@dataclass
class Defaults:
    gcc: str
    sysroot: str | None
    python: str
    runtime: str
    tools: tuple[str, ...]
    # Seconds before a hung conda solve / uv venv or pip step is killed. `create`
    # holds the global lock for the whole time, so these must stay finite.
    solve_timeout: float = 3600.0
    venv_timeout: float = 900.0


def platform_defaults(platform: Platform) -> Defaults:
    """The built-in defaults for *platform*: the GCC line conda-forge carries
    there (15 on macOS, 14 elsewhere) and, on Linux, the glibc 2.17 sysroot."""
    if platform.is_macos:
        # conda-forge's native GCC packages start at 15.2.
        gcc = "15"
        sysroot = None
    elif platform.is_windows:
        gcc = "14"
        sysroot = None
    else:
        gcc = "14"
        sysroot = "2.17"
    return Defaults(
        gcc=gcc,
        sysroot=sysroot,
        python="3.12",
        runtime="static",
        tools=("cmake", "ninja"),
    )


def _timeout(section: dict, key: str, env_name: str, default: float) -> float:
    """Read one timeout (env var wins over ``[defaults]``); it must be positive and finite."""
    raw = os.environ.get(env_name) or section.get(key, default)
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise UsageError(f"{key} must be a number") from exc
    if not (value > 0 and math.isfinite(value)):
        raise UsageError(
            f"{key} must be a positive number of seconds, got {raw!r}",
            hint=f"Check [defaults].{key} in config.toml or the {env_name} variable.",
        )
    return value


def _boolean(section: dict, key: str, env_name: str) -> bool:
    """Read one boolean (env var wins over ``[defaults]``); anything but true/false is an error."""
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        raw = section.get(key, True)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in _TRUTHY:
            return True
        if value in _FALSY:
            return False
    raise UsageError(
        f"{key} must be true or false, got {raw!r}",
        hint=f"Check [defaults].{key} in config.toml or the {env_name} variable.",
    )


def _ca_bundle(section: dict) -> str | None:
    """The PEM bundle to trust instead of the system store, or None (system store).

    Resolved to an absolute path and checked for existence here, so a typo is
    reported before any network access instead of as a confusing TLS error.
    """
    raw = (os.environ.get("GE_CA_BUNDLE") or "").strip() or section.get("ca_bundle")
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise UsageError(
            "[defaults].ca_bundle in config.toml must be a path to a PEM file",
            hint="Alternatively set GE_CA_BUNDLE=/path/to/ca.pem.",
        )
    path = Path(raw).expanduser()
    if not path.is_file():
        raise UsageError(
            f"ca_bundle does not point to a file: {raw!r}",
            hint="GE_CA_BUNDLE / [defaults].ca_bundle must be a PEM file holding the "
            "CA certificates to trust.",
        )
    return str(path.resolve())


@dataclass
class Config:
    root: Path
    platform: Platform
    defaults: Defaults
    channels: tuple[str, ...] = ("conda-forge",)
    mamba_root: Path | None = None
    download_timeout: float = 60.0
    # TLS policy shared by every HTTPS request ge makes or delegates to uv and
    # micromamba: False skips certificate verification (isolated networks with
    # self-signed certificates), ca_bundle trusts that PEM file instead of the
    # system store.
    ssl_verify: bool = True
    ca_bundle: str | None = None
    conda_packages: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.mamba_root is None:
            self.mamba_root = self.root / "mamba"

    # -- path helpers -------------------------------------------------
    @property
    def bin_dir(self) -> Path:
        return self.root / "bin"

    @property
    def envs_dir(self) -> Path:
        return self.root / "envs"

    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def downloads_dir(self) -> Path:
        return self.cache_dir / "downloads"

    @property
    def uv_cache_dir(self) -> Path:
        return self.cache_dir / "uv"

    @property
    def uv_python_dir(self) -> Path:
        return self.root / "python"

    @property
    def config_path(self) -> Path:
        return self.root / "config.toml"

    @property
    def current_path(self) -> Path:
        return self.root / "current"

    @property
    def active_path(self) -> Path:
        """Environment that shell profiles should auto-activate globally."""
        return self.root / "active"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def lock_path(self) -> Path:
        return self.root / ".lock"

    @property
    def micromamba_path(self) -> Path:
        return self.bin_dir / f"micromamba{self.platform.exe}"

    @property
    def uv_path(self) -> Path:
        return self.bin_dir / f"uv{self.platform.exe}"

    def env_dir(self, name: str) -> Path:
        return self.envs_dir / name

    def ensure_layout(self) -> None:
        for directory in (
            self.root,
            self.bin_dir,
            self.envs_dir,
            self.cache_dir,
            self.downloads_dir,
            self.uv_cache_dir,
            self.uv_python_dir,
            self.mamba_root,
            self.state_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    # -- loading ------------------------------------------------------
    @classmethod
    def load(cls, root: str | os.PathLike[str] | None = None) -> Config:
        platform = current_platform()
        root_value = os.environ.get("GE_ROOT")
        default_root = Path(root_value).expanduser() if root_value else Path("~/.ge").expanduser()
        if root is not None:
            default_root = Path(root).expanduser()
        root_path = default_root.resolve()
        defaults = platform_defaults(platform)

        data: dict = {}
        config_file = root_path / "config.toml"
        if config_file.exists():
            try:
                with config_file.open("rb") as handle:
                    loaded = tomllib.load(handle)
            except (OSError, tomllib.TOMLDecodeError) as exc:
                raise UsageError(f"cannot read {config_file}: {exc}") from exc
            if not isinstance(loaded, dict):
                raise UsageError(f"{config_file} must contain a TOML table")
            data = loaded

        section = data.get("defaults", {})
        if section and not isinstance(section, dict):
            raise UsageError("[defaults] in config.toml must be a table")

        gcc = os.environ.get("GE_GCC") or str(section.get("gcc", defaults.gcc))
        sysroot_value = os.environ.get("GE_SYSROOT")
        if sysroot_value is None:
            sysroot_value = section.get("sysroot", defaults.sysroot)
        sysroot = None if sysroot_value in (None, "", "none", "None") else str(sysroot_value)
        python = os.environ.get("GE_PYTHON") or str(section.get("python", defaults.python))
        runtime = os.environ.get("GE_RUNTIME") or str(section.get("runtime", defaults.runtime))
        if runtime not in {"static", "shared", "bundle"}:
            raise UsageError(
                f"invalid runtime policy {runtime!r} in config.toml or environment",
                hint="Use static, shared, or bundle.",
            )

        tools_value = section.get("tools", list(defaults.tools))
        if isinstance(tools_value, str):
            tools = tuple(part.strip() for part in tools_value.split(",") if part.strip())
        elif isinstance(tools_value, (list, tuple)):
            tools = tuple(str(item).strip() for item in tools_value if str(item).strip())
        else:
            raise UsageError("[defaults].tools must be a list or a comma-separated string")

        channels_env = os.environ.get("GE_CONDA_CHANNELS")
        channel_value = section.get("channels", ["conda-forge"])
        if channels_env:
            channels = tuple(part.strip() for part in channels_env.split(",") if part.strip())
        elif isinstance(channel_value, str):
            channels = tuple(part.strip() for part in channel_value.split(",") if part.strip())
        elif isinstance(channel_value, (list, tuple)):
            channels = tuple(str(item) for item in channel_value)
        else:
            raise UsageError("[defaults].channels must be a list or a comma-separated string")
        if not channels:
            channels = ("conda-forge",)

        mamba_root_value = os.environ.get("GE_MAMBA_ROOT")
        if mamba_root_value:
            mamba_root = Path(mamba_root_value).expanduser().resolve()
        else:
            configured = section.get("mamba_root")
            mamba_root = (
                Path(str(configured)).expanduser().resolve() if configured else root_path / "mamba"
            )

        download_timeout = _timeout(section, "download_timeout", "GE_DOWNLOAD_TIMEOUT", 60.0)
        solve_timeout = _timeout(
            section, "solve_timeout", "GE_SOLVE_TIMEOUT", defaults.solve_timeout
        )
        venv_timeout = _timeout(section, "venv_timeout", "GE_VENV_TIMEOUT", defaults.venv_timeout)
        ssl_verify = _boolean(section, "ssl_verify", "GE_SSL_VERIFY")
        ca_bundle = _ca_bundle(section)
        if not ssl_verify:
            warn(
                "TLS certificate verification is disabled (GE_SSL_VERIFY=false or "
                "[defaults].ssl_verify = false in config.toml): ge, uv and micromamba "
                "will accept any certificate"
            )

        config = cls(
            root=root_path,
            platform=platform,
            defaults=Defaults(
                gcc,
                sysroot,
                python,
                runtime,
                tools,
                solve_timeout=solve_timeout,
                venv_timeout=venv_timeout,
            ),
            channels=channels,
            mamba_root=mamba_root,
            download_timeout=download_timeout,
            ssl_verify=ssl_verify,
            ca_bundle=ca_bundle,
            conda_packages={},
        )
        return config

    # -- display ------------------------------------------------------
    def as_dict(self) -> dict:
        from .bootstrap import describe  # lazy: bootstrap imports this module

        return {
            "root": str(self.root),
            "platform": {
                "system": self.platform.system,
                "machine": self.platform.machine,
                "conda_subdir": self.platform.conda_subdir,
            },
            "defaults": {
                "gcc": self.defaults.gcc,
                "sysroot": self.defaults.sysroot,
                "python": self.defaults.python,
                "runtime": self.defaults.runtime,
                "tools": list(self.defaults.tools),
            },
            "channels": list(self.channels),
            "mamba_root": str(self.mamba_root),
            "download_timeout": self.download_timeout,
            "ssl_verify": self.ssl_verify,
            "ca_bundle": self.ca_bundle,
            "solve_timeout": self.defaults.solve_timeout,
            "venv_timeout": self.defaults.venv_timeout,
            "config_file": str(self.config_path),
            "bootstrap": describe(self.platform),
        }
