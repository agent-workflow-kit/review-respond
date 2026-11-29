# ruff: noqa: F811
"""The cleanup against the records table (docs/interface.md: Cleanup): a throwaway of a round
whose record is still open is never removed, whatever state the round row says, and a clean
checkout is never removed while its record is ``pushing``."""

from __future__ import annotations

import pytest

from review_respond import diffstore
from review_respond.artifact import Artifact, Reply
from review_respond.cleanup import Cleanup
from review_respond.diffstore import Stats, StoredDiff
from review_respond.pending import insert_record, new_record_id, store_files
from review_respond.store import Store, round_lease_key
from tests.harness.fakes import Fakes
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
from tests.test_rounds import C1, Env

CLEAN = "wt-cleanaa2"


def with_record(env: Env, store: Store, *, clean: bool = False) -> tuple[str, str]:
    """A pending round holding a real record; optionally a leaked clean checkout row."""
    rid = ended(env, "running")
    if clean:
        lease = store.try_acquire(round_lease_key(rid), heartbeat=None)
        assert lease is not None
        diffstore.record_clean(lease, rid, CLEAN, 1.0)
        lease.release()
    art = Artifact("m", (Reply(C1, "ok"),), (), (), "msg")
    stored = StoredDiff(b"", None, Stats(0, 0, 0), (), ())
    record_id = new_record_id()
    assert store.source is not None
    files = store_files(store.source, record_id, stored, art)
    env.rounds.to_pending(
        rid,
        extra=lambda conn, row: insert_record(
            conn, record_id=record_id, round_id=rid, repo="h/o/r", artifact=art, stored=stored,
            files=files, delivered=row.comment_ids, ttl_seconds=60.0, now=1.0,
        ),
    )  # fmt: skip
    return rid, record_id


def settle_round_only(env: Env, rid: str) -> None:
    """The round row alone goes terminal (what a bug or a hand edit could do): the record stays."""
    with env.store.transaction() as conn:
        conn.execute("UPDATE rounds SET state = 'rejected', ended_at = 1 WHERE id = ?", (rid,))


def end_record(store: Store, record_id: str, to: str = "rejected") -> None:
    with store.transaction() as conn:
        conn.execute("UPDATE records SET state = ?, ended_at = 1 WHERE id = ?", (to, record_id))


def test_a_pending_round_with_an_open_record_keeps_its_throwaway(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    with_record(env, store)
    assert cleaner.prs_with_work() == []
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert not fakes.calls("wtctl")


@pytest.mark.parametrize("record_state", ["pending", "pushing", "pushed"])
def test_a_round_row_that_is_terminal_does_not_release_an_open_records_throwaway(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes, record_state: str
) -> None:
    rid, record_id = with_record(env, store)
    with store.transaction() as conn:
        conn.execute("UPDATE records SET state = ? WHERE id = ?", (record_state, record_id))
    settle_round_only(env, rid)
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)  # (the terminal round's fork is marked: not a throwaway)
    assert not fakes.calls("wtctl") and rows(store) == {}


def test_the_throwaway_goes_once_the_record_has_ended(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid, record_id = with_record(env, store)
    settle_round_only(env, rid)
    end_record(store, record_id)
    assert cleaner.prs_with_work() == [env.pr]
    script_show(fakes, WT1, rid)
    script_remove(fakes, WT1, rid)
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).removed == [WT1]


@pytest.mark.parametrize(("record_state", "removed"), [("pending", True), ("pushing", False)])
def test_a_clean_checkout_is_removed_in_pending_and_never_in_pushing(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes, record_state: str, removed: bool
) -> None:
    rid, record_id = with_record(env, store, clean=True)
    with store.transaction() as conn:
        conn.execute("UPDATE records SET state = ? WHERE id = ?", (record_state, record_id))
    assert cleaner.prs_with_work() == ([env.pr] if removed else [])
    if removed:
        script_show(fakes, CLEAN, rid, role="clean")
        script_remove(fakes, CLEAN, rid)
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert (report.removed == [CLEAN]) is removed
    assert bool(remove_calls(fakes)) is removed


def test_a_clean_checkout_of_a_pushed_record_is_removed(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid, record_id = with_record(env, store, clean=True)
    with store.transaction() as conn:
        conn.execute("UPDATE records SET state = 'pushed' WHERE id = ?", (record_id,))
    script_show(fakes, CLEAN, rid, role="clean")
    script_remove(fakes, CLEAN, rid)
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).removed == [CLEAN]


def test_the_records_table_exists(store: Store) -> None:
    tables = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master")}
    assert {"records", "record_replies"} <= tables
