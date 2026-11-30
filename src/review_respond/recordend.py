"""``end_record``: the one function that ends a pending record (docs/interface.md: Record, Reject,
expiry and closed PRs).

``reject`` (#30), expiry and a closed or merged PR end a ``pending`` record through ``end_record``,
whether ``check`` or ``confirm`` (#32) finds the cause. The record's move to ``rejected``,
``expired`` or ``closed`` and the round's settle (``rounds.settle_pending``) are one transaction
under the PR's lease; the comments stay ``handled`` (``reject --redo`` is the caller's, after this
returns). After the commit the function logs the ``pending_state`` and ``round_state`` events and
runs ``Cleanup.run_pr`` under the same lease, so a closed PR's throwaways and forks are cleaned in
the same pass; a failed cleanup never undoes the end (the next ``check`` retries it).

``ending`` decides which cause applies to a record (expiry before a closed PR, as ``confirm``'s
steps 1 and 2 do) and ``incomplete`` lists the ``pushing`` and ``pushed`` records older than their
``pending_ttl``, which never expire and are never closed.

The ``post-attention`` hooks ``pending_expired`` (expired) and ``pr_closed`` (closed) are queued
in the end's own transaction (``outbox.record_end_step``, after the record end and the settle; an
error rolls everything back), once per record. ``note_moved`` queues ``remote_moved`` in its own
transaction. ``confirm_incomplete`` has no stored marker: ``queue_incomplete`` queues it once per
record (the outbox row is the marker).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Protocol

from . import outbox
from .errors import FATAL_CODES, CliError
from .pending import Record, get_record, has_records
from .rounds import settle_pending
from .store import Lease, cas_update, pr_digest, pr_lease_key

ENDS: Final = ("rejected", "expired", "closed")
_REASONS: Final = {"rejected": "rejected", "expired": "expired", "closed": "pr_closed"}


class _Cleanup(Protocol):
    def run_pr(self, lease: Lease, pr: str) -> object: ...


@dataclass(frozen=True)
class Ended:
    """``changed``: this call ended the record. Otherwise ``record`` is the stored row, which was
    not ``pending`` (another command got there first, or it never was)."""

    changed: bool
    record: Record


def ending(rec: Record, host_state: str, now: float) -> str | None:
    """The end a ``pending`` record is due for: ``expired`` when ``now >= expires_at``, else
    ``closed`` when the PR is not open, else None. ``pushing`` and ``pushed`` records are never
    ended (None)."""
    if rec.state != "pending":
        return None
    if now >= rec.expires_at:
        return "expired"
    if host_state != "open":
        return "closed"
    return None


def incomplete(conn: sqlite3.Connection, now: float) -> list[Record]:
    """``pushing`` and ``pushed`` records whose ``pending_ttl`` has run out
    (``confirm_incomplete``), oldest first."""
    if not has_records(conn):
        return []
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM records WHERE state IN ('pushing', 'pushed') AND expires_at <= ?"
            " ORDER BY created_at, id",
            (now,),
        )
    ]
    found = [get_record(conn, i) for i in ids]
    return [r for r in found if r is not None]


def end_record(
    lease: Lease,
    record_id: str,
    to: str,
    *,
    log: Any = None,
    cleanup: _Cleanup | None = None,
    extra: Callable[[sqlite3.Connection, Record], None] | None = None,
) -> Ended:
    """End the ``pending`` record ``record_id`` as ``to`` (``rejected``, ``expired`` or
    ``closed``) and settle its round the same way, in one transaction. ``lease`` is the record's
    PR lease (``ValueError`` for any other). A record that is not ``pending`` changes nothing
    (``Ended(changed=False)``). Raises ``not_found`` for an unknown record and ``lease_lost``
    when the lease is gone (nothing is written). ``extra`` runs in the same transaction after the
    end and the settle (``rec`` is the record as it was pending); an exception rolls all back."""
    if to not in ENDS:
        raise ValueError("a pending record ends rejected, expired or closed")
    store = lease.store
    first = get_record(store.conn, record_id)
    if first is None:
        raise CliError("not_found", "no pending record matches")
    if lease.key != pr_lease_key(pr_digest(first.pr)):
        raise ValueError("the lease is not the record's PR lease")
    now = float(store.clock.now().timestamp())
    round_moved = False
    with lease.transaction() as conn:
        rec = get_record(conn, record_id)
        assert rec is not None
        if rec.state != "pending":
            return Ended(False, rec)
        if not cas_update(
            conn, "records", "id", rec.id, rec.rev, {"state": to, "ended_at": now},
            where={"state": "pending"},
        ):  # fmt: skip
            raise CliError("internal", f"record {rec.id} changed under the write lock")
        # A pending record whose round is not pending is a corrupt state; the record still
        # ends (a stuck record would block the PR for good) and the log says so.
        round_moved = settle_pending(conn, rec.round, to, now=now)
        outbox.record_end_step(conn, rec, to, now)
        if extra is not None:
            extra(conn, rec)
    after = get_record(store.conn, record_id)
    assert after is not None
    try:
        if log is not None:
            log.emit(
                "pending_state",
                {"pending": rec.id, "from": "pending", "to": to, "reason": _REASONS[to]},
            )
            if round_moved:
                settled = {"round": rec.round, "from": "pending", "to": to, "reason": "settled"}
                log.emit("round_state", settled)
            else:
                log.warning("round_not_pending", round=rec.round, pr=rec.pr)
    finally:  # an emit error propagates, but only after the cleanup ran
        if cleanup is not None:
            cleanup_pr(cleanup, lease, rec.pr, log)
    return Ended(True, after)


def note_moved(lease: Lease, record_id: str, head_sha: str) -> bool:
    """``remote_moved`` of ``check``: store ``head_sha`` as the record's ``moved_head`` when the
    PR's head differs from the record's, from the last head noted and from every commit of ours
    (``commit_shas``), for a ``pending`` record that has a diff. True when it was stored: the
    event ``post-attention`` ``remote_moved`` is queued in the same transaction (once per head)."""
    store = lease.store
    first = get_record(store.conn, record_id)
    if first is None:
        raise CliError("not_found", "no pending record matches")
    if lease.key != pr_lease_key(pr_digest(first.pr)):
        raise ValueError("the lease is not the record's PR lease")
    with lease.transaction() as conn:
        rec = get_record(conn, record_id)
        assert rec is not None
        return note_moved_in(conn, rec, head_sha, float(store.clock.now().timestamp()))


def note_moved_in(conn: sqlite3.Connection, rec: Record, head_sha: str, now: float) -> bool:
    """``note_moved`` inside a transaction the caller holds (``rec`` read in it): the push step
    returns a record to ``pending`` and notes the head it found in that same transaction."""
    if (
        rec.state != "pending"
        or rec.diff_sha256 is None
        or head_sha in (rec.head_sha, rec.moved_head, *rec.commit_shas)
    ):
        return False
    stored = cas_update(
        conn, "records", "id", rec.id, rec.rev, {"moved_head": head_sha},
        where={"state": "pending"},
    )  # fmt: skip
    if stored:
        outbox.queue_attention(
            conn, object_type="pending", object_id=rec.id, reason="remote_moved",
            details={"pending_id": rec.id, "head_sha": head_sha}, now=now,
        )  # fmt: skip
    return stored


def cleanup_pr(cleanup: _Cleanup, lease: Lease, pr: str, log: Any) -> None:
    try:
        cleanup.run_pr(lease, pr)
    except CliError as exc:
        if exc.code in FATAL_CODES:
            raise
        _warn(log, pr, exc.code)
    except Exception as exc:  # noqa: BLE001 - the record has ended; the next check retries
        _warn(log, pr, type(exc).__name__)


def _warn(log: Any, pr: str, key: str) -> None:
    if log is not None:
        log.warning("end_cleanup_failed", key=key, pr=pr)


def queue_incomplete(lease: Lease, record_id: str) -> bool:
    """``post-attention`` ``confirm_incomplete`` for a ``pushing`` or ``pushed`` record past its
    ``pending_ttl``: queued once per record (the dedupe key is the record id and the reason, with
    no time component). True when this call queued it."""
    store = lease.store
    first = get_record(store.conn, record_id)
    if first is None:
        raise CliError("not_found", "no pending record matches")
    if lease.key != pr_lease_key(pr_digest(first.pr)):
        raise ValueError("the lease is not the record's PR lease")
    with lease.transaction() as conn:
        rec = get_record(conn, record_id)
        if rec is None or rec.state not in ("pushing", "pushed"):
            return False
        return (
            outbox.queue_attention(
                conn,
                object_type="pending",
                object_id=rec.id,
                reason="confirm_incomplete",
                details={"pending_id": rec.id},
                now=float(store.clock.now().timestamp()),
                once=True,
            )  # fmt: skip
            is not None
        )
