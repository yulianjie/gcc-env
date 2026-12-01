"""Tests for the reproducible conda lock in env.json and the ``active`` lock file.

Each test maps to a defect from the fix-wave2 task:

1. ``env.json`` recorded only ``name -> version`` (no build string, URL or hash),
   so two users running the same ``ge create`` could get different ``binutils``
   or ``patchelf`` builds and nothing could reproduce an environment.
2. ``clear_active`` unlinked ``~/.ge/active`` without a lock while ``set_active``
   wrote it under the long-held create lock; two terminals activating and
   deactivating concurrently could be told "will auto-activate" while the file
   had just been removed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import gcc_env.conda as conda_module
import gcc_env.config as config_module
import gcc_env.envs as envs
from gcc_env.compiler import Toolchain
from gcc_env.conda import Conda, parse_explicit
from gcc_env.config import Config
from gcc_env.envs import CURRENT_SCHEMA, EnvManager, check_meta
from gcc_env.errors import CommandError, EnvError
from gcc_env.util import FileLock
from gcc_env.uvtools import Uv

from .conftest import make_environment

TARGET = "x86_64-conda-linux-gnu"
URLS = [
    "https://conda.anaconda.org/conda-forge/linux-64/gcc_impl_linux-64-13.3.0-h8e22f9f_8.conda"
    "#d0a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f",
    "https://conda.anaconda.org/conda-forge/linux-64/binutils_impl_linux-64-2.40-h5b9c3d4_5.conda"
    "#9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d6c5b4a39281706f5e4d3c2b1a0",
]
EXPLICIT_OUTPUT = (
    "# This file may be used to create an environment using:\n"
    "# $ conda create --name <env> --file <this file>\n"
    "# platform: linux-64\n"
    "@EXPLICIT\n"
    f"{URLS[0]}\n"
    "\n"
    f"{URLS[1]}\n"
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeBootstrap:
    def __init__(self, config: Config) -> None:
        self.config = config

    def micromamba(self, *, install: bool = True) -> Path:
        return self.config.micromamba_path

    def uv(self, *, install: bool = True) -> Path:
        return self.config.uv_path


class FakeConda(Conda):
    """Real ``explicit()`` (so the mocked ``run_capture`` is exercised), fake install."""

    def __init__(self, config: Config, micromamba: Path) -> None:
        super().__init__(config, micromamba)
        self.prefixes: list[Path] = []

    def create(self, prefix: Path, packages: list[str]) -> None:
        self.prefixes.append(prefix)
        bin_dir = prefix / ("Library/bin" if self.config.platform.is_windows else "bin")
        bin_dir.mkdir(parents=True)
        exe = self.config.platform.exe
        for tool in ("gcc", "g++"):
            (bin_dir / f"{TARGET}-{tool}{exe}").write_text("", encoding="utf-8")
        (prefix / "conda-meta").mkdir()
        (prefix / "conda-meta" / "gcc_linux-64-15.2.0.json").write_text(
            json.dumps({"name": "gcc_linux-64", "version": "15.2.0"}), encoding="utf-8"
        )


class LegacyConda(FakeConda):
    """A wrapper without ``explicit()``: what an older injected factory looks like."""

    explicit = None  # type: ignore[assignment]


def fake_discover(prefix: Path, platform) -> Toolchain:
    bin_dir = prefix / ("Library/bin" if platform.is_windows else "bin")
    exe = platform.exe
    return Toolchain(
        cc=bin_dir / f"{TARGET}-gcc{exe}",
        cxx=bin_dir / f"{TARGET}-g++{exe}",
        version="15.2.0",
        target=TARGET,
        sysroot=None,
        tools={},
    )


class FakeUv:
    def __init__(self, config: Config, uv: Path) -> None:
        self.config = config
        self.uv = uv

    def venv(self, destination: Path, python: str) -> Path:
        return destination / "python"

    def pip_install(self, venv: Path, packages: list[str]) -> None:
        return None

    def version(self) -> str:
        return "uv 0.0.0 (fake)"

    @staticmethod
    def python(venv: Path) -> Path:
        return Uv.python(venv)

    @staticmethod
    def python_version(python: Path) -> str:
        return "3.12.0"


class RecordingRunCapture:
    """Replaces gcc_env.conda.run_capture and returns a canned --explicit dump."""

    def __init__(
        self, *, stdout: str = EXPLICIT_OUTPUT, stderr: str = "", error: Exception | None = None
    ) -> None:
        self.calls: list[tuple[list[str], dict[str, str], float | None]] = []
        self.stdout = stdout
        self.stderr = stderr
        self.error = error

    def __call__(self, command, *, env=None, cwd=None, timeout=None, check=True, input_text=None):
        self.calls.append(([str(part) for part in command], dict(env or {}), timeout))
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(
            self.calls[-1][0], 0, stdout=self.stdout, stderr=self.stderr
        )


@pytest.fixture
def messages(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    recorded: list[str] = []

    def recorder(kind: str):
        def _record(message: str) -> None:
            recorded.append(f"{kind}: {message}")

        return _record

    for kind in ("warn", "info", "step", "success"):
        monkeypatch.setattr(envs, kind, recorder(kind))
    return recorded


def make_manager(config: Config, conda: FakeConda | None = None) -> EnvManager:
    return EnvManager(
        config,
        bootstrap=FakeBootstrap(config),
        conda_factory=lambda cfg, micromamba: (
            conda if conda is not None else FakeConda(cfg, micromamba)
        ),
        uv_factory=FakeUv,
        discover=fake_discover,
    )


def _dead_pid() -> int:
    """A pid that existed (so it is a plausible lock holder) but is gone now."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


# ---------------------------------------------------------------------------
# 1. Conda.explicit()
# ---------------------------------------------------------------------------


def test_parse_explicit_keeps_only_package_lines() -> None:
    assert parse_explicit(EXPLICIT_OUTPUT) == URLS
    assert parse_explicit("") == []
    assert parse_explicit("# only comments\n\n   \n@EXPLICIT\n") == []


def test_explicit_runs_micromamba_list_with_the_prefix_and_ge_root(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_capture = RecordingRunCapture()
    monkeypatch.setattr(conda_module, "run_capture", run_capture)
    conda = Conda(config, config.micromamba_path)
    prefix = config.env_dir("gcc14") / "conda"

    assert conda.explicit(prefix) == URLS

    assert len(run_capture.calls) == 1
    command, env, timeout = run_capture.calls[0]
    assert command == [
        str(config.micromamba_path),
        "--no-rc",
        "list",
        "--prefix",
        str(prefix),
        "--explicit",
    ]
    assert env["MAMBA_ROOT_PREFIX"] == str(config.mamba_root)
    assert env["MAMBA_NO_BANNER"] == "1"
    assert timeout is not None and timeout > 0  # a hung micromamba cannot stall a create


def test_explicit_reads_stderr_when_stdout_is_empty(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        conda_module, "run_capture", RecordingRunCapture(stdout="", stderr=EXPLICIT_OUTPUT)
    )
    assert Conda(config, config.micromamba_path).explicit(config.root / "p") == URLS


def test_explicit_propagates_a_failing_micromamba(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        conda_module,
        "run_capture",
        RecordingRunCapture(error=CommandError(["micromamba", "list"], 1, "boom")),
    )
    with pytest.raises(CommandError, match="boom"):
        Conda(config, config.micromamba_path).explicit(config.root / "p")


# ---------------------------------------------------------------------------
# 2. create() records the lock; load() reads it back; old files stay valid
# ---------------------------------------------------------------------------


def test_create_records_explicit_lock_and_load_reads_it_back(
    config: Config, monkeypatch: pytest.MonkeyPatch, messages
) -> None:
    run_capture = RecordingRunCapture()
    monkeypatch.setattr(conda_module, "run_capture", run_capture)
    conda = FakeConda(config, config.micromamba_path)
    manager = make_manager(config, conda)

    env = manager.create("gcc14", gcc="15.2.0", with_python=False)

    meta = json.loads(env.meta_path.read_text(encoding="utf-8"))
    assert meta["schema"] == CURRENT_SCHEMA
    assert meta["conda"]["explicit"] == URLS
    assert meta["conda"]["packages"] == {"gcc_linux-64": "15.2.0"}
    assert meta["conda"]["channels"] == ["conda-forge"]
    # micromamba was asked about the prefix that was just built, in place.
    assert run_capture.calls[0][0][4] == str(conda.prefixes[0])
    assert conda.prefixes[0] == env.conda_prefix
    assert any("step: recording the exact conda package URLs" in m for m in messages)
    # Round trip through the public API.
    reloaded = manager.load("gcc14")
    assert reloaded.explicit_packages == tuple(URLS)
    assert env.explicit_packages == tuple(URLS)


def test_force_create_records_the_lock_for_the_staged_prefix(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_environment(config)
    run_capture = RecordingRunCapture()
    monkeypatch.setattr(conda_module, "run_capture", run_capture)
    conda = FakeConda(config, config.micromamba_path)

    env = make_manager(config, conda).create("gcc14", gcc="15.2.0", force=True, with_python=False)

    listed = Path(run_capture.calls[0][0][4])
    assert listed.parent.name.startswith(".staging-gcc14-")  # Phase 1, before the switch
    assert conda.prefixes == [listed]
    assert env.conda_prefix.is_dir()
    assert EnvManager(config).load("gcc14").explicit_packages == tuple(URLS)


def test_create_survives_a_wrapper_without_explicit_support(config: Config, messages) -> None:
    env = make_manager(config, LegacyConda(config, config.micromamba_path)).create(
        "gcc14", gcc="15.2.0", with_python=False
    )
    assert env.explicit_packages == ()
    assert json.loads(env.meta_path.read_text(encoding="utf-8"))["conda"]["explicit"] == []
    assert not any("recording the exact conda package URLs" in m for m in messages)


def test_create_survives_a_failing_explicit_listing(
    config: Config, monkeypatch: pytest.MonkeyPatch, messages
) -> None:
    monkeypatch.setattr(
        conda_module,
        "run_capture",
        RecordingRunCapture(error=CommandError(["micromamba", "list"], 1, "list exploded")),
    )

    env = make_manager(config).create("gcc14", gcc="15.2.0", with_python=False)

    assert env.cc.is_file()  # the toolchain was kept, not rolled back
    assert env.explicit_packages == ()
    assert any("warn: could not record the conda package URLs: " in m for m in messages)
    assert any("list exploded" in m for m in messages)
    assert EnvManager(config).load("gcc14").gcc_version == "15.2.0"


def test_check_meta_accepts_env_json_without_explicit(config: Config) -> None:
    env = make_environment(config)  # the wave-1 layout: no "explicit" key at all
    assert "explicit" not in env.meta["conda"]
    check_meta("gcc14", env.meta)  # must not raise
    assert EnvManager(config).load("gcc14").explicit_packages == ()


@pytest.mark.parametrize("garbage", ["oops", {"a": 1}, 42, None])
def test_explicit_packages_tolerates_a_malformed_field(config: Config, garbage) -> None:
    env = make_environment(config)
    meta = json.loads(env.meta_path.read_text(encoding="utf-8"))
    meta["conda"]["explicit"] = garbage
    env.meta_path.write_text(json.dumps(meta), encoding="utf-8")
    check_meta("gcc14", meta)  # not validated on load either
    assert EnvManager(config).load("gcc14").explicit_packages == ()


# ---------------------------------------------------------------------------
# 3. ~/.ge/active read-clear-write under its own lock
# ---------------------------------------------------------------------------


def test_clear_active_refuses_while_another_process_holds_the_lock(config: Config) -> None:
    config.active_path.write_text("gcc14\n", encoding="utf-8")
    lock = config.root / "active.lock"
    lock.write_text(f"{os.getpid()} 0\n", encoding="utf-8")

    with pytest.raises(EnvError, match="another gcc-env process"):
        EnvManager(config).clear_active()

    assert config.active_path.read_text(encoding="utf-8") == "gcc14\n"
    assert lock.is_file()  # a live holder's lock is never broken or removed


def test_clear_active_removes_the_file_when_unlocked(config: Config) -> None:
    make_environment(config)
    config.active_path.write_text("gcc14\n", encoding="utf-8")

    EnvManager(config).clear_active()

    assert not config.active_path.exists()
    assert not (config.root / "active.lock").exists()  # released again


def test_clear_active_breaks_a_lock_left_by_a_dead_process(config: Config) -> None:
    config.active_path.write_text("gcc14\n", encoding="utf-8")
    (config.root / "active.lock").write_text(f"{_dead_pid()} 0\n", encoding="utf-8")

    EnvManager(config).clear_active()

    assert not config.active_path.exists()
    assert not (config.root / "active.lock").exists()


def test_clear_active_without_file_touches_nothing(config: Config) -> None:
    EnvManager(config).clear_active()
    assert not (config.root / "active.lock").exists()


def test_active_name_without_file_creates_no_lock_and_no_root(tmp_path: Path, monkeypatch) -> None:
    fresh = tmp_path / "nowhere"
    monkeypatch.setenv("GE_ROOT", str(fresh))

    assert EnvManager(config_module.Config.load()).active_name() is None

    assert not fresh.exists()


def test_active_name_clears_a_stale_entry_under_the_lock(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.active_path.write_text("ghost\n", encoding="utf-8")
    held_during_unlink: list[bool] = []
    original = EnvManager._unlink_active

    def spy(self: EnvManager) -> None:
        held_during_unlink.append(self.active_lock.is_file())
        original(self)

    monkeypatch.setattr(EnvManager, "_unlink_active", spy)

    assert EnvManager(config).active_name() is None

    assert held_during_unlink == [True]  # the unlink happened while active.lock was held
    assert not config.active_path.exists()
    assert not (config.root / "active.lock").exists()


def test_active_name_discards_an_invalid_name_under_the_lock(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.active_path.write_text("../x\n", encoding="utf-8")
    held: list[bool] = []
    original = EnvManager._discard_selector

    def spy(self: EnvManager, path: Path, exc) -> None:
        held.append(self.active_lock.is_file())
        original(self, path, exc)

    monkeypatch.setattr(EnvManager, "_discard_selector", spy)

    assert EnvManager(config).active_name() is None
    assert held == [True]
    assert not config.active_path.exists()


def test_set_and_clear_active_use_their_own_lock_not_the_create_lock(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_environment(config)
    taken: list[Path] = []

    class RecordingLock(FileLock):
        def __enter__(self) -> FileLock:
            taken.append(self.path)
            return super().__enter__()

    monkeypatch.setattr(envs, "FileLock", RecordingLock)
    manager = EnvManager(config)

    manager.set_active("gcc14")
    assert config.active_path.read_text(encoding="utf-8") == "gcc14\n"
    assert manager.active_name() == "gcc14"
    manager.clear_active()
    assert not config.active_path.exists()

    assert taken == [config.root / "active.lock"] * 3
    assert config.lock_path not in taken


def test_active_lock_is_a_distinct_file_from_the_create_lock(config: Config) -> None:
    manager = EnvManager(config)
    assert manager.active_lock == config.root / "active.lock"
    assert manager.active_lock != config.lock_path


def test_activate_does_not_fail_while_a_create_holds_the_main_lock(config: Config) -> None:
    """`ge create` holds config.lock_path for minutes; activation must not collide with it."""
    make_environment(config)
    with FileLock(config.lock_path):  # as a concurrent `ge create` would
        EnvManager(config).set_active("gcc14")
        assert EnvManager(config).active_name() == "gcc14"
    assert config.active_path.read_text(encoding="utf-8") == "gcc14\n"


def test_remove_clears_active_with_the_new_locking_in_place(config: Config) -> None:
    make_environment(config)
    config.active_path.write_text("gcc14\n", encoding="utf-8")

    EnvManager(config).remove("gcc14", yes=True)

    assert not config.active_path.exists()
    assert not (config.root / "active.lock").exists()
    assert not config.lock_path.exists()
