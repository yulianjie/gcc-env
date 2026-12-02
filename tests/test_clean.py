"""Tests for ``ge clean`` (gcc_env.clean and its CLI wiring) plus the CLI polish
of the same round (``ge config`` footer, ``ge remove`` hint, ``ge bundle --dest`` help).

Each test maps to a defect from the fix-wave2 task:

1. ``ge remove`` frees almost nothing (prefixes are hard links into ``pkgs/``)
   and nothing reclaimed ``cache/downloads``, the uv cache, the package cache,
   or interpreters orphaned by a ``--python`` switch.
2. ``--dry-run`` must be side-effect free: no deletion, no external command,
   no directory created.
3. ``ge clean`` without a target is a usage error with an actionable hint.
4. ``ge config`` omitted ten variables and the whole bootstrap/timeout section.
5. ``ge remove`` did not tell the user about the kept package cache;
   ``bundle --dest`` did not say the directory must be dedicated.

Note on stderr: ``util._emit`` binds ``stream=sys.stderr`` at import time, so the
autouse fixture re-routes it to the live ``sys.stderr`` for capsys (see
test_cli_parsers.py for the full story).
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

import pytest

import gcc_env.clean as clean_module
import gcc_env.util as util
from gcc_env.bootstrap import _OVERRIDE_VARS, describe
from gcc_env.clean import Cleaner, referenced_interpreters
from gcc_env.cli import build_parser, main
from gcc_env.config import Config
from gcc_env.errors import CommandError, GeError

from .conftest import make_environment

# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _route_util_output_to_live_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    def _emit(text: str, *, stream=None) -> None:
        print(text, file=sys.stderr if stream is None else stream, flush=True)

    monkeypatch.setattr(util, "_emit", _emit)


@pytest.fixture
def messages(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the Cleaner's own info/warn calls instead of relying on stderr."""
    recorded: list[str] = []

    def recorder(kind: str):
        def _record(message: str) -> None:
            recorded.append(f"{kind}: {message}")

        return _record

    for kind in ("info", "warn"):
        monkeypatch.setattr(clean_module, kind, recorder(kind))
    return recorded


class RecordingRunner:
    """Stands in for util.run_stream: records (command, env) and runs nothing."""

    def __init__(self) -> None:
        self.calls: list[tuple[list, dict[str, str]]] = []

    def __call__(self, command, *, env=None, **kwargs) -> int:
        self.calls.append((list(command), dict(env or {})))
        return 0


@pytest.fixture
def runner() -> RecordingRunner:
    return RecordingRunner()


class FakeBootstrap:
    """Locates uv/micromamba at GE_ROOT's private paths without probing or downloading."""

    def __init__(self, config: Config) -> None:
        self.config = config

    def uv(self, *, install: bool = True) -> Path:
        return self.config.uv_path

    def micromamba(self, *, install: bool = True) -> Path:
        return self.config.micromamba_path


@pytest.fixture
def cli_root(monkeypatch: pytest.MonkeyPatch, config) -> Path:
    monkeypatch.setenv("GE_ROOT", str(config.root))
    return config.root


@pytest.fixture
def fake_tools(monkeypatch: pytest.MonkeyPatch, config: Config) -> Config:
    """Make cmd_clean's tool lookup succeed without touching PATH or the network."""
    monkeypatch.setattr("gcc_env.cli.Bootstrap", FakeBootstrap)
    return config


@pytest.fixture
def no_tools(monkeypatch: pytest.MonkeyPatch, config: Config) -> Config:
    """Point GE_UV/GE_MICROMAMBA at nothing so the lookup fails deterministically."""
    monkeypatch.setenv("GE_UV", str(config.root / "nowhere" / "uv"))
    monkeypatch.setenv("GE_MICROMAMBA", str(config.root / "nowhere" / "micromamba"))
    return config


def _write_pyvenv(venv_dir: Path, home: Path) -> None:
    """Point a venv's pyvenv.cfg at the interpreter living in *home*."""
    venv_dir.mkdir(parents=True, exist_ok=True)
    (venv_dir / "pyvenv.cfg").write_text(f"home = {home}\nversion = 3.12.1\n", encoding="utf-8")


def _interpreter(directory: Path, name: str) -> Path:
    root = directory / name
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "python3").write_bytes(b"x" * 100)
    return root


def _flat(text: str) -> str:
    """argparse wraps help text to the terminal width; compare whitespace-insensitively."""
    return " ".join(text.split())


def _q(command: list) -> str:
    """Quote a command exactly like Cleaner does for its summaries."""
    return shlex.join(str(part) for part in command)


def _subcommand_help(name: str) -> str:
    parser = build_parser()
    action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return next(choice.help for choice in action._choices_actions if choice.dest == name)


# ---------------------------------------------------------------------------
# 1. downloads()
# ---------------------------------------------------------------------------


def test_downloads_removes_every_cached_archive(config: Config, runner, messages) -> None:
    downloads = config.downloads_dir
    (downloads / "a.tar.bz2").write_bytes(b"a" * 10)
    (downloads / "b.zip").write_bytes(b"b" * 20)
    (downloads / "c.tar.gz.part").write_bytes(b"c" * 5)  # an interrupted download
    (downloads / "uv-x86_64-linux").mkdir()  # a half-extracted archive directory
    (downloads / "uv-x86_64-linux" / "uv").write_bytes(b"d" * 7)

    result = Cleaner(config, runner=runner).downloads()

    assert sorted(p.name for p in result.removed) == [
        "a.tar.bz2",
        "b.zip",
        "c.tar.gz.part",
        "uv-x86_64-linux",
    ]
    assert result.commands == []
    assert result.bytes_freed == 42
    assert list(downloads.iterdir()) == []
    assert len(messages) == 4
    assert all(m.startswith("info: removed download ") for m in messages)


def test_downloads_dry_run_lists_but_keeps_every_file(config: Config, runner, messages) -> None:
    downloads = config.downloads_dir
    (downloads / "a.tar.bz2").write_bytes(b"a" * 10)
    (downloads / "b.zip").write_bytes(b"b" * 20)

    result = Cleaner(config, runner=runner, dry_run=True).downloads()

    assert sorted(p.name for p in result.removed) == ["a.tar.bz2", "b.zip"]
    assert (downloads / "a.tar.bz2").is_file() and (downloads / "b.zip").is_file()
    assert len(messages) == 2
    assert all(m.startswith("info: would remove download ") for m in messages)


def test_downloads_without_cache_directory_is_a_noop(config: Config, runner) -> None:
    config.downloads_dir.rmdir()
    assert Cleaner(config, runner=runner).downloads().empty
    assert not config.downloads_dir.exists()


def test_downloads_keeps_going_when_one_entry_is_locked(
    config: Config, runner, messages, monkeypatch: pytest.MonkeyPatch
) -> None:
    (config.downloads_dir / "locked.zip").write_bytes(b"l")
    (config.downloads_dir / "free.zip").write_bytes(b"f")
    real_remove = clean_module._remove_entry

    def _locked(path: Path) -> None:
        if path.name == "locked.zip":
            raise PermissionError("file is in use")
        real_remove(path)

    monkeypatch.setattr(clean_module, "_remove_entry", _locked)

    result = Cleaner(config, runner=runner).downloads()

    assert [p.name for p in result.removed] == ["free.zip"]
    assert result.bytes_freed == 1
    assert (config.downloads_dir / "locked.zip").is_file()
    assert any(m.startswith("warn: could not remove download ") for m in messages)


# ---------------------------------------------------------------------------
# 2. pkgs()
# ---------------------------------------------------------------------------


def test_pkgs_runs_micromamba_clean_against_the_ge_package_cache(config: Config, runner) -> None:
    make_environment(config)
    micromamba = config.micromamba_path

    result = Cleaner(config, micromamba=micromamba, runner=runner).pkgs()

    assert len(runner.calls) == 1
    command, env = runner.calls[0]
    assert command == [micromamba, "--no-rc", "clean", "--all", "--yes"]
    assert env["MAMBA_ROOT_PREFIX"] == str(config.mamba_root)
    assert env["CONDA_PKGS_DIRS"] == str(config.mamba_root / "pkgs")
    assert result.removed == []
    assert result.commands == [shlex.join(str(part) for part in command)]
    # Nothing under envs/ was touched: the cache is cleaned, never an environment.
    assert config.env_dir("gcc14").joinpath("env.json").is_file()


def test_pkgs_reassures_that_hard_linked_environments_survive(
    config: Config, runner, messages
) -> None:
    make_environment(config, "gcc14")
    make_environment(config, "gcc13")

    Cleaner(config, micromamba=config.micromamba_path, runner=runner).pkgs()

    assert (
        "info: package cache is shared by 2 environments; hard-linked files stay in place"
        in messages
    )


def test_pkgs_is_quiet_without_environments(config: Config, runner, messages) -> None:
    Cleaner(config, micromamba=config.micromamba_path, runner=runner).pkgs()
    assert messages == []


def test_pkgs_without_micromamba_warns_and_skips(config: Config, runner, messages) -> None:
    result = Cleaner(config, micromamba=None, runner=runner).pkgs()
    assert result.empty
    assert runner.calls == []
    assert "warn: micromamba is not available; skipping" in messages


def test_pkgs_dry_run_reports_the_command_without_running_it(config: Config, runner) -> None:
    micromamba = config.micromamba_path
    result = Cleaner(config, micromamba=micromamba, runner=runner, dry_run=True).pkgs()
    assert runner.calls == []
    assert result.commands == [_q([micromamba, "--no-rc", "clean", "--all", "--yes"])]


# ---------------------------------------------------------------------------
# 3. uv_cache()
# ---------------------------------------------------------------------------


def test_uv_cache_runs_uv_cache_clean_with_the_ge_cache_dir(config: Config, runner) -> None:
    uv = config.uv_path

    result = Cleaner(config, uv=uv, runner=runner).uv_cache()

    assert len(runner.calls) == 1
    command, env = runner.calls[0]
    assert command == [uv, "cache", "clean"]
    assert env["UV_CACHE_DIR"] == str(config.uv_cache_dir)
    assert result.commands == [shlex.join(str(part) for part in command)]
    assert result.removed == []


def test_uv_cache_without_uv_warns_and_skips(config: Config, runner, messages) -> None:
    result = Cleaner(config, uv=None, runner=runner).uv_cache()
    assert result.empty
    assert runner.calls == []
    assert "warn: uv is not available; skipping" in messages


def test_uv_cache_dry_run_does_not_run_uv(config: Config, runner) -> None:
    uv = config.uv_path
    result = Cleaner(config, uv=uv, runner=runner, dry_run=True).uv_cache()
    assert runner.calls == []
    assert result.commands == [_q([uv, "cache", "clean"])]


# ---------------------------------------------------------------------------
# 4. python()
# ---------------------------------------------------------------------------


def test_python_removes_only_interpreters_no_venv_references(config: Config, runner) -> None:
    used = _interpreter(config.uv_python_dir, "cpython-3.12.1-linux-x86_64-gnu")
    orphan = _interpreter(config.uv_python_dir, "cpython-3.11.9-linux-x86_64-gnu")
    _write_pyvenv(make_environment(config).venv_dir, used)

    result = Cleaner(config, runner=runner).python()

    assert result.removed == [orphan]
    assert result.bytes_freed == 100
    assert used.is_dir()
    assert not orphan.exists()


def test_python_treats_a_bin_subdir_home_as_a_reference_to_the_interpreter(
    config: Config, runner
) -> None:
    used = _interpreter(config.uv_python_dir, "cpython-3.12.1-linux-x86_64-gnu")
    # uv on POSIX records `home = <interpreter>/bin`, not the interpreter root.
    _write_pyvenv(make_environment(config).venv_dir, used / "bin")

    assert Cleaner(config, runner=runner).python().empty
    assert used.is_dir()


def test_python_keeps_interpreters_of_parked_rebuilds(config: Config, runner) -> None:
    used = _interpreter(config.uv_python_dir, "cpython-3.12.1-linux-x86_64-gnu")
    # A leftover of an interrupted `create --force` may still be restored by hand.
    _write_pyvenv(config.envs_dir / ".old-gcc14-1234" / "venv", used)

    assert Cleaner(config, runner=runner).python().empty
    assert used.is_dir()


def test_python_matches_paths_regardless_of_spelling(config: Config, runner) -> None:
    used = _interpreter(config.uv_python_dir, "cpython-3.12.1-linux-x86_64-gnu")
    detour = used.parent / ".." / used.parent.name / used.name / "bin"
    _write_pyvenv(make_environment(config).venv_dir, detour)

    assert referenced_interpreters(config)
    assert Cleaner(config, runner=runner).python().empty
    assert used.is_dir()


def test_python_ignores_plain_files_in_the_python_directory(config: Config, runner) -> None:
    (config.uv_python_dir / "README.txt").write_text("not an interpreter", encoding="utf-8")

    assert Cleaner(config, runner=runner).python().empty
    assert (config.uv_python_dir / "README.txt").is_file()


def test_python_dry_run_keeps_the_orphan(config: Config, runner, messages) -> None:
    orphan = _interpreter(config.uv_python_dir, "cpython-3.11.9-linux-x86_64-gnu")

    result = Cleaner(config, runner=runner, dry_run=True).python()

    assert result.removed == [orphan]
    assert orphan.is_dir()
    assert messages == [f"info: would remove interpreter {orphan} (100 B)"]


def test_python_without_python_directory_is_a_noop(config: Config, runner) -> None:
    config.uv_python_dir.rmdir()
    assert Cleaner(config, runner=runner).python().empty
    assert not config.uv_python_dir.exists()


# ---------------------------------------------------------------------------
# 5. CLI: registration, usage error, dry run
# ---------------------------------------------------------------------------


def test_clean_parser_accepts_the_documented_flags() -> None:
    def flags(argv: list[str]) -> tuple[bool, ...]:
        args = build_parser().parse_args(argv)
        return (args.downloads, args.uv, args.pkgs, args.python, args.all, args.dry_run)

    assert flags(["clean"]) == (False, False, False, False, False, False)
    assert flags(["clean", "--downloads", "--uv", "--pkgs", "--python"]) == (
        True,
        True,
        True,
        True,
        False,
        False,
    )
    assert flags(["clean", "--all", "--dry-run"]) == (False, False, False, False, True, True)


def test_clean_is_registered_with_the_documented_help(capsys) -> None:
    assert _subcommand_help("clean") == (
        "reclaim disk space from caches and orphaned Python interpreters"
    )
    with pytest.raises(SystemExit) as exc:
        main(["clean", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--downloads", "--uv", "--pkgs", "--python", "--all", "--dry-run"):
        assert flag in out
    assert "delete nothing, run no external command" in _flat(out)


def test_clean_without_a_target_is_a_usage_error_with_hint(cli_root: Path, capsys) -> None:
    assert main(["clean"]) == 2
    err = capsys.readouterr().err
    assert "nothing to clean was selected" in err
    assert "Pass --downloads, --uv, --pkgs, --python, or --all." in err


def test_clean_downloads_dry_run_keeps_files_and_runs_nothing(
    cli_root: Path, config: Config, capsys, runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = config.downloads_dir / "micromamba-linux-64.tar.bz2"
    archive.write_bytes(b"m" * 1024)
    monkeypatch.setattr(clean_module, "run_stream", runner)

    assert main(["clean", "--downloads", "--dry-run"]) == 0

    err = capsys.readouterr().err
    assert archive.is_file()
    assert runner.calls == []
    assert f"would remove download {archive} (1.0 KiB)" in err
    assert "downloads: would remove 1 item(s) (1.0 KiB)" in err
    assert "dry run: would remove 1 item(s) (1.0 KiB); nothing was changed" in err


def test_clean_all_dry_run_runs_no_external_command(
    cli_root: Path, config: Config, capsys, runner, monkeypatch: pytest.MonkeyPatch, fake_tools
) -> None:
    make_environment(config)
    _interpreter(config.uv_python_dir, "cpython-3.11.9-linux-x86_64-gnu")  # an orphan
    monkeypatch.setattr(clean_module, "run_stream", runner)

    assert main(["clean", "--all", "--dry-run"]) == 0

    err = capsys.readouterr().err
    assert runner.calls == []
    assert config.uv_python_dir.joinpath("cpython-3.11.9-linux-x86_64-gnu").is_dir()
    assert f"would run {_q([config.uv_path, 'cache', 'clean'])}" in err
    assert f"would run {_q([config.micromamba_path, '--no-rc', 'clean', '--all', '--yes'])}" in err
    assert "package cache is shared by 1 environments; hard-linked files stay in place" in err
    assert "python interpreters: would remove 1 item(s) (100 B)" in err
    assert "dry run: would remove 1 item(s) (100 B); would run 2 cache command(s)" in err
    assert "nothing was changed" in err


def test_clean_all_reclaims_caches_and_orphans_but_never_environments(
    cli_root: Path, config: Config, capsys, runner, monkeypatch: pytest.MonkeyPatch, fake_tools
) -> None:
    env = make_environment(config)
    (config.downloads_dir / "uv.tar.gz").write_bytes(b"u" * 10)
    orphan = _interpreter(config.uv_python_dir, "cpython-3.11.9-linux-x86_64-gnu")
    monkeypatch.setattr(clean_module, "run_stream", runner)

    assert main(["clean", "--all"]) == 0

    err = capsys.readouterr().err
    assert not config.downloads_dir.joinpath("uv.tar.gz").exists()
    assert not orphan.exists()
    assert env.meta_path.is_file() and env.cc.is_file()  # untouched
    assert [command for command, _env in runner.calls] == [
        [config.uv_path, "cache", "clean"],
        [config.micromamba_path, "--no-rc", "clean", "--all", "--yes"],
    ]
    assert "downloads: removed 1 item(s) (10 B)" in err
    assert "python interpreters: removed 1 item(s) (100 B)" in err
    assert "removed 2 item(s) (110 B); ran 2 cache command(s)" in err
    assert "dry run" not in err


def test_clean_pkgs_only_runs_micromamba_and_leaves_uv_alone(
    cli_root: Path, config: Config, capsys, runner, monkeypatch: pytest.MonkeyPatch, fake_tools
) -> None:
    monkeypatch.setattr(clean_module, "run_stream", runner)

    assert main(["clean", "--pkgs"]) == 0

    err = capsys.readouterr().err
    assert [command for command, _env in runner.calls] == [
        [config.micromamba_path, "--no-rc", "clean", "--all", "--yes"]
    ]
    assert "package cache: ran " in err and "ran 1 cache command(s)" in err
    assert "uv cache" not in err  # --uv was not requested: not even looked up


def test_clean_reports_a_missing_tool_instead_of_failing(
    cli_root: Path, capsys, runner, monkeypatch: pytest.MonkeyPatch, no_tools: Config
) -> None:
    monkeypatch.setattr(clean_module, "run_stream", runner)

    assert main(["clean", "--uv", "--pkgs"]) == 0

    err = capsys.readouterr().err
    assert runner.calls == []
    assert "uv is not available" in err and "skipping" in err
    assert "micromamba is not available" in err
    assert "nothing to clean" in err


def test_clean_dry_run_on_a_fresh_root_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    fresh = tmp_path / "fresh-root"
    monkeypatch.setenv("GE_ROOT", str(fresh))
    monkeypatch.setattr("gcc_env.cli.Bootstrap", FakeBootstrap)

    assert main(["clean", "--all", "--dry-run"]) == 0

    err = capsys.readouterr().err
    assert "would run 2 cache command(s); nothing was changed" in err
    assert "downloads: nothing to remove" in err
    assert not fresh.exists()


def test_clean_runner_failure_is_reported_as_a_ge_error(
    cli_root: Path, capsys, monkeypatch: pytest.MonkeyPatch, fake_tools
) -> None:
    def failing(command, *, env=None, **kwargs) -> int:
        # Like util.run_stream, which resolves argv to strings before raising.
        raise CommandError([str(part) for part in command], 3, "cannot clean")

    monkeypatch.setattr(clean_module, "run_stream", failing)

    assert main(["clean", "--uv"]) == 1
    err = capsys.readouterr().err
    assert "command failed (exit code 3)" in err and "cache clean" in err


def test_ge_error_from_tool_lookup_is_a_skip_not_a_traceback(
    cli_root: Path, capsys, runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken private binary must turn into a skip, never a traceback."""

    class BrokenBootstrap(FakeBootstrap):
        def uv(self, *, install: bool = True) -> Path:
            raise GeError("uv at X is not runnable")

    monkeypatch.setattr("gcc_env.cli.Bootstrap", BrokenBootstrap)
    monkeypatch.setattr(clean_module, "run_stream", runner)

    assert main(["clean", "--uv"]) == 0
    err = capsys.readouterr().err
    assert "uv is not available (uv at X is not runnable); skipping" in err
    assert "nothing to clean" in err


# ---------------------------------------------------------------------------
# 6. ge config: bootstrap section, timeouts, complete variable list
# ---------------------------------------------------------------------------


def test_config_prints_bootstrap_pins_timeouts_and_every_variable(
    cli_root: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in _OVERRIDE_VARS:
        monkeypatch.delenv(name, raising=False)
    data = Config.load().as_dict()

    assert main(["config"]) == 0

    out = capsys.readouterr().out
    bootstrap = data["bootstrap"]
    assert "bootstrap:" in out
    assert f"uv              : {bootstrap['uv_version']}" in out
    assert f"micromamba      : {bootstrap['micromamba_version']}" in out
    assert f"(sha256 {bootstrap['uv_sha256'][:12]})" in out
    assert f"(sha256 {bootstrap['micromamba_sha256'][:12]})" in out
    assert "overrides       : none" in out
    assert f"download timeout : {data['download_timeout']:g} s" in out
    assert f"solve timeout    : {data['solve_timeout']:g} s" in out
    assert f"venv timeout     : {data['venv_timeout']:g} s" in out
    for name in ("GE_UV_SHA256", "GE_SOLVE_TIMEOUT", "GE_MICROMAMBA_URL", "GE_NO_COLOR"):
        assert name in out
    # The footer stays complete relative to what bootstrap.py actually reads.
    for name in _OVERRIDE_VARS:
        assert name in out, name
    # The layout that earlier tests rely on is unchanged.
    assert f"root             : {cli_root}" in out


def test_config_lists_active_overrides_with_redacted_credentials(
    cli_root: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_UV_VERSION", "0.99.0")
    monkeypatch.setenv("GE_MICROMAMBA_URL", "https://user:token@mirror.example/mm")

    assert main(["config"]) == 0

    out = capsys.readouterr().out
    assert "uv              : 0.99.0" in out
    assert "overrides       :" in out
    assert "GE_UV_VERSION=0.99.0" in out
    assert "GE_MICROMAMBA_URL=https://***@mirror.example/mm" in out
    assert "overrides       : none" not in out


def test_config_json_is_unchanged_and_has_the_bootstrap_key(cli_root: Path, capsys) -> None:
    assert main(["config", "--json"]) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["root"] == str(cli_root)
    assert data["bootstrap"] == describe(Config.load().platform)
    assert captured.err == ""  # no human-readable output mixed in


def test_config_reports_the_tls_policy(
    cli_root: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["config"]) == 0
    out = capsys.readouterr().out
    assert "tls verify       : on" in out
    assert "ca bundle        : -" in out
    for name in ("GE_SSL_VERIFY", "GE_CA_BUNDLE"):
        assert name in out  # the footer names every variable ge reads

    bundle = cli_root / "corp-ca.pem"
    bundle.write_text("", encoding="utf-8")
    monkeypatch.setenv("GE_CA_BUNDLE", str(bundle))
    monkeypatch.setenv("GE_SSL_VERIFY", "false")

    assert main(["config"]) == 0
    captured = capsys.readouterr()
    assert "tls verify       : off (insecure)" in captured.out
    assert f"ca bundle        : {bundle.resolve()}" in captured.out
    assert "    GE_SSL_VERIFY=false" in captured.out  # listed under overrides
    assert "TLS certificate verification is disabled" in captured.err


# ---------------------------------------------------------------------------
# 7. ge remove hint and ge bundle --dest help
# ---------------------------------------------------------------------------


def test_remove_hints_at_ge_clean_pkgs(
    cli_root: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed: list[str] = []

    def fake_remove(self, name: str, *, yes: bool = False) -> None:
        removed.append(name)

    monkeypatch.setattr("gcc_env.envs.EnvManager.remove", fake_remove)

    assert main(["remove", "gcc14", "--yes"]) == 0

    assert removed == ["gcc14"]
    assert "cached packages kept; run 'ge clean --pkgs' to reclaim space" in (
        capsys.readouterr().err
    )


def test_rm_alias_gets_the_same_hint(
    cli_root: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("gcc_env.envs.EnvManager.remove", lambda self, name, *, yes=False: None)
    assert main(["rm", "gcc14", "-y"]) == 0
    assert "ge clean --pkgs" in capsys.readouterr().err


def test_bundle_dest_help_mentions_dedicated_directory(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["bundle", "--help"])
    assert exc.value.code == 0
    out = _flat(capsys.readouterr().out)
    assert "must be a dedicated directory" in out
    assert "--force replaces only bin/ and lib/" in out
