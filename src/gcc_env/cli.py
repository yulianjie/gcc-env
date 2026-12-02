"""Command-line interface for gcc-env (`ge`)."""

from __future__ import annotations

import argparse
import functools
import json
import os
import shlex
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

from . import __version__
from .activation import activation_script, deactivation_script, prompt_label, shell_environment
from .bootstrap import Bootstrap
from .bundle import bundle as bundle_binary
from .clean import Cleaner, CleanResult
from .cmake import render_toolchain, write_toolchain
from .compiler import build_command
from .config import Config
from .envs import Environment, EnvManager, validate_env_name
from .errors import GeError, UsageError
from .pack import import_bundle, pack
from .platforms import KNOWN_SUBDIRS
from .runtime import doctor as run_doctor
from .selfmanage import SOURCE, detect_install_method
from .selfmanage import uninstall as uninstall_self
from .selfmanage import update as update_self
from .shellinit import install_all as install_shell_hook
from .shellinit import render as render_shell_hook
from .shellinit import uninstall_all as uninstall_shell_hook
from .state import current_session, ensure_session, pop_state, save_snapshot
from .util import (
    configure_streams,
    confirm,
    detect_shell,
    error,
    format_bytes,
    header,
    hint,
    info,
    mark_fail,
    mark_ok,
    mark_warn,
    print_table,
    run_inherit,
    shell_basename,
    step,
    success,
    warn,
    which,
)

DESCRIPTION = """\
gcc-env (ge) manages isolated GCC/C++ toolchains on Linux, macOS and Windows.

It installs compilers from conda-forge with micromamba, creates a Python
virtual environment with uv for build tooling (cmake, ninja, ...), provides
one-command switching plus portable-runtime helpers for libstdc++, and packs
whole toolchains into archives that other machines import without network access.
"""

EXAMPLES = """\
examples:
  ge setup                         bootstrap uv + micromamba and create "default"
  ge shell-init --install          enable direct activation in this shell
  ge create gcc13 --gcc 13.3.0     create a specific GCC environment
  ge activate gcc13                activate it (after shell-init)
  c++ --version                    bare compiler now uses the environment
  ge status                        show shell/global activation
  ge deactivate                    restore the shell environment
  ge use gcc13                     make it the current environment
  ge shell                         open a shell with CC/CXX configured
  ge c++ -- -std=c++20 main.cpp -o app
  eval "$(ge activate gcc13)"      fallback without the shell hook
  ge doctor                        check libstdc++/glibc portability
  ge bundle ./app --dest ./dist   copy runtime libraries for shipping
  ge pack --platform linux-64     download a Linux toolchain archive for offline use
  ge import gcc-14-linux-64.tar.gz  install such an archive without network access
  ge update                        upgrade gcc-env itself (any install method)
  ge uninstall --purge             remove gcc-env, its shell hook and ~/.ge

Commands may be abbreviated to any unambiguous prefix: 'ge a gcc13' is
'ge activate gcc13', 'ge cl' is 'ge clean'.  A full command or alias always
wins ('ge shell' is never 'shell-init'); 'ge c' is ambiguous and names the
candidates.

Run 'ge <command> --help' for command-specific help.
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ge",
        description=DESCRIPTION,
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"gcc-env {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("setup", help="bootstrap tools and create the default environment")
    p.add_argument("--name", default="default")
    p.add_argument("--gcc")
    p.add_argument("--sysroot")
    p.add_argument("--python")
    p.add_argument("--no-python", action="store_true")
    p.add_argument("--tools")
    p.add_argument("--runtime", choices=["static", "shared", "bundle"])
    p.add_argument("--recreate", action="store_true", help="recreate an existing default env")

    p = sub.add_parser("bootstrap", help="locate, download, and verify micromamba and uv")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("create", help="create a GCC environment")
    p.add_argument("name", nargs="?", help="environment name (default: gcc-<version>)")
    p.add_argument("--gcc", help="GCC version: 14, 14.3, 14.3.0, or latest")
    p.add_argument("--sysroot", help="Linux sysroot/glibc target, e.g. 2.17 (default 2.17)")
    p.add_argument("--python", help="Python version for the uv venv (default from config)")
    p.add_argument("--no-python", action="store_true", help="do not create a uv venv")
    p.add_argument("--tools", help="comma-separated uv tools (default: cmake,ninja)")
    p.add_argument("--runtime", choices=["static", "shared", "bundle"])
    p.add_argument("--use", action="store_true", help="make the new environment current")
    p.add_argument("--force", action="store_true", help="recreate an existing environment")

    p = sub.add_parser("list", aliases=["ls"], help="list environments")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("info", help="show environment details")
    p.add_argument("name", nargs="?")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("use", aliases=["switch"], help="select the current environment")
    p.add_argument("name")

    p = sub.add_parser("current", help="print the current environment name")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("status", help="show shell and global activation state")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("remove", aliases=["rm"], help="delete an environment")
    p.add_argument("name")
    p.add_argument("--yes", "-y", action="store_true", help="do not ask for confirmation")

    p = sub.add_parser(
        "clean",
        help="reclaim disk space from caches and orphaned Python interpreters",
        description=(
            "Reclaim disk space under GE_ROOT without touching installed "
            "environments: cached bootstrap archives, the uv cache, conda packages "
            "no environment references any more, and uv-managed Python "
            "interpreters that no environment's venv uses."
        ),
    )
    p.add_argument(
        "--downloads",
        action="store_true",
        help="delete cached bootstrap archives (cache/downloads)",
    )
    p.add_argument("--uv", action="store_true", help="prune the uv cache (uv cache clean)")
    p.add_argument(
        "--pkgs",
        action="store_true",
        help="delete unused conda packages and tarballs (micromamba clean --all)",
    )
    p.add_argument(
        "--python",
        action="store_true",
        help="delete uv-managed interpreters no environment venv references",
    )
    p.add_argument("--all", action="store_true", help="clean everything listed above")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="only show what would be removed; delete nothing, run no external command",
    )

    p = sub.add_parser("shell", help="open a shell with the toolchain activated")
    p.add_argument("name", nargs="?")
    p.add_argument("--shell", help="shell executable or bash/zsh/fish/pwsh/cmd")
    p.add_argument("--rc", action="store_true", help="load the shell's normal startup files")
    p.add_argument("--quiet", action="store_true")

    p = sub.add_parser(
        "run",
        help="run a command inside an environment (use '--' before the command)",
        add_help=False,
    )

    p = sub.add_parser("activate", help="activate an environment in the current shell")
    p.add_argument("name", nargs="?")
    p.add_argument(
        "--shell",
        default="auto",
        help="bash, zsh, fish, powershell, cmd, or auto (default)",
    )
    p.add_argument(
        "--session",
        action="store_true",
        help="activate only this shell; do not auto-activate new shells",
    )
    p.add_argument(
        "--auto",
        action="store_true",
        help=argparse.SUPPRESS,  # internal: used by the shell hook for auto-activation
    )
    p.add_argument(
        "--print-code",
        action="store_true",
        help="print shell code even when the shell hook is not active",
    )

    p = sub.add_parser("deactivate", help="restore the shell environment before activation")
    p.add_argument(
        "--shell",
        default="auto",
        help="bash, zsh, fish, powershell, cmd, or auto (default)",
    )
    p.add_argument(
        "--session",
        action="store_true",
        help="keep the global activation enabled for new shells",
    )
    p.add_argument(
        "--print-code",
        action="store_true",
        help="print shell code even when the shell hook is not active",
    )

    p = sub.add_parser(
        "shell-init",
        help="print or install the shell hook that makes 'ge activate' work directly",
    )
    p.add_argument(
        "--shell",
        default="auto",
        help="bash, zsh, fish, powershell, or auto (default)",
    )
    p.add_argument(
        "--install",
        action="store_true",
        help="append a managed block to the shell profile",
    )
    p.add_argument("--uninstall", action="store_true", help="remove the managed profile block")
    p.add_argument("--profile", type=Path, help="override the profile path")

    p = sub.add_parser(
        "doctor",
        help="check compiler, libstdc++, and glibc portability",
        description=(
            "Compile and inspect a C++ probe (or an existing binary) to verify "
            "the compiler, glibc target, libstdc++ symbol versions, and RPATH."
        ),
    )
    p.add_argument("name", nargs="?")
    p.add_argument("--binary", type=Path, help="inspect an existing binary instead of a probe")
    p.add_argument("--target-glibc", help="target glibc version, e.g. 2.17")
    p.add_argument("--runtime", choices=["static", "shared", "bundle"])
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("bundle", help="copy a binary and its GCC runtime into a portable directory")
    p.add_argument("binary", type=Path)
    p.add_argument(
        "--dest",
        type=Path,
        help=(
            "destination directory; must be a dedicated directory "
            "(--force replaces only bin/ and lib/)"
        ),
    )
    p.add_argument("--env", help="environment that built the binary")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("toolchain", help="write or print a CMake toolchain file")
    p.add_argument("name", nargs="?")
    p.add_argument("--output", type=Path)
    p.add_argument("--print", dest="print_only", action="store_true")
    p.add_argument("--runtime", choices=["static", "shared", "bundle"])

    p = sub.add_parser(
        "pack",
        help="download a toolchain into one archive for offline import (ge import)",
        description=(
            "Resolve and download every conda package of a toolchain -- for this "
            "machine or, with --platform, for another one -- together with the "
            "Python interpreter, the tool wheels and the micromamba/uv engines, "
            "into a single archive that 'ge import' installs without network "
            "access. Nothing is installed or extracted on this machine. With "
            "NAME, an installed environment is packed from its own lock."
        ),
    )
    p.add_argument(
        "env",
        nargs="?",
        metavar="NAME",
        help="installed environment to pack as-is (default: resolve a new one from --gcc)",
    )
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        help="archive to write (default: ./<name>-<platform>.tar.gz; .zip selects zip)",
    )
    p.add_argument(
        "--platform",
        help="target conda subdir: " + ", ".join(KNOWN_SUBDIRS) + " (default: this machine)",
    )
    p.add_argument(
        "--name", help="environment name recorded in the bundle (default: gcc-<version>)"
    )
    p.add_argument("--gcc", help="GCC version for a new environment: 14, 14.3, 14.3.0, or latest")
    p.add_argument("--sysroot", help="Linux sysroot/glibc target, e.g. 2.17 (default 2.17)")
    p.add_argument("--python", help="Python version to bundle (default from config)")
    p.add_argument(
        "--no-python",
        action="store_true",
        help="do not bundle a Python interpreter or tool wheels",
    )
    p.add_argument(
        "--tools", help="comma-separated tools whose wheels are bundled (default: cmake,ninja)"
    )
    p.add_argument("--runtime", choices=["static", "shared", "bundle"])
    p.add_argument(
        "--no-engines",
        action="store_true",
        help="do not bundle the micromamba and uv archives for the target platform",
    )
    p.add_argument("--force", action="store_true", help="overwrite an existing output archive")

    p = sub.add_parser(
        "import",
        aliases=["unpack"],
        help="install an environment from a 'ge pack' archive without network access",
        description=(
            "Verify a bundle written by 'ge pack', install the micromamba and uv "
            "it carries when this machine has neither, build the conda prefix "
            "offline from the packaged archives and create the Python venv from "
            "the bundled interpreter and wheels. The bundle's platform must "
            "match this machine."
        ),
    )
    p.add_argument(
        "archive", type=Path, help="archive written by 'ge pack' (or an extracted bundle directory)"
    )
    p.add_argument("--name", help="install under this name instead of the bundle's")
    p.add_argument(
        "--no-python",
        action="store_true",
        help="skip the Python venv even if the bundle carries one",
    )
    p.add_argument("--use", action="store_true", help="make the imported environment current")
    p.add_argument(
        "--force", action="store_true", help="replace an existing environment of that name"
    )

    p = sub.add_parser("config", help="show effective configuration")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("version", help="print the gcc-env version")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser(
        "update",
        aliases=["upgrade"],
        help="update gcc-env itself to the latest release",
        description=(
            "Update gcc-env in place, whichever way it was installed. A "
            "standalone install (install.sh / install.ps1) downloads the "
            "release wheel named by the release's SHA256SUMS, verifies the "
            "digest and installs it into the private runtime; uv tool, pipx "
            "and pip installs are upgraded through the tool that owns them. "
            "Environments and configuration under GE_ROOT are never touched."
        ),
    )
    p.add_argument(
        "version",
        nargs="?",
        metavar="VERSION",
        help="install that release instead of the latest one (0.3.3 or v0.3.3)",
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="only report whether another release is available; install nothing "
        "(exit status 1 when one is)",
    )
    p.add_argument("--force", action="store_true", help="reinstall even if it is installed")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser(
        "uninstall",
        help="remove gcc-env itself and its shell integration",
        description=(
            "Remove the gcc-env program (launcher and package or runtime, "
            "whichever install method put it there) and the shell hook from "
            "every profile. Environments, caches and config.toml under "
            "GE_ROOT are kept unless --purge is given."
        ),
    )
    p.add_argument("--yes", "-y", action="store_true", help="do not ask for confirmation")
    p.add_argument(
        "--purge",
        action="store_true",
        help="also delete every environment, cache and config.toml under GE_ROOT",
    )
    p.add_argument(
        "--profile",
        type=Path,
        help="remove the shell hook only from this profile (default: every default profile)",
    )

    # Compiler subcommands are handled by a small dedicated parser in
    # _compiler_command(); these entries exist for discovery in --help.
    for name, help_text in (
        ("cc", "compile C with the selected environment"),
        ("c++", "compile C++ with the selected environment"),
        ("gcc", "alias for 'ge cc'"),
        ("g++", "alias for 'ge c++'"),
    ):
        p = sub.add_parser(name, help=help_text, add_help=False)

    return parser


@functools.cache
def _command_names() -> dict[str, str]:
    """Map every word ``ge`` accepts as a command to that command's canonical name.

    ``add_parser(name, aliases=[...])`` registers one subparser object under
    every alias, so names that share a parser object are the same command and
    the first of them (``list``, not ``ls``) is the canonical one.  Deriving the
    table from ``build_parser()`` keeps it from drifting.
    """
    sub = next(
        action
        for action in build_parser()._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    canonical_of: dict[int, str] = {}
    names: dict[str, str] = {}
    for name, command in sub.choices.items():
        names[name] = canonical_of.setdefault(id(command), name)
    return names


def _expand_abbreviation(argv: list[str]) -> list[str]:
    """Replace an unambiguous command abbreviation in *argv* by the full command.

    ``ge a gcc13`` becomes ``ge activate gcc13`` and ``ge cl`` becomes
    ``ge clean``.  A complete command or alias always wins, so ``ge shell`` is
    never read as ``shell-init``.  A prefix shared by several commands is
    ambiguous and reported; an unknown word is left for argparse to reject.
    Only the command position is examined.
    """
    if not argv:
        return argv
    token = argv[0]
    if token.startswith("-"):
        return argv
    names = _command_names()
    if token in names:
        return argv
    matches = sorted({canonical for name, canonical in names.items() if name.startswith(token)})
    if not matches:
        return argv
    if len(matches) > 1:
        raise UsageError(
            f"ambiguous command '{token}': " + ", ".join(matches),
            hint="Type more of the command name; 'ge --help' lists every command.",
        )
    return [matches[0], *argv[1:]]


def _parse_tools(value: str | None) -> tuple[str, ...] | None:
    if value is None:
        return None
    tools = tuple(part.strip() for part in value.replace(" ", ",").split(",") if part.strip())
    return tools


def _config_from_env() -> Config:
    return Config.load()


def _manager() -> EnvManager:
    return EnvManager(_config_from_env())


def _resolve(manager: EnvManager, name: str | None) -> Environment:
    return manager.load(name) if name else manager.current()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_setup(args, config: Config, manager: EnvManager) -> int:
    boot = Bootstrap(config)
    boot.ensure()
    name = validate_env_name(args.name)
    if manager.env_root(name).exists() and not args.recreate:
        manager.load(name)
        manager.use(name)
        info(f"environment {name} already exists; selected it")
        return 0
    manager.create(
        name,
        gcc=args.gcc,
        sysroot=args.sysroot if args.sysroot is not None else ...,
        python=args.python,
        tools=_parse_tools(args.tools),
        runtime=args.runtime,
        with_python=not args.no_python,
        use=True,
        force=args.recreate,
    )
    return 0


def cmd_bootstrap(args, config: Config, manager: EnvManager) -> int:
    boot = Bootstrap(config)
    boot.ensure()
    versions = boot.versions()
    mamba = boot.micromamba()
    uv = boot.uv()
    if args.json:
        print(json.dumps({"config": config.as_dict(), "versions": versions}, indent=2))
    else:
        header("gcc-env bootstrap")
        print(f"root        : {config.root}")
        print(f"platform    : {config.platform.label} ({config.platform.conda_subdir})")
        print(f"micromamba  : {mamba}")
        print(f"uv          : {uv}")
        print(f"versions    : {versions['uv']}, {versions['micromamba']}")
        print(f"channels    : {', '.join(config.channels)}")
        print(f"config file : {config.config_path}")
    return 0


def cmd_create(args, config: Config, manager: EnvManager) -> int:
    manager.create(
        args.name,
        gcc=args.gcc,
        sysroot=args.sysroot if args.sysroot is not None else ...,
        python=args.python,
        tools=_parse_tools(args.tools),
        runtime=args.runtime,
        with_python=not args.no_python,
        use=args.use,
        force=args.force,
    )
    return 0


def cmd_list(args, config: Config, manager: EnvManager) -> int:
    envs = manager.list()
    try:
        current_name = manager.current().name
    except GeError:
        current_name = None
    if args.json:
        print(
            json.dumps(
                {
                    "root": str(config.root),
                    "current": current_name,
                    "environments": [env.to_json() for env in envs],
                },
                indent=2,
            )
        )
        return 0
    if not envs:
        info(f"no environments under {config.envs_dir}")
        hint("Run 'ge setup' to create the default GCC environment.")
        return 0
    header(f"gcc-env environments ({config.root})")
    rows = []
    for env in envs:
        rows.append(
            [
                env.name,
                env.gcc_version,
                env.gcc_target,
                env.sysroot_version or "-",
                env.python_version or "-",
                env.runtime,
                "*" if env.name == current_name else "",
            ]
        )
    print_table(
        ["NAME", "GCC", "TARGET", "GLIBC", "PYTHON", "RUNTIME", "CUR"],
        rows,
    )
    return 0


def _details(env: Environment) -> dict:
    return {
        "name": env.name,
        "path": str(env.root),
        "platform": env.meta.get("platform"),
        "gcc": {
            "requested": env.requested_gcc,
            "version": env.gcc_version,
            "target": env.gcc_target,
            "cc": str(env.cc),
            "cxx": str(env.cxx),
            "sysroot": str(env.sysroot) if env.sysroot else None,
        },
        "runtime": env.runtime,
        "python": {
            "enabled": env.python_enabled,
            "version": env.python_version,
            "venv": str(env.venv_dir) if env.python_enabled else None,
            "tools": env.tools,
        },
        "conda": {
            "prefix": str(env.conda_prefix),
            "packages": env.packages,
        },
        "created_at": env.meta.get("created_at"),
        "activate": (
            "Invoke-Expression ((ge activate "
            f"{env.name} --shell powershell) -join [Environment]::NewLine)"
            if env.config.platform.is_windows
            else f'eval "$(ge activate {env.name})"'
        ),
        "toolchain_file": str(env.root / "ge-toolchain.cmake"),
    }


def cmd_info(args, config: Config, manager: EnvManager) -> int:
    env = _resolve(manager, args.name)
    details = _details(env)
    if args.json:
        print(json.dumps(details, indent=2))
        return 0
    header(f"environment {env.name}")
    print(f"path        : {env.root}")
    print(f"platform    : {env.meta.get('platform')}")
    print(f"gcc         : {env.gcc_version}  (requested {env.requested_gcc})")
    print(f"target      : {env.gcc_target}")
    print(f"cc          : {env.cc}")
    print(f"c++         : {env.cxx}")
    if env.config.platform.is_linux:
        print(f"sysroot     : {env.sysroot or '-'}  (glibc target {env.sysroot_version or '-'})")
    else:
        print(f"sysroot     : {env.sysroot or '-'}")
    print(f"runtime     : {env.runtime}")
    if env.python_enabled:
        print(f"python      : {env.python_version or 'unknown'} ({env.venv_dir})")
        print(f"tools       : {', '.join(env.tools) or '-'}")
    else:
        print("python      : disabled")
    gcc_packages = {
        name: version
        for name, version in env.packages.items()
        if name.startswith(("gcc", "gxx", "sysroot", "binutils", "libstdcxx"))
    }
    if gcc_packages:
        print("conda       : " + ", ".join(f"{k}={v}" for k, v in sorted(gcc_packages.items())))
    print()
    print(f"activate    : {details['activate']}")
    print(f"cmake       : ge toolchain {env.name}")
    print(f"doctor      : ge doctor {env.name}")
    return 0


def cmd_use(args, config: Config, manager: EnvManager) -> int:
    manager.use(args.name)
    return 0


def cmd_current(args, config: Config, manager: EnvManager) -> int:
    env = manager.current()
    if args.json:
        print(json.dumps(env.to_json(), indent=2))
    else:
        print(env.name)
    return 0


def cmd_status(args, config: Config, manager: EnvManager) -> int:
    shell_env = os.environ.get("GE_ENV") or None
    global_env = manager.active_name()
    try:
        current = manager.current().name
    except GeError:
        current = None
    data = {
        "shell_environment": shell_env,
        "global_activation": global_env,
        "current_default": current,
        "ge_root": str(config.root),
    }
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    header("gcc-env status")
    print(f"shell environment : {shell_env or 'none'}")
    print(f"global activation : {global_env or 'disabled'}")
    print(f"current default   : {current or 'none'}")
    if shell_env:
        print(f"prompt            : ({shell_env})")
    return 0


def cmd_remove(args, config: Config, manager: EnvManager) -> int:
    manager.remove(args.name, yes=args.yes)
    # The prefix was a tree of hard links into mamba/pkgs; the space is still taken.
    hint("cached packages kept; run 'ge clean --pkgs' to reclaim space")
    return 0


def _locate_tool(config: Config, tool: str) -> Path | None:
    """Find uv/micromamba without downloading anything; None (and a warning) when absent."""
    try:
        return getattr(Bootstrap(config), tool)(install=False)
    except GeError as exc:
        warn(f"{tool} is not available ({exc.message}); skipping")
        return None


_CLEAN_HINT = "Pass --downloads, --uv, --pkgs, --python, or --all."


def _report_clean(label: str, result: CleanResult, *, dry_run: bool) -> None:
    """One summary line per category; the Cleaner itself prints per-item details."""
    parts: list[str] = []
    if result.removed:
        verb = "would remove" if dry_run else "removed"
        parts.append(f"{verb} {len(result.removed)} item(s) ({format_bytes(result.bytes_freed)})")
    for summary in result.commands:
        parts.append(f"{'would run' if dry_run else 'ran'} {summary}")
    info(f"{label}: {'; '.join(parts)}" if parts else f"{label}: nothing to remove")


def cmd_clean(args, config: Config, manager: EnvManager) -> int:
    wants_pkgs = args.all or args.pkgs
    wants_uv = args.all or args.uv
    if not (wants_pkgs or wants_uv or args.downloads or args.python):
        raise UsageError("nothing to clean was selected", hint=_CLEAN_HINT)
    # Only the tools a selected step needs are looked up (never downloaded).
    cleaner = Cleaner(
        config,
        micromamba=_locate_tool(config, "micromamba") if wants_pkgs else None,
        uv=_locate_tool(config, "uv") if wants_uv else None,
        dry_run=args.dry_run,
    )
    steps = (
        ("downloads", args.all or args.downloads, cleaner.downloads),
        ("uv cache", wants_uv, cleaner.uv_cache),
        ("package cache", wants_pkgs, cleaner.pkgs),
        ("python interpreters", args.all or args.python, cleaner.python),
    )
    if args.dry_run:
        info("dry run: nothing will be removed and no external command will run")
    items = commands = bytes_freed = 0
    for label, selected, action in steps:
        if not selected:
            continue
        step(f"cleaning {label}")
        result = action()
        _report_clean(label, result, dry_run=args.dry_run)
        items += len(result.removed)
        commands += len(result.commands)
        bytes_freed += result.bytes_freed
    if not items and not commands:
        success("nothing to clean")
        return 0
    clauses: list[str] = []
    if items:
        verb = "would remove" if args.dry_run else "removed"
        clauses.append(f"{verb} {items} item(s) ({format_bytes(bytes_freed)})")
    if commands:
        verb = "would run" if args.dry_run else "ran"
        clauses.append(f"{verb} {commands} cache command(s)")
    message = "; ".join(clauses)
    if args.dry_run:
        success(f"dry run: {message}; nothing was changed")
    else:
        success(message)
    return 0


def cmd_activate(args, config: Config, manager: EnvManager) -> int:
    shell = args.shell
    if shell == "auto":
        shell = detect_shell()

    if args.auto:
        if os.environ.get("GE_ACTIVE"):
            return 0
        if args.name:
            raise UsageError("--auto does not accept an environment name")
        name = manager.active_name()
        if not name:
            return 0
        env = manager.load(name)
    else:
        if not os.environ.get("GE_SHELL") and sys.stdout.isatty() and not args.print_code:
            _print_hook_hint(shell, "activate")
            return 1
        env = _resolve(manager, args.name)

    env.ensure_shims()
    session = ensure_session()
    save_snapshot(config, session, env.name)
    if not args.auto and not args.session:
        manager.set_active(env.name)
    script = activation_script(env, shell=shell, session=session)
    sys.stdout.write(script)
    if not args.auto:
        if args.session:
            success(f"activated {env.name} (GCC {env.gcc_version}) for this shell only")
        else:
            success(
                f"activated {env.name} (GCC {env.gcc_version}); new shells will auto-activate it"
            )
    return 0


def _print_hook_hint(shell: str, action: str) -> None:
    hint(
        f"This shell has no gcc-env hook, so gcc-env cannot modify it. '{action}' was not applied."
    )
    if shell in {"powershell", "pwsh"}:
        hint(
            "Enable it now: Invoke-Expression ((ge shell-init --shell powershell) "
            "-join [Environment]::NewLine)"
        )
        hint("Then run 'ge activate gcc13' again. For future shells: ge shell-init --install.")
    elif shell in {"bash", "zsh"}:
        hint(f'Enable it now: eval "$(ge shell-init --shell {shell})"')
        hint("For future shells: ge shell-init --install.")
    elif shell == "fish":
        hint("Enable it now: ge shell-init --shell fish | source")
        hint("For future shells: ge shell-init --install.")
    elif shell in {"cmd", "cmd.exe"}:
        # cmd.exe cannot host a shell function, so 'shell-init --install' would
        # only fail; point the user at the manual, workable path instead.
        hint("cmd.exe does not support automatic activation (no shell hook).")
        hint("Activate manually instead:")
        hint(f"  ge {action} --shell cmd --print-code > ge-{action}.cmd")
        hint(f"  ge-{action}.cmd")
        hint("Or inline: for /f \"tokens=*\" %i in ('ge activate NAME --print-code') do %i")
        hint("For automatic activation, use PowerShell instead of cmd.exe.")
    else:
        hint("Install the shell hook with: ge shell-init --install")


def cmd_deactivate(args, config: Config, manager: EnvManager) -> int:
    shell = args.shell
    if shell == "auto":
        shell = detect_shell()

    if not os.environ.get("GE_SHELL") and sys.stdout.isatty() and not args.print_code:
        _print_hook_hint(shell, "deactivate")
        return 1

    session = current_session()
    state = pop_state(config, session)
    if not args.session:
        manager.clear_active()
    if state is None:
        info("no active gcc-env environment")
        return 0
    sys.stdout.write(deactivation_script(state["env"], shell=shell))
    if not args.session:
        success(f"deactivated {state['environment']}; global activation disabled")
    else:
        success(f"deactivated {state['environment']} for this shell only")
    return 0


def cmd_shell_init(args, config: Config, manager: EnvManager) -> int:
    shell = args.shell
    if shell == "auto":
        shell = detect_shell()
    if args.install and args.uninstall:
        raise UsageError("--install and --uninstall are mutually exclusive")
    if args.install or args.uninstall:
        if args.uninstall:
            destinations = uninstall_shell_hook(shell, args.profile)
            for destination in destinations:
                info(f"removed gcc-env shell integration from {destination}")
        else:
            destinations = install_shell_hook(shell, args.profile)
            for destination in destinations:
                success(f"installed gcc-env shell integration in {destination}")
            info("Restart the shell (or dot-source the profile) to enable 'ge activate'.")
            if shell == "powershell":
                info(
                    "For the current PowerShell session, run: "
                    "Invoke-Expression ((ge shell-init --shell powershell) "
                    "-join [Environment]::NewLine)"
                )
        for destination in destinations:
            print(destination)
        return 0
    sys.stdout.write(render_shell_hook(shell))
    return 0


def _shell_command(shell: str | None, *, rc: bool) -> list[str]:
    if shell is None:
        if os.name == "nt":
            for candidate in ("pwsh", "powershell", "cmd"):
                found = which(candidate)
                if found:
                    return _shell_argv(str(found), rc=rc)
            raise UsageError("no PowerShell or cmd executable was found")
        shell = os.environ.get("SHELL") or "/bin/bash"

    if os.sep in shell or (os.altsep and os.altsep in shell) or Path(shell).suffix == ".exe":
        path = Path(shell)
        if not path.exists():
            raise UsageError(f"shell not found: {shell}")
        return _shell_argv(str(path), rc=rc)

    names = {
        "bash": ["bash"],
        "zsh": ["zsh"],
        "fish": ["fish"],
        "sh": ["sh"],
        "pwsh": ["pwsh"],
        "powershell": ["powershell"],
        "cmd": ["cmd"],
        "cmd.exe": ["cmd"],
    }
    if shell not in names:
        found = which(shell)
        if not found:
            raise UsageError(f"unsupported shell: {shell}")
        return _shell_argv(str(found), rc=rc)
    found = which(names[shell][0])
    if not found:
        raise UsageError(f"shell not found on PATH: {shell}")
    return _shell_argv(str(found), rc=rc)


def _shell_argv(executable: str, *, rc: bool) -> list[str]:
    base = shell_basename(executable)
    if base == "bash" and not rc:
        return [executable, "--noprofile", "--norc", "-i"]
    if base == "zsh" and not rc:
        return [executable, "-f", "-i"]
    if base == "fish" and not rc:
        return [executable, "--no-config", "-i"]
    if base in {"pwsh", "powershell"} and not rc:
        return [executable, "-NoLogo", "-NoProfile"]
    if base in {"cmd", "cmd.exe"}:
        return [executable, "/K"]
    return [executable]


def cmd_shell(args, config: Config, manager: EnvManager) -> int:
    env = _resolve(manager, args.name)
    env.ensure_shims()
    command = _shell_command(args.shell, rc=args.rc)
    env_vars = shell_environment(env)
    if not args.quiet:
        header(f"gcc-env shell: {env.name}")
        info(prompt_label(env))
        info(f"CC={env.cc}")
        info("type 'exit' to leave the activated shell")
        print()
    return run_inherit(command, env=env_vars)


def cmd_doctor(args, config: Config, manager: EnvManager) -> int:
    env = _resolve(manager, args.name)
    result = run_doctor(
        env,
        binary=args.binary,
        target_glibc=args.target_glibc,
        runtime=args.runtime,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        header(f"ge doctor: {env.name}")
        for check in result["checks"]:
            status = check["status"]
            marker = {"ok": mark_ok(), "warn": mark_warn(), "error": mark_fail()}.get(status, "-")
            print(f"{marker:>4}  {check['message']}")
            if check.get("hint"):
                print(f"      {check['hint']}")
        print()
        if result["ok"]:
            success(
                f"doctor passed with {result['warnings']} warning(s)"
                if result["warnings"]
                else "doctor passed"
            )
        else:
            error(f"doctor found {result['errors']} error(s), {result['warnings']} warning(s)")
    return 0 if result["ok"] else 1


def cmd_bundle(args, config: Config, manager: EnvManager) -> int:
    env = manager.load(args.env) if args.env else manager.current()
    destination = bundle_binary(env, args.binary, args.dest, force=args.force)
    if not sys.stdout.isatty():
        print(destination)
    return 0


def cmd_toolchain(args, config: Config, manager: EnvManager) -> int:
    env = _resolve(manager, args.name)
    if args.print_only:
        sys.stdout.write(render_toolchain(env, runtime=args.runtime))
        return 0
    destination = write_toolchain(env, args.output, runtime=args.runtime)
    success(f"wrote {destination}")
    info(f"cmake -S . -B build -DCMAKE_TOOLCHAIN_FILE={destination}")
    print(destination)
    return 0


def cmd_pack(args, config: Config, manager: EnvManager) -> int:
    destination = pack(
        config,
        manager,
        name=args.env,
        output=args.output,
        platform=args.platform,
        bundle_name=args.name,
        gcc=args.gcc,
        sysroot=args.sysroot if args.sysroot is not None else ...,
        python=args.python,
        tools=_parse_tools(args.tools),
        runtime=args.runtime,
        with_python=not args.no_python,
        with_engines=not args.no_engines,
        force=args.force,
    )
    if not sys.stdout.isatty():
        print(destination)
    return 0


def cmd_import(args, config: Config, manager: EnvManager) -> int:
    env = import_bundle(
        config,
        manager,
        args.archive,
        name=args.name,
        with_python=not args.no_python,
        use=args.use,
        force=args.force,
    )
    if not sys.stdout.isatty():
        print(env.name)
    return 0


def _short_sha256(value: str | None) -> str:
    return value[:12] if value else "unpinned"


# Every variable ge reads, in the order the README documents them.  The test
# suite compares this with bootstrap._OVERRIDE_VARS so the two cannot drift.
_CONFIG_ENV_VARS = (
    "GE_ROOT",
    "GE_GCC",
    "GE_SYSROOT",
    "GE_PYTHON",
    "GE_RUNTIME",
    "GE_CONDA_CHANNELS",
    "GE_MAMBA_ROOT",
    "GE_UV",
    "GE_MICROMAMBA",
    "GE_UV_URL",
    "GE_MICROMAMBA_URL",
    "GE_UV_VERSION",
    "GE_MICROMAMBA_VERSION",
    "GE_UV_SHA256",
    "GE_MICROMAMBA_SHA256",
    "GE_ALLOW_INSECURE_BOOTSTRAP_URL",
    "GE_SSL_VERIFY",
    "GE_CA_BUNDLE",
    "GE_DOWNLOAD_TIMEOUT",
    "GE_SOLVE_TIMEOUT",
    "GE_VENV_TIMEOUT",
    "NO_COLOR",
    "GE_NO_COLOR",
)


def cmd_config(args, config: Config, manager: EnvManager) -> int:
    data = config.as_dict()
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    header("gcc-env configuration")
    print(f"root             : {data['root']}")
    print(
        f"platform         : {data['platform']['system']} "
        f"{data['platform']['machine']} ({data['platform']['conda_subdir']})"
    )
    defaults = data["defaults"]
    print(f"default gcc      : {defaults['gcc']}")
    print(f"default sysroot  : {defaults['sysroot']}")
    print(f"default python   : {defaults['python']}")
    print(f"default runtime  : {defaults['runtime']}")
    print(f"default tools    : {', '.join(defaults['tools'])}")
    print(f"conda channels   : {', '.join(data['channels'])}")
    print(f"mamba root       : {data['mamba_root']}")
    print(f"config file      : {data['config_file']}")
    print(f"download timeout : {data['download_timeout']:g} s")
    print(f"solve timeout    : {data['solve_timeout']:g} s")
    print(f"venv timeout     : {data['venv_timeout']:g} s")
    print(f"tls verify       : {'on' if data['ssl_verify'] else 'off (insecure)'}")
    print(f"ca bundle        : {data['ca_bundle'] or '-'}")
    print()
    bootstrap = data["bootstrap"]
    uv_sha = _short_sha256(bootstrap["uv_sha256"])
    mamba_sha = _short_sha256(bootstrap["micromamba_sha256"])
    print("bootstrap:")
    print(f"  uv              : {bootstrap['uv_version']}  (sha256 {uv_sha})")
    print(f"  micromamba      : {bootstrap['micromamba_version']}  (sha256 {mamba_sha})")
    overrides = bootstrap["overrides"]
    if overrides:
        print("  overrides       :")
        for name, value in overrides.items():
            print(f"    {name}={value}")
    else:
        print("  overrides       : none")
    print()
    print("Environment variables:")
    listing = textwrap.wrap(
        ", ".join(_CONFIG_ENV_VARS) + ".",
        width=86,
        break_long_words=False,
        break_on_hyphens=False,
    )
    for line in listing:
        print(f"  {line}")
    return 0


def cmd_version(args, config: Config, manager: EnvManager) -> int:
    if args.json:
        print(json.dumps({"version": __version__, "python": sys.version.split()[0]}, indent=2))
    else:
        print(f"gcc-env {__version__}")
    return 0


def _require_installed(method) -> None:
    if method.kind == SOURCE:
        raise UsageError(
            "this ge runs from a source checkout, so there is no installation to manage",
            hint="Update or delete the checkout instead of using 'ge update'/'ge uninstall'.",
        )


def cmd_update(args, config: Config, manager: EnvManager) -> int:
    # uv is only looked up (never downloaded) to tell a uv tool install apart.
    uv = Bootstrap(config).locate("uv")
    method = detect_install_method(uv=uv)
    _require_installed(method)
    result = update_self(
        config,
        version=args.version,
        check=args.check,
        force=args.force,
        method=method,
        uv=uv,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    elif args.check:
        if result["update_available"]:
            command = f"ge update {args.version}" if args.version else "ge update"
            hint(f"Run '{command}' to install it.")
    else:
        installed = result.get("installed")
        current = result["current"]
        if installed and installed != current:
            success(f"updated gcc-env {current} -> {installed}")
        elif installed:
            success(f"reinstalled gcc-env {installed}")
        else:
            success(f"gcc-env {current} is installed")
        hint("Running ge processes keep the previous version until they exit.")
    return 1 if args.check and result["update_available"] else 0


def cmd_uninstall(args, config: Config, manager: EnvManager) -> int:
    uv = Bootstrap(config).locate("uv")
    method = detect_install_method(uv=uv)
    _require_installed(method)
    if not args.yes:
        stdin = sys.stdin
        if stdin is None or not stdin.isatty():
            raise UsageError(
                "refusing to uninstall gcc-env in a non-interactive session",
                hint="Pass --yes to skip the confirmation.",
            )
        prompt = (
            f"Uninstall gcc-env {__version__} ({method.label}) and remove its shell integration?"
        )
        if args.purge:
            count = len(manager.list())
            plural = "s" if count != 1 else ""
            prompt = (
                f"Uninstall gcc-env {__version__} ({method.label}), remove its shell "
                f"integration, and delete {count} environment{plural}, every cache and "
                f"config.toml under {config.root}?"
            )
        if not confirm(prompt):
            info("cancelled")
            return 0
    result = uninstall_self(config, purge=args.purge, profile=args.profile, method=method, uv=uv)
    success(f"uninstalled gcc-env {__version__} ({method.label})")
    for note in result["kept"]:
        info(note)
    if result["leftover"]:
        info(
            f"left behind in {config.root} (not created by gcc-env): "
            + ", ".join(result["leftover"])
        )
    if not args.purge and config.root.is_dir():
        hint(
            f"environments and caches under {config.root} were kept; "
            "delete that directory by hand to reclaim the space"
        )
    if result["profiles"]:
        hint("open shells keep their ge() shell function until they are restarted")
    return 0


# ---------------------------------------------------------------------------
# Manual parsers for compiler and run commands
# ---------------------------------------------------------------------------

# Compiler aliases that select the C++ driver (anything else selects the C one).
_CXX_KINDS = {"c++", "g++"}
_COMPILER_KINDS = {"cc", "gcc", "c++", "g++"}
_RUNTIME_MODES = ("static", "shared", "bundle")


def _compiler_help(kind: str, prog: str) -> str:
    language = "C++" if kind in _CXX_KINDS else "C"
    return f"""\
usage: {prog} [ge options] [--] <compiler arguments...>

Compile {language} with a gcc-env toolchain. Arguments after the first
compiler argument (or after --) are passed to the compiler unchanged.

ge options:
  --env NAME          environment to use (default: current)
  --runtime MODE      static, shared, or bundle (default: environment policy)
  --print-command     print the full command without executing it
  -h, --help          show this help

examples:
  {prog} -- -std=c++20 main.cpp -o app
  {prog} --env gcc13 -- -O2 -c main.cpp
"""


def _validate_runtime(runtime: str) -> None:
    if runtime not in _RUNTIME_MODES:
        raise UsageError(
            f"invalid runtime policy {runtime!r}",
            hint="Use static, shared, or bundle.",
        )


def _compiler_command(kind: str, tokens: list[str]) -> int:
    prog = f"ge {kind}"
    env_name: str | None = None
    runtime: str | None = None
    print_command = False
    if any(token in {"-h", "--help"} for token in tokens[:1]):
        print(_compiler_help(kind, prog))
        return 0
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if token in {"--env", "-e"}:
            if index + 1 >= len(tokens):
                raise UsageError("--env needs a value")
            env_name = tokens[index + 1]
            index += 2
            continue
        if token.startswith("--env="):
            env_name = token.split("=", 1)[1]
            index += 1
            continue
        if token == "--runtime":
            if index + 1 >= len(tokens):
                raise UsageError("--runtime needs a value")
            runtime = tokens[index + 1]
            index += 2
            _validate_runtime(runtime)
            continue
        if token.startswith("--runtime="):
            runtime = token.split("=", 1)[1]
            index += 1
            _validate_runtime(runtime)
            continue
        if token == "--print-command":
            print_command = True
            index += 1
            continue
        break
    compiler_args = tokens[index:]
    if not compiler_args:
        raise UsageError("no compiler arguments given", hint=f"Try '{prog} --help'.")

    manager = _manager()
    env = _resolve(manager, env_name)
    command = build_command(
        env,
        language="c++" if kind in _CXX_KINDS else "c",
        args=compiler_args,
        runtime=runtime,
    )
    if print_command:
        print(shlex.join(command))
        return 0
    return run_inherit(command, env=shell_environment(env))


def _run_help() -> str:
    return """\
usage: ge run [NAME] [--] <command> [args...]

Run a command with CC, CXX, PATH, and the runtime library path configured.
Without NAME, the current environment is used.

examples:
  ge run -- gcc --version
  ge run gcc13 -- cmake --version
  ge run --env gcc14 -- python -c "print(1)"
"""


def _run_command_manual(tokens: list[str]) -> int:
    if tokens and tokens[0] in {"-h", "--help"}:
        print(_run_help())
        return 0
    env_name: str | None = None
    if tokens and tokens[0] in {"--env", "-e"}:
        if len(tokens) < 2:
            raise UsageError("--env needs a value")
        env_name = tokens[1]
        tokens = tokens[2:]
    elif tokens and tokens[0].startswith("--env="):
        env_name = tokens[0].split("=", 1)[1]
        tokens = tokens[1:]
    elif tokens and not tokens[0].startswith("-") and "--" in tokens:
        # `ge run NAME -- cmd ...`: the first word names the environment.
        env_name = tokens[0]
        tokens = tokens[tokens.index("--") + 1 :]
    elif tokens and not tokens[0].startswith("-"):
        # No '--' separator. Treat the first word as the command (legacy form)
        # unless it is an installed environment, in which case the user most
        # likely forgot the separator and would get a confusing exit 127.
        manager = _manager()
        if _is_installed_env(manager, tokens[0]):
            raise UsageError(
                f"pass '--' before the command (found environment {tokens[0]!r})",
                hint=f"Use 'ge run {tokens[0]} -- {shlex.join(tokens[1:])}'.",
            )

    # A single leading '--' (after any options) separates ge's arguments from
    # the command; everything after it is passed through verbatim.
    if tokens and tokens[0] == "--":
        tokens = tokens[1:]
    if not tokens:
        raise UsageError("no command given", hint=_run_help().splitlines()[0])

    manager = _manager()
    env = _resolve(manager, env_name)
    env.ensure_shims()
    return run_inherit(tokens, env=shell_environment(env))


def _is_installed_env(manager: EnvManager, name: str) -> bool:
    """Return True if *name* is an environment installed under GE_ROOT."""
    try:
        validate_env_name(name)
    except GeError:
        return False
    return manager.env_root(name).is_dir()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _report(exc: GeError) -> int:
    """Print a user-facing error and return its process exit code."""
    error(exc.message)
    if exc.hint:
        hint(exc.hint)
    return exc.exit_code


def _run(action: Callable[[], int]) -> int:
    """Execute *action* and translate expected failures into exit codes.

    Every entry point (compiler aliases, ``ge run``, and the argparse dispatch)
    shares this so that ``GeError``, ``OSError`` (e.g. an unwritable ``~/.ge``
    or a full disk), ``KeyboardInterrupt`` and a closed stdout are reported as
    a single-line message instead of a traceback.
    """
    try:
        return action()
    except GeError as exc:
        return _report(exc)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
    except OSError as exc:
        error(f"{type(exc).__name__}: {exc}")
        return 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    configure_streams()
    return _run(lambda: _dispatch(argv))


def _dispatch(argv: list[str]) -> int:
    """Expand the command abbreviation, then route *argv* (no program name)."""
    argv = _expand_abbreviation(argv)
    if argv and argv[0] in _COMPILER_KINDS:
        kind, tokens = argv[0], argv[1:]
        return _compiler_command(kind, tokens)
    if argv and argv[0] == "run":
        return _run_command_manual(argv[1:])

    parser = build_parser()
    args = parser.parse_args(argv)
    dispatch = {
        "setup": cmd_setup,
        "bootstrap": cmd_bootstrap,
        "create": cmd_create,
        "list": cmd_list,
        "ls": cmd_list,
        "info": cmd_info,
        "use": cmd_use,
        "switch": cmd_use,
        "current": cmd_current,
        "status": cmd_status,
        "remove": cmd_remove,
        "rm": cmd_remove,
        "clean": cmd_clean,
        "shell": cmd_shell,
        "activate": cmd_activate,
        "deactivate": cmd_deactivate,
        "shell-init": cmd_shell_init,
        "doctor": cmd_doctor,
        "bundle": cmd_bundle,
        "toolchain": cmd_toolchain,
        "pack": cmd_pack,
        "import": cmd_import,
        "unpack": cmd_import,
        "config": cmd_config,
        "version": cmd_version,
        "update": cmd_update,
        "upgrade": cmd_update,
        "uninstall": cmd_uninstall,
    }
    handler = dispatch.get(args.command)
    if handler is None:
        raise UsageError(f"unknown command: {args.command}")
    config = Config.load()
    manager = EnvManager(config)
    return handler(args, config, manager)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
