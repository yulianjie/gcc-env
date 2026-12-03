# Commands

Every `ge` command, with the options worth knowing. Use `ge COMMAND --help`
for the full list.

| Command | Description |
| --- | --- |
| `ge setup` | Bootstrap micromamba/uv, create and select the default environment (`--name`, `--gcc`, `--sysroot`, `--python`, `--no-python`, `--tools`, `--runtime`, `--recreate`). |
| `ge bootstrap` | Locate, download and verify micromamba and uv only (`--json`). |
| `ge create [NAME]` | Create an environment (`--gcc`, `--sysroot`, `--python`, `--no-python`, `--tools`, `--runtime`, `--use`, `--force`). |
| `ge list` / `ge ls` | List environments and show the current one (`--json`). |
| `ge info [NAME]` | Show compiler paths, versions, sysroot, Python, and conda packages (`--json`). |
| `ge use NAME` / `ge switch` | Select the default environment for new commands. |
| `ge current` | Print the current environment name (`--json`). |
| `ge status` | Show shell activation, global activation, current default, and prompt state (`--json`). |
| `ge remove NAME` / `ge rm` | Delete an environment. Asks for confirmation; `--yes`/`-y` for scripts. Non-interactive without `--yes` is an error (exit 2), never a silent cancel. |
| `ge clean` | Reclaim disk space from caches and orphaned Python interpreters; installed environments are never touched (`--downloads`, `--uv`, `--pkgs`, `--python`, `--all`, `--dry-run`). |
| `ge shell [NAME]` | Spawn a clean interactive shell with the toolchain activated (`--shell`, `--rc`, `--quiet`). |
| `ge run [NAME] -- CMD` | Run one command with `CC`, `CXX`, `PATH`, and runtime paths set. |
| `ge activate [NAME]` | Activate in the current shell and enable global auto-activation (`--session` for this shell only; `--shell`, `--print-code`). |
| `ge deactivate` | Restore the shell and disable global auto-activation (`--session` keeps it enabled; `--shell`, `--print-code`). |
| `ge shell-init` | Print the shell hook; `--install`/`--uninstall` manage the profile block (`--shell`, `--profile`). |
| `ge cc` / `ge c++` | Invoke the environment C/C++ compiler with the runtime policy applied (`ge gcc`/`ge g++` are aliases). |
| `ge doctor [NAME]` | Check compiler, glibc target, libstdc++, RPATH, and uv tools (`--binary`, `--target-glibc`, `--runtime`, `--json`). |
| `ge bundle BINARY` | Copy a binary plus the required GCC runtime into a relocatable folder (`--dest`, `--env`, `--force`). |
| `ge pack [NAME]` | Download a whole toolchain into one archive for offline import: the conda packages for this machine or `--platform`, the Python interpreter, tool wheels and micromamba/uv; nothing is installed here (`-o`, `--platform`, `--gcc`, `--sysroot`, `--python`, `--no-python`, `--tools`, `--runtime`, `--name`, `--no-engines`, `--force`). |
| `ge import FILE` / `ge unpack FILE` | Install a `ge pack` archive without network access: verifies every file, installs the bundled micromamba/uv when missing, builds the conda prefix offline and creates the venv from the bundled interpreter (`--name`, `--no-python`, `--use`, `--force`). |
| `ge toolchain [NAME]` | Write a CMake toolchain file (`--output`, `--print` for stdout, `--runtime`). |
| `ge config` | Show effective defaults, timeouts, bootstrap pins/overrides, channels, and paths (`--json`). |
| `ge version` | Print the gcc-env version (`--json`). |
| `ge update [VERSION]` / `ge upgrade` | Update gcc-env itself through whichever way it was installed: a standalone install downloads the verified release wheel into its runtime, uv tool/pipx/pip installs go through their package manager; environments are never touched (`--check` only reports and exits 1 when a release is available, `--force` reinstalls, `--json`). |
| `ge uninstall` | Remove gcc-env itself and its shell hook from every profile (or only `--profile PATH`); environments and caches under `GE_ROOT` are kept unless `--purge` deletes them (`--yes` skips the confirmation). |

Any command may be abbreviated to a prefix that identifies exactly one command:
`ge a gcc13` is `ge activate gcc13`, `ge cl` is `ge clean`, and `ge unp` is
`ge import`. A full name or alias always wins (`ge shell` is never `shell-init`),
and a prefix shared by several commands is refused as ambiguous with the list of
candidates (`ge c` names `cc`, `c++`, `clean`, `config`, `create` and `current`).

A few options deserve a note:

- `ge shell` starts bash/zsh/fish without their startup files by default;
  `--rc` loads them, `--shell` picks the executable (`bash`, `zsh`, `fish`,
  `sh`, `pwsh`, `powershell`, `cmd`, or a path), and `--quiet` skips the banner.
- `ge activate`/`ge deactivate` refuse to print code to an interactive terminal
  without the hook; `--print-code` prints it anyway (`--shell` selects the
  dialect). `ge shell-init --profile PATH` overrides the profile file that
  `--install`/`--uninstall` edit.
- `ge doctor --runtime` and `ge toolchain --runtime` override the environment's
  policy for the probe/toolchain file; `ge toolchain --output PATH` selects
  the destination instead of `~/.ge/envs/NAME/ge-toolchain.cmake`.
- `ge bundle --force` replaces only `bin/` and `lib/` inside an existing
  destination and leaves every other file there untouched. The destination is
  refused when it is — or contains — your home directory, the current
  directory, a filesystem root, the gcc-env root, an environment directory, or
  the directory holding the binary.
- `ge clean` removes what `ge` keeps on purpose; at least one selector is
  required: `--downloads` deletes `~/.ge/cache/downloads/*`, `--uv` runs
  `uv cache clean`, `--pkgs` runs `micromamba clean --all --yes` (which is why
  `ge remove` suggests it), `--python` deletes interpreters under
  `~/.ge/python/` that no `envs/*/venv/pyvenv.cfg` references any more,
  `--all` does all of them, and `--dry-run` only lists what would go.
- `ge pack` downloads for the *target* platform without installing anything
  here (`ge pack NAME` packs an installed environment from its own lock), and
  `ge import` installs the result on a machine without network access; see
  [Offline environments](offline.md).
