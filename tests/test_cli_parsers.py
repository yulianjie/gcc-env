"""Tests for the cli.py manual parsers (cc/c++/g++/run), help text and main().

Each test maps to a specific defect listed in the fix-cli task:

1. ``ge g++`` invoked the C compiler instead of the C++ one.
2. The EXAMPLES block advertised ``ge bundle ./app ./dist``, which argparse rejects.
3. ``ge run NAME cmd`` (missing ``--``) silently tried to execute NAME as a program.
4. ``--runtime`` was not validated in the manual compiler parser.
5. ``main()`` had three copies of the exception handling and no ``OSError`` fallback.
6. Every command, including read-only ones, created the full ``~/.ge`` layout.
7. ``--auto`` was labelled "internal" yet shown in ``ge activate --help``.
8. ``_print_hook_hint`` sent cmd.exe users to ``shell-init --install``, which fails for cmd.
9. Commands accept unambiguous prefixes (``ge a gcc13`` = ``ge activate gcc13``).

Note on stderr: ``util._emit`` binds ``stream=sys.stderr`` as a default argument at
import time, so pytest's capture (which swaps ``sys.stderr``) never sees gcc-env's
messages. The autouse fixture below re-routes ``_emit`` to the live ``sys.stderr``.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

import pytest

from gcc_env import cli
from gcc_env.cli import (
    EXAMPLES,
    _command_names,
    _compiler_command,
    _expand_abbreviation,
    _print_hook_hint,
    build_parser,
    main,
)
from gcc_env.errors import GeError, UsageError

from .conftest import make_environment

# Compiler aliases routed by argv[0] in main(); they bypass argparse entirely.
_COMPILER_ALIASES = {"cc", "c++", "gcc", "g++"}


@pytest.fixture(autouse=True)
def _route_util_output_to_live_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make gcc-env's info/hint/error messages visible to capsys/capsys.

    ``util._emit`` binds ``stream=sys.stderr`` as a *default argument*, i.e. at
    import time, so the module's original stderr object is used regardless of
    what pytest later installs as ``sys.stderr``. Redirect the emitter to the
    live ``sys.stderr`` for the duration of each test.
    """
    import gcc_env.util as util

    def _emit(text: str, *, stream=None) -> None:
        print(text, file=sys.stderr if stream is None else stream, flush=True)

    monkeypatch.setattr(util, "_emit", _emit)


@pytest.fixture
def cli_root(monkeypatch: pytest.MonkeyPatch, config) -> Path:
    monkeypatch.setenv("GE_ROOT", str(config.root))
    # Keep the shell-session machinery out of the picture unless a test opts in.
    monkeypatch.delenv("GE_SESSION", raising=False)
    monkeypatch.delenv("GE_SHELL", raising=False)
    monkeypatch.delenv("GE_ACTIVE", raising=False)
    return config.root


@pytest.fixture
def installed_env(cli_root: Path, config):
    env = make_environment(config)
    config.current_path.write_text(env.name + "\n", encoding="utf-8")
    return env


def _q(path: Path) -> str:
    """Quote a path exactly like shlex.join does for a single argument."""
    return shlex.quote(str(path))


# ---------------------------------------------------------------------------
# 1. ge g++ must drive the C++ compiler
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["cc", "gcc"])
def test_c_aliases_use_cc(capsys: pytest.CaptureFixture[str], installed_env, kind: str) -> None:
    # "-c" (compile only) suppresses link-time runtime flags -> exact command.
    code = _compiler_command(kind, ["--print-command", "-c", "main.c"])
    assert code == 0
    assert capsys.readouterr().out.strip() == shlex.join([str(installed_env.cc), "-c", "main.c"])


@pytest.mark.parametrize("kind", ["c++", "g++"])
def test_cxx_aliases_use_cxx(capsys: pytest.CaptureFixture[str], installed_env, kind: str) -> None:
    code = _compiler_command(kind, ["--print-command", "-c", "main.cpp"])
    assert code == 0
    assert capsys.readouterr().out.strip() == shlex.join([str(installed_env.cxx), "-c", "main.cpp"])


def test_gxx_does_not_fall_back_to_c_compiler(capsys, installed_env) -> None:
    """Regression: ``g++`` used to select ``env.cc`` (no libstdc++ linkage)."""
    assert installed_env.cc != installed_env.cxx
    _compiler_command("g++", ["--print-command", "main.cpp"])
    printed = capsys.readouterr().out.strip()
    assert printed.startswith(_q(installed_env.cxx))
    assert str(installed_env.cc) not in printed
    # Linking a C++ program with the *static* policy must add the runtime flags
    # (-static-libgcc on every platform; macOS uses the system libc++).
    assert "-static-libgcc" in printed


def test_gxx_via_main_routes_to_cxx(capsys, installed_env) -> None:
    assert main(["g++", "--print-command", "-c", "main.cpp"]) == 0
    assert capsys.readouterr().out.strip().startswith(_q(installed_env.cxx))


def test_gcc_via_main_routes_to_cc(capsys, installed_env) -> None:
    assert main(["gcc", "--print-command", "-c", "main.c"]) == 0
    assert capsys.readouterr().out.strip().startswith(_q(installed_env.cc))


@pytest.mark.parametrize(
    ("kind", "language"),
    [("cc", "C"), ("gcc", "C"), ("c++", "C++"), ("g++", "C++")],
)
def test_compiler_help_mentions_right_language(capsys, kind: str, language: str) -> None:
    assert main([kind, "--help"]) == 0
    out = capsys.readouterr().out
    assert f"Compile {language} with a gcc-env toolchain" in out
    assert f"usage: ge {kind}" in out
    # The other language must not leak into the help text.
    other = "C++" if language == "C" else "Compile C "
    assert other not in out


# ---------------------------------------------------------------------------
# 2. Every example in the top-level help must be a valid command line
# ---------------------------------------------------------------------------


def _example_lines() -> list[str]:
    """Return the 'ge ...' command prefix of every example line."""
    lines = []
    for raw in EXAMPLES.splitlines():
        line = raw.strip()
        if not line.startswith("ge "):
            continue
        # The description column follows two+ spaces; splitting there keeps
        # quoted arguments (e.g. eval "...") intact.
        lines.append(line.split("  ", 1)[0].strip())
    return lines


def test_examples_contain_the_bundle_command() -> None:
    assert "ge bundle ./app --dest ./dist" in EXAMPLES
    assert "ge bundle ./app ./dist" not in EXAMPLES


def test_bundle_example_parses() -> None:
    args = build_parser().parse_args(["bundle", "./app", "--dest", "./dist"])
    assert args.command == "bundle"
    assert args.binary == Path("./app")
    assert args.dest == Path("./dist")


def test_old_bundle_positional_form_is_rejected() -> None:
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["bundle", "./app", "./dist"])
    assert exc.value.code == 2


def test_every_example_is_parseable() -> None:
    assert len(_example_lines()) >= 10
    checked = 0
    for command_text in _example_lines():
        tokens = shlex.split(command_text, posix=True)
        assert tokens[0] == "ge", command_text
        if tokens[1] in _COMPILER_ALIASES:
            # Handled by the manual parser in main(); checked separately below.
            continue
        args = build_parser().parse_args(tokens[1:])
        assert args.command is not None, command_text
        checked += 1
    assert checked >= 10


def test_compiler_examples_are_accepted_by_manual_parser(capsys, installed_env) -> None:
    found = 0
    for command_text in _example_lines():
        tokens = shlex.split(command_text, posix=True)
        if tokens[1] not in _COMPILER_ALIASES:
            continue
        found += 1
        # --print-command is a ge option, so it goes before the compiler args.
        assert main([tokens[1], "--print-command", *tokens[2:]]) == 0, command_text
        assert capsys.readouterr().out.strip()
    assert found >= 1


# ---------------------------------------------------------------------------
# 3. ge run: single '--' handling and a helpful error when it is missing
# ---------------------------------------------------------------------------


def _recording_run(calls: list[list[str]]):
    def fake_run(argv, *, env=None, cwd=None):
        calls.append(list(argv))
        return 0

    return fake_run


def test_run_missing_separator_points_at_environment(
    capsys: pytest.CaptureFixture[str], installed_env
) -> None:
    code = main(["run", "gcc14", "cmake", "--version"])
    assert code == 2
    err = capsys.readouterr().err
    assert "pass '--' before the command" in err
    assert "Use 'ge run gcc14 -- cmake --version'." in err
    assert "command failed" not in err


def test_run_missing_separator_does_not_execute_anything(
    monkeypatch: pytest.MonkeyPatch, installed_env
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "run_inherit", _recording_run(calls))
    assert main(["run", "gcc14", "cmake"]) == 2
    assert calls == []


def test_run_unknown_first_word_still_runs_as_command(
    monkeypatch: pytest.MonkeyPatch, installed_env
) -> None:
    """A non-environment first word keeps the legacy 'command' meaning."""
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "run_inherit", _recording_run(calls))
    assert main(["run", "definitely-not-an-env-xyz", "--version"]) == 0
    assert calls == [["definitely-not-an-env-xyz", "--version"]]


def test_run_other_installed_env_without_separator_is_also_flagged(
    capsys: pytest.CaptureFixture[str], config, installed_env
) -> None:
    make_environment(config, name="gcc13")
    assert main(["run", "gcc13", "cmake"]) == 2
    assert "Use 'ge run gcc13 -- cmake'." in capsys.readouterr().err


def test_run_with_separator_passes_only_the_command(
    monkeypatch: pytest.MonkeyPatch, installed_env
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "run_inherit", _recording_run(calls))
    assert main(["run", "gcc14", "--", "cmake", "--version"]) == 0
    assert calls == [["cmake", "--version"]]


def test_run_bare_separator_uses_current_env(
    monkeypatch: pytest.MonkeyPatch, installed_env
) -> None:
    seen: dict = {}

    def fake_run(argv, *, env=None, cwd=None):
        seen["argv"] = list(argv)
        seen["env"] = env
        return 0

    monkeypatch.setattr(cli, "run_inherit", fake_run)
    assert main(["run", "--", "cmake"]) == 0
    assert seen["argv"] == ["cmake"]
    assert seen["env"]["CC"] == str(installed_env.cc)


def test_run_separator_is_stripped_exactly_once(
    monkeypatch: pytest.MonkeyPatch, installed_env
) -> None:
    """With no NAME, a single leading '--' is consumed and the rest passes through."""
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "run_inherit", _recording_run(calls))
    assert main(["run", "--", "--", "cmake"]) == 0
    assert calls == [["--", "cmake"]]
    # With NAME, everything after the first '--' is the command (verbatim).
    assert main(["run", "gcc14", "--", "--flag", "cmake"]) == 0
    assert calls[-1] == ["--flag", "cmake"]


@pytest.mark.parametrize(
    "prefix",
    [["--env", "gcc14"], ["-e", "gcc14"], ["--env=gcc14"]],
)
def test_run_env_flag_still_works(
    monkeypatch: pytest.MonkeyPatch, installed_env, prefix: list[str]
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "run_inherit", _recording_run(calls))
    assert main(["run", *prefix, "--", "ninja"]) == 0
    assert calls == [["ninja"]]
    # ... and without the separator the rest is the command, as before.
    assert main(["run", *prefix, "ninja", "-v"]) == 0
    assert calls[-1] == ["ninja", "-v"]


def test_run_no_command_is_a_usage_error(capsys, cli_root: Path) -> None:
    assert main(["run", "gcc14", "--"]) == 2
    err = capsys.readouterr().err
    assert "no command given" in err
    assert "usage: ge run [NAME] [--] <command> [args...]" in err


def test_run_help(capsys: pytest.CaptureFixture[str], cli_root: Path) -> None:
    assert main(["run", "--help"]) == 0
    out = capsys.readouterr().out
    assert "usage: ge run [NAME] [--] <command> [args...]" in out
    assert "ge run gcc13 -- cmake --version" in out


# ---------------------------------------------------------------------------
# 4. --runtime is validated by the manual parser
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tokens",
    [
        ["--runtime", "foo", "--", "x.cpp"],
        ["--runtime=foo", "--", "x.cpp"],
        ["--runtime", "Static", "--", "x.cpp"],
        ["--runtime", "", "--", "x.cpp"],
    ],
)
def test_compiler_rejects_invalid_runtime(installed_env, tokens: list[str]) -> None:
    with pytest.raises(UsageError) as exc:
        _compiler_command("c++", tokens)
    assert exc.value.exit_code == 2
    assert "invalid runtime policy" in exc.value.message
    assert "static, shared, or bundle" in (exc.value.hint or "")


@pytest.mark.parametrize("runtime", ["static", "shared", "bundle"])
def test_compiler_accepts_valid_runtime(
    capsys: pytest.CaptureFixture[str], installed_env, runtime: str
) -> None:
    assert _compiler_command("c++", ["--runtime", runtime, "--print-command", "x.cpp"]) == 0
    assert capsys.readouterr().out.strip()


def test_runtime_validation_happens_before_env_lookup(monkeypatch, cli_root) -> None:
    """The value is rejected even when no environment exists yet."""
    with pytest.raises(UsageError):
        _compiler_command("cc", ["--runtime", "foo", "--", "x.c"])


def test_invalid_runtime_is_reported_through_main(capsys, installed_env) -> None:
    assert main(["c++", "--runtime", "foo", "--", "x.cpp"]) == 2
    err = capsys.readouterr().err
    assert "invalid runtime policy 'foo'" in err
    assert "Traceback" not in err


# ---------------------------------------------------------------------------
# 5. main() has one exception funnel with an OSError fallback
# ---------------------------------------------------------------------------


def test_oserror_is_reported_without_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cli_root: Path
) -> None:
    def boom(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(cli.Config, "load", staticmethod(boom))
    assert main(["list"]) == 1
    err = capsys.readouterr().err
    assert "denied" in err
    assert "PermissionError" in err
    assert "Traceback" not in err


def test_oserror_from_compiler_path_is_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], installed_env
) -> None:
    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(cli, "_manager", boom)
    assert main(["cc", "x.c"]) == 1
    err = capsys.readouterr().err
    assert "disk full" in err
    assert "Traceback" not in err


def test_oserror_from_run_path_is_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], cli_root: Path
) -> None:
    def boom(*args, **kwargs):
        raise OSError("no space left")

    monkeypatch.setattr(cli, "run_inherit", boom)
    # `--` alone with no environment: _resolve raises EnvError (exit 1) first,
    # so install one to reach run_inherit.
    config = cli.Config.load()
    make_environment(config)
    assert main(["run", "--", "cmake"]) == 1
    err = capsys.readouterr().err
    assert "no space left" in err
    assert "Traceback" not in err


def test_unknown_command_exit_code_is_unchanged(
    capsys: pytest.CaptureFixture[str], cli_root: Path
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["nonexistent-cmd"])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_ge_error_exit_codes_are_preserved(
    capsys: pytest.CaptureFixture[str], cli_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No environments installed -> EnvError (exit 1) from `ge current`.
    assert main(["current"]) == 1
    assert "no environment selected" in capsys.readouterr().err
    # Invalid config value -> UsageError (exit 2).
    monkeypatch.setenv("GE_RUNTIME", "bogus")
    assert main(["list"]) == 2
    assert "invalid runtime policy" in capsys.readouterr().err
    # Usage errors from the argparse dispatch keep exit code 2.
    monkeypatch.delenv("GE_RUNTIME")
    assert main(["shell-init", "--install", "--uninstall"]) == 2
    assert "mutually exclusive" in capsys.readouterr().err


def test_run_helper_shares_ge_error_formatting(capsys) -> None:
    def raise_usage() -> int:
        raise UsageError("bad usage", hint="do this instead")

    assert cli._run(raise_usage) == 2
    err = capsys.readouterr().err
    assert "bad usage" in err
    assert "do this instead" in err


def test_run_helper_generic_ge_error_exit_1(capsys) -> None:
    assert cli._run(lambda: (_ for _ in ()).throw(GeError("plain"))) == 1
    assert "plain" in capsys.readouterr().err


def test_run_helper_broken_pipe_returns_zero(capsys) -> None:
    def closed() -> int:
        raise BrokenPipeError()

    assert cli._run(closed) == 0
    assert capsys.readouterr().err == ""


def test_run_helper_keyboard_interrupt_returns_130(capsys) -> None:
    def interrupted() -> int:
        raise KeyboardInterrupt()

    assert cli._run(interrupted) == 130
    assert capsys.readouterr().err == ""


def test_run_helper_passes_through_return_value() -> None:
    assert cli._run(lambda: 7) == 7


# ---------------------------------------------------------------------------
# 6. Read-only commands must not create the ~/.ge layout
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["version"],
        ["list"],
        ["config"],
        ["current"],  # fails with EnvError but must still not touch the disk
        ["status"],
        ["shell-init"],
        ["shell-init", "--shell", "bash"],
        ["shell-init", "--shell", "powershell"],
    ],
)
def test_read_only_commands_do_not_create_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, argv: list[str]
) -> None:
    fresh = tmp_path / "fresh-root"
    monkeypatch.setenv("GE_ROOT", str(fresh))
    monkeypatch.delenv("GE_SESSION", raising=False)
    code = main(argv)
    capsys.readouterr()
    # `current` legitimately exits 1 (no environment); everything else is 0.
    assert code in (0, 1)
    created = sorted(p.name for p in fresh.iterdir()) if fresh.exists() else []
    assert created == [], f"'ge {argv[0]}' created {created}"


def test_read_only_commands_on_empty_root_report_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    fresh = tmp_path / "fresh-root"
    monkeypatch.setenv("GE_ROOT", str(fresh))
    monkeypatch.delenv("GE_SESSION", raising=False)
    assert main(["version"]) == 0
    assert "gcc-env" in capsys.readouterr().out
    assert main(["list"]) == 0
    assert "no environments" in capsys.readouterr().err
    assert main(["config"]) == 0
    captured = capsys.readouterr()
    # The banner goes to stderr, the configuration values to stdout.
    assert "gcc-env configuration" in captured.err
    assert f"root             : {fresh}" in captured.out
    assert main(["status", "--json"]) == 0
    assert '"current_default": null' in capsys.readouterr().out
    assert not fresh.exists()


def test_use_still_creates_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """Sanity check for the removal: write paths create the layout themselves."""
    root = tmp_path / "with-env"
    monkeypatch.setenv("GE_ROOT", str(root))
    make_environment(cli.Config.load())
    assert (root / "envs" / "gcc14" / "env.json").is_file()
    assert main(["use", "gcc14"]) == 0
    capsys.readouterr()
    assert (root / "current").read_text(encoding="utf-8").strip() == "gcc14"
    for sub in ("bin", "cache", "mamba", "python", "state"):
        assert (root / sub).is_dir(), sub


def test_activate_still_creates_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    root = tmp_path / "with-env"
    monkeypatch.setenv("GE_ROOT", str(root))
    env = make_environment(cli.Config.load())
    assert main(["activate", env.name, "--shell", "bash", "--print-code"]) == 0
    assert "export CC=" in capsys.readouterr().out
    for sub in ("bin", "cache", "mamba", "python", "state"):
        assert (root / sub).is_dir(), sub
    assert list((root / "state").glob("*.json"))
    assert (root / "active").read_text(encoding="utf-8").strip() == env.name


def test_deactivate_without_state_is_a_noop_and_touches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    fresh = tmp_path / "fresh-root"
    monkeypatch.setenv("GE_ROOT", str(fresh))
    monkeypatch.delenv("GE_SESSION", raising=False)
    assert main(["deactivate", "--shell", "bash", "--print-code"]) == 0
    err = capsys.readouterr().err
    assert "no active gcc-env environment" in err
    assert not fresh.exists()


def test_shell_init_install_target_is_not_ge_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """`shell-init --install` writes the user profile, never ~/.ge (so it cannot
    depend on the layout existing). Exercise it with a profile under tmp."""
    fresh = tmp_path / "fresh-root"
    profile = tmp_path / "profile.bashrc"
    monkeypatch.setenv("GE_ROOT", str(fresh))
    monkeypatch.setattr("builtins.input", lambda *a, **k: "")  # never prompt
    assert main(["shell-init", "--shell", "bash", "--install", "--profile", str(profile)]) == 0
    capsys.readouterr()
    assert profile.is_file()
    assert "gcc-env" in profile.read_text(encoding="utf-8")
    assert not fresh.exists()
    # ... and uninstall round-trips without touching GE_ROOT either.
    assert main(["shell-init", "--shell", "bash", "--uninstall", "--profile", str(profile)]) == 0
    capsys.readouterr()
    assert not fresh.exists()


# ---------------------------------------------------------------------------
# 7. --auto is internal and hidden from --help
# ---------------------------------------------------------------------------


def test_auto_flag_is_hidden_from_activate_help(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["activate", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--auto" not in out
    assert "internal" not in out
    # The user-facing options remain documented.
    assert "--print-code" in out
    assert "--session" in out
    assert "--shell" in out


def test_auto_flag_still_parses() -> None:
    args = build_parser().parse_args(["activate", "--auto"])
    assert args.auto is True
    args = build_parser().parse_args(["activate", "gcc14"])
    assert args.auto is False


def test_auto_flag_still_functional(monkeypatch: pytest.MonkeyPatch, capsys, installed_env) -> None:
    """The hook's auto-activation entry point keeps working after hiding the flag."""
    installed_env.config.active_path.write_text("gcc14\n", encoding="utf-8")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert main(["activate", "--auto", "--shell", "bash"]) == 0
    out = capsys.readouterr().out
    assert "export CC=" in out
    # --auto is quiet: no "activated ..." success line.
    assert "activated" not in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 8. _print_hook_hint gives cmd.exe users a workable path
# ---------------------------------------------------------------------------


def _capture_hint(shell: str, action: str, capsys: pytest.CaptureFixture[str]) -> str:
    _print_hook_hint(shell, action)
    return capsys.readouterr().err


@pytest.mark.parametrize("shell", ["cmd", "cmd.exe"])
def test_hook_hint_for_cmd_offers_print_code(shell: str, capsys) -> None:
    text = _capture_hint(shell, "activate", capsys)
    assert "shell-init --install" not in text
    assert "--print-code" in text
    assert "does not support automatic activation" in text
    assert "ge-activate.cmd" in text
    assert "'activate' was not applied" in text


def test_hook_hint_for_cmd_deactivate_uses_right_script_name(capsys) -> None:
    text = _capture_hint("cmd", "deactivate", capsys)
    assert "ge-deactivate.cmd" in text
    assert "ge deactivate --shell cmd --print-code" in text
    assert "shell-init --install" not in text


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish", "powershell"])
def test_hook_hint_for_hook_shells_unchanged(shell: str, capsys) -> None:
    text = _capture_hint(shell, "activate", capsys)
    assert "shell-init --install" in text
    assert "--print-code" not in text


def test_hook_hint_unknown_shell_keeps_generic_advice(capsys) -> None:
    text = _capture_hint("tcsh", "activate", capsys)
    assert "Install the shell hook with: ge shell-init --install" in text


def test_activate_in_cmd_without_hook_shows_cmd_guidance(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], installed_env
) -> None:
    # The hint is printed when the hook is absent (no GE_SHELL) *and* stdout is
    # an interactive terminal; --print-code bypasses it.
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    code = main(["activate", "gcc14", "--shell", "cmd"])
    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "shell-init --install" not in captured.err
    assert "--print-code" in captured.err
    assert "'activate' was not applied" in captured.err


def test_activate_with_print_code_in_cmd_prints_set_commands(
    capsys: pytest.CaptureFixture[str], installed_env
) -> None:
    """The guidance we point users at must actually work."""
    monkey = pytest.MonkeyPatch()
    monkey.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    try:
        code = main(["activate", "gcc14", "--shell", "cmd", "--print-code"])
    finally:
        monkey.undo()
    assert code == 0
    assert f'set "CC={installed_env.cc}"' in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 9. Commands accept unambiguous prefixes
# ---------------------------------------------------------------------------

# Every canonical command with the prefixes the parser allows for it.
_AMBIGUOUS = {
    "c": {"c++", "cc", "clean", "config", "create", "current"},
    "g": {"g++", "gcc"},
    "r": {"remove", "run"},
    "s": {"setup", "shell", "shell-init", "status", "use"},
    "sh": {"shell", "shell-init"},
    "u": {"import", "uninstall", "update", "use"},
    "un": {"import", "uninstall"},
    "i": {"import", "info"},
    "d": {"deactivate", "doctor"},
    "b": {"bootstrap", "bundle"},
}


def _parser_choices() -> set[str]:
    action = next(a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    return set(action.choices)


def test_command_names_cover_every_parser_choice() -> None:
    names = _command_names()
    assert set(names) == _parser_choices()
    # Aliases map to the command whose parser object they share.
    for alias, canonical in {
        "ls": "list",
        "switch": "use",
        "rm": "remove",
        "unpack": "import",
        "upgrade": "update",
    }.items():
        assert names[alias] == canonical
    # ... and every canonical name maps to itself.
    assert all(names[name] == name for name in names.values())
    # No full command or alias is ever rewritten.
    for choice in _parser_choices():
        argv = [choice]
        assert _expand_abbreviation(argv) is argv


@pytest.mark.parametrize(
    ("abbreviation", "command"),
    [
        ("a", "activate"),
        ("ac", "activate"),
        ("l", "list"),  # prefix of both 'list' and its alias 'ls': one command
        ("li", "list"),
        ("sw", "use"),  # prefix of an alias only
        ("re", "remove"),
        ("ru", "run"),
        ("cl", "clean"),
        ("co", "config"),
        ("cr", "create"),
        ("cu", "current"),
        ("se", "setup"),
        ("st", "status"),
        ("sta", "status"),
        ("shell-i", "shell-init"),
        ("do", "doctor"),
        ("de", "deactivate"),
        ("bo", "bootstrap"),
        ("bu", "bundle"),
        ("t", "toolchain"),
        ("p", "pack"),
        ("imp", "import"),
        ("inf", "info"),
        ("unp", "import"),
        ("uni", "uninstall"),
        ("upd", "update"),
        ("upg", "update"),
        ("v", "version"),
        ("gc", "gcc"),
        ("g+", "g++"),
        ("c+", "c++"),
    ],
)
def test_abbreviation_expands_to_the_command(abbreviation: str, command: str) -> None:
    assert _expand_abbreviation([abbreviation]) == [command]
    # Only the command position is touched; the rest passes through verbatim.
    assert _expand_abbreviation([abbreviation, "-y", "x"]) == [command, "-y", "x"]


@pytest.mark.parametrize("token", ["", "-h", "--version", "--help", "-x"])
def test_options_and_empty_argv_are_left_alone(token: str) -> None:
    argv = [token] if token else []
    assert _expand_abbreviation(argv) is argv


@pytest.mark.parametrize(
    "argv",
    [
        ["ls", "--json"],
        ["rm", "gcc14"],
        ["switch", "gcc13"],
        ["unpack", "x.tar.gz"],
        ["upgrade"],
        ["shell"],  # a full command wins over shell-init
        ["shell-init"],
        ["activate", "gcc14"],
        ["cc", "main.c"],
        ["c++", "main.cpp"],
        ["run", "--", "cmake"],
    ],
)
def test_full_names_and_aliases_win_over_prefix_expansion(argv: list[str]) -> None:
    assert _expand_abbreviation(argv) is argv


@pytest.mark.parametrize("token", ["zz", "nonexistent-cmd", "activatex", "l-", "c++x"])
def test_unknown_words_are_left_for_argparse_to_reject(token: str) -> None:
    assert _expand_abbreviation([token]) == [token]


@pytest.mark.parametrize(("token", "candidates"), sorted(_AMBIGUOUS.items()))
def test_ambiguous_prefix_is_a_usage_error(token: str, candidates: set[str]) -> None:
    with pytest.raises(UsageError) as exc:
        _expand_abbreviation([token])
    assert exc.value.exit_code == 2
    assert exc.value.message == f"ambiguous command '{token}': " + ", ".join(sorted(candidates))
    assert "'ge --help'" in (exc.value.hint or "")


def test_ambiguous_prefix_through_main(capsys: pytest.CaptureFixture[str], cli_root: Path) -> None:
    assert main(["c"]) == 2
    err = capsys.readouterr().err
    assert "ambiguous command 'c': c++, cc, clean, config, create, current" in err
    assert "Traceback" not in err


def test_activate_abbreviation_through_main(
    capsys: pytest.CaptureFixture[str], installed_env
) -> None:
    """The example from the feature request: ``ge a gcc13`` = ``ge activate gcc13``."""
    assert main(["a", "gcc14", "--shell", "bash", "--print-code"]) == 0
    assert "export CC=" in capsys.readouterr().out
    # The same session state as the full command: global activation enabled.
    assert installed_env.config.active_path.read_text(encoding="utf-8").strip() == "gcc14"


def test_use_abbreviation_through_main(capsys, cli_root: Path, config, installed_env) -> None:
    make_environment(config, name="gcc13")
    assert main(["sw", "gcc13"]) == 0
    assert config.current_path.read_text(encoding="utf-8").strip() == "gcc13"


def test_list_abbreviation_through_main(capsys: pytest.CaptureFixture[str], installed_env) -> None:
    assert main(["li", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["current"] == "gcc14"


def test_run_abbreviation_through_main(monkeypatch: pytest.MonkeyPatch, installed_env) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(cli, "run_inherit", _recording_run(calls))
    assert main(["ru", "gcc14", "--", "ninja", "-v"]) == 0
    assert calls == [["ninja", "-v"]]


@pytest.mark.parametrize(("kind", "compiler"), [("gc", "cc"), ("g+", "cxx")])
def test_compiler_abbreviations_through_main(
    capsys: pytest.CaptureFixture[str], installed_env, kind: str, compiler: str
) -> None:
    assert main([kind, "--print-command", "-c", "x.c"]) == 0
    assert capsys.readouterr().out.strip().startswith(_q(getattr(installed_env, compiler)))


def test_unknown_abbreviation_keeps_argparse_error(
    capsys: pytest.CaptureFixture[str], cli_root: Path
) -> None:
    # 'lst' is a prefix of neither 'list' nor 'ls'; argparse rejects it as before.
    with pytest.raises(SystemExit) as exc:
        main(["lst"])
    assert exc.value.code == 2
    assert "invalid choice: 'lst'" in capsys.readouterr().err


def test_help_text_documents_abbreviations() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    # The note must not read as an example line, or the example test would
    # try to parse 'ge a gcc13' with argparse itself.
    assert "ge a gcc13" in EXAMPLES
    assert all(not line.strip().startswith("ge a ") for line in EXAMPLES.splitlines())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_is_installed_env_rejects_invalid_names(cli_root: Path, config) -> None:
    manager = cli.EnvManager(cli.Config.load())
    assert cli._is_installed_env(manager, "gcc14") is False
    assert cli._is_installed_env(manager, "not a name!") is False
    assert cli._is_installed_env(manager, "../escape") is False
    make_environment(config)
    assert cli._is_installed_env(manager, "gcc14") is True


def test_ge_error_hierarchy_untouched() -> None:
    assert issubclass(UsageError, GeError)
    assert UsageError("x").exit_code == 2
    assert GeError("x").exit_code == 1


def test_compiler_kinds_constant_matches_dispatch() -> None:
    assert cli._COMPILER_KINDS == _COMPILER_ALIASES
    assert cli._CXX_KINDS <= cli._COMPILER_KINDS
