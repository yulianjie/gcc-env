# gcc-env (`ge`)

[English](README.md) | [简体中文](README.zh-CN.md)

[![CI](https://github.com/yulianjie/gcc-env/actions/workflows/ci.yml/badge.svg)](https://github.com/yulianjie/gcc-env/actions/workflows/ci.yml)
[![Release](https://github.com/yulianjie/gcc-env/actions/workflows/release.yml/badge.svg)](https://github.com/yulianjie/gcc-env/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Any GCC version on Linux, macOS or Windows — installed with one command,
isolated per version, and building binaries that run on other machines.**

`ge` is a cross-platform GCC/C++ toolchain manager built on conda-forge and uv.
It installs complete GCC toolchains into isolated prefixes under `~/.ge`, gives
each one a uv-managed Python build environment (CMake, Ninja, …), and makes
switching compilers a one-liner. It also takes care of the infamous
`libstdc++.so.6: version 'GLIBCXX_3.4.xx' not found` deployment problem.

```console
$ ge setup
$ ge create gcc13 --gcc 13.3.0 --use
$ ge c++ -- -std=c++20 main.cpp -o app
$ ge doctor
   ✓  compiled a C++20 filesystem/format probe
   ✓  maximum GLIBC symbol: GLIBC_2.17
   ✓  no libstdc++.so.6 dependency (static runtime); portable across ...
ok doctor passed
```

Works natively on **Linux**, **macOS** and **Windows** (MinGW-w64), and inside
**WSL** like any other Linux distribution.

## Highlights

| | |
| --- | --- |
| 🧰 **Any GCC, side by side** | GCC 13, 14, 15 … each lives in its own prefix under `~/.ge/envs/<name>` with a private CMake/Ninja venv. Nothing is installed system-wide; no conda, Mamba or system compiler is needed. |
| 📦 **Binaries that run elsewhere** | `ge c++` links the C++ runtime statically by default, `ge doctor` reads a binary's `GLIBC_*`/`GLIBCXX_*`/`CXXABI_*` requirements and says exactly what will break on the target, and `ge bundle` produces a relocatable folder with `libstdc++` next to your app. |
| 🕰️ **New compiler, old distros** | Linux toolchains target glibc **2.17** through a conda-forge sysroot by default, so even GCC 15 builds binaries that run on old distributions. |
| 🔄 **Switch like a virtualenv** | `ge activate gcc13` — new shells start in `(gcc13)` with bare `c`, `cc`, `gcc`, `c++` and `g++` on `PATH`. |
| ✈️ **Offline and cross-platform** | `ge pack` downloads a whole toolchain — for this machine or, with `--platform`, for another OS — into one archive; `ge import` installs it on an air-gapped machine with no network at all. |
| 🔐 **Pinned and verified** | micromamba and uv are fetched as pinned releases and verified against SHA-256 digests before anything is extracted. `ge config` shows every effective pin. |

## Installation

### Standalone installer — no Python required

```console
# Linux / macOS / WSL
curl -fsSL https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.sh | sh

# Windows, PowerShell 5.1 or later
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/yulianjie/gcc-env/main/install.ps1 | iex"
```

Open a new shell and run `ge --version`.

### With uv, pipx or pip (Python 3.11+)

```console
uv tool install gcc-env
```

Until the package is on PyPI: `uv tool install "git+https://github.com/yulianjie/gcc-env"`.

The first `ge setup` needs network access (conda-forge, PyPI, GitHub) and about
1 GB of disk per toolchain. Mirrors, self-signed certificates, offline installs,
updating and uninstalling are covered in the [installation guide](docs/installation.md).

## Quick start

```console
ge setup                         # bootstrap micromamba/uv, create the default toolchain (GCC 14; 15 on macOS)
ge create gcc13 --gcc 13.3.0     # a second toolchain, side by side
ge use gcc13                     # make it the default

ge c++ -- -std=c++20 main.cpp -o app
ge run gcc13 -- cmake -S . -B build
ge doctor                        # compile a probe and check it against the target glibc

ge shell-init --install          # one-time: lets `ge activate` modify the current shell
ge activate gcc13                # new prompt: (gcc13) ... bare c++/gcc are now on PATH
ge deactivate
```

## Documentation

| Guide | |
| --- | --- |
| [Installation](docs/installation.md) | Standalone installer, uv/pipx/pip, mirrors, updating and uninstalling |
| [Commands](docs/commands.md) | Every command and option |
| [How it works](docs/how-it-works.md) | The `~/.ge` layout, environments, activation, CMake |
| [Runtime and portability](docs/runtime.md) | `libstdc++` policies, `ge doctor`, `ge bundle` |
| [Configuration](docs/configuration.md) | `config.toml`, environment variables, mirrors, TLS |
| [Offline environments](docs/offline.md) | `ge pack` / `ge import` |
| [Platform notes](docs/platforms.md) | Linux, macOS, Windows |
| [Development](docs/development.md) | Contributing, CI/CD, project layout |

## License

MIT. See [LICENSE](LICENSE).
