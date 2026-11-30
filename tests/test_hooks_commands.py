"""Hook outcomes in the commands: ``check``, ``respond`` and ``confirm`` (docs/interface.md: Hooks,
Settle and round start, confirm). A hook is a script under the test's private directory."""

# ruff: noqa: F811
from __future__ import annotations

import json
import re
import stat
from pathlib import Path
from typing import Any

import pytest

from review_respond import confirm as confirm_mod
from review_respond import recordcmd
from tests.harness import schemas
from tests.harness.agents import original, show_doc
from tests.harness.builders import pr_item
from tests.harness.plugin import World
from tests.test_check import (
    AGENT,
    PR7,
    log_events,
    one_comment,
    one_pr_pass,
    pr_of,
    run,
    script_comments,
    script_prs,
    set_agent,
    sql,
    valid,
    write_config,
)
from tests.test_confirm import (  # noqa: F401  (_no_cleanup: autouse)
    _no_cleanup,
    arm,
    confirm,
    deliver,
    rec,
    script_pr,
    script_reply,
    stop_at_replies,
)
from tests.test_confirm import script_comments as confirm_comments
from tests.test_record_commands import C2, audit_lines
from tests.test_respond import prepared, respond_cmd, rounds_of, script_reads
from tests.test_rounds_cli import C1, Harness, config, seeded, state  # noqa: F401


def hook(world: World, name: str, body: str) -> str:
    path = world.root / f"{name}.sh"
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def recorder(world: World, name: str, code: int = 0, out: str = "") -> tuple[str, Path]:
    """A hook that saves its stdin to ``<name>.json`` and exits ``code``."""
    target = world.root / f"{name}.json"
    return hook(world, name, f'cat > "{target}"\n{out}\nexit {code}'), target


def cfg(world: World, **hooks: str) -> Path:
    return write_config(world, hooks={k.replace("_", "-"): [{"cmd": v}] for k, v in hooks.items()})


def events(world: World) -> list[tuple[str, str]]:
    return sql(world, "SELECT hook, coalesce(reason, '') FROM outbox ORDER BY seq")


def block_reason(world: World) -> str | None:
    ((found,),) = sql(world, "SELECT json_extract(block, '$.reason') FROM prs WHERE pr = ?", PR7)
    return found  # type: ignore[no-any-return]


def script_agents(world: World) -> None:
    shown = show_doc(original(AGENT, PR7, status="parked"))
    world.fakes.script("agent-spawn", "show", json=shown, times=None)


def due_pass(world: World, capsys: pytest.CaptureFixture[str], config: Path) -> dict[str, Any]:
    """The first pass stores the PR (and its no_agent block), the second finds the agent and the
    PR is due."""
    world.drop_tool("jobsctl")
    script_agents(world)
    one_pr_pass(world, capsys, config)
    set_agent(world)
    sql(world, "UPDATE prs SET block = NULL")
    script_prs(world.fakes, [pr_item(7)])
    script_comments(world.fakes, PR7, one_comment())
    code, doc, _ = run(capsys, "check", config=config)
    assert code == 0
    return doc


# ---- check: pre-round ------------------------------------------------------------------------


def test_check_runs_the_pre_round_hook_before_the_round_exists(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    script, saved = recorder(world, "pre", out="""echo '{"decision_id": "gate:7"}'""")
    doc = due_pass(world, capsys, cfg(world, pre_round=script))
    found = pr_of(doc, PR7)
    assert found["started_round"] is not None and found["errors"] == []
    payload = json.loads(saved.read_text())
    schemas.validate("review-respond/hooks/pre-round.json", payload)
    assert (payload["pr"], payload["trigger"], payload["forced"]) == (PR7, "check", False)
    assert (payload["round_number"], payload["comment_count"]) == (1, 1)
    assert sql(world, "SELECT decision_ids FROM rounds") == [('["gate:7"]',)]
    hook_events = [e for e in log_events(world) if e["event"] == "hook_result"]
    assert hook_events[-1]["decision_ids"] == ["gate:7"] and hook_events[-1]["exit_code"] == 0


def test_a_veto_creates_no_round_and_sets_the_block_with_vetoed_in_errors(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    script, saved = recorder(world, "pre", code=1, out="echo 'not today' >&2")
    doc = due_pass(world, capsys, cfg(world, pre_round=script))
    valid("check", doc)
    assert pr_of(doc, PR7) == {
        "pr": PR7, "state": "waiting", "started_round": None, "lease_held": False,
        "errors": ["vetoed"],
    }  # fmt: skip
    assert sql(world, "SELECT count(*) FROM rounds") == [(0,)]
    assert block_reason(world) == "hook_vetoed"
    assert world.detached == []
    assert events(world) == [("post-attention", "no_agent")]  # a veto raises no attention
    assert saved.exists()


def test_an_escalation_creates_no_round_and_fires_escalated_with_cause_hook(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    pre, _ = recorder(world, "pre", code=13)
    post, saved = recorder(world, "post")
    doc = due_pass(world, capsys, cfg(world, pre_round=pre, post_attention=post))
    assert pr_of(doc, PR7)["errors"] == ["escalated"] and pr_of(doc, PR7)["started_round"] is None
    assert pr_of(doc, PR7)["state"] == "waiting"
    assert block_reason(world) == "hook_escalated"
    assert sql(world, "SELECT count(*) FROM rounds") == [(0,)]
    found = [r for r in sql(world, "SELECT payload FROM outbox WHERE reason = 'escalated'")]
    (payload,) = [json.loads(r[0]) for r in found]
    assert payload["details"] == {"cause": "hook"} and payload["object_type"] == "pr"
    # step 6 delivered it in the same pass (the last event the post hook saved)
    assert json.loads(saved.read_text())["reason"] in ("escalated", "no_agent")
    assert sql(world, "SELECT count(*) FROM outbox WHERE delivered_at IS NULL") == [(0,)]


def test_a_blocked_pr_does_not_run_the_hook_again_at_the_next_pass(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    pre, saved = recorder(world, "pre", code=1)
    config = cfg(world, pre_round=pre)
    due_pass(world, capsys, config)
    saved.unlink()
    script_prs(world.fakes, [pr_item(7)])
    script_comments(world.fakes, PR7, one_comment())
    assert run(capsys, "check", config=config)[0] == 0
    assert not saved.exists() and block_reason(world) == "hook_vetoed"


def test_dry_run_runs_no_hook(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    pre, saved = recorder(world, "pre", code=1)
    config = cfg(world, pre_round=pre)
    script_agents(world)
    one_pr_pass(world, capsys, config)
    assert run(capsys, "check", "--dry-run", config=config)[0] == 0
    assert not saved.exists()


# ---- respond: pre-round ----------------------------------------------------------------------


@pytest.fixture
def respond_world(world: World, capsys: pytest.CaptureFixture[str]) -> World:
    prepared(world, capsys, write_config(world))
    sql(world, "DELETE FROM outbox")  # the setup pass raised no_agent
    return world


def test_respond_veto_exits_11_and_sets_the_block(
    respond_world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world = respond_world
    pre, saved = recorder(world, "pre", code=1, out="echo 'closed for the week' >&2")
    script_reads(world)
    code, doc, _ = respond_cmd(capsys, cfg(world, pre_round=pre))
    assert (code, doc["error"]["code"]) == (11, "vetoed")
    assert "closed for the week" in doc["error"]["message"]
    schemas.validate("review-respond/cli/error.json", doc)
    payload = json.loads(saved.read_text())
    assert (payload["trigger"], payload["forced"]) == ("respond", False)
    assert rounds_of(world) == [] and block_reason(world) == "hook_vetoed"
    assert not events(world) or ("post-attention", "escalated") not in events(world)


def test_respond_escalation_exits_13_and_fires_escalated(
    respond_world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world = respond_world
    pre, _ = recorder(world, "pre", code=13)
    script_reads(world)
    code, doc, _ = respond_cmd(capsys, cfg(world, pre_round=pre))
    assert (code, doc["error"]["code"]) == (13, "escalated")
    schemas.validate("review-respond/cli/error.json", doc)
    assert rounds_of(world) == [] and block_reason(world) == "hook_escalated"
    assert events(world) == [("post-attention", "escalated")]
    # a plain rerun runs the hook again; the block stands and nothing new fires
    script_reads(world)
    assert respond_cmd(capsys, cfg(world, pre_round=pre))[0] == 13
    assert events(world) == [("post-attention", "escalated")]


def test_override_escalation_continues_and_records_it(
    respond_world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world = respond_world
    esc, _ = recorder(world, "esc", code=13, out="""echo '{"decision_id": "gate:5"}'""")
    world.drop_tool("jobsctl")
    script_reads(world)
    code, doc, _ = respond_cmd(capsys, cfg(world, pre_round=esc), "--override-escalation")
    assert code == 0
    assert sql(world, "SELECT decision_ids FROM rounds") == [('["gate:5"]',)]
    assert any(
        e["event"] == "warning" and e["code"] == "escalation_overridden" for e in log_events(world)
    )
    assert events(world) == []  # an overridden escalation raises nothing


def test_a_veto_still_vetoes_with_the_override(
    respond_world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world = respond_world
    esc, _ = recorder(world, "esc", code=13)
    veto, _ = recorder(world, "veto", code=1)
    script_reads(world)
    config = write_config(world, hooks={"pre-round": [{"cmd": esc}, {"cmd": veto}]})
    code, doc, _ = respond_cmd(capsys, config, "--override-escalation")
    assert (code, doc["error"]["code"]) == (11, "vetoed")
    assert rounds_of(world) == []


def test_respond_dry_run_runs_no_hook(
    respond_world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world = respond_world
    pre, saved = recorder(world, "pre", code=1)
    code, _, _ = respond_cmd(capsys, cfg(world, pre_round=pre), "--dry-run")
    assert code == 0 and not saved.exists()


# ---- confirm: pre-push -----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _agent_list(world: World) -> None:
    world.fakes.script("agent-spawn", "list", json={"agents": []}, schema=False, times=None)


@pytest.fixture(autouse=True)
def _confirm_short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(confirm_mod, "PR_LEASE_WAIT", 0.0)
    monkeypatch.setattr(recordcmd, "PR_LEASE_WAIT", 0.0)


def armed(world: World, seeded: Harness) -> str:
    rid = arm(world, seeded, diff=False)
    script_pr(world)
    confirm_comments(world)
    return rid


HUMAN = ("--actor", "human:tester", "--yes")


def test_a_pre_push_veto_exits_11_and_leaves_the_record_pending(
    world: World, capsys: pytest.CaptureFixture[str], seeded: Harness, golden: Any
) -> None:
    rid = armed(world, seeded)
    script, saved = recorder(
        world, "push", code=1, out="""echo '{"decision_id": "gate:2"}'; echo nope >&2"""
    )
    code, doc, _ = confirm(capsys, rid, cfg(world, pre_push=script), *HUMAN)
    assert (code, doc["error"]["code"]) == (11, "vetoed")
    assert rec(seeded, rid).state == "pending"
    payload = json.loads(saved.read_text())
    schemas.validate("review-respond/hooks/pre-push.json", payload)
    assert payload["pending_id"] == rid and payload["pr"] == PR7
    text = json.dumps(payload).replace(rid, "rp-abcdefgh")
    golden.hook("pre-push", json.loads(re.sub(r"rd-[a-z2-7]{8}", "rd-abcdefgh", text)))
    assert payload["files_changed"] == 0 and payload["diff_sha256"] is None  # no diff: every record
    assert payload["sensitive"] is False and payload["actor_class"] == "human"
    (entry,) = [a for a in audit_lines(world) if a["action"] == "confirm"]
    assert entry["result"]["status"] == "vetoed" and entry["decision_id"] == "gate:2"


def test_a_veto_after_two_hooks_with_sixteen_ids_each_still_audits_and_exits_11(
    world: World, capsys: pytest.CaptureFixture[str], seeded: Harness
) -> None:
    rid = armed(world, seeded)
    ids_a = json.dumps({"decision_id": [f"a:{i}" for i in range(16)]})
    ids_b = json.dumps({"decision_id": [f"b:{i}" for i in range(16)]})
    first = hook(world, "one", f"echo '{ids_a}'")
    second = hook(world, "two", f"echo '{ids_b}'; exit 1")
    config = write_config(world, hooks={"pre-push": [{"cmd": first}, {"cmd": second}]})
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert (code, doc["error"]["code"]) == (11, "vetoed")
    (entry,) = [a for a in audit_lines(world) if a["action"] == "confirm"]
    assert entry["result"]["status"] == "vetoed"
    assert len(entry["decision_id"]) == 16 and entry["decision_id"][0] == "a:0"


def test_a_pre_push_escalation_exits_13_unless_overridden(
    world: World, capsys: pytest.CaptureFixture[str], seeded: Harness
) -> None:
    rid = armed(world, seeded)
    script, _ = recorder(world, "push", code=13, out="""echo '{"decision_id": "gate:3"}'""")
    config = cfg(world, pre_push=script)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert (code, doc["error"]["code"]) == (13, "escalated")
    assert rec(seeded, rid).state == "pending"
    assert [a["result"]["status"] for a in audit_lines(world) if a["action"] == "confirm"] == [
        "escalated"
    ]
    script_pr(world)
    confirm_comments(world)
    deliver(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN, "--override-escalation")
    assert code == 0 and doc["state"] == "done"
    assert sql(world, "SELECT decision_ids FROM records") == [('["gate:3"]',)]


def test_a_pre_push_hook_that_continues_lets_confirm_go_on(
    world: World, capsys: pytest.CaptureFixture[str], seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    stop_at_replies(monkeypatch)
    rid = armed(world, seeded)
    script, saved = recorder(world, "push", code=0)
    code, doc, _ = confirm(capsys, rid, cfg(world, pre_push=script), *HUMAN)
    assert code == 1 and "replies step" in doc["error"]["message"] and saved.exists()
    assert sql(world, "SELECT decision_ids FROM records") == [("[]",)]


def test_confirm_dry_run_runs_no_hook(
    world: World, capsys: pytest.CaptureFixture[str], seeded: Harness
) -> None:
    rid = armed(world, seeded)
    script, saved = recorder(world, "push", code=1)
    code, _, _ = confirm(
        capsys, rid, cfg(world, pre_push=script), "--dry-run", "--actor", "human:tester"
    )
    assert code == 0 and not saved.exists()
