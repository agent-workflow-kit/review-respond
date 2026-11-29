"""validate: the `sandbox` probe and the `cron_path` check (never the real crontab or sandbox)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from review_respond.cli import main

from .harness.crontabfake import FakeCrontab
from .harness.plugin import World
from .harness.sandboxfake import kinds_document, profile, script_kinds

END = "# review-respond managed end"
HEADER = "# review-respond managed v1 every=5m"


@pytest.fixture(autouse=True)
def tools(world: World) -> None:
    for name, body in (
        ("git", "echo 'git version 2.43.0'"),
        ("review-respond", "echo review-respond 0.0.0"),
    ):
        path = world.fakes.bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)


@pytest.fixture(autouse=True)
def working_sandbox(world: World) -> None:
    script_kinds(world.fakes)


@pytest.fixture
def tab(world: World) -> FakeCrontab:
    return FakeCrontab(world)


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any], str, str]:
    code = main(["validate", "--json", *argv])
    out, err = capsys.readouterr()
    return code, json.loads(out), out, err


def human(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    code = main(["validate", *argv])
    return code, capsys.readouterr().out


def check_of(doc: dict[str, Any], name: str) -> dict[str, Any]:
    (found,) = [c for c in doc["checks"] if c["name"] == name]
    return found


def config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "cfg" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    path.write_text(text)
    path.chmod(0o600)
    return path


def table(path_line: str, *, extra: list[str] | None = None) -> bytes:
    lines = [HEADER, path_line, *(extra or []), "*/5 * * * * '/x/review-respond' check --quiet"]
    return ("0 1 * * * mine\n" + "\n".join([*lines, END]) + "\n").encode()


def raw(*lines: str) -> bytes:
    """A block made of exactly these lines between the markers."""
    return ("0 1 * * * mine\n" + "\n".join([HEADER, *lines, END]) + "\n").encode()


def kinds_calls(world: World) -> list[list[str]]:
    return [c.argv for c in world.fakes.calls("claude-session") if c.outcome != "version"]


# ---- order --------------------------------------------------------------------------------


def test_the_checks_are_in_the_documented_order(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _, _ = run(capsys)
    assert code == 0
    assert [c["name"] for c in doc["checks"]] == [
        "config", "state", "dependencies", "sandbox", "cron_path", "credentials",
    ]  # fmt: skip


# ---- sandbox ------------------------------------------------------------------------------


def test_the_sandbox_is_asked_through_kinds_only(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _, _ = run(capsys)
    assert code == 0
    assert check_of(doc, "sandbox") == {"name": "sandbox", "ok": True, "code": None}
    assert kinds_calls(world) == [["kinds", "--kind", "respond", "--json"]]


def test_an_unavailable_sandbox_fails_with_its_problems(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    script_kinds(
        world.fakes,
        kinds_document(
            profile(
                sandbox_available=False, sandbox_problems=["bwrap not found", "socat not found"]
            )
        ),
    )
    code, doc, _, _ = run(capsys)
    assert code == 12 and doc["ok"] is False
    assert check_of(doc, "sandbox") == {
        "name": "sandbox",
        "ok": False,
        "code": "sandbox_unavailable",
    }
    code, text = human(capsys)
    assert code == 12
    assert "sandbox: FAIL sandbox_unavailable" in text
    assert "bwrap not found" in text and "socat not found" in text


def test_a_sandbox_that_cannot_be_judged_fails(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    script_kinds(world.fakes, kinds_document(profile(sandbox="off", sandbox_available=None)))
    code, doc, _, _ = run(capsys)
    assert code == 12
    assert check_of(doc, "sandbox")["code"] == "sandbox_unavailable"


def test_problems_are_bounded_and_printable(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile = ["\x1b[31mred\x1b[0m" + "x" * 5000, *[f"p{i}" for i in range(50)]]
    script_kinds(
        world.fakes, kinds_document(profile(sandbox_available=False, sandbox_problems=hostile))
    )
    code, text = human(capsys)
    assert code == 12
    assert "\x1b" not in text
    assert len(text) < 4000
    assert "p49" not in text


@pytest.mark.parametrize(
    "document",
    [
        kinds_document(profile(fallback=True, sandbox_available=True)),
        kinds_document(profile(name="review")),
        {"kinds": "no"},
        {"kinds": [1, None]},
        [],
    ],
    ids=["fallback", "other kind", "bad kinds", "bad profiles", "not an object"],
)
def test_an_unreadable_probe_answer_fails(
    document: Any, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    script_kinds(world.fakes, document, schema=False)
    code, doc, _, _ = run(capsys)
    assert code == 12
    assert check_of(doc, "sandbox")["code"] == "sandbox_probe_failed"


def test_a_probe_that_exits_non_zero_fails(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    script_kinds(world.fakes, stdout="", schema=False, exit=1)
    code, doc, _, _ = run(capsys)
    assert code == 12
    assert check_of(doc, "sandbox")["code"] == "sandbox_probe_failed"


def test_a_probe_that_prints_text_fails(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    script_kinds(world.fakes, stdout="not json at all", schema=False)
    code, doc, _, _ = run(capsys)
    assert code == 12
    assert check_of(doc, "sandbox")["code"] == "sandbox_probe_failed"


@pytest.mark.parametrize("mode", ["preferred", "off"])
def test_the_probe_is_skipped_unless_the_sandbox_is_required(
    mode: str, world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = config(tmp_path, f"sandbox: {mode}\n")
    code, doc, _, _ = run(capsys, "--config", str(path))
    assert code == 0
    assert check_of(doc, "sandbox") == {
        "name": "sandbox", "ok": True, "code": None, "skipped": True,
    }  # fmt: skip
    assert kinds_calls(world) == []
    assert doc["warnings"] == ["sandbox_weakened"]


def test_the_probe_is_skipped_when_claude_session_is_missing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.drop_tool("claude-session")
    code, doc, _, _ = run(capsys)
    assert code == 12
    assert check_of(doc, "dependencies")["code"] == "tool_missing"
    assert check_of(doc, "sandbox")["skipped"] is True


def test_the_default_applies_when_the_config_is_invalid(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = config(tmp_path, "nonsense: 1\n")
    code, doc, _, _ = run(capsys, "--config", str(path))
    assert code == 12
    assert check_of(doc, "sandbox") == {"name": "sandbox", "ok": True, "code": None}
    assert len(kinds_calls(world)) == 1


# ---- cron_path ----------------------------------------------------------------------------


def good_path(world: World) -> str:
    return f"PATH={world.fakes.bin_dir}:/usr/bin:/bin"


@pytest.mark.parametrize("current", [None, b"0 1 * * * mine\n"])
def test_cron_path_is_skipped_without_a_block(
    current: bytes | None, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(current)
    code, doc, _, _ = run(capsys)
    assert code == 0
    assert check_of(doc, "cron_path") == {
        "name": "cron_path", "ok": True, "code": None, "skipped": True,
    }  # fmt: skip
    assert tab.writes() == []
    assert [c.argv for c in tab.calls()] == [["-l"]]


def test_cron_path_passes_for_a_good_block(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(table(good_path(world)))
    code, doc, _, _ = run(capsys)
    assert code == 0
    assert check_of(doc, "cron_path") == {"name": "cron_path", "ok": True, "code": None}
    assert tab.writes() == []


def test_a_missing_directory_fails(
    world: World, tab: FakeCrontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gone = tmp_path / "gone"
    tab.set_table(table(f"{good_path(world)}:{gone}"))
    code, doc, _, _ = run(capsys)
    assert code == 12
    assert check_of(doc, "cron_path") == {
        "name": "cron_path", "ok": False, "code": "cron_path_invalid",
    }  # fmt: skip
    _, text = human(capsys)
    assert f"{gone} does not exist" in text


@pytest.mark.parametrize(
    "tool",
    ["review-respond", "forgectl", "agent-spawn", "claude-session", "pr-comment", "wtctl", "git"],
)
def test_every_program_check_runs_must_be_on_the_cron_path(
    tool: str, world: World, tab: FakeCrontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    short = tmp_path / "short"
    short.mkdir()
    for name in (
        "review-respond",
        "forgectl",
        "agent-spawn",
        "claude-session",
        "pr-comment",
        "wtctl",
        "git",
        "jobsctl",
    ):
        if name != tool:
            (short / name).symlink_to(world.fakes.bin_dir / name)
    tab.set_table(table(f"PATH={short}"))
    code, doc, _, _ = run(capsys)
    assert code == 12 and check_of(doc, "cron_path")["code"] == "cron_path_invalid"
    _, text = human(capsys)
    assert f"{tool} is not in any directory of the cron PATH" in text
    assert text.count("is not in any directory") == 1


def test_a_file_that_is_not_executable_does_not_count(
    world: World, tab: FakeCrontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    short = tmp_path / "short"
    short.mkdir()
    for name in (
        "review-respond",
        "forgectl",
        "agent-spawn",
        "claude-session",
        "pr-comment",
        "wtctl",
        "git",
        "jobsctl",
    ):
        (short / name).write_text("x")
    tab.set_table(table(f"PATH={short}"))
    _, doc, _, _ = run(capsys)
    assert check_of(doc, "cron_path")["ok"] is False


def test_jobsctl_is_needed_only_when_it_is_installed(
    world: World, tab: FakeCrontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    short = tmp_path / "short"
    short.mkdir()
    for name in (
        "review-respond",
        "forgectl",
        "agent-spawn",
        "claude-session",
        "pr-comment",
        "wtctl",
        "git",
    ):
        (short / name).symlink_to(world.fakes.bin_dir / name)
    tab.set_table(table(f"PATH={short}"))
    _, doc, _, _ = run(capsys)
    assert check_of(doc, "cron_path")["ok"] is False
    _, text = human(capsys)
    assert "jobsctl is not in any directory" in text
    world.drop_tool("jobsctl")
    code, doc, _, _ = run(capsys)
    assert code == 0 and check_of(doc, "cron_path")["ok"] is True


def test_a_block_without_a_path_line_fails(
    tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(table("MAILTO=x"))
    code, doc, _, _ = run(capsys)
    assert code == 12 and check_of(doc, "cron_path")["code"] == "cron_path_invalid"


def test_a_relative_directory_on_the_cron_path_fails(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(table(f"{good_path(world)}:bin"))
    code, doc, _, _ = run(capsys)
    assert code == 12 and check_of(doc, "cron_path")["ok"] is False


def test_a_relative_directory_holding_the_tools_is_still_reported(
    world: World,
    tab: FakeCrontab,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relative directory exists under the working directory and holds every tool: cron
    would not find them there, so each is still reported missing."""
    rel = tmp_path / "rel"
    rel.mkdir()
    for path in world.fakes.bin_dir.iterdir():
        if path.name != "crontab":
            (rel / path.name).symlink_to(path)
    monkeypatch.chdir(tmp_path)
    tab.set_table(table("PATH=rel"))
    code, doc, _, _ = run(capsys)
    assert code == 12 and check_of(doc, "cron_path")["code"] == "cron_path_invalid"
    _, text = human(capsys)
    assert "review-respond is not in any directory of the cron PATH" in text
    assert "git is not in any directory of the cron PATH" in text


def test_the_last_path_line_is_the_one_that_counts(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = "*/5 * * * * 'x' check --quiet"
    tab.set_table(raw(good_path(world), "PATH=/bin", plain))  # the last one lacks every program
    code, doc, _, _ = run(capsys)
    assert code == 12 and check_of(doc, "cron_path")["ok"] is False
    tab.set_table(raw("PATH=/bin", good_path(world), plain))
    code, doc, _, _ = run(capsys)
    assert code == 0 and check_of(doc, "cron_path")["ok"] is True


def entry(world: World, env_file: str) -> str:
    return f"*/5 * * * * . '{env_file}' && '{world.fakes.bin_dir}/review-respond' check --quiet"


def test_an_env_file_that_the_entry_sources_must_be_readable(
    world: World, tab: FakeCrontab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    present = tmp_path / "env"
    present.write_text("A=1\n")
    tab.set_table(raw(good_path(world), entry(world, str(present))))
    code, doc, _, _ = run(capsys)
    assert code == 0 and check_of(doc, "cron_path")["ok"] is True
    for bad in (tmp_path / "gone", tmp_path):  # missing, and a directory
        tab.set_table(raw(good_path(world), entry(world, str(bad))))
        code, doc, _, _ = run(capsys)
        assert code == 12 and check_of(doc, "cron_path")["code"] == "cron_path_invalid"
        _, text = human(capsys)
        assert f"the env file {bad} is not a readable file" in text
    present.chmod(0)
    tab.set_table(raw(good_path(world), entry(world, str(present))))
    code, doc, _, _ = run(capsys)
    if os.geteuid() != 0:
        assert code == 12 and check_of(doc, "cron_path")["ok"] is False


def test_an_env_file_path_is_sanitized_in_the_problem_line(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(raw(good_path(world), entry(world, "/x/\x1b[31mred\u202e")))
    _, text = human(capsys)
    assert "\x1b" not in text and "\u202e" not in text and "is not a readable file" in text


@pytest.mark.parametrize(
    "lines",
    [[HEADER, "PATH=/bin"], [END], [END, HEADER], [HEADER, END, HEADER, END], [" " + END]],
)
def test_a_malformed_block_fails_the_check(
    lines: list[str], tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.set_table(("\n".join(["0 1 * * * mine", *lines]) + "\n").encode())
    code, doc, _, _ = run(capsys)
    assert code == 12
    assert check_of(doc, "cron_path") == {
        "name": "cron_path", "ok": False, "code": "cron_block_malformed",
    }  # fmt: skip
    assert tab.writes() == []


def test_an_unreadable_crontab_counts_as_no_block(
    tab: FakeCrontab, capsys: pytest.CaptureFixture[str]
) -> None:
    tab.fail("-l", exit=1, stderr="crontab: you are not allowed to use this program\n")
    code, doc, _, _ = run(capsys)
    assert code == 0 and check_of(doc, "cron_path")["skipped"] is True


def test_no_crontab_program_counts_as_no_block(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(world.fakes.bin_dir))
    world.drop_tool("crontab")
    code, doc, _, _ = run(capsys)
    assert code == 0 and check_of(doc, "cron_path")["skipped"] is True


def test_the_documents_validate_and_the_human_output_names_both_checks(
    world: World, tab: FakeCrontab, capsys: pytest.CaptureFixture[str], golden: Any
) -> None:
    tab.set_table(table(good_path(world)))
    _, doc, _, _ = run(capsys)
    _, text = human(capsys)
    assert "sandbox: ok" in text and "cron_path: ok" in text
    assert doc["ok"] is True
    golden.check(
        "cli/validate-probes-ok",
        json.loads(json.dumps(doc)),
        "review-respond/cli/validate.json",
    )
