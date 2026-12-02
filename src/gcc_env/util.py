"""Small standard-library-only helpers used across gcc-env."""

from __future__ import annotations

import hashlib
import http.client
import json
import ntpath
import os
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import TextIO
from urllib.parse import urlsplit

from .errors import CommandError, DownloadError, EnvError

# ---------------------------------------------------------------------------
# Terminal output
# ---------------------------------------------------------------------------

_COLOR = True
_USE_UNICODE = True

_CODES = {
    "bold": "1",
    "dim": "2",
    "red": "31",
    "green": "32",
    "yellow": "33",
    "blue": "34",
    "magenta": "35",
    "cyan": "36",
}


def configure_streams(*, color: bool | None = None) -> None:
    """Configure stdout encoding and color support for this process."""
    global _COLOR, _USE_UNICODE
    if color is None:
        color = (
            sys.stderr.isatty()
            and os.environ.get("NO_COLOR") is None
            and os.environ.get("GE_NO_COLOR") is None
            and os.environ.get("TERM") != "dumb"
        )
    _COLOR = bool(color)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    encoding = (getattr(sys.stdout, "encoding", "") or "").lower()
    _USE_UNICODE = "utf" in encoding or sys.platform != "win32"


def colored(text: str, *styles: str) -> str:
    if not _COLOR or not styles:
        return text
    codes = ";".join(_CODES[s] for s in styles if s in _CODES)
    if not codes:
        return text
    return f"\x1b[{codes}m{text}\x1b[0m"


def _isatty(stream: object) -> bool:
    """Return True if *stream* is an interactive terminal (False if unknown)."""
    isatty = getattr(stream, "isatty", None)
    if isatty is None:
        return False
    try:
        return bool(isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _emit(text: str, *, stream: TextIO | None = None) -> None:
    # The stream is resolved at call time so capsys/redirections are honoured.
    print(text, file=sys.stderr if stream is None else stream, flush=True)


def info(message: str) -> None:
    _emit(f"{colored('i', 'blue', 'bold')} {message}")


def success(message: str) -> None:
    _emit(f"{colored('ok', 'green', 'bold')} {message}")


def warn(message: str) -> None:
    _emit(f"{colored('!', 'yellow', 'bold')} {message}")


def error(message: str) -> None:
    _emit(f"{colored('x', 'red', 'bold')} {message}")


def step(message: str) -> None:
    _emit(f"{colored('->', 'cyan', 'bold')} {message}")


def hint(message: str) -> None:
    _emit(f"   {colored(message, 'dim')}")


def header(message: str) -> None:
    _emit("")
    _emit(colored(message, "bold"))
    _emit(colored("-" * max(8, len(message)), "dim"))


def print_table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> None:
    """Print a simple aligned table to stdout.

    The bold header is only coloured when *stdout* is a terminal.  The global
    colour setting follows stderr, but this table is data that users pipe into
    ``grep``/``awk``, so it must stay free of escape codes.
    """
    text_rows = [[str(cell) for cell in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in text_rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    color = _COLOR and _isatty(sys.stdout)

    def _head(text: str) -> str:
        return colored(text, "bold") if color else text

    line = "  ".join(_head(h.ljust(widths[i])) for i, h in enumerate(headers))
    print(line)
    print("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in text_rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))


def _sym(ok: str, fallback: str) -> str:
    return ok if _USE_UNICODE else fallback


# These are functions so the Unicode decision is made at call time.
def mark_ok() -> str:
    return _sym("✓", "[ok]")


def mark_warn() -> str:
    return _sym("!", "[warn]")


def mark_fail() -> str:
    return _sym("x", "[fail]")


# ---------------------------------------------------------------------------
# Files, text, and paths
# ---------------------------------------------------------------------------


def format_bytes(size: int | float) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TiB"


def which(name: str, extra_path: Iterable[Path | str] | None = None) -> Path | None:
    path = os.environ.get("PATH", "")
    if extra_path:
        path = os.pathsep.join([str(p) for p in extra_path] + ([path] if path else []))
    found = shutil.which(name, path=path)
    return Path(found) if found else None


def resolve_command(
    command: Sequence[str | os.PathLike[str]],
    env: dict[str, str] | None = None,
) -> list[str]:
    """Resolve argv[0] against the *target* environment's PATH.

    On Windows, CreateProcess searches the parent's PATH, not the PATH passed
    in the child environment, so `ge run -- cmake` needs this explicit lookup.
    """
    args = [str(item) for item in command]
    if not args:
        return args
    program = args[0]
    if os.path.dirname(program):
        return args
    search_env = os.environ if env is None else env
    path = search_env.get("PATH", "")
    extensions = [""]
    if os.name == "nt":
        extensions = [
            ext.lower()
            for ext in search_env.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
            if ext
        ]
        if Path(program).suffix:
            extensions = [""] + extensions
    for directory in path.split(os.pathsep):
        if not directory:
            continue
        for extension in extensions:
            candidate = Path(directory) / f"{program}{extension}"
            if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                return [str(candidate), *args[1:]]
    return args


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
    ) as handle:
        handle.write(text)
        temp = Path(handle.name)
    os.replace(temp, path)


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise EnvError(f"missing file: {path}") from exc
    except json.JSONDecodeError as exc:
        raise EnvError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise EnvError(f"expected a JSON object in {path}")
    return value


def write_json(path: Path, value: dict) -> None:
    write_text(path, json.dumps(value, indent=2, sort_keys=False) + "\n")


def sha256_file(path: Path) -> str:
    """The SHA-256 digest of *path*, read in chunks so large archives fit."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _chmod_writable(target: str | os.PathLike[str]) -> None:
    """Grant the owner write permission on *target*, keeping its other bits."""
    try:
        mode = (os.stat(target).st_mode & 0o777) | stat.S_IWRITE
    except OSError:
        mode = stat.S_IWRITE | stat.S_IREAD
    os.chmod(target, mode)


def rmtree(path: Path) -> None:
    """Remove a directory tree, including read-only files on Windows."""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink():
        path.unlink()
        return

    def _retry_writable(func, target) -> None:  # type: ignore[no-untyped-def]
        # Read-only files make ``os.unlink``/``os.rmdir`` fail on Windows; make
        # the target writable and try the very same operation once more.
        try:
            _chmod_writable(target)
            func(target)
        except OSError:
            raise

    def _onerror(func, target, exc_info) -> None:  # type: ignore[no-untyped-def]
        # ``onerror`` is the only option on Python 3.11 (``exc_info`` is a tuple).
        _retry_writable(func, target)

    def _onexc(func, target, exc) -> None:  # type: ignore[no-untyped-def]
        # ``onerror`` is deprecated in 3.12 and removed in 3.14; ``onexc`` is
        # the replacement and receives the exception instance instead.
        _retry_writable(func, target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_onexc)
    else:
        shutil.rmtree(path, onerror=_onerror)


# Errors that mean "this is not a usable archive" rather than an environmental
# problem such as a full disk (plain OSError while *extracting* stays untouched).
_OPEN_ERRORS = (tarfile.TarError, zipfile.BadZipFile, OSError, EOFError)
_EXTRACT_ERRORS = (tarfile.TarError, zipfile.BadZipFile, EOFError, RuntimeError)


def _corrupt_archive_error(archive: Path, exc: BaseException) -> DownloadError:
    return DownloadError(
        f"archive is corrupt: {archive} ({exc})",
        hint=f"Delete {archive} and run 'ge setup' again to download it afresh.",
    )


def safe_open_tar(archive: Path) -> tarfile.TarFile:
    """Open *archive* (plain/gzip/bzip2/xz tar) or raise :class:`DownloadError`."""
    try:
        return tarfile.open(archive, "r:*")
    except _OPEN_ERRORS as exc:
        raise _corrupt_archive_error(archive, exc) from exc


def safe_open_zip(archive: Path) -> zipfile.ZipFile:
    """Open *archive* as a zip file or raise :class:`DownloadError`."""
    try:
        return zipfile.ZipFile(archive)
    except _OPEN_ERRORS as exc:
        raise _corrupt_archive_error(archive, exc) from exc


def safe_open_archive(archive: Path) -> tarfile.TarFile | zipfile.ZipFile:
    """Open *archive* as tar or zip (``.zip`` suffix selects zip), never raising.

    ``tarfile.ReadError``, ``zipfile.BadZipFile`` and I/O errors become a
    ``DownloadError`` with a hint telling the user which cached file to delete.
    The returned object is a context manager, so use it in a ``with`` block.
    """
    if archive.suffix.lower() == ".zip":
        return safe_open_zip(archive)
    return safe_open_tar(archive)


def _check_member_path(root: Path, destination: Path, name: str, archive: Path) -> Path:
    """Resolve archive member *name* under *destination*, refusing escapes.

    ``resolve()`` follows symlinks that already exist, so a member such as
    ``link/evil`` placed after a symlink ``link`` is caught as well.
    """
    try:
        target = (destination / name).resolve()
    except (OSError, ValueError) as exc:
        raise DownloadError(f"unsafe path in archive {archive.name}: {name}") from exc
    if not target.is_relative_to(root):
        raise DownloadError(
            f"unsafe path in archive {archive.name}: {name}",
            hint="Refusing to extract an archive member outside the destination.",
        )
    return target


def _unsupported_member_error(archive: Path, name: str) -> DownloadError:
    return DownloadError(
        f"unsupported member in archive {archive.name}: {name}",
        hint="Only regular files and directories are extracted; links and special "
        "files are refused.",
    )


def _link_target(member: tarfile.TarInfo) -> str:
    return "" if member.linkname is None else str(member.linkname)


def _check_symlink_target(
    root: Path, destination: Path, member: tarfile.TarInfo, archive: Path
) -> None:
    """Refuse a symlink whose target is absolute or escapes *destination*.

    The target is resolved relative to the link's own directory, following
    links that earlier members already created, so ``a -> b`` followed by
    ``b -> /etc`` cannot smuggle an escape past the check on ``b``.
    """
    target = _link_target(member)
    # A Windows drive or UNC path is absolute wherever the archive is extracted.
    if not target or os.path.isabs(target) or ntpath.isabs(target):
        raise DownloadError(
            f"unsafe link in archive {archive.name}: {member.name} -> {target}",
            hint="Refusing to extract a link whose target is absolute.",
        )
    link_dir = (destination / member.name).parent
    try:
        resolved = (link_dir / target).resolve()
    except (OSError, ValueError) as exc:
        raise DownloadError(f"unsafe link in archive {archive.name}: {member.name}") from exc
    if not resolved.is_relative_to(root):
        raise DownloadError(
            f"unsafe link in archive {archive.name}: {member.name} -> {target}",
            hint="Refusing to extract a link that points outside the destination.",
        )


def _extract_members_manually(
    tar: tarfile.TarFile,
    members: Sequence[tarfile.TarInfo],
    destination: Path,
    root: Path,
    archive: Path,
    *,
    allow_links: bool = False,
) -> None:
    """Fallback for Pythons without ``tarfile.data_filter``: copy files by hand."""
    for member in members:
        target = _check_member_path(root, destination, member.name, archive)
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if allow_links and member.issym():
            _check_symlink_target(root, destination, member, archive)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or target.exists():
                target.unlink()
            os.symlink(_link_target(member), target)
            continue
        if allow_links and member.islnk():
            source = _check_member_path(root, destination, _link_target(member), archive)
            if not source.is_file():
                raise _corrupt_archive_error(archive, f"bad hard link {member.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                target.unlink()
            os.link(source, target)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        # Re-validate right before writing: a symlink planted at the member's
        # path (earlier member, concurrent process) must not redirect the write.
        target = _check_member_path(root, destination, member.name, archive)
        source = tar.extractfile(member)
        if source is None:
            raise _corrupt_archive_error(archive, f"could not read {member.name}")
        with source, target.open("wb") as out:
            shutil.copyfileobj(source, out)
        if os.name != "nt":
            os.chmod(target, member.mode & 0o777)


def safe_extract_tar(archive: Path, destination: Path, *, allow_links: bool = False) -> None:
    """Extract *archive* under *destination*, refusing anything that could escape.

    Every member is validated *before* anything is written: names must resolve
    inside *destination*, and only regular files and directories are accepted;
    symlinks and hard links are refused unless ``allow_links`` is set, in which
    case their targets must be relative and stay inside *destination* too
    (devices and FIFOs are always refused).  Extraction then goes through
    Python's ``data`` filter when available, or a hand-written loop on older
    interpreters.
    """
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with safe_open_tar(archive) as tar:
        members = tar.getmembers()
        for member in members:
            allowed = member.isfile() or member.isdir()
            if allow_links:
                allowed = allowed or member.issym() or member.islnk()
            if not allowed:
                raise _unsupported_member_error(archive, member.name)
            _check_member_path(root, destination, member.name, archive)
            if allow_links and member.issym():
                _check_symlink_target(root, destination, member, archive)
        if getattr(tarfile, "data_filter", None) is not None:
            try:
                tar.extractall(destination, members=members, filter="data")
            except tarfile.TarError as exc:
                raise DownloadError(f"unsafe member in archive {archive.name}: {exc}") from exc
        else:
            _extract_members_manually(
                tar, members, destination, root, archive, allow_links=allow_links
            )


def safe_extract_zip(archive: Path, destination: Path) -> None:
    """Extract a zip *archive* under *destination*, refusing paths that escape."""
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with safe_open_zip(archive) as zf:
        for member in zf.infolist():
            _check_member_path(root, destination, member.filename, archive)
        try:
            zf.extractall(destination)
        except _EXTRACT_ERRORS as exc:
            raise _corrupt_archive_error(archive, exc) from exc


def find_named_files(root: Path, names: set[str]) -> list[Path]:
    matches: list[Path] = []
    for directory, _dirs, files in os.walk(root):
        for filename in files:
            if filename in names:
                matches.append(Path(directory) / filename)
    return matches


def executable(path: Path) -> bool:
    if not path.is_file():
        return False
    if os.name == "nt":
        return path.suffix.lower() in {".exe", ".cmd", ".bat", ""}
    return os.access(path, os.X_OK)


def hex_quote_ps(value: str) -> str:
    """Quote a string for PowerShell single-quoted literals."""
    return "'" + value.replace("'", "''") + "'"


# ---------------------------------------------------------------------------
# Process execution
# ---------------------------------------------------------------------------


def run_capture(
    command: Sequence[str | os.PathLike[str]],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float | None = None,
    check: bool = True,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    args = resolve_command(command, env)
    try:
        result = subprocess.run(
            args,
            env=env,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            input=input_text,
        )
    except FileNotFoundError as exc:
        raise CommandError(args, 127, str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        raise CommandError(args, 124, f"timed out after {timeout}s") from exc
    if check and result.returncode != 0:
        output = (result.stdout or "") + (result.stderr or "")
        raise CommandError(args, result.returncode, output)
    return result


def run_stream(
    command: Sequence[str | os.PathLike[str]],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    check: bool = True,
    timeout: float | None = None,
) -> int:
    args = resolve_command(command, env)
    try:
        result = subprocess.run(args, env=env, cwd=str(cwd) if cwd else None, timeout=timeout)
    except FileNotFoundError as exc:
        raise CommandError(args, 127, str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        raise CommandError(args, 124, f"timed out after {timeout}s") from exc
    except KeyboardInterrupt:
        raise
    if check and result.returncode != 0:
        raise CommandError(args, result.returncode)
    return result.returncode


def run_inherit(
    command: Sequence[str | os.PathLike[str]],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> int:
    """Run a command with inherited stdio, returning its exit code."""
    return run_stream(command, env=env, cwd=cwd, check=False)


# ---------------------------------------------------------------------------
# Downloads
# ---------------------------------------------------------------------------


def _discard(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def check_url_scheme(url: str, label: str) -> None:
    """Refuse a non-HTTPS download *url* unless ``GE_ALLOW_INSECURE_BOOTSTRAP_URL`` allows it.

    Shared by the bootstrap downloads and the ``ge update`` wheel, so every
    override URL ge fetches follows one rule (and prints one warning).
    """
    scheme = urlsplit(url).scheme.lower()
    if scheme == "https":
        return
    allowed = (os.environ.get("GE_ALLOW_INSECURE_BOOTSTRAP_URL") or "").lower()
    if allowed in {"1", "true", "yes"}:
        warn(
            f"allowing non-HTTPS {label} download URL ({scheme or 'no scheme'}) because "
            "GE_ALLOW_INSECURE_BOOTSTRAP_URL is set"
        )
        return
    raise DownloadError(
        f"refusing to download {label} from a non-HTTPS URL: {url}",
        hint="Use an https:// URL, or set GE_ALLOW_INSECURE_BOOTSTRAP_URL=1 "
        "on an isolated network.",
    )


def ssl_context(*, verify: bool = True, ca_bundle: str | None = None) -> ssl.SSLContext | None:
    """The TLS context ``urlopen`` should use; ``None`` keeps Python's default.

    ``verify=False`` turns certificate and hostname checks off for intranets
    behind self-signed certificates; ``ca_bundle`` trusts that PEM file instead
    of the system store.  ``ssl.SSLError``/``OSError`` propagate when the bundle
    cannot be loaded.
    """
    if not verify:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        # check_hostname must be turned off before CERT_NONE is accepted.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    if ca_bundle:
        return ssl.create_default_context(cafile=ca_bundle)
    return None


def _is_certificate_error(exc: BaseException) -> bool:
    """True when *exc* is a TLS trust failure (untrusted, mismatched or expired certificate)."""
    reason = getattr(exc, "reason", None)
    for candidate in (exc, reason):
        if isinstance(candidate, ssl.SSLCertVerificationError):
            return True
    return "CERTIFICATE_VERIFY_FAILED" in str(exc)


def download_hint(exc: BaseException, *, ssl_verify: bool = True, hint: str | None = None) -> str:
    """The hint for a failed download, naming the TLS knobs when a certificate was rejected.

    Every HTTPS fetch of ge (bootstrap archives, ``ge pack``'s PyPI metadata and
    wheels) shares this, so the advice is the same wherever the failure surfaces.
    """
    text = hint or (
        "Check your network connection or set an HTTPS proxy. "
        "You can also pre-install micromamba/uv and put them on PATH."
    )
    if ssl_verify and _is_certificate_error(exc):
        text += (
            " The server's TLS certificate is not trusted: trust its issuer with "
            "GE_CA_BUNDLE=<ca.pem>, or set GE_SSL_VERIFY=false on an isolated network."
        )
    return text


def _download_once(
    url: str,
    destination: Path,
    label: str,
    timeout: float,
    *,
    ssl_verify: bool = True,
    ca_bundle: str | None = None,
) -> None:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"gcc-env/{_version_string()}"},
    )
    try:
        context = ssl_context(verify=ssl_verify, ca_bundle=ca_bundle)
    except (OSError, ssl.SSLError) as exc:
        raise DownloadError(
            f"cannot load the CA bundle {ca_bundle}: {exc}",
            hint="GE_CA_BUNDLE must be a PEM file with the CA certificates to trust.",
        ) from exc
    temp = destination.with_name(destination.name + ".part")
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            total_header = response.headers.get("Content-Length")
            total = int(total_header) if total_header and total_header.isdigit() else 0
            destination.parent.mkdir(parents=True, exist_ok=True)
            downloaded = 0
            started = time.monotonic()
            last_update = 0.0
            with temp.open("wb") as out:
                while True:
                    chunk = response.read(1024 * 256)
                    if not chunk:
                        break
                    out.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if sys.stderr.isatty() and now - last_update > 0.15:
                        last_update = now
                        if total:
                            pct = downloaded * 100 // total
                            text = (
                                f"\r   {label}: {format_bytes(downloaded)} / "
                                f"{format_bytes(total)} ({pct}%)"
                            )
                        else:
                            text = f"\r   {label}: {format_bytes(downloaded)}"
                        sys.stderr.write(text)
                        sys.stderr.flush()
            if sys.stderr.isatty():
                sys.stderr.write("\r" + " " * 78 + "\r")
                sys.stderr.flush()
            # ``HTTPResponse.read(n)`` returns a short body without raising when
            # the peer closes the connection early, so compare against the
            # announced Content-Length ourselves instead of trusting the EOF.
            if total and downloaded != total:
                raise DownloadError(
                    f"download incomplete: got {downloaded} of {total} bytes",
                    hint="The connection was cut short; check your network connection "
                    "or proxy and retry.",
                )
            os.replace(temp, destination)
            elapsed = max(time.monotonic() - started, 0.01)
            speed = downloaded / elapsed
            detail = f"{label}: {format_bytes(downloaded)}"
            if total:
                detail += f" in {elapsed:.1f}s ({format_bytes(speed)}/s)"
            info(detail)
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        _discard(temp)
        raise DownloadError(
            f"failed to download {url}: {exc}", hint=download_hint(exc, ssl_verify=ssl_verify)
        ) from exc
    except DownloadError:
        _discard(temp)
        raise


def download(
    url: str,
    destination: Path,
    label: str | None = None,
    *,
    timeout: float = 60.0,
    ssl_verify: bool = True,
    ca_bundle: str | None = None,
) -> Path:
    label = label or destination.name
    attempts = 2
    for attempt in range(1, attempts + 1):
        try:
            _download_once(
                url, destination, label, timeout, ssl_verify=ssl_verify, ca_bundle=ca_bundle
            )
            return destination
        except DownloadError:
            if attempt == attempts:
                raise
            warn(f"download failed, retrying ({attempt}/{attempts - 1})...")
            time.sleep(1.0)
    raise AssertionError("unreachable")


def _version_string() -> str:
    from . import __version__

    return __version__


# ---------------------------------------------------------------------------
# Versions and strings
# ---------------------------------------------------------------------------


_VERSION_RE = re.compile(r"(\d+(?:\.\d+){1,3})")


def version_tuple(value: str) -> tuple[int, ...]:
    match = _VERSION_RE.search(value)
    if not match:
        return ()
    parts = [int(p) for p in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def max_version(values: Iterable[str], prefix: str = "") -> str | None:
    candidates = [v for v in values if v.startswith(prefix) and version_tuple(v)]
    if not candidates:
        return None
    return max(candidates, key=version_tuple)


def compare_versions(left: str, right: str) -> int:
    """Return -1, 0, or 1 comparing dotted numeric versions."""
    a = version_tuple(left)
    b = version_tuple(right)
    return (a > b) - (a < b)


def shell_basename(shell: str) -> str:
    return Path(shell).name.lower().removesuffix(".exe")


def detect_shell() -> str:
    override = os.environ.get("GE_SHELL")
    if override:
        name = shell_basename(override)
        if name in {"bash", "zsh", "fish", "sh", "dash", "ksh", "powershell", "pwsh"}:
            return name
    if os.name == "nt":
        return "powershell"
    shell = os.environ.get("SHELL", "")
    name = shell_basename(shell)
    if name in {"bash", "zsh", "fish", "sh", "dash", "ksh"}:
        return name
    return "bash"


# ---------------------------------------------------------------------------
# Interactive helpers and locking
# ---------------------------------------------------------------------------


def confirm(prompt: str, *, default: bool = False) -> bool:
    if not sys.stdin.isatty():
        return default
    suffix = " [Y/n] " if default else " [y/N] "
    try:
        answer = input(prompt + suffix).strip().lower()
    except EOFError:
        return default
    if not answer:
        return default
    return answer in {"y", "yes"}


def pid_alive(pid: int) -> bool:
    """Return True if a process with *pid* currently exists (stdlib only).

    ``os.kill(pid, 0)`` is not usable on Windows (it terminates the target), so
    the Win32 API is queried through ctypes instead.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process_query_limited_information = 0x1000
        error_invalid_parameter = 87
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            # Invalid parameter -> no such pid; anything else (e.g. access
            # denied for a protected process) means the process exists.
            return ctypes.get_last_error() != error_invalid_parameter
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, but owned by another user
    except OSError:
        return False
    return True


class FileLock:
    """A tiny cross-platform lock to avoid concurrent mutations of ~/.ge.

    The lock file records ``"<pid> <timestamp>"``.  A file left behind by a
    process that died (kill -9, CI timeout, crash) is recognised through its
    pid and broken at once instead of waiting for the age limit.  When the pid
    cannot be read the file's age decides (``stale_after``); a live holder is
    only overridden after the much longer ``live_stale_after`` backstop, which
    guards against the pid having been recycled by an unrelated process.
    """

    def __init__(
        self,
        path: Path,
        *,
        stale_after: float = 30 * 60,
        live_stale_after: float = 6 * 3600,
    ) -> None:
        self.path = path
        self.stale_after = stale_after
        self.live_stale_after = live_stale_after
        self._fd: int | None = None

    def _holder_alive(self) -> bool | None:
        """Whether the pid recorded in the lock file exists; None if unreadable."""
        try:
            content = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        parts = content.split(maxsplit=1)
        pid_text = parts[0] if parts else ""
        if not (pid_text.isascii() and pid_text.isdigit()):
            return None
        return pid_alive(int(pid_text))

    def _is_stale(self) -> bool:
        alive = self._holder_alive()
        if alive is False:
            return True
        try:
            age = time.time() - self.path.stat().st_mtime
        except OSError:
            return True  # vanished meanwhile; nothing to break
        limit = self.live_stale_after if alive else self.stale_after
        return age > limit

    def __enter__(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                self._fd = os.open(
                    self.path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o644,
                )
                os.write(self._fd, f"{os.getpid()} {time.time():.0f}\n".encode())
                return self
            except FileExistsError:
                if self._is_stale():
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                raise EnvError(
                    f"another gcc-env process is using {self.path.parent}",
                    hint=f"If no other ge command is running, delete {self.path} and retry.",
                ) from None
        raise EnvError(f"could not acquire lock: {self.path}")

    def __exit__(self, *_exc: object) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None
        try:
            self.path.unlink()
        except OSError:
            pass
