"""``confirm`` against a world that changes under it (docs/interface.md: Confirm order, Push,
Crash recovery), with real processes, a real local bare remote and real hardened git: two racing
confirms, a head that moves at each step, a push that lands after a timeout, the three-line
``ls-remote`` case, a late first push after a second confirm, and a missing round throwaway.

Same rig as ``tests/test_confirm_crash.py``. No call reaches a real forge or remote."""

# ruff: noqa: F811
from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from review_respond.gateway import Gateway
from tests.confirm_crash_support import BRANCH, Crashing, build
from tests.harness.plugin import World
from tests.hgit_support import plain_git
from tests.test_check import PR7, agent_spawn, sql  # noqa: F401  (autouse)
from tests.test_confirm import _no_cleanup, _short_wait  # noqa: F401  (autouse)
from tests.test_confirm_push_cli import cfg  # noqa: F401  (a fixture)
from tests.test_record_commands import C2, audit_lines
from tests.test_rounds_cli import C1, Harness, config, seeded, state  # noqa: F401


@pytest.fixture
def rig(world: World, gateway: Gateway, seeded: Harness, cfg: Path) -> Crashing:
    return build(world, gateway, seeded, cfg)


def git_out(rig: Crashing, args: list[str], cwd: Path) -> str:
    return plain_git(rig.world, args, cwd=cwd).stdout.strip()


def audit_push(rig: Crashing) -> list[dict[str, Any]]:
    return [a for a in audit_lines(rig.world) if a["action"] == "push"]


def attention_rows(rig: Crashing, reason: str) -> list[tuple[Any, ...]]:
    return sql(
        rig.world,
        "SELECT reason FROM outbox WHERE hook = 'post-attention' AND reason = ?",
        reason,
    )


# ---- two racing confirms ----------------------------------------------------------------------


def test_a_racing_confirm_that_gives_up_is_busy_while_the_winner_holds_the_lease(
    rig: Crashing,
) -> None:
    rig.script()
    winner = rig.pause_at("after_live")  # past step 2, the PR lease held
    rig.wait_reached("after_live")
    loser = rig.run(lease_wait=0.0)
    assert loser.code == 20 and loser.doc["error"]["reason"] == "busy", loser
    assert rig.rec().state == "pending" and rig.pushes() == 0  # the loser changed nothing
    rig.go_on("after_live")
    won = rig.finish(winner)
    assert won.code == 0 and won.doc["state"] == "done", won
    assert rig.rec().state == "done" and rig.ahead() == 1 and rig.pushes() == 1
    assert rig.reply_calls() == {C1: 1, C2: 1}
    oks = [d for d in rig.confirm_decisions() if d["result"]["status"] == "ok"]
    assert len(oks) == 1  # the loser's refusal is audited as a refusal, never a second success


def test_a_racing_confirm_that_waits_finds_the_record_done_when_the_winner_is_released(
    rig: Crashing,
) -> None:
    rig.script()
    winner = rig.pause_at("after_live")
    rig.wait_reached("after_live")
    loser = rig.start(lease_wait=60.0)
    with pytest.raises(subprocess.TimeoutExpired):  # it waits for the lease, it does not give up
        loser.wait(timeout=3)
    rig.go_on("after_live")
    won, lost = rig.finish(winner), rig.finish(loser)
    assert won.code == 0, won
    assert lost.code == 20 and lost.doc["error"]["reason"] == "not_pending", lost
    assert rig.rec().state == "done" and rig.ahead() == 1 and rig.pushes() == 1
    assert rig.reply_calls() == {C1: 1, C2: 1}
    oks = [d for d in rig.confirm_decisions() if d["result"]["status"] == "ok"]
    assert len(oks) == 1


# ---- a head that moves, at each step -----------------------------------------------------------


@pytest.mark.parametrize("point", ["after_live", "after_commit", "after_pushing", "before_push"])
def test_a_head_that_moves_at_each_step_is_remote_moved_and_nothing_of_ours_lands(
    rig: Crashing, point: str
) -> None:
    rig.script()
    proc = rig.pause_at(point)
    rig.wait_reached(point)
    moved = rig.foreign_commit()
    for sha in rig.rec().commit_shas:  # a push that is rejected asks whether ours landed
        rig.compare[(sha, moved)] = "diverged"
    rig.script(head=moved)
    rig.go_on(point)
    got = rig.finish(proc)
    assert got.code == 20 and got.doc["error"]["reason"] == "remote_moved", got
    rec = rig.rec()
    assert rec.state == "pending" and rec.commit_sha is None and rec.moved_head == moved
    assert rig.remote_ref() == moved and rig.ahead() == 1  # only the other person's commit
    assert rig.reply_calls() == {}
    # the pre-push remote check catches the move for every point before the push call; only a
    # head that moves after that check reaches git, which refuses the push (not a fast-forward)
    assert rig.pushes() == (1 if point == "before_push" else 0)
    assert len(attention_rows(rig, "remote_moved")) == 1
    refusals = [d for d in rig.confirm_decisions() if d["result"]["status"] == "refused"]
    assert [d["result"]["reason"] for d in refusals] == ["remote_moved"]
    # the audit `attempted` record is written first, then the remote check, then git: the
    # check catches the move at every point before the push call, so each point has one
    # attempted record closed by one refused outcome
    pushed = audit_push(rig)
    attempted = [a for a in pushed if a["phase"] == "attempted"]
    (outcome,) = [a for a in pushed if a["phase"] == "outcome"]
    assert [a["attempt_id"] for a in attempted] == [outcome["attempt_id"]]
    assert outcome["result"]["status"] == "refused"
    assert outcome["result"]["reason"] == "remote_moved"
    assert outcome["result"]["exit_code"] == 20
    # the rerun: the forge shows the moved head; our commit is not on it: still remote_moved,
    # nothing is pushed, and the head already noted is not queued again
    for sha in rec.commit_shas:
        rig.compare[(sha, moved)] = "diverged"
    rig.script()
    pushes = rig.pushes()
    again = rig.run()
    assert again.code == 20 and again.doc["error"]["reason"] == "remote_moved", again
    assert rig.pushes() == pushes and rig.remote_ref() == moved
    assert rig.rec().state == "pending" and rig.rec().moved_head == moved
    assert len(attention_rows(rig, "remote_moved")) == 1


# ---- a push that lands after a timeout ----------------------------------------------------------


def test_a_timeout_after_the_push_landed_is_recognized_and_not_repeated(rig: Crashing) -> None:
    rig.script()
    got = rig.run(push_mode="timeout_landed")
    assert got.code == 0, got
    assert rig.rec().state == "done" and rig.pushes() == 1 and rig.ahead() == 1
    assert rig.reply_calls() == {C1: 1, C2: 1}
    attempted, outcome = audit_push(rig)  # one attempt, closed by the landing the reread found
    assert attempted["phase"] == "attempted" and outcome["phase"] == "outcome"
    assert outcome["attempt_id"] == attempted["attempt_id"]
    assert outcome["result"]["status"] == "ok"
    assert outcome["result"]["commit_sha"] == rig.rec().commit_sha == rig.remote_ref()


def test_a_timeout_before_anything_was_sent_then_a_late_landing_is_found_by_the_rerun(
    rig: Crashing,
) -> None:
    rig.script()
    got = rig.run(push_mode="timeout_lost")
    assert got.code == 12 and got.doc["error"]["code"] == "outcome_unknown", got
    rec = rig.rec()
    assert rec.state == "pushing" and rig.ahead() == 0
    attempted, outcome = audit_push(rig)
    assert outcome["attempt_id"] == attempted["attempt_id"]
    assert outcome["result"]["status"] == "failed" and outcome["result"]["exit_code"] == 12
    assert outcome["result"]["lower_code"] == "outcome_unknown"
    assert attention_rows(rig, "push_failed") == []  # not a failure: the outcome is unknown
    # the push that "timed out" arrives late, from the kept checkout
    (clean,) = rig.clean_dirs()
    plain_git(
        rig.world, ["push", "-q", str(rig.bare), f"HEAD:refs/heads/{BRANCH}"],
        cwd=rig.world.root / "tw" / clean,
    )  # fmt: skip
    rig.script()
    again = rig.run()
    assert again.code == 0, again
    assert rig.pushes() == 1  # the rerun pushed nothing: it recognized the landing
    assert (
        rig.rec().state == "done" and rig.ahead() == 1 and rig.rec().commit_shas == rec.commit_shas
    )


def test_a_timeout_where_nothing_landed_is_resumed_with_the_kept_commit_once(
    rig: Crashing,
) -> None:
    rig.script()
    assert rig.run(push_mode="timeout_lost").code == 12
    rig.script()
    assert rig.run().code == 0
    got = rig.rec()
    assert got.state == "done" and len(got.commit_shas) == 1 and rig.ahead() == 1
    assert rig.pushes() == 2  # the timed-out attempt, then the one resumed push


# ---- the late first push -------------------------------------------------------------------------


def killed_with_a_copy_of_the_first_commit(rig: Crashing) -> tuple[str, Path]:
    """Kill after the push intent; keep a copy of the first commit elsewhere (the straggling
    first push) and lose the clean checkout, as a cleanup would."""
    rig.script()
    rig.kill_at("after_pushing")
    (sha1,) = rig.rec().commit_shas
    (clean,) = rig.clean_dirs()
    path = rig.world.root / "tw" / clean
    late = rig.world.root / "late"
    plain_git(rig.world, ["clone", "-q", str(path), str(late)], cwd=rig.world.root)
    shutil.rmtree(path)
    return sha1, late


def test_a_late_first_push_after_a_second_confirm_is_refused_by_the_remote(rig: Crashing) -> None:
    sha1, late = killed_with_a_copy_of_the_first_commit(rig)
    rig.script()
    gone = rig.run()  # the kept checkout is gone and nothing landed: back to pending, no rebuild
    assert gone.code == 20 and gone.doc["error"]["reason"] == "remote_moved", gone
    assert rig.rec().state == "pending" and rig.ahead() == 0
    first_second = int(git_out(rig, ["log", "-1", "--format=%ct", sha1], late))
    while int(time.time()) <= first_second:  # a second commit with the same tree must differ
        time.sleep(0.05)  # (git stamps whole seconds): wait for the next second, at most one
    rig.script()
    assert rig.run().code == 0  # the second confirm: a new commit and its push
    got = rig.rec()
    assert got.state == "done" and len(got.commit_shas) == 2 and got.commit_shas[0] == sha1
    sha2 = got.commit_sha
    assert sha2 == got.commit_shas[1] != sha1 and rig.remote_ref() == sha2
    # the first push finally arrives: not a fast-forward, so the remote refuses it
    late_push = plain_git(
        rig.world, ["push", "-q", str(rig.bare), f"HEAD:refs/heads/{BRANCH}"], cwd=late,
        check=False,
    )  # fmt: skip
    assert late_push.returncode != 0  # precondition: git's own non-fast-forward rule refuses it
    assert rig.remote_ref() == sha2 and rig.ahead() == 1


def test_a_late_first_push_that_lands_before_the_second_confirm_is_recognized(
    rig: Crashing,
) -> None:
    sha1, late = killed_with_a_copy_of_the_first_commit(rig)
    rig.script()
    assert rig.run().code == 20  # nothing landed yet, checkout gone: pending
    plain_git(rig.world, ["push", "-q", str(rig.bare), f"HEAD:refs/heads/{BRANCH}"], cwd=late)
    assert rig.remote_ref() == sha1
    rig.script()
    again = rig.run()
    assert again.code == 0, again
    got = rig.rec()
    assert got.state == "done" and got.commit_sha == sha1 and got.commit_shas == (sha1,)
    assert rig.pushes() == 0 and rig.ahead() == 1  # no new commit, no push: the landing was ours
    assert rig.reply_calls() == {C1: 1, C2: 1}


# ---- the three-line ls-remote case ---------------------------------------------------------------


def decoys(rig: Crashing) -> tuple[str, str]:
    """The branches ``a/refs/heads/feat/x`` and ``zz/refs/heads/feat/x``: ``ls-remote`` of the
    pattern ``refs/heads/feat/x`` answers all three lines (a pattern matches a path tail)."""
    sha = git_out(
        rig, ["commit-tree", f"{rig.s0}^{{tree}}", "-p", rig.s0, "-m", "decoy"], rig.bare
    )  # fmt: skip
    a, z = f"refs/heads/a/refs/heads/{BRANCH}", f"refs/heads/zz/refs/heads/{BRANCH}"
    for ref in (a, z):
        plain_git(rig.world, ["update-ref", ref, sha], cwd=rig.bare)
    return sha, git_out(rig, ["rev-parse", rig.s0], rig.bare)


def test_the_three_ls_remote_lines_push_exactly_the_one_ref(rig: Crashing) -> None:
    sha, _ = decoys(rig)
    lines = git_out(rig, ["for-each-ref", "--format=%(refname)", "refs/heads"], rig.bare)
    assert lines.count(BRANCH) == 3  # the three-line case is really there
    rig.script()
    got = rig.run()
    assert got.code == 0, got
    assert rig.pushes() == 1 and rig.ahead() == 1
    assert rig.rec().commit_sha == rig.remote_ref()
    for ref in (f"a/refs/heads/{BRANCH}", f"zz/refs/heads/{BRANCH}"):
        assert rig.remote_ref(ref) == sha  # the decoys are untouched


def test_the_decoy_lines_never_stand_in_for_a_missing_ref(rig: Crashing) -> None:
    sha, _ = decoys(rig)
    plain_git(rig.world, ["update-ref", "-d", f"refs/heads/{BRANCH}"], cwd=rig.bare)
    rig.script()
    got = rig.run("confirm", rig.rid, "--actor", "human:tester", "--yes", "--verbose")
    assert got.code == 20 and got.doc["error"]["reason"] == "remote_moved", got.err
    assert got.doc["error"]["details"]["ref_missing"] is True  # absent, not another head
    assert rig.remote_ref() is None and rig.rec().state == "pending"
    assert rig.remote_ref(f"a/refs/heads/{BRANCH}") == sha


# ---- a missing round throwaway ---------------------------------------------------------------


def test_a_missing_round_throwaway_is_exit_12_and_reject_redo_starts_again(rig: Crashing) -> None:
    rig.script()
    shutil.rmtree(rig.round_root)  # wtctl's max_age or an operator's prune
    got = rig.run()
    assert got.code == 12 and got.doc["error"]["code"] == "throwaway_missing", got
    assert rig.rec().state == "pending" and rig.pushes() == 0 and rig.clean_dirs() == []
    assert rig.reply_calls() == {}
    rig.script()
    redo = rig.run("reject", rig.rid, "--redo", "--actor", "human:tester", "--yes")
    assert redo.code == 0 and redo.doc["state"] == "rejected" and redo.doc["redo"] is True, redo
    assert rig.rec().redone_at is not None
    states = sql(rig.world, "SELECT state FROM comments WHERE comment_id IN (?, ?)", C1, C2)
    assert states == [("unhandled",), ("unhandled",)]  # the next check starts a fresh round
    assert rig.run().doc["error"]["reason"] == "not_pending"


def test_a_kill_after_a_landed_push_is_recorded_from_pending_finishes_without_a_push(
    rig: Crashing,
) -> None:
    sha1, late = killed_with_a_copy_of_the_first_commit(rig)
    rig.script()
    assert rig.run().code == 20  # nothing landed yet, checkout gone: pending
    plain_git(rig.world, ["push", "-q", str(rig.bare), f"HEAD:refs/heads/{BRANCH}"], cwd=late)
    rig.script()
    rig.kill_at("after_pushed")  # the live reads found the landing: pending -> pushed, then killed
    assert rig.rec().state == "pushed" and rig.rec().commit_sha == sha1
    rig.script()
    again = rig.run()
    assert again.code == 0 and again.doc["state"] == "done", again
    assert rig.pushes() == 0 and rig.ahead() == 1 and rig.rec().commit_shas == (sha1,)
    assert rig.reply_calls() == {C1: 1, C2: 1}
