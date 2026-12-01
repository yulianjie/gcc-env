"""Binary ABI inspection and the `ge doctor` compatibility checks."""

from __future__ import annotations

import glob
import os
import re
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .activation import toolchain_env
from .compiler import build_command
from .envs import Environment
from .errors import CommandError, EnvError
from .util import compare_versions, max_version, run_capture, which

_VERSION_NAME_RE = re.compile(r"\b((?:GLIBC|GLIBCXX|CXXABI)_[0-9]+(?:\.[0-9]+)+)\b")
_ELF_MAGIC = b"\x7fELF"

# A version name must never be the truncated prefix of a longer dotted number
# (``GLIBCXX_3.4.320`` is not ``GLIBCXX_3.4.32``). A trailing dot that is not
# followed by a digit, as in prose, is still accepted.
_NO_TRUNCATION = rb"(?![0-9]|\.[0-9])"
# Known shapes: GLIBC_2.17, GLIBC_2.2.5, GLIBCXX_3.4.32, CXXABI_1.3.15 (two or
# three numeric components); anything longer is not a version name at all.
_VERSION_SHAPE = rb"[0-9]+(?:\.[0-9]+){1,2}"

# Version-like strings anywhere in a file: the heuristic fallback used when
# readelf is unavailable or the file has no ".gnu.version_r" section.
_RAW_VERSION_RE = re.compile(
    rb"(?<![A-Za-z0-9_])((?:GLIBCXX|CXXABI|GLIBC)_" + _VERSION_SHAPE + b")" + _NO_TRUNCATION
)
# The version families a libstdc++ exports: GLIBCXX_3.4.x and CXXABI_1.3.x.
_LIBSTDCXX_VERSION_RE = re.compile(rb"(GLIBCXX_3\.4\.[0-9]+|CXXABI_1\.3\.[0-9]+)" + _NO_TRUNCATION)

# `readelf --version-info` headings name their section in quotes, e.g.
# "Version needs section '.gnu.version_r' contains 2 entries:". Keying on the
# section name keeps parsing independent of the heading wording, which readelf
# translates and renamed ("Version references" -> "Version needs") over time.
_VERSION_SECTION_RE = re.compile(r"'(\.gnu\.version(?:_[rd])?)'")

_SCAN_CHUNK = 4 * 1024 * 1024
_SCAN_OVERLAP = 64  # longer than any version name plus the lookahead
_SCAN_LOOKAHEAD = 2  # bytes _NO_TRUNCATION may inspect past the end of a match

_HEURISTIC_MESSAGE = (
    "version requirements extracted heuristically from the raw file (readelf "
    "unavailable or no version-needs section); the real requirement may be lower"
)


@dataclass
class BinaryInfo:
    path: Path
    format: str
    dynamic: bool
    needed: list[str] = field(default_factory=list)
    needed_paths: list[str] = field(default_factory=list)
    rpath: list[str] = field(default_factory=list)
    runpath: list[str] = field(default_factory=list)
    glibc: list[str] = field(default_factory=list)
    glibcxx: list[str] = field(default_factory=list)
    cxxabi: list[str] = field(default_factory=list)
    # Where the version lists come from: "readelf" (parsed from the
    # .gnu.version_r needs section: exact requirements), "raw-scan" (version-like
    # strings found anywhere in the file: a heuristic) or "none".
    version_source: str = "none"

    @property
    def max_glibc(self) -> str | None:
        return max_version(self.glibc, "GLIBC_")

    @property
    def max_glibcxx(self) -> str | None:
        return max_version(self.glibcxx, "GLIBCXX_")

    @property
    def max_cxxabi(self) -> str | None:
        return max_version(self.cxxabi, "CXXABI_")

    @property
    def needs_libstdcxx(self) -> bool:
        return any(name.startswith("libstdc++") for name in self.needed)

    @property
    def versions_are_heuristic(self) -> bool:
        return self.version_source == "raw-scan"

    def as_dict(self) -> dict:
        return {
            "path": str(self.path),
            "format": self.format,
            "dynamic": self.dynamic,
            "needed": self.needed,
            "needed_paths": self.needed_paths,
            "rpath": self.rpath,
            "runpath": self.runpath,
            "glibc": sorted(self.glibc),
            "glibcxx": sorted(self.glibcxx),
            "cxxabi": sorted(self.cxxabi),
            "max_glibc": self.max_glibc,
            "max_glibcxx": self.max_glibcxx,
            "max_cxxabi": self.max_cxxabi,
            "version_source": self.version_source,
        }


def _tool(env: Environment, name: str) -> str | None:
    candidate = env.gcc_tools.get(name)
    if candidate and candidate.exists():
        return str(candidate)
    suffix = env.config.platform.exe
    found = which(f"{name}{suffix}")
    return str(found) if found else None


def _parse_dynamic(text: str) -> tuple[list[str], list[str], list[str], bool]:
    needed: list[str] = []
    rpath: list[str] = []
    runpath: list[str] = []
    dynamic = False
    for line in text.splitlines():
        if "(NEEDED)" in line:
            match = re.search(r"\[([^\]]+)\]", line)
            if match:
                needed.append(match.group(1))
                dynamic = True
        if "(RPATH)" in line or "(RUNPATH)" in line:
            match = re.search(r"\[([^\]]+)\]", line)
            if match:
                values = [
                    item.strip() for item in re.split(r"[:;]", match.group(1)) if item.strip()
                ]
                if "(RPATH)" in line:
                    rpath.extend(values)
                else:
                    runpath.extend(values)
                dynamic = True
    return needed, rpath, runpath, dynamic


def _split_versions(names: Iterable[str]) -> tuple[list[str], list[str], list[str]]:
    unique = sorted(set(names))
    glibc = [name for name in unique if name.startswith("GLIBC_")]
    glibcxx = [name for name in unique if name.startswith("GLIBCXX_")]
    cxxabi = [name for name in unique if name.startswith("CXXABI_")]
    return glibc, glibcxx, cxxabi


def _parse_version_needs(text: str) -> tuple[list[str], list[str], list[str]] | None:
    """Extract version *requirements* from `readelf --version-info` output.

    Only the ``.gnu.version_r`` block ("Version needs section") is honoured. The
    ``.gnu.version_d`` block lists the versions a shared library *exports* and the
    ``.gnu.version`` symbol table repeats both, so neither may be mistaken for a
    requirement. Returns ``None`` when the output contains no needs section at
    all, which tells the caller to fall back to a heuristic scan.
    """
    names: set[str] = set()
    in_needs = False
    found = False
    for line in text.splitlines():
        heading = _VERSION_SECTION_RE.search(line)
        if heading:
            in_needs = heading.group(1) == ".gnu.version_r"
            found = found or in_needs
            continue
        if not line.strip():
            in_needs = False
            continue
        if in_needs:
            names.update(_VERSION_NAME_RE.findall(line))
    return None if not found else _split_versions(names)


def _scan_version_names(path: Path, pattern: re.Pattern[bytes]) -> set[str]:
    """Collect every version name in *path* that matches *pattern*.

    The file is streamed in chunks so that a 100 MB binary with debug information
    is never loaded into memory. A match that ends right at a chunk boundary may
    still continue in the next chunk ("GLIBC_2.2" + ".5"), so such matches are
    deferred and re-examined together with the next chunk; the overlap kept
    between chunks is longer than any name, so nothing is ever cut in half.
    """
    names: set[str] = set()

    def collect(buffer: bytes, *, final: bool) -> None:
        limit = len(buffer) if final else len(buffer) - _SCAN_LOOKAHEAD
        for match in pattern.finditer(buffer):
            if match.end() <= limit:
                names.add(match.group(1).decode("ascii", "ignore"))

    try:
        with path.open("rb") as handle:
            tail = b""
            while chunk := handle.read(_SCAN_CHUNK):
                buffer = tail + chunk
                collect(buffer, final=False)
                tail = buffer[-_SCAN_OVERLAP:]
            collect(tail, final=True)
    except OSError:
        pass
    return names


def _raw_scan_versions(path: Path) -> tuple[list[str], list[str], list[str]]:
    return _split_versions(_scan_version_names(path, _RAW_VERSION_RE))


def _read_elf(path: Path, env: Environment) -> BinaryInfo:
    readelf = _tool(env, "readelf")
    needed: list[str] = []
    rpath: list[str] = []
    runpath: list[str] = []
    dynamic = False
    if readelf:
        try:
            dynamic_text = run_capture([readelf, "-dW", str(path)], timeout=60, check=False)
            output = dynamic_text.stdout or ""
            needed, rpath, runpath, dynamic = _parse_dynamic(output)
        except CommandError:
            pass
    if not needed:
        # objdump -p is a useful fallback when a conda env lacks readelf.
        objdump = _tool(env, "objdump")
        if objdump:
            try:
                result = run_capture([objdump, "-p", str(path)], timeout=60)
                for line in result.stdout.splitlines():
                    match = re.search(r"DLL Name:\s*(\S+)", line)
                    if match:
                        needed.append(match.group(1))
                        dynamic = True
                for line in result.stdout.splitlines():
                    if "RPATH" in line or "RUNPATH" in line:
                        match = re.search(r"\[([^\]]+)\]", line)
                        if match:
                            paths = [
                                item.strip()
                                for item in re.split(r"[:;]", match.group(1))
                                if item.strip()
                            ]
                            (rpath if "RPATH" in line else runpath).extend(paths)
            except CommandError:
                pass

    parsed: tuple[list[str], list[str], list[str]] | None = None
    if readelf:
        try:
            version_text = run_capture(
                [readelf, "--version-info", "-W", str(path)], timeout=120, check=False
            ).stdout
            parsed = _parse_version_needs(version_text or "")
        except CommandError:
            parsed = None
    glibc: list[str] = []
    glibcxx: list[str] = []
    cxxabi: list[str] = []
    version_source = "none"
    if parsed is not None:
        # Exact: ".gnu.version_r" lists the versions the binary requires.
        glibc, glibcxx, cxxabi = parsed
        version_source = "readelf"
    else:
        # Heuristic last resort: version names live in ".gnu.version_r" as
        # NUL-terminated strings, but so do exported definitions, .comment
        # entries and debug information, so this is only a hint.
        glibc, glibcxx, cxxabi = _raw_scan_versions(path)
        if glibc or glibcxx or cxxabi:
            version_source = "raw-scan"

    return BinaryInfo(
        path=path,
        format="elf",
        dynamic=dynamic,
        needed=sorted(set(needed)),
        rpath=sorted(set(rpath)),
        runpath=sorted(set(runpath)),
        glibc=glibc,
        glibcxx=glibcxx,
        cxxabi=cxxabi,
        version_source=version_source,
    )


def _read_pe(path: Path, env: Environment) -> BinaryInfo:
    needed: list[str] = []
    objdump = _tool(env, "objdump")
    if objdump:
        try:
            result = run_capture([objdump, "-p", str(path)], timeout=60)
        except CommandError:
            result = None
        if result:
            for line in result.stdout.splitlines():
                match = re.search(r"DLL Name:\s*(\S+)", line)
                if match:
                    needed.append(match.group(1))
    return BinaryInfo(
        path=path,
        format="pe",
        dynamic=bool(needed),
        needed=sorted(set(needed)),
    )


def _read_macho(path: Path) -> BinaryInfo:
    needed: list[str] = []
    needed_paths: list[str] = []
    rpath: list[str] = []
    otool = which("otool")
    if otool:
        try:
            result = run_capture([str(otool), "-L", str(path)], timeout=60)
            for line in result.stdout.splitlines()[1:]:
                match = re.match(r"\s+(\S+)", line)
                if match:
                    full = match.group(1)
                    needed.append(Path(full).name)
                    needed_paths.append(full)
        except CommandError:
            pass
        try:
            result = run_capture([str(otool), "-l", str(path)], timeout=60)
            lines = result.stdout.splitlines()
            for index, line in enumerate(lines):
                if "cmd LC_RPATH" in line:
                    for following in lines[index + 1 : index + 5]:
                        match = re.search(r"path\s+(\S+)", following)
                        if match:
                            rpath.append(match.group(1))
                            break
        except CommandError:
            pass
    return BinaryInfo(
        path=path,
        format="macho",
        dynamic=bool(needed),
        needed=sorted(set(needed)),
        needed_paths=needed_paths,
        rpath=sorted(set(rpath)),
    )


def inspect_binary(path: Path, env: Environment) -> BinaryInfo:
    try:
        # Only the magic number is needed here; never load the whole file.
        with path.open("rb") as handle:
            header = handle.read(8)
    except OSError as exc:
        raise EnvError(
            f"cannot read binary {path}: {exc}",
            hint="Check that the path points to an existing, readable file.",
        ) from exc
    if header.startswith(_ELF_MAGIC):
        return _read_elf(path, env)
    if header.startswith(b"MZ"):
        return _read_pe(path, env)
    if header[:4] in {
        b"\xfe\xed\xfa\xce",
        b"\xfe\xed\xfa\xcf",
        b"\xce\xfa\xed\xfe",
        b"\xcf\xfa\xed\xfe",
    }:
        return _read_macho(path)
    return BinaryInfo(path=path, format="unknown", dynamic=False)


def library_versions(path: Path) -> tuple[set[str], set[str]]:
    """Return (GLIBCXX, CXXABI) version strings exported by a libstdc++."""
    names = _scan_version_names(path, _LIBSTDCXX_VERSION_RE)
    glibcxx = {name for name in names if name.startswith("GLIBCXX_")}
    cxxabi = {name for name in names if name.startswith("CXXABI_")}
    return glibcxx, cxxabi


def system_libstdcxx() -> dict | None:
    if os.name == "nt":
        return None
    patterns = [
        "/usr/lib/*/libstdc++.so.6",
        "/usr/lib64/libstdc++.so.6",
        "/usr/lib/libstdc++.so.6",
        "/lib/*/libstdc++.so.6",
        "/lib64/libstdc++.so.6",
        "/usr/local/lib*/libstdc++.so.6",
    ]
    candidates: list[Path] = []
    for pattern in patterns:
        candidates.extend(Path(p) for p in glob.glob(pattern))
    ldconfig = which("ldconfig")
    if ldconfig:
        try:
            result = run_capture([str(ldconfig), "-p"], timeout=30, check=False)
            for line in result.stdout.splitlines():
                if "libstdc++.so.6" in line and "=>" in line:
                    value = line.split("=>", 1)[1].strip()
                    if value:
                        candidates.append(Path(value))
        except CommandError:
            pass
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate.exists():
            continue
        resolved = str(candidate.resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        glibcxx, cxxabi = library_versions(candidate)
        if glibcxx:
            return {
                "path": resolved,
                "max_glibcxx": max_version(glibcxx, "GLIBCXX_"),
                "max_cxxabi": max_version(cxxabi, "CXXABI_"),
            }
    return None


_PROBE = r"""
#include <filesystem>
#include <iostream>
#include <string>
#include <vector>
#if __GNUC__ >= 13
#include <format>
#endif

int main() {
    std::vector<std::string> values{"gcc-env", "probe"};
    std::cout << values.size() << " "
              << std::filesystem::path("/tmp/probe").filename().string();
#if __GNUC__ >= 13
    std::cout << " " << std::format("{}", 42);
#endif
    std::cout << "\n";
    return 0;
}
"""

_AddCheck = Callable[[str, str, "str | None"], None]


def doctor(
    env: Environment,
    *,
    binary: Path | None = None,
    target_glibc: str | None = None,
    runtime: str | None = None,
) -> dict:
    """Compile (or inspect) a probe binary and report portability checks.

    The returned dict is what ``ge doctor --json`` prints: ``checks`` holds the
    ``{"status", "message", "hint"?}`` entries, ``binary_info`` summarises the
    :class:`BinaryInfo`, and ``ok`` is False only when a check errored.
    """
    checks: list[dict] = []

    def add(status: str, message: str, hint_text: str | None = None) -> None:
        entry = {"status": status, "message": message}
        if hint_text:
            entry["hint"] = hint_text
        checks.append(entry)

    # Probing the system libstdc++ reads ~2 MB and runs ldconfig; compute it at
    # most once even though both the libstdc++ check and the report need it.
    system: dict | None = None
    system_computed = False

    def system_runtime() -> dict | None:
        nonlocal system, system_computed
        if not system_computed:
            system = system_libstdcxx()
            system_computed = True
        return system

    add("ok", f"environment {env.name} ({env.config.platform.label})")
    if env.cc.exists():
        add("ok", f"compiler: {env.cc}")
    else:
        add("error", f"compiler is missing: {env.cc}")

    probe_output = ""
    binary_path = binary
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if binary_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="ge-doctor-")
        temp_path = Path(temp_dir.name)
        source = temp_path / "probe.cpp"
        source.write_text(_PROBE, encoding="utf-8")
        binary_path = temp_path / ("probe.exe" if env.config.platform.is_windows else "probe")
        command = build_command(
            env,
            language="c++",
            args=["-std=c++20", "-O2", str(source), "-o", str(binary_path)],
            runtime=runtime,
        )
        try:
            run_capture(command, env=toolchain_env(env), timeout=180)
            add("ok", "compiled a C++20 filesystem/format probe")
        except CommandError as exc:
            add("error", f"probe compilation failed: {exc}")
            if temp_dir:
                temp_dir.cleanup()
            return _finish(
                env, checks, binary_path=None, info=None, probe_output="", system=system_runtime()
            )

    try:
        info = inspect_binary(binary_path, env)
    except (CommandError, EnvError) as exc:
        add("error", f"cannot inspect binary: {exc}")
        info = None
    if info is not None:
        _check_binary(env, info, binary_path, target_glibc, add, system_runtime)
    _check_tooling(env, add)

    if binary_path and not binary:
        command = [str(binary_path)]
        try:
            result = run_capture(command, env=toolchain_env(env), timeout=60)
            probe_output = (result.stdout or "").strip()
            add("ok", f"probe runs successfully: {probe_output or '(no output)'}")
        except CommandError as exc:
            add("error", f"probe failed to run: {exc}")
        if temp_dir:
            temp_dir.cleanup()

    return _finish(
        env,
        checks,
        binary_path=binary_path,
        info=info,
        probe_output=probe_output,
        system=system_runtime(),
    )


def _check_binary(
    env: Environment,
    info: BinaryInfo,
    binary_path: Path,
    target_glibc: str | None,
    add: _AddCheck,
    system_runtime: Callable[[], dict | None],
) -> None:
    """Record every check that depends on the inspected binary."""
    add("ok", f"binary format: {info.format}; dynamic: {'yes' if info.dynamic else 'no'}")

    # Version numbers found by scanning raw bytes are not exact requirements,
    # so they are reported as warnings rather than as a clean bill of health.
    heuristic = info.versions_are_heuristic
    version_status = "warn" if heuristic else "ok"
    if heuristic:
        add("warn", _HEURISTIC_MESSAGE)
    if info.max_glibc:
        add(version_status, f"maximum GLIBC symbol: {info.max_glibc}")
    if info.max_glibcxx:
        add(version_status, f"maximum GLIBCXX symbol: {info.max_glibcxx}")
    if info.max_cxxabi:
        add(version_status, f"maximum CXXABI symbol: {info.max_cxxabi}")

    target = target_glibc or env.sysroot_version
    if target:
        if info.max_glibc and compare_versions(info.max_glibc, target) > 0:
            if heuristic:
                # A raw-byte scan only establishes an upper bound, so a
                # mismatch must not fail ``ge doctor`` (a false positive would
                # break CI); point the user at readelf for an exact answer.
                add(
                    "warn",
                    f"binary may need {info.max_glibc}; target is {target}",
                    "Heuristic scan only; install binutils (readelf) for an exact answer.",
                )
            else:
                add(
                    "error",
                    f"binary needs {info.max_glibc} but target is {target}",
                    "Rebuild with a matching --sysroot (for example 2.17) and avoid "
                    "linking system libraries built for a newer glibc.",
                )
        else:
            add(version_status, f"GLIBC requirements fit the target ({target})")

    platform = env.config.platform
    if info.needs_libstdcxx:
        if platform.is_windows:
            bundled = [
                name
                for name in info.needed
                if name.lower().startswith(("libstdc++", "libgcc_s", "libwinpthread"))
                and (binary_path.parent / name).is_file()
            ]
            if bundled:
                add(
                    "ok",
                    "MinGW runtime DLLs are present next to the binary: "
                    + ", ".join(sorted(bundled)),
                )
            else:
                add(
                    "warn",
                    "binary depends on the MinGW libstdc++/libgcc runtime DLLs",
                    "Use '--runtime static' or 'ge bundle' to ship the DLLs beside the exe.",
                )
        elif platform.is_macos:
            add(
                "warn",
                "binary depends on libstdc++.6.dylib; conda-forge GCC on macOS uses "
                "libc++ (a system library) by default, so the binary was built against "
                "a non-default C++ runtime",
                "Use 'ge bundle' to copy the dylibs and rewrite the install names, or "
                "rebuild with '--runtime static'.",
            )
        else:
            system = system_runtime()
            if system is None:
                add(
                    "warn",
                    "binary depends on libstdc++.so.6 and no system libstdc++ was found",
                    "Use '--runtime static' or 'ge bundle' for portable binaries.",
                )
            elif info.max_glibcxx and system.get("max_glibcxx"):
                if compare_versions(info.max_glibcxx, system["max_glibcxx"]) > 0:
                    add(
                        "error",
                        f"binary requires {info.max_glibcxx}, but the system "
                        f"libstdc++ only provides {system['max_glibcxx']} "
                        f"({system['path']})",
                        "Rebuild with '--runtime static', bundle the runtime with "
                        "'ge bundle', or run it with the gcc-env activation active.",
                    )
                else:
                    add(
                        "ok",
                        f"system libstdc++ provides {system['max_glibcxx']} "
                        f"(binary needs {info.max_glibcxx})",
                    )
            if (
                info.max_cxxabi
                and system
                and system.get("max_cxxabi")
                and compare_versions(info.max_cxxabi, system["max_cxxabi"]) > 0
            ):
                add(
                    "error",
                    f"binary requires {info.max_cxxabi}, but the system "
                    f"libstdc++ only provides {system['max_cxxabi']}",
                    "Rebuild with '--runtime static' or use 'ge bundle'.",
                )
    else:
        if platform.is_windows:
            add(
                "ok",
                "no MinGW runtime DLL dependency (static runtime); the PE imports "
                "only the Windows UCRT",
            )
        elif platform.is_macos:
            # conda-forge's macOS GCC links against the system libc++, so libc++
            # is never a concern; only the GCC runtime dylibs show whether the
            # static policy (which injects -static-libgcc on macOS) was honoured.
            gcc_dylibs = sorted(
                name for name in info.needed if name.startswith(("libgcc_s", "libgomp"))
            )
            if gcc_dylibs:
                add(
                    "warn",
                    "no libstdc++.6.dylib dependency (C++ uses the system libc++), but "
                    "the GCC runtime is linked dynamically: " + ", ".join(gcc_dylibs),
                    "Use '--runtime static' to link libgcc statically, or 'ge bundle' to "
                    "ship the dylibs with a relative rpath.",
                )
            elif "libc++.1.dylib" in info.needed:
                add(
                    "ok",
                    "no libstdc++.6.dylib dependency (static GCC runtime); C++ code "
                    "uses the macOS system libc++.1.dylib",
                )
            else:
                add("ok", "no libstdc++.6.dylib or libgcc_s.1.dylib dependency (static runtime)")
        else:
            add(
                "ok",
                "no libstdc++.so.6 dependency (static runtime); portable across "
                "systems with a compatible glibc",
            )

    absolute_rpaths = [
        value for value in [*info.rpath, *info.runpath] if value.startswith(str(env.conda_prefix))
    ]
    if absolute_rpaths:
        if info.needs_libstdcxx:
            add(
                "warn",
                "binary contains a development RPATH: " + ", ".join(sorted(set(absolute_rpaths))),
                "Use 'ge bundle' to copy runtime libraries and rewrite the RPATH for shipping.",
            )
        else:
            add(
                "ok",
                "development RPATH present but harmless with a static runtime",
                "Run 'ge bundle' if you want to strip the build-machine path.",
            )


def _check_tooling(env: Environment, add: _AddCheck) -> None:
    """Basic Python venv / uv tooling checks."""
    if env.python_enabled:
        python = env.python_path
        if python and python.exists():
            add("ok", f"Python venv: {python} ({env.python_version})")
        else:
            add("warn", "Python venv is enabled but the interpreter is missing")
        for tool in env.tools:
            tool_path = None
            if env.venv_bin():
                tool_name = f"{tool}.exe" if env.config.platform.is_windows else tool
                tool_path = env.venv_bin() / tool_name
            if tool_path and tool_path.exists():
                add("ok", f"uv-installed tool: {tool}")
            else:
                add("warn", f"uv tool is not present: {tool}")


def _finish(
    env: Environment,
    checks: list[dict],
    *,
    binary_path: Path | None,
    info: BinaryInfo | None,
    probe_output: str,
    system: dict | None,
) -> dict:
    errors = sum(1 for check in checks if check["status"] == "error")
    warnings = sum(1 for check in checks if check["status"] == "warn")
    return {
        "ok": errors == 0,
        "env": env.summary(),
        "binary": str(binary_path) if binary_path else None,
        "probe_output": probe_output,
        "binary_info": info.as_dict() if info else None,
        "version_source": info.version_source if info else None,
        "system_libstdcxx": system,
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
    }
