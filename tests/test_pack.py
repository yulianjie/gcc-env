"""Unit tests for `ge pack` / `ge import`: the manifest, wheel selection, the
archive round trip and the offline import.

micromamba, uv and every download are faked; nothing here touches the network
or ~/.ge.  The fakes write the on-disk layout that EnvManager expects, so an
import goes through the real transactional build, metadata and shims.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import ssl
import tarfile
import urllib.error
import zipfile
from pathlib import Path

import pytest

import gcc_env.pack as pack_module
from gcc_env.bootstrap import _PINNED, Bootstrap, _default_url
from gcc_env.cli import build_parser
from gcc_env.compiler import Toolchain, compiler_specs, default_env_name
from gcc_env.conda import Conda, parse_solution, solution_failure
from gcc_env.config import Config, Defaults
from gcc_env.envs import EnvManager
from gcc_env.errors import DownloadError, EnvError, PlatformError, UsageError
from gcc_env.pack import (
    ENGINES,
    KIND,
    MANIFEST,
    Bundle,
    Package,
    import_bundle,
    output_path,
    pack,
    pypi_wheel,
    read_manifest,
    verify_files,
    wheel_score,
)
from gcc_env.platforms import Platform, current_platform, platform_from_subdir
from gcc_env.util import safe_extract_tar, sha256_file
from gcc_env.uvtools import Uv, parse_python_list, parse_requirements

from .conftest import make_environment

LINUX = Platform("linux", "x86_64", "linux-64", "x86_64-unknown-linux-gnu", "")
AARCH64 = Platform("linux", "aarch64", "linux-aarch64", "aarch64-unknown-linux-gnu", "")
MACOS = Platform("darwin", "aarch64", "osx-arm64", "aarch64-apple-darwin", "")
WINDOWS = Platform("windows", "x86_64", "win-64", "x86_64-pc-windows-msvc", ".exe")

TARGET = "x86_64-conda-linux-gnu"
CHANNEL = "https://conda.anaconda.org/conda-forge/linux-64/"
PYPI = "https://files.pythonhosted.org/packages/aa/"
INTERPRETER_URL = "https://example.invalid/cpython-3.12.13-test.tar.gz"
INTERPRETER_KEY = "cpython-3.12.13-test"
WHEELS = {
    "cmake": [
        "cmake-4.5.1-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
        "cmake-4.5.1-py3-none-manylinux_2_28_aarch64.whl",
        "cmake-4.5.1-py3-none-macosx_10_10_universal2.whl",
        "cmake-4.5.1-py3-none-win_amd64.whl",
        "cmake-4.5.1.tar.gz",
    ],
    "ninja": [
        "ninja-1.13.2-py3-none-manylinux_2_12_x86_64.manylinux2010_x86_64.whl",
        "ninja-1.13.2-py3-none-manylinux_2_26_aarch64.manylinux_2_28_aarch64.whl",
        "ninja-1.13.2-py3-none-macosx_10_9_universal2.whl",
        "ninja-1.13.2-py3-none-win_amd64.whl",
    ],
}


# ---------------------------------------------------------------------------
# Fixtures' data
# ---------------------------------------------------------------------------


def _payload(url: str) -> bytes:
    return b"archive:" + url.encode()


def _digest(url: str) -> str:
    return hashlib.sha256(_payload(url)).hexdigest()


def _record(name: str, version: str, build: str) -> dict:
    fn = f"{name}-{version}-{build}.conda"
    return {
        "name": name,
        "version": version,
        "build": build,
        "subdir": "linux-64",
        "fn": fn,
        "url": CHANNEL + fn,
        "sha256": _digest(CHANNEL + fn),
        "size": 1234,
    }


GCC = _record("gcc_linux-64", "14.2.0", "h5910c8f_10")
PATCHELF = _record("patchelf", "0.17.2", "h58526e2_0")
SOLUTION = {"actions": {"LINK": [GCC, PATCHELF], "PREFIX": "nowhere"}, "success": True}


def _config(tmp_path: Path, platform: Platform) -> Config:
    defaults = Defaults(
        gcc="14",
        sysroot="2.17" if platform.is_linux else None,
        python="3.12",
        runtime="static",
        tools=("cmake", "ninja"),
    )
    config = Config(root=tmp_path / "ge", platform=platform, defaults=defaults)
    config.ensure_layout()
    return config


def _other(platform: Platform) -> Platform:
    return WINDOWS if not platform.is_windows else LINUX


def _interpreter_archive(platform: Platform) -> bytes:
    """A python-build-standalone-looking archive: a top-level ``python/`` dir."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        if platform.is_windows:
            info = tarfile.TarInfo("python/python.exe")
            info.size = 0
            tar.addfile(info, io.BytesIO(b""))
        else:
            info = tarfile.TarInfo("python/bin/python3.12")
            info.size = 0
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(b""))
            for name in ("python", "python3"):
                link = tarfile.TarInfo(f"python/bin/{name}")
                link.type = tarfile.SYMTYPE
                link.linkname = "python3.12"
                tar.addfile(link)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeFetch:
    """Stands in for the downloader: deterministic bytes per URL, records calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Path, str | None]] = []
        self.payloads: dict[str, bytes] = {}

    def __call__(self, url: str, destination: Path, sha256: str | None) -> Path:
        self.calls.append((url, destination, sha256))
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.payloads.get(url, _payload(url)))
        return destination

    def urls(self) -> list[str]:
        return [url for url, _destination, _sha in self.calls]


def fake_pypi(url: str, *, config: Config) -> dict:
    name = url.split("/")[-3]
    entries = []
    for filename in WHEELS[name]:
        entries.append(
            {
                "filename": filename,
                "packagetype": "bdist_wheel" if filename.endswith(".whl") else "sdist",
                "url": PYPI + filename,
                "digests": {"sha256": _digest(PYPI + filename)},
                "size": 10,
            }
        )
    return {"urls": entries}


class FakeConda(Conda):
    """A dry-run solve from canned records and an ``install_files`` that fakes a prefix."""

    def __init__(self, config: Config, micromamba: Path) -> None:
        super().__init__(config, micromamba)
        self.solves: list[tuple[Path, list[str], Platform | None]] = []
        self.installs: list[tuple[Path, list[tuple[Path, str]]]] = []

    def solve(
        self, prefix: Path, packages: list[str], platform: Platform | None = None
    ) -> list[dict]:
        self.solves.append((prefix, list(packages), platform))
        return [dict(entry) for entry in SOLUTION["actions"]["LINK"]]

    def install_files(self, prefix: Path, files: list[tuple[Path, str]]) -> None:
        self.installs.append((prefix, list(files)))
        bin_dir = prefix / ("Library/bin" if self.config.platform.is_windows else "bin")
        bin_dir.mkdir(parents=True, exist_ok=True)
        exe = self.config.platform.exe
        for tool in ("gcc", "g++"):
            (bin_dir / f"{TARGET}-{tool}{exe}").write_text("", encoding="utf-8")
        meta = prefix / "conda-meta"
        meta.mkdir(exist_ok=True)
        for archive, digest in files:
            fn = archive.name
            name = fn.rsplit("-", 2)[0]
            record = {
                "name": name,
                "version": "14.2.0",
                "url": CHANNEL + fn,
                "sha256": digest,
                "fn": fn,
            }
            (meta / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


class FakeUv:
    def __init__(self, config: Config, uv: Path) -> None:
        self.config = config
        self.downloads: list[tuple[Platform, str]] = []
        self.resolved: list[tuple[Platform, str, list[str]]] = []
        self.venvs: list[tuple[Path, Path, bool]] = []
        self.installed: list[tuple[Path, Path, list[str]]] = []

    def python_download(self, platform: Platform, version: str) -> tuple[str, str, str]:
        self.downloads.append((platform, version))
        return INTERPRETER_URL, INTERPRETER_KEY, "3.12.13"

    def resolve_tools(
        self, platform: Platform, python_version: str, tools: list[str]
    ) -> dict[str, str]:
        self.resolved.append((platform, python_version, list(tools)))
        return {tool: "4.5.1" for tool in tools}

    def venv(self, destination: Path, python: Path, *, seed: bool = True) -> Path:
        self.venvs.append((destination, Path(python), seed))
        bin_dir = destination / ("Scripts" if os.name == "nt" else "bin")
        bin_dir.mkdir(parents=True)
        name = "python.exe" if os.name == "nt" else "python"
        (bin_dir / name).write_text("", encoding="utf-8")
        return Uv.python(destination)

    def pip_install_offline(self, venv: Path, wheels: Path, packages: list[str]) -> None:
        self.installed.append((venv, wheels, list(packages)))

    def version(self) -> str:
        return "uv 0.13.10 (fake)"

    python = staticmethod(Uv.python)

    @staticmethod
    def python_version(python: Path) -> str:
        return "3.12.13"


class FakeBootstrap(Bootstrap):
    """Real plans, but nothing is downloaded or run; engines are "missing" on demand."""

    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self.installed: list[tuple[str, Path, str | None]] = []
        self.missing: set[str] = set(ENGINES)

    def micromamba(self, *, install: bool = True) -> Path:
        return self.config.micromamba_path

    def uv(self, *, install: bool = True) -> Path:
        return self.config.uv_path

    def locate(self, tool: str) -> Path | None:
        return None if tool in self.missing else self.config.bin_dir / tool

    def install_archive(self, plan, archive: Path) -> Path:
        self.installed.append((plan.tool, archive, plan.sha256))
        target = self._binary_path(plan.tool)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"engine")
        return target


def fake_discover(prefix: Path, platform: Platform) -> Toolchain:
    bin_dir = prefix / ("Library/bin" if platform.is_windows else "bin")
    exe = platform.exe
    return Toolchain(
        cc=bin_dir / f"{TARGET}-gcc{exe}",
        cxx=bin_dir / f"{TARGET}-g++{exe}",
        version="14.2.0",
        target=TARGET,
    )


def make_manager(
    config: Config, *, bootstrap: FakeBootstrap | None = None
) -> tuple[EnvManager, FakeConda, FakeUv, FakeBootstrap]:
    conda = FakeConda(config, config.micromamba_path)
    uv = FakeUv(config, config.uv_path)
    boot = bootstrap or FakeBootstrap(config)
    manager = EnvManager(
        config,
        bootstrap=boot,
        conda_factory=lambda cfg, micromamba: conda,
        uv_factory=lambda cfg, uv_path: uv,
        discover=fake_discover,
    )
    return manager, conda, uv, boot


def _pin_fake_engines(monkeypatch: pytest.MonkeyPatch, platform: Platform) -> None:
    """Pin the engine digests to the fake payloads so `verify_files` accepts them."""
    for tool in ENGINES:
        url = _default_url(tool, platform, _PINNED[tool]["version"])
        key = platform.uv_target if tool == "uv" else platform.conda_subdir
        monkeypatch.setitem(_PINNED[tool]["sha256"], key, _digest(url))


def _pack_current_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs
) -> tuple[Config, EnvManager, FakeConda, FakeUv, FakeBootstrap, Path]:
    platform = current_platform()
    config = _config(tmp_path, platform)
    manager, conda, uv, boot = make_manager(config)
    fetcher = FakeFetch()
    fetcher.payloads[INTERPRETER_URL] = _interpreter_archive(platform)
    monkeypatch.setattr(pack_module, "_fetch_json", fake_pypi)
    _pin_fake_engines(monkeypatch, platform)
    kwargs.setdefault("output", tmp_path / "bundle.tar.gz")
    archive = pack(config, manager, gcc="14", fetcher=fetcher, **kwargs)
    return config, manager, conda, uv, boot, archive


def _manifest_of(archive: Path) -> tuple[str, Bundle]:
    with tarfile.open(archive) as tar:
        top = tar.getnames()[0].split("/")[0]
        data = json.loads(tar.extractfile(f"{top}/{MANIFEST}").read())
    return top, Bundle.from_json(data)


def _extract_tar(archive: Path, destination: Path) -> None:
    """Plain extraction for test setup (ge itself uses safe_extract_tar)."""
    with tarfile.open(archive) as tar:
        if getattr(tarfile, "data_filter", None) is not None:
            tar.extractall(destination, filter="data")
        else:
            tar.extractall(destination)


# ---------------------------------------------------------------------------
# Platforms
# ---------------------------------------------------------------------------


def test_platform_from_subdir_round_trips_every_known_subdir() -> None:
    assert platform_from_subdir("linux-64") == LINUX
    assert platform_from_subdir("linux-aarch64") == AARCH64
    assert platform_from_subdir("osx-arm64") == MACOS
    assert platform_from_subdir("WIN-64") == WINDOWS
    assert platform_from_subdir("win-64").exe == ".exe"


def test_platform_from_subdir_rejects_unknown_names() -> None:
    with pytest.raises(PlatformError) as excinfo:
        platform_from_subdir("linux-x86_64")
    assert "unsupported platform" in excinfo.value.message
    assert "linux-64" in (excinfo.value.hint or "")


# ---------------------------------------------------------------------------
# micromamba solution / conda-meta locks
# ---------------------------------------------------------------------------


def test_parse_solution_keeps_the_link_records() -> None:
    dump = {**SOLUTION, "actions": {**SOLUTION["actions"], "FETCH": [GCC]}}
    records = parse_solution(json.dumps(dump))
    assert [record["fn"] for record in records] == [GCC["fn"], PATCHELF["fn"]]


@pytest.mark.parametrize("text", ["{}", json.dumps({"actions": {"LINK": []}}), "not json"])
def test_parse_solution_rejects_dumps_without_packages(text: str) -> None:
    with pytest.raises(EnvError):
        parse_solution(text)


def test_parse_solution_requires_a_url_per_package() -> None:
    with pytest.raises(EnvError):
        parse_solution(json.dumps({"actions": {"LINK": [{"name": "x"}]}}))


def test_solution_failure_quotes_the_critical_log_lines() -> None:
    dump = {
        "log_history": [
            {"level": "warning", "message": "Retrying"},
            {"level": "critical", "message": "Download error (35)"},
        ]
    }
    error = solution_failure(json.dumps(dump), "fallback")
    assert "Download error (35)" in error.message
    assert "GE_CONDA_CHANNELS" in (error.hint or "")
    assert "fallback" in solution_failure("garbage", "fallback").message


def test_lock_records_reads_urls_and_digests_from_conda_meta(tmp_path: Path) -> None:
    config = _config(tmp_path, current_platform())
    prefix = tmp_path / "prefix"
    (prefix / "conda-meta").mkdir(parents=True)
    (prefix / "conda-meta" / "gcc.json").write_text(json.dumps(GCC), encoding="utf-8")
    (prefix / "conda-meta" / "broken.json").write_text("{", encoding="utf-8")
    (prefix / "conda-meta" / "pinned.json").write_text(
        json.dumps({"name": "pinned"}), encoding="utf-8"
    )
    records = Conda(config, config.micromamba_path).lock_records(prefix)
    assert [record["fn"] for record in records] == [GCC["fn"]]


def test_package_from_record_fills_size_only_when_positive() -> None:
    assert Package.from_record(GCC).size == 1234
    assert Package.from_record({**GCC, "size": 0}).size is None
    assert Package.from_record({**GCC, "size": None}).size is None
    with pytest.raises(EnvError):
        Package.from_record({"name": "x"})


# ---------------------------------------------------------------------------
# uv: interpreter lookup and requirement resolution
# ---------------------------------------------------------------------------


def _python_entry(
    key: str, os_name: str, arch: str, libc: str, version: str = "3.12.13", **extra
) -> dict:
    return {
        "key": key,
        "version": version,
        "url": f"https://example.invalid/{key}.tar.gz",
        "os": os_name,
        "arch": arch,
        "libc": libc,
        "variant": "default",
        "implementation": "cpython",
        **extra,
    }


PYTHON_LIST = [
    _python_entry("cpython-3.12.11-linux-x86_64-gnu", "linux", "x86_64", "gnu", "3.12.11"),
    _python_entry("cpython-3.12.13-linux-x86_64-gnu", "linux", "x86_64", "gnu"),
    _python_entry("cpython-3.12.13-linux-x86_64-musl", "linux", "x86_64", "musl"),
    _python_entry("cpython-3.12.13-linux-aarch64-gnu", "linux", "aarch64", "gnu"),
    _python_entry(
        "cpython-3.12.13-linux-x86_64-gnu-freethreaded",
        "linux",
        "x86_64",
        "gnu",
        variant="freethreaded",
    ),
    _python_entry("cpython-3.13.9-linux-x86_64-gnu", "linux", "x86_64", "gnu", "3.13.9"),
    _python_entry("cpython-3.12.13-macos-x86_64-none", "macos", "x86_64", "none"),
    _python_entry("cpython-3.12.13-windows-x86_64-none", "windows", "x86_64", "none"),
    _python_entry(
        "graalpy-3.12.0-linux-x86_64-gnu", "linux", "x86_64", "gnu", implementation="graalpy"
    ),
]


def test_parse_python_list_picks_the_newest_default_build_for_the_platform() -> None:
    url, key, version = parse_python_list(json.dumps(PYTHON_LIST), LINUX, "3.12")
    assert (url, key, version) == (
        "https://example.invalid/cpython-3.12.13-linux-x86_64-gnu.tar.gz",
        "cpython-3.12.13-linux-x86_64-gnu",
        "3.12.13",
    )
    assert parse_python_list(json.dumps(PYTHON_LIST), AARCH64, "3.12")[1].endswith("aarch64-gnu")
    assert parse_python_list(json.dumps(PYTHON_LIST), WINDOWS, "3.12.13")[1].endswith(
        "windows-x86_64-none"
    )


def test_parse_python_list_honours_an_exact_patch_request() -> None:
    assert parse_python_list(json.dumps(PYTHON_LIST), LINUX, "3.12.11")[2] == "3.12.11"


def test_parse_python_list_reports_a_missing_build() -> None:
    with pytest.raises(EnvError) as excinfo:
        parse_python_list(json.dumps(PYTHON_LIST), LINUX, "3.11")
    assert "no CPython 3.11 build" in excinfo.value.message
    with pytest.raises(EnvError):
        parse_python_list("garbage", LINUX, "3.12")


def test_parse_requirements_reads_versions_only() -> None:
    text = (
        "cmake==4.5.1 \\\n    --hash=sha256:abc \\\n    --hash=sha256:def\n"
        "ninja==1.13.2\n# comment\n\n"
    )
    assert parse_requirements(text) == {"cmake": "4.5.1", "ninja": "1.13.2"}


def test_parse_requirements_ignores_unpinned_lines() -> None:
    assert parse_requirements("-e .\ncmake>=3\n") == {}


# ---------------------------------------------------------------------------
# Wheels
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "platform", "python", "expected"),
    [
        (
            "cmake-4.5.1-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            LINUX,
            "3.12.13",
            (1, 17, 0),
        ),
        ("cmake-4.5.1-py3-none-manylinux_2_28_aarch64.whl", LINUX, "3.12.13", None),
        ("cmake-4.5.1-py3-none-manylinux_2_28_aarch64.whl", AARCH64, "3.12.13", (1, 28, 0)),
        ("x-1-py3-none-musllinux_1_2_x86_64.whl", LINUX, "3.12.13", None),
        ("x-1-cp312-cp312-manylinux_2_17_x86_64.whl", LINUX, "3.12.13", (1, 17, 0)),
        ("x-1-cp312-cp312-manylinux_2_17_x86_64.whl", LINUX, "3.11.9", None),
        ("x-1-cp39-abi3-manylinux_2_17_x86_64.whl", LINUX, "3.12.13", (1, 17, 0)),
        ("x-1-cp313-abi3-manylinux_2_17_x86_64.whl", LINUX, "3.12.13", None),
        ("x-1-py3-none-any.whl", AARCH64, "3.12.13", (9, 0, 0)),
        ("x-1-py3-none-macosx_10_10_universal2.whl", MACOS, "3.12.13", (1, 10, 10)),
        ("x-1-py3-none-macosx_12_0_x86_64.whl", MACOS, "3.12.13", None),
        ("x-1-py3-none-win_amd64.whl", WINDOWS, "3.12.13", (0, 0, 0)),
        ("x-1-py3-none-win_amd64.whl", LINUX, "3.12.13", None),
        ("x-1-py3-none-manylinux1_x86_64.whl", LINUX, "3.12.13", (2, 5, 0)),
        ("x-1.0.tar.gz", LINUX, "3.12.13", None),
        ("x-1-2-py3-none-any.whl", WINDOWS, "3.12.13", (9, 0, 0)),
    ],
)
def test_wheel_score(filename: str, platform: Platform, python: str, expected) -> None:
    assert wheel_score(filename, platform, python) == expected


@pytest.mark.parametrize(
    ("platform", "python", "expected"),
    [
        (LINUX, "3.12.13", "cmake-4.5.1-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"),
        (AARCH64, "3.12.13", "cmake-4.5.1-py3-none-manylinux_2_28_aarch64.whl"),
        (MACOS, "3.12.13", "cmake-4.5.1-py3-none-macosx_10_10_universal2.whl"),
        (WINDOWS, "3.12.13", "cmake-4.5.1-py3-none-win_amd64.whl"),
    ],
)
def test_pypi_wheel_selects_the_platform_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: Platform, python: str, expected: str
) -> None:
    monkeypatch.setattr(pack_module, "_fetch_json", fake_pypi)
    wheel = pypi_wheel("cmake", "4.5.1", platform, python, config=_config(tmp_path, platform))
    assert wheel.fn == expected
    assert wheel.url == PYPI + expected
    assert wheel.sha256 == _digest(wheel.url)
    assert (wheel.name, wheel.version) == ("cmake", "4.5.1")


def test_pypi_wheel_refuses_source_distributions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pack_module, "_fetch_json", fake_pypi)
    config = _config(tmp_path, WINDOWS)
    monkeypatch.setitem(WHEELS, "cmake", ["cmake-4.5.1.tar.gz"])
    with pytest.raises(EnvError) as excinfo:
        pypi_wheel("cmake", "4.5.1", WINDOWS, "3.12.13", config=config)
    assert "no wheel for cmake==4.5.1" in excinfo.value.message


# ---------------------------------------------------------------------------
# Bootstrap plans for another platform
# ---------------------------------------------------------------------------


def test_bootstrap_plan_ignores_overrides_for_another_platform(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_UV_URL", "https://mirror.example/uv-for-this-machine.tar.gz")
    monkeypatch.setenv("GE_UV_SHA256", "a" * 64)
    boot = Bootstrap(config)
    foreign = _other(config.platform)
    plan = boot.plan("uv", foreign)
    assert plan.url == _default_url("uv", foreign, _PINNED["uv"]["version"])
    assert plan.sha256 == _PINNED["uv"]["sha256"][foreign.uv_target]
    suffix = ".zip" if foreign.is_windows else ".tar.gz"
    assert plan.archive.name == f"uv-{foreign.uv_target}{suffix}"
    assert (
        boot.plan("micromamba", foreign).sha256
        == _PINNED["micromamba"]["sha256"][foreign.conda_subdir]
    )
    # for this machine the override still applies
    assert boot.plan("uv").url == "https://mirror.example/uv-for-this-machine.tar.gz"


def test_install_archive_installs_a_verified_bundle_engine(
    config: Config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    name = f"micromamba{config.platform.exe}"
    archive = tmp_path / "micromamba-bundle.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        payload = tmp_path / name
        payload.write_text("#!/bin/sh\necho micromamba 2.10.0\n", encoding="utf-8")
        tar.add(payload, arcname=f"bin/{name}")
    monkeypatch.setitem(
        _PINNED["micromamba"]["sha256"], config.platform.conda_subdir, sha256_file(archive)
    )
    monkeypatch.setattr(Bootstrap, "_validate", lambda self, path, args, label: "micromamba 2.10.0")
    boot = Bootstrap(config)
    plan = boot.plan("micromamba")
    assert boot.install_archive(plan, archive) == config.micromamba_path
    assert config.micromamba_path.is_file()
    # a different archive for the same plan is refused and left alone
    other = tmp_path / "tampered.tar.bz2"
    other.write_bytes(archive.read_bytes() + b"x")
    with pytest.raises(DownloadError):
        boot.install_archive(plan, other)
    assert other.is_file()


# ---------------------------------------------------------------------------
# Safe extraction of links (the interpreter archive)
# ---------------------------------------------------------------------------


def _tar_with(members: list[tuple[str, str, str]], path: Path) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name, kind, target in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = 0
                tar.addfile(info, io.BytesIO(b""))
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tar.addfile(info)
            else:
                info.type = tarfile.LNKTYPE
                info.linkname = target
                tar.addfile(info)
    return path


@pytest.mark.parametrize("target", ["/etc/passwd", "C:/Windows/system32"])
def test_safe_extract_tar_refuses_absolute_links(tmp_path: Path, target: str) -> None:
    archive = _tar_with([("python/bin/python", "symlink", target)], tmp_path / "a.tar.gz")
    with pytest.raises(DownloadError):
        safe_extract_tar(archive, tmp_path / "out", allow_links=True)
    assert not (tmp_path / "out" / "python" / "bin" / "python").exists()


@pytest.mark.parametrize(
    ("member", "target"),
    [
        ("python", "../../escape"),  # out/python -> out/../../escape
        ("python/bin/python", "../../../escape"),
    ],
)
def test_safe_extract_tar_refuses_links_leaving_the_destination(
    tmp_path: Path, member: str, target: str
) -> None:
    archive = _tar_with([(member, "symlink", target)], tmp_path / "a.tar.gz")
    with pytest.raises(DownloadError) as excinfo:
        safe_extract_tar(archive, tmp_path / "out", allow_links=True)
    assert "outside the destination" in (excinfo.value.hint or "")
    assert not (tmp_path / "out" / member).exists()


def test_safe_extract_tar_refuses_hard_links_outside_the_archive(tmp_path: Path) -> None:
    archive = _tar_with([("python/copy", "hardlink", "../../../etc/passwd")], tmp_path / "a.tar.gz")
    with pytest.raises(DownloadError):
        safe_extract_tar(archive, tmp_path / "out", allow_links=True)


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks needs a privilege on Windows")
def test_safe_extract_tar_keeps_relative_links_inside_the_tree(tmp_path: Path) -> None:
    archive = _tar_with(
        [
            ("python/bin/python3.12", "file", ""),
            ("python/bin/python3", "symlink", "python3.12"),
            ("python/bin/python", "symlink", "python3"),
            ("python/lib/libpython3.12.so", "symlink", "libpython3.12.so.1.0"),
        ],
        tmp_path / "a.tar.gz",
    )
    (tmp_path / "out" / "python" / "lib" / "libpython3.12.so.1.0").parent.mkdir(parents=True)
    safe_extract_tar(archive, tmp_path / "out", allow_links=True)
    assert os.readlink(tmp_path / "out" / "python" / "bin" / "python") == "python3"
    assert (
        os.readlink(tmp_path / "out" / "python" / "lib" / "libpython3.12.so")
        == "libpython3.12.so.1.0"
    )
    assert (tmp_path / "out" / "python" / "bin" / "python3.12").is_file()


def test_safe_extract_tar_still_refuses_links_by_default(tmp_path: Path) -> None:
    archive = _tar_with([("python/bin/python", "symlink", "python3.12")], tmp_path / "a.tar.gz")
    with pytest.raises(DownloadError):
        safe_extract_tar(archive, tmp_path / "out")


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def _bundle(**overrides) -> dict:
    data = {
        "schema": 1,
        "kind": KIND,
        "name": "gcc-14",
        "platform": "linux-64",
        "gcc": "14",
        "sysroot": "2.17",
        "runtime": "static",
        "channels": ["conda-forge"],
        "packages": [Package.from_record(GCC).to_json()],
        "python": {"enabled": False, "tools": []},
        "engines": {},
    }
    data.update(overrides)
    return data


def test_bundle_round_trips_through_json() -> None:
    bundle = Bundle.from_json(_bundle())
    assert bundle.to_json() == Bundle.from_json(bundle.to_json()).to_json()
    assert bundle.label == "gcc-14 (linux-64)"
    assert [package.fn for _directory, package in bundle.files] == [GCC["fn"]]


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"kind": "something-else"}, "not a gcc-env bundle"),
        ({"schema": 2}, "newer ge"),
        ({"schema": 0}, "invalid schema"),
        ({"name": "../evil"}, "invalid bundle"),
        ({"platform": "linux-x86_64"}, "unknown platform"),
        ({"runtime": "fast"}, "runtime"),
        ({"packages": []}, "no conda packages"),
        ({"packages": [{"fn": "../x.conda", "url": "https://x/x.conda"}]}, "unsafe"),
        (
            {"packages": [{"fn": "x.conda", "url": "https://h/x.conda", "sha256": "zz"}]},
            "malformed sha256",
        ),
    ],
)
def test_bundle_from_json_rejects_bad_manifests(overrides: dict, fragment: str) -> None:
    with pytest.raises(EnvError) as excinfo:
        Bundle.from_json(_bundle(**overrides))
    assert fragment in excinfo.value.message


def test_package_explicit_line() -> None:
    package = Package(fn="x.conda", url="https://h/x.conda", sha256="a" * 64)
    assert package.explicit == f"https://h/x.conda#{'a' * 64}"
    assert Package(fn="x.conda", url="https://h/x.conda", sha256="").explicit == "https://h/x.conda"


def test_package_file_names_allow_underscores_but_refuse_paths() -> None:
    # conda-forge really ships ``_openmp_mutex-4.5-20_gnu.conda``
    for fn in (
        "_openmp_mutex-4.5-20_gnu.conda",
        "cmake-4.5.1-py3-none-any.whl",
        "x+20260414.tar.gz",
    ):
        assert Package.from_json({"fn": fn, "url": "https://h/" + fn}).fn == fn
    for fn in ("..conda", ".hidden", "a/b.conda", "a\\b.conda", "C:evil.conda", "", "a b.conda"):
        with pytest.raises(EnvError):
            Package.from_json({"fn": fn, "url": "https://h/x"})


def test_verify_files_reports_missing_and_corrupt_archives(tmp_path: Path) -> None:
    bundle = Bundle.from_json(
        _bundle(
            engines={"uv": Package(fn="uv.tgz", url="https://h/uv.tgz", sha256="b" * 64).to_json()}
        )
    )
    root = tmp_path / "bundle"
    (root / "pkgs").mkdir(parents=True)
    (root / "pkgs" / GCC["fn"]).write_bytes(b"wrong")
    with pytest.raises(EnvError) as excinfo:
        verify_files(bundle, root)
    message = excinfo.value.message
    assert "corrupt" in message and GCC["fn"] in message
    assert "missing: engines/uv.tgz" in message
    # a correct file passes and a missing digest is filled in from the file
    (root / "pkgs" / GCC["fn"]).write_bytes(_payload(GCC["url"]))
    bundle.engines["uv"].sha256 = ""
    (root / "engines").mkdir()
    (root / "engines" / "uv.tgz").write_bytes(b"engine")
    verify_files(bundle, root)
    assert bundle.engines["uv"].sha256 == hashlib.sha256(b"engine").hexdigest()


def test_output_path_rules(tmp_path: Path) -> None:
    assert (
        output_path(None, "gcc-14", "linux-64", force=False)
        == Path.cwd() / "gcc-14-linux-64.tar.gz"
    )
    assert (
        output_path(tmp_path, "gcc-14", "linux-64", force=False)
        == tmp_path / "gcc-14-linux-64.tar.gz"
    )
    assert output_path(tmp_path / "x.zip", "gcc-14", "linux-64", force=False) == tmp_path / "x.zip"
    assert output_path(tmp_path / "x.TGZ", "gcc-14", "linux-64", force=False) == tmp_path / "x.TGZ"
    assert output_path(tmp_path / "x", "gcc-14", "linux-64", force=False) == tmp_path / "x.tar.gz"
    existing = output_path(tmp_path, "gcc-14", "linux-64", force=False)
    existing.write_bytes(b"old")
    with pytest.raises(EnvError):
        output_path(tmp_path, "gcc-14", "linux-64", force=False)
    assert output_path(tmp_path, "gcc-14", "linux-64", force=True) == existing


# ---------------------------------------------------------------------------
# ge pack
# ---------------------------------------------------------------------------


def test_pack_resolves_a_foreign_platform_without_installing_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = current_platform()
    config = _config(tmp_path, current)
    manager, conda, uv, _boot = make_manager(config)
    fetcher = FakeFetch()
    monkeypatch.setattr(pack_module, "_fetch_json", fake_pypi)
    output = tmp_path / "out" / "gcc-14.3.0-linux-64.tar.gz"

    result = pack(
        config, manager, platform="linux-64", gcc="14.3.0", output=output, fetcher=fetcher
    )

    assert result == output and output.is_file()
    # a dry run for the target platform with that platform's compiler specs;
    # packing for the host platform passes no platform to micromamba at all.
    specs = ["gcc_linux-64=14.3.0", "gxx_linux-64=14.3.0", "sysroot_linux-64=2.17", "patchelf"]
    ((_prefix, solved, solved_for),) = conda.solves
    assert (solved, solved_for) == (specs, None if current == LINUX else LINUX)
    assert conda.installs == []
    assert list(config.envs_dir.iterdir()) == []
    assert not (config.cache_dir / f"pack-{os.getpid()}").exists()

    top, bundle = _manifest_of(output)
    assert top == "gcc-14.3.0-linux-64"
    assert (bundle.platform, bundle.gcc, bundle.sysroot, bundle.runtime) == (
        "linux-64",
        "14.3.0",
        "2.17",
        "static",
    )
    assert [package.fn for package in bundle.packages] == [GCC["fn"], PATCHELF["fn"]]
    assert all(package.sha256 == _digest(package.url) for package in bundle.packages)
    assert all(package.size == len(_payload(package.url)) for package in bundle.packages)
    assert bundle.python.enabled and bundle.python.tools == ["cmake", "ninja"]
    assert bundle.python.interpreter is not None
    assert bundle.python.interpreter.fn == f"python-{INTERPRETER_KEY}.tar.gz"
    assert bundle.python.interpreter.sha256 == _digest(INTERPRETER_URL)
    assert [wheel.name for wheel in bundle.python.wheels] == ["cmake", "ninja"]
    assert set(bundle.engines) == set(ENGINES)
    assert bundle.engines["micromamba"].url == Bootstrap(config).plan("micromamba", LINUX).url
    assert bundle.engines["micromamba"].sha256 == _PINNED["micromamba"]["sha256"]["linux-64"]
    assert bundle.ge_version

    with tarfile.open(output) as tar:
        names = set(tar.getnames())
        explicit = tar.extractfile(f"{top}/explicit.txt").read().decode()
    for member in (
        f"{top}/{MANIFEST}",
        f"{top}/pkgs/{GCC['fn']}",
        f"{top}/pkgs/{PATCHELF['fn']}",
        f"{top}/python/{bundle.python.interpreter.fn}",
        f"{top}/wheels/{bundle.python.wheels[0].fn}",
        f"{top}/engines/{bundle.engines['micromamba'].fn}",
        f"{top}/engines/{bundle.engines['uv'].fn}",
    ):
        assert member in names, member
    assert explicit.startswith("@EXPLICIT\n")
    assert bundle.packages[0].explicit in explicit

    # every archive was fetched exactly once, with the digests the solver and
    # the pins provided; only the interpreter had none to check against.
    assert sorted(fetcher.urls()) == sorted(
        [GCC["url"], PATCHELF["url"], INTERPRETER_URL]
        + [wheel.url for wheel in bundle.python.wheels]
        + [engine.url for engine in bundle.engines.values()]
    )
    by_url = {url: digest for url, _destination, digest in fetcher.calls}
    assert by_url[GCC["url"]] == GCC["sha256"]
    assert by_url[INTERPRETER_URL] is None
    assert by_url[bundle.engines["uv"].url] == _PINNED["uv"]["sha256"]["x86_64-unknown-linux-gnu"]
    assert uv.downloads == [(LINUX, "3.12")]
    assert uv.resolved == [(LINUX, "3.12", ["cmake", "ninja"])]


def test_pack_defaults_to_this_platform_and_the_configured_gcc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = current_platform()
    config = _config(tmp_path, platform)
    manager, conda, _uv, _boot = make_manager(config)
    fetcher = FakeFetch()
    monkeypatch.setattr(pack_module, "_fetch_json", fake_pypi)

    archive = pack(
        config,
        manager,
        output=tmp_path / "b.zip",
        with_python=False,
        fetcher=fetcher,
        bundle_name="gcc14",
    )

    assert archive == tmp_path / "b.zip" and zipfile.is_zipfile(archive)
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
        data = json.loads(zf.read(f"gcc14-{platform.conda_subdir}/{MANIFEST}"))
    bundle = Bundle.from_json(data)
    assert bundle.name == "gcc14" and bundle.platform == platform.conda_subdir
    assert not bundle.python.enabled
    ((_prefix, specs, solved_for),) = conda.solves
    assert solved_for is None  # this machine: micromamba needs no --platform
    assert specs == compiler_specs(platform, "14", config.defaults.sysroot)
    assert not any("/python/" in name for name in names)
    assert any("/engines/" in name for name in names)


def test_pack_uses_configured_defaults_here_and_platform_defaults_abroad(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = current_platform()
    # the user's config.toml says GCC 13.3.0 for *this* machine
    config = _config(tmp_path, platform)
    config.defaults = Defaults(
        gcc="13.3.0",
        sysroot="2.28" if platform.is_linux else None,
        python="3.12",
        runtime="shared",
        tools=(),
    )
    manager, _conda, _uv, _boot = make_manager(config)
    monkeypatch.setattr(pack_module, "_fetch_json", fake_pypi)
    fetcher = FakeFetch()
    fetcher.payloads[INTERPRETER_URL] = _interpreter_archive(platform)
    foreign = _other(platform)

    here = pack(
        config, manager, output=tmp_path / "here.tar.gz", fetcher=fetcher, with_engines=False
    )
    abroad = pack(
        config,
        manager,
        platform=foreign.conda_subdir,
        output=tmp_path / "abroad.tar.gz",
        fetcher=fetcher,
        with_engines=False,
    )

    _, here_bundle = _manifest_of(here)
    _, abroad_bundle = _manifest_of(abroad)
    assert here_bundle.gcc == "13.3.0" and here_bundle.runtime == "shared"
    assert here_bundle.sysroot == ("2.28" if platform.is_linux else None)
    assert here_bundle.python.tools == []
    assert abroad_bundle.gcc == "14"  # platform_defaults(WINDOWS/LINUX).gcc
    assert abroad_bundle.sysroot == ("2.17" if foreign.is_linux else None)
    assert abroad_bundle.runtime == "shared"  # runtime and python are platform-independent


def test_pack_installed_environment_reuses_cached_tarballs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, current_platform())
    env = make_environment(config, "gcc13")
    meta_dir = env.conda_prefix / "conda-meta"
    meta_dir.mkdir(parents=True)
    pkgs = Path(config.mamba_root) / "pkgs"
    pkgs.mkdir(parents=True)
    for record in (GCC, PATCHELF):
        tarball = pkgs / record["fn"]
        tarball.write_bytes(_payload(record["url"]))
        (meta_dir / f"{record['name']}.json").write_text(
            json.dumps({**record, "package_tarball_full_path": str(tarball)}), encoding="utf-8"
        )
    manager, conda, _uv, _boot = make_manager(config)
    fetcher = FakeFetch()

    archive = pack(
        config,
        manager,
        name="gcc13",
        with_python=False,
        with_engines=False,
        output=tmp_path / "gcc13.tar.gz",
        fetcher=fetcher,
    )

    assert fetcher.urls() == []  # both packages came from the verified cache
    assert conda.solves == []
    _top, bundle = _manifest_of(archive)
    assert bundle.name == "gcc13"
    assert bundle.gcc == env.requested_gcc == "14"
    assert bundle.sysroot == env.sysroot_version
    assert [package.sha256 for package in bundle.packages] == [GCC["sha256"], PATCHELF["sha256"]]


def test_pack_installed_environment_downloads_uncached_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, current_platform())
    env = make_environment(config, "gcc13")
    meta_dir = env.conda_prefix / "conda-meta"
    meta_dir.mkdir(parents=True)
    (meta_dir / "gcc.json").write_text(json.dumps(GCC), encoding="utf-8")
    manager, _conda, _uv, _boot = make_manager(config)
    fetcher = FakeFetch()
    fetcher.payloads[GCC["url"]] = b"fresh download"
    archive = pack(
        config,
        manager,
        name="gcc13",
        with_python=False,
        with_engines=False,
        output=tmp_path / "gcc13.tar.gz",
        fetcher=fetcher,
    )
    # the fake fetcher does not verify; the stale digest from the record is kept,
    # which is why fetch_verified (tested below) does the checking for real
    assert fetcher.urls() == [GCC["url"]]
    _top, bundle = _manifest_of(archive)
    assert bundle.packages[0].size == len(b"fresh download")


def test_pack_installed_environment_refuses_changes_and_other_platforms(tmp_path: Path) -> None:
    config = _config(tmp_path, current_platform())
    make_environment(config, "gcc13")
    manager, _conda, _uv, _boot = make_manager(config)
    with pytest.raises(UsageError) as excinfo:
        pack(
            config,
            manager,
            name="gcc13",
            gcc="15",
            output=tmp_path / "b.tar.gz",
            fetcher=FakeFetch(),
        )
    assert "--gcc cannot change an installed environment" in excinfo.value.message
    with pytest.raises(UsageError):
        pack(
            config,
            manager,
            name="gcc13",
            runtime="shared",
            output=tmp_path / "b.tar.gz",
            fetcher=FakeFetch(),
        )
    with pytest.raises(UsageError):
        pack(
            config,
            manager,
            name="gcc13",
            bundle_name="other",
            output=tmp_path / "b.tar.gz",
            fetcher=FakeFetch(),
        )
    with pytest.raises(UsageError) as excinfo:
        pack(
            config,
            manager,
            name="gcc13",
            platform=_other(config.platform).conda_subdir,
            output=tmp_path / "b.tar.gz",
            fetcher=FakeFetch(),
        )
    assert "only be packed for its own platform" in (excinfo.value.hint or "")
    with pytest.raises(EnvError):
        pack(config, manager, name="missing", output=tmp_path / "b.tar.gz", fetcher=FakeFetch())


def test_pack_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    config = _config(tmp_path, current_platform())
    manager, _conda, _uv, _boot = make_manager(config)
    output = tmp_path / "b.tar.gz"
    output.write_bytes(b"old")
    with pytest.raises(EnvError):
        pack(
            config,
            manager,
            output=output,
            with_python=False,
            with_engines=False,
            fetcher=FakeFetch(),
        )
    assert output.read_bytes() == b"old"


def test_pack_validates_options_like_create(tmp_path: Path) -> None:
    config = _config(tmp_path, current_platform())
    manager, _conda, _uv, _boot = make_manager(config)
    with pytest.raises(UsageError):
        pack(config, manager, gcc="fourteen", output=tmp_path / "b.tar.gz", fetcher=FakeFetch())
    with pytest.raises(UsageError):
        pack(config, manager, sysroot="2.x", output=tmp_path / "b.tar.gz", fetcher=FakeFetch())
    with pytest.raises(UsageError):
        pack(
            config,
            manager,
            platform="osx-arm64",
            sysroot="2.17",
            output=tmp_path / "b.tar.gz",
            fetcher=FakeFetch(),
        )
    with pytest.raises(UsageError):
        pack(config, manager, runtime="fast", output=tmp_path / "b.tar.gz", fetcher=FakeFetch())


def test_fetch_verified_checks_the_digest_and_removes_bad_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, current_platform())
    url = "https://example.invalid/pkg.conda"

    def fake_download(_url, destination, **_kwargs):
        destination.write_bytes(b"truncated")
        return destination

    monkeypatch.setattr(pack_module, "download", fake_download)
    destination = tmp_path / "pkg.conda"
    with pytest.raises(DownloadError) as excinfo:
        pack_module.fetch_verified(
            url, destination, hashlib.sha256(b"whole").hexdigest(), config=config
        )
    assert "checksum mismatch" in excinfo.value.message
    assert not destination.exists()
    # without a digest the download is accepted, and an existing matching file
    # is reused without downloading again
    assert pack_module.fetch_verified(url, destination, None, config=config) == destination
    calls: list[str] = []
    monkeypatch.setattr(pack_module, "download", lambda *a, **k: calls.append("downloaded"))
    digest = hashlib.sha256(b"truncated").hexdigest()
    assert pack_module.fetch_verified(url, destination, digest, config=config) == destination
    assert calls == []


class _JsonResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _JsonResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def test_fetch_json_honours_the_tls_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path, current_platform())
    contexts: list[ssl.SSLContext | None] = []

    def fake_urlopen(request, timeout=None, context=None):
        contexts.append(context)
        return _JsonResponse(b'{"name": "cmake"}')

    monkeypatch.setattr(pack_module, "urlopen", fake_urlopen)
    url = "https://pypi.example.invalid/pypi/cmake/3.30.0/json"

    assert pack_module._fetch_json(url, config=config) == {"name": "cmake"}
    assert contexts == [None]  # Python's own verifying context

    config.ssl_verify = False
    assert pack_module._fetch_json(url, config=config) == {"name": "cmake"}
    assert contexts[-1].verify_mode == ssl.CERT_NONE


def test_fetch_json_reports_an_untrusted_certificate_with_the_tls_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, current_platform())
    failure = urllib.error.URLError(
        ssl.SSLCertVerificationError(18, "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate")
    )

    def fake_urlopen(*args, **kwargs):
        raise failure

    monkeypatch.setattr(pack_module, "urlopen", fake_urlopen)
    url = "https://pypi.example.invalid/pypi/cmake/3.30.0/json"

    with pytest.raises(DownloadError, match="CERTIFICATE_VERIFY_FAILED") as excinfo:
        pack_module._fetch_json(url, config=config)
    # The same advice as every other download, next to the pack-specific one.
    assert "GE_CA_BUNDLE=<ca.pem>" in excinfo.value.hint
    assert "--no-python" in excinfo.value.hint

    # With verification already off the advice is not offered again.
    config.ssl_verify = False
    with pytest.raises(DownloadError) as excinfo:
        pack_module._fetch_json(url, config=config)
    assert "GE_SSL_VERIFY" not in excinfo.value.hint


def test_fetch_json_wraps_a_broken_http_exchange(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, current_platform())

    def fake_urlopen(*args, **kwargs):
        raise http.client.BadStatusLine("garbage")

    monkeypatch.setattr(pack_module, "urlopen", fake_urlopen)
    with pytest.raises(DownloadError, match="failed to fetch"):
        pack_module._fetch_json("https://pypi.example.invalid/x", config=config)


# ---------------------------------------------------------------------------
# ge import
# ---------------------------------------------------------------------------


def test_pack_then_import_installs_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    platform = current_platform()
    config, manager, conda, uv, boot, archive = _pack_current_platform(tmp_path, monkeypatch)

    env = import_bundle(config, manager, archive)

    assert env.name == default_env_name("14") == "gcc-14"
    assert env.meta["platform"] == platform.conda_subdir
    assert env.meta["gcc"]["requested"] == "14"
    assert env.meta["gcc"]["version"] == "14.2.0"
    assert env.meta["gcc"]["target"] == TARGET
    assert env.meta["runtime"] == "static"
    assert env.meta["conda"]["explicit"] == [
        f"{GCC['url']}#{GCC['sha256']}",
        f"{PATCHELF['url']}#{PATCHELF['sha256']}",
    ]
    assert env.meta["conda"]["packages"] == {"gcc_linux-64": "14.2.0", "patchelf": "14.2.0"}
    assert env.meta["python"]["enabled"] is True
    assert env.meta["python"]["version"] == "3.12.13"
    assert env.meta["python"]["tools"] == ["cmake", "ninja"]
    assert env.cc.is_file() and env.cxx.is_file()
    assert (env.root / "python").is_dir()
    assert Uv.python(env.venv_dir).is_file()
    assert (env.shim_dir / "cc").is_file()
    assert [entry.name for entry in manager.list()] == ["gcc-14"]
    assert manager.load("gcc-14") == env or manager.load("gcc-14").root == env.root

    # the engines came from the bundle (their archives live in the staging
    # directory, which is gone by now) and now sit in ~/.ge/bin
    assert [tool for tool, _archive, _digest in boot.installed] == ["micromamba", "uv"]
    plans = [Bootstrap(config).plan(tool) for tool in ENGINES]
    assert [archive_.name for _tool, archive_, _digest in boot.installed] == [
        p.archive.name for p in plans
    ]
    assert [digest for _tool, _archive_, digest in boot.installed] == [p.sha256 for p in plans]
    assert config.micromamba_path.is_file() and config.uv_path.is_file()
    # micromamba was pointed at the packaged archives and their digests, offline
    ((prefix, files),) = conda.installs
    assert prefix.name == "conda"
    assert [archive_.name for archive_, _digest in files] == [GCC["fn"], PATCHELF["fn"]]
    assert [digest for _archive_, digest in files] == [GCC["sha256"], PATCHELF["sha256"]]
    # the venv was built from the bundled interpreter without seeding, offline
    ((venv, interpreter, seed),) = uv.venvs
    assert venv == env.venv_dir
    assert interpreter.is_file() and interpreter.is_relative_to(env.root / "python")
    assert seed is False
    ((venv_, wheels, tools),) = uv.installed
    assert venv_ == env.venv_dir and wheels.name == "wheels" and tools == ["cmake", "ninja"]
    # the staging directory is gone
    assert not (config.cache_dir / f"import-{os.getpid()}").exists()


def test_import_from_a_directory_and_with_another_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, manager, _conda, uv, _boot, archive = _pack_current_platform(tmp_path, monkeypatch)
    extracted = tmp_path / "extracted"
    _extract_tar(archive, extracted)
    bundle_dir = next(child for child in extracted.iterdir() if child.is_dir())
    env = import_bundle(config, manager, bundle_dir, name="renamed", with_python=False, use=True)
    assert env.name == "renamed"
    assert env.meta["python"] == {"enabled": False}
    assert uv.venvs == []
    assert manager.current().name == "renamed"


def test_import_refuses_a_bundle_for_another_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = current_platform()
    config = _config(tmp_path, platform)
    manager, _conda, _uv, _boot = make_manager(config)
    fetcher = FakeFetch()
    monkeypatch.setattr(pack_module, "_fetch_json", fake_pypi)
    archive = pack(
        config,
        manager,
        platform=_other(platform).conda_subdir,
        output=tmp_path / "foreign.tar.gz",
        fetcher=fetcher,
        with_python=False,
    )
    # The refusal comes from the manifest alone: nothing is extracted.
    extracted: list[Path] = []
    monkeypatch.setattr(
        pack_module, "extract_bundle", lambda source, destination: extracted.append(source)
    )
    with pytest.raises(EnvError) as excinfo:
        import_bundle(config, manager, archive)
    assert (
        f"packed for {_other(platform).conda_subdir}, but this is {platform.conda_subdir}"
        in excinfo.value.message
    )
    assert extracted == []
    assert list(config.envs_dir.iterdir()) == []


def test_read_manifest_without_extracting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, _manager, _conda, _uv, _boot, archive = _pack_current_platform(tmp_path, monkeypatch)
    top = f"gcc-14-{config.platform.conda_subdir}"
    from_manifest = read_manifest(archive)
    assert from_manifest.to_json() == read_manifest(tmp_path / "bundle.tar.gz").to_json()
    zipped = tmp_path / "bundle.zip"
    with tarfile.open(archive) as tar, zipfile.ZipFile(zipped, "w") as zf:
        for member in tar.getmembers():
            if member.isfile():
                zf.writestr(member.name, tar.extractfile(member).read())
    assert read_manifest(zipped).to_json() == from_manifest.to_json()
    extracted = tmp_path / "extracted"
    _extract_tar(archive, extracted)
    assert read_manifest(extracted).to_json() == from_manifest.to_json()
    assert read_manifest(extracted / top).to_json() == from_manifest.to_json()
    # an archive without a manifest is refused
    bare = tmp_path / "bare.tar.gz"
    with tarfile.open(bare, "w:gz") as tar:
        info = tarfile.TarInfo("readme.txt")
        info.size = 0
        tar.addfile(info, io.BytesIO(b""))
    with pytest.raises(EnvError) as excinfo:
        read_manifest(bare)
    assert "no bundle.json" in excinfo.value.message
    notes = tmp_path / "notes.txt"
    notes.write_text("hello", encoding="utf-8")
    with pytest.raises(EnvError) as excinfo:
        read_manifest(notes)
    assert "not a readable bundle archive" in excinfo.value.message
    with pytest.raises(EnvError):
        read_manifest(tmp_path / "missing.tar.gz")


def test_import_detects_a_damaged_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, manager, conda, _uv, boot, archive = _pack_current_platform(tmp_path, monkeypatch)
    extracted = tmp_path / "extracted"
    _extract_tar(archive, extracted)
    (extracted / f"gcc-14-{config.platform.conda_subdir}" / "pkgs" / GCC["fn"]).write_bytes(
        b"damaged"
    )
    with pytest.raises(EnvError) as excinfo:
        import_bundle(config, manager, extracted)
    assert "corrupt" in excinfo.value.message
    assert conda.installs == [] and boot.installed == []
    assert list(config.envs_dir.iterdir()) == []


def test_import_refuses_a_file_that_is_not_a_bundle(tmp_path: Path) -> None:
    config = _config(tmp_path, current_platform())
    manager, _conda, _uv, _boot = make_manager(config)
    not_bundle = tmp_path / "notes.txt"
    not_bundle.write_text("hello", encoding="utf-8")
    with pytest.raises(EnvError):
        import_bundle(config, manager, not_bundle)
    with pytest.raises(EnvError):
        import_bundle(config, manager, tmp_path / "missing.tar.gz")


def test_import_existing_environment_needs_force_and_replaces_transactionally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, manager, _conda, _uv, _boot, archive = _pack_current_platform(tmp_path, monkeypatch)
    first = import_bundle(config, manager, archive, with_python=False)
    marker = first.root / "marker"
    marker.write_text("keep me until the new one is ready", encoding="utf-8")
    with pytest.raises(EnvError) as excinfo:
        import_bundle(config, manager, archive, with_python=False)
    assert "already exists" in excinfo.value.message
    assert marker.is_file()
    second = import_bundle(config, manager, archive, with_python=False, force=True)
    assert second.root == first.root
    assert not marker.exists()  # the old environment is gone once the new one is complete
    assert not any(entry.name.startswith(".") for entry in config.envs_dir.iterdir())


def test_import_without_engines_on_the_machine_and_in_the_bundle_fails_clearly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, manager, _conda, _uv, _boot, archive = _pack_current_platform(
        tmp_path, monkeypatch, with_engines=False, with_python=False
    )
    with pytest.raises(DownloadError) as excinfo:
        import_bundle(config, manager, archive)
    assert "micromamba is not available" in excinfo.value.message
    assert "ge bootstrap" in (excinfo.value.hint or "")
    assert list(config.envs_dir.iterdir()) == []


def test_import_skips_engines_already_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, manager, _conda, _uv, boot, archive = _pack_current_platform(tmp_path, monkeypatch)
    boot.missing = set()
    import_bundle(config, manager, archive)
    assert boot.installed == []
    assert (config.envs_dir / "gcc-14" / "env.json").is_file()


# ---------------------------------------------------------------------------
# CLI parsers
# ---------------------------------------------------------------------------


def test_pack_parser_options() -> None:
    args = build_parser().parse_args(
        ["pack", "--platform", "linux-64", "--gcc", "14.3.0", "--no-engines", "-o", "x.zip"]
    )
    assert args.env is None
    assert args.platform == "linux-64"
    assert args.gcc == "14.3.0"
    assert args.output == Path("x.zip")
    assert args.no_engines and not args.no_python and not args.force
    assert args.tools is None and args.name is None and args.runtime is None
    args = build_parser().parse_args(["pack", "gcc13", "--no-python", "--tools", "cmake, ninja"])
    assert args.env == "gcc13"
    assert args.no_python
    assert args.platform is None


def test_import_parser_and_unpack_alias() -> None:
    for command in ("import", "unpack"):
        args = build_parser().parse_args(
            [command, "b.tar.gz", "--name", "x", "--no-python", "--use", "--force"]
        )
        assert args.archive == Path("b.tar.gz")
        assert args.name == "x" and args.no_python and args.use and args.force
