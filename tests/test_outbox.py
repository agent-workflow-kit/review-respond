# ruff: noqa: F811
"""The hook outbox, queue side: every event is queued in the transaction of its cause, once per
episode, with a payload that validates against ``schemas/hooks/`` (docs/interface.md: Hooks)."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

import pytest

from review_respond import outbox, recordcmd
from review_respond.errors import CliError
from review_respond.pending import get_record
from review_respond.recordend import end_record, note_moved, queue_incomplete
from tests.harness import schemas
from tests.test_check import PR7  # noqa: F401
from tests.test_pending import record
from tests.test_rounds import C1, Env, env, store  # noqa: F401 - fixtures


def rows(env: Env, where: str = "1") -> list[dict[str, Any]]:
    found = env.store.conn.execute(
        f"SELECT seq, event_id, hook, object_type, object_id, reason, dedupe_key, payload,"
        f" delivered_at FROM outbox WHERE {where} ORDER BY seq"
    ).fetchall()
    return [
        {
            "seq": r[0], "event_id": r[1], "hook": r[2], "object_type": r[3], "object_id": r[4],
            "reason": r[5], "dedupe_key": r[6], "payload": json.loads(r[7]), "delivered": r[8],
        }
        for r in found
    ]  # fmt: skip


def reasons(env: Env) -> list[str | None]:
    return [r["reason"] for r in rows(env)]


def valid(row: dict[str, Any]) -> None:
    schemas.validate(f"review-respond/hooks/{row['hook']}.json", row["payload"])


# ---- post-pending ------------------------------------------------------------------------------


def test_post_pending_is_queued_with_the_record_and_validates(env: Env) -> None:
    record_id = record(env)
    (row,) = rows(env)
    assert row["hook"] == "post-pending" and row["object_id"] == record_id
    assert row["dedupe_key"] == f"{record_id}.recorded"
    assert re.fullmatch(r"ev-[a-z2-7]{16}", row["event_id"])
    valid(row)
    payload = row["payload"]
    assert payload["pending_id"] == record_id and payload["event"] == "recorded"
    assert "pr=" + env.pr in payload["labels"] and f"pending={record_id}" in payload["labels"]


def test_a_failed_record_insert_queues_nothing(env: Env) -> None:
    rid = env.running()

    def boom(conn: sqlite3.Connection, row: Any) -> None:
        raise CliError("internal", "no")

    with pytest.raises(CliError):
        env.rounds.to_pending(rid, extra=boom)
    assert rows(env) == []


# ---- the ends of a round ----------------------------------------------------------------------


def test_an_agent_escalation_queues_escalated_once_per_block(env: Env) -> None:
    rid = env.reach("escalated")
    (row,) = rows(env)
    assert (row["reason"], row["object_type"], row["object_id"]) == ("escalated", "round", rid)
    assert row["payload"]["details"] == {"round_id": rid, "cause": "agent"}
    assert row["dedupe_key"] == f"{rid}.escalated.0"
    valid(row)
    # a second round ending while the block stands queues nothing (not a new block)
    env.reach("failed")
    assert reasons(env) == ["escalated"]


def test_a_second_escalated_ending_while_the_block_stands_queues_nothing(env: Env) -> None:
    env.reach("escalated")
    env.reach("escalated")
    assert reasons(env) == ["escalated"]


def test_a_hook_cause_escalation_is_a_pr_event(env: Env) -> None:
    rid = env.running()
    env.rounds.to_escalated(rid, reason="r", summary="s", counted=False, cause="hook")
    (row,) = rows(env)
    assert row["object_type"] == "pr" and row["object_id"] == env.pr
    assert row["payload"]["details"] == {"cause": "hook"}
    assert row["dedupe_key"] == f"{outbox.pr_digest(env.pr)}.escalated.0"
    valid(row)


def test_a_failed_round_queues_failed_with_its_reason(env: Env) -> None:
    rid = env.reach("failed")
    (row,) = rows(env)
    assert row["reason"] == "failed"
    assert row["payload"]["details"] == {"round_id": rid, "failure_reason": "agent_failed"}
    valid(row)


def test_a_lost_job_queues_job_lost_instead_of_failed(env: Env) -> None:
    rid = env.queued()
    env.rounds.reconcile_lost(rid)
    (row,) = rows(env)
    assert row["reason"] == "job_lost" and row["payload"]["details"] == {"round_id": rid}
    valid(row)


def test_a_closed_pr_cancel_queues_pr_closed_once_per_round(env: Env) -> None:
    rid = env.reach("canceled")
    (row,) = rows(env)
    assert row["reason"] == "pr_closed" and row["object_id"] == rid
    assert row["payload"]["details"] == {"round_id": rid}
    valid(row)


def test_a_human_stop_queues_nothing(env: Env) -> None:
    rid = env.queued()
    env.rounds.request_cancel(rid, "stopped")
    env.rounds.cancel_flagged(rid)
    assert rows(env) == []


def test_the_third_read_failure_queues_failed(env: Env) -> None:
    with env.store.transaction() as conn:
        conn.execute("UPDATE prs SET read_failures = 3")
    rid = env.queued()
    env.rounds.cancel_read_failed(rid)
    (row,) = rows(env)
    assert row["reason"] == "failed" and row["payload"]["details"] == {"round_id": rid}
    valid(row)


def test_fewer_read_failures_queue_nothing(env: Env) -> None:
    with env.store.transaction() as conn:
        conn.execute("UPDATE prs SET read_failures = 1")
    env.rounds.cancel_read_failed(env.queued())
    assert rows(env) == []


# ---- episodes and once -------------------------------------------------------------------------


def attention(env: Env, **kw: Any) -> str | None:
    base: dict[str, Any] = {
        "object_type": "pr", "object_id": env.pr, "reason": "round_limit",
        "details": {"rounds": 3}, "now": 5.0,
    }  # fmt: skip
    with env.store.transaction() as conn:
        return outbox.queue_attention(conn, **{**base, **kw})


def test_the_episode_counts_earlier_events_of_the_same_object_and_reason(env: Env) -> None:
    for _ in range(3):
        attention(env)
    attention(env, reason="no_agent", details={"pr": env.pr})
    digest = outbox.pr_digest(env.pr)
    assert [r["dedupe_key"] for r in rows(env)] == [
        f"{digest}.round_limit.0",
        f"{digest}.round_limit.1",
        f"{digest}.round_limit.2",
        f"{digest}.no_agent.0",
    ]


def test_once_looks_only_at_events_of_the_same_reason(env: Env) -> None:
    attention(env, reason="no_agent", details={"pr": env.pr})
    assert attention(env, once=True) is not None  # another reason on the object does not count
    assert attention(env, once=True) is None


def test_the_episode_stays_monotonic_after_older_rows_are_gone(env: Env) -> None:
    for _ in range(3):
        attention(env)
    digest = outbox.pr_digest(env.pr)
    with env.store.transaction() as conn:
        conn.execute("DELETE FROM outbox WHERE dedupe_key = ?", (f"{digest}.round_limit.0",))
    attention(env)  # a count would give 2 again, which exists
    attention(env, reason="no_agent", details={"pr": env.pr})
    with env.store.transaction() as conn:
        conn.execute("DELETE FROM outbox WHERE reason = 'no_agent'")
    attention(env, reason="no_agent", details={"pr": env.pr})
    keys = [r["dedupe_key"] for r in rows(env)]
    assert keys == [
        f"{digest}.round_limit.1", f"{digest}.round_limit.2", f"{digest}.round_limit.3",
        f"{digest}.no_agent.0",
    ]  # fmt: skip


def test_once_queues_a_cause_a_single_time(env: Env) -> None:
    assert attention(env, once=True) is not None
    assert attention(env, once=True) is None
    assert len(rows(env)) == 1


def test_a_rolled_back_cause_leaves_no_event(env: Env) -> None:
    with pytest.raises(RuntimeError), env.store.transaction() as conn:
        outbox.queue_attention(
            conn, object_type="pr", object_id=env.pr, reason="round_limit",
            details={"rounds": 1}, now=1.0,
        )  # fmt: skip
        raise RuntimeError("the cause failed")
    assert rows(env) == []


@pytest.mark.parametrize(
    ("reason", "object_type", "details"),
    [
        ("round_limit", "pr", {}),
        ("round_limit", "pr", {"rounds": 1, "extra": 1}),
        ("round_limit", "round", {"rounds": 1}),
        ("failed", "round", {"failure_reason": "x"}),
        ("job_lost", "round", {"round_id": "rd-aaaaaaaa", "failure_reason": "job_lost"}),
        ("pr_closed", "pending", {"round_id": "rd-aaaaaaaa"}),
        ("nope", "pr", {}),
    ],
)
def test_details_are_a_closed_set(env: Env, reason: str, object_type: str, details: Any) -> None:
    with pytest.raises(ValueError), env.store.transaction() as conn:
        outbox.queue_attention(
            conn, object_type=object_type, object_id=env.pr, reason=reason, details=details,
            now=1.0,
        )  # fmt: skip
    assert rows(env) == []


def test_an_outbox_row_keeps_its_identity_and_payload(env: Env) -> None:
    attention(env)
    for column, value in (("payload", "{}"), ("dedupe_key", "x"), ("event_id", "ev-" + "a" * 16)):
        with pytest.raises(sqlite3.DatabaseError), env.store.transaction() as conn:
            conn.execute(f"UPDATE outbox SET {column} = ?", (value,))
    with env.store.transaction() as conn:
        conn.execute("UPDATE outbox SET delivered_at = 1")
    with pytest.raises(sqlite3.DatabaseError), env.store.transaction() as conn:
        conn.execute("UPDATE outbox SET delivered_at = 2")


# ---- records ---------------------------------------------------------------------------------


def test_an_expired_record_queues_pending_expired(env: Env) -> None:
    record_id = record(env)
    assert env.lease is not None
    end_record(env.lease, record_id, "expired")
    expired = rows(env, "hook = 'post-attention'")
    assert [r["reason"] for r in expired] == ["pending_expired"]
    assert expired[0]["payload"]["details"] == {"pending_id": record_id}
    valid(expired[0])


def test_a_reject_queues_nothing(env: Env) -> None:
    record_id = record(env)
    assert env.lease is not None
    end_record(env.lease, record_id, "rejected")
    assert rows(env, "hook = 'post-attention'") == []


def test_a_closed_record_queues_pr_closed(env: Env) -> None:
    record_id = record(env)
    assert env.lease is not None
    end_record(env.lease, record_id, "closed")
    (row,) = rows(env, "hook = 'post-attention'")
    assert row["reason"] == "pr_closed" and row["payload"]["details"] == {"pending_id": record_id}
    valid(row)


def test_a_failing_end_rolls_the_event_back(env: Env) -> None:
    record_id = record(env)
    assert env.lease is not None

    def boom(conn: sqlite3.Connection, rec: Any) -> None:
        raise CliError("internal", "no")

    with pytest.raises(CliError):
        end_record(env.lease, record_id, "expired", extra=boom)
    assert rows(env, "hook = 'post-attention'") == []
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and rec.state == "pending"


def test_remote_moved_fires_once_per_new_head(env: Env) -> None:
    record_id = record(env)
    assert env.lease is not None
    assert note_moved(env.lease, record_id, "b" * 40)
    assert not note_moved(env.lease, record_id, "b" * 40)
    assert note_moved(env.lease, record_id, "c" * 40)
    found = rows(env, "reason = 'remote_moved'")
    assert [r["payload"]["details"]["head_sha"] for r in found] == ["b" * 40, "c" * 40]
    assert [r["dedupe_key"] for r in found] == [f"{record_id}.remote_moved.{n}" for n in (0, 1)]
    valid(found[0])


def test_confirm_incomplete_fires_once_per_record(env: Env) -> None:
    record_id = record(env)
    assert env.lease is not None
    assert not queue_incomplete(env.lease, record_id)  # still pending: not incomplete
    with env.store.transaction() as conn:
        conn.execute("UPDATE records SET state = 'pushing'")
    assert queue_incomplete(env.lease, record_id)
    assert not queue_incomplete(env.lease, record_id)
    (row,) = rows(env, "reason = 'confirm_incomplete'")
    assert row["dedupe_key"] == f"{record_id}.confirm_incomplete.0"
    valid(row)


def test_finishing_a_record_queues_post_confirm_in_its_transaction(env: Env) -> None:
    record_id = record(env)
    assert env.lease is not None
    with env.store.transaction() as conn:
        conn.execute("UPDATE records SET state = 'pushed', commit_sha = ?", ("d" * 40,))
        conn.execute("UPDATE record_replies SET status = 'posted' WHERE position = 0")
    rec = get_record(env.store.conn, record_id)
    assert rec is not None
    with env.lease.transaction() as conn:
        recordcmd.finish_pushed(env.lease, conn, rec, env.rounds)
    (row,) = rows(env, "hook = 'post-confirm'")
    assert row["dedupe_key"] == f"{record_id}.done"
    payload = row["payload"]
    assert payload["commit_sha"] == "d" * 40 and payload["pushed"] is True
    assert payload["replies_posted"] == 1 and payload["tainted"] is True
    valid(row)


# ---- the other causes ------------------------------------------------------------------------


# ---- golden payloads --------------------------------------------------------------------------


def masked(doc: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps(doc)
    text = re.sub(r"rd-[a-z2-7]{8}", "rd-abcdefgh", text)
    text = re.sub(r"rp-[a-z2-7]{8}", "rp-abcdefgh", text)
    text = re.sub(r"ev-[a-z2-7]{16}", "ev-aaaaaaaaaaaaaaaa", text)
    return json.loads(text)  # type: ignore[no-any-return]


def test_golden_post_pending(env: Env, golden: Any) -> None:
    record(env)
    (row,) = rows(env)
    golden.hook("post-pending", masked(row["payload"]))


def test_golden_post_confirm(env: Env, golden: Any) -> None:
    record_id = record(env)
    with env.store.transaction() as conn:
        conn.execute("UPDATE records SET state = 'pushed', commit_sha = ?", ("d" * 40,))
        conn.execute("UPDATE record_replies SET status = 'posted' WHERE position = 0")
        conn.execute("UPDATE record_replies SET status = 'skipped' WHERE position = 1")
    rec = get_record(env.store.conn, record_id)
    assert rec is not None and env.lease is not None
    with env.lease.transaction() as conn:
        recordcmd.finish_pushed(env.lease, conn, rec, env.rounds)
    (row,) = rows(env, "hook = 'post-confirm'")
    golden.hook("post-confirm", masked(row["payload"]))


@pytest.mark.parametrize("name", ["escalated", "failed", "pending_expired", "remote_moved"])
def test_golden_post_attention(env: Env, golden: Any, name: str) -> None:
    if name == "escalated":
        env.reach("escalated")
    elif name == "failed":
        env.reach("failed")
    else:
        record_id = record(env)
        assert env.lease is not None
        if name == "pending_expired":
            end_record(env.lease, record_id, "expired")
        else:
            note_moved(env.lease, record_id, "b" * 40)
    (row,) = rows(env, f"reason = '{name}'")
    golden.check(
        f"hooks/post-attention-{name}",
        masked(row["payload"]),
        "review-respond/hooks/post-attention.json",
    )
