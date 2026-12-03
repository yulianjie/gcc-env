# Installation

`ge` is a Python package, so it installs like any other — but Python is only
needed to *run* it, never to install it. Pick whichever fits the machine:

- [Standalone installer](#standalone-installer-no-python-required) — no Python
  required; one `curl` or PowerShell one-liner.
- [uv, pipx or pip](#with-uv-pipx-or-pip-python-311) — when Python 3.11+ is
  already on the machine.
- [Updating and uninstalling](#updating-and-uninstalling) — `ge update` and
  `ge uninstall` work the same whichever way `ge` was installed.

## Requirements

- **No Python of your own** is needed with the standalone installer: it brings
  a pinned CPython 3.12 from python-build-standalone and only needs `sh` plus
  `curl` or `wget` on Linux/macOS, or PowerShell 5.1+ with `tar.exe`
  (Windows 10 1803+) on Windows. Installing through pip, uv, or pipx instead
  needs Python **3.11+** to run `ge` itself.
- Network access for the first bootstrap: **conda-forge** (the GCC toolchain),
  **micro.mamba.pm** (the micromamba release), **GitHub** (uv releases, the
  standalone installer's CPython and wheel, and — when uv has to download one —
  CPython builds), and **pypi.org** (the `pip` seed and build tools such as
  cmake/ninja). A machine without it can be set up from a `ge pack` archive
  made elsewhere: `ge import` needs no network at all (see
  [Offline environments](offline.md)).
- ~1 GB disk space per toolchain (shared package caches reduce this)

`ge` uses the first **micromamba** and **uv** it finds: the `GE_MICROMAMBA`/
`GE_UV` variables, then a private copy in `~/.ge/bin`, then `PATH`. Only when
none of these provides the tool does it download the pinned release into
`~/.ge/bin`. You do not need conda, Mamba, or a system GCC installed.

## Standalone installer (no Python required)

Like uv's own installer, this one is self-contained: it downloads a **pinned**
CPython from [python-build-standalone](https://github.com/astral-sh/python-build-standalone)
(the same builds uv uses) and the gcc-env wheel from the latest GitHub
Release, verifies both against SHA-256 digests before anything is extracted,
and installs everything under `~/.ge/standalone` with a launcher in
`~/.local/bin`:

```console
# Linux / macOS / WSL
curl -fsSL https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.sh | sh

# Windows, PowerShell 5.1 or later
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.ps1 | iex"
```

Then open a new shell and run:

```console
ge --version
ge setup
```

Both scripts are also attached to every release and covered by its
`SHA256SUMS`, so a mirror can serve them from
`https://github.com/yulianjie/gcc-env/releases/download/v<version>/` instead
of `main`.

Running the installer again upgrades in place (a runtime of the same pin is
reused, older ones are removed); `ge update` does the same without the script
(see [Updating and uninstalling](#updating-and-uninstalling)). The installer
takes no arguments (it is piped into `sh`/`iex`), so it is configured through
environment variables:

- `GE_VERSION` — the release to install: `latest` (default), `0.5.1`, or `v0.5.1`.
- `GE_INSTALL_DIR` — where the launcher goes (`~/.local/bin`, or `$XDG_BIN_HOME`).
- `GE_STANDALONE_DIR` — where the runtime lives (`$GE_ROOT/standalone`).
- `GE_WHEEL` — install this local wheel instead of downloading one.
- `GE_WHEEL_URL` + `GE_WHEEL_SHA256` — fetch the wheel from a mirror. An
  override without its checksum is refused before any network access, exactly
  like the bootstrap downloads below.
- `GE_PYTHON_ARCHIVE` — use a local python-build-standalone `install_only` archive.
- `GE_PYTHON_URL` + `GE_PYTHON_SHA256` — fetch CPython from a mirror.
- `GE_ALLOW_INSECURE_BOOTSTRAP_URL` — `1` allows non-`https://` override URLs
  (isolated networks only).
- `GE_SSL_VERIFY` — `false` skips TLS certificate verification for every
  download (mirrors behind self-signed certificates; isolated networks only).
- `GE_CA_BUNDLE` — trust this PEM bundle instead of the system store.
- `GE_FORCE` — `1` replaces a `ge` launcher that this installer did not create
  (for example one from `uv tool install`).

Local files are trusted as they are; the matching `*_SHA256` variable checks
them when set. Archives are cached in `~/.ge/cache/downloads`, which
`ge clean --downloads` empties. The launcher runs the runtime in Python's
isolated mode (`-I` on Unix, a `python._pth` file on Windows), so a stray
`PYTHONHOME`/`PYTHONPATH` — from `uv run`, an activated conda environment, an
embedded-Python application — cannot break `ge`.

## With uv, pipx, or pip (Python 3.11+)

Install as a standalone uv tool (recommended when uv is already on the machine):

```console
uv tool install gcc-env
```

Until the package is on PyPI, install directly from GitHub:

```console
uv tool install "git+https://github.com/yulianjie/gcc-env"
```

Or from a release wheel:

```console
uv tool install ./gcc_env-<version>-py3-none-any.whl
```

Verify:

```console
ge --version
ge bootstrap
```

## Updating and uninstalling

`ge` manages its own installation, whichever of the ways above brought it
onto the machine. It works out how it was installed from where the running
`ge` lives, so the same two commands work everywhere:

```console
ge update              # upgrade gcc-env itself to the latest GitHub Release
ge update --check      # only report; exit status 1 when a release is available
ge update 0.3.3        # install (or downgrade to) that release
ge uninstall           # remove the launcher, the package and the shell hook
ge uninstall --purge   # ... and every environment, cache and config.toml
```

- A **standalone** install is updated like the installer does it: the
  release's `SHA256SUMS` names the wheel and its digest, the wheel is
  downloaded (or taken from `~/.ge/cache/downloads` when the digest matches),
  verified, and installed into the private runtime with its pip. The
  `GE_WHEEL`, `GE_WHEEL_URL` and `GE_WHEEL_SHA256` variables steer this
  exactly as they steer the installer (a local wheel, a mirror). Nothing
  else under `~/.ge` is touched, and the pinned CPython runtime stays.
- **uv tool**, **pipx** and **pip** installs are handed to the tool that owns
  them: `uv tool upgrade gcc-env` (or `uv tool install --force gcc-env==X`
  for a specific release), `pipx upgrade gcc-env` and `python -m pip install
  --upgrade gcc-env`. The latest version is looked up first, so an
  up-to-date installation runs no package manager at all; if the lookup
  fails (no GitHub access, say) the package manager still gets to try.
- `ge update` never touches environments or configuration, and the shell
  hook in your profiles needs no change after an update (it asks `ge
  shell-init` for the current code at every shell start). Running `ge`
  processes keep the previous version until they exit.
- `ge uninstall` asks for confirmation (`--yes` for scripts; a
  non-interactive session without it is an error, exit 2). It removes the
  `gcc-env` block from every profile `ge shell-init --install` edits (or
  only from `--profile PATH`, for a hook installed into a custom profile),
  then the program itself. Environments, caches and `config.toml` under
  `~/.ge` are kept unless `--purge` is given; `--purge` deletes only what
  `ge` created there (a `GE_ROOT` that holds other files keeps them, and a
  micromamba root configured outside `GE_ROOT` is never removed). Restart
  open shells afterwards: they still carry the `ge()` shell function.
- Windows keeps the files of a running program locked, so a standalone
  `ge` cannot delete its own interpreter or launcher while it runs;
  `ge uninstall` hands those to a PowerShell that removes them about two
  seconds after `ge` exits and says so.

## Bootstrap downloads are pinned and verified

When `ge` does have to download an engine, it fetches a **pinned** release —
uv 0.13.10 and micromamba 2.10.0 by default — and verifies the archive against
a SHA-256 digest before anything is extracted into `~/.ge/bin`; a truncated or
tampered download is deleted. To use a mirror or another release, set
`GE_UV_URL` and/or `GE_UV_VERSION` (likewise `GE_MICROMAMBA_*`) **together
with** the matching `GE_UV_SHA256`/`GE_MICROMAMBA_SHA256`: an override without
a checksum is refused before any network access. Non-`https://` URLs are
refused as well unless `GE_ALLOW_INSECURE_BOOTSTRAP_URL=1` (isolated networks
only). TLS certificates are verified on every HTTPS request `ge` makes or
delegates — its own downloads, uv's PyPI and managed-Python downloads and
micromamba's conda-forge downloads; a mirror behind a self-signed certificate
is served by `GE_CA_BUNDLE` or `GE_SSL_VERIFY=false` (see
[Self-signed certificates](configuration.md#self-signed-certificates-intranets-and-tls-inspecting-proxies)).
`ge config` shows the effective pins, checksums, and overrides.
