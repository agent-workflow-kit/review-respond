"""``confirm`` killed between each pair of steps 4 to 9 and run again (docs/interface.md: Confirm
order, Push, Replies, Crash recovery), with real processes.

Each case runs ``confirm`` in a child process (``tests/harness/confirm_worker.py``) that kills
itself with SIGKILL at a named point (nothing after it runs: no ``finally``, no lease release),
then runs ``confirm`` again. The remote is a real local bare repository, the clean checkout, the
commit and the push are real hardened git, the siblings are the scripted fakes. The facts that
must hold after every kill point: the branch gets exactly one commit of ours (no push is repeated
while an earlier one may have landed), every reply is posted once per dedupe key or skipped for a
named reason (none is lost), and the record ends ``done``. No call reaches a real forge."""

# ruff: noqa: F811
from __future__ import annotations

from pathlib import Path

import pytest

from review_respond.gateway import Gateway
from review_respond.store import pr_digest, pr_lease_key
from tests.confirm_crash_support import Crashing, build
from tests.harness.plugin import World
from tests.test_check import PR7, agent_spawn, write_config  # noqa: F401  (autouse)
from tests.test_confirm import _no_cleanup, _short_wait, key_of  # noqa: F401  (autouse)
from tests.test_confirm_push_cli import cfg  # noqa: F401  (a fixture)
from tests.test_record_commands import C2
from tests.test_rounds_cli import C1, Harness, config, seeded, state  # noqa: F401


@pytest.fixture
def rig(world: World, gateway: Gateway, seeded: Harness, cfg: Path) -> Crashing:
    return build(world, gateway, seeded, cfg)


# (point, nth, the record state the kill leaves)
POINTS = [
    ("after_live", 1, "pending"),
    ("after_prepush", 1, "pending"),
    ("after_diffstage", 1, "pending"),
    ("after_rebuild", 1, "pending"),
    ("after_commit", 1, "pending"),
    ("after_pushing", 1, "pushing"),
    ("before_push", 1, "pushing"),
    ("after_push", 1, "pushing"),
    ("after_pushed", 1, "pushed"),
    ("after_reply_sent", 1, "pushed"),
    ("after_reply_stored", 1, "pushed"),
    ("after_reply_stored", 2, "pushed"),
    ("before_finish", 1, "pushed"),
    ("before_cleanup", 1, "done"),
    ("after_finish", 1, "done"),
]
IDS = [f"{p}-{n}" for p, n, _ in POINTS]


def lease_free(rig: Crashing) -> bool:
    return rig.h.store.read_lease(pr_lease_key(pr_digest(PR7))) is None


@pytest.mark.parametrize(("point", "nth", "left"), POINTS, ids=IDS)
def test_a_kill_at_each_point_then_a_rerun_pushes_once_and_loses_no_reply(
    rig: Crashing, point: str, nth: int, left: str
) -> None:
    rig.script()
    rig.kill_at(point, nth)
    assert rig.rec().state == left
    if point == "after_reply_sent":  # the answer of the call died with the process
        assert rig.reply_status()[C1][0] == "unknown"
    # a kill before the cleanup (or before the finish) leaves none; after_finish ran it
    assert rig.cleanups() == ([PR7] if point == "after_finish" else [])
    # the next run takes the lease from the dead holder and resumes at the right place
    rig.script()
    again = rig.run()
    if left == "done":  # the record finished before the kill: only the decision record was lost
        assert again.code == 20 and again.doc["error"]["reason"] == "not_pending", again
    else:
        assert again.code == 0, again
        assert again.doc["state"] == "done" and again.doc["replies_posted"] == 2, again.doc
        assert len(rig.confirm_decisions()) == 1
    oks = [d for d in rig.confirm_decisions() if d["result"]["status"] == "ok"]
    # the final decision record is written after the record is done: a kill between the finish
    # and that record loses only the record (interface.md, Crash recovery)
    assert len(oks) == (0 if left == "done" else 1)
    got = rig.rec()
    assert got.state == "done" and got.commit_sha == rig.remote_ref()
    assert got.commit_shas.count(got.commit_sha) == 1
    # no kill point repeats a push: one commit of ours on the branch, one real push call
    assert rig.ahead() == 1 and rig.pushes() == 1
    # no kill point loses a reply: both posted, each key sent (twice only when the answer of the
    # first call was lost with the process, with the same key, which the forge dedupes)
    assert rig.reply_status() == {C1: ("posted", None), C2: ("posted", None)}
    sent = rig.reply_calls()
    assert sent[C1] == (2 if point == "after_reply_sent" else 1)
    assert sent[C2] == 1
    # every call of a comment carries that comment's one dedupe key
    assert rig.reply_keys() == {cid: [key_of(rig.rid, cid)] * n for cid, n in sent.items()}
    # the PR is cleaned up once when the run that finished the record got to it; a record done
    # without its cleanup (the kill before it) is left to the next ``check``, not to ``confirm``
    assert rig.cleanups() == ([] if point == "before_cleanup" else [PR7])
    if left != "done":  # a refusal at the gate never takes the lease: the dead holder's row stays
        assert lease_free(rig)


@pytest.mark.parametrize("point", ["after_rebuild", "after_diffstage"])
def test_a_kill_after_the_clean_checkout_leaves_a_recoverable_record(
    rig: Crashing, point: str
) -> None:
    rig.script()
    rig.kill_at(point)
    left = rig.rec()
    assert left.state == "pending" and left.commit_shas == ()
    leaked = left.clean_throwaway_id
    assert leaked is not None and "clean1" in rig.clean_dirs()  # the leak is recorded, not lost
    assert rig.ahead() == 0 and rig.pushes() == 0
    rig.script()
    again = rig.run()
    assert again.code == 0, again
    assert "clean1" not in rig.clean_dirs()  # step 4 removed the leak before making a new one
    assert rig.rec().state == "done" and rig.ahead() == 1 and rig.pushes() == 1


def test_a_kill_between_the_commit_and_the_push_intent_makes_a_new_commit_not_a_second_push(
    rig: Crashing,
) -> None:
    rig.script()
    rig.kill_at("after_commit")
    assert rig.rec().commit_shas == ()  # the intent was never written: nothing may have been sent
    rig.script()
    assert rig.run().code == 0
    got = rig.rec()
    assert len(got.commit_shas) == 1 and got.commit_sha == got.commit_shas[0]
    assert rig.ahead() == 1 and rig.pushes() == 1


# a comment deleted and a thread resolved while the process was dead, at each step before the
# replies: the rerun skips both with the named reasons and posts nothing
@pytest.mark.parametrize("point", ["after_live", "after_rebuild", "after_commit", "after_pushing",
                                   "after_push", "after_pushed"])  # fmt: skip
def test_a_deleted_comment_and_a_resolved_thread_after_a_kill_are_skipped_not_posted(
    rig: Crashing, point: str
) -> None:
    rig.script()
    rig.kill_at(point)
    rig.deleted, rig.resolved = {C1}, {C2}
    rig.script()
    again = rig.run()
    assert again.code == 0, again
    assert rig.reply_status() == {
        C1: ("skipped", "comment_deleted"), C2: ("skipped", "thread_resolved")
    }  # fmt: skip
    assert rig.reply_calls() == {}
    assert rig.rec().state == "done" and rig.ahead() == 1 and rig.pushes() == 1


def test_a_thread_resolved_after_the_first_reply_was_sent_skips_only_the_second(
    rig: Crashing,
) -> None:
    rig.script()
    rig.kill_at("after_reply_stored", 1)
    rig.resolved = {C2}
    rig.script()
    assert rig.run().code == 0
    assert rig.reply_status() == {C1: ("posted", None), C2: ("skipped", "thread_resolved")}
    assert rig.reply_calls() == {C1: 1}


def test_two_kills_in_a_row_still_push_once_and_post_each_reply(rig: Crashing) -> None:
    rig.script()
    rig.kill_at("after_push")  # the push landed, the record says pushing
    rig.script()
    rig.kill_at("after_reply_stored", 1)  # recognized as landed, one reply posted
    rig.script()
    assert rig.run().code == 0
    assert rig.pushes() == 1 and rig.ahead() == 1
    assert rig.reply_calls() == {C1: 1, C2: 1}


# ---- the optional thread resolve (step 9) --------------------------------------------------------


@pytest.fixture
def resolving(world: World, gateway: Gateway, seeded: Harness, cfg: Path) -> Crashing:
    write_config(
        world,
        git={"user_name": "Cfg Name", "user_email": "cfg@example.test"},
        me={"name": "Ann", "accounts": {"git.example.test": "acct-me"}},
        resolve_after_confirm=True,
    )
    crashing = build(world, gateway, seeded, cfg)
    crashing.resolving = True
    return crashing


@pytest.mark.parametrize("point", ["before_resolve", "after_resolve"])
def test_a_kill_around_the_thread_resolve_still_resolves_each_thread_once(
    resolving: Crashing, point: str
) -> None:
    rig = resolving
    rig.script()
    rig.kill_at(point)
    assert rig.rec().state == "pushed"
    assert rig.reply_status() == {C1: ("posted", None), C2: ("posted", None)}
    assert rig.resolve_calls() == (0 if point == "before_resolve" else 1)
    if point == "after_resolve":  # the forge shows what the first call did
        rig.resolved = {C1, C2}
    rig.script()
    again = rig.run()
    assert again.code == 0 and again.doc["state"] == "done", again
    # exactly one resolve call in all: a thread the forge shows resolved is never asked again
    assert rig.resolve_calls() == 1
    assert again.doc["threads_resolved"] == (2 if point == "before_resolve" else 0), again.doc
    assert rig.reply_calls() == {C1: 1, C2: 1} and rig.pushes() == 1 and rig.ahead() == 1
