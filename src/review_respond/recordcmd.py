"""`reject`, `edit` and `drop-reply` (docs/interface.md: reject, edit, drop-reply, Record).

Every command resolves the record, takes the PR's ``pr:`` lease (waited for up to 30 s, then exit
20 ``busy``), re-reads the record under it and asks ``recordstate.dispatch`` what the command does
in that state; the table is never re-encoded here. Each write is one transaction that checks the
lease. Free text is read from a file or stdin, checked with the artifact's own rules
(``artifact.reply_problem``, ``artifact.commit_message_problem``) and stored by sha256 before the
transaction; the transaction only swaps the hashes, so a crash leaves at most an unreferenced file.

``edit`` and ``drop-reply`` need a human actor (exit 13 ``confirmation_required``); ``reject``
does not. Each command writes one ``audit.jsonl`` decision record (ok, noop or refused). A
``--dry-run`` reads only: no lease, no write, no stored file.

Seams owned by later issues:

- ``reject`` ends the record through ``recordend.end_record`` (which settles the round and runs
  ``Cleanup.run_pr``); the redo is a second transaction, idempotent through ``redone_at``.
- ``post-confirm`` is queued by ``finish_pushed``'s transaction.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from dataclasses import dataclass
from typing import Final

from . import lineage, outbox
from .actor import is_automatic
from .artifact import MAX_COMMIT_MESSAGE_BYTES, commit_message_problem, reply_problem
from .audit import AuditLog, LogWriter
from .cleanup import Cleanup
from .commitmsg import removed_line_count
from .errors import CliError
from .gateway import Gateway, Wtctl
from .handled import HandledSet
from .output import Context, Outcome, sanitize_line
from .pending import (
    Record,
    ReplyRow,
    content_hash,
    get_record,
    read_text,
    resolve_record_id,
    sha256_hex,
)
from .recordend import end_record
from .recordstate import Do, Noop, Refuse, dispatch
from .rounds import Rounds
from .store import Lease, Store, cas_update, pr_digest, pr_lease_key
from .textin import read_text_arg
from .validate import child_env

PR_LEASE_WAIT: Final = 30.0
OPEN_REPLY_STATUSES: Final = ("pending", "failed", "unknown")


# ---- shared steps -----------------------------------------------------------------------------


def _store(ctx: Context) -> Store:
    if ctx.store is None:
        raise CliError("not_found", "no pending record matches")
    return ctx.store


def _find(store: Store, text: str) -> Record:
    record = get_record(store.conn, resolve_record_id(store.conn, text))
    if record is None:
        raise CliError("not_found", "no pending record matches")
    return record


def _now(store: Store) -> float:
    return store.clock.now().timestamp()


def _refusal(record: Record, reason: str) -> CliError:
    return CliError(
        "refused",
        f"the pending record is {record.state}",
        reason=reason,
        details={"pending_id": record.id, "state": record.state},
    )


def _cell(record: Record, column: str, ctx: Context) -> Do | Noop:
    """The table's answer for ``column``: a refusal raises, a human-only cell needs a human."""
    cell = dispatch(record.state, column, redone=record.redone_at is not None)
    if isinstance(cell, Refuse):
        raise _refusal(record, cell.reason)
    if not isinstance(cell, (Do, Noop)):
        raise CliError("internal", f"the record table has no answer for {column} here")
    if isinstance(cell, Do) and cell.human and is_automatic(ctx.actor):
        raise CliError(
            "confirmation_required",
            f"{column.replace('_', '-')} needs a human actor (a terminal, or --actor human:<user>)",
        )
    return cell


def _inputs(record: Record, comment_id: str | None) -> dict[str, object]:
    found: dict[str, object] = {"pending_id": record.id, "round": record.round}
    if comment_id is not None:
        found["comment_id"] = comment_id
    return found


def _audit_failure(error: CliError) -> dict[str, object]:
    result: dict[str, object] = {
        "status": "refused" if error.code in ("refused", "confirmation_required") else "failed",
        "exit_code": error.exit_code,
    }
    if error.reason is not None:
        result["reason"] = error.reason
    return result


def _decide(
    audit: AuditLog | None, action: str, record: Record, comment_id: str | None,
    result: dict[str, object],
) -> None:  # fmt: skip
    if audit is None:
        return
    try:
        audit.decision(action, record.pr, result, inputs=_inputs(record, comment_id))
    except ValueError:  # a comment id the audit pattern does not take: record without it
        audit.decision(action, record.pr, result, inputs=_inputs(record, None))


def _acquire(ctx: Context, store: Store, record: Record) -> Lease:
    on_event = ctx.log.lease_callback() if ctx.log is not None else None
    return store.acquire(
        pr_lease_key(pr_digest(record.pr)),
        wait=PR_LEASE_WAIT,
        contended="busy",
        on_event=on_event,
    )


def _move_event(log: LogWriter | None, record: Record, to: str, reason: str) -> None:
    if log is not None:
        log.emit("pending_state", {"pending": record.id, "from": record.state, "to": to,
                                   "reason": reason})  # fmt: skip


def _fresh(conn: sqlite3.Connection, record: Record) -> Record:
    """The record again inside the write transaction; a change under the lease is an error."""
    now = get_record(conn, record.id)
    if now is None or now.rev != record.rev or now.state != record.state:
        raise CliError("internal", "the pending record changed under the lease")
    return now


# ---- reject -----------------------------------------------------------------------------------


def _redoable(conn: sqlite3.Connection, record: Record) -> int:
    """How many comments a redo would make unhandled (those the round handled, not resolved)."""
    return int(
        conn.execute(
            "SELECT count(*) FROM comments WHERE pr = ? AND round = ? AND state = 'handled'"
            " AND handled_reason IS NULL",
            (record.pr, record.round),
        ).fetchone()[0]
    )


def _reject_payload(
    record: Record, state: str, *, dry_run: bool, redo: bool, count: int, noop: bool
) -> Outcome:
    payload = {
        "dry_run": dry_run, "pending_id": record.id, "state": state, "redo": redo,
        "comments_unhandled": count, "noop": noop,
    }  # fmt: skip
    redone = state == record.state and not noop  # a rejected or expired record: only the redo
    if noop:
        text = f"{record.id} is already {record.state}: nothing to do"
    elif dry_run:
        text = f"{record.id}: would " + (
            "redo" if redone else "reject" + (" and redo" if redo else "")
        )
    elif redone:
        text = f"{record.id} redone; {count} comment(s) unhandled again"
    else:
        text = f"{record.id} rejected" + (f"; {count} comment(s) unhandled again" if redo else "")
    return Outcome(payload, sanitize_line(text) + "\n")


def handle_reject(ctx: Context, args: argparse.Namespace) -> Outcome:
    store = _store(ctx)
    redo = bool(args.redo)
    column = "reject_redo" if redo else "reject"
    record = _find(store, args.id)
    if ctx.dry_run:
        cell = _cell(record, column, ctx)
        noop = isinstance(cell, Noop)
        count = 0 if noop else _redoable(store.conn, record) if redo else 0
        shown = record.state if noop or cell.action == "redo_once" else "rejected"
        return _reject_payload(record, shown, dry_run=True, redo=redo, count=count, noop=noop)
    lease = _acquire(ctx, store, record)
    try:
        record = _find(store, record.id)  # again, under the lease
        try:
            cell = _cell(record, column, ctx)
        except CliError as error:
            _decide(ctx.audit, "reject", record, None, _audit_failure(error))
            raise
        if isinstance(cell, Noop):
            _decide(ctx.audit, "reject", record, None, {"status": "noop", "exit_code": 0})
            return _reject_payload(record, record.state, dry_run=False, redo=redo, count=0,
                                   noop=True)  # fmt: skip
        count = _apply_reject(ctx, lease, record, cell.action, redo)
        _decide(ctx.audit, "reject", record, None, {"status": "ok", "exit_code": 0})
        lease.renew()
    finally:
        lease.release()
    shown = record.state if cell.action == "redo_once" else "rejected"
    return _reject_payload(record, shown, dry_run=False, redo=redo, count=count, noop=False)


def _cleaner(ctx: Context, store: Store) -> Cleanup:
    settings = ctx.settings
    if settings is None:
        raise CliError("internal", "reject ran without a config")
    tokens = {c.token_env for c in settings.hosts.values() if c.token_env}
    return Cleanup(store, Wtctl(Gateway(child_env(dict(os.environ), tokens))), ctx.log)


def _apply_reject(ctx: Context, lease: Lease, record: Record, action: str, redo: bool) -> int:
    """``reject``: ``end_record`` ends the record and settles the round in one transaction (and
    runs ``Cleanup.run_pr``); the redo and ``redone_at`` follow in a second one, so a crash
    between them leaves a ``rejected`` record that ``reject --redo`` redoes once."""
    if action != "redo_once":
        ended = end_record(
            lease, record.id, "rejected", log=ctx.log, cleanup=_cleaner(ctx, lease.store)
        )
        if not ended.changed:
            raise CliError("internal", "the pending record changed under the lease")
    if not redo and action != "redo_once":
        return 0
    with lease.transaction() as conn:
        current = get_record(conn, record.id)
        if current is None or current.state != (
            "rejected" if action != "redo_once" else record.state
        ):
            raise CliError("internal", "the pending record changed under the lease")
        now = lease.store.clock.now().timestamp()
        if not cas_update(conn, "records", "id", record.id, current.rev, {"redone_at": now}):
            raise CliError("internal", "the pending record changed under the lease")
        count = len(HandledSet(lease).redo(record.pr, record.round, conn=conn))
    if action == "redo_once":
        _move_event(ctx.log, record, record.state, "redo")
    return count


# ---- edit -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EditRequest:
    comment_id: str | None
    body: str | None
    message: str | None


def _check_edit_args(args: argparse.Namespace) -> None:
    if (args.reply is None) != (args.body_file is None):
        raise CliError("usage", "--reply and --body-file go together")
    if args.reply is None and args.message_file is None:
        raise CliError("usage", "edit needs --reply with --body-file, or --message-file")
    if args.reply == "":
        raise CliError("usage", "--reply needs a comment id")
    if args.body_file == "-" and args.message_file == "-":
        raise CliError("usage", "stdin can hold only one text: --body-file - or --message-file -")


def _edit_request(ctx: Context, args: argparse.Namespace) -> EditRequest:
    """Read and check the texts; only after the record is found and the actor is allowed."""
    settings = ctx.settings
    if settings is None:
        raise CliError("internal", "edit ran without a config")
    body: str | None = None
    message: str | None = None
    if args.body_file is not None:
        limit = settings.limits.reply_bytes
        body = read_text_arg(args.body_file, flag="--body-file", max_bytes=limit)
        problem = reply_problem(body, limit)
        if problem is not None:
            raise CliError("usage", problem)
    if args.message_file is not None:
        message = read_text_arg(
            args.message_file, flag="--message-file", max_bytes=MAX_COMMIT_MESSAGE_BYTES
        )
        problem = commit_message_problem(message)
        if problem is not None:
            raise CliError("usage", problem)
    return EditRequest(args.reply, body, message)


def _digest(text: str) -> str:
    return sha256_hex(text.encode("utf-8", "surrogatepass"))


def _reply_of(record: Record, comment_id: str) -> ReplyRow:
    for reply in record.replies:
        if reply.comment_id == comment_id:
            return reply
    raise CliError("not_found", "the record has no reply to that comment")


def _edit_payload(
    record: Record, req: EditRequest, *, edited: bool, message_replaced: bool, text: str
) -> Outcome:
    payload = {
        "pending_id": record.id, "edited": edited, "reply_comment_id": req.comment_id,
        "message_replaced": message_replaced,
    }  # fmt: skip
    return Outcome(payload, sanitize_line(text) + "\n")


def handle_edit(ctx: Context, args: argparse.Namespace) -> Outcome:
    _check_edit_args(args)
    store = _store(ctx)
    record = _find(store, args.id)
    if ctx.dry_run:
        _cell(record, "edit", ctx)
        req = _edit_request(ctx, args)
        if req.comment_id is not None:
            _reply_of(record, req.comment_id)
        if store.source is not None:
            read_text(store.source, record)
        return _edit_payload(record, req, edited=False, message_replaced=False,
                             text=f"{record.id}: would edit")  # fmt: skip
    try:
        _cell(record, "edit", ctx)  # the human gate comes before any text is read
    except CliError as error:
        if error.code in ("refused", "confirmation_required"):
            _decide(ctx.audit, "edit", record, None, _audit_failure(error))
        raise
    req = _edit_request(ctx, args)  # read and check the text without holding the lease
    lease = _acquire(ctx, store, record)
    try:
        record = _find(store, record.id)
        try:
            outcome = _apply_edit(ctx, store, lease, record, req)
        except CliError as error:
            if error.code in ("refused", "confirmation_required"):
                _decide(ctx.audit, "edit", record, None, _audit_failure(error))
            raise
        status = "ok" if outcome.payload["edited"] else "noop"
        _decide(ctx.audit, "edit", record, args.reply, {"status": status, "exit_code": 0})
        lease.renew()
    finally:
        lease.release()
    return outcome


def _apply_edit(
    ctx: Context, store: Store, lease: Lease, record: Record, req: EditRequest
) -> Outcome:
    _cell(record, "edit", ctx)
    state = store.source
    if state is None:
        raise CliError("internal", "no state directory to store the text in")
    reply = _reply_of(record, req.comment_id) if req.comment_id is not None else None
    read_text(state, record)  # the stored files must be intact before they are changed
    new_reply = None if req.body is None else _digest(req.body)
    new_message = None if req.message is None else _digest(req.message)
    reply_changes = reply is not None and new_reply != reply.body_sha256
    message_changes = new_message is not None and new_message != record.message_sha256
    if not reply_changes and not message_changes:
        return _edit_payload(record, req, edited=False, message_replaced=False,
                             text=f"{record.id}: the text is unchanged")  # fmt: skip
    if reply_changes:
        assert req.body is not None
        state.put_file(record.id, req.body.encode("utf-8", "surrogatepass"))
    if message_changes:
        assert req.message is not None
        state.put_file(record.id, req.message.encode("utf-8", "surrogatepass"))
    lease.renew()
    message_sha = new_message if message_changes and new_message else record.message_sha256
    pairs = [
        (r.comment_id, new_reply if reply_changes and r is reply and new_reply else r.body_sha256)
        for r in record.replies
    ]
    with lease.transaction() as conn:
        current = _fresh(conn, record)
        changes: dict[str, object] = {
            "message_sha256": message_sha,
            "content_sha256": content_hash(record.diff_sha256, message_sha, pairs),
            "edited": 1,
        }
        if message_changes and req.message is not None:
            changes["removed_line_count"] = removed_line_count(req.message)
        if not cas_update(conn, "records", "id", record.id, current.rev, changes,
                          where={"state": "pending"}):  # fmt: skip
            raise CliError("internal", "the pending record changed under the lease")
        if reply_changes and reply is not None and new_reply is not None:
            conn.execute(
                "UPDATE record_replies SET body_sha256 = ?, rev = rev + 1"
                " WHERE record = ? AND comment_id = ?",
                (new_reply, record.id, reply.comment_id),
            )
    return _edit_payload(record, req, edited=True, message_replaced=message_changes,
                         text=f"{record.id} edited")  # fmt: skip


# ---- drop-reply -------------------------------------------------------------------------------


def _drop_payload(
    record: Record, comment_id: str, *, removed: bool, left: int, text: str
) -> Outcome:
    payload = {
        "pending_id": record.id, "comment_id": comment_id, "removed": removed,
        "replies_left": left,
    }  # fmt: skip
    return Outcome(payload, sanitize_line(text) + "\n")


def _open_count(conn: sqlite3.Connection, record_id: str) -> int:
    marks = ", ".join("?" for _ in OPEN_REPLY_STATUSES)
    return int(
        conn.execute(
            f"SELECT count(*) FROM record_replies WHERE record = ? AND status IN ({marks})",
            (record_id, *OPEN_REPLY_STATUSES),
        ).fetchone()[0]
    )


def finish_pushed(lease: Lease, conn: sqlite3.Connection, record: Record, rounds: Rounds) -> None:
    """Confirm order step 9 inside the caller's transaction: the record ``done``, the round
    ``confirmed``, ``post-confirm`` queued and, for a record without a diff, the lineage switch."""
    now = lease.store.clock.now().timestamp()
    if not cas_update(conn, "records", "id", record.id, record.rev,
                      {"state": "done", "ended_at": now}, where={"state": "pushed"}):  # fmt: skip
        raise CliError("internal", "the pending record changed under the lease")
    if record.diff_sha256 is None:
        found = conn.execute("SELECT agent_id FROM rounds WHERE id = ?", (record.round,)).fetchone()
        fork = lineage.get_fork(conn, found[0]) if found and found[0] else None
        if fork is not None and fork.state in ("round", "base"):
            lineage.switch_base(conn, record.round, now=now)
    rounds.settle_pending(conn, record.round, "confirmed")
    outbox.queue_post_confirm(conn, record.id, now)


def handle_drop_reply(ctx: Context, args: argparse.Namespace) -> Outcome:
    store = _store(ctx)
    comment_id: str = args.comment_id
    record = _find(store, args.id)
    if ctx.dry_run:
        _cell(record, "drop_reply", ctx)
        _checked_reply(record, comment_id)
        return _drop_payload(record, comment_id, removed=False, left=len(record.replies),
                             text=f"{record.id}: would drop the reply")  # fmt: skip
    lease = _acquire(ctx, store, record)
    try:
        record = _find(store, record.id)
        try:
            outcome = _apply_drop(ctx, store, lease, record, comment_id)
        except CliError as error:
            if error.code in ("refused", "confirmation_required"):
                _decide(ctx.audit, "drop_reply", record, None, _audit_failure(error))
            raise
        _decide(ctx.audit, "drop_reply", record, comment_id, {"status": "ok", "exit_code": 0})
        lease.renew()
    finally:
        lease.release()
    return outcome


def _checked_reply(record: Record, comment_id: str) -> ReplyRow:
    reply = _reply_of(record, comment_id)
    if record.state == "pushed" and reply.status not in OPEN_REPLY_STATUSES:
        raise CliError(
            "not_found", "the reply is not open: it is already posted, skipped or dropped"
        )
    return reply


def _apply_drop(
    ctx: Context, store: Store, lease: Lease, record: Record, comment_id: str
) -> Outcome:
    cell = _cell(record, "drop_reply", ctx)
    assert isinstance(cell, Do)
    reply = _checked_reply(record, comment_id)
    rounds = Rounds(lease, log=ctx.log)
    if cell.action == "drop_open_reply":  # `pushed`: the record keeps its content and its hash
        with lease.transaction() as conn:
            current = _fresh(conn, record)
            conn.execute(
                "UPDATE record_replies SET status = 'dropped', status_reason = NULL,"
                " rev = rev + 1 WHERE record = ? AND comment_id = ?",
                (record.id, comment_id),
            )
            left = _open_count(conn, record.id)
            if left == 0:
                finish_pushed(lease, conn, current, rounds)
        if left == 0:
            _move_event(ctx.log, record, "done", "last_reply_dropped")
        return _drop_payload(record, comment_id, removed=True, left=left,
                             text=f"{record.id}: reply dropped")  # fmt: skip
    if store.source is None:
        raise CliError("internal", "no state directory to check the stored files in")
    read_text(store.source, record)
    rest = [r for r in record.replies if r is not reply]
    with lease.transaction() as conn:
        current = _fresh(conn, record)
        conn.execute(
            "DELETE FROM record_replies WHERE record = ? AND comment_id = ?",
            (record.id, comment_id),
        )
        no_reply = [*record.no_reply_comment_ids]
        if comment_id not in no_reply:
            no_reply.append(comment_id)
        changes: dict[str, object] = {
            "content_sha256": content_hash(
                record.diff_sha256,
                record.message_sha256,
                [(r.comment_id, r.body_sha256) for r in rest],
            ),
            "no_reply_comment_ids": json.dumps(no_reply),
        }
        if not cas_update(conn, "records", "id", record.id, current.rev, changes,
                          where={"state": "pending"}):  # fmt: skip
            raise CliError("internal", "the pending record changed under the lease")
    return _drop_payload(record, comment_id, removed=True, left=len(rest),
                         text=f"{record.id}: reply dropped")  # fmt: skip
