"""uv integration: one isolated Python build environment per toolchain."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from .config import Config
from .errors import CommandError, EnvError
from .platforms import Platform
from .util import run_capture, run_stream, step, version_tuple, write_text

# uv's own platform names for resolving on behalf of another machine.  The
# Linux floor is glibc 2.17, the same as conda-forge's default sysroot.
_PYTHON_PLATFORMS = {
    "linux-64": "x86_64-manylinux_2_17",
    "linux-aarch64": "aarch64-manylinux_2_17",
    "osx-64": "x86_64-apple-darwin",
    "osx-arm64": "aarch64-apple-darwin",
    "win-64": "x86_64-pc-windows-msvc",
}


def python_platform(platform: Platform) -> str:
    """The ``--python-platform`` value uv uses for *platform*."""
    try:
        return _PYTHON_PLATFORMS[platform.conda_subdir]
    except KeyError:
        raise EnvError(f"uv cannot resolve for {platform.conda_subdir}") from None


def parse_python_list(text: str, platform: Platform, version: str) -> tuple[str, str, str]:
    """Pick the CPython build for *version* on *platform* from ``uv python list`` JSON.

    Returns ``(url, key, version)`` where *key* is uv's name for the interpreter
    (``cpython-3.12.13-linux-x86_64-gnu``) and *version* the exact patch
    release.  The newest matching build wins; musl and non-default builds are
    skipped.
    """
    try:
        entries = json.loads(text)
    except ValueError as exc:
        raise EnvError(f"uv did not print a JSON interpreter list: {exc}") from exc
    if not isinstance(entries, list):
        raise EnvError("uv did not print a JSON interpreter list")
    system = "macos" if platform.is_macos else platform.system
    libc = "gnu" if platform.is_linux else "none"
    wanted = version.strip()
    candidates: list[tuple[tuple[int, ...], str, str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("implementation") != "cpython":
            continue
        if entry.get("os") != system or entry.get("arch") != platform.machine:
            continue
        if entry.get("libc") != libc:
            continue
        if entry.get("variant") not in (None, "default"):
            continue
        found = str(entry.get("version", ""))
        if not (found == wanted or found.startswith(wanted + ".")):
            continue
        url = entry.get("url")
        key = entry.get("key")
        if isinstance(url, str) and isinstance(key, str):
            candidates.append((version_tuple(found), url, key, found))
    if not candidates:
        raise EnvError(
            f"no CPython {wanted} build for {platform.label}",
            hint="Pick another --python version or pass --no-python.",
        )
    candidates.sort()
    _rank, url, key, found = candidates[-1]
    return url, key, found


def parse_requirements(text: str) -> dict[str, str]:
    """``name -> version`` from a ``uv pip compile`` output."""
    resolved: dict[str, str] = {}
    for raw in text.splitlines():
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([^\s\\]+)", raw.strip())
        if match:
            resolved[match.group(1).lower()] = match.group(2)
    return resolved


class Uv:
    def __init__(self, config: Config, uv: Path) -> None:
        self.config = config
        self.uv = uv

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["UV_CACHE_DIR"] = str(self.config.uv_cache_dir)
        env["UV_PYTHON_INSTALL_DIR"] = str(self.config.uv_python_dir)
        env["UV_NO_MODIFY_PATH"] = "1"
        env.setdefault("UV_PYTHON_DOWNLOADS", "automatic")
        # ge manages its own interpreters under ~/.ge/python; never let uv pick up
        # a system Python (an explicit user setting still wins).
        env.setdefault("UV_PYTHON_PREFERENCE", "only-managed")
        # Self-signed intranet certificates: uv (rustls) trusts its bundled
        # Mozilla roots, not the OS store, so a private CA must be named
        # explicitly.  An explicit, narrower user setting still wins.
        if not self.config.ssl_verify:
            env.setdefault("UV_INSECURE_HOST", "*")
        if self.config.ca_bundle:
            env.setdefault("SSL_CERT_FILE", self.config.ca_bundle)
        return env

    def venv(self, destination: Path, python: str | Path, *, seed: bool = True) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        timeout = self.config.defaults.venv_timeout
        command = [self.uv, "--no-config", "venv"]
        if seed:
            command.append("--seed")
        command.extend(["--python", str(python), str(destination)])
        step(f"creating uv virtual environment (Python {python})")
        run_stream(command, env=self._env(), timeout=timeout)
        return self.python(destination)

    def pip_install(self, venv: Path, packages: list[str]) -> None:
        if not packages:
            return
        python = self.python(venv)
        timeout = self.config.defaults.venv_timeout
        command = [
            self.uv,
            "--no-config",
            "pip",
            "install",
            "--python",
            str(python),
            *packages,
        ]
        step(f"installing Python tooling with uv: {', '.join(packages)}")
        run_stream(command, env=self._env(), timeout=timeout)

    def pip_install_offline(self, venv: Path, wheels: Path, packages: list[str]) -> None:
        """Install *packages* into *venv* from the wheel files under *wheels* only.

        ``--no-index --offline`` keeps uv from touching the network, so a
        bundle made by ``ge pack`` installs on an air-gapped machine.
        """
        if not packages:
            return
        python = self.python(venv)
        timeout = self.config.defaults.venv_timeout
        command = [
            self.uv,
            "--no-config",
            "pip",
            "install",
            "--python",
            str(python),
            "--offline",
            "--no-index",
            "--find-links",
            str(wheels),
            *packages,
        ]
        step(f"installing Python tooling offline: {', '.join(packages)}")
        run_stream(command, env=self._env(), timeout=timeout)

    def python_download(self, platform: Platform, version: str) -> tuple[str, str, str]:
        """``(url, key, version)`` of the standalone CPython *version* built for *platform*.

        Asks uv which interpreter it would download for that platform, so the
        bundle carries exactly the build ``uv venv`` would have used.
        """
        command = [
            self.uv,
            "--no-config",
            "python",
            "list",
            version,
            "--all-platforms",
            "--output-format=json",
        ]
        step(f"looking up Python {version} for {platform.label}")
        result = run_capture(command, env=self._env(), timeout=self.config.download_timeout)
        return parse_python_list(result.stdout or "", platform, version)

    def resolve_tools(
        self, platform: Platform, python_version: str, tools: list[str]
    ) -> dict[str, str]:
        """``name -> version`` of *tools* as uv would install them for *platform*.

        Runs ``uv pip compile`` for that platform's wheel tags and Python
        version, without needing an interpreter of that platform locally.
        """
        if not tools:
            return {}
        with tempfile.TemporaryDirectory(prefix="ge-resolve-") as temp:
            source = Path(temp) / "requirements.in"
            output = Path(temp) / "requirements.txt"
            write_text(source, "\n".join(tools) + "\n")
            command = [
                self.uv,
                "--no-config",
                "pip",
                "compile",
                str(source),
                "--python-platform",
                python_platform(platform),
                "--python-version",
                python_version,
                "--no-header",
                "--no-annotate",
                "--output-file",
                str(output),
            ]
            step(f"resolving {', '.join(tools)} for {platform.label} (Python {python_version})")
            # Captured: uv's own progress ("Resolved N packages") would otherwise
            # interleave with ge's step lines.
            run_capture(command, env=self._env(), timeout=self.config.defaults.solve_timeout)
            return parse_requirements(output.read_text(encoding="utf-8"))

    def pip_list(self, venv: Path) -> dict[str, str]:
        python = self.python(venv)
        try:
            result = run_capture(
                [self.uv, "--no-config", "pip", "list", "--python", str(python), "--format=json"],
                env=self._env(),
                timeout=60,
            )
        except CommandError:
            return {}
        try:
            entries = json.loads(result.stdout)
        except ValueError:
            return {}
        versions: dict[str, str] = {}
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and entry.get("name"):
                    versions[str(entry["name"]).lower()] = str(entry.get("version", ""))
        return versions

    def version(self) -> str:
        try:
            result = run_capture([self.uv, "--version"], env=self._env(), timeout=30)
        except CommandError:
            return "unknown"
        return (result.stdout or result.stderr).strip()

    @staticmethod
    def python(venv: Path) -> Path:
        if os.name == "nt":
            return venv / "Scripts" / "python.exe"
        return venv / "bin" / "python"

    @staticmethod
    def interpreter(home: Path) -> Path:
        """The executable of a standalone interpreter installed under *home*.

        Unlike a venv (``Scripts/python.exe`` on Windows) a python-build-
        -standalone tree keeps ``python.exe`` at its root.
        """
        if os.name == "nt":
            return home / "python.exe"
        return home / "bin" / "python3"

    @staticmethod
    def bin_dir(venv: Path) -> Path:
        if os.name == "nt":
            return venv / "Scripts"
        return venv / "bin"

    @staticmethod
    def python_version(python: Path) -> str:
        try:
            result = run_capture(
                [
                    python,
                    "-c",
                    "import platform; print(platform.python_version())",
                ],
                timeout=30,
            )
        except CommandError:
            return "unknown"
        return result.stdout.strip()
