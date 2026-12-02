"""Thin wrapper around micromamba and conda prefix metadata."""

from __future__ import annotations

import os
from pathlib import Path

from .config import Config
from .util import run_capture, run_stream, step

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

    def package_versions(self, prefix: Path) -> dict[str, str]:
        """Read installed package versions from conda-meta (no solver needed)."""
        versions: dict[str, str] = {}
        meta = prefix / "conda-meta"
        if not meta.is_dir():
            return versions
        import json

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
