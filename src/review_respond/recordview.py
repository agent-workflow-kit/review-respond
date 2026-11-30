"""`show <pending id>` and `pending` (docs/interface.md: show, pending, Record, Stored diff).

Read-only. Everything a record keeps as text (the diff, the message, each reply) is agent-written
and untrusted: it is read from its stored file, checked against the record's hashes
(``pending.read_text``: a difference is ``state_unsafe``, exit 12) and printed through the one
sanitizer. ``pending`` lists the open records from the rows only; it never opens a stored file.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import Any, Final

from . import pending
from .commitmsg import CleanedMessage
from .diffstore import count_non_ascii_added
from .errors import CliError
from .output import Context, Outcome, sanitize_line
from .pending import Record, RecordText
from .prompt import sanitize
from .prstate import ts
from .store import Store

MAX_FIELD_CHARS: Final = 4096


def _non_ascii(text: str) -> int:
    return sum(1 for ch in text if ord(ch) > 0x7F)


def _text(raw: str) -> str:
    return sanitize(raw, newlines=True)


def summary(record: Record) -> str:
    """A fixed phrase with counts, never agent text."""
    replies = len(record.replies)
    noun = "reply" if replies == 1 else "replies"
    if record.diff_sha256 is None:
        return f"{replies} {noun}, no file changes"
    files = "file" if record.diff_files == 1 else "files"
    return (
        f"{replies} {noun}, {record.diff_files} {files} changed"
        f" (+{record.diff_additions} -{record.diff_deletions})"
    )


def pending_row(record: Record) -> dict[str, Any]:
    """One row of ``pending`` (schemas/defs.json pending_row)."""
    return {
        "id": record.id,
        "tool": "review-respond",
        "action": record.action,
        "target": record.pr,
        "created": ts(record.created_at),
        "summary": summary(record),
        "expires": ts(record.expires_at),
        "state": record.state,
        "pr": record.pr,
        "diff_sha256": record.diff_sha256,
        "content_sha256": record.content_sha256,
        "files_changed": record.diff_files,
        "reply_count": len(record.replies),
    }


def pending_object(record: Record, text: RecordText) -> dict[str, Any]:
    """The record in full (schemas/defs.json pending); text fields are sanitized."""
    replies = [
        {
            "comment_id": r.comment_id,
            # TODO(#107): review rows store thread_id as ''; normalize to None here.
            "thread_id": r.thread_id,
            "body": sanitize(body, newlines=True),
            "dedupe_key": r.dedupe_key,
            "status": r.status,
            "status_reason": r.status_reason,
            "threaded": r.threaded,
            "sha256": r.body_sha256,
        }
        for r, body in zip(record.replies, text.replies, strict=True)
    ]
    flags = [
        {
            "where": None if f.where is None else sanitize(f.where, max_chars=MAX_FIELD_CHARS),
            "cause": f.cause,
            "line": f.line,
        }
        for f in record.flags
    ]
    return {
        "id": record.id,
        "pr": record.pr,
        "repo": record.repo,
        "round": record.round,
        "head_sha": record.head_sha,
        "head_ref": record.head_ref,
        "base_ref": record.base_ref,
        "agent_id": record.agent_id,
        "throwaway_id": record.throwaway_id,
        "changed_files": list(record.changed_files),
        "deleted_files": list(record.deleted_files),
        "commit_message": sanitize(text.message, newlines=True),
        "replies": replies,
        "diff_sha256": record.diff_sha256,
        "diff_stats": {
            "files": record.diff_files,
            "additions": record.diff_additions,
            "deletions": record.diff_deletions,
        },
        "diff_file_sha256": record.diff_file_sha256,
        "message_sha256": record.message_sha256,
        "removed_line_count": record.removed_line_count,
        "flags": flags,
        "content_sha256": record.content_sha256,
        "no_reply_comment_ids": list(record.no_reply_comment_ids),
        "commit_shas": list(record.commit_shas),
        "commit_sha": record.commit_sha,
        "moved_head": record.moved_head,
        "redone_at": None if record.redone_at is None else ts(record.redone_at),
        "clean_throwaway_id": record.clean_throwaway_id,
        "push_started_at": None if record.push_started_at is None else ts(record.push_started_at),
        "edited": record.edited,
        "state": record.state,
        "created": ts(record.created_at),
        "expires": ts(record.expires_at),
    }


def _block(label: str, body: str) -> list[str]:
    return [label, *("    " + line for line in body.split("\n"))]


def show_record(
    store: Store, record_id: str, clean: Callable[[str], CleanedMessage] | None = None
) -> Outcome:
    state = store.source
    if state is None:
        raise CliError("internal", "no state directory to read the stored files from")
    record = pending.get_record(store.conn, record_id)
    if record is None:
        raise CliError("not_found", "no pending record matches")
    text = pending.read_text(state, record)
    return render_record(record, text, cleaned=None if clean is None else clean(text.message))


def render_record(
    record: Record, text: RecordText, cleaned: CleanedMessage | None = None
) -> Outcome:
    """The ``show`` result of a record whose stored files ``text`` was just verified (``confirm``
    prints the same text before it asks). With ``cleaned`` the human text shows the message as it
    will be committed, then the lines the procedure removed and their count (the JSON keeps the
    stored message, sanitized, and the stored ``removed_line_count``)."""
    item = pending_object(record, text)
    diff = _text(text.diff.decode("utf-8", "surrogateescape"))
    added = count_non_ascii_added(text.diff)
    per_reply = [
        {"comment_id": r.comment_id, "count": _non_ascii(body)}
        for r, body in zip(record.replies, text.replies, strict=True)
    ]
    payload: dict[str, Any] = {
        "object_type": "pending",
        "pending": item,
        "diff": diff,
        "non_ascii_added": added,
        "non_ascii_message": _non_ascii(text.message),
        "non_ascii_replies": per_reply,
    }
    lines = [
        sanitize_line(
            f"{record.id}  {record.state}  pr={record.pr}  round={record.round}  {summary(record)}"
        ),
        f"content_sha256: {record.content_sha256}",
        f"expires: {item['expires']}",
    ]
    if record.flags:
        lines.append("flags (confirm needs --allow-sensitive):")
        lines += [
            sanitize_line(f"  {f['cause']} where={f['where']} line={f['line']}")
            for f in item["flags"]
        ]
    if cleaned is None:
        lines += _block(
            f"commit message (agent-written, untrusted; non-ASCII characters: "
            f"{payload['non_ascii_message']}):",
            item["commit_message"],
        )
    else:
        lines += _block(
            f"commit message as committed (agent-written, untrusted; trailer added by"
            f" review-respond; non-ASCII characters in the stored message:"
            f" {payload['non_ascii_message']}):",
            _text(cleaned.text.rstrip("\n")),
        )
        lines.append(f"removed lines: {cleaned.removed_count}")
        lines += [sanitize_line(f"    - {line}") for line in cleaned.removed]
    for reply, count in zip(item["replies"], per_reply, strict=True):
        lines += _block(
            sanitize_line(
                f"reply to {reply['comment_id']} [{reply['status']}] (agent-written, untrusted;"
                f" non-ASCII characters: {count['count']}):"
            ),
            reply["body"],
        )
    if record.no_reply_comment_ids:
        lines.append("comments with no reply:")
        lines += [sanitize_line(f"  {c}") for c in record.no_reply_comment_ids]
    if diff:
        lines += _block(
            f"diff (agent-written, untrusted; non-ASCII characters in added lines: {added}):", diff
        )
    return Outcome(payload, "\n".join(lines) + "\n")


def handle_pending(ctx: Context, args: argparse.Namespace) -> Outcome:
    if ctx.store is None:
        raise CliError("internal", "the command ran without a state database")
    rows = [pending_row(r) for r in pending.list_open(ctx.store.conn)]
    human = (
        "".join(
            sanitize_line(
                f"{r['id']}  {r['state']}  {r['target']}  {r['summary']}  expires {r['expires']}"
            )
            + "\n"
            for r in rows
        )
        or "no pending confirmations\n"
    )
    return Outcome({"pending": rows}, human)
