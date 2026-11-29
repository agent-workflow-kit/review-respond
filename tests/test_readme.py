"""README facts that can drift: commands, the config snippet, versions, install commands (#41)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from review_respond import cli, deps
from review_respond.config import load_config

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text()
INTERFACE = (ROOT / "docs" / "interface.md").read_text()
CHECKLIST = ROOT / "docs" / "macos-checklist.md"

ALL_COMMANDS = {
    "check",
    "respond",
    "list",
    "show",
    "pending",
    "confirm",
    "reject",
    "edit",
    "drop-reply",
    "stop",
    "cron",
    "export",
    "prune",
    "validate",
}


def _section(text: str, heading: str) -> str:
    """The body of a ``## heading`` section."""
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    assert match, heading
    return match.group(1)


def _code_blocks(text: str, lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", text, re.S)


def _commands_in(block: str) -> set[str]:
    return {m.group(1) for m in re.finditer(r"^review-respond ([a-z][a-z-]*)", block, re.M)}


def test_every_command_named_in_a_readme_block_exists_in_the_parser() -> None:
    parser = cli.build_parser()
    choices = next(a for a in parser._actions if a.dest == "command").choices  # noqa: SLF001
    assert choices is not None
    named: set[str] = set()
    for lang in ("sh", "text"):
        for block in _code_blocks(README, lang):
            named |= _commands_in(block)
    assert named, "no commands found in the README"
    assert named <= set(choices), named - set(choices)


def test_the_commands_section_matches_the_handlers() -> None:
    commands = _section(README, "Commands")
    implemented_block, planned_block = _code_blocks(commands, "text")
    implemented = _commands_in(implemented_block)
    planned = _commands_in(planned_block)
    handled = set(cli.HANDLERS) - {"_job"}
    assert implemented == handled
    assert planned == ALL_COMMANDS - handled
    assert not implemented & planned


def test_every_command_of_the_interface_is_in_the_readme_command_lists() -> None:
    headings = set(re.findall(r"^### `([a-z][a-z-]*)", INTERFACE, re.M))
    assert ALL_COMMANDS <= headings
    commands = _section(README, "Commands")
    listed = _commands_in("\n".join(_code_blocks(commands, "text")))
    assert listed == ALL_COMMANDS


def test_hooks_are_marked_planned_until_a_hook_runs() -> None:
    assert "planned" in _section(README, "Hooks")


def test_the_config_snippet_loads_with_the_real_loader(tmp_path: Path) -> None:
    (snippet,) = _code_blocks(_section(README, "Minimal configuration"), "yaml")
    directory = tmp_path / "config"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    path = directory / "config.yaml"
    path.write_text(snippet)
    path.chmod(0o600)
    loaded = load_config(path, {})
    assert loaded.config.hosts_to_check == ["git.example.test"]
    assert loaded.config.sandbox == "required"
    assert loaded.config.setting_sources == ""


def test_the_config_snippet_is_valid_against_the_json_schema() -> None:
    import json

    import yaml
    from jsonschema import Draft202012Validator

    (snippet,) = _code_blocks(_section(README, "Minimal configuration"), "yaml")
    schema = json.loads((ROOT / "schemas" / "config.json").read_text())
    Draft202012Validator(schema).validate(yaml.safe_load(snippet))


def test_the_snippet_names_no_real_host() -> None:
    (snippet,) = _code_blocks(_section(README, "Minimal configuration"), "yaml")
    assert all(".example.test" in h for h in re.findall(r"git\.[a-z.]+", snippet))


def _table_minimums() -> dict[str, str]:
    section = _section(INTERFACE, "Dependencies")
    rows = re.findall(r"^\| ([a-z-]+) \|.*\| ([0-9.]+)[^|]*\|$", section, re.M)
    return dict(rows)


def test_deps_py_minimums_equal_the_interface_table() -> None:
    table = _table_minimums()
    assert table == {d.tool: d.minimum for d in deps.DEPENDENCIES}


def test_readme_minimum_versions_equal_deps_py() -> None:
    section = _section(README, "Dependencies")
    for dep in deps.DEPENDENCIES:
        line = next(ln for ln in section.splitlines() if ln.startswith(f"- `{dep.tool}`"))
        assert f"`{dep.tool}` {dep.minimum} or newer" in line, dep.tool


def test_readme_install_commands_equal_deps_py() -> None:
    section = _section(README, "Dependencies")
    for dep in deps.DEPENDENCIES:
        if dep.tool == "git":
            continue
        assert f"`{dep.install}`" in section, dep.tool
    assert "uv tool install --link-mode=copy" in deps.BY_TOOL["claude-session"].install
    own = f"uv tool install git+{deps._ORG_URL}/review-respond"  # noqa: SLF001
    assert f"\n{own}\n" in _section(README, "Install")


def test_readme_python_floor_equals_pyproject() -> None:
    import tomllib

    requires = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["requires-python"]
    assert requires == ">=3.12"
    assert "Python 3.12 or newer" in _section(README, "Dependencies")


def test_cron_facts_are_documented() -> None:
    cron = _section(README, "Cron")
    for needle in (
        "every 5 minutes",
        "no interval flag",
        "cron uninstall",
        "validate",
        "cron_path",
        "claude-session",
        "Put your own cron jobs above the block",
        "cron.env_file",
        "absolute path",
    ):
        assert needle in cron, needle
    assert "# review-respond managed v1 every=5m" in cron


def test_the_readme_references_the_skill_and_the_profile() -> None:
    assert "review-respond:respond-to-review" in README
    assert (ROOT / "plugin" / "skills" / "respond-to-review" / "SKILL.md").is_file()
    profile = _section(README, "Permission profile")
    for needle in ("setting_sources", "allow_commands", "env_allowlist", "read_dirs", "sandbox"):
        assert needle in profile, needle


def test_the_readme_links_the_macos_checklist_and_it_names_the_cron_facts() -> None:
    assert "docs/macos-checklist.md" in README
    text = CHECKLIST.read_text()
    for needle in (
        "cron install",
        "5-minute",
        "cron uninstall",
        "validate",
        "cron_path",
        "sandbox",
        "PATH=",
        "env_file",
        "git --version",
        "Python",
        "case",
    ):
        assert needle in text, needle


def test_local_markdown_links_resolve() -> None:
    for name in ("README.md", "docs/macos-checklist.md"):
        path = ROOT / name
        for target in re.findall(r"\]\(([^)\s]+)\)", path.read_text()):
            if target.startswith(("http://", "https://", "#", "../")):
                continue  # `../` points at sibling repos, which CI skips as well
            file_part = target.split("#", 1)[0]
            assert (path.parent / file_part).exists(), (name, target)


@pytest.mark.parametrize("name", ["README.md", "docs/macos-checklist.md"])
def test_no_private_names(name: str) -> None:
    text = (ROOT / name).read_text().lower()
    for word in ("jakekausler", "/home/", "/storage/"):
        assert word not in text
