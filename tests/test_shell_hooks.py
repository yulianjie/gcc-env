"""Shell-integration contract tests for activation.py / shellinit.py / state.py.

The sandbox cannot launch bash/zsh/fish, so shell logic is verified at the
string level (rendered hook text and activation/deactivation scripts) plus the
Python level (state snapshots and the ``cli`` entry point driven with the exact
environment the hook injects).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid

import pytest

import gcc_env.state as state
from gcc_env.activation import PROMPT_MODIFIER_VAR, activation_script, deactivation_script
from gcc_env.cli import main
from gcc_env.config import Config
from gcc_env.errors import UsageError
from gcc_env.shellinit import render
from gcc_env.state import (
    MANAGED_VARS,
    _prune_states,
    current_session,
    ensure_session,
    save_snapshot,
    state_path,
)

from .conftest import make_environment

POSIX_SHELLS = ("bash", "zsh")
ALL_SHELLS = ("bash", "zsh", "fish", "powershell", "cmd")

# How each shell clears / (re)sets a variable in the generated scripts.
UNSET = {
    "bash": "unset {name}",
    "zsh": "unset {name}",
    "fish": "set -e {name}",
    "powershell": "Remove-Item Env:{name} -ErrorAction SilentlyContinue",
    "cmd": 'set "{name}="',
}
RESTORE = {
    "bash": "export {name}=",
    "zsh": "export {name}=",
    "fish": "set -gx {name} ",
    "powershell": "$env:{name} = ",
    "cmd": 'set "{name}=',
}
PROMPT_MODIFIER_LINE = {
    "bash": "export GE_PROMPT_MODIFIER='(gcc14) '",
    "zsh": "export GE_PROMPT_MODIFIER='(gcc14) '",
    "fish": "set -gx GE_PROMPT_MODIFIER '(gcc14) '",
    "powershell": "$env:GE_PROMPT_MODIFIER = '(gcc14) '",
    "cmd": 'set "GE_PROMPT_MODIFIER=(gcc14) "',
}
SESSION_EXPORT_LINE = {
    "bash": "export GE_SESSION=abc",
    "zsh": "export GE_SESSION=abc",
    "fish": "set -gx GE_SESSION 'abc'",
    "powershell": "$env:GE_SESSION = 'abc'",
    "cmd": 'set "GE_SESSION=abc"',
}


@pytest.fixture(autouse=True)
def _clean_shell_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts without hook/activation state; hook mode is explicit."""
    for name in ("GE_SHELL", "GE_SESSION", "GE_ACTIVE", PROMPT_MODIFIER_VAR, "GE_ROOT"):
        monkeypatch.delenv(name, raising=False)


def _hook_env(monkeypatch: pytest.MonkeyPatch, *, session: str, active: str) -> None:
    """Reproduce exactly what the shell hook injects into a ``ge`` call."""
    monkeypatch.setenv("GE_SHELL", "bash")
    monkeypatch.setenv("GE_SESSION", session)
    monkeypatch.setenv("GE_ACTIVE", active)  # the hook forwards "" when unset


def _write_state(config: Config, session: str, env: dict[str, str], **extra: object) -> None:
    data: dict[str, object] = {
        "schema": 1,
        "session": session,
        "environment": "gcc14",
        "ppid": 1,
        "created_at": time.time(),
        "env": env,
    }
    data.update(extra)
    state_path(config, session).write_text(json.dumps(data), encoding="utf-8")


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


_SYNTHETIC_SHELL_PIDS = frozenset({111, 222})


@pytest.fixture
def live_shells(monkeypatch: pytest.MonkeyPatch) -> set[int]:
    """Pretend the synthetic pids 111 and 222 are live shells.

    The real probe is kept for every other pid (other tests use ``os.getpid()``
    and spawned children), but the synthetic ids never fall through to it: on
    shared CI runners a process with such a low pid really does exist, which
    would make a "the shell exited" step silently keep the snapshot.
    """
    live = set(_SYNTHETIC_SHELL_PIDS)
    real = state.pid_alive
    monkeypatch.setattr(
        state,
        "pid_alive",
        lambda pid: pid in live if pid in _SYNTHETIC_SHELL_PIDS else real(pid),
    )
    return live


# ---------------------------------------------------------------------------
# 1a. Hooks inject GE_SESSION=<pid> per call and forward GE_ACTIVE
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shell", ["bash", "zsh", "sh"])
def test_posix_hook_injects_shell_pid_session(shell: str) -> None:
    hook = render(shell)
    expected_shell = "bash" if shell == "sh" else shell
    injected = (
        f'GE_SHELL={expected_shell} GE_SESSION="$$" '
        'GE_ACTIVE="${GE_ACTIVE:-}" command "$GE_CLI" "$@"'
    )
    assert injected in hook
    assert "command" in hook and '__ge_code="$(' in hook  # substitution still captured
    assert ')" || return $?' in hook  # ge's exit status still propagates
    assert "export GE_SESSION" not in hook
    # The startup guard still reads the (now non-exported) shell variable.
    assert 'if [ -z "${GE_ACTIVE:-}" ] && [ -z "${GE_NO_AUTO_ACTIVATE:-}" ]; then' in hook
    # Other commands are passed through untouched (no injection).
    assert 'else\n        command "$GE_CLI" "$@"\n    fi' in hook


def test_fish_hook_injects_fish_pid_session() -> None:
    hook = render("fish")
    assert "set -lx GE_SHELL fish" in hook
    assert "set -lx GE_SESSION $fish_pid" in hook
    assert "set -lx GE_ACTIVE $GE_ACTIVE" in hook
    assert "set -gx GE_SESSION" not in hook
    assert "if not set -q GE_ACTIVE; and not set -q GE_NO_AUTO_ACTIVATE" in hook
    assert "else\n        command $__GE_CLI $argv\n    end" in hook


@pytest.mark.parametrize("shell", ["powershell", "pwsh", "powershell.exe"])
def test_powershell_hook_injects_pid_inside_try_finally(shell: str) -> None:
    hook = render(shell)
    assert '$env:GE_SESSION = "$PID"' in hook
    assert "$env:GE_ACTIVE = if ($global:__ge_active) { '1' }" in hook
    assert "if (-not $global:__ge_active -and -not $env:GE_NO_AUTO_ACTIVATE)" in hook
    assert "$env:GE_ACTIVE -and" not in hook  # env marker no longer consulted

    inject = hook.index('$env:GE_SESSION = "$PID"')
    try_at = hook.index("try {")
    finally_at = hook.index("finally {")
    assert inject < try_at < finally_at
    # Early `return` inside `try` (non-zero ge exit) still hits `finally`.
    assert "return" in hook[try_at:finally_at]
    restore = hook[finally_at:]
    for name in ("GE_SHELL", "GE_SESSION", "GE_ACTIVE"):
        assert name in restore
    assert "[Environment]::SetEnvironmentVariable($name, $geSaved[$name], 'Process')" in restore
    assert "$env:GE_SESSION" not in restore  # restored, never left behind


# ---------------------------------------------------------------------------
# 1b. Hook-mode activation: nothing exported that identifies the shell
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_hook_mode_posix_activation_keeps_markers_unexported(config: Config, shell: str) -> None:
    script = activation_script(
        make_environment(config), shell=shell, session="12345", export_session=False
    )
    lines = script.splitlines()
    assert "GE_SESSION" not in script
    assert "GE_ACTIVE=1" in lines
    assert "export GE_ACTIVE" not in script
    assert PROMPT_MODIFIER_LINE[shell] in lines


def test_hook_mode_fish_activation_uses_unexported_global_marker(config: Config) -> None:
    script = activation_script(
        make_environment(config), shell="fish", session="12345", export_session=False
    )
    lines = script.splitlines()
    assert "GE_SESSION" not in script
    assert "set -g GE_ACTIVE 1" in lines
    assert "set -gx GE_ACTIVE" not in script
    assert PROMPT_MODIFIER_LINE["fish"] in lines


def test_hook_mode_powershell_activation_uses_global_variable(config: Config) -> None:
    script = activation_script(
        make_environment(config), shell="powershell", session="12345", export_session=False
    )
    lines = script.splitlines()
    assert "GE_SESSION" not in script
    assert "$global:__ge_active = 1" in lines
    assert "$env:GE_ACTIVE" not in script
    assert PROMPT_MODIFIER_LINE["powershell"] in lines


def test_hook_mode_cmd_activation_is_unchanged(config: Config) -> None:
    # cmd has no non-exported variables and no hook; only the (unused) session
    # export is suppressed there.
    script = activation_script(
        make_environment(config), shell="cmd", session="12345", export_session=False
    )
    lines = script.splitlines()
    assert "GE_SESSION" not in script
    assert 'set "GE_ACTIVE=1"' in lines
    assert PROMPT_MODIFIER_LINE["cmd"] in lines


# ---------------------------------------------------------------------------
# 1c. eval fallback still exports the session; auto-detection follows GE_SHELL
# ---------------------------------------------------------------------------


def test_eval_mode_exports_session_for_every_shell(config: Config) -> None:
    env = make_environment(config)
    for shell in ALL_SHELLS:
        script = activation_script(env, shell=shell, session="abc")
        assert SESSION_EXPORT_LINE[shell] in script.splitlines(), shell


def test_session_export_mode_is_detected_from_ge_shell(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_environment(config)
    monkeypatch.delenv("GE_SHELL", raising=False)
    eval_mode = activation_script(env, shell="bash", session="abc")
    assert "export GE_SESSION=abc" in eval_mode.splitlines()

    monkeypatch.setenv("GE_SHELL", "bash")
    assert "GE_SESSION" not in activation_script(env, shell="bash", session="abc")

    # An explicit export_session overrides the detection in both directions.
    forced = activation_script(env, shell="bash", session="abc", export_session=True)
    assert "export GE_SESSION=abc" in forced.splitlines()
    monkeypatch.delenv("GE_SHELL")
    suppressed = activation_script(env, shell="bash", session="abc", export_session=False)
    assert "GE_SESSION" not in suppressed


# ---------------------------------------------------------------------------
# 1d. Deactivation clears the markers for every shell, never re-exports them
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shell", ALL_SHELLS)
def test_deactivation_clears_session_active_and_prompt_modifier(shell: str) -> None:
    script = deactivation_script({"PATH": "/usr/bin"}, shell=shell)
    for name in ("GE_SESSION", "GE_ACTIVE", PROMPT_MODIFIER_VAR):
        assert UNSET[shell].format(name=name) in script, name


@pytest.mark.parametrize("shell", ALL_SHELLS)
def test_deactivation_never_restores_markers_from_snapshot(shell: str) -> None:
    """The hook forwards GE_SESSION/GE_ACTIVE into ``ge``, so a snapshot may
    carry them; deactivation must still clear them instead of exporting a
    stale pid/marker back into the shell."""
    script = deactivation_script(
        {"PATH": "/usr/bin", "GE_SESSION": "12345", "GE_ACTIVE": "1", "CC": "original-cc"},
        shell=shell,
    )
    assert UNSET[shell].format(name="GE_SESSION") in script
    assert UNSET[shell].format(name="GE_ACTIVE") in script
    assert RESTORE[shell].format(name="GE_SESSION") + "12345" not in script
    assert RESTORE[shell].format(name="GE_ACTIVE") + "1" not in script
    assert "12345" not in script
    # Ordinary managed variables are still restored.
    assert RESTORE[shell].format(name="CC") + "original-cc" in script or "original-cc" in script


def test_powershell_deactivation_removes_global_marker_variable() -> None:
    script = deactivation_script({"PATH": "/usr/bin"}, shell="powershell")
    assert "Remove-Variable __ge_active -Scope Global -ErrorAction SilentlyContinue" in script


# ---------------------------------------------------------------------------
# 1e. state.py: dead-pid snapshots are reclaimed; live/uuid ones are kept
# ---------------------------------------------------------------------------


def test_pid_is_a_valid_session_id(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GE_SESSION", "12345")
    assert current_session() == "12345"
    assert ensure_session() == "12345"
    assert state_path(config, "12345").name == "12345.json"


def test_prune_removes_snapshot_of_exited_shell(config: Config) -> None:
    dead = str(_dead_pid())
    _write_state(config, dead, {"PATH": "/x"})
    _prune_states(config)
    assert not state_path(config, dead).exists()


def test_prune_keeps_live_pid_and_fresh_uuid_snapshots(config: Config) -> None:
    live = str(os.getpid())
    fresh = uuid.uuid4().hex
    _write_state(config, live, {"PATH": "/x"})
    _write_state(config, fresh, {"PATH": "/x"})
    _prune_states(config)
    assert state_path(config, live).exists()
    assert state_path(config, fresh).exists()


def test_prune_ignores_numeric_looking_uuid_and_age_rule_still_applies(config: Config) -> None:
    all_digits = "1" * 32  # uuid-hex length: all digits by chance, never a pid
    old = str(os.getpid())
    _write_state(config, all_digits, {"PATH": "/x"})
    _write_state(config, old, {"PATH": "/x"}, created_at=time.time() - 8 * 86400)
    _prune_states(config)
    assert state_path(config, all_digits).exists()
    assert not state_path(config, old).exists()


def test_live_shell_snapshot_is_reclaimed_after_it_exits(
    config: Config, live_shells: set[int]
) -> None:
    """Lifecycle: written by a live shell (probe agrees) -> kept -> pruned
    once that shell is gone."""
    save_snapshot(config, "111", "gcc14")
    written = json.loads(state_path(config, "111").read_text(encoding="utf-8"))
    assert written["shell_pid_visible"] is True
    _prune_states(config)
    assert state_path(config, "111").is_file()
    live_shells.clear()  # the shell exits
    _prune_states(config)
    assert not state_path(config, "111").exists()


def test_unprobeable_pid_snapshot_is_only_aged_out(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MSYS/Cygwin ``$$`` may differ from the Windows pid.  The caller of
    save_snapshot is alive by construction, so an invisible pid means the
    probe is unreliable on this machine: flag the snapshot and never let the
    pid rule delete it (the 7-day age rule still applies)."""
    monkeypatch.setattr(state, "pid_alive", lambda pid: False)
    save_snapshot(config, "111", "gcc14")
    on_disk = json.loads(state_path(config, "111").read_text(encoding="utf-8"))
    assert on_disk["shell_pid_visible"] is False
    _prune_states(config)
    assert state_path(config, "111").is_file()
    # Non-numeric (eval-mode) sessions carry no flag at all.
    save_snapshot(config, "abc", "gcc14")
    assert "shell_pid_visible" not in json.loads(state_path(config, "abc").read_text("utf-8"))


def test_stale_pid_snapshot_is_replaced_when_shell_is_not_active(
    config: Config, monkeypatch: pytest.MonkeyPatch, live_shells: set[int]
) -> None:
    """A fresh shell reporting no activation cannot own an existing snapshot
    for its pid: that file belongs to an earlier shell whose pid was reused."""
    _write_state(config, "111", {"PATH": "/stale"}, environment="gcc13")
    _hook_env(monkeypatch, session="111", active="")
    monkeypatch.setenv("PATH", "/fresh")
    data = save_snapshot(config, "111", "gcc14")
    assert data["env"]["PATH"] == "/fresh"
    on_disk = json.loads(state_path(config, "111").read_text(encoding="utf-8"))
    assert on_disk["environment"] == "gcc14"
    assert on_disk["env"]["PATH"] == "/fresh"


def test_live_snapshot_is_kept_when_shell_reports_active(
    config: Config, monkeypatch: pytest.MonkeyPatch, live_shells: set[int]
) -> None:
    _write_state(config, "111", {"PATH": "/original"})
    _hook_env(monkeypatch, session="111", active="1")
    monkeypatch.setenv("PATH", "/activated")
    data = save_snapshot(config, "111", "gcc13")
    assert data["env"]["PATH"] == "/original"  # switching envs keeps the first snapshot


def test_eval_mode_snapshot_is_always_trusted(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No GE_SHELL -> eval mode; GE_ACTIVE is non-exported and never reaches us,
    # so "no marker" must not be read as "stale" there.
    _write_state(config, "abc", {"PATH": "/original"})
    monkeypatch.setenv("PATH", "/activated")
    data = save_snapshot(config, "abc", "gcc13")
    assert data["env"]["PATH"] == "/original"


# ---------------------------------------------------------------------------
# 2. Unsupported shells raise UsageError (exit code 2), not ValueError
# ---------------------------------------------------------------------------


def test_activation_rejects_unsupported_shell_as_usage_error(config: Config) -> None:
    env = make_environment(config)
    with pytest.raises(UsageError) as exc:
        activation_script(env, shell="tcsh")
    assert exc.value.exit_code == 2
    assert "tcsh" in exc.value.message
    assert "shell-init --help" in (exc.value.hint or "")


def test_deactivation_rejects_unsupported_shell_as_usage_error() -> None:
    with pytest.raises(UsageError) as exc:
        deactivation_script({"PATH": "/x"}, shell="tcsh")
    assert exc.value.exit_code == 2
    assert "shell-init --help" in (exc.value.hint or "")


def test_cli_reports_unsupported_shell_without_traceback(
    config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GE_ROOT", str(config.root))
    make_environment(config)
    code = main(["activate", "gcc14", "--shell", "tcsh", "--print-code"])
    assert code == 2
    err = capsys.readouterr().err
    assert "unsupported shell: tcsh" in err
    assert "Traceback" not in err
    assert main(["deactivate", "--shell", "tcsh", "--print-code"]) == 2


# ---------------------------------------------------------------------------
# 3. GE_PROMPT_MODIFIER: exported on activation, cleared on deactivation
# ---------------------------------------------------------------------------


def test_prompt_modifier_is_a_managed_variable() -> None:
    assert PROMPT_MODIFIER_VAR in MANAGED_VARS


@pytest.mark.parametrize("shell", ALL_SHELLS)
def test_activation_exports_prompt_modifier(config: Config, shell: str) -> None:
    script = activation_script(make_environment(config), shell=shell)
    assert PROMPT_MODIFIER_LINE[shell] in script.splitlines()


def test_deactivation_restores_outer_prompt_modifier() -> None:
    script = deactivation_script({"PATH": "/x", PROMPT_MODIFIER_VAR: "(outer) "}, shell="bash")
    assert "export GE_PROMPT_MODIFIER='(outer) '" in script
    fish = deactivation_script({"PATH": "/x", PROMPT_MODIFIER_VAR: "(outer) "}, shell="fish")
    assert "set -gx GE_PROMPT_MODIFIER '(outer) '" in fish


# ---------------------------------------------------------------------------
# End-to-end contract with cli.py (unchanged): two shells stay isolated
# ---------------------------------------------------------------------------


def test_cli_hook_round_trip_keeps_shells_isolated(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    live_shells: set[int],
) -> None:
    monkeypatch.setenv("GE_ROOT", str(config.root))
    monkeypatch.setenv("CC", "original-cc")
    make_environment(config)

    # Shell A (pid 111) activates through the hook.
    _hook_env(monkeypatch, session="111", active="")
    assert main(["activate", "gcc14", "--shell", "bash"]) == 0
    out = capsys.readouterr().out
    assert "export GE_SESSION" not in out
    assert "GE_ACTIVE=1" in out.splitlines()
    assert (config.state_dir / "111.json").is_file()

    # Shell B (pid 222) activates; its deactivate must not touch A's snapshot.
    _hook_env(monkeypatch, session="222", active="")
    assert main(["activate", "gcc14", "--shell", "bash", "--session"]) == 0
    assert "export GE_SESSION" not in capsys.readouterr().out
    assert (config.state_dir / "222.json").is_file()
    _hook_env(monkeypatch, session="222", active="1")
    assert main(["deactivate", "--shell", "bash", "--session"]) == 0
    restored = capsys.readouterr().out
    assert "export CC=original-cc" in restored
    assert "unset GE_SESSION" in restored and "unset GE_ACTIVE" in restored
    assert not (config.state_dir / "222.json").exists()
    assert (config.state_dir / "111.json").is_file()

    # Shell A still finds (and pops) its own snapshot afterwards.
    _hook_env(monkeypatch, session="111", active="1")
    assert main(["deactivate", "--shell", "bash", "--session"]) == 0
    assert "export CC=original-cc" in capsys.readouterr().out
    assert not (config.state_dir / "111.json").exists()


def test_cli_auto_activation_honours_forwarded_marker(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    live_shells: set[int],
) -> None:
    monkeypatch.setenv("GE_ROOT", str(config.root))
    make_environment(config)
    _hook_env(monkeypatch, session="111", active="")
    assert main(["activate", "gcc14", "--shell", "bash"]) == 0
    assert capsys.readouterr().out  # global activation now enabled

    # Already-active shell: the hook forwards GE_ACTIVE=1 -> nothing to do.
    _hook_env(monkeypatch, session="111", active="1")
    assert main(["activate", "--auto", "--shell", "bash"]) == 0
    assert capsys.readouterr().out == ""

    # Fresh shell: the hook forwards GE_ACTIVE="" (falsy) -> auto-activate.
    _hook_env(monkeypatch, session="222", active="")
    assert main(["activate", "--auto", "--shell", "bash"]) == 0
    assert "GE_ACTIVE=1" in capsys.readouterr().out.splitlines()
    assert (config.state_dir / "222.json").is_file()
