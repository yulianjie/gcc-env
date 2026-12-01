"""``ge clean``: reclaim disk space from caches and orphaned Python interpreters.

``ge remove`` deletes only the environment prefix, which is mostly a tree of
hard links into the shared ``mamba/pkgs/`` cache, so almost no disk space comes
back.  The bootstrap archives in ``cache/downloads/``, the uv cache, conda
packages no prefix references any more, and uv-managed interpreters under
``python/`` that no ``pyvenv.cfg`` points at are never reclaimed by anything
else.  :class:`Cleaner` wraps each of those targets in one method that either
acts or, on a dry run, only reports what it would do.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .conda import Conda
from .config import Config
from .util import format_bytes, info, rmtree, run_stream, warn
from .uvtools import Uv

Runner = Callable[..., int]
"""Signature of :func:`gcc_env.util.run_stream`; injectable for tests."""


@dataclass
class CleanResult:
    """What one cleaner step did (or, on a dry run, would do).

    ``removed`` lists deleted paths, ``commands`` the shell-quoted external
    commands that were (or would be) run, and ``bytes_freed`` the apparent size
    of the removed paths.
    """

    removed: list[Path] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    bytes_freed: int = 0

    @property
    def empty(self) -> bool:
        return not self.removed and not self.commands


# ---------------------------------------------------------------------------
# Filesystem helpers (best effort: a cleanup must never fail on odd entries)
# ---------------------------------------------------------------------------


def _size_of(path: Path) -> int:
    """Apparent size of a file or directory tree in bytes; 0 when unreadable."""
    try:
        stat = path.lstat()
    except OSError:
        return 0
    if path.is_symlink() or not path.is_dir():
        return stat.st_size
    total = 0
    for directory, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except OSError:
                pass
    return total


def _remove_entry(path: Path) -> None:
    """Delete a file, symlink, or directory tree."""
    if path.is_dir() and not path.is_symlink():
        rmtree(path)
    else:
        path.unlink()


def _path_key(path: Path) -> str:
    """Canonical comparison key (absolute, case-folded on Windows)."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    return os.path.normcase(str(resolved))


def installed_environments(config: Config) -> list[Path]:
    """Environment roots under ``envs/`` using the same rule as ``EnvManager.list``."""
    if not config.envs_dir.is_dir():
        return []
    return [
        entry
        for entry in sorted(config.envs_dir.iterdir(), key=lambda p: p.name.lower())
        if entry.is_dir() and not entry.name.startswith(".") and (entry / "env.json").is_file()
    ]


def referenced_interpreters(config: Config) -> set[str]:
    """Keys (see :func:`_path_key`) of interpreter directories still in use.

    uv writes ``home = <interpreter>/bin`` into ``pyvenv.cfg`` on POSIX and the
    interpreter root on Windows, so both the recorded directory and its parent
    count as referenced.  Dot-directories left behind by an interrupted
    ``create --force`` are scanned on purpose: a parked ``.old-*`` environment
    may still be restored, so its interpreter must survive.
    """
    referenced: set[str] = set()
    if not config.envs_dir.is_dir():
        return referenced
    for cfg in config.envs_dir.glob("*/venv/pyvenv.cfg"):
        try:
            lines = cfg.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            key, separator, value = line.partition("=")
            if separator and key.strip().lower() == "home" and value.strip():
                home = Path(value.strip())
                referenced.add(_path_key(home))
                referenced.add(_path_key(home.parent))
    return referenced


# ---------------------------------------------------------------------------
# Cleaner
# ---------------------------------------------------------------------------


class Cleaner:
    """Reclaim disk space under ``GE_ROOT``; ``dry_run`` only reports."""

    def __init__(
        self,
        config: Config,
        *,
        micromamba: Path | None = None,
        uv: Path | None = None,
        runner: Runner | None = None,
        dry_run: bool = False,
    ) -> None:
        self.config = config
        self.micromamba = micromamba
        self.uv = uv
        # Resolved at construction time so tests can monkeypatch gcc_env.clean.run_stream.
        self.runner: Runner = runner if runner is not None else run_stream
        self.dry_run = dry_run

    # -- caches ---------------------------------------------------------
    def downloads(self) -> CleanResult:
        """Delete every cached bootstrap archive in ``cache/downloads``."""
        result = CleanResult()
        directory = self.config.downloads_dir
        if not directory.is_dir():
            return result
        for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
            self._discard(entry, "download", result)
        return result

    def uv_cache(self) -> CleanResult:
        """Prune the uv cache with ``uv cache clean`` (``UV_CACHE_DIR`` is honoured)."""
        if self.uv is None:
            warn("uv is not available; skipping")
            return CleanResult()
        env = Uv(self.config, self.uv)._env()
        summary = self._run([self.uv, "cache", "clean"], env)
        return CleanResult(commands=[summary])

    def pkgs(self) -> CleanResult:
        """Prune the conda package cache with ``micromamba clean --all --yes``.

        Installed prefixes are hard links into ``pkgs/``; conda's clean only
        drops tarballs and extracted packages that no prefix references, so no
        environment is touched.  Reassure the user of that before it runs.
        """
        if self.micromamba is None:
            warn("micromamba is not available; skipping")
            return CleanResult()
        count = len(installed_environments(self.config))
        if count:
            info(
                f"package cache is shared by {count} environments; hard-linked files stay in place"
            )
        env = Conda(self.config, self.micromamba)._env()
        summary = self._run([self.micromamba, "--no-rc", "clean", "--all", "--yes"], env)
        return CleanResult(commands=[summary])

    # -- interpreters ---------------------------------------------------
    def python(self) -> CleanResult:
        """Delete uv-managed interpreters under ``python/`` that no venv references."""
        result = CleanResult()
        directory = self.config.uv_python_dir
        if not directory.is_dir():
            return result
        referenced = referenced_interpreters(self.config)
        for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_symlink() or not entry.is_dir():
                continue  # only ge-owned interpreter directories; never links or files
            if _path_key(entry) in referenced:
                continue
            self._discard(entry, "interpreter", result)
        return result

    # -- primitives -----------------------------------------------------
    def _discard(self, path: Path, label: str, result: CleanResult) -> None:
        """Remove *path* (or report it on a dry run) and account for it in *result*."""
        size = _size_of(path)
        if self.dry_run:
            info(f"would remove {label} {path} ({format_bytes(size)})")
        else:
            try:
                _remove_entry(path)
            except OSError as exc:
                warn(f"could not remove {label} {path}: {exc}")
                return
            info(f"removed {label} {path} ({format_bytes(size)})")
        result.removed.append(path)
        result.bytes_freed += size

    def _run(self, command: list, env: dict[str, str]) -> str:
        """Run *command* through the runner unless this is a dry run; return its summary."""
        summary = shlex.join(str(part) for part in command)
        if not self.dry_run:
            self.runner(command, env=env)
        return summary
