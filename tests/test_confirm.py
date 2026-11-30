"""``confirm`` steps 1 and 2 (docs/interface.md: confirm, Confirm order) through the CLI entry with
the sibling fakes and a real local bare repository for ``ls-remote``. Steps 4 and 5 are
``tests/test_confirm_diff.py``."""

# ruff: noqa: F811
from __future__ import annotations

import hashlib
import io
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from review_respond import actor as actor_mod
from review_respond import confirm as confirm_mod
from review_respond import deps, recordcmd
from review_respond.artifact import Artifact, Reply
from review_respond.confirmlive import probe_checkout
from review_respond.errors import CliError
from review_respond.handled import body_digest
from review_respond.pending import get_record, insert_record, new_record_id, store_files
from review_respond.store import pr_digest, pr_lease_key
from tests.harness import builders
from tests.harness.plugin import World
from tests.hgit_support import plain_git
from tests.test_check import (
    AGENT,
    PR7,
    agent_spawn,  # noqa: F401  (autouse)
    run,
    sql,
    valid,
)
from tests.test_pending import DIFF, stored_diff
from tests.test_record_commands import C2, audit_lines, log_lines, set_state
from tests.test_rounds_cli import C1, HEAD, Harness, config, seeded, state  # noqa: F401

HUMAN = ("--actor", "human:tester", "--yes")
REPO_ID = "git.example.test/org/repo"
S1 = "1" * 40
S2 = "2" * 40


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(confirm_mod, "PR_LEASE_WAIT", 0.0)
    monkeypatch.setattr(recordcmd, "PR_LEASE_WAIT", 0.0)


@pytest.fixture(autouse=True)
def _no_cleanup(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(confirm_mod.Cleanup, "run_pr", lambda self, lease, pr: calls.append(pr))
    return calls


def make_remote(world: World, *, default: str | None = "main") -> str:
    """A local bare repository with the branches main and feat/x; ``default=None`` leaves HEAD
    pointing at a branch that does not exist (no symref line)."""
    work = world.root / "work"
    work.mkdir()
    plain_git(world, ["init", "-q", "-b", "main", "."], cwd=work)
    (work / "a.txt").write_text("one\n")
    plain_git(world, ["add", "."], cwd=work)
    plain_git(world, ["commit", "-q", "-m", "base"], cwd=work)
    plain_git(world, ["branch", "feat/x"], cwd=work)
    bare = world.root / "remote.git"
    plain_git(
        world, ["init", "-q", "--bare", "-b", default or "nothere", str(bare)], cwd=world.root
    )
    plain_git(world, ["push", "-q", str(bare), "main", "feat/x"], cwd=work)
    return str(bare)


def arm(
    world: World,
    h: Harness,
    *,
    diff: bool = True,
    throwaway: bool = True,
    agent: str | None = None,
    ttl: float = 86400.0,
    stored: Any = None,
    changed: tuple[str, ...] = ("src/app.py",),
    replies: tuple[Reply, ...] = (Reply(C1, "Reply one."), Reply(C2, "Reply two.")),
    message: str = "Rename x",
    head_sha: str = HEAD,
) -> str:
    """A pending record of PR7 that is not expired, with the repo id the fakes know."""
    sql(world, "UPDATE comments SET eligible = 1, state = 'unhandled' WHERE comment_id = ?", C2)
    rid = h.rounds.create(PR7).id
    h.rounds.start(rid, (C1, C2), head_sha=head_sha)
    if throwaway or agent:
        h.rounds.record_agent(
            rid, agent or AGENT, throwaway_id="wt-throwaa2" if throwaway else None
        )
    art = Artifact(
        skill_marker="m",
        replies=replies,
        changed_files=changed if diff else (),
        deleted_files=(),
        commit_message=message,
    )
    stored = stored or stored_diff(DIFF if diff else b"")
    record_id = new_record_id()
    assert h.store.source is not None
    files_ = store_files(h.store.source, record_id, stored, art)
    h.rounds.to_pending(
        rid,
        extra=lambda conn, row: insert_record(
            conn, record_id=record_id, round_id=rid, repo=REPO_ID, artifact=art, stored=stored,
            files=files_, delivered=row.comment_ids, ttl_seconds=ttl,
            now=time.time(),
        ),
    )  # fmt: skip
    h.lease.release()
    BASE[id(world)] = len(world.fakes.calls())
    return record_id


BASE: dict[int, int] = {}


def fc(world: World, tool: str, command: str | None = None) -> list[Any]:
    """The sibling calls made since ``arm`` (not ``--version`` probes)."""
    new = world.fakes.calls()[BASE[id(world)] :]
    return [
        c
        for c in new
        if c.tool == tool and c.command != "--version" and command in (None, c.command)
    ]


def script_pr(world: World, **kw: Any) -> None:
    kw.setdefault("head_sha", HEAD)
    world.fakes.script(
        "forgectl", "show", json=builders.forgectl_show(pr=PR7, **kw),
        match={"positionals": {"pr": PR7}},
    )  # fmt: skip


def script_locate(world: World, url: str) -> None:
    world.fakes.script(
        "wtctl",
        "locate",
        json={
            "repo": REPO_ID,
            "clone_path": "/work/clone",
            "common_dir": "/work/clone/.git",
            "source": "config",
            "fetch_url": url,
            "default_branch": "main",
        },
    )


def script_comments(world: World, threads: list[dict[str, Any]] | None = None, **kw: Any) -> None:
    ths = (
        threads
        if threads is not None
        else [
            builders.thread("gh:rt:t1", [builders.comment(C1, "Rename.")]),
            builders.thread("gh:rt:t2", [builders.comment(C2, "Rename too.")]),
        ]
    )
    world.fakes.script(
        "forgectl", "comments", json=builders.forgectl_comments(ths, pr=PR7, head_sha=HEAD, **kw),
        match={"positionals": {"pr": PR7}},
    )  # fmt: skip


BODIES = {C1: "Rename.", C2: "Rename too."}


def key_of(rid: str, comment_id: str) -> str:
    return f"respond:{rid}:{hashlib.sha256(comment_id.encode()).hexdigest()[:20]}"


def deliver(world: World, bodies: dict[str, str] | None = None) -> None:
    """What the round delivered: the comment rows hold the hash of the bodies the fakes serve."""
    for cid, body in (bodies or BODIES).items():
        digest = body_digest(body)
        sql(
            world,
            "UPDATE comments SET delivered_sha256 = ?, handled_sha256 = ?"
            " WHERE pr = ? AND comment_id = ?",
            digest, digest, PR7, cid,
        )  # fmt: skip


def reply_doc(to: str, key: str, *, threaded: bool = True, already: bool = False) -> dict[str, Any]:
    return {
        "pr": PR7, "action": "reply", "dry_run": False, "dedupe_key": key, "head_sha": "e" * 40,
        "base_ref": "main", "mentions_neutralized": [], "plan_sha256": "0" * 64,
        "ids": ["gh:rc:new1"], "thread_ids": [], "review_id": None, "already_posted": already,
        "follow_up_done": False, "neutralized_lines": 0, "markers_removed": 0, "warnings": [],
        "to": to, "threaded": threaded, "plan": None,
    }  # fmt: skip


def script_reply(
    world: World, rid: str, to: str, *, exit: int = 0, error: dict[str, Any] | None = None,
    times: int | None = 1, **kw: Any,
) -> None:  # fmt: skip
    match = {"positionals": {"pr": PR7}, "flags": {"--to": to}}
    if exit == 0:
        doc = reply_doc(to, key_of(rid, to), **kw)
    else:
        doc = {"error": {"code": "upstream_error", "message": "m", **(error or {})}}
    world.fakes.script("pr-comment", "reply", json=doc, exit=exit, match=match, times=times)


def stop_at_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    """End the command where steps 8 and 9 start (they are ``tests/test_confirm_replies.py``)."""

    def reached(*args: Any, **kw: Any) -> Any:
        raise CliError("internal", "the replies step was reached")

    monkeypatch.setattr(confirm_mod, "_replies", reached)


def rec(h: Harness, rid: str) -> Any:
    found = get_record(h.store.conn, rid)
    assert found is not None
    return found


def confirm(capsys: pytest.CaptureFixture[str], rid: str, config: Path, *extra: str) -> Any:
    return run(capsys, "confirm", rid, *extra, config=config)


# ---- step 1 -------------------------------------------------------------------------------


def test_an_automatic_actor_exits_13_and_changes_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    before = sql(world, "SELECT * FROM records")
    code, doc, _ = confirm(capsys, rid, config, "--actor", "auto:bot")
    assert code == 13 and doc["error"]["code"] == "confirmation_required"
    assert sql(world, "SELECT * FROM records") == before
    assert fc(world, "forgectl") == []
    (entry,) = [a for a in audit_lines(world) if a["action"] == "confirm"]
    assert entry["result"]["status"] == "refused"


def audit_state(world: World) -> tuple[bool, int]:
    path = Path(world.env["XDG_STATE_HOME"]) / "review-respond" / "audit.jsonl"
    return path.exists(), path.stat().st_size if path.exists() else 0


def test_dry_run_of_an_automatic_actor_exits_13_and_writes_no_audit(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    before = audit_state(world)
    code, doc, _ = confirm(capsys, rid, config, "--dry-run", "--actor", "auto:bot")
    assert code == 13 and doc["error"]["code"] == "confirmation_required"
    assert audit_state(world) == before


def test_dry_run_of_a_done_record_exits_20_and_writes_no_audit(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    set_state(world, rid, "done")
    before = audit_state(world)
    code, doc, _ = confirm(capsys, rid, config, "--dry-run", "--actor", "human:tester")
    assert code == 20 and doc["error"]["reason"] == "not_pending"
    valid("error", doc)
    assert audit_state(world) == before


def test_a_real_refusal_still_writes_its_audit_entry(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    set_state(world, rid, "done")
    code, _, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 20
    assert [a["result"]["status"] for a in audit_lines(world) if a["action"] == "confirm"] == [
        "refused"
    ]


def test_no_terminal_and_no_yes_exits_13(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = arm(world, seeded)
    monkeypatch.setattr(actor_mod, "stdin_is_tty", lambda: False)
    monkeypatch.setattr(confirm_mod, "stdin_is_tty", lambda: False)

    class Unread:
        """stdin is never read without a terminal and without --yes."""

        def readline(self, *args: Any) -> str:
            raise AssertionError("stdin was read")

        read = readlines = __next__ = readline

        def __iter__(self) -> Any:
            raise AssertionError("stdin was read")

    monkeypatch.setattr(sys, "stdin", Unread())
    code, doc, _ = confirm(capsys, rid, config, "--actor", "human:tester")
    assert code == 13 and doc["error"]["code"] == "confirmation_required"
    valid("error", doc)
    assert rec(seeded, rid).state == "pending"


def test_yes_with_an_automatic_actor_is_human_only(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    code, doc, _ = confirm(capsys, rid, config, "--yes", "--actor", "auto:bot")
    assert code == 2 and doc["error"]["code"] == "human_only"


@pytest.mark.parametrize(
    "answer",
    ["n\n", "\n", "", "YES please\n", "yy\n", "Y\n", "YES\n", "Yes\n", "\xa0y\n", "y\u3000\n",
     "y\u2028\n", "y\x85\n", "\u3000yes\n", "y" + " " * 100 + "\n", "y" + " " * 100],
)  # fmt: skip
def test_any_answer_but_y_or_yes_declines_and_changes_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch, answer: str,
) -> None:  # fmt: skip
    rid = arm(world, seeded)
    monkeypatch.setattr(confirm_mod, "stdin_is_tty", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    before = sql(world, "SELECT * FROM records")
    code, doc, err = confirm(capsys, rid, config, "--actor", "human:tester")
    assert code == 13 and doc["error"]["code"] == "confirmation_required"
    assert sql(world, "SELECT * FROM records") == before
    assert "agent-written" in err and rec(seeded, rid).content_sha256 in err
    assert fc(world, "forgectl") == []  # asked before any live read


@pytest.mark.parametrize("answer", ["y\n", "yes\n", "  yes  \n", " yes \n", "y", "\ty\r\n"])
def test_y_or_yes_goes_on_to_the_live_reads(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch, answer: str,
) -> None:  # fmt: skip
    rid = arm(world, seeded, diff=False)
    monkeypatch.setattr(confirm_mod, "stdin_is_tty", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    deliver(world)
    script_pr(world)
    script_comments(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, "--actor", "human:tester")
    assert code == 0 and doc["state"] == "done"


def test_an_old_git_is_tool_too_old_before_anything_is_read(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    fake = world.fakes.bin_dir / "git"
    fake.write_text("#!/bin/sh\necho 'git version 2.0.0'\n")
    fake.chmod(0o755)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "tool_too_old"
    assert "git" in doc["error"]["message"] and fc(world, "forgectl") == []
    assert rec(seeded, rid).state == "pending"


def test_a_missing_git_is_tool_missing_before_anything_is_read(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = arm(world, seeded)
    which = deps.shutil.which
    monkeypatch.setattr(
        deps.shutil, "which", lambda name, *a, **k: None if name == "git" else which(name, *a, **k)
    )
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "tool_missing"
    assert "git" in doc["error"]["message"] and fc(world, "forgectl") == []


def test_expect_must_equal_content_sha256(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN, "--expect", "0" * 64)
    assert code == 20 and doc["error"]["reason"] == "diff_changed"
    valid("error", doc)
    assert doc["error"]["details"] == {"cause": "expect_mismatch"}
    assert rec(seeded, rid).state == "pending" and fc(world, "forgectl") == []


def test_a_changed_stored_file_is_state_unsafe_with_the_result_object(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, state: Path
) -> None:
    rid = arm(world, seeded)
    r = rec(seeded, rid)
    path = state / "files" / rid / r.message_sha256
    path.write_bytes(b"something else")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "state_unsafe"
    valid("confirm", doc)
    assert doc["pending_id"] == rid and doc["state"] == "pending" and doc["pushed"] is False
    assert fc(world, "forgectl") == []


def test_an_expired_record_is_ended_and_exits_20_expired(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    _no_cleanup: list[str],
) -> None:  # fmt: skip
    rid = arm(world, seeded, ttl=-100.0)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 20 and doc["error"]["reason"] == "expired"
    valid("error", doc)
    assert doc["error"]["details"]["state"] == "expired"  # not the stale "pending"
    assert rec(seeded, rid).state == "expired"
    assert sql(world, "SELECT state FROM rounds WHERE pr = ?", PR7) == [("expired",)]
    assert _no_cleanup == [PR7]  # confirm has no later cleanup step
    assert fc(world, "forgectl") == []


@pytest.mark.fakes_may_remain
def test_expiry_wins_over_a_closed_pr(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, ttl=-100.0)
    script_pr(world, state="closed")  # never asked: expiry is step 1
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 20 and doc["error"]["reason"] == "expired"
    assert rec(seeded, rid).state == "expired"


@pytest.mark.parametrize(
    ("state_", "code_", "reason"),
    [("done", 20, "not_pending"), ("rejected", 20, "not_pending"), ("expired", 20, "expired"),
     ("closed", 20, "pr_closed")],
)  # fmt: skip
def test_a_record_that_is_not_pending_refuses_per_the_table(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    state_: str, code_: int, reason: str,
) -> None:  # fmt: skip
    rid = arm(world, seeded)
    set_state(world, rid, state_)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == code_ and doc["error"]["reason"] == reason
    assert rec(seeded, rid).state == state_


def test_a_pushed_record_goes_on_at_the_replies(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = arm(world, seeded)
    set_state(world, rid, "pushed")
    stop_at_replies(monkeypatch)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 1 and "replies step" in doc["error"]["message"]
    assert rec(seeded, rid).state == "pushed" and fc(world, "forgectl") == []


def test_a_held_pr_lease_is_busy(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    holder = seeded.store.try_acquire(pr_lease_key(pr_digest(PR7)), heartbeat=None)
    assert holder is not None
    try:
        code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    finally:
        holder.release()
    assert code == 20 and doc["error"]["reason"] == "busy"


def test_an_unknown_id_is_not_found(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    code, doc, _ = confirm(capsys, "rp-aaaaaaaa", config, *HUMAN)
    assert code == 10 and doc["error"]["code"] == "not_found"


# ---- step 2: the PR -----------------------------------------------------------------------


@pytest.mark.parametrize("state_", ["closed", "merged"])
def test_a_closed_or_merged_pr_ends_the_record_closed(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    _no_cleanup: list[str], state_: str,
) -> None:  # fmt: skip
    rid = arm(world, seeded)
    script_pr(world, state=state_)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 20 and doc["error"]["reason"] == "pr_closed"
    valid("error", doc)
    assert rec(seeded, rid).state == "closed"
    assert sql(world, "SELECT state FROM rounds WHERE pr = ?", PR7) == [("closed",)]
    assert _no_cleanup == [PR7]
    assert [e for e in log_lines(world) if e["event"] == "pending_state"][-1]["to"] == "closed"


def test_a_fork_pr_is_ineligible(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    doc = builders.forgectl_show(pr=PR7, head_sha=HEAD)
    doc["head"] = {"sha": HEAD, "ref": "feat/x", "repo": "git.example.test/other/repo",
                   "is_fork": True}  # fmt: skip
    world.fakes.script("forgectl", "show", json=doc, match={"positionals": {"pr": PR7}})
    code, out, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 20 and out["error"]["reason"] == "ineligible"
    valid("error", out)
    assert out["error"]["details"] == {"reason": "fork_pr"} and rec(seeded, rid).state == "pending"


def test_a_failed_forgectl_show_is_lower_failed_and_changes_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    world.fakes.script(
        "forgectl", "show", json={"error": {"code": "network_error", "message": "x"}}, exit=12,
        match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    before = sql(world, "SELECT * FROM records")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    valid("confirm", doc)
    assert sql(world, "SELECT * FROM records") == before


# ---- step 2: the remote -------------------------------------------------------------------


def test_a_remote_without_a_head_symref_refuses(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    script_pr(world)
    script_locate(world, make_remote(world, default=None))
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 20 and doc["error"]["reason"] == "ineligible"
    valid("error", doc)
    assert doc["error"]["details"] == {"reason": "default_branch"}
    assert rec(seeded, rid).state == "pending"


@pytest.mark.parametrize("ref", ["main", "MAIN", "Main"])
def test_a_head_ref_equal_to_the_default_branch_refuses_case_folded(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, ref: str
) -> None:
    rid = arm(world, seeded)
    script_pr(world, head_ref=ref)
    script_locate(world, make_remote(world))
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 20 and doc["error"]["details"] == {"reason": "default_branch"}
    valid("error", doc)


def test_a_failed_ls_remote_is_push_failed_with_the_record_unchanged(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    script_pr(world)
    script_locate(world, str(world.root / "missing.git"))
    before = sql(world, "SELECT * FROM records")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "push_failed"
    valid("confirm", doc)
    assert sql(world, "SELECT * FROM records") == before


def test_a_refused_url_is_push_failed(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    script_pr(world)
    script_locate(world, "file:///etc/passwd")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "push_failed"


def test_the_probe_checkout_is_removed(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, state: Path
) -> None:
    rid = arm(world, seeded)
    script_pr(world, head_ref="other")
    script_locate(world, make_remote(world))
    confirm(capsys, rid, config, *HUMAN)
    assert not [p for p in state.iterdir() if p.name.startswith("probe-")]


def test_a_probe_start_sweeps_only_stale_real_probe_directories(world: World, state: Path) -> None:
    import os

    old = time.time() - 7200
    stale = state / "probe-stale"
    (stale / ".git").mkdir(parents=True)
    (stale / ".git" / "HEAD").write_text("x")
    fresh = state / "probe-fresh"
    fresh.mkdir()
    other = state / "keep-me"
    other.mkdir()
    victim = world.root / "victim"
    victim.mkdir()
    (victim / "f").write_text("data")
    link = state / "probe-link"
    link.symlink_to(victim)
    for path in (stale, other):
        os.utime(path, (old, old))
    os.utime(link, (old, old), follow_symlinks=False)
    with probe_checkout(state) as root:
        assert Path(root).is_dir()
    assert not stale.exists()
    assert fresh.is_dir() and other.is_dir()  # a fresh probe and a foreign name are kept
    assert link.is_symlink() and (victim / "f").read_text() == "data"  # never followed


def test_a_head_ref_other_than_the_recorded_one_is_remote_moved(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    script_pr(world, head_ref="feat/y")
    script_locate(world, make_remote(world))
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 20 and doc["error"]["reason"] == "remote_moved"
    valid("error", doc)
    assert "cause" not in doc["error"].get("details", {})  # head_ref is not a schema cause
    assert rec(seeded, rid).state == "pending"


def test_a_moved_head_is_remote_moved_and_is_noted_once(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    remote = make_remote(world)
    for _ in range(2):
        script_pr(world, head_sha=S1)
        script_locate(world, remote)
        code, doc, _ = confirm(capsys, rid, config, *HUMAN)
        assert code == 20 and doc["error"]["reason"] == "remote_moved"
        valid("error", doc)
        assert rec(seeded, rid).moved_head == S1 and rec(seeded, rid).state == "pending"
    script_pr(world, head_sha=S2)
    script_locate(world, remote)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 20
    assert rec(seeded, rid).moved_head == S2


def test_a_late_push_of_ours_makes_the_record_pushed(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    sql(world, "UPDATE records SET commit_shas = ? WHERE id = ?", f'["{S1}"]', rid)
    script_pr(world, head_sha=S1)
    script_locate(world, make_remote(world))
    script_comments(world)
    deliver(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    got = rec(seeded, rid)
    assert got.state == "done" and got.commit_sha == S1 and code == 0  # then Replies
    assert len(fc(world, "forgectl", "comments")) == 1  # read once for Replies
    assert [(e["from"], e["to"]) for e in log_lines(world) if e["event"] == "pending_state"] == [
        ("pending", "pushed"),
        ("pushed", "done"),
    ]


def test_a_head_ahead_of_our_commit_is_a_late_push_by_compare(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    stop_at_replies(monkeypatch)
    rid = arm(world, seeded)
    sql(world, "UPDATE records SET commit_shas = ? WHERE id = ?", f'["{S1}"]', rid)
    script_pr(world, head_sha=S2)
    script_locate(world, make_remote(world))
    script_comments(world)
    world.fakes.script(
        "forgectl", "compare", json={"pr": PR7, "from_sha": S1, "to_sha": S2, "status": "ahead"},
    )  # fmt: skip
    confirm(capsys, rid, config, *HUMAN)
    assert rec(seeded, rid).state == "pushed" and rec(seeded, rid).commit_sha == S1


def test_a_head_identical_to_our_commit_by_compare_is_a_late_push(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    stop_at_replies(monkeypatch)
    rid = arm(world, seeded)
    sql(world, "UPDATE records SET commit_shas = ? WHERE id = ?", f'["{S1}"]', rid)
    script_pr(world, head_sha=S2)
    script_locate(world, make_remote(world))
    script_comments(world)
    world.fakes.script(
        "forgectl", "compare",
        json={"pr": PR7, "from_sha": S1, "to_sha": S2, "status": "identical", "diff": ""},
    )  # fmt: skip
    confirm(capsys, rid, config, *HUMAN)
    assert rec(seeded, rid).state == "pushed" and rec(seeded, rid).commit_sha == S1


def test_a_late_push_switches_the_lineage_to_the_rounds_fork(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    prev = "ag-prevaaa2"
    sql(
        world,
        "INSERT INTO forks (agent_id, pr, round, source, state, created_at, updated_at)"
        " VALUES (?, ?, 'rd-prevxxxx', NULL, 'base', 0, 0)",
        prev, PR7,
    )  # fmt: skip
    sql(world, "UPDATE prs SET base_agent = ? WHERE pr = ?", prev, PR7)
    sql(world, "UPDATE records SET commit_shas = ? WHERE id = ?", f'["{S1}"]', rid)
    script_pr(world, head_sha=S1)
    script_locate(world, make_remote(world))
    script_comments(world)
    confirm(capsys, rid, config, *HUMAN)
    assert sql(world, "SELECT base_agent FROM prs WHERE pr = ?", PR7) == [(AGENT,)]
    assert dict(sql(world, "SELECT agent_id, state FROM forks")) == {
        AGENT: "base",
        prev: "teardown_pending",
    }


def test_a_failed_comments_read_on_a_late_push_loses_nothing_and_changes_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    sql(world, "UPDATE records SET commit_shas = ? WHERE id = ?", f'["{S1}"]', rid)
    script_pr(world, head_sha=S1)
    script_locate(world, make_remote(world))
    world.fakes.script(
        "forgectl", "comments", json={"error": {"code": "network_error", "message": "x"}},
        exit=12, match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    before = sql(world, "SELECT * FROM records")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert sql(world, "SELECT * FROM records") == before  # still pending: the next run lands it


def test_compare_unavailable_is_remote_moved_and_the_record_stays_pending(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    """The forge cannot find our commit (a force push dropped it, or it never arrived): it is not
    in the head, so the head moved (docs/design.md: the ``unavailable`` decision)."""
    rid = arm(world, seeded)
    sql(world, "UPDATE records SET commit_shas = ? WHERE id = ?", f'["{S1}"]', rid)
    script_pr(world, head_sha=S2)
    script_locate(world, make_remote(world))
    world.fakes.script(
        "forgectl", "compare",
        json={"pr": PR7, "from_sha": S1, "to_sha": S2, "status": "unavailable", "diff": None},
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 20 and doc["error"]["reason"] == "remote_moved"
    assert rec(seeded, rid).state == "pending" and rec(seeded, rid).moved_head == S2


def test_a_show_answer_for_another_pr_is_lower_failed_and_the_record_is_unchanged(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    world.fakes.script(
        "forgectl", "show", json=builders.forgectl_show(pr=PR7.replace("#7", "#8"), head_sha=HEAD),
        match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    before = sql(world, "SELECT * FROM records")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert sql(world, "SELECT * FROM records") == before


def test_a_head_diverged_from_our_commit_is_remote_moved(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    sql(world, "UPDATE records SET commit_shas = ? WHERE id = ?", f'["{S1}"]', rid)
    script_pr(world, head_sha=S2)
    script_locate(world, make_remote(world))
    world.fakes.script(
        "forgectl", "compare", json={"pr": PR7, "from_sha": S1, "to_sha": S2, "status": "diverged",
                                     "diff": None},
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 20 and doc["error"]["reason"] == "remote_moved"
    assert rec(seeded, rid).state == "pending"


def test_a_record_without_a_diff_reads_no_remote_and_ignores_the_head(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    script_pr(world, head_sha=S1, head_ref="main")
    script_comments(world)
    deliver(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["state"] == "done"  # a head ahead of a diff-less record is fine
    assert fc(world, "wtctl", "locate") == []


# ---- step 2: the comments (read once per call; the skip rules are test_confirm_replies.py) ----


def test_the_comments_are_read_once_and_a_resolved_thread_or_deleted_comment_is_skipped(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    script_pr(world)
    script_comments(
        world, [builders.thread("gh:rt:t1", [builders.comment(C1, "Rename.")], resolved=True)]
    )  # C2 deleted, t1 resolved
    deliver(world)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["replies_skipped"] == 2 and fc(world, "pr-comment") == []
    assert len(fc(world, "forgectl", "comments")) == 1


def test_a_failed_comments_read_is_lower_failed_before_anything_changed(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    script_pr(world)
    world.fakes.script(
        "forgectl", "comments", json={"error": {"code": "network_error", "message": "x"}},
        exit=12, match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    before = sql(world, "SELECT * FROM records")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert sql(world, "SELECT * FROM records") == before


def test_no_comment_read_when_no_reply_is_open(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    sql(world, "UPDATE record_replies SET status = 'posted' WHERE record = ?", rid)
    script_pr(world)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["state"] == "done" and fc(world, "forgectl", "comments") == []


# ---- step 4 (the CLI half): the round throwaway and the fork ------------------------------


def test_a_missing_round_throwaway_is_throwaway_missing_and_the_record_stays_pending(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    script_pr(world)
    script_locate(world, make_remote(world))
    script_comments(world)
    world.fakes.script(
        "wtctl", "show", json={"error": {"code": "not_found", "message": "gone"}}, exit=10,
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "throwaway_missing", doc
    valid("confirm", doc)
    assert rec(seeded, rid).state == "pending"


def test_a_record_with_no_recorded_throwaway_is_throwaway_missing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, throwaway=False)
    script_pr(world)
    script_locate(world, make_remote(world))
    script_comments(world)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "throwaway_missing", doc


# ---- dry run ------------------------------------------------------------------------------


def test_dry_run_reads_and_prints_the_plan_and_writes_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    script_pr(world)
    script_locate(world, make_remote(world))
    script_comments(world)
    before = sql(world, "SELECT * FROM records")
    code, doc, _ = confirm(capsys, rid, config, "--dry-run", "--actor", "human:tester")
    assert code == 0 and doc["dry_run"] is True and doc["state"] == "pending"
    valid("confirm", doc)
    assert sql(world, "SELECT * FROM records") == before
    assert not [a for a in audit_lines(world) if a["action"] == "confirm"]
    assert sql(world, "SELECT count(*) FROM leases WHERE key LIKE 'pr:%'") == [(0,)]


def test_dry_run_human_text_is_the_plan(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    script_pr(world)
    script_locate(world, make_remote(world))
    script_comments(world)
    assert main_text(capsys, rid, config).count("would") >= 4


def main_text(capsys: pytest.CaptureFixture[str], rid: str, config: Path) -> str:
    from review_respond.cli import main

    assert (
        main(["confirm", rid, "--dry-run", "--actor", "human:tester", "--config", str(config)]) == 0
    )
    return capsys.readouterr().out


def test_dry_run_of_a_closed_pr_refuses_without_ending_the_record(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    script_pr(world, state="closed")
    code, doc, _ = confirm(capsys, rid, config, "--dry-run", "--actor", "human:tester")
    assert code == 20 and doc["error"]["reason"] == "pr_closed"
    assert rec(seeded, rid).state == "pending"


def test_dry_run_of_an_expired_record_refuses_without_ending_it(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, ttl=-100.0)
    code, doc, _ = confirm(capsys, rid, config, "--dry-run", "--actor", "human:tester")
    assert code == 20 and doc["error"]["reason"] == "expired"
    assert rec(seeded, rid).state == "pending"


def test_dry_run_needs_a_human_actor_too(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    code, doc, _ = confirm(capsys, rid, config, "--dry-run", "--actor", "auto:bot")
    assert code == 13


def test_nothing_untrusted_is_in_argv(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    script_pr(world)
    script_comments(world)
    confirm(capsys, rid, config, *HUMAN)
    texts = ["Reply one.", "Reply two.", "Rename x"]
    for call in world.fakes.calls():
        for text in texts:
            assert text not in " ".join(call.tokens)
