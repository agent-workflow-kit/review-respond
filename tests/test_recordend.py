# ruff: noqa: F811
"""``end_record``: reject, expiry and a closed PR end a pending record and settle its round in one
transaction (docs/interface.md: Record, Reject, expiry and closed PRs)."""

from __future__ import annotations

from typing import Any

import pytest

from review_respond import pending, recordend
from review_respond.errors import CliError
from review_respond.pending import get_record
from review_respond.recordend import end_record, ending
from review_respond.store import Store, pr_digest, pr_lease_key, round_lease_key
from tests.test_check import PR7  # noqa: F401
from tests.test_pending import record
from tests.test_rounds import C1, C2, Env, FakeLog, env, store  # noqa: F401 - fixtures


def state_of(env: Env, record_id: str) -> str:
    rec = get_record(env.store.conn, record_id)
    assert rec is not None
    return rec.state


@pytest.mark.parametrize("to", ["rejected", "expired", "closed"])
def test_the_record_and_its_round_end_together(env: Env, to: str) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.lease is not None
    out = end_record(env.lease, record_id, to)
    assert out.changed and out.record.state == to
    ended = get_record(env.store.conn, record_id)
    assert ended is not None and ended.state == to and ended.ended_at is not None
    assert env.row(rec.round).state == to
    assert env.row(rec.round).ended_at == ended.ended_at


@pytest.mark.parametrize("to", ["rejected", "expired", "closed"])
def test_the_comments_stay_handled(env: Env, to: str) -> None:
    record_id = record(env)
    assert env.lease is not None
    end_record(env.lease, record_id, to)
    assert env.comment(C1)[0] == "handled" and env.comment(C2)[0] == "handled"


def test_a_redo_after_expiry_unhandles_the_comments_once(env: Env) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.lease is not None
    end_record(env.lease, record_id, "expired")
    with env.store.transaction() as conn:
        assert sorted(env.hs.redo(env.pr, rec.round, conn=conn)) == [C1, C2]
        assert env.hs.redo(env.pr, rec.round, conn=conn) == []
    assert env.comment(C1)[0] == "unhandled"


def test_a_failed_settle_leaves_the_record_pending(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_id = record(env)

    def boom(*a: Any, **k: Any) -> bool:
        raise CliError("internal", "boom")

    monkeypatch.setattr(recordend, "settle_pending", boom)
    assert env.lease is not None
    with pytest.raises(CliError):
        end_record(env.lease, record_id, "rejected")
    assert state_of(env, record_id) == "pending"
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.row(rec.round).state == "pending"


@pytest.mark.parametrize("state", ["pushing", "pushed", "done", "rejected", "expired", "closed"])
def test_only_a_pending_record_ends(env: Env, state: str) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.lease is not None
    with env.store.transaction() as conn:
        if state in ("pushing", "pushed"):
            conn.execute("UPDATE records SET state = ? WHERE id = ?", (state, record_id))
        elif state == "done":
            conn.execute("UPDATE records SET state = 'pushed' WHERE id = ?", (record_id,))
            conn.execute(
                "UPDATE records SET state = 'done', ended_at = 5 WHERE id = ?", (record_id,)
            )
        else:
            conn.execute(
                "UPDATE records SET state = ?, ended_at = 5 WHERE id = ?", (state, record_id)
            )
    out = end_record(env.lease, record_id, "rejected")
    assert not out.changed and out.record.state == state
    assert state_of(env, record_id) == state
    assert env.row(rec.round).state == "pending"  # the round was not touched


@pytest.mark.parametrize("to", ["done", "pushed", "pushing", "pending", "confirmed", "bogus"])
def test_a_target_other_than_the_three_ends_is_a_value_error(env: Env, to: str) -> None:
    record_id = record(env)
    assert env.lease is not None
    with pytest.raises(ValueError):
        end_record(env.lease, record_id, to)
    assert state_of(env, record_id) == "pending"


def test_an_unknown_record_is_not_found(env: Env) -> None:
    assert env.lease is not None
    with pytest.raises(CliError) as err:
        end_record(env.lease, "rp-aaaaaaaa", "rejected")
    assert err.value.code == "not_found"


def test_another_leases_key_is_refused(env: Env, store: Store) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None
    other = store.try_acquire(round_lease_key(rec.round), heartbeat=None)
    assert other is not None
    try:
        with pytest.raises(ValueError):
            end_record(other, record_id, "rejected")
    finally:
        other.release()
    assert state_of(env, record_id) == "pending"


def test_a_lost_lease_writes_nothing(env: Env) -> None:
    record_id = record(env)
    assert env.lease is not None
    with env.store.transaction() as conn:
        conn.execute("DELETE FROM leases WHERE key = ?", (pr_lease_key(pr_digest(PR7)),))
    with pytest.raises(CliError) as err:
        end_record(env.lease, record_id, "rejected")
    assert err.value.code == "lease_lost"
    assert state_of(env, record_id) == "pending"


def test_the_events_are_logged_after_the_commit(env: Env) -> None:
    record_id = record(env)
    log = FakeLog()
    assert env.lease is not None
    end_record(env.lease, record_id, "expired", log=log)  # type: ignore[arg-type]
    end_record(env.lease, record_id, "expired", log=log)  # no change: no event
    assert [(e, f["from"], f["to"], f["reason"]) for e, f in log.events] == [
        ("pending_state", "pending", "expired", "expired"),
        ("round_state", "pending", "expired", "settled"),
    ]
    assert log.events[0][1]["pending"] == record_id


class FakeCleanup:
    def __init__(self, error: BaseException | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.error = error
        self.seen: list[str] = []

    def run_pr(self, lease: Any, pr: str) -> None:
        self.calls.append((lease.key, pr))
        self.seen.append(self.state())
        if self.error is not None:
            raise self.error

    state = staticmethod(lambda: "")


def test_the_cleanup_runs_once_after_the_commit_under_the_same_lease(env: Env) -> None:
    record_id = record(env)
    cleaner = FakeCleanup()
    cleaner.state = lambda: state_of(env, record_id)  # type: ignore[method-assign]
    assert env.lease is not None
    end_record(env.lease, record_id, "closed", cleanup=cleaner)  # type: ignore[arg-type]
    end_record(env.lease, record_id, "closed", cleanup=cleaner)  # nothing ended: no cleanup
    assert cleaner.calls == [(pr_lease_key(pr_digest(PR7)), PR7)]
    assert cleaner.seen == ["closed"]


def test_a_failing_cleanup_does_not_undo_the_end_and_is_logged(env: Env) -> None:
    record_id = record(env)
    seen: list[tuple[str, dict[str, Any]]] = []

    class Log(FakeLog):
        def warning(self, code: str, **kw: Any) -> bool:
            seen.append((code, kw))
            return True

    assert env.lease is not None
    out = end_record(
        env.lease, record_id, "rejected", log=Log(),  # type: ignore[arg-type]
        cleanup=FakeCleanup(RuntimeError("wtctl exploded")),  # type: ignore[arg-type]
    )  # fmt: skip
    assert out.changed and state_of(env, record_id) == "rejected"
    assert seen == [("end_cleanup_failed", {"key": "RuntimeError", "pr": PR7})]


@pytest.mark.parametrize("code", ["lease_lost", "state_unsafe", "version_skew"])
def test_a_fatal_cleanup_error_propagates_after_the_end(env: Env, code: str) -> None:
    record_id = record(env)
    assert env.lease is not None
    with pytest.raises(CliError) as err:
        end_record(
            env.lease, record_id, "rejected",
            cleanup=FakeCleanup(CliError(code, "x")),  # type: ignore[arg-type]
        )  # fmt: skip
    assert err.value.code == code and state_of(env, record_id) == "rejected"


# ---- ending: which cause applies -------------------------------------------------------------


def test_ending_picks_expiry_before_a_closed_pr_and_neither_while_valid(env: Env) -> None:
    record_id = record(env)  # created at 1000, expires 1000 + 7d
    rec = get_record(env.store.conn, record_id)
    assert rec is not None
    soon = rec.expires_at - 1
    assert ending(rec, "open", soon) is None
    assert ending(rec, "open", rec.expires_at) == "expired"  # now >= expires
    assert ending(rec, "closed", soon) == "closed"
    assert ending(rec, "merged", soon) == "closed"
    assert ending(rec, "closed", rec.expires_at) == "expired"
    assert ending(rec, "open", rec.expires_at + 10**9) == "expired"


@pytest.mark.parametrize("state", ["pushing", "pushed"])
def test_ending_never_ends_pushing_or_pushed(env: Env, state: str) -> None:
    record_id = record(env)
    with env.store.transaction() as conn:
        conn.execute("UPDATE records SET state = ? WHERE id = ?", (state, record_id))
    rec = get_record(env.store.conn, record_id)
    assert rec is not None
    assert ending(rec, "closed", rec.expires_at + 10**9) is None


def test_incomplete_lists_old_pushing_and_pushed_records_only(env: Env) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None
    assert recordend.incomplete(env.store.conn, rec.expires_at + 1) == []  # pending: expiry's
    with env.store.transaction() as conn:
        conn.execute("UPDATE records SET state = 'pushing' WHERE id = ?", (record_id,))
    assert recordend.incomplete(env.store.conn, rec.expires_at - 1) == []
    assert [r.id for r in recordend.incomplete(env.store.conn, rec.expires_at)] == [record_id]
    assert pending.record_open(env.store.conn, PR7)


# ---- the extra seam (same-transaction hook queue) --------------------------------------------


def test_extra_runs_in_the_same_transaction_and_sees_the_ended_rows(env: Env) -> None:
    record_id = record(env)
    seen: list[tuple[str, str]] = []

    def extra(conn: Any, rec: pending.Record) -> None:
        seen.append(
            (
                conn.execute("SELECT state FROM records WHERE id = ?", (rec.id,)).fetchone()[0],
                conn.execute("SELECT state FROM rounds WHERE id = ?", (rec.round,)).fetchone()[0],
            )
        )

    assert env.lease is not None
    end_record(env.lease, record_id, "closed", extra=extra)
    end_record(env.lease, record_id, "closed", extra=extra)  # nothing ended: no extra
    assert seen == [("closed", "closed")]


def test_a_failing_extra_rolls_the_end_back(env: Env) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.lease is not None

    def extra(conn: Any, r: pending.Record) -> None:
        raise CliError("internal", "boom")

    with pytest.raises(CliError):
        end_record(env.lease, record_id, "expired", extra=extra)
    assert state_of(env, record_id) == "pending"
    assert env.row(rec.round).state == "pending"


def test_a_raising_log_does_not_skip_the_cleanup(env: Env) -> None:
    record_id = record(env)
    cleaner = FakeCleanup()

    class Boom(FakeLog):
        def emit(self, event: str, fields: Any, *, level: str = "info") -> bool:
            raise CliError("state_unsafe", "log file unsafe")

    assert env.lease is not None
    with pytest.raises(CliError) as err:
        end_record(
            env.lease, record_id, "closed", log=Boom(),  # type: ignore[arg-type]
            cleanup=cleaner,  # type: ignore[arg-type]
        )  # fmt: skip
    assert err.value.code == "state_unsafe"
    assert state_of(env, record_id) == "closed"
    assert cleaner.calls == [(pr_lease_key(pr_digest(PR7)), PR7)]


def test_a_round_that_is_not_pending_still_ends_the_record_and_warns(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_id = record(env)
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.lease is not None
    monkeypatch.setattr(recordend, "settle_pending", lambda *a, **k: False)
    seen: list[tuple[str, dict[str, Any]]] = []

    class Log(FakeLog):
        def warning(self, code: str, **kw: Any) -> bool:
            seen.append((code, kw))
            return True

    log = Log()
    out = end_record(env.lease, record_id, "expired", log=log)  # type: ignore[arg-type]
    assert out.changed and state_of(env, record_id) == "expired"
    assert env.row(rec.round).state == "pending"
    assert seen == [("round_not_pending", {"round": rec.round, "pr": PR7})]
    assert [e for e, _ in log.events] == ["pending_state"]
