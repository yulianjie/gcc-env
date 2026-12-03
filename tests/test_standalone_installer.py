"""The standalone installers (``install.sh`` and ``install.ps1``).

``ge`` is a Python package, so machines without Python cannot ``pip install``
it.  The two installer scripts solve that the way uv does: they download a
pinned CPython from python-build-standalone plus the gcc-env wheel, verify
both against SHA-256 digests and build ``~/.ge/standalone`` plus a launcher.
The scripts are deliberately self-contained (they are piped into ``sh`` or
``iex``), so the pins live inside them; these tests keep the two copies, the
platform table in ``platforms.py``, ``pyproject.toml`` and the documentation
in step.  The end-to-end run lives in ``test_integration.py`` and in CI.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = ROOT / "install.sh"
INSTALL_PS1 = ROOT / "install.ps1"
DOCS = ROOT / "docs"
PYPROJECT = ROOT / "pyproject.toml"

# Every page exists in English and in Chinese; ``suffix`` selects the language.
BOTH_LANGUAGES = pytest.mark.parametrize("suffix", ["", ".zh-CN"], ids=["en", "zh"])

_SH_PIN = re.compile(r'^\s*([a-z0-9_]+-[a-z0-9_+-]+)\) echo "([0-9a-f]{64})" ;;$', re.M)
_SH_VERSION = {
    "tag": re.compile(r'^PYTHON_TAG="(\d+)"$', re.M),
    "version": re.compile(r'^PYTHON_VERSION="(\d+\.\d+\.\d+)"$', re.M),
}
_PS1_TRIPLE = re.compile(r"^\$Triple = '([^']+)'$", re.M)
_PS1_HASH = re.compile(r"^\$PythonSha256 = '([0-9a-f]{64})'$", re.M)
_PS1_VERSION = {
    "tag": re.compile(r"^\$PythonTag = '(\d+)'$", re.M),
    "version": re.compile(r"^\$PythonVersion = '(\d+\.\d+\.\d+)'$", re.M),
}
# The five platforms platforms.py knows how to name (_SUBDIRS rows):
# "<subdir>": (system, machine, uv target, exe suffix).
_PLATFORM_ROW = re.compile(r'"[\w-]+": \("(\w+)", "\w+", "([^"]+)", "[^"]*"\)')
_GE_NAME = re.compile(r"\bGE_[A-Z0-9_]+\b")

# Every knob the installers read.  The scripts must agree with each other and
# the installation guide must mention each one, because `curl | sh` takes no
# arguments.
INSTALLER_VARIABLES = {
    "GE_VERSION",
    "GE_ROOT",
    "GE_INSTALL_DIR",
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
}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _pins(text: str, pattern: re.Pattern[str]) -> dict[str, str]:
    return dict(pattern.findall(text))


def _platform_targets() -> dict[str, str]:
    """uv target -> operating system, for every platform platforms.py names."""
    source = _read(ROOT / "src" / "gcc_env" / "platforms.py")
    rows = _PLATFORM_ROW.findall(source)
    assert len(rows) == 5, "platforms.py no longer names five platforms"
    return {uv_target: system for system, uv_target in rows}


def _sh_version(key: str) -> str:
    match = _SH_VERSION[key].search(_read(INSTALL_SH))
    assert match, f"install.sh has no {key} pin"
    return match.group(1)


def _ps1_version(key: str) -> str:
    match = _PS1_VERSION[key].search(_read(INSTALL_PS1))
    assert match, f"install.ps1 has no {key} pin"
    return match.group(1)


# ---------------------------------------------------------------------------
# Pins
# ---------------------------------------------------------------------------


def test_installers_pin_the_same_python_build() -> None:
    for key in ("tag", "version"):
        assert _sh_version(key) == _ps1_version(key), (
            f"install.sh and install.ps1 pin different {key}s"
        )


def test_pinned_python_satisfies_requires_python() -> None:
    requires = tomllib.loads(_read(PYPROJECT))["project"]["requires-python"]
    lower_bound = re.search(r"\d+(?:\.\d+)+", requires)
    assert lower_bound, f"cannot read a version bound from {requires!r}"
    bound = tuple(int(part) for part in lower_bound.group(0).split("."))
    major, minor, _ = _sh_version("version").split(".")
    assert (int(major), int(minor)) >= bound, (
        "the standalone CPython is older than requires-python; ge would refuse to install"
    )


def test_every_platform_has_exactly_one_pinned_archive() -> None:
    sh_text, ps1_text = _read(INSTALL_SH), _read(INSTALL_PS1)
    sh_pins = _pins(sh_text, _SH_PIN)
    triple = _PS1_TRIPLE.search(ps1_text)
    digest = _PS1_HASH.search(ps1_text)
    assert triple and digest, "install.ps1 has no Windows pin"
    ps1_pins = {triple.group(1): digest.group(1)}

    assert not (set(sh_pins) & set(ps1_pins)), "a triple is pinned in both installers"
    targets = _platform_targets()
    assert {**sh_pins, **ps1_pins}.keys() == targets.keys(), (
        "installer pins and platforms.py disagree on the supported targets"
    )
    assert set(ps1_pins) == {t for t, system in targets.items() if system == "windows"}
    assert set(sh_pins) == {t for t, system in targets.items() if system != "windows"}
    for name, value in {**sh_pins, **ps1_pins}.items():
        assert re.fullmatch(r"[0-9a-f]{64}", value), f"{name} pin is not a SHA-256 digest"


def test_archive_names_follow_python_build_standalone_conventions() -> None:
    version, tag = _sh_version("version"), _sh_version("tag")
    for text in (_read(INSTALL_SH), _read(INSTALL_PS1)):
        assert "https://github.com/astral-sh/python-build-standalone/releases/download" in text
        # The archive name is assembled from the pins, in either spelling of
        # the variables: cpython-<version>+<tag>-<triple>-install_only.tar.gz
        assembled = r"cpython-\$[A-Za-z_]+\+\$[A-Za-z_]+-.*-install_only\.tar\.gz"
        assert re.search(assembled, text), (
            "the installer no longer builds the install_only archive name from its pins"
        )
    # The pinned release tag is a date, as python-build-standalone names them.
    assert re.fullmatch(r"\d{8}", tag)
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)


# ---------------------------------------------------------------------------
# Script hygiene
# ---------------------------------------------------------------------------


def test_scripts_are_ascii_and_install_sh_has_unix_line_endings() -> None:
    # Windows PowerShell 5.1 reads BOM-less files in the ANSI code page, and
    # sh trips over carriage returns; both scripts must stay plain ASCII.
    for path in (INSTALL_SH, INSTALL_PS1):
        data = path.read_bytes()
        assert data.isascii(), f"{path.name} contains non-ASCII bytes"
        assert b"\r" not in data, f"{path.name} contains carriage returns"


def test_installers_expose_the_same_environment_variables() -> None:
    names = {path.name: set(_GE_NAME.findall(_read(path))) for path in (INSTALL_SH, INSTALL_PS1)}
    assert names["install.sh"] == names["install.ps1"] == INSTALLER_VARIABLES, (
        "the installers read different variables, or an undocumented one was added"
    )


@BOTH_LANGUAGES
def test_readme_links_the_standalone_installer(suffix: str) -> None:
    text = _read(ROOT / f"README{suffix}.md")
    for name in (
        "https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.sh",
        "https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.ps1",
    ):
        assert name in text, f"README{suffix}.md does not link {name}"


@BOTH_LANGUAGES
def test_installation_guide_documents_every_installer_variable(suffix: str) -> None:
    guide = DOCS / f"installation{suffix}.md"
    text = _read(guide)
    for variable in INSTALLER_VARIABLES:
        assert f"`{variable}`" in text, f"{guide.name} does not document {variable}"


@BOTH_LANGUAGES
def test_layout_lists_the_standalone_directory(suffix: str) -> None:
    # The ~/.ge layout tree lists the directory the installer creates.
    guide = DOCS / f"how-it-works{suffix}.md"
    assert re.search(r"^[├└]── standalone/", _read(guide), re.M), (
        f"{guide.name} omits standalone/ from the layout"
    )


def test_release_workflow_ships_the_installers() -> None:
    release = _read(ROOT / ".github" / "workflows" / "release.yml")
    ci = _read(ROOT / ".github" / "workflows" / "ci.yml")
    for name in ("install.sh", "install.ps1"):
        assert name in release, f"release.yml does not upload {name}"
    assert re.search(r"sha256sum .*install\.sh", release), (
        "installers are not covered by SHA256SUMS"
    )
    assert "standalone" in ci, "ci.yml has no standalone installer job"


def test_shell_syntax() -> None:
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("sh is not installed")
    result = subprocess.run([sh, "-n", str(INSTALL_SH)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_powershell_syntax() -> None:
    exe = shutil.which("pwsh") or shutil.which("powershell")
    if exe is None:
        pytest.skip("PowerShell is not installed")
    parse = "[System.Management.Automation.Language.Parser]::ParseFile"
    script = (
        "$tokens = $null; $errors = $null; "
        f"{parse}('{INSTALL_PS1}', [ref]$tokens, [ref]$errors) | Out-Null; "
        "if ($errors.Count) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
    )
    result = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_installers_refuse_to_silently_overwrite_foreign_launchers() -> None:
    for path in (INSTALL_SH, INSTALL_PS1):
        text = _read(path)
        assert "GE_FORCE" in text and "was not created by this installer" in text, path.name


def test_installers_relax_tls_only_on_request() -> None:
    sh, ps1 = _read(INSTALL_SH), _read(INSTALL_PS1)
    for text in (sh, ps1):
        # Anything but an explicit true/false is refused rather than guessed,
        # and the opt-out is announced instead of happening silently.
        assert "GE_SSL_VERIFY must be true or false" in text
        assert "TLS certificate verification is disabled" in text
        assert "GE_CA_BUNDLE is ignored because GE_SSL_VERIFY=false" in text
        assert "GE_CA_BUNDLE is not a file" in text
    # The opt-out reaches whichever download tool the POSIX installer uses.
    assert " -k" in sh and "--cacert" in sh
    assert "--no-check-certificate" in sh and "--ca-certificate" in sh
    # .NET calls the certificate validation callback on a worker thread where
    # no PowerShell script can run, so the policy is a compiled helper.  Windows
    # PowerShell 5.1 reads it through ServicePointManager; PowerShell 7 ignores
    # that callback, so the installer hands it to an HttpClient of its own.  The
    # chain is rebuilt with the bundle and its trust anchor is checked by thumb-
    # print, so an unrelated bundle admits nothing.
    assert "Add-Type" in ps1 and "RemoteCertificateValidationCallback" in ps1
    assert "ServerCertificateValidationCallback" in ps1 and "SocketsHttpHandler" in ps1
    assert "AllowUnknownCertificateAuthority" in ps1 and "Thumbprint" in ps1
    # The SHA-256 verification stays in place on that path.
    assert "only the identity of the server is then unproven" in ps1
    assert "only the server's identity goes unproven" in sh


def test_launchers_isolate_the_interpreter_from_the_environment() -> None:
    # A stray PYTHONHOME (left behind by `uv run`, an activated conda env, an
    # embedded-Python application ...) breaks any interpreter that honours
    # it, so `ge` must never run one that does.
    sh = _read(INSTALL_SH)
    assert "-I -m gcc_env" in sh, "the POSIX launcher must start python in isolated mode"
    assert sh.count('"$PYTHON" -m ') == 0, "direct runtime calls in install.sh must pass -I"
    ps1 = _read(INSTALL_PS1)
    # pip's ge.exe cannot pass flags, so the runtime itself is isolated through
    # python._pth (CPython's embeddable-distribution mechanism).
    assert "python._pth" in ps1 and "import site" in ps1
    assert "-I -m pip install" in ps1
