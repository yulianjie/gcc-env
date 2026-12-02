"""Bootstrap integrity checks, atomic installs, uv/conda isolation, and timeouts."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest

from gcc_env import bootstrap as bootstrap_module
from gcc_env import conda as conda_module
from gcc_env import uvtools as uvtools_module
from gcc_env.bootstrap import _PINNED, Bootstrap, describe
from gcc_env.config import Config, Defaults
from gcc_env.errors import CommandError, DownloadError, UsageError
from gcc_env.platforms import Platform, current_platform
from gcc_env.util import rmtree

_GE_VARS = (
    "GE_ROOT",
    "GE_GCC",
    "GE_SYSROOT",
    "GE_PYTHON",
    "GE_RUNTIME",
    "GE_CONDA_CHANNELS",
    "GE_MAMBA_ROOT",
    "GE_UV",
    "GE_UV_URL",
    "GE_UV_VERSION",
    "GE_UV_SHA256",
    "GE_MICROMAMBA",
    "GE_MICROMAMBA_URL",
    "GE_MICROMAMBA_VERSION",
    "GE_MICROMAMBA_SHA256",
    "GE_ALLOW_INSECURE_BOOTSTRAP_URL",
    "GE_SSL_VERIFY",
    "GE_CA_BUNDLE",
    "GE_DOWNLOAD_TIMEOUT",
    "GE_SOLVE_TIMEOUT",
    "GE_VENV_TIMEOUT",
)


@pytest.fixture(autouse=True)
def _clean_ge_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _GE_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def sandbox_tmpdir(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make bootstrap's extraction directory usable under the DSH Windows sandbox.

    tempfile.TemporaryDirectory creates its directory with mkdir(mode=0o700), which
    the sandbox then refuses to touch; this stand-in goes through Path.mkdir so the
    sandbox-aware test runner can strip the mode.
    """

    class _TemporaryDirectory:
        def __init__(self, dir: Path | None = None, **_kwargs: object) -> None:  # noqa: A002
            self._parent = Path(dir) if dir else Path(os.getcwd())
            self.path: Path | None = None

        def __enter__(self) -> str:
            self.path = self._parent / f".extract-{uuid4().hex}"
            self.path.mkdir(parents=True)
            return str(self.path)

        def __exit__(self, *_exc: object) -> None:
            if self.path is not None:
                rmtree(self.path)

    monkeypatch.setattr(bootstrap_module.tempfile, "TemporaryDirectory", _TemporaryDirectory)


# -- helpers ----------------------------------------------------------------


def _platform_key(tool: str, platform: Platform) -> str:
    return platform.uv_target if tool == "uv" else platform.conda_subdir


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fake_release(
    tool: str, platform: Platform, directory: Path, *, suffix: str | None = None
) -> tuple[Path, bytes]:
    """Build a tiny release archive for *tool* in the format bootstrap expects here."""
    if suffix is None:
        suffix = ".tar.bz2"  # micromamba: conda package
        if tool == "uv":
            suffix = ".zip" if platform.is_windows else ".tar.gz"
    path = directory / f"fake-{tool}-{uuid4().hex}{suffix}"
    payload = f"fake {tool} {uuid4().hex}\n".encode()
    name = f"{tool}{platform.exe}"
    if suffix == ".zip":
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(name, payload)
    else:
        mode = "w:bz2" if suffix == ".tar.bz2" else "w:gz"
        with tarfile.open(path, mode) as archive:
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            member.mode = 0o755
            archive.addfile(member, io.BytesIO(payload))
    return path, payload


class _FakeDownload:
    """Stands in for ``gcc_env.bootstrap.download``: copies a prepared archive."""

    def __init__(self, payload: Path | None, *, leave_part: bool = False) -> None:
        self.payload = payload
        self.leave_part = leave_part
        self.calls: list[tuple[str, Path, float | None]] = []
        # (ssl_verify, ca_bundle) of every call, so the TLS policy's propagation
        # can be checked without changing the ``calls`` tuple layout.
        self.tls: list[tuple[bool, str | None]] = []

    def __call__(
        self,
        url: str,
        destination: Path,
        label: str | None = None,
        *,
        timeout: float = 60.0,
        ssl_verify: bool = True,
        ca_bundle: str | None = None,
    ) -> Path:
        destination = Path(destination)
        self.calls.append((url, destination, timeout))
        self.tls.append((ssl_verify, ca_bundle))
        if self.payload is None:
            raise DownloadError(f"unexpected download of {url}")
        shutil.copy2(self.payload, destination)
        if self.leave_part:
            destination.with_name(destination.name + ".part").write_bytes(b"partial")
        return destination


def _stub_run_capture(
    monkeypatch: pytest.MonkeyPatch, output: str = "0.13.10 (fake)"
) -> list[list[str]]:
    """Replace run_capture (only used for --version checks) so no process is spawned."""
    seen: list[list[str]] = []

    def fake(command, **_kwargs):
        seen.append([str(item) for item in command])
        return subprocess.CompletedProcess(command, 0, stdout=output + "\n", stderr="")

    monkeypatch.setattr(bootstrap_module, "run_capture", fake)
    return seen


# -- 1. pinned, checksum-verified downloads ----------------------------------


def test_default_urls_are_pinned_to_specific_versions(config: Config) -> None:
    boot = Bootstrap(config)
    uv_plan = boot.plan("uv")
    assert uv_plan.url == (
        "https://github.com/astral-sh/uv/releases/download/"
        f"{_PINNED['uv']['version']}/uv-{config.platform.uv_target}"
        + (".zip" if config.platform.is_windows else ".tar.gz")
    )
    assert "latest" not in uv_plan.url
    assert uv_plan.version == _PINNED["uv"]["version"]
    assert uv_plan.sha256 == _PINNED["uv"]["sha256"][config.platform.uv_target]

    mamba_plan = boot.plan("micromamba")
    assert mamba_plan.url == (
        f"https://micro.mamba.pm/api/micromamba/{config.platform.conda_subdir}"
        f"/{_PINNED['micromamba']['version']}"
    )
    assert "latest" not in mamba_plan.url
    assert mamba_plan.sha256 == _PINNED["micromamba"]["sha256"][config.platform.conda_subdir]


def test_pinned_table_covers_every_supported_platform() -> None:
    platforms = [
        Platform("linux", "x86_64", "linux-64", "x86_64-unknown-linux-gnu", ""),
        Platform("linux", "aarch64", "linux-aarch64", "aarch64-unknown-linux-gnu", ""),
        Platform("darwin", "x86_64", "osx-64", "x86_64-apple-darwin", ""),
        Platform("darwin", "aarch64", "osx-arm64", "aarch64-apple-darwin", ""),
        Platform("windows", "x86_64", "win-64", "x86_64-pc-windows-msvc", ".exe"),
    ]
    for platform in platforms:
        for tool in ("uv", "micromamba"):
            key = _platform_key(tool, platform)
            assert re.fullmatch(r"[0-9a-f]{64}", _PINNED[tool]["sha256"][key]), (tool, key)
    for tool in ("uv", "micromamba"):
        assert re.fullmatch(r"\d+\.\d+\.\d+", _PINNED[tool]["version"]), tool


def test_download_accepts_archive_matching_pinned_checksum(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sandbox_tmpdir: None
) -> None:
    payload_path, payload = _fake_release("uv", config.platform, tmp_path)
    key = config.platform.uv_target
    monkeypatch.setitem(_PINNED["uv"]["sha256"], key, _sha256(payload_path.read_bytes()))
    fake_download = _FakeDownload(payload_path)
    monkeypatch.setattr(bootstrap_module, "download", fake_download)
    validations = _stub_run_capture(monkeypatch)

    assert Bootstrap(config)._fetch_and_install("uv") == config.uv_path

    url, destination, timeout = fake_download.calls[0]
    assert url == Bootstrap(config).plan("uv").url
    assert destination == config.downloads_dir / f"uv-{key}{''.join(payload_path.suffixes)}"
    assert timeout == config.download_timeout
    assert config.uv_path.read_bytes() == payload
    assert validations == [[str(config.uv_path), "--version"]]
    marker = config.bin_dir / ".uv.ok"
    assert marker.read_text(encoding="utf-8").strip() == Bootstrap._fingerprint(config.uv_path)


def test_micromamba_download_verifies_pinned_checksum(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sandbox_tmpdir: None
) -> None:
    payload_path, payload = _fake_release("micromamba", config.platform, tmp_path)
    key = config.platform.conda_subdir
    monkeypatch.setitem(_PINNED["micromamba"]["sha256"], key, _sha256(payload_path.read_bytes()))
    monkeypatch.setattr(bootstrap_module, "download", _FakeDownload(payload_path))
    _stub_run_capture(monkeypatch, "micromamba 2.10.0")

    assert Bootstrap(config)._fetch_and_install("micromamba") == config.micromamba_path
    assert config.micromamba_path.read_bytes() == payload
    assert (config.bin_dir / ".micromamba.ok").is_file()


def test_download_rejects_checksum_mismatch_and_deletes_archive(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sandbox_tmpdir: None
) -> None:
    payload_path, _payload = _fake_release("uv", config.platform, tmp_path)
    monkeypatch.setitem(_PINNED["uv"]["sha256"], config.platform.uv_target, "0" * 64)
    fake_download = _FakeDownload(payload_path, leave_part=True)
    monkeypatch.setattr(bootstrap_module, "download", fake_download)
    _stub_run_capture(monkeypatch)

    with pytest.raises(DownloadError) as excinfo:
        Bootstrap(config)._fetch_and_install("uv")

    assert "checksum mismatch" in str(excinfo.value)
    assert "GE_UV_SHA256" in excinfo.value.hint
    _url, destination, _timeout = fake_download.calls[0]
    assert not destination.exists()
    assert not destination.with_name(destination.name + ".part").exists()
    assert not config.uv_path.exists()
    assert not (config.bin_dir / ".uv.ok").exists()


def test_download_without_pinned_checksum_warns_and_continues(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sandbox_tmpdir: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload_path, _payload = _fake_release("uv", config.platform, tmp_path)
    monkeypatch.setitem(_PINNED["uv"]["sha256"], config.platform.uv_target, None)
    monkeypatch.setattr(bootstrap_module, "download", _FakeDownload(payload_path))
    _stub_run_capture(monkeypatch)

    Bootstrap(config)._fetch_and_install("uv")

    assert "no pinned checksum" in capsys.readouterr().err
    assert config.uv_path.is_file()


def test_fetch_and_install_passes_the_tls_policy_to_download(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sandbox_tmpdir: None
) -> None:
    payload_path, _payload = _fake_release("uv", config.platform, tmp_path)
    key = config.platform.uv_target
    monkeypatch.setitem(_PINNED["uv"]["sha256"], key, _sha256(payload_path.read_bytes()))
    fake_download = _FakeDownload(payload_path)
    monkeypatch.setattr(bootstrap_module, "download", fake_download)
    _stub_run_capture(monkeypatch)

    Bootstrap(config)._fetch_and_install("uv")
    assert fake_download.tls == [(True, None)]  # the default: verify, system store

    bundle = tmp_path / "corp-ca.pem"
    bundle.write_text("# not parsed here; download is faked\n", encoding="utf-8")
    config.ssl_verify = False
    config.ca_bundle = str(bundle)
    Bootstrap(config)._fetch_and_install("uv")
    assert fake_download.tls[-1] == (False, str(bundle))


def test_url_override_without_sha256_is_rejected_before_downloading(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_UV_URL", "http://evil.example.com/x.tar.gz")
    fake_download = _FakeDownload(None)
    monkeypatch.setattr(bootstrap_module, "download", fake_download)

    with pytest.raises(DownloadError) as excinfo:
        Bootstrap(config)._fetch_and_install("uv")

    assert "GE_UV_SHA256" in excinfo.value.hint
    assert fake_download.calls == []


def test_micromamba_url_override_requires_its_own_sha256(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_MICROMAMBA_URL", "https://mirror.example.com/micromamba.tar.bz2")
    with pytest.raises(DownloadError) as excinfo:
        Bootstrap(config).plan("micromamba")
    assert "GE_MICROMAMBA_SHA256" in excinfo.value.hint


@pytest.mark.parametrize(
    "url", ["http://evil.example.com/x.tar.gz", "file:///tmp/x.tar.gz", "evil.example.com/x.tar.gz"]
)
def test_url_override_with_sha256_but_bad_scheme_is_rejected(
    config: Config, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("GE_UV_URL", url)
    monkeypatch.setenv("GE_UV_SHA256", "a" * 64)
    with pytest.raises(DownloadError) as excinfo:
        Bootstrap(config).plan("uv")
    assert "non-HTTPS" in str(excinfo.value)
    assert "GE_UV_SHA256" not in (excinfo.value.hint or "")


def test_insecure_scheme_is_allowed_only_with_explicit_opt_in(
    config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GE_UV_URL", "http://mirror.example.internal/uv.tar.gz")
    monkeypatch.setenv("GE_UV_SHA256", "b" * 64)
    monkeypatch.setenv("GE_ALLOW_INSECURE_BOOTSTRAP_URL", "1")

    plan = Bootstrap(config).plan("uv")

    assert plan.url == "http://mirror.example.internal/uv.tar.gz"
    assert plan.sha256 == "b" * 64
    assert "GE_ALLOW_INSECURE_BOOTSTRAP_URL" in capsys.readouterr().err


def test_https_mirror_with_matching_sha256_is_accepted(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sandbox_tmpdir: None
) -> None:
    # The mirror serves a tar.gz even on Windows; bootstrap follows the URL's suffix.
    payload_path, payload = _fake_release("uv", config.platform, tmp_path, suffix=".tar.gz")
    monkeypatch.setenv("GE_UV_URL", "https://mirror.example.com/uv-custom.tar.gz")
    monkeypatch.setenv("GE_UV_SHA256", _sha256(payload_path.read_bytes()))
    fake_download = _FakeDownload(payload_path)
    monkeypatch.setattr(bootstrap_module, "download", fake_download)
    _stub_run_capture(monkeypatch)

    Bootstrap(config)._fetch_and_install("uv")

    assert fake_download.calls[0][0] == "https://mirror.example.com/uv-custom.tar.gz"
    assert fake_download.calls[0][1].name == f"uv-{config.platform.uv_target}.tar.gz"
    assert config.uv_path.read_bytes() == payload


def test_mirror_with_wrong_sha256_fails_even_over_https(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sandbox_tmpdir: None
) -> None:
    payload_path, _payload = _fake_release("uv", config.platform, tmp_path)
    monkeypatch.setenv("GE_UV_URL", "https://mirror.example.com/uv-custom.tar.gz")
    monkeypatch.setenv("GE_UV_SHA256", "c" * 64)
    monkeypatch.setattr(bootstrap_module, "download", _FakeDownload(payload_path))
    _stub_run_capture(monkeypatch)

    with pytest.raises(DownloadError, match="checksum mismatch"):
        Bootstrap(config)._fetch_and_install("uv")
    assert not config.uv_path.exists()


def test_version_override_requires_its_own_sha256(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_UV_VERSION", "0.99.0")
    with pytest.raises(DownloadError) as excinfo:
        Bootstrap(config).plan("uv")
    assert "GE_UV_SHA256" in excinfo.value.hint

    monkeypatch.setenv("GE_UV_SHA256", "d" * 64)
    plan = Bootstrap(config).plan("uv")
    assert plan.version == "0.99.0"
    assert "/releases/download/0.99.0/" in plan.url
    assert plan.sha256 == "d" * 64


def test_version_override_equal_to_the_pin_keeps_the_pinned_checksum(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_UV_VERSION", _PINNED["uv"]["version"])
    plan = Bootstrap(config).plan("uv")
    assert plan.sha256 == _PINNED["uv"]["sha256"][config.platform.uv_target]


@pytest.mark.parametrize("value", ["abc", "z" * 64, "sha256:abc"])
def test_malformed_sha256_override_is_rejected(
    config: Config, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("GE_UV_URL", "https://mirror.example.com/uv.tar.gz")
    monkeypatch.setenv("GE_UV_SHA256", value)
    with pytest.raises(DownloadError, match="64-character hexadecimal"):
        Bootstrap(config).plan("uv")


def test_sha256_override_accepts_prefixed_uppercase_digest(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_UV_URL", "https://mirror.example.com/uv.tar.gz")
    monkeypatch.setenv("GE_UV_SHA256", "sha256:" + "A" * 64)
    assert Bootstrap(config).plan("uv").sha256 == "a" * 64


def test_plan_rejects_unknown_tools(config: Config) -> None:
    with pytest.raises(ValueError):
        Bootstrap(config).plan("rustup")


# -- 2. atomic install and re-validation of private binaries -----------------


def test_broken_private_binary_is_reinstalled(
    config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.uv_path.write_bytes(b"\x00\x01garbage that is not an executable")
    monkeypatch.setattr(bootstrap_module.shutil, "which", lambda name: None, raising=False)
    installed: list[str] = []

    def fake_fetch(self: Bootstrap, tool: str) -> Path:
        installed.append(tool)
        self._binary_path(tool).write_bytes(b"freshly downloaded")
        return self._binary_path(tool)

    monkeypatch.setattr(Bootstrap, "_fetch_and_install", fake_fetch)

    assert Bootstrap(config).uv() == config.uv_path
    assert installed == ["uv"]
    assert config.uv_path.read_bytes() == b"freshly downloaded"
    assert "not runnable" in capsys.readouterr().err


def test_broken_private_micromamba_is_reinstalled_not_used_from_path(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.micromamba_path.write_bytes(b"\x00garbage")
    monkeypatch.setattr(bootstrap_module.shutil, "which", lambda name: "/usr/bin/micromamba")
    installed: list[str] = []

    def fake_fetch(self: Bootstrap, tool: str) -> Path:
        installed.append(tool)
        self._binary_path(tool).write_bytes(b"freshly downloaded")
        return self._binary_path(tool)

    monkeypatch.setattr(Bootstrap, "_fetch_and_install", fake_fetch)

    # Even with a system micromamba on PATH, the broken private copy is repaired.
    assert Bootstrap(config).micromamba() == config.micromamba_path
    assert installed == ["micromamba"]


def test_verified_binary_is_not_revalidated_while_marker_matches(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.uv_path.write_bytes(b"good enough")
    marker = config.bin_dir / ".uv.ok"
    marker.write_text(Bootstrap._fingerprint(config.uv_path) + "\n", encoding="utf-8")

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("--version validation should have been skipped")

    monkeypatch.setattr(bootstrap_module, "run_capture", boom)
    assert Bootstrap(config).uv() == config.uv_path


def test_marker_is_refreshed_when_binary_changes(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.uv_path.write_bytes(b"good enough")
    (config.bin_dir / ".uv.ok").write_text("1 1\n", encoding="utf-8")  # stale fingerprint
    validations = _stub_run_capture(monkeypatch, "uv 0.13.10")

    assert Bootstrap(config).uv() == config.uv_path
    assert len(validations) == 1
    marker = config.bin_dir / ".uv.ok"
    assert marker.read_text(encoding="utf-8").strip() == Bootstrap._fingerprint(config.uv_path)

    assert Bootstrap(config).uv() == config.uv_path
    assert len(validations) == 1  # second call trusted the marker


def test_explicit_binary_that_is_garbage_raises_download_error_not_oserror(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    broken = tmp_path / f"uv{config.platform.exe}"
    broken.write_bytes(b"\x00garbage")
    monkeypatch.setenv("GE_UV", str(broken))

    with pytest.raises(DownloadError, match="not runnable"):
        Bootstrap(config).uv()


def test_install_binary_is_atomic_and_leaves_no_temp_file(config: Config, tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"new content")
    config.uv_path.write_bytes(b"old content")

    Bootstrap(config)._install_binary(source, config.uv_path)

    assert config.uv_path.read_bytes() == b"new content"
    assert not config.uv_path.with_name(config.uv_path.name + ".tmp").exists()


def test_failed_install_keeps_previous_binary_and_removes_temp(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"new content")
    config.uv_path.write_bytes(b"old content")

    def locked(src: Path, dst: Path) -> None:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(bootstrap_module.os, "replace", locked)

    with pytest.raises(DownloadError, match="could not install"):
        Bootstrap(config)._install_binary(source, config.uv_path)
    assert config.uv_path.read_bytes() == b"old content"
    assert not config.uv_path.with_name(config.uv_path.name + ".tmp").exists()


def test_verified_download_that_does_not_run_is_removed(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sandbox_tmpdir: None
) -> None:
    payload_path, _payload = _fake_release("uv", config.platform, tmp_path)
    key = config.platform.uv_target
    monkeypatch.setitem(_PINNED["uv"]["sha256"], key, _sha256(payload_path.read_bytes()))
    monkeypatch.setattr(bootstrap_module, "download", _FakeDownload(payload_path))

    def dll_missing(command, **_kwargs):
        raise CommandError([str(item) for item in command], 3221225781, "STATUS_DLL_NOT_FOUND")

    monkeypatch.setattr(bootstrap_module, "run_capture", dll_missing)

    with pytest.raises(DownloadError, match="not runnable"):
        Bootstrap(config)._fetch_and_install("uv")
    assert not config.uv_path.exists()
    assert not (config.bin_dir / ".uv.ok").exists()


# -- 3. uv isolation: --no-config, only-managed Python ------------------------


def _record_run_stream(
    monkeypatch: pytest.MonkeyPatch, module: object
) -> list[tuple[list[str], dict]]:
    calls: list[tuple[list[str], dict]] = []

    def fake(command, **kwargs):
        calls.append(([str(item) for item in command], kwargs))
        return 0

    monkeypatch.setattr(module, "run_stream", fake)
    return calls


def test_uv_venv_ignores_cwd_config_and_is_bounded(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _record_run_stream(monkeypatch, uvtools_module)
    uv = uvtools_module.Uv(config, config.bin_dir / f"uv{config.platform.exe}")

    uv.venv(tmp_path / "venv", "3.12")

    argv, kwargs = calls[0]
    assert "--no-config" in argv
    assert "venv" in argv
    assert kwargs["timeout"] == 900.0
    assert kwargs["env"]["UV_PYTHON_PREFERENCE"] == "only-managed"


def test_uv_pip_install_ignores_cwd_config_and_honours_venv_timeout(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _record_run_stream(monkeypatch, uvtools_module)
    config.defaults.venv_timeout = 30.0
    uv = uvtools_module.Uv(config, config.bin_dir / f"uv{config.platform.exe}")

    uv.pip_install(tmp_path / "venv", ["cmake", "ninja"])

    argv, kwargs = calls[0]
    assert "--no-config" in argv
    assert argv[argv.index("pip") + 1] == "install"
    assert argv[-2:] == ["cmake", "ninja"]
    assert kwargs["timeout"] == 30.0


def test_uv_env_keeps_explicit_user_preferences(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_PYTHON_PREFERENCE", "system")
    monkeypatch.setenv("UV_INDEX_URL", "https://pypi.corp.example/simple")

    env = uvtools_module.Uv(config, config.uv_path)._env()

    assert env["UV_PYTHON_PREFERENCE"] == "system"
    assert env["UV_INDEX_URL"] == "https://pypi.corp.example/simple"
    assert env["UV_CACHE_DIR"] == str(config.uv_cache_dir)
    assert env["UV_PYTHON_INSTALL_DIR"] == str(config.uv_python_dir)


def test_uv_env_disables_tls_verification_when_asked(config: Config) -> None:
    config.ssl_verify = False

    env = uvtools_module.Uv(config, config.uv_path)._env()

    # uv's --allow-insecure-host for every host: PyPI, managed Pythons, mirrors.
    assert env["UV_INSECURE_HOST"] == "*"
    assert "SSL_CERT_FILE" not in env


def test_uv_env_trusts_the_ca_bundle_instead_of_the_bundled_roots(config: Config) -> None:
    config.ca_bundle = "/etc/corp-ca/ca-bundle.pem"

    env = uvtools_module.Uv(config, config.uv_path)._env()

    assert env["SSL_CERT_FILE"] == "/etc/corp-ca/ca-bundle.pem"
    assert "UV_INSECURE_HOST" not in env


def test_uv_env_keeps_an_explicit_narrower_user_tls_setting(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.ssl_verify = False
    config.ca_bundle = "/etc/corp-ca/ca-bundle.pem"
    monkeypatch.setenv("UV_INSECURE_HOST", "pypi.corp.example")
    monkeypatch.setenv("SSL_CERT_FILE", "/other/ca.pem")

    env = uvtools_module.Uv(config, config.uv_path)._env()

    assert env["UV_INSECURE_HOST"] == "pypi.corp.example"
    assert env["SSL_CERT_FILE"] == "/other/ca.pem"


# -- 4. conda environment isolation ------------------------------------------


def test_conda_env_drops_inherited_conda_and_mamba_variables(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONDA_SUBDIR", "win-64")
    monkeypatch.setenv("CONDA_PREFIX", "/opt/conda/envs/somewhere")
    monkeypatch.setenv("CONDA_SOLVER", "classic")
    monkeypatch.setenv("CONDA_OVERRIDE_OSX", "11.0")
    monkeypatch.setenv("MAMBA_QUIET", "1")
    monkeypatch.setenv("MAMBA_ROOT_PREFIX", "/tmp/should-be-replaced")
    monkeypatch.setenv("GE_TEST_KEPT", "1")

    env = conda_module.Conda(config, config.micromamba_path)._env()

    assert "CONDA_SUBDIR" not in env
    assert "CONDA_SOLVER" not in env
    assert "MAMBA_QUIET" not in env
    assert {k for k in env if k.startswith(("CONDA_", "MAMBA_"))} == {
        "MAMBA_ROOT_PREFIX",
        "MAMBA_NO_BANNER",
        "CONDA_PKGS_DIRS",
    }
    assert env["MAMBA_ROOT_PREFIX"] == str(config.mamba_root)
    assert env["CONDA_PKGS_DIRS"] == str(config.mamba_root / "pkgs")
    assert env["MAMBA_NO_BANNER"] == "1"
    assert env["GE_TEST_KEPT"] == "1"
    assert "MAMBA_SSL_VERIFY" not in env  # verification stays on by default


def test_conda_env_disables_tls_verification_when_asked(config: Config) -> None:
    config.ssl_verify = False

    # --no-rc ignores .condarc, so the MAMBA_SSL_VERIFY variable is the lever.
    env = conda_module.Conda(config, config.micromamba_path)._env()

    assert env["MAMBA_SSL_VERIFY"] == "false"


def test_conda_env_trusts_the_ca_bundle_when_asked(config: Config) -> None:
    config.ca_bundle = "/etc/corp-ca/ca-bundle.pem"

    env = conda_module.Conda(config, config.micromamba_path)._env()

    # libmamba's ssl_verify accepts a CA bundle path as well as false/true.
    assert env["MAMBA_SSL_VERIFY"] == "/etc/corp-ca/ca-bundle.pem"


def test_conda_env_ignores_an_inherited_mamba_ssl_verify(config: Config) -> None:
    config.ssl_verify = False
    conda = conda_module.Conda(config, config.micromamba_path)

    # Whatever a user exported is stripped like every other MAMBA_* variable;
    # only ge's own policy reaches the solver.
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("MAMBA_SSL_VERIFY", "/somewhere/else.pem")
        assert conda._env()["MAMBA_SSL_VERIFY"] == "false"


# -- 5. timeouts ---------------------------------------------------------------


def test_default_timeouts_out_of_the_box() -> None:
    defaults = Defaults(gcc="14", sysroot=None, python="3.12", runtime="static", tools=())
    assert defaults.solve_timeout == 3600.0
    assert defaults.venv_timeout == 900.0
    positional = Defaults("14", "2.17", "3.12", "static", ("cmake",))
    assert positional.solve_timeout == 3600.0
    assert positional.venv_timeout == 900.0


def test_timeouts_read_from_config_file_then_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "config.toml").write_text(
        "[defaults]\nsolve_timeout = 30\nvenv_timeout = 15\ndownload_timeout = 5\n",
        encoding="utf-8",
    )
    config = Config.load(root)
    assert config.download_timeout == 5.0
    assert config.defaults.solve_timeout == 30.0
    assert config.defaults.venv_timeout == 15.0

    monkeypatch.setenv("GE_SOLVE_TIMEOUT", "120")
    monkeypatch.setenv("GE_VENV_TIMEOUT", "45")
    config = Config.load(root)
    assert config.defaults.solve_timeout == 120.0
    assert config.defaults.venv_timeout == 45.0


@pytest.mark.parametrize(
    ("env_name", "value"),
    [
        ("GE_DOWNLOAD_TIMEOUT", "0"),
        ("GE_DOWNLOAD_TIMEOUT", "-5"),
        ("GE_DOWNLOAD_TIMEOUT", "abc"),
        ("GE_DOWNLOAD_TIMEOUT", "nan"),
        ("GE_DOWNLOAD_TIMEOUT", "inf"),
        ("GE_SOLVE_TIMEOUT", "0"),
        ("GE_VENV_TIMEOUT", "-1"),
        ("GE_VENV_TIMEOUT", "soon"),
    ],
)
def test_invalid_timeout_values_are_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env_name: str, value: str
) -> None:
    monkeypatch.setenv(env_name, value)
    with pytest.raises(UsageError):
        Config.load(tmp_path)


def test_zero_download_timeout_in_config_file_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("[defaults]\ndownload_timeout = 0\n", encoding="utf-8")
    with pytest.raises(UsageError, match="positive"):
        Config.load(tmp_path)


def test_conda_create_passes_solve_timeout(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _record_run_stream(monkeypatch, conda_module)
    config.defaults.solve_timeout = 1200.0

    conda_module.Conda(config, config.micromamba_path).create(
        tmp_path / "env" / "conda", ["gcc_linux-64=14.3.0"]
    )

    argv, kwargs = calls[0]
    assert kwargs["timeout"] == 1200.0
    assert "--no-rc" in argv
    assert "--override-channels" in argv


# -- 6. `ge config` data --------------------------------------------------------


def test_as_dict_exposes_timeouts_and_bootstrap_pins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    platform = current_platform()
    data = Config.load(tmp_path).as_dict()

    assert data["download_timeout"] == 60.0
    assert data["solve_timeout"] == 3600.0
    assert data["venv_timeout"] == 900.0
    bootstrap = data["bootstrap"]
    assert bootstrap["uv_version"] == _PINNED["uv"]["version"]
    assert bootstrap["micromamba_version"] == _PINNED["micromamba"]["version"]
    assert bootstrap["uv_sha256"] == _PINNED["uv"]["sha256"][platform.uv_target]
    assert bootstrap["micromamba_sha256"] == _PINNED["micromamba"]["sha256"][platform.conda_subdir]
    assert bootstrap["overrides"] == {}


def test_as_dict_lists_user_overrides_and_redacts_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GE_UV_VERSION", "0.99.0")
    monkeypatch.setenv("GE_UV_URL", "https://user:token@mirror.example.com/uv.tar.gz")
    monkeypatch.setenv("GE_MICROMAMBA_SHA256", "f" * 64)
    monkeypatch.setenv("GE_ALLOW_INSECURE_BOOTSTRAP_URL", "1")

    bootstrap = Config.load(tmp_path).as_dict()["bootstrap"]

    assert bootstrap["uv_version"] == "0.99.0"
    assert bootstrap["micromamba_sha256"] == "f" * 64
    assert bootstrap["overrides"]["GE_UV_URL"] == "https://***@mirror.example.com/uv.tar.gz"
    assert set(bootstrap["overrides"]) == {
        "GE_UV_VERSION",
        "GE_UV_URL",
        "GE_MICROMAMBA_SHA256",
        "GE_ALLOW_INSECURE_BOOTSTRAP_URL",
    }


def test_describe_never_raises_on_invalid_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GE_UV_URL", "http://evil")
    monkeypatch.setenv("GE_UV_SHA256", "not-hex")

    summary = describe(current_platform())

    assert summary["uv_sha256"] == "not-hex"
    assert summary["overrides"]["GE_UV_URL"] == "http://evil"


def test_describe_lists_the_tls_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_text("", encoding="utf-8")
    monkeypatch.setenv("GE_SSL_VERIFY", "false")
    monkeypatch.setenv("GE_CA_BUNDLE", str(bundle))

    config = Config.load(tmp_path / "root")
    assert config.ssl_verify is False
    assert config.ca_bundle == str(bundle.resolve())
    assert config.as_dict()["ssl_verify"] is False
    assert config.as_dict()["ca_bundle"] == str(bundle.resolve())
    assert set(describe(config.platform)["overrides"]) == {"GE_SSL_VERIFY", "GE_CA_BUNDLE"}
