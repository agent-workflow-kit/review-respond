"""The pr-watch recipe (1.x, #50): docs/pr-watch-recipe.md wires pr-watch hooks to `check --pr`.

The recipe is documentation only: review-respond has no knowledge of pr-watch. These tests keep the
document honest: its command line parses with the real parser, its wake script runs and is safe on
hostile payloads (against a stub that records argv), its YAML is well formed, and the live checks
are marked as not run."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from review_respond import cli, prref
from review_respond.errors import CliError

ROOT = Path(__file__).resolve().parent.parent
RECIPE = ROOT / "docs" / "pr-watch-recipe.md"
README = (ROOT / "README.md").read_text()
DESIGN = (ROOT / "docs" / "design.md").read_text()
# resolved at import: the conftest narrows PATH while a test runs
JQ = shutil.which("jq")
SH = shutil.which("sh")

# the hook names of pr-watch's interface (Hooks table), copied as a pin: the recipe uses only these
PR_WATCH_HOOKS = frozenset(
    f"on-{name}"
    for name in (
        "unreachable recovered renamed opened reopened pushed retargeted comment review_comment "
        "review review_requested approved changes_requested approval_withdrawn ci ready "
        "converted_to_draft mergeability merged closed"
    ).split()
)
WRAPPER_RR = "/absolute/path/to/review-respond"
WRAPPER_JQ = "/absolute/path/to/jq"
WRAPPER_PATH = "/directories/from/your/cron/block"
ENV_LINE = "# . '/path/from/cron.env_file'"


def _text() -> str:
    assert RECIPE.is_file(), "docs/pr-watch-recipe.md is missing"
    return RECIPE.read_text()


def _blocks(lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", _text(), re.S)


def _wrapper() -> str:
    scripts = [b for b in _blocks("sh") if b.startswith("#!/bin/sh")]
    assert len(scripts) == 1, "exactly one wake script in the recipe"
    return scripts[0]


def test_the_recipe_is_linked_from_the_readme_and_the_design_notes_it_is_done() -> None:
    assert "docs/pr-watch-recipe.md" in README
    assert "](pr-watch-recipe.md)" in DESIGN


def test_the_recipe_says_what_is_not_verified_and_where_the_live_checks_are() -> None:
    text = _text()
    assert "live (not run)" in text
    for needle in ("## Not verified", "## Live checks", "throwaway", "0.34.x"):
        assert needle in text, needle
    assert "/home/" not in text
    assert "/storage/" not in text


def test_the_recipe_names_the_safety_rules() -> None:
    text = _text()
    for needle in (
        "pass lease",
        "already_running",
        "untrusted",
        "argv",
        "cron",
        "settle",
        "hooks.env_allow",
        "at-most-once",
        "never imports",
    ):
        assert needle in text, needle


def test_the_check_command_line_of_the_wake_script_parses_with_the_real_parser() -> None:
    calls = re.findall(r"^exec \"\$RR\" (check [^\n]*)$", _wrapper(), re.M)
    assert len(calls) == 1
    # the script passes the reference in a variable; parse the same words with a real reference
    argv = calls[0].replace('"$pr"', "github.com/o/r#7").split()
    args = cli.build_parser().parse_args(argv)
    assert args.command == "check"
    assert args.pr == "github.com/o/r#7"
    assert args.quiet is True


def test_the_hook_yaml_is_well_formed_and_uses_only_pr_watch_hook_names() -> None:
    blocks = _blocks("yaml")
    assert blocks
    used: set[str] = set()
    for block in blocks:
        hooks = yaml.safe_load(block)["hooks"]
        for name, entries in hooks.items():
            assert name in PR_WATCH_HOOKS, name
            used.add(name)
            assert isinstance(entries, list) and entries
            for entry in entries:
                assert set(entry) <= {"cmd", "timeout", "async"}
                assert isinstance(entry["cmd"], str) and entry["cmd"].strip()
                assert "\n" not in entry["cmd"]
                assert isinstance(entry["timeout"], int) and 1 <= entry["timeout"] <= 600
                assert isinstance(entry["async"], bool)
    assert used == {
        "on-comment",
        "on-review_comment",
        "on-review",
        "on-pushed",
        "on-reopened",
        "on-closed",
        "on-merged",
    }
    cmds = {e["cmd"] for b in blocks for es in yaml.safe_load(b)["hooks"].values() for e in es}
    assert len(cmds) == 1, "every hook runs the same script"
    (cmd,) = cmds
    assert re.fullmatch(r"/[^\s{}$`'\"]+", cmd), "a static absolute path: no words, no templates"
    # CI is not an input of `check`, so the recipe does not wire it
    assert "on-ci" not in used


def _run_wrapper(
    tmp_path: Path,
    stdin: bytes,
    *,
    jq: str | None = None,
    env_file: str | None = None,
    env_file_path: Path | None = None,
) -> tuple[int, list[list[str]]]:
    assert JQ is not None and SH is not None
    raw = tmp_path / "argv.raw"
    stub = tmp_path / "review-respond"
    stub.write_text(
        "#!/bin/sh\n"
        f'for a in "$@"; do printf \'%s\\0\' "$a"; done >> {json.dumps(str(raw))}\n'
        f"printf '\\n' >> {json.dumps(str(raw))}\n"
    )
    stub.chmod(0o755)
    script = (
        _wrapper()
        .replace(WRAPPER_RR, str(stub))
        .replace(WRAPPER_JQ, jq if jq is not None else JQ)
        .replace(WRAPPER_PATH, f"{Path(JQ).parent}:/usr/bin:/bin")
    )
    if env_file is not None:
        envf = env_file_path or tmp_path / "cron.env"
        if env_file_path is None:
            envf.write_text(env_file)
        assert ENV_LINE in script
        script = script.replace(ENV_LINE, f". '{envf}'")
    path = tmp_path / "wake"
    path.write_text(script)
    path.chmod(0o755)
    proc = subprocess.run(  # noqa: S603
        [SH, str(path)],
        input=stdin,
        capture_output=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        timeout=30,
        check=False,
        cwd=tmp_path,
    )
    calls: list[list[str]] = []
    if raw.exists():
        for chunk in raw.read_bytes().split(b"\n"):
            if chunk:
                calls.append([p.decode() for p in chunk.split(b"\0") if p != b""])
    return proc.returncode, calls


@pytest.fixture
def tools() -> None:
    if JQ is None or SH is None:
        if os.environ.get("CI"):
            pytest.fail("jq and sh are required in CI: the wake script tests must not skip")
        pytest.skip("needs jq and sh")


needs_tools = pytest.mark.usefixtures("tools")


def _event(pr: object) -> bytes:
    return json.dumps(
        {
            "tool": "pr-watch",
            "hook": "on-comment",
            "object_type": "pr",
            "type": "comment",
            "pr": pr,
            "pr_id": "pr_x",
            "author": {"id": "u1", "login": "bob; rm -rf ~", "is_bot": False},
        }
    ).encode()


@needs_tools
def test_the_wake_script_runs_check_for_the_pr_of_a_valid_event(tmp_path: Path) -> None:
    code, calls = _run_wrapper(tmp_path, _event("github.com/o/r#7"))
    assert code == 0
    assert calls == [["check", "--quiet", "--pr", "github.com/o/r#7"]]


@needs_tools
@pytest.mark.parametrize(
    "stdin",
    [
        pytest.param(_event("-x#1"), id="leading-dash"),
        pytest.param(_event("--help"), id="option"),
        pytest.param(_event("github.com/o/r#7;touch pwned"), id="semicolon"),
        pytest.param(_event("github.com/o/r#7 --yes"), id="space"),
        pytest.param(_event("github.com/o/r#7\n--yes"), id="newline"),
        pytest.param(_event("$(touch pwned)"), id="substitution"),
        pytest.param(_event("`touch pwned`"), id="backtick"),
        pytest.param(_event(""), id="empty"),
        pytest.param(_event(None), id="null"),
        pytest.param(_event(7), id="number"),
        pytest.param(_event(["github.com/o/r#7"]), id="array"),
        pytest.param(b'{"type": "comment"}', id="missing-pr"),
        pytest.param(b"not json", id="not-json"),
        pytest.param(b"", id="empty-stdin"),
    ],
)
def test_the_wake_script_never_runs_check_for_a_hostile_payload(
    tmp_path: Path, stdin: bytes
) -> None:
    code, calls = _run_wrapper(tmp_path, stdin)
    assert code == 0
    assert calls == []
    assert not (tmp_path / "pwned").exists()


@needs_tools
def test_the_wake_script_uses_only_the_first_of_several_documents_and_tolerates_framing(
    tmp_path: Path,
) -> None:
    one = _event("github.com/o/r#7")
    two = _event("github.com/o/r#8")
    cases = {
        "two-docs": (one + two, []),
        "valid-then-null": (one + b"null", [["check", "--quiet", "--pr", "github.com/o/r#7"]]),
        "newline": (one + b"\n", [["check", "--quiet", "--pr", "github.com/o/r#7"]]),
        "bom": (b"\xef\xbb\xbf" + one, [["check", "--quiet", "--pr", "github.com/o/r#7"]]),
        "duplicate-key": (
            b'{"pr": "-x#1", "pr": "github.com/o/r#7"}',
            [["check", "--quiet", "--pr", "github.com/o/r#7"]],
        ),
    }
    for name, (stdin, expected) in cases.items():
        sub = tmp_path / name
        sub.mkdir()
        code, calls = _run_wrapper(sub, stdin)
        assert (code, calls) == (0, expected), name


@needs_tools
def test_the_wake_script_drops_nul_bytes_and_never_runs_what_follows(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    code, calls = _run_wrapper(tmp_path / "a", b'{"pr": "github.com/o/r\\u0000#7"}')
    assert code == 0
    assert calls == [["check", "--quiet", "--pr", "github.com/o/r#7"]]
    (tmp_path / "b").mkdir()
    code, calls = _run_wrapper(tmp_path / "b", b'{"pr": "github.com/o/r#7\\u0000;touch pwned"}')
    assert code == 0
    assert calls == []
    assert not (tmp_path / "b" / "pwned").exists()


@needs_tools
def test_the_wake_script_refuses_an_oversized_reference_before_exec(tmp_path: Path) -> None:
    (tmp_path / "ok").mkdir()
    ok = "github.com/o/r#" + "1" * (2048 - len("github.com/o/r#"))
    code, calls = _run_wrapper(tmp_path / "ok", _event(ok))
    assert (code, len(calls)) == (0, 1)
    (tmp_path / "big").mkdir()
    code, calls = _run_wrapper(tmp_path / "big", _event("github.com/o/r#" + "1" * 1_000_000))
    assert (code, calls) == (0, [])


@needs_tools
def test_the_wake_script_exits_127_when_jq_is_missing_or_not_executable(tmp_path: Path) -> None:
    (tmp_path / "missing").mkdir()
    code, calls = _run_wrapper(
        tmp_path / "missing", _event("github.com/o/r#7"), jq=str(tmp_path / "no-jq")
    )
    assert (code, calls) == (127, [])
    (tmp_path / "plain").mkdir()
    plain = tmp_path / "plain" / "jq"
    plain.write_text("#!/bin/sh\nexit 0\n")
    plain.chmod(0o644)
    code, calls = _run_wrapper(tmp_path / "plain", _event("github.com/o/r#7"), jq=str(plain))
    assert (code, calls) == (127, [])
    (tmp_path / "dir").mkdir()
    code, calls = _run_wrapper(tmp_path / "dir", _event("github.com/o/r#7"), jq=str(tmp_path))
    assert (code, calls) == (127, [])


@needs_tools
def test_a_missing_env_file_fails_loud_and_runs_no_check(tmp_path: Path) -> None:
    code, calls = _run_wrapper(
        tmp_path,
        _event("github.com/o/r#7"),
        env_file="",
        env_file_path=tmp_path / "does-not-exist",
    )
    assert code != 0
    assert calls == []


@needs_tools
def test_the_env_file_cannot_change_which_binary_runs_and_is_read_before_set_eu(
    tmp_path: Path,
) -> None:
    (tmp_path / "a").mkdir()
    code, calls = _run_wrapper(
        tmp_path / "a",
        _event("github.com/o/r#7"),
        env_file="RR=/bin/false\nJQ=/bin/false\nPATH=/nonexistent\n",
    )
    assert code == 0
    assert calls == [["check", "--quiet", "--pr", "github.com/o/r#7"]]
    (tmp_path / "b").mkdir()
    code, calls = _run_wrapper(
        tmp_path / "b",
        _event("github.com/o/r#7"),
        env_file='echo "$NOT_SET_ANYWHERE" > /dev/null\nfalse\n',
    )
    assert code == 0
    assert calls == [["check", "--quiet", "--pr", "github.com/o/r#7"]]


def test_the_script_sources_the_env_file_first_then_sets_its_own_values() -> None:
    script = _wrapper()
    order = [script.index(m) for m in (ENV_LINE, "\nset -eu\n", "RR='", "JQ='", "PATH='")]
    assert order == sorted(order)
    assert [m.strip() for m in re.findall(r"^\s*export\b.*$", script, re.M)] == ["export PATH"]
    assert '[ -f "$JQ" ] && [ -x "$JQ" ] || exit 127' in script
    assert "2>/dev/null" in script and '"$JQ" -er' in script
    assert '[ "${#pr}" -le 2048 ] || exit 0' in script


@needs_tools
@pytest.mark.parametrize(
    "ref",
    [".x/o#1", "github.com/../r#7", "#", "/", "#07", "github.com/o/r#" + "1" * 11],
)
def test_references_that_pass_the_filter_are_rejected_by_the_real_parser(
    tmp_path: Path, ref: str
) -> None:
    code, calls = _run_wrapper(tmp_path, _event(ref))
    assert code == 0
    assert calls == [["check", "--quiet", "--pr", ref]]
    with pytest.raises(CliError):
        prref.parse_pr(ref)


def test_the_results_row_still_says_not_run_with_the_status() -> None:
    text = _text()
    assert "live (not run)" in text
    assert re.search(r"^\| W-1 to W-5 \| not run \|", text, re.M)


def test_the_recipe_states_the_script_and_scope_rules() -> None:
    text = _text()
    for needle in (
        "`jq`",
        "exit 127",
        "not group-writable",
        "respond_to_own_comments_prefix",
        "exempt from",
    ):
        assert needle in text, needle
    assert "same host scope as" not in text
    assert "so there is no loop" not in text
