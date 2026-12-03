# How it works

## The `~/.ge` layout

```text
~/.ge/
├── bin/                 # private micromamba and uv (downloaded only if not found)
├── cache/
│   ├── downloads/       # bootstrap archives for uv and micromamba
│   └── uv/              # uv cache
├── python/              # uv-managed Python interpreters
├── standalone/          # private CPython + gcc-env written by install.sh / install.ps1
├── mamba/               # micromamba root prefix and package cache
├── envs/
│   └── gcc13/
│       ├── conda/       # conda-forge GCC, binutils, sysroot, patchelf
│       ├── venv/        # uv venv with cmake/ninja (per toolchain)
│       ├── bin/         # c/cc/gcc/c++/g++ shims for bare compiler names
│       ├── ge-toolchain.cmake  # written by `ge toolchain`
│       └── env.json     # exact resolved versions, paths, and the explicit conda lock
├── state/               # per-shell activation snapshots for ge deactivate
├── active               # name of the globally auto-activated environment
├── current              # name of the selected environment
├── .lock                # mutex held by commands that mutate ~/.ge
└── config.toml          # optional defaults
```

## What `ge create` does

1. It locates micromamba (`GE_MICROMAMBA`, `~/.ge/bin`, `PATH`, or one pinned
   download) and runs a conda solve against **conda-forge** with an explicit
   toolchain package, for example on Linux:

    ```text
    gcc_linux-64=13.3.0  gxx_linux-64=13.3.0
    sysroot_linux-64=2.17  patchelf
    ```

   The solved prefix is recorded in `env.json` (`conda.packages` and the
   reproducible `micromamba list --explicit` lock in `conda.explicit`).

2. It discovers the actual compiler executables from the prefix (including the
   target-prefixed names used by conda-forge).

3. It runs `uv venv --seed --python 3.12` in `venv/` and
   `uv pip install cmake ninja` for build tooling. Use `--no-python` if you only
   need the compiler.

## Activation

Activation reconstructs a minimal, clean environment: it prepends the
environment's shim directory, venv, and toolchain `bin` directories, exports
`CC`/`CXX`/`AR`/`LD`/..., sets `CMAKE_PREFIX_PATH` and
`CONDA_BUILD_SYSROOT`, and prepends the toolchain `lib` directory to the runtime
loader path. It deliberately does **not** import conda-build's default
`-march=nocona`/`-O2` flags, so your project's flags remain yours.

The shim directory contains `c`, `cc`, `gcc`, `c++`, and `g++` wrappers that
delegate to `ge cc` / `ge c++`, so the bare compiler names respect the same
runtime policy. `ge shell-init --install` is what lets `ge activate`/`ge deactivate`
change the parent shell; without it, use `eval "$(ge activate ...)"`. After
activation, `c`, `cc`, `gcc`, `c++`, and `g++` are available directly (no `ge`
prefix).

Note that `cc -v` (and `c++ -v`) is GCC's verbose diagnostic flag and prints a
large configuration dump by design. Use `cc --version` for a one-line version.

## Global activation and prompts

`ge activate NAME` writes `~/.ge/active` and updates the current shell. The
installed shell hook auto-activates that environment in new shells, and
`(NAME)` is prepended to the prompt. `ge deactivate` clears both the current
shell state and `~/.ge/active`. For a purely local activation:

```console
ge activate gcc13 --session
ge deactivate --session
```

Set `GE_NO_AUTO_ACTIVATE=1` in a shell to skip global auto-activation for that
shell.

The `(NAME)` prefix is a plain `PS1` prepend, so prompt frameworks that rebuild
their prompt themselves (starship, powerlevel10k, ...) do not see it. For those,
`ge activate` exports `GE_PROMPT_MODIFIER` — `"(gcc13) "` with a trailing space,
unset again by `ge deactivate`:

```toml
# starship.toml
[env_var.GE_PROMPT_MODIFIER]
format = "[$env_value]($style)"
style = "bold green"
```

```console
# bash: a custom PS1 that reads it at prompt time
PS1='${GE_PROMPT_MODIFIER}\u@\h:\w\$ '
```

Without the shell hook (the `eval` fallback) nothing re-injects the session
id, so `ge activate` exports `GE_SESSION` (a uuid) instead; its snapshot under
`~/.ge/state/` is reclaimed by the 7-day expiry.

## Why micromamba *and* uv?

They solve different problems. conda-forge supplies the native GCC toolchain,
binutils, sysroot, and runtime libraries; uv supplies isolated Python tooling
and Python interpreters. Using uv alone cannot install native conda packages,
and using conda alone would duplicate a Python environment per compiler without
uv's speed and lockfile ecosystem. `ge` composes them.

## CMake projects

`ge toolchain` writes a CMake toolchain file with the compiler paths, static
runtime flags, prefix paths, and a relative install RPATH for bundle builds:

```console
ge toolchain gcc13
# ~/.ge/envs/gcc13/ge-toolchain.cmake

ge run gcc13 -- cmake -S . -B build \
  -DCMAKE_TOOLCHAIN_FILE=$HOME/.ge/envs/gcc13/ge-toolchain.cmake
ge run gcc13 -- cmake --build build
```

The environment's venv provides `cmake` and `ninja`, so no system CMake is
required. The static flags go into `CMAKE_EXE_LINKER_FLAGS_INIT` and
`CMAKE_MODULE_LINKER_FLAGS_INIT`; `CMAKE_SHARED_LINKER_FLAGS_INIT` stays empty
for the same reason `-shared` targets get no static runtime (see
[Runtime and portability](runtime.md)).
