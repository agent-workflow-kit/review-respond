"""The hook outbox: the queue side (docs/interface.md: Hooks).

The post hooks (``post-pending``, ``post-attention``, ``post-confirm``) are delivered at least once,
in order per object. A row is queued **inside the transaction that creates its cause** (a block
set, a record recorded or ended, a new head seen), so a crash can neither lose an event nor fire
it twice: a cause happens once, and a redelivery sends the stored payload again with the same
``event_id`` and ``dedupe_key``. Delivery itself is ``hooks.py``.

Every function here takes the caller's open write transaction (``Lease.transaction``) and writes
nothing else. Payloads hold ids, enums, counts and fixed phrases, never comment, reply, diff or
message text: the sources are the stored rows' ids and numbers only.

``dedupe_key`` is ``<object id or PR digest>.<reason>.<episode>`` for ``post-attention`` (the
episode is one more than the highest episode already used for the same object and reason (0 for
the first), so a block that is set again after a human cleared it is a new episode, also after
``prune`` removed the older rows), ``rp-<id>.recorded`` and ``rp-<id>.done``.
``once=True`` queues an event at most once per object and reason (``confirm_incomplete``, whose
cause has no stored marker, and the one-time ``pr_closed``/``ineligible_comment`` events).

Judgment calls (docs/design.md): ``reads_third_party`` and ``tainted`` are true on every payload
that has them in 0.x (the respond kind reads third-party text and every object derives from a
round of it).
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from . import labels as labels_mod
from .audit import format_ts
from .store import pr_digest

if TYPE_CHECKING:
    from .pending import Record
    from .rounds import RoundRow

TOOL: Final = "review-respond"
_ALPHABET: Final = "abcdefghijklmnopqrstuvwxyz234567"
MAX_ID_ATTEMPTS: Final = 8

# reason -> the object types it may use, and the exact `details` keys (required, optional).
_DETAILS: Final[dict[str, tuple[frozenset[str], dict[frozenset[str], frozenset[str]]]]] = {}


def _spec(
    reason: str,
    objects: set[str],
    required: set[str],
    optional: set[str] = frozenset(),  # type: ignore[assignment]
) -> None:
    _DETAILS[reason] = (frozenset(objects), {frozenset(required): frozenset(optional)})


_spec("escalated", {"round", "pr"}, {"cause"}, {"round_id"})
_spec("failed", {"round"}, {"round_id"}, {"failure_reason"})
_spec("job_lost", {"round"}, {"round_id"})
_spec("round_limit", {"pr"}, {"rounds"})
_spec("ineligible_comment", {"pr"}, {"comment_count"})
_spec("no_agent", {"pr"}, {"pr"})
_spec("pending_expired", {"pending"}, {"pending_id"})
_spec("confirm_incomplete", {"pending"}, {"pending_id"})
_spec("remote_moved", {"pending"}, {"pending_id", "head_sha"})
_spec("push_failed", {"pending"}, {"pending_id", "comment_count"})
_spec("reply_failed", {"pending"}, {"pending_id", "comment_count"})
_spec("teardown_refused", {"pr"}, {"agent_id"})
# pr_closed names the pending record or the round that ended
_DETAILS["pr_closed"] = (
    frozenset({"pending", "round"}),
    {frozenset({"pending_id"}): frozenset(), frozenset({"round_id"}): frozenset()},
)

REASONS: Final = frozenset(_DETAILS)
SUMMARY_MAX: Final = 256


def new_event_id() -> str:
    """``ev-`` plus 16 random characters of ``[a-z2-7]`` (80 bits)."""
    return "ev-" + "".join(secrets.choice(_ALPHABET) for _ in range(16))


def _check_details(reason: str, object_type: str, details: dict[str, Any]) -> None:
    if reason not in _DETAILS:
        raise ValueError(f"unknown post-attention reason {reason!r}")
    objects, shapes = _DETAILS[reason]
    if object_type not in objects:
        raise ValueError(f"{reason} is not raised on a {object_type}")
    keys = frozenset(details)
    for required, optional in shapes.items():
        if required <= keys <= required | optional:
            return
    raise ValueError(f"the details of {reason} do not match the closed set: {sorted(keys)}")


# ---- the object's identity ----------------------------------------------------------------


def _labels(items: list[tuple[str, str]]) -> list[str]:
    kept = [f"{k}={v}" for k, v in items if labels_mod.value_ok(v)]
    return list(dict.fromkeys(kept))[:32]


def _context(conn: sqlite3.Connection, object_type: str, object_id: str) -> tuple[str, list[str]]:
    """``(repo id, labels)`` of an object, read from the stored rows."""
    if object_type == "round":
        row = conn.execute(
            "SELECT r.pr, p.repo FROM rounds r JOIN prs p ON p.pr = r.pr WHERE r.id = ?",
            (object_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"round {object_id} is not stored")
        fork = labels_mod.fork_labels(pr=row[0], repo_id=row[1], round_id=object_id)
        return row[1], _labels(list(fork.labels))
    if object_type == "pending":
        row = conn.execute(
            "SELECT pr, repo, round FROM records WHERE id = ?", (object_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"record {object_id} is not stored")
        items = [("pr", row[0]), ("repo", row[1]), ("round", row[2]), ("pending", object_id)]
        return row[1], _labels(items)
    row = conn.execute("SELECT repo FROM prs WHERE pr = ?", (object_id,)).fetchone()
    if row is None:
        raise ValueError(f"PR {object_id} is not stored")
    return row[0], _labels([("pr", object_id), ("repo", row[0])])


def pending_context(conn: sqlite3.Connection, record_id: str) -> tuple[str, list[str]]:
    """The repo id and the labels of a pending record (the payload of ``pre-push``)."""
    return _context(conn, "pending", record_id)


def _key_part(object_type: str, object_id: str) -> str:
    return pr_digest(object_id) if object_type == "pr" else object_id


def _envelope(
    conn: sqlite3.Connection, hook: str, object_type: str, object_id: str, event_id: str
) -> dict[str, Any]:
    repo, labels = _context(conn, object_type, object_id)
    return {
        "tool": TOOL,
        "hook": hook,
        "object_type": object_type,
        "object_id": object_id,
        "repo": repo,
        "labels": labels,
        "event_id": event_id,
    }


# ---- queueing -----------------------------------------------------------------------------


def _insert(
    conn: sqlite3.Connection,
    *,
    hook: str,
    object_type: str,
    object_id: str,
    reason: str | None,
    key_for: Any,
    build: Any,
    now: float,
) -> str:
    """Insert one row with a fresh event id; ``key_for(conn)`` gives the dedupe key and
    ``build(event_id)`` the payload."""
    for _ in range(MAX_ID_ATTEMPTS):
        event_id = new_event_id()
        if conn.execute("SELECT 1 FROM outbox WHERE event_id = ?", (event_id,)).fetchone() is None:
            break
    else:
        raise ValueError("could not find a free event id")
    key = key_for(conn)
    payload = build(event_id)
    payload["dedupe_key"] = key
    conn.execute(
        "INSERT INTO outbox (event_id, hook, object_type, object_id, reason, dedupe_key, payload,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (event_id, hook, object_type, object_id, reason, key,
         json.dumps(payload, separators=(",", ":"), sort_keys=True), now),
    )  # fmt: skip
    return event_id


def has_attention(conn: sqlite3.Connection, object_id: str, reason: str) -> bool:
    """Whether a ``post-attention`` event of this object and reason was ever queued."""
    return (
        conn.execute(
            "SELECT 1 FROM outbox WHERE hook = 'post-attention' AND object_id = ? AND reason = ?",
            (object_id, reason),
        ).fetchone()
        is not None
    )


def queue_attention(
    conn: sqlite3.Connection,
    *,
    object_type: str,
    object_id: str,
    reason: str,
    details: dict[str, Any],
    now: float,
    once: bool = False,
) -> str | None:
    """Queue one ``post-attention`` event in the caller's transaction; returns its event id, or
    None when ``once`` is set and an event of this object and reason exists."""
    _check_details(reason, object_type, details)
    if once and has_attention(conn, object_id, reason):
        return None

    def key_for(c: sqlite3.Connection) -> str:
        part = _key_part(object_type, object_id)
        prefix = f"{part}.{reason}."
        used = [
            int(row[0][len(prefix) :])
            for row in c.execute(
                "SELECT dedupe_key FROM outbox WHERE hook = 'post-attention' AND object_id = ?"
                " AND reason = ?",
                (object_id, reason),
            )
            if row[0].startswith(prefix) and row[0][len(prefix) :].isdigit()
        ]
        return f"{prefix}{max(used) + 1 if used else 0}"

    def build(event_id: str) -> dict[str, Any]:
        payload = _envelope(conn, "post-attention", object_type, object_id, event_id)
        payload.update(reason=reason, details=dict(details), reads_third_party=True, tainted=True)
        return payload

    return _insert(
        conn, hook="post-attention", object_type=object_type, object_id=object_id,
        reason=reason, key_for=key_for, build=build, now=now,
    )  # fmt: skip


def _record_row(conn: sqlite3.Connection, record_id: str) -> sqlite3.Row | tuple[Any, ...]:
    row = conn.execute(
        "SELECT pr, changed_files, deleted_files, diff_files, diff_additions, diff_deletions,"
        " expires_at, commit_sha, diff_sha256 FROM records WHERE id = ?",
        (record_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"record {record_id} is not stored")
    return row  # type: ignore[no-any-return]


def queue_post_pending(conn: sqlite3.Connection, record_id: str, now: float) -> str:
    """``post-pending`` for a record just inserted (call it in the insert's transaction)."""
    row = _record_row(conn, record_id)
    changed, deleted = json.loads(row[1]), json.loads(row[2])
    replies = conn.execute(
        "SELECT count(*) FROM record_replies WHERE record = ?", (record_id,)
    ).fetchone()[0]
    action = "push_and_reply" if changed or deleted else "reply"
    summary = (
        f"A pending confirmation was recorded: {row[3]} files changed, {len(deleted)} deleted, "
        f"{replies} replies"
    )

    def build(event_id: str) -> dict[str, Any]:
        payload = _envelope(conn, "post-pending", "pending", record_id, event_id)
        payload.update(
            pending_id=record_id, action=action, event="recorded", files_changed=row[3],
            files_deleted=len(deleted), additions=row[4], deletions=row[5], reply_count=replies,
            summary=summary[:SUMMARY_MAX],
            expires=format_ts(datetime.fromtimestamp(row[6], UTC)),
            reads_third_party=True, tainted=True,
        )  # fmt: skip
        return payload

    return _insert(
        conn, hook="post-pending", object_type="pending", object_id=record_id, reason=None,
        key_for=lambda _c: f"{record_id}.recorded", build=build, now=now,
    )  # fmt: skip


def queue_post_confirm(conn: sqlite3.Connection, record_id: str, now: float) -> str:
    """``post-confirm`` for a record that reached ``done`` (call it in that transaction)."""
    row = _record_row(conn, record_id)
    counts = dict(
        conn.execute(
            "SELECT status, count(*) FROM record_replies WHERE record = ? GROUP BY status",
            (record_id,),
        ).fetchall()
    )

    def build(event_id: str) -> dict[str, Any]:
        payload = _envelope(conn, "post-confirm", "pending", record_id, event_id)
        payload.update(
            pending_id=record_id, pr=row[0], commit_sha=row[7], pushed=row[8] is not None,
            replies_posted=counts.get("posted", 0), replies_skipped=counts.get("skipped", 0),
            reads_third_party=True, tainted=True,
        )  # fmt: skip
        return payload

    return _insert(
        conn, hook="post-confirm", object_type="pending", object_id=record_id, reason=None,
        key_for=lambda _c: f"{record_id}.done", build=build, now=now,
    )  # fmt: skip


# ---- the causes that queue by themselves ------------------------------------------------------


def end_step(conn: sqlite3.Connection, row: RoundRow, new_block: bool) -> None:
    """The ``extra`` step of every transition that ends a round (``Rounds._run``): the
    ``post-attention`` events of the end, in the ending transaction. An event for a block is
    queued only when this call set the block (``new_block``: the once-per-episode rule)."""
    now = row.ended_at if row.ended_at is not None else time.time()
    if row.state == "escalated" and new_block:
        if row.escalation_cause == "hook":
            queue_attention(
                conn, object_type="pr", object_id=row.pr, reason="escalated",
                details={"cause": "hook"}, now=now,
            )  # fmt: skip
        else:
            queue_attention(
                conn, object_type="round", object_id=row.id, reason="escalated",
                details={"round_id": row.id, "cause": "agent"}, now=now,
            )  # fmt: skip
    elif row.state == "failed" and new_block:
        if row.failure_reason == "job_lost":
            queue_attention(
                conn, object_type="round", object_id=row.id, reason="job_lost",
                details={"round_id": row.id}, now=now,
            )  # fmt: skip
        else:
            more = {} if row.failure_reason is None else {"failure_reason": row.failure_reason}
            queue_attention(
                conn, object_type="round", object_id=row.id, reason="failed",
                details={"round_id": row.id, **more}, now=now,
            )  # fmt: skip
    elif row.state == "canceled":
        if row.cancel_reason == "pr_closed":
            queue_attention(
                conn, object_type="round", object_id=row.id, reason="pr_closed",
                details={"round_id": row.id}, now=now, once=True,
            )  # fmt: skip
        elif row.cancel_reason == "read_failed" and new_block:
            # the third failed read in a row set block `failed`
            queue_attention(
                conn, object_type="round", object_id=row.id, reason="failed",
                details={"round_id": row.id}, now=now,
            )  # fmt: skip


def record_end_step(conn: sqlite3.Connection, record: Record, to: str, now: float) -> None:
    """``recordend.end_record``: ``pending_expired`` for an expiry and ``pr_closed`` for a closed
    PR (a reject is the human's own act and raises nothing)."""
    if to == "expired":
        queue_attention(
            conn, object_type="pending", object_id=record.id, reason="pending_expired",
            details={"pending_id": record.id}, now=now, once=True,
        )  # fmt: skip
    elif to == "closed":
        queue_attention(
            conn, object_type="pending", object_id=record.id, reason="pr_closed",
            details={"pending_id": record.id}, now=now, once=True,
        )  # fmt: skip


# ---- the payloads of the pre hooks (never queued: they are sent once, on stdin) ----------------


def pre_round_payload(
    conn: sqlite3.Connection, pr: str, *, trigger: str, forced: bool, comment_count: int
) -> dict[str, Any]:
    """The ``pre-round`` payload for the round the PR is about to get."""
    repo, labels = _context(conn, "pr", pr)
    head = conn.execute("SELECT head_sha FROM prs WHERE pr = ?", (pr,)).fetchone()[0]
    number = conn.execute(
        "SELECT coalesce(max(number), 0) + 1 FROM rounds WHERE pr = ?", (pr,)
    ).fetchone()[0]
    return {
        "tool": TOOL, "hook": "pre-round", "object_type": "pr", "object_id": pr, "repo": repo,
        "labels": labels, "pr": pr, "round_number": number, "head_sha": head,
        "comment_count": comment_count, "trigger": trigger, "forced": forced,
        "reads_third_party": True,
    }  # fmt: skip


def pre_push_payload(conn: sqlite3.Connection, record: Record) -> dict[str, Any]:
    """The ``pre-push`` payload of a record (``files_changed`` 0 and ``diff_sha256`` null when it
    has no diff)."""
    repo, labels = _context(conn, "pending", record.id)
    return {
        "tool": TOOL, "hook": "pre-push", "object_type": "pending", "object_id": record.id,
        "repo": repo, "labels": labels, "pending_id": record.id, "pr": record.pr,
        "head_sha": record.head_sha, "diff_sha256": record.diff_sha256,
        "files_changed": record.diff_files, "additions": record.diff_additions,
        "deletions": record.diff_deletions, "sensitive": bool(record.flags),
        "actor_class": "human", "reads_third_party": True, "tainted": True,
    }  # fmt: skip
