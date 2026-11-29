# ruff: noqa: F811
"""The cleanup of the clean checkouts of record time (``role=clean`` rows that
``diffstore.record_clean`` writes): a leak of the stage is removed once the round is no longer
queued or running, never while it runs, and only when wtctl says the record is that round's
clean checkout."""

from __future__ import annotations

from review_respond import diffstore
from review_respond.cleanup import Cleanup
from review_respond.store import Store, round_lease_key
from tests.harness.fakes import Fakes
from tests.harness.throwaways import record
from tests.test_cleanup import (
    WT1,
    cleaner,  # noqa: F401 - fixture
    ended,
    env,  # noqa: F401 - fixture
    remove_calls,
    rows,
    script_remove,
    script_show,
    store,  # noqa: F401 - fixture
)
from tests.test_rounds import Env

CLEAN = "wt-cleanaa2"


def leak(env: Env, store: Store, end: str) -> str:
    rid = ended(env, "running", wt=None)
    lease = store.try_acquire(round_lease_key(rid), heartbeat=None)
    assert lease is not None
    diffstore.record_clean(lease, rid, CLEAN, 1.0)
    lease.release()
    if end != "running":
        env.rounds.to_failed(rid, "diff_failed", counted=True)
    return rid


def test_a_leaked_clean_checkout_is_removed_once_the_round_is_over(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = leak(env, store, "failed")
    assert cleaner.prs_with_work() == [env.pr]
    script_show(fakes, CLEAN, rid, role="clean")
    script_remove(fakes, CLEAN, rid)
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.removed == [CLEAN]
    assert rows(store) == {CLEAN: ("removed", 0)}
    assert cleaner.prs_with_work() == []


def test_a_clean_checkout_of_a_running_round_is_never_touched(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    leak(env, store, "running")
    assert cleaner.prs_with_work() == []
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.removed == [] and not fakes.calls("wtctl")
    assert rows(store) == {CLEAN: ("pending", 0)}


def test_a_clean_checkout_whose_record_is_not_ours_is_skipped_not_removed(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = leak(env, store, "failed")
    # wtctl's record carries the round's labels but role=round: not the clean checkout
    fakes.script(
        "wtctl", "show", json=record(CLEAN, rid, role="round"),
        match={"positionals": {"selector": CLEAN}},
    )  # fmt: skip
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.skipped == [CLEAN] and not remove_calls(fakes)
    assert rows(store) == {CLEAN: ("skipped", 0)}


def test_the_round_throwaway_and_the_clean_checkout_are_both_handled(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "running")  # WT1 recorded on the round
    lease = store.try_acquire(round_lease_key(rid), heartbeat=None)
    assert lease is not None
    diffstore.record_clean(lease, rid, CLEAN, 1.0)
    lease.release()
    env.rounds.to_failed(rid, "diff_failed", counted=True)
    script_show(fakes, WT1, rid)
    script_remove(fakes, WT1, rid)
    script_show(fakes, CLEAN, rid, role="clean")
    script_remove(fakes, CLEAN, rid)
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert sorted(report.removed) == sorted([WT1, CLEAN])


def test_a_pass_looks_at_no_more_than_max_per_pr_throwaways_in_all(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    from review_respond.cleanup import MAX_PER_PR

    rid = ended(env, "running")  # WT1 recorded on the round
    lease = store.try_acquire(round_lease_key(rid), heartbeat=None)
    assert lease is not None
    ids = [f"wt-cleana{'abcde'[i // 6]}{'234567'[i % 6]}" for i in range(25)]
    for i, wt in enumerate(ids):
        diffstore.record_clean(lease, rid, wt, float(i))
    lease.release()
    env.rounds.to_failed(rid, "diff_failed", counted=True)
    script_show(fakes, WT1, rid)
    script_remove(fakes, WT1, rid)
    for wt in ids[: MAX_PER_PR - 1]:  # only these may be asked for
        script_show(fakes, wt, rid, role="clean")
        script_remove(fakes, wt, rid)
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert len(report.removed) == MAX_PER_PR
    assert WT1 in report.removed  # the round throwaway goes first, then the oldest clean rows
    assert report.removed[1:] == ids[: MAX_PER_PR - 1]
