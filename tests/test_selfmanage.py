"""Tests for ``ge update`` and ``ge uninstall`` (selfmanage.py).

Every network access goes through an injected ``fetch`` (``util.download``'s
signature) and every external command through an injected ``runner``, so the
whole module is exercised without network, pip, uv or pipx.  The filesystem
layouts the detection relies on (a standalone receipt, a uv tool / pipx venv)
are built in ``tmp_path`` exactly as the installers leave them.

Two autouse fixtures keep the machine out of the tests: the ``ge`` launcher
lookup always answers None (a real ``ge`` on PATH must never be deleted), and
``subprocess.Popen`` only records (the Windows deletion helper must never
run).  The Windows-only branches are switched on per test with ``windows``.

Note on stderr: ``util._emit`` binds ``stream=sys.stderr`` as a default
argument at import time, so pytest's capture never sees gcc-env's messages;
the autouse fixture re-routes ``_emit`` to the live ``sys.stderr``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from gcc_env import __version__, selfmanage
from gcc_env.cli import EXAMPLES, main
from gcc_env.config import Config
from gcc_env.errors import CommandError, DownloadError, UsageError
from gcc_env.selfmanage import (
    PIP,
    PIPX,
    SOURCE,
    STANDALONE,
    UV_TOOL,
    InstallMethod,
    detect_install_method,
    parse_checksums,
    resolve_release,
    uninstall,
    update,
)
from gcc_env.shellinit import END, START

from .conftest import make_environment

# Captured before the autouse fixture hides it: the real lookup is under test once.
ORIGINAL_LAUNCHER_PATH = selfmanage._launcher_path

_MAJOR, _MINOR = (int(part) for part in __version__.split(".")[:2])
NEW = f"{_MAJOR}.{_MINOR + 1}.0"  # always newer than the installed version
WHEEL = f"gcc_env-{NEW}-py3-none-any.whl"
WHEEL_BYTES = b"wheel-bytes"
NEW_SHA = hashlib.sha256(WHEEL_BYTES).hexdigest()
SHA = "baba1b35aeb7fc696033e3c517f6a1f81644f45118af09f6c0add0c79c7544ed"
SUMS = (
    f"{SHA}  gcc_env-{__version__}-py3-none-any.whl\n"
    "5b18140fed497898684de68776b2d7a45e9072e6bef5e7dea33d2928f4aa1ae2  gcc_env-"
    f"{__version__}.tar.gz\n"
    "32ad0d5586bdd8bbbb32f0708b41e2ac8dea25139ee65ca342304e798a7e10ce  install.sh\n"
)
NEW_SUMS = f"{NEW_SHA}  ./{WHEEL}\n"


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _route_util_output_to_live_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    import gcc_env.util as util

    def _emit(text: str, *, stream=None) -> None:
        print(text, file=sys.stderr if stream is None else stream, flush=True)

    monkeypatch.setattr(util, "_emit", _emit)


@pytest.fixture(autouse=True)
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Record the detached helper instead of starting it; refuse any other process."""
    calls: list[dict] = []

    class _Popen:
        def __init__(self, command, **kwargs) -> None:
            if not str(command[0]).lower().endswith("powershell.exe"):
                raise AssertionError(f"a test tried to start a real process: {command}")
            calls.append({"command": list(command), **kwargs})

    monkeypatch.setattr(selfmanage.subprocess, "Popen", _Popen)
    return calls


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """No installer overrides, no foreign tool directories, a pip install of the
    current version, no launcher on PATH, and the Unix branches by default."""
    for name in ("GE_WHEEL", "GE_WHEEL_URL", "GE_WHEEL_SHA256", "UV_TOOL_DIR", "PIPX_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(selfmanage, "_distribution_version", lambda: __version__)
    monkeypatch.setattr(selfmanage, "_launcher_path", lambda: None)
    monkeypatch.setattr(selfmanage, "_is_windows", lambda: False)


FAKE_POWERSHELL = Path("C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Switch on the Windows-only branches without being on Windows.

    The deletion helper is pointed at a fake powershell.exe so scheduling
    succeeds on any host (the Popen stand-in records it instead of running).
    """
    monkeypatch.setattr(selfmanage, "_is_windows", lambda: True)
    monkeypatch.setattr(selfmanage, "_powershell", lambda: FAKE_POWERSHELL)


class Recorder:
    """A run_stream stand-in that records commands and can be told to fail."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.commands: list[tuple[list[str], dict | None]] = []
        self.fail = fail

    def __call__(self, command, *, env=None, **_kwargs) -> None:
        self.commands.append((list(command), env))
        if self.fail is not None:
            raise self.fail

    @property
    def last(self) -> list[str]:
        return self.commands[-1][0]


def fetch_text(text: str):
    """A download stand-in that writes *text* to the destination and returns it."""

    def fetch(url: str, destination: Path, *_args, **_kwargs) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8")
        return destination

    return fetch


def fetch_wheel(url: str, destination: Path, *_args, **_kwargs) -> Path:
    """A download stand-in that delivers a wheel hashing to NEW_SHA."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(WHEEL_BYTES)
    return destination


def fetch_release(sums: str = NEW_SUMS):
    """A download stand-in serving *sums* for a SHA256SUMS request and a valid wheel otherwise."""

    def fetch(url: str, destination: Path, *_args, **_kwargs) -> Path:
        if url.endswith("/SHA256SUMS"):
            return fetch_text(sums)(url, destination)
        return fetch_wheel(url, destination)

    return fetch


def runtime_version(version: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``python -I -c 'import gcc_env'`` (a subprocess) report *version*."""
    monkeypatch.setattr(
        selfmanage,
        "run_capture",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout=version),
    )


def make_standalone(tmp_path: Path, version: str = __version__) -> InstallMethod:
    """A standalone layout as install.sh leaves it: receipt, runtime, launcher."""
    runtime = "cpython-3.12.16+20261124-x86_64-unknown-linux-gnu"
    standalone = tmp_path / "ge" / "standalone"
    python = standalone / runtime / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    install_dir = tmp_path / "local-bin"
    install_dir.mkdir()
    launcher = install_dir / f"ge{selfmanage._exe()}"
    launcher.write_text("#!/bin/sh\nexec python -I -m gcc_env\n", encoding="utf-8")
    (standalone / "install.json").write_text(
        json.dumps(
            {
                "version": version,
                "python": runtime,
                "install_dir": str(install_dir),
                "installed_at": "2026-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    return InstallMethod(
        STANDALONE, python.resolve(), standalone_dir=standalone, install_dir=install_dir
    )


@pytest.fixture
def profiles(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """One profile per shell dialect, each carrying the hook block."""
    made: dict[str, Path] = {}
    for shell in ("bash", "zsh", "fish", "powershell"):
        profile = tmp_path / f"{shell}rc"
        profile.write_text(f'# mine\n{START}\neval "$()"\n{END}\n', encoding="utf-8")
        made[shell] = profile
    monkeypatch.setattr(selfmanage, "default_profiles", lambda shell: [made[shell]])
    return made


@pytest.fixture
def no_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(selfmanage, "default_profiles", lambda _shell: [])


# ---------------------------------------------------------------------------
# Install method detection
# ---------------------------------------------------------------------------


def test_detects_standalone_install_from_the_receipt(tmp_path: Path) -> None:
    built = make_standalone(tmp_path)
    method = detect_install_method(python=built.python, prefix=tmp_path / "elsewhere")
    assert method.kind == STANDALONE
    assert method.standalone_dir == built.standalone_dir.resolve()
    assert method.install_dir == built.install_dir
    assert method.launcher == built.install_dir / "ge"
    assert method.label == "standalone installer"


def test_standalone_detection_walks_up_from_python_exe_too(tmp_path: Path) -> None:
    runtime = "cpython-3.12.16+20261124-x86_64-pc-windows-msvc"
    standalone = tmp_path / "standalone"
    python = standalone / runtime / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    (standalone / "install.json").write_text(
        json.dumps({"python": runtime, "install_dir": "~/bin"}), encoding="utf-8"
    )
    method = detect_install_method(python=python)
    assert method.kind == STANDALONE
    assert method.standalone_dir == standalone.resolve()
    assert method.install_dir == Path("~/bin").expanduser()


def test_a_receipt_without_its_runtime_is_not_standalone(tmp_path: Path) -> None:
    standalone = tmp_path / "standalone"
    python = standalone / "cpython-x" / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    (standalone / "install.json").write_text(json.dumps({"python": "cpython-gone"}))
    assert detect_install_method(python=python).kind == PIP


def test_an_unreadable_receipt_does_not_count_as_standalone(tmp_path: Path) -> None:
    standalone = tmp_path / "standalone"
    python = standalone / "cpython-x" / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    (standalone / "install.json").write_text("{not json", encoding="utf-8")
    assert detect_install_method(python=python).kind == PIP


def test_detects_uv_tool_by_tool_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = tmp_path / "tools" / "gcc-env"
    prefix.mkdir(parents=True)
    environ = {"UV_TOOL_DIR": str(tmp_path / "tools")}
    assert detect_install_method(prefix=prefix, environ=environ).kind == UV_TOOL

    # Without the variable, uv itself is asked where its tools live.
    monkeypatch.setattr(
        selfmanage,
        "run_capture",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout=f"{tmp_path / 'tools'}\n"),
    )
    method = detect_install_method(prefix=prefix, uv=tmp_path / "uv", environ={})
    assert method.kind == UV_TOOL
    assert method.env_dir == prefix.resolve()


def test_detects_uv_tool_and_pipx_by_layout_without_their_tools(tmp_path: Path) -> None:
    uv_prefix = tmp_path / "x" / "uv" / "tools" / "gcc-env"
    uv_prefix.mkdir(parents=True)
    assert detect_install_method(prefix=uv_prefix, environ={}).kind == UV_TOOL

    pipx_prefix = tmp_path / "y" / "pipx" / "venvs" / "gcc-env"
    pipx_prefix.mkdir(parents=True)
    assert detect_install_method(prefix=pipx_prefix, environ={}).kind == PIPX

    configured = tmp_path / "z" / "venvs" / "gcc-env"
    configured.mkdir(parents=True)
    method = detect_install_method(prefix=configured, environ={"PIPX_HOME": str(tmp_path / "z")})
    assert method.kind == PIPX


def test_detects_pip_and_source_checkouts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    venv = tmp_path / ".venv"
    venv.mkdir()
    assert detect_install_method(prefix=venv, environ={}).kind == PIP
    monkeypatch.setattr(selfmanage, "_distribution_version", lambda: None)
    assert detect_install_method(prefix=venv, environ={}).kind == SOURCE
    assert detect_install_method(environ={}).python == Path(sys.executable).resolve()


def test_launcher_path_prefers_argv0_over_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launcher = tmp_path / "ge.exe"
    launcher.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(launcher)])
    assert ORIGINAL_LAUNCHER_PATH() == launcher
    monkeypatch.setattr(sys, "argv", ["python", "-m", "gcc_env"])
    monkeypatch.setattr(selfmanage.shutil, "which", lambda _name: str(tmp_path / "on-path"))
    assert ORIGINAL_LAUNCHER_PATH() == tmp_path / "on-path"
    monkeypatch.setattr(selfmanage.shutil, "which", lambda _name: None)
    assert ORIGINAL_LAUNCHER_PATH() is None


# ---------------------------------------------------------------------------
# Release resolution
# ---------------------------------------------------------------------------


def test_parse_checksums_picks_the_wheel() -> None:
    assert parse_checksums(SUMS) == (__version__, f"gcc_env-{__version__}-py3-none-any.whl", SHA)
    # shasum's "*" marker, an uppercase digest and a ./ prefix are all fine.
    text = f"{NEW_SHA.upper()} *./{WHEEL}\n"
    assert parse_checksums(text) == (NEW, WHEEL, NEW_SHA)


def test_parse_checksums_enforces_the_requested_version() -> None:
    assert parse_checksums(SUMS, "v" + __version__)[0] == __version__
    with pytest.raises(DownloadError, match="not 0.1.0"):
        parse_checksums(SUMS, "0.1.0")
    with pytest.raises(DownloadError, match="no gcc_env wheel"):
        parse_checksums("abc install.sh\n")


def test_resolve_release_reads_the_latest_checksums(config: Config) -> None:
    release = resolve_release(config, fetch=fetch_text(NEW_SUMS))
    assert release.version == NEW
    assert release.filename == WHEEL
    assert release.sha256 == NEW_SHA
    assert release.url == f"{selfmanage.RELEASES_URL}/latest/download/{WHEEL}"
    assert release.archive == config.downloads_dir / WHEEL


def test_resolve_release_uses_the_tag_of_a_pinned_version(config: Config) -> None:
    release = resolve_release(config, "v" + NEW, fetch=fetch_text(NEW_SUMS))
    assert release.url == f"{selfmanage.RELEASES_URL}/download/v{NEW}/{WHEEL}"
    with pytest.raises(DownloadError, match="not 0.1.0"):
        resolve_release(config, "0.1.0", fetch=fetch_text(NEW_SUMS))


def test_a_missing_release_is_reported_with_a_release_hint(config: Config) -> None:
    def failing(url: str, *_args, **_kwargs) -> Path:
        raise DownloadError(f"failed to download {url}: HTTP Error 404")

    with pytest.raises(DownloadError) as exc:
        resolve_release(config, "9.9.9", fetch=failing)
    assert "download/v9.9.9" in exc.value.message
    assert "Releases are listed at" in (exc.value.hint or "")


def test_ge_wheel_installs_a_local_wheel(config: Config, tmp_path: Path, monkeypatch) -> None:
    wheel = tmp_path / WHEEL
    wheel.write_bytes(b"PK")
    monkeypatch.setenv("GE_WHEEL", str(wheel))
    release = resolve_release(config, fetch=fetch_text(SUMS))
    assert (release.url, release.version, release.archive) == (None, NEW, wheel)
    assert release.sha256 is None

    monkeypatch.setenv("GE_WHEEL_SHA256", "sha256:" + NEW_SHA)
    assert resolve_release(config).sha256 == NEW_SHA
    monkeypatch.setenv("GE_WHEEL_SHA256", "abc")
    with pytest.raises(DownloadError, match="64-character"):
        resolve_release(config)

    monkeypatch.delenv("GE_WHEEL_SHA256")
    (tmp_path / "downloaded.whl").write_bytes(b"PK")
    monkeypatch.setenv("GE_WHEEL", str(tmp_path / "downloaded.whl"))
    with pytest.raises(DownloadError, match="gcc-env wheel"):
        resolve_release(config)
    monkeypatch.setenv("GE_WHEEL", str(tmp_path / "missing.whl"))
    with pytest.raises(DownloadError, match="does not exist"):
        resolve_release(config)


def test_ge_wheel_url_requires_a_checksum_and_https(config: Config, monkeypatch) -> None:
    url = f"https://mirror.example/{WHEEL}"
    monkeypatch.setenv("GE_WHEEL_URL", url)
    with pytest.raises(DownloadError, match="requires GE_WHEEL_SHA256"):
        resolve_release(config, fetch=fetch_text(NEW_SUMS))

    monkeypatch.setenv("GE_WHEEL_SHA256", NEW_SHA)
    release = resolve_release(config, fetch=fetch_text(NEW_SUMS))
    assert release.url == url and release.sha256 == NEW_SHA and release.version == NEW

    monkeypatch.setenv("GE_WHEEL_URL", f"http://mirror.example/{WHEEL}")
    with pytest.raises(DownloadError, match="non-HTTPS"):
        resolve_release(config)
    monkeypatch.setenv("GE_ALLOW_INSECURE_BOOTSTRAP_URL", "1")
    assert resolve_release(config).url == f"http://mirror.example/{WHEEL}"
    monkeypatch.delenv("GE_ALLOW_INSECURE_BOOTSTRAP_URL")
    monkeypatch.setenv("GE_WHEEL_URL", "https://mirror.example/other-1.0-py3-none-any.whl")
    with pytest.raises(DownloadError, match="gcc-env wheel"):
        resolve_release(config)


def test_fetch_wheel_verifies_downloads_and_reuses_a_verified_cache(config: Config) -> None:
    release = resolve_release(config, fetch=fetch_text(NEW_SUMS))
    calls: list[str] = []

    def fetch(url: str, destination: Path, *_args, **_kwargs) -> Path:
        calls.append(url)
        return fetch_wheel(url, destination)

    archive = selfmanage._fetch_wheel(config, release, fetch)
    assert calls == [release.url] and archive.read_bytes() == WHEEL_BYTES
    assert selfmanage._fetch_wheel(config, release, fetch) == archive
    assert calls == [release.url], "a cached wheel with the right digest is not downloaded again"

    archive.write_bytes(b"corrupt")
    with pytest.raises(DownloadError, match="checksum mismatch"):
        selfmanage._fetch_wheel(config, release, fetch_text("still corrupt"))
    assert not archive.exists(), "a failed download is deleted"
    assert selfmanage._fetch_wheel(config, release, fetch).read_bytes() == WHEEL_BYTES


def test_a_local_wheel_with_a_checksum_is_verified_in_place(config: Config, monkeypatch) -> None:
    wheel = config.downloads_dir / WHEEL
    wheel.parent.mkdir(parents=True, exist_ok=True)
    wheel.write_bytes(b"local-wheel")
    monkeypatch.setenv("GE_WHEEL", str(wheel))
    monkeypatch.setenv("GE_WHEEL_SHA256", NEW_SHA)
    with pytest.raises(DownloadError) as exc:
        selfmanage._fetch_wheel(config, resolve_release(config), fetch_text(NEW_SUMS))
    assert "unset it" in (exc.value.hint or "")
    assert wheel.read_bytes() == b"local-wheel", "the local file is kept"
    monkeypatch.setenv("GE_WHEEL_SHA256", hashlib.sha256(b"local-wheel").hexdigest())
    assert selfmanage._fetch_wheel(config, resolve_release(config), fetch_text(NEW_SUMS))


# ---------------------------------------------------------------------------
# ge update
# ---------------------------------------------------------------------------


def test_check_reports_a_new_release_without_installing_anything(config: Config) -> None:
    runner = Recorder()
    method = InstallMethod(PIP, Path(sys.executable))
    result = update(config, check=True, method=method, runner=runner, fetch=fetch_text(NEW_SUMS))
    assert result == {
        "current": __version__,
        "latest": NEW,
        "install_method": PIP,
        "update_available": True,
    }
    same = update(config, check=True, method=method, runner=runner, fetch=fetch_text(SUMS))
    assert same["update_available"] is False and same["latest"] == __version__
    assert runner.commands == []


def test_update_is_a_no_op_when_the_release_is_installed(config: Config) -> None:
    runner = Recorder()
    method = InstallMethod(UV_TOOL, Path(sys.executable), env_dir=config.root / "gcc-env")
    result = update(config, method=method, uv=Path("uv"), runner=runner, fetch=fetch_text(SUMS))
    assert result["update_available"] is False and "installed" not in result
    assert runner.commands == []


def test_update_installs_the_release_wheel_into_the_standalone_runtime(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    method = make_standalone(tmp_path)
    wheel = tmp_path / WHEEL
    wheel.write_bytes(WHEEL_BYTES)
    monkeypatch.setenv("GE_WHEEL", str(wheel))
    monkeypatch.setenv("GE_WHEEL_SHA256", NEW_SHA)
    runner = Recorder()
    runtime_version(NEW, monkeypatch)

    result = update(config, method=method, runner=runner, fetch=fetch_text(NEW_SUMS))

    assert result["installed"] == NEW
    assert runner.last[:5] == [str(method.python), "-I", "-m", "pip", "install"]
    for flag in ("--quiet", "--no-index", "--no-deps", "--force-reinstall", str(wheel)):
        assert flag in runner.last
    assert runner.commands[0][1]["PIP_DISABLE_PIP_VERSION_CHECK"] == "1"
    receipt = json.loads((method.standalone_dir / "install.json").read_text(encoding="utf-8"))
    assert receipt["version"] == NEW
    assert receipt["python"] == method.python.parent.parent.name
    assert receipt["install_dir"] == str(method.install_dir)
    assert receipt["installed_at"] != "2026-01-01T00:00:00Z"


def test_standalone_update_refuses_a_runtime_that_still_reports_the_old_version(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    method = make_standalone(tmp_path)
    runtime_version(__version__, monkeypatch)
    with pytest.raises(DownloadError, match="reports gcc-env"):
        update(config, method=method, runner=Recorder(), fetch=fetch_release())
    receipt = json.loads((method.standalone_dir / "install.json").read_text(encoding="utf-8"))
    # The receipt is only rewritten after a verified install.
    assert receipt["version"] == __version__


def test_update_downloads_the_wheel_when_it_is_not_cached(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    method = make_standalone(tmp_path)
    runner = Recorder()
    runtime_version(NEW, monkeypatch)
    downloaded: list[str] = []
    serve = fetch_release()

    def fetch(url: str, destination: Path, *_args, **_kwargs) -> Path:
        if not url.endswith("/SHA256SUMS"):
            downloaded.append(url)
        return serve(url, destination)

    update(config, method=method, runner=runner, fetch=fetch)
    assert downloaded == [f"{selfmanage.RELEASES_URL}/latest/download/{WHEEL}"]
    assert str(config.downloads_dir / WHEEL) in runner.last


def test_update_uv_tool_through_uv(config: Config) -> None:
    runner = Recorder()
    method = InstallMethod(UV_TOOL, Path(sys.executable), env_dir=config.root / "gcc-env")
    uv = Path("/tools/uv")

    update(config, method=method, uv=uv, runner=runner, fetch=fetch_text(NEW_SUMS))
    assert runner.last == [str(uv), "tool", "upgrade", "gcc-env"]
    assert runner.commands[0][1] is None, "uv decides about pip's variables itself"

    update(config, version=NEW, method=method, uv=uv, runner=runner, fetch=fetch_text(NEW_SUMS))
    assert runner.last == [str(uv), "tool", "install", "--force", f"gcc-env=={NEW}"]

    update(config, force=True, method=method, uv=uv, runner=runner, fetch=fetch_text(NEW_SUMS))
    assert runner.last == [str(uv), "tool", "install", "--force", f"gcc-env=={NEW}"]


def test_update_without_uv_says_how_to_upgrade_by_hand(config: Config, monkeypatch) -> None:
    monkeypatch.setattr(selfmanage.Bootstrap, "locate", lambda *_a, **_k: None)
    method = InstallMethod(UV_TOOL, Path(sys.executable), env_dir=config.root / "gcc-env")
    with pytest.raises(DownloadError) as exc:
        update(config, method=method, runner=Recorder(), fetch=fetch_text(NEW_SUMS))
    assert "uv tool upgrade gcc-env" in (exc.value.hint or "")


def test_update_pipx_through_pipx(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    pipx = Path("/tools/pipx")
    monkeypatch.setattr(
        selfmanage.shutil, "which", lambda name: str(pipx) if name == "pipx" else None
    )
    runner = Recorder()
    method = InstallMethod(PIPX, Path(sys.executable), env_dir=config.root / "gcc-env")
    update(config, method=method, runner=runner, fetch=fetch_text(NEW_SUMS))
    assert runner.last == [str(pipx), "upgrade", "gcc-env"]
    update(config, version=NEW, method=method, runner=runner, fetch=fetch_text(NEW_SUMS))
    assert runner.last == [str(pipx), "install", "--force", f"gcc-env=={NEW}"]

    monkeypatch.setattr(selfmanage.shutil, "which", lambda _name: None)
    with pytest.raises(DownloadError) as exc:
        update(config, method=method, runner=runner, fetch=fetch_text(NEW_SUMS))
    assert "pipx upgrade gcc-env" in (exc.value.hint or "")


def test_update_pip_install_through_pip(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    python = Path(sys.executable)
    runner = Recorder()
    monkeypatch.setattr(selfmanage, "_distribution_version", lambda: __version__)
    result = update(
        config, method=InstallMethod(PIP, python), runner=runner, fetch=fetch_text(NEW_SUMS)
    )
    assert runner.last == [str(python), "-m", "pip", "install", "--upgrade", f"gcc-env=={NEW}"]
    assert runner.commands[0][1]["PIP_DISABLE_PIP_VERSION_CHECK"] == "1"
    assert result["installed"] == __version__  # the running interpreter still sees the old one
    update(
        config,
        force=True,
        method=InstallMethod(PIP, python),
        runner=runner,
        fetch=fetch_text(NEW_SUMS),
    )
    assert "--force-reinstall" in runner.last


def test_a_failed_package_manager_command_carries_the_hint(config: Config) -> None:
    runner = Recorder(fail=CommandError(["x"], 1, "boom"))
    method = InstallMethod(PIP, Path(sys.executable))
    with pytest.raises(CommandError) as exc:
        update(config, method=method, runner=runner, fetch=fetch_text(NEW_SUMS))
    assert "system Python" in (exc.value.hint or "")


def test_a_failed_lookup_still_lets_the_package_manager_try(config: Config) -> None:
    def failing(url: str, *_args, **_kwargs) -> Path:
        raise DownloadError(f"failed to download {url}: offline")

    runner = Recorder()
    method = InstallMethod(UV_TOOL, Path(sys.executable), env_dir=config.root / "gcc-env")
    with pytest.raises(DownloadError):
        update(config, check=True, method=method, runner=runner, fetch=failing)
    result = update(config, method=method, uv=Path("/uv"), runner=runner, fetch=failing)
    assert result["latest"] is None and result["update_available"] is True
    assert runner.last == [str(Path("/uv")), "tool", "upgrade", "gcc-env"]


def test_update_and_uninstall_refuse_a_source_checkout(config: Config) -> None:
    method = InstallMethod(SOURCE, Path(sys.executable))
    with pytest.raises(UsageError, match="source checkout"):
        update(config, method=method, runner=Recorder(), fetch=fetch_text(NEW_SUMS))
    with pytest.raises(UsageError, match="source checkout"):
        uninstall(config, method=method, runner=Recorder())


# ---------------------------------------------------------------------------
# ge uninstall
# ---------------------------------------------------------------------------


def test_uninstall_removes_the_hook_from_every_profile(config: Config, profiles) -> None:
    method = InstallMethod(PIP, Path(sys.executable))
    recorder = Recorder()
    result = uninstall(config, method=method, runner=recorder)
    assert sorted(result["profiles"]) == sorted(str(path) for path in profiles.values())
    for profile in profiles.values():
        assert profile.read_text(encoding="utf-8") == "# mine\n"
    assert recorder.last == [str(method.python), "-m", "pip", "uninstall", "-y", "gcc-env"]


def test_profiles_without_the_hook_are_left_alone(
    config: Config, tmp_path: Path, monkeypatch
) -> None:
    clean = tmp_path / "bashrc"
    clean.write_text("export FOO=1\n", encoding="utf-8")
    monkeypatch.setattr(selfmanage, "default_profiles", lambda _shell: [clean])
    result = uninstall(config, method=InstallMethod(PIP, Path(sys.executable)), runner=Recorder())
    assert result["profiles"] == [] and clean.read_text(encoding="utf-8") == "export FOO=1\n"


def test_a_profile_option_restricts_the_edit_to_that_file(
    capsys, cli_root: Path, config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(_shell):
        raise AssertionError("the default profiles must not be looked up")

    monkeypatch.setattr(selfmanage, "default_profiles", unexpected)
    custom = tmp_path / "my-profile.ps1"
    custom.write_text(f"# mine\n{START}\n{END}\n", encoding="utf-8")
    assert main(["uninstall", "--yes", "--profile", str(custom)]) == 0
    assert custom.read_text(encoding="utf-8") == "# mine\n"
    assert str(custom) in capsys.readouterr().err


def test_removing_a_profile_hook_survives_errors(
    config: Config, tmp_path: Path, monkeypatch
) -> None:
    missing = tmp_path / "does-not-exist"
    read_only = tmp_path / "read-only"
    read_only.write_text(f"{START}\n{END}\n", encoding="utf-8")
    monkeypatch.setattr(
        selfmanage, "default_profiles", lambda shell: [missing if shell == "bash" else read_only]
    )

    def failing(*_args, **_kwargs):
        raise OSError("read-only")

    monkeypatch.setattr(selfmanage, "remove_hook", failing)
    assert selfmanage.remove_shell_hooks() == []
    assert START in read_only.read_text(encoding="utf-8")


def test_uninstall_removes_a_standalone_install(
    config: Config, tmp_path: Path, no_profiles
) -> None:
    method = make_standalone(tmp_path)
    result = uninstall(config, method=method, runner=Recorder())
    assert not method.standalone_dir.exists()
    launcher = method.install_dir / f"ge{selfmanage._exe()}"
    assert not launcher.exists()
    assert method.install_dir.is_dir(), "the launcher's directory itself stays"
    assert sorted(result["removed"]) == sorted([str(method.standalone_dir), str(launcher)])
    assert result["deferred"] == []


def test_uninstall_removes_a_uv_tool_through_uv(
    config: Config, tmp_path: Path, no_profiles
) -> None:
    env_dir = tmp_path / "tools" / "gcc-env"
    env_dir.mkdir(parents=True)
    method = InstallMethod(UV_TOOL, Path(sys.executable), env_dir=env_dir)
    recorder = Recorder()
    result = uninstall(config, method=method, uv=Path("/uv"), runner=recorder)
    assert recorder.last == [str(Path("/uv")), "tool", "uninstall", "gcc-env"]
    assert not env_dir.exists()
    assert result["deferred"] == []


def test_uninstall_falls_back_to_deleting_the_files_when_uv_fails(
    config: Config, tmp_path: Path, no_profiles
) -> None:
    env_dir = tmp_path / "tools" / "gcc-env"
    env_dir.mkdir(parents=True)
    method = InstallMethod(UV_TOOL, Path(sys.executable), env_dir=env_dir)
    result = uninstall(config, method=method, runner=Recorder(CommandError(["uv"], 1, "locked")))
    assert not env_dir.exists()
    assert result["install_method"] == UV_TOOL


def test_uninstall_removes_pipx_through_pipx(
    config: Config, tmp_path: Path, no_profiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        selfmanage.shutil, "which", lambda name: "/pipx" if name == "pipx" else None
    )
    env_dir = tmp_path / "venvs" / "gcc-env"
    env_dir.mkdir(parents=True)
    recorder = Recorder()
    uninstall(
        config, method=InstallMethod(PIPX, Path(sys.executable), env_dir=env_dir), runner=recorder
    )
    assert recorder.last == [str(Path("/pipx")), "uninstall", "gcc-env"]
    assert not env_dir.exists()


# ---------------------------------------------------------------------------
# --purge
# ---------------------------------------------------------------------------


def test_purge_removes_every_ge_entry_and_nothing_else(
    config: Config, no_profiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_environment(config, "gcc14")
    foreign = config.root / "notes.txt"
    foreign.write_text("keep me", encoding="utf-8")
    method = InstallMethod(PIP, Path(sys.executable))

    result = uninstall(config, purge=True, method=method, runner=Recorder())
    assert result["purged"] == str(config.root)
    assert not config.envs_dir.exists() and not config.cache_dir.exists()
    assert not config.config_path.exists()
    assert foreign.read_text(encoding="utf-8") == "keep me"
    assert result["leftover"] == ["notes.txt"]
    assert config.root.is_dir()


def test_purge_leaves_a_micromamba_root_outside_ge_root_alone(
    config: Config, tmp_path: Path, no_profiles
) -> None:
    outside = tmp_path / "mamba-elsewhere"
    outside.mkdir()
    config.mamba_root = outside
    result = uninstall(
        config, purge=True, method=InstallMethod(PIP, Path(sys.executable)), runner=Recorder()
    )
    assert outside.is_dir()
    assert any("micromamba root" in note for note in result["kept"])
    assert not config.root.exists()


@pytest.mark.parametrize("place", ["home", "home-parent", "cwd", "anchor"])
def test_purge_refuses_roots_that_hold_more_than_ge_data(
    config: Config, no_profiles, place: str
) -> None:
    locations = {
        "home": Path.home(),
        "home-parent": Path.home().parent,
        "cwd": Path.cwd(),
        "anchor": Path(config.root.anchor),
    }
    config.root = locations[place]
    with pytest.raises(UsageError, match="refusing to delete"):
        uninstall(
            config, purge=True, method=InstallMethod(PIP, Path(sys.executable)), runner=Recorder()
        )


def test_purge_refuses_a_root_the_shell_sits_in(config: Config, no_profiles, monkeypatch) -> None:
    inside = config.root / "envs" / "gcc14"
    inside.mkdir(parents=True)
    monkeypatch.chdir(inside)
    with pytest.raises(UsageError, match="contains the current directory"):
        uninstall(
            config, purge=True, method=InstallMethod(PIP, Path(sys.executable)), runner=Recorder()
        )


def test_purge_of_an_empty_root_removes_it(config: Config, no_profiles) -> None:
    config.root = config.root / "never-created"
    config.mamba_root = config.root / "mamba"
    result = uninstall(
        config, purge=True, method=InstallMethod(PIP, Path(sys.executable)), runner=Recorder()
    )
    assert result["purged"] == str(config.root) and not config.root.exists()
    assert result["removed"] == [] and result["kept"] == [] and result["leftover"] == []


# ---------------------------------------------------------------------------
# Windows: files in use are deleted right after ge exits
# ---------------------------------------------------------------------------


def test_scheduler_hands_locked_paths_to_a_detached_powershell(
    windows, spawned: list[dict]
) -> None:
    target = Path("C:/Users/me/.ge/standalone")
    root = Path("C:/Users/me/.ge")
    assert selfmanage._schedule_removal([target], [root])
    (call,) = spawned
    command = call["command"]
    assert command[0] == FAKE_POWERSHELL
    # No -WindowStyle / DETACHED_PROCESS: PowerShell 5.1 exits at once without
    # a console to attach to (verified against the real thing).
    assert command[1:4] == ["-NoProfile", "-NonInteractive", "-EncodedCommand"]
    script = base64.b64decode(command[4]).decode("utf-16-le")
    assert script.startswith("Start-Sleep -Seconds 2")
    assert script.count("Remove-Item -LiteralPath $path -Recurse -Force") == 1
    assert f"$targets = @('{target}')\n" in script
    assert "[System.IO.Directory]::Delete($directory, $false)" in script
    assert f"@('{root}')" in script
    assert call["creationflags"] == selfmanage._NEW_PROCESS_GROUP
    assert call["stdin"] == subprocess.DEVNULL and call["close_fds"] is True
    assert not selfmanage._schedule_removal([])


def test_removal_script_quotes_paths_as_powershell_literals() -> None:
    script = selfmanage._removal_script([Path("C:/it's")])
    literal = "'" + str(Path("C:/it's")).replace("'", "''") + "'"
    assert f"$targets = @({literal})\n" in script


def test_scheduler_failure_is_reported_not_raised(spawned: list[dict], monkeypatch) -> None:
    def boom(*_args, **_kwargs):
        raise OSError("no powershell")

    monkeypatch.setattr(selfmanage.subprocess, "Popen", boom)
    assert not selfmanage._schedule_removal([Path("x")])
    monkeypatch.setattr(selfmanage, "_powershell", lambda: None)
    assert not selfmanage._schedule_removal([Path("x")])


def test_on_windows_a_standalone_uninstall_defers_its_running_files(
    config: Config, tmp_path: Path, no_profiles, windows, spawned: list[dict]
) -> None:
    method = make_standalone(tmp_path)
    result = uninstall(config, method=method, runner=Recorder())
    assert result["deferred"] == [str(method.standalone_dir), str(method.launcher)]
    assert method.standalone_dir.is_dir(), "nothing under the running interpreter is deleted now"
    assert method.launcher.is_file()
    assert len(spawned) == 1


def test_on_windows_purge_keeps_the_deferred_directory_for_the_helper(
    config: Config, tmp_path: Path, no_profiles, windows, spawned: list[dict]
) -> None:
    make_environment(config, "gcc14")
    standalone = config.root / "standalone"
    runtime = standalone / "cpython-x"
    runtime.mkdir(parents=True)
    (runtime / "python.exe").write_text("", encoding="utf-8")
    install_dir = tmp_path / "bin"
    install_dir.mkdir()
    (standalone / "install.json").write_text(
        json.dumps({"python": "cpython-x", "install_dir": str(install_dir)}), encoding="utf-8"
    )
    method = detect_install_method(python=runtime / "python.exe")
    assert method.kind == STANDALONE

    result = uninstall(config, purge=True, method=method, runner=Recorder())
    assert not config.envs_dir.exists()
    assert standalone.is_dir() and result["deferred"]
    script = base64.b64decode(spawned[0]["command"][4]).decode("utf-16-le")
    assert f"@('{config.root}')" in script, "the root goes once the helper has emptied it"
    assert result["leftover"] == [], "a directory awaiting the helper is not a stray file"


def test_on_windows_a_running_uv_tool_is_not_deleted_piecemeal(
    config: Config, tmp_path: Path, no_profiles, windows
) -> None:
    env_dir = tmp_path / "tools" / "gcc-env"
    env_dir.mkdir(parents=True)
    method = InstallMethod(UV_TOOL, Path(sys.executable), env_dir=env_dir)
    result = uninstall(
        config, method=method, uv=Path("/uv"), runner=Recorder(CommandError(["uv"], 1, "locked"))
    )
    assert env_dir.is_dir() and result["deferred"] == [str(env_dir)]


def test_on_windows_pip_leftovers_are_deferred(config: Config, windows, monkeypatch) -> None:
    launcher = config.root / "Scripts" / "ge.exe"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("", encoding="utf-8")
    (launcher.parent / "~ge.exe").write_text("", encoding="utf-8")
    monkeypatch.setattr(selfmanage, "_launcher_path", lambda: launcher)
    result = uninstall(config, method=InstallMethod(PIP, Path(sys.executable)), runner=Recorder())
    assert result["deferred"] == [str(launcher.parent / "~ge.exe")]


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_root(monkeypatch: pytest.MonkeyPatch, config: Config) -> Path:
    monkeypatch.setenv("GE_ROOT", str(config.root))
    monkeypatch.setattr(selfmanage.Bootstrap, "locate", lambda *_a, **_k: None)
    # No real pip/uv/pipx may run from the command-line tests.
    monkeypatch.setattr(selfmanage, "run_stream", Recorder())
    return config.root


def test_cli_update_check_exit_status_and_json(
    capsys: pytest.CaptureFixture[str], cli_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(selfmanage, "download", fetch_text(NEW_SUMS))
    assert main(["update", "--check"]) == 1
    assert "is available" in capsys.readouterr().err

    monkeypatch.setattr(selfmanage, "download", fetch_text(SUMS))
    assert main(["update", "--check", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {
        "current": __version__,
        "latest": __version__,
        "install_method": PIP,
        "update_available": False,
    }


def test_cli_update_reports_the_installed_version(
    capsys: pytest.CaptureFixture[str], cli_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(selfmanage, "download", fetch_text(NEW_SUMS))
    monkeypatch.setattr(selfmanage, "_update_pip", lambda *_a, **_k: NEW)
    assert main(["update", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["installed"] == NEW
    assert main(["update"]) == 0
    assert f"updated gcc-env {__version__} -> {NEW}" in capsys.readouterr().err
    assert main(["upgrade", "--check"]) == 1, "upgrade is an alias of update"


def test_cli_update_refuses_a_source_checkout(capsys, cli_root: Path, monkeypatch) -> None:
    monkeypatch.setattr(selfmanage, "_distribution_version", lambda: None)
    assert main(["update", "--check"]) == 2
    assert "source checkout" in capsys.readouterr().err
    assert main(["uninstall", "--yes"]) == 2


def test_cli_uninstall_needs_yes_when_it_cannot_ask(capsys, cli_root: Path) -> None:
    fake = type("Stdin", (), {"isatty": lambda self: False})()
    original = sys.stdin
    sys.stdin = fake  # type: ignore[assignment]
    try:
        assert main(["uninstall"]) == 2
    finally:
        sys.stdin = original
    assert "non-interactive" in capsys.readouterr().err


def test_cli_uninstall_asks_before_it_acts(
    capsys, cli_root: Path, config: Config, monkeypatch
) -> None:
    monkeypatch.setattr(selfmanage, "default_profiles", lambda _shell: [])
    make_environment(config, "gcc14")
    asked: list[str] = []
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "n")
    assert main(["uninstall", "--purge"]) == 0
    (prompt,) = asked
    assert "1 environment, every cache" in prompt and str(config.root) in prompt
    assert config.envs_dir.is_dir(), "answering no leaves everything in place"


def test_cli_uninstall_with_purge_removes_ge_root(
    capsys, cli_root: Path, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(selfmanage, "default_profiles", lambda _shell: [])
    make_environment(config, "gcc14")
    assert main(["uninstall", "--yes", "--purge"]) == 0
    captured = capsys.readouterr()
    assert "uninstalled gcc-env" in captured.err
    assert not config.envs_dir.exists()


def test_cli_uninstall_without_purge_keeps_ge_root(
    capsys, cli_root: Path, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(selfmanage, "default_profiles", lambda _shell: [])
    make_environment(config, "gcc14")
    assert main(["uninstall", "--yes"]) == 0
    captured = capsys.readouterr()
    assert "were kept" in captured.err
    assert config.envs_dir.is_dir()


def test_update_and_uninstall_answer_help(capsys: pytest.CaptureFixture[str]) -> None:
    for command in ("update", "upgrade", "uninstall"):
        with pytest.raises(SystemExit) as exc:
            main([command, "--help"])
        assert exc.value.code == 0
        assert command in capsys.readouterr().out
    assert "ge update" in EXAMPLES and "ge uninstall" in EXAMPLES


def test_release_base_and_wheel_name_parsing() -> None:
    assert selfmanage._release_base(None).endswith("/latest/download")
    assert selfmanage._release_base("0.3.3").endswith("/download/v0.3.3")
    assert selfmanage._release_base("v0.3.3").endswith("/download/v0.3.3")
    assert selfmanage._WHEEL_NAME.match("gcc_env-0.4.0b1-py3-none-any.whl").group(1) == "0.4.0b1"
    assert selfmanage._WHEEL_NAME.match("gcc_env-0.4.0-py3-none-any.whl.zip") is None
