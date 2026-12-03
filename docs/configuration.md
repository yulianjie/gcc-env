# Configuration

`ge` reads optional defaults from `~/.ge/config.toml`, which every `GE_*`
environment variable overrides. `ge config` shows the effective values.

## `config.toml`

All timeouts are in seconds:

```toml
[defaults]
gcc = "14"
sysroot = "2.17"     # Linux only; "none" to use the default sysroot
python = "3.12"
runtime = "static"   # static | shared | bundle
tools = ["cmake", "ninja"]
channels = ["conda-forge"]
mamba_root = "~/.ge/mamba"  # default: <GE_ROOT>/mamba
download_timeout = 60   # bootstrap downloads (GE_DOWNLOAD_TIMEOUT)
solve_timeout = 3600    # conda solve; `ge create` holds the lock meanwhile (GE_SOLVE_TIMEOUT)
venv_timeout = 900      # each uv venv / uv pip install step (GE_VENV_TIMEOUT)
ssl_verify = true       # false skips TLS certificate verification (GE_SSL_VERIFY)
```

## Environment variables

Common environment variables (they override `config.toml`):

| Variable | Meaning |
| --- | --- |
| `GE_ROOT` | Data directory (default `~/.ge`). |
| `GE_GCC`, `GE_SYSROOT`, `GE_PYTHON`, `GE_RUNTIME` | Override defaults. |
| `GE_CONDA_CHANNELS` | Comma-separated channel URLs; useful for mirrors. |
| `GE_MAMBA_ROOT` | micromamba root/cache directory. |
| `GE_DOWNLOAD_TIMEOUT` | Timeout in seconds for bootstrap downloads (default 60). |
| `GE_SOLVE_TIMEOUT` | Timeout in seconds for the conda solve (default 3600). |
| `GE_VENV_TIMEOUT` | Timeout in seconds for each uv venv / `uv pip install` step (default 900). |
| `GE_UV`, `GE_MICROMAMBA` | Use specific external binaries; skips the `~/.ge/bin`/`PATH` lookup. |
| `GE_UV_URL`, `GE_MICROMAMBA_URL` | Override bootstrap download URLs; require the matching `*_SHA256`. |
| `GE_UV_VERSION`, `GE_MICROMAMBA_VERSION` | Override the pinned bootstrap version; requires the matching `*_SHA256`. |
| `GE_UV_SHA256`, `GE_MICROMAMBA_SHA256` | Expected SHA-256 of the bootstrap archive (64 hex digits; a `sha256:` prefix is accepted). |
| `GE_ALLOW_INSECURE_BOOTSTRAP_URL` | `1` allows non-`https://` bootstrap URLs (isolated networks only). |
| `GE_SSL_VERIFY` | `false` disables TLS certificate verification for ge, uv and micromamba (isolated networks only; also `[defaults].ssl_verify`). |
| `GE_CA_BUNDLE` | PEM bundle trusted instead of the system store for every HTTPS request (also `[defaults].ca_bundle`). |
| `GE_WHEEL` | Standalone installs: `ge update` installs this local wheel instead of downloading the latest release (checked against `GE_WHEEL_SHA256` when set); the installers accept it too. |
| `GE_WHEEL_URL`, `GE_WHEEL_SHA256` | Standalone installs: fetch the wheel for `ge update` (or the installer) from this mirror URL; the URL requires the matching `GE_WHEEL_SHA256`. |
| `GE_NO_AUTO_ACTIVATE` | Set to `1` in a shell to skip global auto-activation there. |
| `GE_PROMPT_MODIFIER` | Exported by `ge activate` as `"(name) "` for prompt frameworks (see [Global activation and prompts](how-it-works.md#global-activation-and-prompts)); unset by `ge deactivate`. |
| `NO_COLOR` / `GE_NO_COLOR` | Disable ANSI colors. |

`GE_ENV`, `GE_GCC_VERSION`, `GE_ACTIVE`, `GE_SHELL` and `GE_SESSION` are set
by `ge` and the shell hook rather than by you, and need no configuration:
`GE_ENV`/`GE_GCC_VERSION` name the active environment and compiler,
`GE_ACTIVE=1` marks an activated shell (a non-exported shell variable in POSIX
shells), `GE_SHELL` names the shell dialect — injected per call by the hook, or
set manually to override detection for `ge activate`/`ge deactivate`/`ge
shell-init` — and `GE_SESSION` identifies the shell's snapshot under
`~/.ge/state/`: the shell's pid, injected for the call only and never exported,
in hook mode; an exported uuid in the `eval` fallback.

## Using a conda mirror

`ge` passes channels explicitly and uses `--no-rc`, and it strips every
`CONDA_*`/`MAMBA_*` variable (`CONDA_SUBDIR`, `CONDA_SOLVER`, `CONDA_OVERRIDE_*`,
...) from the solver's environment, so neither a user `.condarc` nor an
activated conda shell can silently change the solve. Point it at a mirror
explicitly:

```console
GE_CONDA_CHANNELS="https://mirrors.example.edu/conda-forge,conda-forge" ge create gcc13
```

## Self-signed certificates (intranets and TLS-inspecting proxies)

Every HTTPS request `ge` makes or delegates verifies the server's certificate:
its own bootstrap downloads, the PyPI metadata, wheels, interpreter and engine
archives that `ge pack` fetches, uv's PyPI and managed-Python downloads,
micromamba's conda-forge downloads, and the standalone installers. On a network
whose proxy or mirror presents a self-signed or privately issued certificate,
either trust the issuer — the preferred fix, since everything stays verified:

```console
GE_CA_BUNDLE=/etc/corp-ca/ca-bundle.pem ge setup
```

or, on an isolated network only, skip verification altogether:

```console
GE_SSL_VERIFY=false ge setup
```

Both apply to uv and micromamba automatically: `ge` exports `UV_INSECURE_HOST=*`
or `SSL_CERT_FILE` for uv and `MAMBA_SSL_VERIFY=false` or the bundle path for
micromamba, which `--no-rc` does not silence. They persist in `config.toml`
(`ca_bundle = "/etc/corp-ca/ca-bundle.pem"`, `ssl_verify = false`) for `ge`,
the installers read the same variables, and `ge config` prints the policy under
`tls verify` / `ca bundle`. A warning is printed whenever verification is off.
The pinned SHA-256 digests still protect the bootstrap archives when TLS is not
verified; only the identity of the server is then unproven. The bundle is the
whole trust store for ge, uv, micromamba, curl and wget, so include public roots
in it if the machine also reaches PyPI or conda-forge directly (the Windows
installer adds it to the system store instead). Note that uv never consults the
operating system's trust store by default (`UV_SYSTEM_CERTS=true` opts in), so a
CA installed there is not enough for `uv pip install`.
