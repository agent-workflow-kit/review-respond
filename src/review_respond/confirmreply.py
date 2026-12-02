"""``confirm`` steps 8 and 9: the replies and the finish (docs/interface.md: Replies).

The only other outward-facing step besides the push, and it speaks in the user's name on a PR. What
keeps it safe:

- Reply text is untrusted agent output. Each body is the stored file the human confirmed (its hash
  was checked by ``read_text``), checked again with the artifact's text rules, then reduced by the
  one sanitizer (the view ``show`` and the prompt gave the human) and sent on stdin, never in argv
  or the environment. The dedupe key hashes the comment id, so it does not depend on the text.
- A reply is posted only for a comment that still exists, unedited since delivery, in a thread that
  is not resolved (``_judge``); anything else is skipped or left pending, never posted.
- Idempotency: the PR lease is held throughout. Before a post the audit ``attempted`` record is
  written (a failed append sends nothing), then the reply's status is stored as ``unknown`` (the
  intent: an attempt may be in flight), then pr-comment runs with the stored dedupe key, then the
  mapped status is stored and the audit outcome written. A crash anywhere after the intent leaves
  ``unknown``, and the next ``confirm`` posts again with the SAME key, which the forge answers as
  ``already_posted``; a crash before it leaves the old status and nothing was sent.
- After an ``unknown`` answer no further reply is sent in that call.
- Replies are allowed on a closed PR (the state table): a record in ``pushed`` runs no ``forgectl
  show``; only the reads the open replies need are made, once per call: the comments for a reply to
  a comment, the reviews for a reply to a review body (``gh:r:``), both before the first post.
- A reply to a review body is judged by the reviews read alone (deleted, edited; never its state)
  and is a general comment: no thread is judged or resolved for it.

Judgment calls (conservative readings):

- A reply whose stored dedupe key is not the computed one, or whose stored body fails the artifact
  text rules, is ``state_unsafe`` before anything is posted.
- A comment with no delivered hash on record is treated as edited (skipped), never posted to.
- pr-comment's answer is trusted only in its documented shape: an exit 0 whose document is not a
  real (non dry-run) ``reply`` result for that comment, a timeout, a signal, an exit the table does
  not name and an exit 12 without ``retry`` are all ``unknown`` (stop posting).
- ``post-attention`` ``reply_failed`` is queued once per call, in the transaction that ends the
  loop with failed replies (``comment_count`` is their number); the rerun that fails again is a new
  episode.
- ``threads_resolved`` counts the threads pr-comment's answer lists as ``resolved``.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Final

from . import outbox
from .artifact import MAX_BODY_CHARS, reply_problem
from .audit import AuditLog
from .confirmlive import ReplyReads, read_for_replies, targets_review
from .detect import CommentRead, ReviewRead, read_pr_comments
from .errors import FATAL_CODES, CliError
from .gateway import Gateway, GatewayError, Result
from .handled import body_digest
from .pending import Record, ReplyRow, dedupe_key, get_record, read_text
from .prompt import sanitize
from .recordcmd import finish_pushed
from .recordend import cleanup_pr
from .rounds import Rounds
from .store import Lease, StateDir, cas_update

OPEN_STATUSES: Final = ("pending", "failed", "unknown")
SETTLED_STATUSES: Final = ("posted", "skipped", "dropped")
MAX_REPLY_BYTES: Final = 4 * MAX_BODY_CHARS  # only the character cap binds after the fact
RESOLVE_BATCH: Final = 100  # pr-comment's `--thread` maximum
POSTED_BODY_BYTES: Final = 65536  # pr-comment's cap on the text it posts (checked after sanitizing)
PR_COMMENT_TIMEOUT: Final = 600.0  # seconds; pr-comment's own worst case is 3 x 180 s


@dataclass(frozen=True)
class RepliesCtx:
    gateway: Gateway
    lease: Lease
    state: StateDir
    audit: AuditLog
    log: Any
    actor: str
    decision_ids: tuple[str, ...]
    resolve_after_confirm: bool
    cleaner: Any


@dataclass(frozen=True)
class Finished:
    record: Record
    threads_resolved: int


@dataclass(frozen=True)
class Mapped:
    status: str  # posted, skipped, failed or unknown
    reason: str | None
    threaded: bool | None
    audit_status: str  # the audit schema's result status
    lower_code: str | None = None


# ---- records ----------------------------------------------------------------------------------


def _fresh(rc: RepliesCtx, record_id: str) -> Record:
    found = get_record(rc.lease.store.conn, record_id)
    if found is None:
        raise CliError("internal", "the pending record is gone")
    return found


def _emit(rc: RepliesCtx, record: Record, to: str, reason: str) -> None:
    if rc.log is not None:
        rc.log.emit(
            "pending_state",
            {"pending": record.id, "from": record.state, "to": to, "reason": reason},
        )


def record_pushed_without_diff(rc: RepliesCtx, record: Record) -> None:
    """Step 8's first half: a record without a diff goes ``pending`` -> ``pushed``."""
    with rc.lease.transaction() as conn:
        current = get_record(conn, record.id)
        if current is None or current.state != "pending" or current.diff_sha256 is not None:
            raise CliError("internal", "the pending record changed under the lease")
        if not cas_update(
            conn, "records", "id", current.id, current.rev, {"state": "pushed"},
            where={"state": "pending"},
        ):  # fmt: skip
            raise CliError("internal", "the pending record changed under the lease")
    _emit(rc, record, "pushed", "no_diff")


def _write_reply(
    rc: RepliesCtx, record_id: str, comment_id: str, status: str, reason: str | None,
    threaded: bool | None,
) -> None:  # fmt: skip
    """One reply's status, in one transaction under the lease, only for an open reply of a
    ``pushed`` record."""
    marks = ", ".join("?" for _ in OPEN_STATUSES)
    with rc.lease.transaction() as conn:
        current = get_record(conn, record_id)
        if current is None or current.state != "pushed":
            raise CliError("internal", "the pushed record changed under the lease")
        changed = conn.execute(
            "UPDATE record_replies SET status = ?, status_reason = ?, threaded = ?,"
            " rev = rev + 1 WHERE record = ? AND comment_id = ?"
            f" AND status IN ({marks})",
            (status, reason, None if threaded is None else int(threaded), record_id, comment_id,
             *OPEN_STATUSES),
        ).rowcount  # fmt: skip
        if changed != 1:
            raise CliError("internal", "the reply changed under the lease")


def _store_outcome(rc: RepliesCtx, record_id: str, comment_id: str, mapped: Mapped) -> None:
    _write_reply(rc, record_id, comment_id, mapped.status, mapped.reason, mapped.threaded)


# ---- the skip rules ---------------------------------------------------------------------------


def _delivered(conn: sqlite3.Connection, pr: str) -> dict[str, str]:
    """comment id -> sha256 of the body the round delivered (``handled_sha256`` once handled)."""
    return {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT comment_id, COALESCE(handled_sha256, delivered_sha256) FROM comments"
            " WHERE pr = ? AND COALESCE(handled_sha256, delivered_sha256) IS NOT NULL",
            (pr,),
        )
    }


def _judge(
    reply: ReplyRow, reads: ReplyReads, resolved: dict[str, bool], delivered: dict[str, str]
) -> tuple[str, Any]:  # fmt: skip
    """The interface's skip rule, in its order: ``("skip", reason)``, ``("wait", None)`` (the read
    was incomplete) or ``("post", comment)``. A review id is judged by the reviews read alone:
    it has no thread, so ``thread_resolved`` never applies, and its state (a dismissal) never
    skips (design D-37, D-39); a minimized review is hidden, so it is ``comment_deleted``."""
    if targets_review(reply.comment_id):
        return _judge_review(reply, reads.reviews, delivered)
    read = reads.comments
    if read is None:  # the caller reads what the open replies need; never judge without it
        raise CliError("internal", "a reply is judged without the comments read")
    if reply.thread_id and resolved.get(reply.thread_id, False):  # '' or None: no thread
        return "skip", "thread_resolved"
    found = next((c for c in read.comments if c.id == reply.comment_id), None)
    if found is None:
        return ("skip", "comment_deleted") if read.complete else ("wait", None)
    wanted = delivered.get(reply.comment_id)
    if wanted is None or body_digest(found.body) != wanted:
        return "skip", "comment_edited"
    return "post", found


def _judge_review(
    reply: ReplyRow, read: ReviewRead | None, delivered: dict[str, str]
) -> tuple[str, Any]:  # fmt: skip
    if read is None:
        raise CliError("internal", "a review reply is judged without the reviews read")
    found = next((r for r in read.reviews if r.id == reply.comment_id), None)
    if found is None:
        return ("skip", "comment_deleted") if read.complete else ("wait", None)
    if found.minimized:  # hidden = removed from view (D-36, D-37): no reply beside a hidden body
        return "skip", "comment_deleted"
    wanted = delivered.get(reply.comment_id)
    if wanted is None or body_digest(found.body) != wanted:
        return "skip", "comment_edited"
    return "post", found


# ---- one post ---------------------------------------------------------------------------------


def _envelope(result: Result) -> dict[str, Any]:
    doc = result.json
    error = doc.get("error") if isinstance(doc, dict) else None  # pyright: ignore[reportUnknownMemberType]
    return error if isinstance(error, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def _code(error: dict[str, Any]) -> str | None:
    code = error.get("code")
    return code[:64] if isinstance(code, str) and code.replace("_", "").isalnum() else None


def _unknown(error: dict[str, Any] | None = None) -> Mapped:
    code = _code(error) if error else None
    return Mapped("unknown", None, None, "failed", code)


def _failed(reason: str, audit_status: str, code: str | None) -> Mapped:
    return Mapped("failed", reason, None, audit_status, code)


def _map(result: Result, comment_id: str) -> Mapped:
    """pr-comment's exit mapped to the reply status (the interface's table)."""
    if result.timed_out or result.overflow or result.returncode < 0:
        return _unknown()
    exit_code = result.returncode
    if exit_code == 0:
        doc = result.json
        if (
            isinstance(doc, dict)
            and doc.get("action") == "reply"  # pyright: ignore[reportUnknownMemberType]
            and doc.get("dry_run") is False  # pyright: ignore[reportUnknownMemberType]
            and isinstance(doc.get("threaded"), bool)  # pyright: ignore[reportUnknownMemberType]
            and doc.get("to") == comment_id  # pyright: ignore[reportUnknownMemberType]
        ):
            return Mapped("posted", None, doc["threaded"], "ok")
        return _unknown()
    error = _envelope(result)
    code = _code(error)
    if exit_code == 10:
        details = error.get("details")
        if isinstance(details, dict) and details.get("what") == "to":  # pyright: ignore[reportUnknownMemberType]
            return Mapped("skipped", "comment_deleted", None, "failed", code)
        return _unknown(error)  # an exit-10 answer that is not about `to` is not in the table
    if exit_code == 11:
        return _failed("vetoed", "vetoed", code)
    if exit_code == 13:
        return _failed("escalated", "escalated", code)
    if exit_code == 12:
        retry = error.get("retry")
        landed = error.get("landed")
        if landed is True:
            return _unknown(error)  # text landed: whatever `retry` says, the outcome is not clean
        if retry == "same_command":
            if landed is False:
                return _failed("host_error", "failed", code)  # nothing was sent
            return _unknown(error)
        if retry in ("new_key", "none"):
            return _failed("host_error", "failed", code)
        return _unknown(error)  # no usable `retry`: nothing is assumed
    if exit_code in (20, 2):
        return _failed("host_error", "failed", code)
    return _unknown(error)


def _post(rc: RepliesCtx, record: Record, reply: ReplyRow, body: str) -> Result | None:
    """pr-comment's answer, or None when the call could not start (nothing was sent)."""
    try:
        return rc.gateway.pr_comment.reply(
            record.pr, to=reply.comment_id, body=body, dedupe_key=reply.dedupe_key,
            actor=rc.actor, decision_ids=rc.decision_ids, timeout=PR_COMMENT_TIMEOUT,
        )  # fmt: skip
    except GatewayError:
        return None


def _inputs(record: Record, comment_id: str | None) -> dict[str, object]:
    found: dict[str, object] = {
        "head_sha": record.head_sha, "pending_id": record.id, "round": record.round,
    }  # fmt: skip
    if comment_id is not None:
        found["comment_id"] = comment_id
    if record.diff_sha256 is not None:
        found["diff_sha256"] = record.diff_sha256
    if record.commit_sha is not None:
        found["commit_sha"] = record.commit_sha
    return found


def _attempted(rc: RepliesCtx, record: Record, action: str, comment_id: str | None) -> str:
    try:
        return rc.audit.attempted(
            action, record.pr, inputs=_inputs(record, comment_id), decision_ids=rc.decision_ids
        )
    except ValueError as exc:
        raise CliError("internal", f"the audit record was refused: {str(exc)[:120]}") from None


def _audit_outcome(
    rc: RepliesCtx, attempt: str, record: Record, action: str, comment_id: str | None,
    status: str, exit_code: int | None, lower_code: str | None,
) -> None:  # fmt: skip
    result: dict[str, object] = {"status": status, "exit_code": exit_code}
    if lower_code is not None:
        result["lower_code"] = lower_code
    try:
        rc.audit.outcome(
            attempt, action, record.pr, result, inputs=_inputs(record, comment_id),
            decision_ids=rc.decision_ids,
        )  # fmt: skip
    except ValueError as exc:
        raise CliError(
            "internal",
            f"the {action} was sent and recorded, but its audit record was refused: "
            f"{str(exc)[:120]}",
        ) from None


def _lease_ok(rc: RepliesCtx) -> None:
    if rc.lease.lost:
        raise CliError("lease_lost", "the PR lease was lost; this command stops without posting")
    rc.lease.renew()


def _post_one(rc: RepliesCtx, record: Record, reply: ReplyRow, body: str) -> Mapped:
    _lease_ok(rc)
    attempt = _attempted(rc, record, "reply", reply.comment_id)  # a failed append sends nothing
    _write_reply(rc, record.id, reply.comment_id, "unknown", None, None)  # the intent
    result = _post(rc, record, reply, sanitize(body, newlines=True))
    mapped = _failed("host_error", "failed", "not_sent") if result is None else _map(
        result, reply.comment_id
    )  # fmt: skip
    _store_outcome(rc, record.id, reply.comment_id, mapped)
    _audit_outcome(
        rc, attempt, record, "reply", reply.comment_id, mapped.audit_status,
        None if result is None else result.returncode, mapped.lower_code,
    )  # fmt: skip
    return mapped


# ---- the loop ---------------------------------------------------------------------------------


def check_open(record: Record, bodies: tuple[str, ...]) -> None:
    """Everything that can be refused is refused before the first post (and, for ``confirm``, before
    the commit and the push, which cannot be undone)."""
    for index, reply in enumerate(record.replies):
        if reply.status not in OPEN_STATUSES:
            continue
        if reply.dedupe_key != dedupe_key(record.id, reply.comment_id):
            raise CliError("state_unsafe", "a stored reply has a dedupe key that is not its own")
        if reply_problem(bodies[index], MAX_REPLY_BYTES) is not None:
            raise CliError("state_unsafe", "a stored reply no longer passes the reply rules")
        if len(sanitize(bodies[index], newlines=True).encode("utf-8")) > POSTED_BODY_BYTES:
            raise CliError("state_unsafe", "a stored reply is too large once sanitized")


def _loop(rc: RepliesCtx, record: Record, bodies: tuple[str, ...], reads: ReplyReads) -> set[str]:
    """Posts what may be posted. Returns the comment ids that got the ``wait`` verdict this call."""
    waited: set[str] = set()
    resolved: dict[str, bool] = {}
    for c in reads.comments.comments if reads.comments is not None else ():
        if not c.thread_id:  # '' or None: no thread to be resolved
            continue
        resolved[c.thread_id] = resolved.get(c.thread_id, False) or c.thread_resolved
    delivered = _delivered(rc.lease.store.conn, record.pr)
    for index, reply in enumerate(record.replies):
        if reply.status not in OPEN_STATUSES:
            continue
        verdict, found = _judge(reply, reads, resolved, delivered)
        if verdict == "wait":
            waited.add(reply.comment_id)
            continue
        if verdict == "skip":
            _lease_ok(rc)
            _write_reply(rc, record.id, reply.comment_id, "skipped", found, None)
            continue
        mapped = _post_one(rc, record, reply, bodies[index])
        if mapped.status == "unknown":
            break  # no further reply after an unknown outcome
    return waited


def _end_with_failures(rc: RepliesCtx, record_id: str, waited: set[str]) -> None:
    """After the loop: the exit chain of the interface. A ``failed`` reply from an earlier call
    that waited on an incomplete read this call is pending, not failed."""
    final = _fresh(rc, record_id)
    statuses = [
        "pending" if r.status == "failed" and r.comment_id in waited else r.status
        for r in final.replies
    ]
    if "unknown" in statuses:
        raise CliError(
            "outcome_unknown",
            "a reply may or may not have been posted; run confirm again to find out",
        )
    if "pending" in statuses:
        reviews = any(targets_review(i) for i in waited)
        others = any(not targets_review(i) for i in waited)
        named = (
            "the reviews and comments reads were" if reviews and others
            else "the reviews read was" if reviews
            else "the comments read was"
        )  # fmt: skip
        raise CliError(
            "lower_failed",
            f"{named} incomplete; replies are left pending",
            lower={"code": "incomplete_read"},
        )
    failed = statuses.count("failed")
    if failed:
        now = float(rc.lease.store.clock.now().timestamp())
        with rc.lease.transaction() as conn:
            outbox.queue_attention(
                conn, object_type="pending", object_id=record_id, reason="reply_failed",
                details={"pending_id": record_id, "comment_count": failed}, now=now,
            )  # fmt: skip
        raise CliError(
            "reply_failed",
            f"{failed} repl{'y' if failed == 1 else 'ies'} could not be posted; "
            "run confirm again, or drop-reply",
        )


# ---- step 9 -----------------------------------------------------------------------------------


def _resolve_threads(rc: RepliesCtx, record: Record, read: CommentRead | None) -> int:
    """The optional ``pr-comment resolve``; any failure is the warning ``resolve_failed``."""
    wanted = [
        r
        for r in record.replies
        if r.status == "posted" and r.threaded is not False and not targets_review(r.comment_id)
    ]  # a reply to a review body is a general comment: no thread to resolve
    if not wanted:
        return 0
    try:
        if read is None:
            read = read_pr_comments(rc.gateway, record.pr)
        open_threads = {
            c.thread_id for c in read.comments if c.thread_resolvable and not c.thread_resolved
        }
        threads: list[str] = []
        for r in wanted:
            tid = r.thread_id
            if tid is not None and tid in open_threads and tid not in threads:
                threads.append(tid)
        if not threads:
            return 0
        count = 0
        for start in range(0, len(threads), RESOLVE_BATCH):
            count += _resolve_batch(rc, record, threads[start : start + RESOLVE_BATCH])
        return count
    except CliError as exc:
        if exc.code in FATAL_CODES:
            raise
        _warn_resolve(rc, record)
        return 0


def _resolve_batch(rc: RepliesCtx, record: Record, threads: list[str]) -> int:
    _lease_ok(rc)
    attempt = _attempted(rc, record, "resolve", None)  # a failed append sends nothing
    try:
        result: Result | None = rc.gateway.pr_comment.resolve(
            record.pr,
            threads=threads,
            actor=rc.actor,
            decision_ids=rc.decision_ids,
            timeout=PR_COMMENT_TIMEOUT,
        )
    except GatewayError:
        result = None
    count = 0
    doc = None if result is None else result.json
    if isinstance(doc, dict) and isinstance(doc.get("threads"), list):  # pyright: ignore[reportUnknownMemberType]
        count = sum(
            1
            for t in doc["threads"]
            if isinstance(t, dict) and t.get("resolved") is True  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
        )
    ok = result is not None and result.ok
    _audit_outcome(
        rc, attempt, record, "resolve", None, "ok" if ok else "failed",
        None if result is None else result.returncode, None,
    )  # fmt: skip
    if not ok:
        _warn_resolve(rc, record)
    return count


def _warn_resolve(rc: RepliesCtx, record: Record) -> None:
    if rc.log is not None:
        rc.log.warning("resolve_failed", pr=record.pr, key=record.id)


def _finish(rc: RepliesCtx, record_id: str) -> Record:
    with rc.lease.transaction() as conn:
        current = get_record(conn, record_id)
        if current is None or current.state != "pushed":
            raise CliError("internal", "the pushed record changed under the lease")
        if any(r.status not in SETTLED_STATUSES for r in current.replies):
            raise CliError("internal", "a reply is still open at the finish")
        finish_pushed(rc.lease, conn, current, Rounds(rc.lease, log=rc.log))
    _emit(rc, current, "done", "confirmed")
    cleanup_pr(rc.cleaner, rc.lease, current.pr, rc.log)
    return _fresh(rc, record_id)


# ---- entry ------------------------------------------------------------------------------------


def run_replies(rc: RepliesCtx, record_id: str, reads: ReplyReads | None) -> Finished:
    """Steps 8 and 9 for a record that is ``pending`` without a diff or ``pushed`` (however it got
    there). ``reads`` is what step 2 read, when a reply was open then (the comments for a
    non-review reply, the reviews for a review reply); whatever the open replies still need is
    read here, all of it before the first post, and nothing else is: the reads are the only ones of
    the call. Raises ``outcome_unknown``, ``lower_failed`` or ``reply_failed`` (exit 12) when a
    reply is not settled; the record then stays ``pushed``."""
    record = _fresh(rc, record_id)
    if record.state == "pending":
        record_pushed_without_diff(rc, record)
        record = _fresh(rc, record_id)
    if record.state != "pushed":
        raise CliError("internal", f"confirm reached the replies with a {record.state} record")
    text = read_text(rc.state, record)  # every stored file against its hash (state_unsafe)
    held = reads or ReplyReads()
    if any(r.status in OPEN_STATUSES for r in record.replies):
        check_open(record, text.replies)
        held = read_for_replies(rc.gateway, record, held)
        waited = _loop(rc, record, text.replies, held)
        _end_with_failures(rc, record_id, waited)
        record = _fresh(rc, record_id)
    resolved = 0
    if rc.resolve_after_confirm:
        resolved = _resolve_threads(rc, record, held.comments)
    return Finished(_finish(rc, record_id), resolved)
