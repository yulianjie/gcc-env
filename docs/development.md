# Development

## Running the tests

```console
git clone https://github.com/yulianjie/gcc-env
cd gcc-env
uv sync --dev
uv run pytest -m "not integration"
uv run ruff check src tests
uv run pytest -m integration   # network + several hundred MB
```

The integration tests create real environments (`ge-it-*`) under `~/.ge` and
remove them afterward; they also run `install.sh`/`install.ps1` end to end
against a scratch `GE_ROOT`. `GE_INTEGRATION_ROOT` exists only for them: it
points the integration tests at another root (falling back to `GE_ROOT`) and is
not read by `ge` itself.

## Project layout

```text
src/gcc_env/
├── __init__.py      # package metadata; the single source of the version
├── __main__.py      # `python -m gcc_env`
├── cli.py           # argparse CLI and manual parsers for cc/c++/run
├── config.py        # ~/.ge layout, config.toml, defaults and timeouts
├── platforms.py     # platform/arch detection; conda and uv target names
├── errors.py        # exception types with user-facing exit codes
├── util.py          # terminal output, safe extraction, downloads, file lock
├── bootstrap.py     # pinned micromamba/uv lookup, download, SHA-256 check
├── conda.py         # micromamba wrapper: isolated, --no-rc conda solve
├── uvtools.py       # uv venv + pip integration with isolated caches
├── compiler.py      # conda specs, compiler discovery, runtime link flags
├── envs.py          # env.json metadata; transactional create/remove/use
├── activation.py    # toolchain environment variables and shell snippets
├── shellinit.py     # shell hook rendering and profile install/uninstall
├── state.py         # per-shell activation snapshots and their pruning
├── runtime.py       # ELF/PE/Mach-O inspection, ge doctor
├── bundle.py        # relocatable bundling: dependency closure, RPATH rewrite
├── cmake.py         # CMake toolchain generation
├── clean.py         # ge clean: reclaim caches and orphaned interpreters
├── pack.py          # ge pack / ge import: offline bundles, manifest, archive
└── selfmanage.py    # ge update / ge uninstall: install-method detection, wheel update, removal
```

## CI/CD

The repository contains:

- `ci.yml`: unit tests on Linux/macOS/Windows and Python 3.11–3.13, lint, build,
  real toolchain integration tests on Linux and platform smoke tests on
  macOS/Windows, plus the standalone installer: on all three operating systems
  against the freshly built wheel (followed by `ge update --force` and
  `ge uninstall --purge` on that install), and inside a `debian:bookworm-slim`
  container that has no Python at all against the real latest release.
- `release.yml`: on a `v*` tag, builds an sdist and wheel, verifies the wheel,
  creates a **GitHub Release** with the artifacts, `install.sh`/`install.ps1`
  and SHA-256 checksums, smoke-tests both installers against that fresh
  release, and can optionally publish to PyPI when the `PYPI_PUBLISH`
  repository variable and `PYPI_API_TOKEN` secret are configured.

Build agents without network access follow the same split: run `ge pack` on a
connected machine or CI stage, ship the archive, and `ge import` it on the
agent; the imported environment is indistinguishable from a created one (see
[Offline environments](offline.md)).

Create a release (the version lives in `src/gcc_env/__init__.py` and is read
from there by hatchling):

```console
git tag v<version>
git push origin v<version>
```

## Limitations

- Each environment owns a full toolchain prefix; this is intentional isolation,
  not a lightweight multiplexer. Package caches are shared.
- The standalone runtime under `~/.ge/standalone` is private to `ge`:
  `ge create` still downloads the venv's CPython into `~/.ge/python`, so a
  standalone install costs one extra ~30 MB interpreter. `ge update` replaces
  the gcc-env package inside that runtime but keeps the pinned CPython it was
  installed with; run the installer again to move to a newer runtime pin.
- The Python venv is optional (`--no-python`), but `ge doctor` tool checks and
  `ge toolchain` CMake/Ninja convenience depend on it.
- A statically linked libstdc++ is excellent for executables, but shared
  libraries and plugin boundaries may require `shared`/`bundle` instead.
- glibc itself is still a system dependency on Linux. The 2.17 sysroot gives
  broad compatibility, but it cannot make a binary work on a machine older than
  that glibc.
- macOS GCC from conda-forge is newer than the usual Homebrew GCC versions;
  Apple's Clang remains the platform default for Apple-specific frameworks.
- `ge pack` bundles are platform-specific, a Linux bundle needs glibc 2.17 or
  newer on the target machine, and an imported venv lacks the pip, setuptools
  and wheel seed packages (see [Offline environments](offline.md)).
