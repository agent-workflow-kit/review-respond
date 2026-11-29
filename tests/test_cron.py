"""cron install and uninstall: the one managed crontab block (never the real crontab)."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from review_respond import cron
from review_respond.cli import main
from review_respond.gateway import Crontab, Result

from .harness.crontabfake import FakeCrontab
from .harness.plugin import World

SECRET = "s3cr3t-crontab-stderr-0123"
START = b"# review-respond managed v1 every=5m"
END = b"# review-respond managed end"
SYSTEM = "/usr/local/bin:/usr/bin:/bin"


@pytest.fixture
def tab(world: World) -> FakeCrontab:
    return FakeCrontab(world)


@pytest.fixture(autouse=True)
def rig(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fixed git, a review-respond on the PATH, and the system directories always present."""
    for name, body in (
        ("git", "echo 'git version 2.43.0'"),
        ("review-respond", "echo review-respond 0.0.0"),
    ):
        path = world.fakes.bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    real = os.path.isdir
    real_mode = cron._mode
    monkeypatch.setattr(
        cron, "_isdir", lambda p: p in ("/usr/local/bin", "/usr/bin", "/bin") or real(p)
    )
    # Never look at the real mode of a real system directory (a CI runner's may be 0o777).
    monkeypatch.setattr(cron, "_mode", lambda p: 0o40755 if p in cron.SYSTEM_DIRS else real_mode(p))


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any], str, str]:
    code = main(["cron", *argv, "--json"])
    out, err = capsys.readouterr()
    return code, (json.loads(out) if out.strip() else {}), out, err


def bin_dir(world: World) -> str:
    return str(world.fakes.bin_dir)


def block_lines(world: World, *, env_file: str | None = None, extra: str = "") -> list[str]:
    root = world.root
    source = f". '{env_file}' && " if env_file else ""
    return [
        "# review-respond managed v1 every=5m",
        f"PATH={bin_dir(world)}{extra}:{SYSTEM}",
        f"*/5 * * * * {source}XDG_CONFIG_HOME='{root}/xdg/config' "
        f"XDG_STATE_HOME='{root}/xdg/state' '{bin_dir(world)}/review-respond' check --quiet",
        "# review-respond managed end",
    ]


def as_table(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n").encode()


def config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "cfg" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    path.write_text(text)
    path.chmod(0o600)
    return path


def scrub(world: World, doc: dict[str, Any]) -> dict[str, Any]:
    """The document with the test's private directory replaced, for the golden files."""
    return json.loads(json.dumps(doc).replace(str(world.root), "<ROOT>"))


# ---- install ------------------------------------------------------------------------------


def test_install_writes_the_golden_block(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str], golden: Any
) -> None:
    code, doc, _, err = run(capsys, "install")
    assert code == 0 and err == ""
    assert doc == {
        "action": "install",
        "dry_run": False,
        "changed": True,
        "replaced": False,
        "block": block_lines(world),
    }
    assert tab.table == as_table(block_lines(world))
    golden.check("cli/cron-install", scrub(world, doc), "review-respond/cli/cron-install.json")


def test_the_block_is_exactly_the_documented_lines(world: World, tab: FakeCrontab) -> None:
    assert main(["cron", "install"]) == 0
    text = (tab.table or b"").decode()
    root = str(world.root)
    assert text == (
        "# review-respond managed v1 every=5m\n"
        f"PATH={root}/bin:/usr/local/bin:/usr/bin:/bin\n"
        f"*/5 * * * * XDG_CONFIG_HOME='{root}/xdg/config' XDG_STATE_HOME='{root}/xdg/state' "
        f"'{root}/bin/review-respond' check --quiet\n"
        "# review-respond managed end\n"
    )


def test_the_table_goes_through_stdin_never_a_file(world: World, tab: FakeCrontab) -> None:
    assert main(["cron", "install"]) == 0
    (write,) = tab.writes()
    assert write.argv == ["-"] and write.stdin == as_table(block_lines(world))
    # every call is `-l`, `-` or `-r`: no file name is ever passed (no spool file is edited)
    assert all(c.argv in (["-l"], ["-"], ["-r"]) for c in tab.calls())


def test_crontab_gets_a_fixed_language_and_no_secrets(
    world: World, tab: FakeCrontab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", SECRET)
    monkeypatch.setenv("CRONTAB_NOHEADER", "Y")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    assert main(["cron", "install"]) == 0
    for call in tab.calls():
        assert call.env["LC_ALL"] == "C"
        assert "CRONTAB_NOHEADER" not in call.env
        assert SECRET not in "".join(call.env.values())


def test_the_env_file_prefix(world: World, tab: FakeCrontab, tmp_path: Path) -> None:
    path = config(tmp_path, "cron:\n  env_file: /home/me/.config/rr/env\n")
    assert main(["cron", "install", "--config", str(path)]) == 0
    assert tab.table == as_table(block_lines(world, env_file="/home/me/.config/rr/env"))


@pytest.mark.parametrize("value", ["relative/env", "~/env", "./env"])
def test_a_relative_env_file_is_refused(
    value: str, world: World, tab: FakeCrontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = config(tmp_path, f"cron:\n  env_file: {value}\n")
    code, doc, _, _ = run(capsys, "install", "--config", str(path))
    assert code == 2 and doc["error"]["code"] == "config_invalid"
    assert tab.writes() == []


def test_the_local_bin_directory_is_kept_when_it_exists(world: World, tab: FakeCrontab) -> None:
    local = world.home / ".local" / "bin"
    local.mkdir(parents=True)
    assert main(["cron", "install"]) == 0
    assert tab.table == as_table(block_lines(world, extra=f":{local}"))


def test_the_path_holds_the_directory_of_every_tool(
    world: World, tab: FakeCrontab, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = world.root / "elsewhere"
    other.mkdir()
    (world.fakes.bin_dir / "git").rename(other / "git")
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}{os.environ['PATH']}")
    assert main(["cron", "install"]) == 0
    line = next(x for x in (tab.table or b"").decode().splitlines() if x.startswith("PATH="))
    assert line == f"PATH={bin_dir(world)}:{other}:{SYSTEM}"


def test_a_missing_default_directory_is_left_out(
    world: World, tab: FakeCrontab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cron,
        "_isdir",
        lambda p: p in ("/usr/bin", "/bin") or (p not in cron.SYSTEM_DIRS and os.path.isdir(p)),
    )
    assert main(["cron", "install"]) == 0
    line = next(x for x in (tab.table or b"").decode().splitlines() if x.startswith("PATH="))
    assert line == f"PATH={bin_dir(world)}:/usr/bin:/bin"


def test_xdg_lines_only_when_the_variables_are_set(
    world: World, tab: FakeCrontab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("XDG_STATE_HOME", "")
    assert main(["cron", "install"]) == 0
    text = (tab.table or b"").decode()
    assert "XDG_" not in text


def test_xdg_variables_are_inline_so_no_other_entry_sees_them(
    world: World, tab: FakeCrontab
) -> None:
    """R2: a standalone XDG line would apply to every later entry of the table."""
    tab.set_table(b"0 1 * * * mine\n")
    assert main(["cron", "install"]) == 0
    lines = (tab.table or b"").decode().splitlines()
    assert not any(x.startswith("XDG_") for x in lines)
    entry = next(x for x in lines if x.startswith("*/5"))
    assert "XDG_CONFIG_HOME='" in entry and "XDG_STATE_HOME='" in entry
    assert [x.split("=")[0] for x in lines if "=" in x.split(" ")[0]] == ["PATH"]


def test_the_directory_of_claude_session_comes_right_after_agent_spawns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    where = {
        "forgectl": "/f/forgectl",
        "agent-spawn": "/a/agent-spawn",
        "claude-session": "/c/claude-session",
        "pr-comment": "/p/pr-comment",
        "wtctl": "/w/wtctl",
        "git": "/g/git",
        "jobsctl": "/j/jobsctl",
    }
    monkeypatch.setattr(cron, "_which", lambda tool, path_env: where.get(tool))
    monkeypatch.setattr(cron, "_refuse_world_writable", lambda path: None)
    monkeypatch.setattr(cron, "_isdir", lambda path: True)
    assert cron.path_dirs("/r/review-respond", "", "") == [
        "/r", "/f", "/a", "/c", "/p", "/w", "/g", "/j", "/usr/local/bin", "/usr/bin", "/bin",
    ]  # fmt: skip
    assert cron.CRON_TOOLS.index("claude-session") == cron.CRON_TOOLS.index("agent-spawn") + 1


def test_a_missing_claude_session_stops_install(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    world.drop_tool("claude-session")
    code, doc, _, _ = run(capsys, "install")
    assert code == 12 and doc["error"]["code"] == "tool_missing"
    assert "claude-session" in doc["error"]["message"]
    assert tab.calls() == []


def test_a_world_writable_path_directory_is_refused(
    world: World,
    tab: FakeCrontab,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = world.root / "open"
    other.mkdir()
    (world.fakes.bin_dir / "git").rename(other / "git")
    other.chmod(0o777)
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}{os.environ['PATH']}")
    code, doc, _, _ = run(capsys, "install")
    assert code == 2 and doc["error"]["code"] == "usage"
    assert doc["error"]["details"] == {"kind": "unsafe_value"}
    assert str(other) not in doc["error"]["message"]
    assert tab.writes() == []


def test_a_world_writable_system_directory_is_refused(
    world: World,
    tab: FakeCrontab,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cron, "_mode", lambda p: 0o40777 if p == "/usr/local/bin" else 0o40755)
    code, doc, _, _ = run(capsys, "install")
    assert code == 2 and doc["error"]["details"] == {"kind": "unsafe_value"}
    assert tab.writes() == []


def test_a_group_writable_path_directory_is_allowed(
    world: World, tab: FakeCrontab, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = world.root / "shared"
    other.mkdir()
    (world.fakes.bin_dir / "git").rename(other / "git")
    other.chmod(0o775)
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}{os.environ['PATH']}")
    assert main(["cron", "install"]) == 0
    assert f":{other}:" in (tab.table or b"").decode()


def test_install_is_idempotent(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "install")[0] == 0
    before = tab.table
    writes = len(tab.writes())
    code, doc, _, _ = run(capsys, "install")
    assert code == 0
    assert doc["changed"] is False and doc["replaced"] is True
    assert tab.table == before and len(tab.writes()) == writes


def test_install_replaces_a_changed_block_in_place(
    world: World, tab: FakeCrontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = [*block_lines(world)[:2], "*/5 * * * * 'x' old", "# review-respond managed end"]
    table = b"MAILTO=me\n" + as_table(old) + b"0 * * * * tail\n"
    tab.set_table(table)
    code, doc, _, _ = run(capsys, "install")
    assert code == 0 and doc["changed"] is True and doc["replaced"] is True
    assert tab.table == b"MAILTO=me\n" + as_table(block_lines(world)) + b"0 * * * * tail\n"


def test_the_rest_of_the_crontab_is_kept_byte_for_byte(world: World, tab: FakeCrontab) -> None:
    outside = b"# mine\r\n\xff\xfe odd bytes\n" + b"x" * 5000 + b"\n\n  \n0 1 * * * a\tb\n"
    tab.set_table(outside)
    assert main(["cron", "install"]) == 0
    assert tab.table == outside + as_table(block_lines(world))
    assert main(["cron", "uninstall"]) == 0
    assert tab.table == outside


def test_a_current_block_without_a_final_newline_is_left_alone(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    table = as_table(block_lines(world)).rstrip(b"\n")
    tab.set_table(table)
    code, doc, _, _ = run(capsys, "install")
    assert code == 0 and doc["changed"] is False
    assert tab.table == table and tab.writes() == []
    assert cron.splice(table, block_lines(world)) == (table, True)


def test_a_table_without_a_final_newline_gets_one_before_the_block(
    world: World, tab: FakeCrontab
) -> None:
    tab.set_table(b"0 1 * * * a")
    assert main(["cron", "install"]) == 0
    assert tab.table == b"0 1 * * * a\n" + as_table(block_lines(world))


MALFORMED = {
    "no end line": [START.decode(), "PATH=/bin"],
    "end line only": [END.decode()],
    "end before start": [END.decode(), START.decode()],
    "two blocks": [START.decode(), END.decode(), START.decode(), END.decode()],
    "two starts": [START.decode(), START.decode(), END.decode()],
    "two ends": [START.decode(), END.decode(), END.decode()],
    "indented end line": [START.decode(), " " + END.decode()],
    "spaced marker": [START.decode(), "#  review-respond  managed end"],
    "no space marker": ["#review-respond managed v1", END.decode()],
    "tab marker": [START.decode(), "#\treview-respond managed end"],
    "bare marker": ["# review-respond managed", END.decode()],
    "bare marker alone": ["# review-respond managed"],
    "no space start": ["#review-respond managed v1"],
    "lookalike after a block": [START.decode(), END.decode(), "#  review-respond managed end"],
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
@pytest.mark.parametrize("command", ["install", "uninstall"])
def test_a_malformed_block_is_refused_and_left_alone(
    name: str,
    command: str,
    world: World,
    tab: FakeCrontab,
    capsys: pytest.CaptureFixture[str],
) -> None:
    table = as_table(["0 1 * * * a", *MALFORMED[name], "0 2 * * * b"])
    tab.set_table(table)
    code, doc, _, err = run(capsys, command)
    assert code == 2 and doc["error"]["code"] == "usage"
    assert doc["error"]["details"] == {"kind": "malformed_crontab"}
    assert "by hand" in doc["error"]["message"]
    assert tab.table == table and tab.writes() == []
    assert "malformed" in err or "by hand" in err


def test_a_comment_that_only_starts_like_a_marker_is_ordinary(
    world: World, tab: FakeCrontab
) -> None:
    table = b"# review-respond managedx\n# review-respond managed-by me\n"
    tab.set_table(table)
    assert main(["cron", "install"]) == 0
    assert (tab.table or b"").startswith(table)


def test_a_malformed_block_is_refused_by_a_dry_run_too(
    tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(as_table([START.decode()]))
    assert run(capsys, "install", "--dry-run")[0] == 2
    assert run(capsys, "uninstall", "--dry-run")[0] == 2


def test_dry_run_prints_the_block_and_writes_nothing(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str], golden: Any
) -> None:
    code, doc, _, _ = run(capsys, "install", "--dry-run")
    assert code == 0
    assert doc == {
        "action": "install",
        "dry_run": True,
        "changed": True,
        "replaced": False,
        "block": block_lines(world),
    }
    assert tab.table is None and tab.writes() == []
    golden.check(
        "cli/cron-install-dry-run", scrub(world, doc), "review-respond/cli/cron-install.json"
    )
    assert main(["cron", "install", "--dry-run"]) == 0
    human = capsys.readouterr().out
    assert human.splitlines()[-1] == "# review-respond managed end"
    assert "dry run" in human


def test_dry_run_of_a_current_block_reports_no_change(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(as_table(block_lines(world)))
    code, doc, _, _ = run(capsys, "install", "--dry-run")
    assert code == 0 and doc["changed"] is False and doc["replaced"] is True


def test_dry_run_creates_no_state(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "install", "--dry-run")[0] == 0
    assert not (Path(os.environ["XDG_STATE_HOME"]) / "review-respond").exists()


# ---- uninstall ----------------------------------------------------------------------------


def test_uninstall_removes_only_the_block(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str], golden: Any
) -> None:
    tab.set_table(b"0 1 * * * a\n" + as_table(block_lines(world)) + b"0 2 * * * b\n")
    code, doc, _, _ = run(capsys, "uninstall")
    assert code == 0
    assert doc == {
        "action": "uninstall",
        "dry_run": False,
        "changed": True,
        "block": block_lines(world),
    }
    assert tab.table == b"0 1 * * * a\n0 2 * * * b\n"
    golden.check("cli/cron-uninstall", scrub(world, doc), "review-respond/cli/cron-uninstall.json")


def test_uninstall_removes_the_crontab_when_nothing_is_left(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(as_table(block_lines(world)))
    assert run(capsys, "uninstall")[0] == 0
    assert tab.table is None
    assert [c.argv for c in tab.writes()] == [["-r"]]


def test_a_remainder_of_blank_lines_is_written_not_removed(world: World, tab: FakeCrontab) -> None:
    tab.set_table(b"\n\n" + as_table(block_lines(world)))
    assert main(["cron", "uninstall"]) == 0
    assert tab.table == b"\n\n"
    assert [c.argv for c in tab.writes()] == [["-"]]


def test_uninstall_removes_hand_added_lines_inside_the_block(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = block_lines(world)
    lines.insert(2, "# added by hand")
    tab.set_table(b"0 1 * * * a\n" + as_table(lines))
    code, doc, _, _ = run(capsys, "uninstall")
    assert code == 0 and doc["block"] == lines
    assert tab.table == b"0 1 * * * a\n"


def test_uninstall_human_text_is_sanitized_json_is_not(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    nasty = "# note \x1b[31mred\x07 \u202eevil"
    lines = block_lines(world)
    lines.insert(2, nasty)
    tab.set_table(as_table(lines))
    assert main(["cron", "uninstall", "--dry-run"]) == 0
    human = capsys.readouterr().out
    assert "\x1b" not in human and "\x07" not in human and "\u202e" not in human
    assert "note" in human
    code, doc, _, _ = run(capsys, "uninstall", "--dry-run")
    assert code == 0 and nasty in doc["block"]


@pytest.mark.parametrize("table", [None, b"0 1 * * * a\n"])
def test_uninstall_without_a_block_changes_nothing(
    table: bytes | None, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(table)
    code, doc, _, _ = run(capsys, "uninstall")
    assert code == 0
    assert doc == {"action": "uninstall", "dry_run": False, "changed": False, "block": None}
    assert tab.table == table and tab.writes() == []


def test_uninstall_dry_run(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    table = as_table(block_lines(world))
    tab.set_table(table)
    code, doc, _, _ = run(capsys, "uninstall", "--dry-run")
    assert code == 0
    assert doc == {
        "action": "uninstall",
        "dry_run": True,
        "changed": True,
        "block": block_lines(world),
    }
    assert tab.table == table and tab.writes() == []


def test_uninstall_needs_no_sibling_tool(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(as_table(block_lines(world)))
    for tool in ("forgectl", "wtctl", "git", "review-respond"):
        world.drop_tool(tool)
    assert run(capsys, "uninstall")[0] == 0


def test_uninstall_with_an_invalid_config_exits_2(
    tab: FakeCrontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Documented (#7): the config is loaded for every command except validate."""
    path = config(tmp_path, "nonsense: 1\n")
    code, doc, _, _ = run(capsys, "uninstall", "--config", str(path))
    assert code == 2 and doc["error"]["code"] == "config_invalid"
    assert tab.calls() == []


# ---- refusals and failures ----------------------------------------------------------------


def test_no_crontab_program_is_tool_missing(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", bin_dir(world))  # the machine's own crontab is not on it
    world.drop_tool("crontab")
    for command in ("install", "uninstall"):
        code, doc, _, _ = run(capsys, command)
        assert code == 12 and doc["error"]["code"] == "tool_missing"
        assert "crontab" in doc["error"]["message"]


def test_a_missing_sibling_stops_install_before_the_crontab_is_read(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    world.drop_tool("wtctl")
    code, doc, _, _ = run(capsys, "install")
    assert code == 12 and doc["error"]["code"] == "tool_missing"
    assert tab.calls() == []


def test_a_too_old_sibling_stops_install(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    path = world.fakes.bin_dir / "pr-comment"
    path.write_text("#!/bin/sh\necho 'pr-comment 0.1.0'\n")
    path.chmod(0o755)
    code, doc, _, _ = run(capsys, "install")
    assert code == 12 and doc["error"]["code"] == "tool_too_old"
    assert tab.calls() == []


def test_review_respond_must_be_findable(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    world.drop_tool("review-respond")
    code, doc, _, _ = run(capsys, "install")
    assert code == 1 and doc["error"]["code"] == "internal"
    assert tab.writes() == []


def test_a_relative_path_entry_never_resolves_a_binary(
    world: World, tab: FakeCrontab, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "review-respond").write_text("#!/bin/sh\n")
    (tmp_path / "review-respond").chmod(0o755)
    world.drop_tool("review-respond")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", f".{os.pathsep}:{os.environ['PATH']}")
    assert main(["cron", "install"]) == 1
    assert tab.writes() == []


def test_a_crontab_that_fails_to_read_is_internal_and_leaks_nothing(
    tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.fail("-l", exit=1, stderr=f"crontab: cannot read {SECRET}\n")
    for command in ("install", "uninstall"):
        code, doc, out, err = run(capsys, command)
        assert code == 1 and doc["error"]["code"] == "internal"
        assert SECRET not in out + err
    assert tab.writes() == []


def test_a_crontab_that_fails_to_write_leaves_the_table(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(b"0 1 * * * a\n")
    tab.fail("-", exit=1, stderr=f"bad entry {SECRET}\n")
    code, doc, out, err = run(capsys, "install")
    assert code == 1 and doc["error"]["code"] == "internal"
    assert SECRET not in out + err
    assert tab.table == b"0 1 * * * a\n"


def test_a_failed_removal_is_internal(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(as_table(block_lines(world)))
    tab.fail("-r", exit=1, stderr="nope")
    code, doc, _, _ = run(capsys, "uninstall")
    assert code == 1 and doc["error"]["code"] == "internal"


def test_a_crontab_that_times_out_is_internal(
    world: World,
    tab: FakeCrontab,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timed_out(self: Crontab) -> Result:
        return Result(("crontab", "-l"), -9, "", "", timed_out=True)

    monkeypatch.setattr(Crontab, "read", timed_out)
    code, doc, _, _ = run(capsys, "install")
    assert code == 1 and doc["error"]["code"] == "internal"


def test_a_write_that_times_out_does_not_claim_the_crontab_is_unchanged(
    world: World,
    tab: FakeCrontab,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timed_out(self: Crontab, table: str) -> Result:
        return Result(("crontab", "-"), -9, "", "", timed_out=True)

    monkeypatch.setattr(Crontab, "write", timed_out)
    code, doc, _, _ = run(capsys, "install")
    message = doc["error"]["message"]
    assert code == 1 and doc["error"]["code"] == "internal"
    assert "unchanged" not in message and "may have been changed" in message
    assert "by hand" in message


def test_an_edit_during_the_run_is_picked_up(
    world: World, tab: FakeCrontab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another editor changes the table after the first read: the new table is the base."""
    real: Callable[[Crontab], Result] = Crontab.read
    reads: list[int] = []

    def read(self: Crontab) -> Result:
        reads.append(1)
        result = real(self)
        if len(reads) == 1:
            tab.set_table(b"0 9 * * * added meanwhile\n")
        return result

    monkeypatch.setattr(Crontab, "read", read)
    assert main(["cron", "install"]) == 0
    assert tab.table == b"0 9 * * * added meanwhile\n" + as_table(block_lines(world))


def test_a_table_that_keeps_changing_is_given_up(
    tab: FakeCrontab, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real: Callable[[Crontab], Result] = Crontab.read
    count = [0]

    def read(self: Crontab) -> Result:
        count[0] += 1
        result = real(self)
        tab.set_table(f"0 {count[0] % 60} * * * churn\n".encode())
        return result

    monkeypatch.setattr(Crontab, "read", read)
    code, doc, _, _ = run(capsys, "install")
    assert code == 1 and doc["error"]["code"] == "internal"
    assert tab.writes() == []


def test_a_write_that_does_not_read_back_is_reported(
    tab: FakeCrontab, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real: Callable[[Crontab, str], Result] = Crontab.write

    def write(self: Crontab, table: str) -> Result:
        result = real(self, table)
        tab.set_table(b"something else\n")
        return result

    monkeypatch.setattr(Crontab, "write", write)
    code, doc, _, _ = run(capsys, "install")
    assert code == 1 and doc["error"]["code"] == "internal"
    assert "by hand" in doc["error"]["message"]


@pytest.mark.parametrize("size", ["huge", "nul"])
def test_a_crontab_that_is_too_large_or_holds_a_nul_is_not_touched(
    size: str, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    table = b"#" + b"x" * (1024 * 1024 + 10) + b"\n" if size == "huge" else b"0 1 * * * a\0b\n"
    tab.set_table(table)
    code, doc, _, _ = run(capsys, "install")
    assert code == 1 and doc["error"]["code"] == "internal"
    assert tab.table == table and tab.writes() == []


# ---- values that go into the block ---------------------------------------------------------

BAD_CHARS = ["'", '"', "`", "%", "$", "\\", ";", "&", "|", "<", ">", "(", ")", "\n", "\t", " ", "#"]
BAD_CHARS += ["\u202e", "\x01", "\u2028", "*", "!"]


@pytest.mark.parametrize("char", BAD_CHARS)
def test_a_binary_directory_with_an_unsafe_character_is_refused(
    char: str,
    world: World,
    tab: FakeCrontab,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    odd = tmp_path / f"a{char}b"
    odd.mkdir()
    for tool in ("review-respond",):
        (odd / tool).write_text("#!/bin/sh\n")
        (odd / tool).chmod(0o755)
    world.drop_tool("review-respond")
    monkeypatch.setenv("PATH", f"{odd}{os.pathsep}{os.environ['PATH']}")
    code, doc, out, err = run(capsys, "install")
    assert code == 2 and doc["error"]["code"] == "usage"
    assert doc["error"]["details"] == {"kind": "unsafe_value"}
    assert tab.writes() == []
    assert char not in doc["error"]["message"] or char in " #*!"


@pytest.mark.parametrize("name", ["XDG_CONFIG_HOME", "XDG_STATE_HOME"])
@pytest.mark.parametrize("value", ["/x/a%b", "/x/it's", "/x/a\nb", "/x/$HOME", "rel/dir", "/x/a b"])
def test_an_unsafe_xdg_value_is_refused(
    name: str,
    value: str,
    tab: FakeCrontab,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(name, value)
    code, doc, _, _ = run(
        capsys, "install", "--dry-run"
    )  # the state path comes from XDG_STATE_HOME
    assert code == 2 and doc["error"]["code"] == "usage"
    assert tab.writes() == []


def test_a_directory_with_a_colon_is_refused() -> None:
    with pytest.raises(cron.UnsafeValueError):
        cron.build_block(["/a:b"], "/bin/review-respond", None, {})


def test_unicode_letters_in_a_directory_are_fine(
    world: World, tab: FakeCrontab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    odd = tmp_path / "jos\u00e9"
    odd.mkdir()
    (odd / "review-respond").write_text("#!/bin/sh\necho x\n")
    (odd / "review-respond").chmod(0o755)
    world.drop_tool("review-respond")
    monkeypatch.setenv("PATH", f"{odd}{os.pathsep}{os.environ['PATH']}")
    assert main(["cron", "install"]) == 0
    assert f"'{odd}/review-respond' check --quiet" in (tab.table or b"").decode()


@pytest.mark.parametrize("char", ["'", "%", "\n", "$", ";", "`", " ", "\u202e", "\x00"])
def test_the_env_file_is_validated_again_before_it_is_written(char: str) -> None:
    """The config schema already refuses these; the builder does not rely on it."""
    with pytest.raises(cron.UnsafeValueError):
        cron.build_block(["/bin"], "/bin/review-respond", f"/x/a{char}b", {})


def test_a_line_longer_than_cron_reads_is_refused() -> None:
    with pytest.raises(cron.UnsafeValueError, match="999"):
        cron.build_block(["/bin"], "/bin/review-respond", "/x/" + "a" * 1000, {})
    with pytest.raises(cron.UnsafeValueError, match="999"):
        cron.build_block(["/" + "d" * 1000], "/bin/review-respond", None, {})


def test_a_long_env_file_is_config_invalid_but_a_long_directory_is_not() -> None:
    with pytest.raises(cron.UnsafeValueError) as env:
        cron.build_block(["/bin"], "/bin/review-respond", "/x/" + "a" * 1000, {})
    assert env.value.field == "env_file"
    # the line is too long without the env file as well: not the env file's fault
    with pytest.raises(cron.UnsafeValueError) as other:
        cron.build_block(["/bin"], "/" + "d" * 1000 + "/rr", "/x/env", {})
    assert other.value.field == "block"
    with pytest.raises(cron.UnsafeValueError) as xdg:
        cron.build_block(["/bin"], "/bin/rr", "/x/env", {"XDG_STATE_HOME": "/" + "s" * 1000})
    assert xdg.value.field == "block"


@pytest.mark.parametrize("value", ["/x/a b", "/x/it's", "~/env", "env", "/x/" + "a" * 1000])
def test_every_env_file_problem_is_config_invalid(value: str, tab: FakeCrontab) -> None:
    """The config loader refuses most of these first; the planner must not rely on it."""
    from types import SimpleNamespace

    from review_respond.errors import CliError

    fake: Any = SimpleNamespace(cron=SimpleNamespace(env_file=value), hosts={})
    with pytest.raises(CliError) as caught:
        cron._plan_block(fake, cron._gateway(fake))
    assert caught.value.code == "config_invalid"


def test_the_builder_never_emits_a_shell_metacharacter_outside_its_quotes() -> None:
    lines = cron.build_block(
        ["/a/b", "/c"], "/a/b/review-respond", "/e/env", {"XDG_STATE_HOME": "/s"}
    )
    assert lines == [
        "# review-respond managed v1 every=5m",
        "PATH=/a/b:/c",
        "*/5 * * * * . '/e/env' && XDG_STATE_HOME='/s' '/a/b/review-respond' check --quiet",
        "# review-respond managed end",
    ]


def test_json_goes_to_the_result_file_too(
    world: World, tab: FakeCrontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "r.json"
    assert main(["cron", "install", "--json", "--result-file", str(target)]) == 0
    assert json.loads(target.read_text()) == json.loads(capsys.readouterr().out)


def test_the_wrapper_refuses_to_install_an_empty_table(world: World) -> None:
    from review_respond.gateway import Gateway, GatewayError

    with pytest.raises(GatewayError):
        Gateway(world.env).crontab.write("")
