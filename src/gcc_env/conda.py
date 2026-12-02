"""Thin wrapper around micromamba and conda prefix metadata."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .config import Config
from .errors import CommandError, EnvError, UsageError
from .platforms import Platform
from .util import run_capture, run_stream, step, write_text

# ``list --explicit`` only reads conda-meta, so it must never hang a create for long.
_EXPLICIT_TIMEOUT = 120.0


def parse_explicit(text: str) -> list[str]:
    """Keep only the package lines of a ``list --explicit`` dump.

    Comments (``# ...``), blank lines and ``@EXPLICIT``-style directives are
    dropped; what remains is one ``<url>#<sha256>`` line per installed package.
    """
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "@")):
            continue
        lines.append(line)
    return lines


def parse_solution(text: str) -> list[dict]:
    """The ``actions.LINK`` records of a ``create --dry-run --json`` dump.

    Each record is micromamba's view of one package to install, with at least
    ``name``, ``version``, ``build``, ``subdir``, ``fn``, ``url``, ``sha256``
    and ``size``.  Anything else in the dump (``FETCH`` repeats the same
    records, ``PREFIX``, ``log_history``) is ignored.
    """
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise EnvError(f"micromamba did not print a JSON solution: {exc}") from exc
    actions = data.get("actions") if isinstance(data, dict) else None
    link = actions.get("LINK") if isinstance(actions, dict) else None
    if not isinstance(link, list) or not link:
        raise EnvError(
            "micromamba's solution lists no packages to install",
            hint="Check the package names and the --platform value.",
        )
    records: list[dict] = []
    for entry in link:
        url = entry.get("url") if isinstance(entry, dict) else None
        fn = entry.get("fn") if isinstance(entry, dict) else None
        if not (isinstance(url, str) and url and isinstance(fn, str) and fn):
            raise EnvError("micromamba's solution has a package without a URL or file name")
        records.append(entry)
    return records


def solution_failure(text: str, fallback: str) -> EnvError:
    """Explain a failed solve through the ``critical`` log lines micromamba printed."""
    messages: list[str] = []
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        for entry in data.get("log_history") or []:
            if isinstance(entry, dict) and entry.get("level") == "critical":
                message = str(entry.get("message", "")).strip()
                if message:
                    messages.append(message)
    detail = "\n".join(messages).strip() or fallback
    return EnvError(
        f"micromamba could not solve the environment:\n{detail}",
        hint="Check the package names and the --platform value, or the network "
        "and conda mirror configuration (GE_CONDA_CHANNELS).",
    )


class Conda:
    def __init__(self, config: Config, micromamba: Path) -> None:
        self.config = config
        self.micromamba = micromamba

    def _env(self) -> dict[str, str]:
        # An activated conda/mamba environment exports CONDA_SUBDIR, CONDA_SOLVER,
        # CONDA_OVERRIDE_* and friends that would silently steer the solve, so the
        # child gets a clean slate and only the three variables ge owns.
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CONDA_", "MAMBA_"))}
        env["MAMBA_ROOT_PREFIX"] = str(self.config.mamba_root)
        env["CONDA_PKGS_DIRS"] = str(Path(self.config.mamba_root) / "pkgs")
        env["MAMBA_NO_BANNER"] = "1"
        # --no-rc skips .condarc but not MAMBA_* variables; libmamba's ssl_verify
        # accepts "false" (no verification) or the path of a CA bundle.
        if not self.config.ssl_verify:
            env["MAMBA_SSL_VERIFY"] = "false"
        elif self.config.ca_bundle:
            env["MAMBA_SSL_VERIFY"] = self.config.ca_bundle
        return env

    def create(self, prefix: Path, packages: list[str]) -> None:
        prefix.parent.mkdir(parents=True, exist_ok=True)
        command = [
            self.micromamba,
            "--no-rc",
            "create",
            "--yes",
            "--prefix",
            prefix,
            "--override-channels",
        ]
        for channel in self.config.channels:
            command.extend(["--channel", channel])
        command.extend(packages)

        step(f"solving conda-forge environment ({', '.join(packages)})")
        # The caller holds the global lock while this runs; a hung solve must not
        # hold it forever.
        run_stream(command, env=self._env(), timeout=self.config.defaults.solve_timeout)

    def solve(
        self, prefix: Path, packages: list[str], platform: Platform | None = None
    ) -> list[dict]:
        """Dry-run create: the solved records for *packages*, installing nothing.

        *platform* (another conda subdir, e.g. ``linux-64`` from a Windows
        machine) makes micromamba resolve for that platform instead of this one,
        which is how ``ge pack`` downloads a toolchain it cannot run.
        """
        command = [
            self.micromamba,
            "--no-rc",
            "create",
            "--yes",
            "--dry-run",
            "--json",
            "--prefix",
            prefix,
            "--override-channels",
        ]
        if platform is not None:
            command.extend(["--platform", platform.conda_subdir])
        for channel in self.config.channels:
            command.extend(["--channel", channel])
        command.extend(packages)

        target = f" for {platform.label}" if platform is not None else ""
        step(f"solving conda-forge environment{target} ({', '.join(packages)})")
        try:
            result = run_capture(
                command, env=self._env(), timeout=self.config.defaults.solve_timeout
            )
        except CommandError as exc:
            raise solution_failure(exc.output or "", exc.message) from exc
        return parse_solution(result.stdout or "")

    def install_files(self, prefix: Path, files: list[tuple[Path, str]]) -> None:
        """Create *prefix* offline from local package archives.

        Writes an explicit file naming every archive as a percent-encoded
        ``file:///`` URL with its SHA-256 digest and runs ``micromamba create
        --offline --file``: no repodata is fetched and nothing is downloaded.
        (micromamba only warns about a wrong digest for local files, so the
        caller verifies them beforehand.)
        """
        if not files:
            raise UsageError("no package archives given")
        missing = [str(archive) for archive, _digest in files if not archive.is_file()]
        if missing:
            raise EnvError(
                "package archive not found: " + ", ".join(missing),
                hint="The bundle is incomplete; pack it again or re-copy the archive.",
            )
        prefix.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="ge-explicit-") as temp:
            explicit = Path(temp) / "explicit.txt"
            lines = ["@EXPLICIT"]
            lines.extend(f"{archive.resolve().as_uri()}#{digest}" for archive, digest in files)
            write_text(explicit, "\n".join(lines) + "\n")
            command = [
                self.micromamba,
                "--no-rc",
                "create",
                "--yes",
                "--offline",
                "--prefix",
                prefix,
                "--file",
                explicit,
            ]
            step(f"installing {len(files)} conda packages offline")
            run_stream(command, env=self._env(), timeout=self.config.defaults.solve_timeout)

    def package_versions(self, prefix: Path) -> dict[str, str]:
        """Read installed package versions from conda-meta (no solver needed)."""
        versions: dict[str, str] = {}
        meta = prefix / "conda-meta"
        if not meta.is_dir():
            return versions
        for record in meta.glob("*.json"):
            try:
                data = json.loads(record.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            name = data.get("name")
            version = data.get("version")
            if isinstance(name, str) and isinstance(version, str):
                versions[name] = version
        return versions

    def lock_records(self, prefix: Path) -> list[dict]:
        """conda-meta records that carry a ``url`` and ``fn``: the prefix's lock.

        micromamba writes the repodata entry of every package it links into
        ``conda-meta/<name>-<version>-<build>.json``, so these records know the
        archive URL, its SHA-256 (when repodata had one) and the cache path of
        the tarball it was extracted from.
        """
        records: list[dict] = []
        meta = prefix / "conda-meta"
        if not meta.is_dir():
            return records
        for record in sorted(meta.glob("*.json"), key=lambda p: p.name):
            try:
                data = json.loads(record.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("url") and data.get("fn"):
                records.append(data)
        return records

    def explicit(self, prefix: Path, *, timeout: float = _EXPLICIT_TIMEOUT) -> list[str]:
        """The reproducible lock of *prefix*: one ``<url>#<sha256>`` line per package.

        ``micromamba create --file <these lines>`` reinstalls exactly these
        builds, which the ``name -> version`` table of :meth:`package_versions`
        cannot guarantee (build strings differ between solves).
        """
        result = run_capture(
            [self.micromamba, "--no-rc", "list", "--prefix", str(prefix), "--explicit"],
            env=self._env(),
            timeout=timeout,
        )
        return parse_explicit(result.stdout or result.stderr or "")

    def remove(self, prefix: Path) -> None:
        """Conda prefixes are disposable; deleting the directory is enough."""
        if prefix.exists():
            from .util import rmtree

            rmtree(prefix)
