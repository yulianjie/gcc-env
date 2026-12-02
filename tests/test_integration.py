from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

# Integration tests download real toolchains; the module-level timeout below
# overrides the 120 s default from pyproject.toml for every test in this file.
pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


def ge_root() -> Path:
    configured = os.environ.get("GE_INTEGRATION_ROOT") or os.environ.get("GE_ROOT")
    return Path(configured or "~/.ge").expanduser()


def ge_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GE_ROOT"] = str(ge_root())
    env["NO_COLOR"] = "1"
    env["GE_DOWNLOAD_TIMEOUT"] = "120"
    # Integration tests may invoke per-environment shims, which call `ge`.
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    return env


def run_ge(*args: str, check: bool = True, timeout: int = 1200) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, "-m", "gcc_env", *args],
        env=ge_env(),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"ge {' '.join(args)} failed with {result.returncode}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


def remove_env(name: str) -> None:
    run_ge("remove", name, "--yes", check=False, timeout=120)


@pytest.fixture(scope="module")
def gcc13_env() -> str:
    if sys.platform != "linux":
        pytest.skip("full integration assertions currently target Linux")
    name = "ge-it-gcc13"
    remove_env(name)
    result = run_ge(
        "create",
        name,
        "--gcc",
        "13.3.0",
        "--sysroot",
        "2.17",
        "--python",
        "3.12",
        "--tools",
        "cmake,ninja",
        "--use",
        timeout=1800,
    )
    assert "created" in result.stderr or "created" in result.stdout
    yield name
    remove_env(name)


@pytest.fixture(scope="module")
def gcc14_env(gcc13_env: str) -> str:
    name = "ge-it-gcc14"
    remove_env(name)
    run_ge("create", name, "--gcc", "14.3.0", "--no-python", timeout=1800)
    yield name
    remove_env(name)


def test_info_and_list(gcc13_env: str) -> None:
    info = json.loads(run_ge("info", gcc13_env, "--json").stdout)
    assert info["gcc"]["version"] == "13.3.0"
    assert info["gcc"]["sysroot"].endswith("sysroot")
    assert info["python"]["enabled"] is True
    assert info["python"]["tools"] == ["cmake", "ninja"]

    listing = json.loads(run_ge("list", "--json").stdout)
    names = {item["name"] for item in listing["environments"]}
    assert gcc13_env in names
    assert listing["current"] == gcc13_env


def test_switch_versions(gcc13_env: str, gcc14_env: str) -> None:
    run_ge("use", gcc13_env)
    assert run_ge("current").stdout.strip() == gcc13_env

    run_ge("use", gcc14_env)
    assert run_ge("current").stdout.strip() == gcc14_env
    version = run_ge("c++", "--env", gcc14_env, "--", "-dumpversion").stdout.strip()
    assert version == "14.3.0"

    run_ge("use", gcc13_env)
    version = run_ge("c++", "--env", gcc13_env, "--", "-dumpversion").stdout.strip()
    assert version == "13.3.0"


def test_static_binary_is_portable(tmp_path: Path, gcc13_env: str) -> None:
    source = tmp_path / "main.cpp"
    source.write_text(
        """
#include <format>
#include <filesystem>
#include <iostream>
#include <string>
#include <vector>
int main() {
    std::vector<std::string> v{"gcc-env", "static"};
    std::cout << std::format("{} {}\\n", v.size(), std::filesystem::path("/tmp").string());
}
""",
        encoding="utf-8",
    )
    binary = tmp_path / "app"
    run_ge(
        "c++",
        "--env",
        gcc13_env,
        "--",
        "-std=c++20",
        "-O2",
        str(source),
        "-o",
        str(binary),
    )
    output = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
    assert output.returncode == 0
    assert "2 /tmp" in output.stdout

    dynamic = subprocess.run(
        ["readelf", "-d", str(binary)], capture_output=True, text=True, timeout=60
    )
    assert "libstdc++.so.6" not in dynamic.stdout
    version_info = subprocess.run(
        ["readelf", "--version-info", "-W", str(binary)],
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    assert "GLIBC_2.17" in version_info or "GLIBC_2.14" in version_info

    doctor = json.loads(run_ge("doctor", gcc13_env, "--binary", str(binary), "--json").stdout)
    assert doctor["ok"] is True
    assert doctor["binary_info"]["needed"]
    assert not any("libstdc++" in name for name in doctor["binary_info"]["needed"])


def test_cmake_toolchain(tmp_path: Path, gcc13_env: str) -> None:
    (tmp_path / "CMakeLists.txt").write_text(
        """
cmake_minimum_required(VERSION 3.20)
project(ge_test CXX)
add_executable(app main.cpp)
target_compile_features(app PRIVATE cxx_std_20)
""",
        encoding="utf-8",
    )
    (tmp_path / "main.cpp").write_text(
        "#include <format>\n#include <iostream>\n"
        'int main(){ std::cout << std::format("cmake {}\\n", 42); }\n',
        encoding="utf-8",
    )
    toolchain = Path(run_ge("toolchain", gcc13_env).stdout.strip())
    assert toolchain.is_file()
    build = tmp_path / "build"
    run_ge(
        "run",
        gcc13_env,
        "--",
        "cmake",
        "-S",
        str(tmp_path),
        "-B",
        str(build),
        f"-DCMAKE_TOOLCHAIN_FILE={toolchain}",
    )
    run_ge("run", gcc13_env, "--", "cmake", "--build", str(build))
    output = subprocess.run([str(build / "app")], capture_output=True, text=True, timeout=60)
    assert output.returncode == 0
    assert "cmake 42" in output.stdout


def test_bundle_shared_runtime(tmp_path: Path, gcc13_env: str) -> None:
    source = tmp_path / "hello.cpp"
    source.write_text(
        '#include <iostream>\nint main(){ std::cout << "bundled\\n"; }\n', encoding="utf-8"
    )
    binary = tmp_path / "hello"
    run_ge(
        "c++",
        "--env",
        gcc13_env,
        "--runtime",
        "shared",
        "--",
        str(source),
        "-o",
        str(binary),
    )
    destination = tmp_path / "dist"
    run_ge("bundle", str(binary), "--env", gcc13_env, "--dest", str(destination))
    assert (destination / "bin" / "hello").exists()
    assert (destination / "lib" / "libstdc++.so.6").exists()
    assert (destination / "lib" / "libgcc_s.so.1").exists()

    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    output = subprocess.run(
        [str(destination / "bin" / "hello")], capture_output=True, text=True, env=env, timeout=60
    )
    assert output.returncode == 0
    assert "bundled" in output.stdout
    rpath = subprocess.run(
        ["readelf", "-d", str(destination / "bin" / "hello")],
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    assert "$ORIGIN/../lib" in rpath
    assert str(ge_root()) not in rpath


def test_activate_script(gcc13_env: str) -> None:
    script = run_ge("activate", gcc13_env, "--shell", "bash", "--session").stdout
    assert "export CC=" in script
    assert "export CXX=" in script
    assert "GE_ENV=gcc13" in script or f"GE_ENV={gcc13_env}" in script
    assert f'PS1="({gcc13_env}) ' in script


def test_shell_hook_and_bare_compiler(tmp_path: Path, gcc13_env: str) -> None:
    source = tmp_path / "bare.cpp"
    source.write_text(
        "#include <format>\n#include <iostream>\n"
        'int main(){ std::cout << std::format("bare {}\\n", 42); }\n',
        encoding="utf-8",
    )
    binary = tmp_path / "bare"
    script = f"""
set -e
eval "$(ge shell-init --shell bash)"
ge activate {gcc13_env}
command -v c++ | grep -q '{ge_root()}/envs/{gcc13_env}/bin/c++'
c++ -std=c++20 '{source}' -o '{binary}'
'{binary}'
if readelf -d '{binary}' | grep -q libstdc++; then
  echo "bare c++ did not use the static runtime" >&2
  exit 1
fi
ge deactivate
test -z "${{GE_ENV-}}"
case "$PATH" in
  *"/envs/{gcc13_env}/"*) echo "environment still on PATH" >&2; exit 1 ;;
esac
echo BARE_OK
"""
    result = subprocess.run(
        ["bash", "-c", script],
        env=ge_env(),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert "bare 42" in result.stdout
    assert "BARE_OK" in result.stdout


def test_platform_smoke(tmp_path: Path) -> None:
    """Cross-platform create/compile/run/doctor smoke test for CI."""
    if sys.platform == "linux":
        pytest.skip("Linux platform coverage is provided by the full integration tests")
    if os.environ.get("GE_RUN_PLATFORM_SMOKE") != "1":
        pytest.skip("set GE_RUN_PLATFORM_SMOKE=1 to run the platform smoke test")
    name = f"ge-it-smoke-{sys.platform}"
    remove_env(name)
    try:
        run_ge("create", name, "--no-python", timeout=1800)
        source = tmp_path / "smoke.cpp"
        source.write_text(
            "#include <filesystem>\n#include <iostream>\n"
            'int main(){ std::cout << std::filesystem::path("ok").string() << "\\n"; }\n',
            encoding="utf-8",
        )
        binary = tmp_path / ("smoke.exe" if os.name == "nt" else "smoke")
        run_ge(
            "c++",
            "--env",
            name,
            "--",
            "-std=c++17",
            str(source),
            "-o",
            str(binary),
        )
        output = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
        assert output.returncode == 0
        assert "ok" in output.stdout
        doctor = json.loads(run_ge("doctor", name, "--binary", str(binary), "--json").stdout)
        assert doctor["ok"] is True, doctor
    finally:
        remove_env(name)


# ---------------------------------------------------------------------------
# Standalone installer (install.sh / install.ps1)
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]
_INSTALLER_VARS = (
    "GE_VERSION",
    "GE_STANDALONE_DIR",
    "GE_WHEEL",
    "GE_WHEEL_URL",
    "GE_WHEEL_SHA256",
    "GE_PYTHON_ARCHIVE",
    "GE_PYTHON_URL",
    "GE_PYTHON_SHA256",
    "GE_ALLOW_INSECURE_BOOTSTRAP_URL",
    "GE_SSL_VERIFY",
    "GE_CA_BUNDLE",
    "GE_FORCE",
)


def _build_wheel(destination: Path) -> Path:
    """A minimal, valid wheel of the real package: no build tool is needed to
    exercise the installer, which only cares about pip installing a pure wheel
    with a ``ge`` console script."""
    import zipfile

    from gcc_env import __version__

    package = ROOT / "src" / "gcc_env"
    files = sorted(p for p in package.rglob("*.py"))
    dist_info = f"gcc_env-{__version__}.dist-info"
    wheel = destination / f"gcc_env-{__version__}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, f"gcc_env/{path.relative_to(package).as_posix()}")
        metadata = [
            (
                "METADATA",
                f"Metadata-Version: 2.1\nName: gcc-env\nVersion: {__version__}\n"
                "Summary: gcc-env test wheel\nRequires-Python: >=3.11\n",
            ),
            (
                "WHEEL",
                "Wheel-Version: 1.0\nGenerator: gcc-env-tests\nRoot-Is-Purelib: true\n"
                "Tag: py3-none-any\n",
            ),
            ("entry_points.txt", "[console_scripts]\nge = gcc_env.cli:main\n"),
        ]
        record = [f"gcc_env/{path.relative_to(package).as_posix()}," for path in files]
        record += [f"{dist_info}/{name}," for name, _ in metadata] + [f"{dist_info}/RECORD,"]
        for name, text in metadata:
            archive.writestr(f"{dist_info}/{name}", text)
        archive.writestr(f"{dist_info}/RECORD", "\n".join(record) + "\n")
    return wheel


def _installer_environment(root: Path, install_dir: Path, wheel: Path) -> dict[str, str]:
    env = os.environ.copy()
    for name in _INSTALLER_VARS:
        env.pop(name, None)
    env.update(
        GE_ROOT=str(root),
        GE_INSTALL_DIR=str(install_dir),
        GE_WHEEL=str(wheel),
        NO_COLOR="1",
    )
    return env


def _run_installer(env: dict[str, str], timeout: int = 1500) -> subprocess.CompletedProcess[str]:
    if sys.platform == "win32":
        command = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ROOT / "install.ps1"),
        ]
    else:
        command = ["sh", str(ROOT / "install.sh")]
    return subprocess.run(
        command,
        env=env,
        capture_output=True,
        text=True,
        errors="replace",
        cwd=str(ROOT),
        timeout=timeout,
    )


def test_standalone_installer_end_to_end(tmp_path: Path) -> None:
    """The installer builds a working `ge` from a pinned CPython plus a wheel,
    on a root that no system Python knows about, and is idempotent."""
    from gcc_env import __version__

    root, install_dir = tmp_path / "ge", tmp_path / "bin"
    env = _installer_environment(root, install_dir, _build_wheel(tmp_path))
    try:
        first = _run_installer(env)
        assert first.returncode == 0, f"stdout:\n{first.stdout}\nstderr:\n{first.stderr}"
        assert "CPython 3.12" in first.stdout + first.stderr

        launcher = install_dir / ("ge.exe" if sys.platform == "win32" else "ge")
        assert launcher.is_file()
        version = subprocess.run(
            [str(launcher), "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(tmp_path),
        )
        assert version.returncode == 0, version.stderr
        assert version.stdout.strip() == f"gcc-env {__version__}"

        # Everything the installer created lives under GE_ROOT; the receipt
        # records what was installed.
        receipt = json.loads((root / "standalone" / "install.json").read_text(encoding="utf-8"))
        assert receipt["version"] == __version__
        assert receipt["python"].startswith("cpython-3.12")
        assert receipt["install_dir"] == str(install_dir)
        assert (root / "standalone" / receipt["python"]).is_dir()
        assert list((root / "cache" / "downloads").glob("cpython-3.12*-install_only.tar.gz"))

        # The launcher runs ge's own CLI, not just --version.
        config = subprocess.run(
            [str(launcher), "config", "--json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(tmp_path),
        )
        assert config.returncode == 0, config.stderr
        assert json.loads(config.stdout)["root"] == str(root)

        # Running the installer again reuses the runtime and still succeeds.
        again = _run_installer(env)
        assert again.returncode == 0, f"stdout:\n{again.stdout}\nstderr:\n{again.stderr}"
        assert "using the existing CPython runtime" in again.stdout + again.stderr
        assert "downloading" not in again.stdout + again.stderr

        # The installed ge updates itself: with GE_WHEEL naming the same wheel,
        # --force reinstalls it through the standalone path and rewrites the receipt.
        updated = _run_ge(launcher, env, "update", "--force")
        assert "reinstalled" in updated or "updated" in updated, updated
        receipt = json.loads((root / "standalone" / "install.json").read_text(encoding="utf-8"))
        assert receipt["version"] == __version__
        assert json.loads(_run_ge(launcher, env, "version", "--json"))["version"] == __version__

        # ...and removes itself together with GE_ROOT. The shell hook is
        # pointed at a scratch profile so the test never edits the real ones;
        # Windows deletes the running launcher and interpreter about two
        # seconds after ge exits.
        scratch_profile = tmp_path / "profile.ps1"
        scratch_profile.write_text(
            "# >>> gcc-env shell integration >>>\n# <<< gcc-env shell integration <<<\n",
            encoding="utf-8",
        )
        removed = _run_ge(
            launcher, env, "uninstall", "--yes", "--purge", "--profile", str(scratch_profile)
        )
        assert "uninstalled gcc-env" in removed, removed
        assert "gcc-env shell integration" not in scratch_profile.read_text(encoding="utf-8")
        deadline = time.monotonic() + 30
        while launcher.exists() or root.exists():
            if time.monotonic() > deadline or sys.platform != "win32":
                left = f"launcher={launcher.exists()} root={root.exists()}"
                raise AssertionError(f"ge uninstall left files behind ({left})\n{removed}")
            time.sleep(1)
    finally:
        from gcc_env.util import rmtree

        rmtree(root)
        rmtree(install_dir)


def _run_ge(launcher: Path, env: dict[str, str], *args: str) -> str:
    """Run the installed launcher; return its stdout and stderr together."""
    result = subprocess.run(
        [str(launcher), *args],
        env=env,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=600,
        cwd=str(launcher.parent),
    )
    assert result.returncode == 0, f"ge {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}"
    return result.stdout + result.stderr
