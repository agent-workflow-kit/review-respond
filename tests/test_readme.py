"""README facts that can drift: commands, the config snippet, versions, install commands (#41)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from review_respond import cli, deps
from review_respond.config import load_config
from tests.harness import schemas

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
    assert named <= set(choices), (
        f"README names commands the parser lacks: {named - set(choices)}; fix the README block"
    )


def test_the_commands_section_matches_the_handlers() -> None:
    commands = _section(README, "Commands")
    # The Planned block is dropped once every command is implemented.
    implemented_block, *planned_blocks = _code_blocks(commands, "text")
    assert len(planned_blocks) <= 1, "at most one Planned block after the Implemented one"
    implemented = _commands_in(implemented_block)
    planned = _commands_in(planned_blocks[0]) if planned_blocks else set()
    handled = set(cli.HANDLERS) - {"_job"}
    hint = (
        "move the command between the Implemented and Planned blocks of the README Commands "
        "section, drop its `# planned` markers and update the confirmation-flow block"
    )
    assert implemented == handled, hint
    assert planned == ALL_COMMANDS - handled, hint
    assert not implemented & planned, hint


def test_every_command_of_the_interface_is_in_the_readme_command_lists() -> None:
    headings = set(re.findall(r"^### `([a-z][a-z-]*)", INTERFACE, re.M))
    assert ALL_COMMANDS <= headings, "add the command to docs/interface.md and the README lists"
    commands = _section(README, "Commands")
    listed = _commands_in("\n".join(_code_blocks(commands, "text")))
    assert listed == ALL_COMMANDS, "list every command in a README Commands block"


def test_the_hooks_section_names_every_hook() -> None:
    section = _section(README, "Hooks")
    for name in ("pre-round", "pre-push", "post-pending", "post-attention", "post-confirm"):
        assert f"`{name}`" in section
    assert "planned" not in section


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
    # the four-column table only: the "Conditional minimums" table after it has its own test
    section = _section(INTERFACE, "Dependencies").split("### Conditional minimums", 1)[0]
    rows = re.findall(r"^\| ([a-z-]+) \|.*\| ([0-9.]+)[^|]*\|$", section, re.M)
    return dict(rows)


def test_deps_py_minimums_equal_the_interface_table() -> None:
    table = _table_minimums()
    assert table == {d.tool: d.minimum for d in deps.DEPENDENCIES}


def test_the_reviews_minimum_equals_the_conditional_table_and_the_pin() -> None:
    section = _section(INTERFACE, "Dependencies").split("### Conditional minimums", 1)[1]
    rows = re.findall(r"^\| ([a-z-]+) \|.*\| ([0-9.]+) \|$", section, re.M)
    assert dict(rows) == {"forgectl": deps.FORGECTL_REVIEWS_MINIMUM}
    assert schemas.pin("forgectl")["version"] == deps.FORGECTL_REVIEWS_MINIMUM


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


def _flow_section() -> str:
    """The text of "The confirmation flow", up to the next heading."""
    match = re.search(r"^### The confirmation flow\n(.*?)(?=^#{2,3} )", README, re.M | re.S)
    assert match
    return match.group(1)


def _flow_block() -> str:
    (block,) = _code_blocks(_flow_section(), "text")
    return block


def test_the_confirmation_flow_marks_exactly_the_unhandled_commands_planned() -> None:
    handled = set(cli.HANDLERS) - {"_job"}
    lines = [ln for ln in _flow_block().splitlines() if ln.startswith("review-respond ")]
    assert lines
    unhandled = set()
    for line in lines:
        name = _commands_in(line).pop()
        planned = "# planned" in line
        assert planned == (name not in handled), (
            f"`{line}`: `# planned` must be present iff `{name}` is not in cli.HANDLERS; "
            "update the confirmation-flow block"
        )
        if name not in handled:
            unhandled.add(name)
    prose = "none of the commands marked planned exist yet" in _flow_section()
    assert prose == bool(unhandled), (
        "the confirmation-flow prose 'none of the commands marked planned exist yet' must be "
        "present exactly while a command in the block is unhandled"
    )


def _subparser_flags() -> dict[str, set[str]]:
    import argparse

    parser = cli.build_parser()
    action = next(a for a in parser._actions if a.dest == "command")  # noqa: SLF001
    assert isinstance(action, argparse._SubParsersAction)  # noqa: SLF001
    return {
        name: {o for a in sub._actions for o in a.option_strings}  # noqa: SLF001
        for name, sub in action.choices.items()
    }


def test_flags_in_readme_command_blocks_exist_in_the_subparser() -> None:
    flags = _subparser_flags()
    checked = 0
    for lang in ("sh", "text"):
        for block in _code_blocks(README, lang):
            for line in block.splitlines():
                names = _commands_in(line)
                if not names:
                    continue
                code = line.split("#", 1)[0]
                for flag in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", code):
                    checked += 1
                    assert flag in flags[names.copy().pop()], (
                        f"`{line}` documents {flag}, which the parser does not define"
                    )
    assert checked > 10


# Extensions that are not country-code TLDs. `.md`, `.py` and `.sh` are TLDs, so only the
# specific file names below may end that way.
_FILE_EXTENSIONS = (".yaml", ".yml", ".json", ".jsonl", ".db", ".toml", ".txt", ".d", ".env")
_FILE_NAMES = {
    "architecture.md",
    "design-guide.md",
    "design.md",
    "interface.md",
    "macos-checklist.md",
    "plan.md",
    "pr-watch-recipe.md",
    "review-bodies-live.md",
}
_OTHER_OK = {
    "agent.timeout",
    "crontab.backup",
    "details.kind",
    "os.path.realpath",
}  # dotted identifiers
_HOSTS_ALLOWED = ("example.test", "github.com", "docs.astral.sh")


def _token_is_allowed(token: str) -> bool:
    """A dotted token is a placeholder host, a known file or an identifier, never a real host."""
    if any(token == h or token.endswith("." + h) for h in _HOSTS_ALLOWED):
        return True
    if token in _FILE_NAMES or token in _OTHER_OK:
        return True
    return token.endswith(_FILE_EXTENSIONS)


@pytest.mark.parametrize(
    "token",
    ["gitlab.corp.sh", "wiki.company.md", "x.internal.py", "evilgithub.com", "git.example.testx"],
)
def test_the_host_matcher_rejects_look_alikes(token: str) -> None:
    assert not _token_is_allowed(token)


@pytest.mark.parametrize(
    "token", ["git.example.test", "example.test", "api.github.com", "docs.astral.sh", "config.yaml"]
)
def test_the_host_matcher_accepts_placeholders_and_files(token: str) -> None:
    assert _token_is_allowed(token)


@pytest.mark.parametrize("name", ["README.md", "docs/macos-checklist.md"])
def test_documents_name_only_placeholder_hosts(name: str) -> None:
    text = (ROOT / name).read_text()
    for token in re.findall(r"\b[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)+\b", text):
        if _token_is_allowed(token) or not re.search(r"\.[a-z]{2,}$", token):
            continue
        raise AssertionError((name, token))
    for url in re.findall(r"https?://([^/\s)`]+)(/[^\s)`]*)?", text):
        host, path = url
        assert host in ("github.com", "docs.astral.sh"), (name, host)
        if host == "github.com":
            assert path.startswith("/agent-workflow-kit/"), (name, path)
