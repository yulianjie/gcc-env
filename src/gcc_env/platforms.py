"""Platform and architecture detection.

The conda subdir names double as micromamba platform names, while uv uses its
own target triples for standalone release downloads.
"""

from __future__ import annotations

import platform as _platform
import sys
from dataclasses import dataclass

from .errors import PlatformError


@dataclass(frozen=True)
class Platform:
    system: str  # "linux", "darwin", "windows"
    machine: str  # "x86_64" or "aarch64"
    conda_subdir: str
    uv_target: str
    exe: str

    @property
    def is_linux(self) -> bool:
        return self.system == "linux"

    @property
    def is_macos(self) -> bool:
        return self.system == "darwin"

    @property
    def is_windows(self) -> bool:
        return self.system == "windows"

    @property
    def label(self) -> str:
        names = {"linux": "Linux", "darwin": "macOS", "windows": "Windows"}
        arches = {"x86_64": "x86_64", "aarch64": "arm64"}
        return f"{names[self.system]} {arches[self.machine]}"


def _normalize_machine(machine: str) -> str:
    value = machine.lower()
    if value in {"x86_64", "amd64", "x64"}:
        return "x86_64"
    if value in {"aarch64", "arm64"}:
        return "aarch64"
    raise PlatformError(
        f"unsupported CPU architecture: {machine}",
        hint="gcc-env supports x86_64 and arm64 (aarch64) on Linux/macOS, and x86_64 on Windows.",
    )


# Every conda subdir ge can target, keyed to the (system, machine, uv target,
# exe suffix) that describes it.  ``current_platform`` resolves the running
# machine into one of these; ``platform_from_subdir`` resolves a name such as
# ``linux-64`` given on the command line (``ge pack --platform``).
_SUBDIRS: dict[str, tuple[str, str, str, str]] = {
    "linux-64": ("linux", "x86_64", "x86_64-unknown-linux-gnu", ""),
    "linux-aarch64": ("linux", "aarch64", "aarch64-unknown-linux-gnu", ""),
    "osx-64": ("darwin", "x86_64", "x86_64-apple-darwin", ""),
    "osx-arm64": ("darwin", "aarch64", "aarch64-apple-darwin", ""),
    "win-64": ("windows", "x86_64", "x86_64-pc-windows-msvc", ".exe"),
}

KNOWN_SUBDIRS = tuple(_SUBDIRS)
"""The ``--platform`` values ``ge pack`` accepts, in a stable order."""


def platform_from_subdir(subdir: str) -> Platform:
    """The :class:`Platform` named by a conda subdir such as ``linux-64``."""
    key = subdir.strip().lower()
    if key not in _SUBDIRS:
        raise PlatformError(
            f"unsupported platform: {subdir!r}",
            hint="Use one of: " + ", ".join(KNOWN_SUBDIRS) + ".",
        )
    system, machine, uv_target, exe = _SUBDIRS[key]
    return Platform(system, machine, key, uv_target, exe)


def current_platform() -> Platform:
    system_name = _platform.system().lower()
    machine = _normalize_machine(_platform.machine())

    if sys.platform.startswith("linux") or system_name == "linux":
        return platform_from_subdir("linux-aarch64" if machine == "aarch64" else "linux-64")

    if sys.platform == "darwin" or system_name == "darwin":
        return platform_from_subdir("osx-arm64" if machine == "aarch64" else "osx-64")

    if sys.platform == "win32" or system_name == "windows":
        if machine != "x86_64":
            raise PlatformError(
                f"unsupported Windows architecture: {machine}",
                hint="Native Windows GCC is currently available for x86_64 only. "
                "Use WSL for Linux toolchains on Windows on ARM.",
            )
        return platform_from_subdir("win-64")

    raise PlatformError(
        f"unsupported operating system: {_platform.system()}",
        hint="gcc-env supports Linux, macOS, and Windows (including WSL).",
    )
