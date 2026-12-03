# Offline environments

`ge create` needs network access on the machine that runs it: micromamba
fetches repodata and the conda packages, uv fetches the interpreter and the
wheels. `ge pack` moves all of that work to a machine that *has* network
access and produces one archive that `ge import` installs on a machine that
has none — an air-gapped server, a container build, a classroom. It also
works across operating systems, because nothing is extracted while packing: a
Windows machine can pack a Linux toolchain it could never run.

```console
# Anywhere with network access: resolve GCC 14 with the glibc 2.17 sysroot for
# Linux x86_64 and download everything (roughly 200 MB) into one archive.
ge pack --platform linux-64 --gcc 14 --sysroot 2.17
# gcc-14-linux-64.tar.gz

# Or pack an installed environment exactly as it is locked: its conda-meta
# records carry the package URLs and digests, and cached tarballs are reused.
ge pack gcc13

# On the target machine, which only needs `ge` itself:
ge import gcc-14-linux-64.tar.gz
ge use gcc-14
```

## What a bundle contains

The archive holds one directory:

```text
gcc-14-linux-64/
├── bundle.json     # manifest: platform, specs, and every file with its SHA-256
├── explicit.txt    # the micromamba explicit lock (<url>#<sha256>) for reference
├── pkgs/           # conda packages, exactly as conda-forge serves them
├── python/         # the standalone CPython build for the target platform
├── wheels/         # cmake, ninja — whatever --tools lists — for that platform
└── engines/        # micromamba and uv for the target platform
```

## Packing

`ge pack` resolves the *target* platform's toolchain with `micromamba create
--dry-run --json --platform` and downloads every package, checking it against
the SHA-256 from the solution. It asks uv which interpreter it would use for
`--python` on that platform and downloads that build; it resolves `--tools`
with `uv pip compile` for the target's wheel tags and fetches the matching
wheels from PyPI; and it adds the pinned micromamba and uv archives for the
target platform. `--platform` takes a conda subdir (`linux-64`,
`linux-aarch64`, `osx-64`, `osx-arm64`, `win-64`) and defaults to this
machine. `--gcc`, `--sysroot`, `--runtime` and `--tools` mean what they mean
for `ge create`, with the *target* platform's defaults (GCC 15 and no sysroot
on macOS, for instance). `-o` picks the archive (a `.zip` suffix writes a zip
file, a directory receives the default name) and `--name` the environment
name recorded in it; `--no-python` leaves out the interpreter and wheels,
`--no-engines` the micromamba/uv archives.

The packing machine reaches conda-forge, PyPI and GitHub with the same
settings as `ge create`: `GE_CONDA_CHANNELS` points the dry-run solve at a
conda mirror, uv's own `UV_DEFAULT_INDEX` points `uv pip compile` at a PyPI
mirror, and a proxy or mirror behind a self-signed certificate is handled by
`GE_CA_BUNDLE` / `GE_SSL_VERIFY` like every other download (see
[Self-signed certificates](configuration.md#self-signed-certificates-intranets-and-tls-inspecting-proxies)).
`ge import` needs none of these: it never opens a connection.

## Importing

`ge import` (alias `ge unpack`) needs no network access:

1. It reads `bundle.json` from the archive (an already extracted directory
   works too) and refuses a bundle packed for another platform before
   extracting anything — conda toolchains are platform-specific.
2. It extracts the archive and verifies every file against the SHA-256
   digests in `bundle.json`; a missing or damaged file stops the import
   before anything is installed.
3. It installs micromamba and uv from `engines/` into `~/.ge/bin` when the
   machine has neither, after checking them against the same pinned digests
   `ge setup` uses.
4. It builds the conda prefix with `micromamba create --offline` from the
   packaged archives, discovers the compiler and writes `env.json` exactly
   like `ge create`, explicit lock included, so the environment is
   indistinguishable from a created one.
5. It creates the venv from the bundled interpreter and installs the tools
   from the bundled wheels with `uv pip install --no-index`. The venv is not
   seeded with pip, setuptools and wheel (that would be three more
   downloads); add them with `uv pip install pip` if the machine ever gets
   network access.

`--name` installs under another name, `--no-python` skips the venv, `--use`
selects the environment, and `--force` replaces an existing one
transactionally like `ge create --force`. The imported interpreter lives in
`~/.ge/envs/NAME/python/`, so `ge remove` reclaims it with the environment.

## Limits

A Linux bundle needs a glibc system on the target (glibc 2.17 or newer, the
same floor as the pinned micromamba); Alpine and other musl systems are not
supported. The interpreter archive is the one file whose digest ge records
rather than verifies — uv does not publish it separately — so its SHA-256 in
`bundle.json` reflects what was downloaded over HTTPS at pack time and is
checked on import. Every other file is verified against the solver's or
PyPI's digest while packing and again while importing.
