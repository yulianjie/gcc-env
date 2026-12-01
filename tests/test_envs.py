"""Unit tests for gcc_env.envs: metadata validation, transactional create, selection."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

import gcc_env.envs as envs
import gcc_env.util as util
from gcc_env.bootstrap import Bootstrap
from gcc_env.compiler import Toolchain, discover_toolchain
from gcc_env.conda import Conda
from gcc_env.config import Config
from gcc_env.envs import CURRENT_SCHEMA, EnvManager
from gcc_env.errors import CommandError, EnvError, UsageError
from gcc_env.uvtools import Uv

from .conftest import make_environment

TARGET = "x86_64-conda-linux-gnu"
FAKE_GCC_VERSION = "15.2.0"  # the fake conda toolchain; conftest.make_environment writes 14.3.0
_ALL_PLATFORMS = ("linux-64", "osx-arm64", "win-64")


# ---------------------------------------------------------------------------
# Fakes: they write the on-disk layout that discover_toolchain / Environment expect
# ---------------------------------------------------------------------------


class FakeBootstrap:
    """Duck-typed Bootstrap that never downloads or runs anything."""

    def __init__(self, config: Config) -> None:
        self.config = config

    def micromamba(self, *, install: bool = True) -> Path:
        return self.config.micromamba_path

    def uv(self, *, install: bool = True) -> Path:
        return self.config.uv_path


def _bin_dir(prefix: Path, platform) -> Path:
    return prefix / ("Library/bin" if platform.is_windows else "bin")


_COMPILER_SCRIPT = (
    "#!/bin/sh\n"
    'case "$1" in\n'
    f"  -dumpversion) echo {FAKE_GCC_VERSION} ;;\n"
    f"  -dumpmachine) echo {TARGET} ;;\n"
    "  -print-sysroot) echo '' ;;\n"
    "  *) echo 'gcc (GCC) 15.2.0' ;;\n"
    "esac\n"
)


class FakeConda:
    """Creates a prefix that looks like a conda-forge toolchain, or raises."""

    def __init__(self, config: Config, micromamba: Path, *, error: Exception | None = None):
        self.config = config
        self.micromamba = micromamba
        self.error = error
        self.calls: list[tuple[Path, list[str]]] = []

    def create(self, prefix: Path, packages: list[str]) -> None:
        self.calls.append((prefix, list(packages)))
        if self.error is not None:
            raise self.error
        bin_dir = _bin_dir(prefix, self.config.platform)
        bin_dir.mkdir(parents=True)
        for tool in ("gcc", "g++", "ar", "ld"):
            path = bin_dir / f"{TARGET}-{tool}{self.config.platform.exe}"
            path.write_text(_COMPILER_SCRIPT, encoding="utf-8")
            if os.name != "nt":
                path.chmod(0o755)
        if self.config.platform.is_linux:
            (prefix / TARGET / "sysroot" / "usr" / "include").mkdir(parents=True)
        meta_dir = prefix / "conda-meta"
        meta_dir.mkdir()
        (meta_dir / "gcc_linux-64-15.2.0.json").write_text(
            json.dumps({"name": "gcc_linux-64", "version": FAKE_GCC_VERSION}),
            encoding="utf-8",
        )
        (prefix / ".fake-toolchain").write_text(FAKE_GCC_VERSION, encoding="utf-8")

    def package_versions(self, prefix: Path) -> dict[str, str]:
        versions: dict[str, str] = {}
        for record in (prefix / "conda-meta").glob("*.json"):
            data = json.loads(record.read_text(encoding="utf-8"))
            versions[str(data["name"])] = str(data["version"])
        return versions


class FakeUv:
    """Creates a venv skeleton, optionally failing at a chosen step."""

    def __init__(
        self,
        config: Config,
        uv: Path,
        *,
        error: Exception | None = None,
        fail_at: str | None = None,
    ):
        self.config = config
        self.uv = uv
        self.error = error
        self.fail_at = fail_at
        self.installed: list[str] = []

    def venv(self, destination: Path, python: str) -> Path:
        if self.fail_at == "venv":
            raise self.error
        bin_dir = destination / ("Scripts" if os.name == "nt" else "bin")
        bin_dir.mkdir(parents=True)
        (bin_dir / ("python.exe" if os.name == "nt" else "python")).write_text("", encoding="utf-8")
        return self.python(destination)

    def pip_install(self, venv: Path, packages: list[str]) -> None:
        if self.fail_at == "pip":
            raise self.error
        self.installed = list(packages)

    def version(self) -> str:
        return "uv 0.5.0 (fake)"

    @staticmethod
    def python(venv: Path) -> Path:
        return Uv.python(venv)

    @staticmethod
    def python_version(python: Path) -> str:
        return "3.12.0"


def fake_discover(prefix: Path, platform) -> Toolchain:
    """Mimic discover_toolchain() for a prefix written by FakeConda."""
    bin_dir = _bin_dir(prefix, platform)
    exe = platform.exe
    cc = bin_dir / f"{TARGET}-gcc{exe}"
    cxx = bin_dir / f"{TARGET}-g++{exe}"
    for path in (cc, cxx):
        if not path.is_file():
            raise EnvError("the conda environment was created but no GCC compiler was found")
    sysroot = prefix / TARGET / "sysroot"
    return Toolchain(
        cc=cc,
        cxx=cxx,
        version=(prefix / ".fake-toolchain").read_text(encoding="utf-8"),
        target=TARGET,
        sysroot=sysroot if (sysroot / "usr" / "include").is_dir() else None,
        tools={"ar": bin_dir / f"{TARGET}-ar{exe}"},
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_manager(
    config: Config,
    *,
    conda: FakeConda | None = None,
    uv: FakeUv | None = None,
    discover=fake_discover,
) -> EnvManager:
    return EnvManager(
        config,
        bootstrap=FakeBootstrap(config),
        conda_factory=lambda cfg, micromamba: conda or FakeConda(cfg, micromamba),
        uv_factory=lambda cfg, uv_path: uv or FakeUv(cfg, uv_path),
        discover=discover,
    )


def leftovers(config: Config) -> list[str]:
    """Dot-prefixed entries under envs/ (staging / old directories)."""
    return sorted(p.name for p in config.envs_dir.iterdir() if p.name.startswith("."))


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def command_error() -> CommandError:
    return CommandError(["micromamba", "create"], 1, "solve failed: nothing provides gcc")


def uv_error(step: str) -> CommandError:
    return CommandError(["uv", step], 2, f"{step} exploded")


def rewrite_env_json(env, mutate) -> None:
    meta = json.loads(env.meta_path.read_text(encoding="utf-8"))
    mutate(meta)
    env.meta_path.write_text(json.dumps(meta), encoding="utf-8")


def validate(manager: EnvManager, **kwargs) -> object:
    """Call _validate_options with ``...``/None/True/False defaults like create()."""
    return manager._validate_options(
        kwargs.get("name"),
        kwargs.get("gcc"),
        kwargs.get("sysroot", ...),
        None,
        None,
        kwargs.get("runtime"),
        kwargs.get("with_python", True),
        kwargs.get("use", False),
        kwargs.get("force", False),
    )


@pytest.fixture
def messages(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every user-visible message instead of relying on stderr capture."""
    recorded: list[str] = []

    def recorder(kind: str):
        def _record(message: str) -> None:
            recorded.append(f"{kind}: {message}")

        return _record

    for kind in ("warn", "info", "success", "step"):
        monkeypatch.setattr(envs, kind, recorder(kind))
    return recorded


class _FakeStdin:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


# ---------------------------------------------------------------------------
# 2. Dependency injection and step methods
# ---------------------------------------------------------------------------


def test_default_construction_uses_real_implementations(config: Config) -> None:
    manager = EnvManager(config)
    assert isinstance(manager.bootstrap, Bootstrap)
    assert manager.conda_factory is Conda
    assert manager.uv_factory is Uv
    assert manager.discover is discover_toolchain


def test_validate_options_resolves_defaults(config: Config) -> None:
    options = validate(EnvManager(config))
    assert options.name == "gcc-14"
    assert options.gcc == "14"
    assert options.sysroot == ("2.17" if config.platform.is_linux else None)
    assert options.python == "3.12"
    assert options.tools == ("cmake", "ninja")
    assert options.runtime == "static"
    assert options.with_python is True
    assert (options.use, options.force) == (False, False)


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"gcc": "=13.3"}, ("gcc-13.3", "13.3")),
        ({"name": "my-env", "gcc": "15.2.0"}, ("my-env", "15.2.0")),
        ({"gcc": "latest"}, ("gcc-latest", "latest")),
        ({"gcc": "14", "runtime": "shared", "use": True, "force": True}, ("gcc-14", "14")),
    ],
)
def test_validate_options_normalizes_inputs(config: Config, kwargs, expected) -> None:
    options = validate(EnvManager(config), **kwargs)
    assert (options.name, options.gcc) == expected
    assert options.runtime == kwargs.get("runtime", "static")
    assert (options.use, options.force) == (kwargs.get("use", False), kwargs.get("force", False))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"runtime": "fast"},
        {"name": "bad/name"},
        {"name": "con"},
        {"gcc": "fourteen"},
        {"gcc": "14.3.0.1"},
    ],
)
def test_validate_options_rejects_bad_values(config: Config, kwargs) -> None:
    with pytest.raises(UsageError):
        validate(EnvManager(config), **kwargs)


def test_validate_options_sysroot_rules(config: Config) -> None:
    manager = EnvManager(config)
    if config.platform.is_linux:
        assert validate(manager, sysroot="2.28").sysroot == "2.28"
        assert validate(manager, sysroot="none").sysroot is None
        assert validate(manager, sysroot=None).sysroot is None
        with pytest.raises(UsageError, match="invalid glibc"):
            validate(manager, sysroot="two")
    else:
        with pytest.raises(UsageError, match="only applies to Linux"):
            validate(manager, sysroot="2.28")
        assert validate(manager, sysroot="none").sysroot is None


def test_write_meta_stores_paths_relative_to_build_root(config: Config) -> None:
    manager = make_manager(config)
    staging = config.envs_dir / ".staging-gcc14-1234"
    prefix = staging / "conda"
    FakeConda(config, config.micromamba_path).create(prefix, [])
    toolchain = fake_discover(prefix, config.platform)
    options = validate(manager, gcc="15.2.0", with_python=False, force=True)
    env_root = config.env_dir(options.name)

    env = manager._write_meta(
        env_root,
        staging,
        options,
        toolchain,
        {"gcc_linux-64": FAKE_GCC_VERSION},
        {"enabled": False},
    )

    meta = json.loads((env_root / "env.json").read_text(encoding="utf-8"))
    exe = config.platform.exe
    bindir = _bin_dir(Path("conda"), config.platform).as_posix()
    assert meta["schema"] == CURRENT_SCHEMA == 1
    assert meta["gcc"]["cc"] == f"{bindir}/{TARGET}-gcc{exe}"
    assert meta["gcc"]["cxx"] == f"{bindir}/{TARGET}-g++{exe}"
    assert meta["gcc"]["tools"] == {"ar": f"{bindir}/{TARGET}-ar{exe}"}
    assert meta["gcc"]["version"] == FAKE_GCC_VERSION
    assert meta["conda"]["packages"] == {"gcc_linux-64": FAKE_GCC_VERSION}
    assert meta["python"] == {"enabled": False}
    # Paths are relative to the build root, so they resolve at the final location
    # even though the staged prefix is long gone.
    assert env.root == env_root
    assert env.cc == env_root / bindir / f"{TARGET}-gcc{exe}"
    envs.rmtree(env_root)


def test_install_python_records_versions_and_tools(config: Config) -> None:
    uv = FakeUv(config, config.uv_path)
    info = make_manager(config, uv=uv)._install_python(
        config.env_dir("gcc14"), "3.11", ("cmake", "ninja")
    )
    assert info == {
        "enabled": True,
        "requested": "3.11",
        "version": "3.12.0",
        "venv": "venv",
        "tools": ["cmake", "ninja"],
        "uv": "uv 0.5.0 (fake)",
    }
    assert uv.installed == ["cmake", "ninja"]
    assert Uv.python(config.env_dir("gcc14") / "venv").is_file()


@pytest.mark.skipif(os.name == "nt", reason="fake compiler scripts are POSIX-only")
def test_fake_conda_prefix_is_discoverable_by_real_discovery(config: Config) -> None:
    # Proves the fake prefix layout matches what the real discovery expects.
    prefix = config.root / "prefix"
    FakeConda(config, config.micromamba_path).create(prefix, [])
    toolchain = discover_toolchain(prefix, config.platform)
    assert toolchain.version == FAKE_GCC_VERSION
    assert toolchain.cc.name == f"{TARGET}-gcc"
    assert toolchain.cxx.name == f"{TARGET}-g++"
    assert toolchain.tools["ar"].name == f"{TARGET}-ar"


# ---------------------------------------------------------------------------
# 1. Transactional `create --force`
# ---------------------------------------------------------------------------


def test_force_create_keeps_old_environment_when_conda_fails(config: Config) -> None:
    old = make_environment(config)
    before = snapshot(old.root)
    before_json = old.meta_path.read_bytes()
    conda = FakeConda(config, config.micromamba_path, error=command_error())
    manager = make_manager(config, conda=conda)

    with pytest.raises(CommandError) as exc:
        manager.create("gcc14", gcc="15.2.0", force=True)

    assert "solve failed" in exc.value.message  # the original error, not a rollback error
    assert old.meta_path.read_bytes() == before_json
    assert snapshot(old.root) == before
    assert old.cc.is_file() and old.cxx.is_file()
    assert leftovers(config) == []
    # The slow step ran inside the staging directory, never inside env_root.
    assert len(conda.calls) == 1
    assert conda.calls[0][0].parent.name.startswith(".staging-gcc14-")


def test_force_create_replaces_old_environment_on_success(config: Config, messages) -> None:
    old = make_environment(config)
    old_json = old.meta_path.read_bytes()
    uv = FakeUv(config, config.uv_path)
    manager = make_manager(config, uv=uv)

    env = manager.create("gcc14", gcc="15.2.0", use=True, force=True)

    env_root = config.env_dir("gcc14")
    assert env.root == env_root
    assert env.meta_path.read_bytes() != old_json
    meta = json.loads(env.meta_path.read_text(encoding="utf-8"))
    assert meta["schema"] == CURRENT_SCHEMA
    assert meta["gcc"]["version"] == FAKE_GCC_VERSION
    assert meta["gcc"]["requested"] == "15.2.0"
    assert meta["python"] == {
        "enabled": True,
        "requested": "3.12",
        "version": "3.12.0",
        "venv": "venv",
        "tools": ["cmake", "ninja"],
        "uv": "uv 0.5.0 (fake)",
    }
    # Everything resolves at the final location after the rename.
    assert env.cc.is_file() and env.cxx.is_file()
    assert env.gcc_tools["ar"].is_file()
    assert Uv.python(env.venv_dir).is_file()
    assert (env.shim_dir / "cc").is_file()
    assert (env_root / "conda" / ".fake-toolchain").read_text(encoding="utf-8") == (
        FAKE_GCC_VERSION
    )
    # The previous toolchain is gone and no transaction directories remain.
    assert leftovers(config) == []
    # Re-loading through the public API proves the freshly written metadata is valid.
    assert manager.load("gcc14").gcc_version == FAKE_GCC_VERSION
    assert config.current_path.read_text(encoding="utf-8").strip() == "gcc14"
    assert any("the old one is kept until the new one is ready" in m for m in messages)
    assert "success: created gcc14: GCC 15.2.0 (x86_64-conda-linux-gnu), Python 3.12.0" in messages
    assert uv.installed == ["cmake", "ninja"]


@pytest.mark.parametrize("fail_at", ["venv", "pip"])
def test_force_create_restores_old_environment_when_post_switch_step_fails(
    config: Config, messages, fail_at: str
) -> None:
    old = make_environment(config)
    before = snapshot(old.root)
    uv = FakeUv(config, config.uv_path, error=uv_error(fail_at), fail_at=fail_at)
    manager = make_manager(config, uv=uv)

    with pytest.raises(CommandError) as exc:
        manager.create("gcc14", gcc="15.2.0", force=True)

    assert f"{fail_at} exploded" in exc.value.message
    env_root = config.env_dir("gcc14")
    # Byte-for-byte the old environment, at its original location, nothing left over.
    assert env_root.is_dir()
    assert env_root.joinpath("env.json").read_bytes() == before["env.json"]
    assert snapshot(env_root) == before
    assert leftovers(config) == []
    # The restore succeeded, so there was nothing to complain about.
    assert not any("could not" in m for m in messages)


def test_force_create_without_existing_environment_needs_no_rollback(
    config: Config, messages
) -> None:
    manager = make_manager(config)
    env = manager.create("gcc14", gcc="15.2.0", force=True, use=True)
    assert env.meta_path.is_file()
    assert env.cc.is_file()
    assert leftovers(config) == []
    assert config.current_path.read_text(encoding="utf-8").strip() == "gcc14"
    assert not any("old one is kept" in m for m in messages)


def test_force_create_sweeps_stale_staging_and_reports_stale_old(config: Config, messages) -> None:
    make_environment(config)
    stale_staging = config.envs_dir / ".staging-gcc14-99999"
    stale_staging.mkdir()
    (stale_staging / "junk").write_text("x", encoding="utf-8")
    stale_old = config.envs_dir / ".old-gcc14-99999"
    stale_old.mkdir()
    (stale_old / "env.json").write_text("{}", encoding="utf-8")
    manager = make_manager(config)

    manager.create("gcc14", gcc="15.2.0", force=True)

    assert not stale_staging.exists()  # unfinished builds are garbage
    assert stale_old.is_dir()  # a parked previous environment is never deleted
    assert leftovers(config) == [".old-gcc14-99999"]
    assert (
        f"warn: an interrupted rebuild of 'gcc14' left its previous environment at {stale_old}"
        in messages
    )


def test_create_without_force_refuses_existing_environment(config: Config) -> None:
    old = make_environment(config)
    before = snapshot(old.root)
    conda = FakeConda(config, config.micromamba_path)
    manager = make_manager(config, conda=conda)

    with pytest.raises(EnvError) as exc:
        manager.create("gcc14", gcc="15.2.0")

    assert "--force" in (exc.value.hint or "")
    assert snapshot(old.root) == before
    assert conda.calls == []
    assert leftovers(config) == []


def test_create_without_force_cleans_up_after_failure(config: Config) -> None:
    conda = FakeConda(config, config.micromamba_path, error=command_error())
    manager = make_manager(config, conda=conda)
    env_root = config.env_dir("gcc14")

    with pytest.raises(CommandError):
        manager.create("gcc14", gcc="15.2.0")

    assert not env_root.exists()
    assert leftovers(config) == []
    assert conda.calls[0][0] == env_root / "conda"  # built in place, as before


def test_create_without_python_skips_uv_entirely(config: Config) -> None:
    uv = FakeUv(config, config.uv_path, error=AssertionError("uv must not be used"))
    env = make_manager(config, uv=uv).create("gcc14", gcc="15.2.0", with_python=False)
    assert env.python_enabled is False
    assert not env.venv_dir.exists()
    assert EnvManager(config).load("gcc14").python_version is None


# ---------------------------------------------------------------------------
# 3. env.json schema validation on load
# ---------------------------------------------------------------------------


def _drop(key: str):
    def _apply(meta: dict) -> None:
        meta.pop(key, None)

    return _apply


def _set(path: tuple[str, ...], value):
    def _apply(meta: dict) -> None:
        target = meta
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return _apply


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (_drop("schema"), "invalid metadata schema"),
        (_set(("schema",), 0), "invalid metadata schema"),
        (_set(("schema",), "1"), "invalid metadata schema"),
        (_set(("schema",), True), "invalid metadata schema"),
        (_set(("schema",), CURRENT_SCHEMA + 1), "newer ge"),
        (_drop("gcc"), "no compiler metadata"),
        (_set(("gcc",), "oops"), "no compiler metadata"),
        (_set(("gcc", "cc"), None), "gcc.cc"),
        (_set(("gcc", "cxx"), 5), "gcc.cxx"),
        (_set(("gcc", "version"), ""), "gcc.version"),
    ],
)
def test_load_rejects_broken_metadata(config: Config, mutate, fragment) -> None:
    env = make_environment(config)
    rewrite_env_json(env, mutate)
    with pytest.raises(EnvError) as exc:
        EnvManager(config).load("gcc14")
    assert fragment in exc.value.message
    assert exc.value.hint


@pytest.mark.parametrize(
    "mutate",
    [
        _drop("schema"),
        _drop("gcc"),
        _set(("gcc", "cc"), None),
        _set(("gcc", "cxx"), 5),
        _set(("gcc", "version"), ""),
    ],
)
def test_load_broken_metadata_hint_says_how_to_recreate(config: Config, mutate) -> None:
    env = make_environment(config)
    original = env.meta_path.read_bytes()
    rewrite_env_json(env, mutate)
    with pytest.raises(EnvError) as exc:
        EnvManager(config).load("gcc14")
    assert exc.value.hint == "Recreate it with 'ge create gcc14 --force'."
    env.meta_path.write_bytes(original)
    assert EnvManager(config).load("gcc14").name == "gcc14"  # and the fix works


def test_load_newer_schema_hint_says_upgrade(config: Config) -> None:
    env = make_environment(config)
    rewrite_env_json(env, _set(("schema",), CURRENT_SCHEMA + 1))
    with pytest.raises(EnvError) as exc:
        EnvManager(config).load("gcc14")
    assert "newer ge" in exc.value.message
    assert "Upgrade" in (exc.value.hint or "")


def test_load_accepts_well_formed_metadata(config: Config) -> None:
    env = make_environment(config)
    assert EnvManager(config).load("gcc14").cc == env.cc


# ---------------------------------------------------------------------------
# 4. current() / active_name() tolerate invalid names
# ---------------------------------------------------------------------------


def test_current_ignores_invalid_name_in_current_file(config: Config, messages) -> None:
    env = make_environment(config)
    config.current_path.write_text("../x\n", encoding="utf-8")

    assert EnvManager(config).current().name == env.name  # falls back to the only environment
    assert any(
        m.startswith("warn: ignoring invalid ") and str(config.current_path) in m for m in messages
    )
    assert not config.current_path.exists()


def test_current_with_invalid_name_and_no_environments_raises_env_error(
    config: Config, messages
) -> None:
    config.current_path.write_text("../x\n", encoding="utf-8")
    with pytest.raises(EnvError, match="no environment selected"):
        EnvManager(config).current()
    assert any("ignoring" in m for m in messages)
    assert not config.current_path.exists()


def test_current_falls_back_when_selected_environment_is_missing(config: Config, messages) -> None:
    env = make_environment(config)
    config.current_path.write_text("ghost\n", encoding="utf-8")
    assert EnvManager(config).current().name == env.name
    assert "warn: ignoring current environment 'ghost': environment not found: ghost" in messages
    # A well-formed name pointing at a missing environment is not a broken file,
    # so it is left alone (previous behaviour).
    assert config.current_path.exists()


def test_active_name_ignores_invalid_name_in_active_file(config: Config, messages) -> None:
    make_environment(config)
    config.active_path.write_text("../x\n", encoding="utf-8")

    assert EnvManager(config).active_name() is None
    assert any(
        m.startswith("warn: ignoring invalid ") and str(config.active_path) in m for m in messages
    )
    assert not config.active_path.exists()


def test_active_name_clears_file_pointing_at_missing_environment(config: Config) -> None:
    config.active_path.write_text("ghost\n", encoding="utf-8")
    assert EnvManager(config).active_name() is None
    assert not config.active_path.exists()


def test_active_name_returns_valid_name(config: Config) -> None:
    make_environment(config)
    config.active_path.write_text("gcc14\n", encoding="utf-8")
    assert EnvManager(config).active_name() == "gcc14"
    assert config.active_path.exists()


# ---------------------------------------------------------------------------
# 5. Non-interactive `remove`
# ---------------------------------------------------------------------------


def test_remove_refuses_without_yes_when_not_interactive(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_environment(config)
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=False))

    with pytest.raises(UsageError) as exc:
        EnvManager(config).remove("gcc14")

    assert exc.value.exit_code == 2
    assert "non-interactive" in exc.value.message
    assert "--yes" in (exc.value.hint or "")
    assert env.root.is_dir()
    assert env.meta_path.is_file()


def test_remove_with_yes_does_not_need_a_terminal(
    config: Config, messages, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_environment(config)
    config.current_path.write_text("gcc14\n", encoding="utf-8")
    config.active_path.write_text("gcc14\n", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=False))

    EnvManager(config).remove("gcc14", yes=True)

    assert not env.root.exists()
    assert not config.current_path.exists()
    assert not config.active_path.exists()
    assert "success: removed environment gcc14" in messages


def test_remove_asks_for_confirmation_when_interactive(
    config: Config, messages, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = make_environment(config)
    monkeypatch.setattr(sys, "stdin", _FakeStdin(tty=True))
    monkeypatch.setattr(util, "confirm", lambda prompt, **kwargs: False)

    EnvManager(config).remove("gcc14")

    assert env.root.is_dir()
    assert "info: cancelled" in messages


# ---------------------------------------------------------------------------
# 6. Rollback rmtree failures never mask the original exception
# ---------------------------------------------------------------------------


def _locked(path: Path) -> None:
    raise OSError(f"{path} is locked")


def test_cleanup_failure_does_not_mask_original_error(
    config: Config, messages, monkeypatch: pytest.MonkeyPatch
) -> None:
    conda = FakeConda(config, config.micromamba_path, error=command_error())
    manager = make_manager(config, conda=conda)
    monkeypatch.setattr(envs, "rmtree", _locked)
    env_root = config.env_dir("gcc14")

    with pytest.raises(CommandError) as exc:
        manager.create("gcc14", gcc="15.2.0")

    assert "solve failed" in exc.value.message  # not the OSError from rmtree
    assert any(f"warn: could not remove {env_root}" in m for m in messages)
    # Nothing could be cleaned up; the directory is left for manual removal.
    assert env_root.is_dir()


def test_force_rollback_cleanup_failure_warns_and_keeps_old_environment(
    config: Config, messages, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = make_environment(config)
    before = snapshot(old.root)
    uv = FakeUv(config, config.uv_path, error=uv_error("venv"), fail_at="venv")
    manager = make_manager(config, uv=uv)
    monkeypatch.setattr(envs, "rmtree", _locked)

    with pytest.raises(CommandError) as exc:
        manager.create("gcc14", gcc="15.2.0", force=True)

    assert "venv exploded" in exc.value.message
    assert any("could not remove" in m for m in messages)
    assert any("could not restore the previous environment" in m for m in messages)
    # The old environment survived, parked where the warning says it is.
    parked = [p for p in config.envs_dir.iterdir() if p.name.startswith(".old-gcc14-")]
    assert len(parked) == 1
    assert snapshot(parked[0]) == before
    assert any(str(parked[0]) in m for m in messages if "could not restore" in m)


# ---------------------------------------------------------------------------
# 7. list() reports broken environments instead of hiding them
# ---------------------------------------------------------------------------


def test_list_skips_broken_environments_with_a_warning(config: Config, messages) -> None:
    good = make_environment(config)
    broken = config.envs_dir / "broken"
    broken.mkdir()
    (broken / "env.json").write_text("{not json", encoding="utf-8")
    foreign = make_environment(config, "foreign")
    foreign_platform = next(p for p in _ALL_PLATFORMS if p != config.platform.conda_subdir)
    rewrite_env_json(foreign, _set(("platform",), foreign_platform))
    (config.envs_dir / "no-meta").mkdir()  # not an environment at all: silently ignored

    assert [env.name for env in EnvManager(config).list()] == [good.name]

    skipped = [m for m in messages if "skipping broken environment directory" in m]
    assert len(skipped) == 2
    assert any("directory broken: invalid JSON in" in m for m in skipped)
    assert any(
        f"directory foreign: environment 'foreign' was created for {foreign_platform}" in m
        for m in skipped
    )


# ---------------------------------------------------------------------------
# 8. Dangling symlinks at the environment path
# ---------------------------------------------------------------------------


def _make_dangling_link(link: Path) -> None:
    """Create a symlink (or Windows junction) at *link* whose target is missing."""
    target = link.parent / f"{link.name}-target"
    if os.name == "nt":
        import _winapi

        target.mkdir()
        _winapi.CreateJunction(str(target), str(link))
        os.rmdir(target)
    else:
        os.symlink(target, link, target_is_directory=True)


def _link_present(link: Path) -> bool:
    return link.is_symlink() or (sys.version_info >= (3, 12) and link.is_junction())


@pytest.mark.parametrize("force", [False, True])
def test_create_refuses_dangling_link_instead_of_traceback(config: Config, force: bool) -> None:
    env_root = config.env_dir("gcc14")
    _make_dangling_link(env_root)
    assert not env_root.exists()  # the condition that used to lead to FileExistsError
    conda = FakeConda(config, config.micromamba_path)
    manager = make_manager(config, conda=conda)

    with pytest.raises(EnvError) as exc:
        manager.create("gcc14", gcc="15.2.0", force=force)

    assert "dangling symlink" in exc.value.message
    assert "manually" in (exc.value.hint or "")
    # Never deleted automatically: the user may have created the link on purpose.
    assert _link_present(env_root)
    assert conda.calls == []
    assert leftovers(config) == []
