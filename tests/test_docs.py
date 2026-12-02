"""Documentation consistency tests.

They keep README.md, README.zh-CN.md and pyproject.toml in step with the source,
so the drift fixed in the docs task cannot silently return:

1. Commands table vs ``cli.build_parser()``: every documented command (and
   alias) is registered and answers ``--help`` with exit 0; every command
   registered in the parser is a table row or explicitly whitelisted.
2. Environment-variable table vs the ``GE_*`` names used in ``src/gcc_env``.
3. Project layout vs the files in ``src/gcc_env/``.
4. README.zh-CN.md mirrors README.md (commands, variables, timeouts, layout,
   heading counts).
5. The version has a single source (``__init__.py``) that pyproject.toml reads
   through hatchling; README version placeholders never go stale.
6. The ``config.toml`` example parses and only uses keys ``Config.load`` reads.
7. pyproject.toml: dead ``per-file-ignores`` gone, unit timeout 120 s,
   integration tests 1800 s.
"""

from __future__ import annotations

import argparse
import dataclasses
import re
import tomllib
from pathlib import Path

import pytest

from gcc_env import __version__
from gcc_env.bootstrap import _PINNED
from gcc_env.cli import build_parser, main
from gcc_env.config import Config, Defaults

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "gcc_env"
README_EN = ROOT / "README.md"
README_ZH = ROOT / "README.zh-CN.md"
PYPROJECT = ROOT / "pyproject.toml"

BOTH_READMES = pytest.mark.parametrize(
    "readme", [README_EN, README_ZH], ids=["README.md", "README.zh-CN.md"]
)

_GE_NAME = re.compile(r"\bGE_[A-Z0-9_]+\b")
_GE_IN_BACKTICKS = re.compile(r"`(GE_[A-Z0-9_]+)`")
# First cell of a commands-table row: `` `ge list` / `ge ls` ``, `` `ge run [NAME] -- CMD` ``.
_COMMAND_ROW = re.compile(r"`ge ([a-z][a-z0-9+-]*)(?: [^`]*)?`")
_LAYOUT_ENTRY = re.compile(r"^[├└]── (\S+\.py)", re.M)

# Commands registered in the parser but documented in prose instead of a table
# row, each with the reason.  Any other registered command must be a table row.
_COMMANDS_DOCUMENTED_IN_PROSE = {
    "gcc": "alias of `ge cc`; named next to the `ge cc` / `ge c++` row",
    "g++": "alias of `ge c++`; named next to the `ge cc` / `ge c++` row",
}

# ``GE_*`` names that appear in src/ but are not environment variables anyone
# configures.  A new ``GE_*`` literal fails the variable test until it is
# documented in the Configuration section or listed here with a reason.
_GE_NAMES_THAT_ARE_NOT_ENVIRONMENT_VARIABLES = {
    # A CMake variable written into ge-toolchain.cmake (cmake.py), not an env var.
    "GE_ENV_ROOT",
    # Shell-internal bookkeeping of the generated hook/activation code: the
    # path of the ge executable inside the hook, and the shell's saved PS1.
    "GE_CLI",
    "GE_ORIG_PS1",
}


# ---------------------------------------------------------------------------
# README helpers
# ---------------------------------------------------------------------------


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _split_table_row(line: str) -> list[str]:
    """Cells of a markdown table row, or an empty list for any other line."""
    if not line.startswith("|"):
        return []
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _is_env_table_row(line: str) -> bool:
    cells = _split_table_row(line)
    return (
        bool(cells) and not cells[0].startswith("`ge ") and bool(_GE_IN_BACKTICKS.search(cells[0]))
    )


def _command_names(text: str) -> set[str]:
    """Commands and aliases named in the first cell of commands-table rows."""
    names: set[str] = set()
    for line in text.splitlines():
        cells = _split_table_row(line)
        if cells and cells[0].startswith("`ge "):
            names.update(_COMMAND_ROW.findall(cells[0]))
    return names


def _env_table_names(text: str) -> set[str]:
    names: set[str] = set()
    for line in text.splitlines():
        cells = _split_table_row(line)
        if cells and _is_env_table_row(line):
            names.update(_GE_IN_BACKTICKS.findall(cells[0]))
    return names


def _configuration_section(text: str) -> str:
    """The level-2 section holding the environment-variable table.

    Located through the table itself rather than a translated heading: from the
    ``## `` heading above the first variable row to the next ``## `` heading.
    """
    lines = text.splitlines()
    first_row = next(index for index, line in enumerate(lines) if _is_env_table_row(line))
    start = first_row
    while not lines[start].startswith("## "):
        start -= 1
    end = next(
        (index for index in range(first_row + 1, len(lines)) if lines[index].startswith("## ")),
        len(lines),
    )
    return "\n".join(lines[start:end])


def _headings(text: str, level: int) -> list[str]:
    prefix = "#" * level + " "
    return [line[len(prefix) :] for line in text.splitlines() if line.startswith(prefix)]


def _fenced_blocks(text: str, language: str) -> list[str]:
    return re.findall(rf"```{language}\n(.*?)```", text, re.S)


def _layout_files(text: str) -> set[str]:
    for block in _fenced_blocks(text, "text"):
        if block.lstrip().startswith("src/gcc_env/"):
            return set(_LAYOUT_ENTRY.findall(block))
    raise AssertionError("README has no project layout block")


def _defaults_example(text: str) -> dict:
    for block in _fenced_blocks(text, "toml"):
        if "[defaults]" in block:
            return tomllib.loads(block)["defaults"]
    raise AssertionError("README has no config.toml example with a [defaults] table")


# ---------------------------------------------------------------------------
# Source helpers
# ---------------------------------------------------------------------------


def _ge_names_in_source() -> set[str]:
    return set(_GE_NAME.findall(_source_text()))


def _ge_names_read_by_ge() -> set[str]:
    return _ge_names_in_source() - _GE_NAMES_THAT_ARE_NOT_ENVIRONMENT_VARIABLES


def _source_text() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(SRC.glob("*.py")))


def _parser_commands() -> set[str]:
    for action in build_parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices)
    raise AssertionError("build_parser() registered no subcommands")


def _help_exit_code(command: str) -> int:
    """Exit status of ``ge COMMAND --help``.

    ``main`` is used instead of ``parse_args`` because ``run`` and the compiler
    aliases bypass argparse with their own ``--help`` handling.
    """
    try:
        return main([command, "--help"])
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1


def _defaults() -> Defaults:
    return Defaults(gcc="14", sysroot=None, python="3.12", runtime="static", tools=())


# ---------------------------------------------------------------------------
# 1. Commands table vs parser
# ---------------------------------------------------------------------------


@BOTH_READMES
def test_documented_commands_are_registered_and_answer_help(readme: Path) -> None:
    commands = _command_names(_read(readme))
    assert commands, "no commands table found"
    registered = _parser_commands()
    for command in sorted(commands):
        assert command in registered, f"`ge {command}` is documented but not registered"
        assert _help_exit_code(command) == 0, f"`ge {command} --help` did not exit 0"


@BOTH_READMES
def test_every_registered_command_is_documented(readme: Path) -> None:
    text = _read(readme)
    documented = _command_names(text)
    for command in sorted(_parser_commands() - documented):
        assert command in _COMMANDS_DOCUMENTED_IN_PROSE, (
            f"`ge {command}` is registered but missing from the commands table"
        )
        assert f"`ge {command}`" in text, f"whitelisted `ge {command}` is not in the prose"


@BOTH_READMES
def test_hidden_option_auto_is_not_documented(readme: Path) -> None:
    assert "--auto" not in _read(readme)


# ---------------------------------------------------------------------------
# 2. Environment variables vs source
# ---------------------------------------------------------------------------


@BOTH_READMES
def test_environment_variables_match_source(readme: Path) -> None:
    text = _read(readme)
    table = _env_table_names(text)
    assert table, "no environment-variable table found"
    invented = table - _ge_names_in_source()
    assert not invented, f"documented variables that src/ never mentions: {sorted(invented)}"
    documented = set(_GE_NAME.findall(_configuration_section(text)))
    undocumented = _ge_names_read_by_ge() - documented
    assert not undocumented, f"GE_* names used by ge but not documented: {sorted(undocumented)}"


# ---------------------------------------------------------------------------
# 3. Project layout vs src/gcc_env
# ---------------------------------------------------------------------------


@BOTH_READMES
def test_project_layout_lists_every_source_file(readme: Path) -> None:
    listed = _layout_files(_read(readme))
    actual = {path.name for path in SRC.glob("*.py") if path.is_file()}
    assert listed == actual


# ---------------------------------------------------------------------------
# 4. Chinese README mirrors the English one
# ---------------------------------------------------------------------------


def test_chinese_readme_mirrors_english_readme() -> None:
    english, chinese = _read(README_EN), _read(README_ZH)
    assert _command_names(chinese) == _command_names(english)
    assert _env_table_names(chinese) == _env_table_names(english)
    assert _layout_files(chinese) == _layout_files(english)
    assert set(_GE_NAME.findall(_configuration_section(chinese))) == set(
        _GE_NAME.findall(_configuration_section(english))
    )
    for level in (2, 3):
        chinese_headings = _headings(chinese, level)
        english_headings = _headings(english, level)
        assert len(chinese_headings) == len(english_headings), (
            f"level-{level} headings differ in count"
        )


# ---------------------------------------------------------------------------
# 5. Version
# ---------------------------------------------------------------------------


@BOTH_READMES
def test_readme_versions_match_package(readme: Path) -> None:
    text = _read(readme)
    for wheel in re.findall(r"gcc_env-(\d+(?:\.\d+)*)-py3-none-any\.whl", text):
        assert wheel == __version__, "README names a wheel with a stale version"
    for tag in re.findall(r"git tag v(\d+(?:\.\d+)*)", text):
        assert tag == __version__, "README names a release tag with a stale version"


def test_pyproject_reads_the_version_from_the_package() -> None:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    assert "version" not in data["project"]
    assert "version" in data["project"]["dynamic"]
    version_path = ROOT / data["tool"]["hatch"]["version"]["path"]
    assert version_path.is_file()
    assert re.search(
        rf'^__version__ = "{re.escape(__version__)}"$',
        version_path.read_text(encoding="utf-8"),
        re.M,
    )
    lock = ROOT / "uv.lock"
    if lock.is_file():
        # Parse the lock instead of matching text: the layout changes between uv
        # revisions, and uv omits ``version`` for a dynamic-version root package.
        lock_data = tomllib.loads(lock.read_text(encoding="utf-8"))
        locked = [p for p in lock_data.get("package", []) if p.get("name") == "gcc-env"]
        assert locked, "uv.lock has no entry for gcc-env"
        # A recorded version (static-version layout) must agree with the package;
        # with a dynamic version uv deliberately leaves the field out.
        assert locked[0].get("version") in (None, __version__), (
            "uv.lock disagrees with gcc_env.__version__"
        )


@BOTH_READMES
def test_pinned_bootstrap_versions_are_documented(readme: Path) -> None:
    text = _read(readme)
    for tool in ("uv", "micromamba"):
        assert _PINNED[tool]["version"] in text, f"pinned {tool} version missing from README"


# ---------------------------------------------------------------------------
# 6. config.toml example
# ---------------------------------------------------------------------------


@BOTH_READMES
def test_config_example_uses_only_keys_config_load_reads(readme: Path) -> None:
    example = _defaults_example(_read(readme))
    config_source = (SRC / "config.py").read_text(encoding="utf-8")
    allowed = {field.name for field in dataclasses.fields(Defaults)}
    allowed |= set(re.findall(r'section\.get\("(\w+)"', config_source))
    # Keys read through the typed readers: _timeout(section, "key", ...) and
    # _boolean(section, "key", ...).
    allowed |= set(re.findall(r'_(?:timeout|boolean)\(\s*section,\s*"(\w+)"', config_source))
    assert set(example) <= allowed, "config.toml example has keys Config.load ignores"
    assert {"download_timeout", "solve_timeout", "venv_timeout"} <= set(example)


@BOTH_READMES
def test_documented_timeouts_match_defaults(readme: Path) -> None:
    defaults = _defaults()
    expected = {
        "GE_DOWNLOAD_TIMEOUT": Config.download_timeout,
        "GE_SOLVE_TIMEOUT": defaults.solve_timeout,
        "GE_VENV_TIMEOUT": defaults.venv_timeout,
    }
    text = _read(readme)
    lines = text.splitlines()
    for name, value in expected.items():
        row = next(line for line in lines if line.startswith(f"| `{name}`"))
        assert str(int(value)) in re.findall(r"\d+", row), f"{name} documents the wrong default"
    example = _defaults_example(text)
    assert example["download_timeout"] == Config.download_timeout
    assert example["solve_timeout"] == defaults.solve_timeout
    assert example["venv_timeout"] == defaults.venv_timeout


# ---------------------------------------------------------------------------
# 7. pyproject.toml
# ---------------------------------------------------------------------------


def test_pyproject_lint_and_timeout_settings() -> None:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    assert "per-file-ignores" not in data["tool"]["ruff"]["lint"]
    assert data["tool"]["pytest"]["ini_options"]["timeout"] == 120
    integration = (ROOT / "tests" / "test_integration.py").read_text(encoding="utf-8")
    assert "pytest.mark.timeout(1800)" in integration
