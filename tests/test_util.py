"""Unit tests for gcc_env.util (archive safety, rmtree, subprocess, locking, output)."""

from __future__ import annotations

import io
import os
import ssl
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from gcc_env import util
from gcc_env.errors import CommandError, DownloadError, EnvError
from gcc_env.util import (
    FileLock,
    configure_streams,
    download,
    print_table,
    rmtree,
    run_capture,
    run_stream,
    safe_extract_tar,
    safe_extract_zip,
    safe_open_archive,
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


@pytest.fixture(params=["data-filter", "manual"])
def tar_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Exercise tar extraction through ``filter="data"`` and the manual fallback.

    Python 3.11.0-3.11.3 have no ``tarfile.data_filter``; simulate that by
    removing the attribute so the hand-written extraction loop is used.
    """
    if request.param == "manual":
        monkeypatch.delattr(tarfile, "data_filter")
    return request.param


@pytest.fixture
def restore_color(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore the module-level colour flags that ``configure_streams`` mutates."""
    monkeypatch.setattr(util, "_COLOR", util._COLOR)
    monkeypatch.setattr(util, "_USE_UNICODE", util._USE_UNICODE)


def _add_file(tar: tarfile.TarFile, name: str, data: bytes = b"", mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    tar.addfile(info, io.BytesIO(data) if data else None)


def _add_dir(tar: tarfile.TarFile, name: str, mode: int = 0o755) -> None:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = mode
    tar.addfile(info)


def _add_special(tar: tarfile.TarFile, name: str, kind: bytes, linkname: str = "") -> None:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    tar.addfile(info)


def _make_tar(path: Path, build: Callable[[tarfile.TarFile], None], mode: str = "w") -> Path:
    with tarfile.open(path, mode) as tar:
        build(tar)
    return path


def _make_zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def _symlink_or_skip(target: Path, link: Path, *, directory: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")


def _write_lock(path: Path, pid: int | str, *, age: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{pid} {time.time():.0f}\n", encoding="utf-8")
    if age is not None:
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))


class _FakeResponse:
    """Minimal ``urlopen`` response stand-in that hands out the body in chunks."""

    def __init__(self, body: bytes, content_length: str | None, chunk_size: int = 3) -> None:
        self.headers = {"Content-Length": content_length} if content_length is not None else {}
        self._body = body
        self._pos = 0
        self._chunk_size = chunk_size

    def read(self, amount: int = -1) -> bytes:
        if self._pos >= len(self._body):
            return b""
        step = self._chunk_size if amount is None or amount < 0 else min(amount, self._chunk_size)
        chunk = self._body[self._pos : self._pos + step]
        self._pos += len(chunk)
        return chunk

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class _UrlopenCalls(list):
    """Timeouts of the ``urlopen`` calls plus the TLS context each one received."""

    contexts: list[ssl.SSLContext | None]


def _install_urlopen(
    monkeypatch: pytest.MonkeyPatch, responses: list[_FakeResponse] | Exception
) -> _UrlopenCalls:
    """Serve fresh copies of *responses* (one per call) and count the calls."""
    calls = _UrlopenCalls()
    calls.contexts = []
    queue = list(responses) if isinstance(responses, list) else None
    failure = responses if isinstance(responses, Exception) else None

    def fake_urlopen(
        request: urllib.request.Request,
        timeout: float | None = None,
        context: ssl.SSLContext | None = None,
    ) -> _FakeResponse:
        calls.append(timeout or 0)
        calls.contexts.append(context)
        if failure is not None:
            raise failure
        assert queue is not None
        template = queue.pop(0)
        return _FakeResponse(template._body, template.headers.get("Content-Length"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)  # skip the retry delay
    return calls


# ---------------------------------------------------------------------------
# 1. safe_extract_tar / safe_extract_zip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["../evil.txt", "a/../../evil.txt", "/evil.txt"])
def test_safe_extract_tar_rejects_escaping_names(tmp_path: Path, tar_mode: str, name: str) -> None:
    archive = _make_tar(tmp_path / "a.tar", lambda tar: _add_file(tar, name, b"evil"))
    destination = tmp_path / "dest"
    with pytest.raises(DownloadError, match="unsafe path"):
        safe_extract_tar(archive, destination)
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path.parent / "evil.txt").exists()
    assert not any(destination.iterdir())


def test_safe_extract_tar_refuses_links_and_special_files(tmp_path: Path, tar_mode: str) -> None:
    kinds = {
        "symlink": (tarfile.SYMTYPE, "/etc/passwd"),
        "relative-symlink": (tarfile.SYMTYPE, "target.txt"),
        "hardlink": (tarfile.LNKTYPE, "target.txt"),
        "fifo": (tarfile.FIFOTYPE, ""),
        "chardev": (tarfile.CHRTYPE, ""),
    }
    for label, (kind, linkname) in kinds.items():

        def build(tar: tarfile.TarFile, kind: bytes = kind, linkname: str = linkname) -> None:
            _add_file(tar, "target.txt", b"data")
            _add_special(tar, "bad", kind, linkname)

        archive = _make_tar(tmp_path / f"{label}.tar", build)
        destination = tmp_path / f"dest-{label}"
        with pytest.raises(DownloadError, match="unsupported member") as info:
            safe_extract_tar(archive, destination)
        assert "bad" in info.value.message
        # Nothing at all was written: no symlink, no regular file either.
        assert not any(destination.iterdir())
        assert not any(p.is_symlink() for p in destination.rglob("*"))


def test_safe_extract_tar_extracts_files_and_dirs(tmp_path: Path, tar_mode: str) -> None:
    payload = b"binary\x00payload\xff"

    def build(tar: tarfile.TarFile) -> None:
        _add_dir(tar, "bin")
        _add_file(tar, "bin/tool", payload, mode=0o755)
        _add_file(tar, "README.md", b"hello\n")

    archive = _make_tar(tmp_path / "a.tar", build)
    destination = tmp_path / "dest"
    safe_extract_tar(archive, destination)
    assert (destination / "bin" / "tool").read_bytes() == payload
    assert (destination / "README.md").read_bytes() == b"hello\n"
    if os.name != "nt":
        assert (destination / "bin" / "tool").stat().st_mode & 0o111


@pytest.mark.parametrize("mode", ["w:gz", "w:bz2"])
def test_safe_extract_tar_handles_compressed_archives(
    tmp_path: Path, tar_mode: str, mode: str
) -> None:
    archive = _make_tar(
        tmp_path / "a.tar.gz", lambda tar: _add_file(tar, "micromamba", b"mamba"), mode
    )
    destination = tmp_path / "dest"
    safe_extract_tar(archive, destination)
    assert (destination / "micromamba").read_bytes() == b"mamba"


def test_safe_extract_tar_refuses_writing_through_existing_symlink(
    tmp_path: Path, tar_mode: str
) -> None:
    destination = tmp_path / "dest"
    destination.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _symlink_or_skip(outside, destination / "link", directory=True)
    archive = _make_tar(tmp_path / "a.tar", lambda tar: _add_file(tar, "link/evil.txt", b"evil"))
    with pytest.raises(DownloadError, match="unsafe path"):
        safe_extract_tar(archive, destination)
    assert not (outside / "evil.txt").exists()


def test_safe_extract_zip_rejects_escaping_names(tmp_path: Path) -> None:
    archive = _make_zip(tmp_path / "a.zip", {"../evil.txt": b"evil", "good.txt": b"good"})
    destination = tmp_path / "dest"
    with pytest.raises(DownloadError, match="unsafe path"):
        safe_extract_zip(archive, destination)
    assert not (tmp_path / "evil.txt").exists()
    assert not (destination / "good.txt").exists()


def test_safe_extract_zip_extracts_normal_archive(tmp_path: Path) -> None:
    entries = {"uv-x86_64-pc-windows-msvc/uv.exe": b"MZ uv", "uv-x86_64-pc-windows-msvc/": b""}
    archive = _make_zip(tmp_path / "uv.zip", entries)
    destination = tmp_path / "dest"
    safe_extract_zip(archive, destination)
    assert (destination / "uv-x86_64-pc-windows-msvc" / "uv.exe").read_bytes() == b"MZ uv"


@pytest.mark.parametrize("extract", [safe_extract_tar, safe_extract_zip], ids=["tar", "zip"])
def test_extract_garbage_archive_raises_download_error(
    tmp_path: Path, extract: Callable[[Path, Path], None]
) -> None:
    archive = tmp_path / "a.tar"
    archive.write_bytes(b"\x00garbage" * 16)
    with pytest.raises(DownloadError) as info:
        extract(archive, tmp_path / "dest")
    assert "archive is corrupt" in info.value.message
    assert str(archive) in info.value.message
    assert "delete" in (info.value.hint or "").lower()


def test_extract_missing_archive_raises_download_error(tmp_path: Path) -> None:
    with pytest.raises(DownloadError, match="archive is corrupt"):
        safe_extract_tar(tmp_path / "missing.tar.gz", tmp_path / "dest")
    with pytest.raises(DownloadError, match="archive is corrupt"):
        safe_extract_zip(tmp_path / "missing.zip", tmp_path / "dest")


def test_safe_open_archive_dispatches_by_suffix_and_wraps_errors(tmp_path: Path) -> None:
    tar_path = _make_tar(tmp_path / "a.tar.bz2", lambda tar: _add_file(tar, "f", b"x"), "w:bz2")
    with safe_open_archive(tar_path) as handle:
        assert isinstance(handle, tarfile.TarFile)
        assert handle.getnames() == ["f"]

    zip_path = _make_zip(tmp_path / "a.ZIP", {"f": b"x"})
    with safe_open_archive(zip_path) as handle:
        assert isinstance(handle, zipfile.ZipFile)
        assert handle.namelist() == ["f"]

    garbage = tmp_path / "a.zip"
    garbage.write_bytes(b"not a zip")
    with pytest.raises(DownloadError, match="archive is corrupt") as info:
        safe_open_archive(garbage)
    assert str(garbage) in (info.value.hint or "")
    with pytest.raises(DownloadError):
        safe_open_archive(tmp_path / "missing.tar.gz")


# ---------------------------------------------------------------------------
# 2. rmtree
# ---------------------------------------------------------------------------


def test_rmtree_removes_read_only_files(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    (root / "sub" / "deeper").mkdir(parents=True)
    (root / "normal.txt").write_text("ok", encoding="utf-8")
    read_only = root / "sub" / "deeper" / "ro.txt"
    read_only.write_bytes(b"x")
    os.chmod(read_only, stat.S_IREAD)
    assert not read_only.stat().st_mode & stat.S_IWRITE
    rmtree(root)
    assert not root.exists()


def test_rmtree_missing_path_is_a_noop(tmp_path: Path) -> None:
    rmtree(tmp_path / "missing")
    assert not (tmp_path / "missing").exists()


def test_rmtree_uses_onexc_from_python_312(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # ``onerror`` was removed in 3.14; on 3.12+ we must pass ``onexc`` instead.
    seen: dict[str, Any] = {}

    def fake_rmtree(path: Path, **kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr(util.shutil, "rmtree", fake_rmtree)
    root = tmp_path / "tree"
    root.mkdir()
    rmtree(root)
    if sys.version_info >= (3, 12):
        assert callable(seen["onexc"])
        assert "onerror" not in seen
    else:
        assert callable(seen["onerror"])
        assert "onexc" not in seen


def test_rmtree_unlinks_symlink_instead_of_following_it(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "keep.txt").write_text("keep", encoding="utf-8")
    link = tmp_path / "link"
    _symlink_or_skip(real, link, directory=True)
    rmtree(link)
    assert not link.is_symlink()
    assert (real / "keep.txt").exists()


# ---------------------------------------------------------------------------
# 3. run_stream / run_capture
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("runner", [run_stream, run_capture], ids=["stream", "capture"])
def test_run_timeout_raises_command_error_124(runner: Callable[..., Any]) -> None:
    started = time.monotonic()
    with pytest.raises(CommandError) as info:
        runner([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.3)
    assert time.monotonic() - started < 4  # the child was killed, not waited for
    assert info.value.returncode == 124
    assert "timed out" in info.value.message
    assert "0.3" in info.value.message


def test_run_capture_decodes_utf8_output() -> None:
    code = "import sys; sys.stdout.buffer.write('héllo ☑'.encode('utf-8'))"
    result = run_capture([sys.executable, "-c", code])
    assert result.returncode == 0
    assert result.stdout == "héllo ☑"


def test_run_capture_passes_utf8_encoding_to_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(util.subprocess, "run", fake_run)
    run_capture([sys.executable, "-c", "pass"])
    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"
    assert seen["text"] is True


def test_run_capture_missing_program_raises_command_error_127() -> None:
    with pytest.raises(CommandError) as info:
        run_capture(["ge-definitely-missing-binary"])
    assert info.value.returncode == 127


def test_run_stream_returns_exit_code_without_check() -> None:
    code = run_stream([sys.executable, "-c", "import sys; sys.exit(3)"], check=False)
    assert code == 3
    with pytest.raises(CommandError) as info:
        run_stream([sys.executable, "-c", "import sys; sys.exit(3)"])
    assert info.value.returncode == 3


# ---------------------------------------------------------------------------
# 4. FileLock
# ---------------------------------------------------------------------------


def test_pid_alive(tmp_path: Path) -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert not util.pid_alive(child.pid)
    assert util.pid_alive(os.getpid())
    assert not util.pid_alive(0)
    assert not util.pid_alive(-1)


def test_filelock_breaks_lock_left_by_dead_process(tmp_path: Path) -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    lock = tmp_path / "ge" / "lock"
    _write_lock(lock, child.pid)  # fresh mtime: only the pid check can detect this
    with FileLock(lock):
        assert lock.read_text(encoding="utf-8").startswith(f"{os.getpid()} ")
    assert not lock.exists()


def test_filelock_refuses_lock_held_by_live_process(tmp_path: Path) -> None:
    lock = tmp_path / "ge" / "lock"
    _write_lock(lock, os.getpid())
    with pytest.raises(EnvError, match="another gcc-env process") as info:
        FileLock(lock).__enter__()
    assert str(lock) in (info.value.hint or "")
    assert lock.exists()  # a live holder's lock is never deleted


def test_filelock_keeps_lock_of_live_process_older_than_thirty_minutes(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    _write_lock(lock, os.getpid(), age=3600)
    with pytest.raises(EnvError):
        FileLock(lock).__enter__()


def test_filelock_overrides_live_pid_only_after_long_backstop(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    _write_lock(lock, os.getpid(), age=7 * 3600)  # pid was probably recycled by now
    with FileLock(lock):
        pass
    assert not lock.exists()


@pytest.mark.parametrize("content", ["", "garbage 123\n", "???\n", "\x00\x01\x02"], ids=str)
def test_filelock_falls_back_to_age_when_pid_unreadable(tmp_path: Path, content: str) -> None:
    lock = tmp_path / "lock"
    lock.write_text(content, encoding="utf-8")
    # Fresh + unreadable -> still considered held.
    with pytest.raises(EnvError):
        FileLock(lock).__enter__()
    # One hour old + unreadable -> stale (default stale_after is now 30 minutes).
    _write_lock(lock, os.getpid(), age=3600)
    lock.write_text(content, encoding="utf-8")
    stamp = time.time() - 3600
    os.utime(lock, (stamp, stamp))
    with FileLock(lock):
        pass
    assert not lock.exists()


def test_filelock_default_stale_after_is_thirty_minutes() -> None:
    assert FileLock(Path("x")).stale_after == 30 * 60


def test_filelock_rejects_second_holder_and_releases(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    with FileLock(lock):
        assert lock.exists()
        assert lock.read_text(encoding="utf-8").split()[0] == str(os.getpid())
        with pytest.raises(EnvError, match="another gcc-env process"), FileLock(lock):
            pass
    assert not lock.exists()
    with FileLock(lock):  # reusable once released
        pass


# ---------------------------------------------------------------------------
# 5. print_table colours follow stdout
# ---------------------------------------------------------------------------


def test_print_table_has_no_colour_when_stdout_is_not_a_tty(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, restore_color: None
) -> None:
    configure_streams(color=True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    print_table(["name", "gcc"], [["default", "14.3.0"]])
    out = capsys.readouterr().out
    assert "\x1b[" not in out
    assert out.splitlines()[0].split() == ["name", "gcc"]
    assert "default" in out.splitlines()[2]


def test_print_table_is_coloured_when_stdout_is_a_tty(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, restore_color: None
) -> None:
    configure_streams(color=True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    print_table(["name", "gcc"], [["default", "14.3.0"]])
    out = capsys.readouterr().out
    assert "\x1b[1mname" in out
    # Only the header is bold; the rows stay plain.
    assert "\x1b[1mdefault" not in out


def test_print_table_respects_global_colour_switch(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, restore_color: None
) -> None:
    configure_streams(color=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    print_table(["name"], [["default"]])
    assert "\x1b[" not in capsys.readouterr().out


def test_stderr_messages_still_coloured(
    capsys: pytest.CaptureFixture[str], restore_color: None
) -> None:
    configure_streams(color=True)
    util.info("hello")
    err = capsys.readouterr().err
    assert "\x1b[" in err
    assert "hello" in err


# ---------------------------------------------------------------------------
# 6. download
# ---------------------------------------------------------------------------


def test_download_once_rejects_truncated_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "downloads" / "tool.tar.gz"
    _install_urlopen(monkeypatch, [_FakeResponse(b"abcde", "10")])
    with pytest.raises(DownloadError) as info:
        util._download_once("https://example.invalid/tool.tar.gz", destination, "tool", 5.0)
    assert "download incomplete" in info.value.message
    assert "5 of 10" in info.value.message
    assert not destination.exists()
    assert not destination.with_name(destination.name + ".part").exists()


def test_download_retries_truncated_body_then_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "downloads" / "tool.tar.gz"
    calls = _install_urlopen(
        monkeypatch, [_FakeResponse(b"abcde", "10"), _FakeResponse(b"ab", "10")]
    )
    with pytest.raises(DownloadError, match="download incomplete") as info:
        download("https://example.invalid/tool.tar.gz", destination, timeout=7.0)
    assert len(calls) == 2  # one retry, both with the caller's timeout
    assert calls == [7.0, 7.0]
    assert "2 of 10" in info.value.message  # the second attempt's numbers
    assert not destination.exists()
    assert not destination.with_name(destination.name + ".part").exists()
    assert list(destination.parent.iterdir()) == []


def test_download_succeeds_on_retry_after_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "downloads" / "tool.tar.gz"
    calls = _install_urlopen(
        monkeypatch, [_FakeResponse(b"abcde", "10"), _FakeResponse(b"0123456789", "10")]
    )
    assert download("https://example.invalid/tool.tar.gz", destination) == destination
    assert len(calls) == 2
    assert destination.read_bytes() == b"0123456789"
    assert not destination.with_name(destination.name + ".part").exists()


def test_download_accepts_complete_body_and_unknown_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "downloads" / "tool.tar.gz"
    _install_urlopen(monkeypatch, [_FakeResponse(b"abcde", "5")])
    download("https://example.invalid/tool.tar.gz", destination)
    assert destination.read_bytes() == b"abcde"
    assert not destination.with_name(destination.name + ".part").exists()

    # Chunked transfer: no Content-Length -> nothing to compare against.
    chunked = tmp_path / "downloads" / "chunked.tar.gz"
    _install_urlopen(monkeypatch, [_FakeResponse(b"abcde", None)])
    download("https://example.invalid/chunked.tar.gz", chunked)
    assert chunked.read_bytes() == b"abcde"


def test_download_wraps_network_errors_and_cleans_part_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "downloads" / "tool.tar.gz"
    _install_urlopen(monkeypatch, urllib.error.URLError("boom"))
    with pytest.raises(DownloadError) as info:
        download("https://example.invalid/tool.tar.gz", destination)
    assert "failed to download" in info.value.message
    assert "boom" in info.value.message
    assert not destination.exists()
    assert not destination.with_name(destination.name + ".part").exists()


def _system_ca_bundle(directory: Path) -> Path:
    """A PEM bundle holding at least one real CA, taken from this machine's trust store."""
    if sys.platform == "win32":
        for der, encoding, _trust in ssl.enum_certificates("ROOT"):
            if encoding == "x509_asn":
                path = directory / "ca-bundle.pem"
                path.write_text(ssl.DER_cert_to_PEM_cert(der), encoding="ascii")
                return path
        pytest.skip("no X.509 certificate in the Windows ROOT store")
    default = ssl.get_default_verify_paths()
    source = default.cafile or default.openssl_cafile
    if not source or not Path(source).is_file():
        pytest.skip("no system CA bundle file on this platform")
    path = directory / "ca-bundle.pem"
    path.write_bytes(Path(source).read_bytes())
    return path


def test_download_verifies_against_the_system_store_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_urlopen(monkeypatch, [_FakeResponse(b"abcde", "5")])

    download("https://example.invalid/tool.tar.gz", tmp_path / "tool.tar.gz")

    assert calls.contexts == [None]  # None: urllib builds its own verifying context
    assert util.ssl_context() is None


def test_download_skips_certificate_verification_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_urlopen(monkeypatch, [_FakeResponse(b"abcde", "5")])

    download("https://self-signed.invalid/tool.tar.gz", tmp_path / "tool.tar.gz", ssl_verify=False)

    (context,) = calls.contexts
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False
    assert (tmp_path / "tool.tar.gz").read_bytes() == b"abcde"


def test_download_trusts_the_ca_bundle_instead_of_the_system_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _system_ca_bundle(tmp_path)
    calls = _install_urlopen(monkeypatch, [_FakeResponse(b"abcde", "5")])

    download(
        "https://intranet.invalid/tool.tar.gz", tmp_path / "tool.tar.gz", ca_bundle=str(bundle)
    )

    (context,) = calls.contexts
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.cert_store_stats()["x509_ca"] >= 1


@pytest.mark.parametrize("content", ["not a certificate\n", "", "-----BEGIN CERTIFICATE-----\n"])
def test_download_refuses_a_ca_bundle_it_cannot_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    broken = tmp_path / "ca.pem"
    broken.write_text(content, encoding="ascii")
    calls = _install_urlopen(monkeypatch, [])
    destination = tmp_path / "tool.tar.gz"

    with pytest.raises(DownloadError, match="cannot load the CA bundle") as info:
        download("https://example.invalid/tool.tar.gz", destination, ca_bundle=str(broken))

    assert str(broken) in info.value.message
    assert "GE_CA_BUNDLE" in info.value.hint
    assert calls.contexts == []  # rejected before any connection is attempted
    assert not destination.with_name(destination.name + ".part").exists()


def test_untrusted_certificate_is_reported_with_the_tls_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failure = urllib.error.URLError(
        ssl.SSLCertVerificationError(18, "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate")
    )
    _install_urlopen(monkeypatch, failure)

    with pytest.raises(DownloadError, match="CERTIFICATE_VERIFY_FAILED") as info:
        download("https://example.invalid/tool.tar.gz", tmp_path / "tool.tar.gz")

    assert "GE_CA_BUNDLE=<ca.pem>" in info.value.hint
    assert "GE_SSL_VERIFY=false" in info.value.hint


def test_certificate_hint_is_not_offered_when_verification_is_already_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failure = urllib.error.URLError(
        ssl.SSLCertVerificationError(18, "[SSL: CERTIFICATE_VERIFY_FAILED] expired")
    )
    _install_urlopen(monkeypatch, failure)

    with pytest.raises(DownloadError) as info:
        download("https://example.invalid/tool.tar.gz", tmp_path / "tool.tar.gz", ssl_verify=False)

    assert "GE_SSL_VERIFY" not in info.value.hint
    assert "Check your network connection" in info.value.hint


# ---------------------------------------------------------------------------
# 7. small items: _emit stream, dead helpers
# ---------------------------------------------------------------------------


def test_emit_resolves_stderr_at_call_time(
    monkeypatch: pytest.MonkeyPatch, restore_color: None
) -> None:
    configure_streams(color=False)
    fake_err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", fake_err)
    util.info("hello")
    assert fake_err.getvalue() == "i hello\n"
    explicit = io.StringIO()
    util._emit("direct", stream=explicit)
    assert explicit.getvalue() == "direct\n"
    assert fake_err.getvalue() == "i hello\n"


@pytest.mark.parametrize(
    "name",
    ["read_text", "ensure_dir", "atomic_write", "is_windows_path", "normalize_newlines", "tail"],
)
def test_dead_helpers_were_removed(name: str) -> None:
    assert not hasattr(util, name)
