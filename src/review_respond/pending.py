"""The pending record (docs/interface.md: Pending confirmations, Record). Stage 3.

A validated round becomes one record: ``rp-`` plus 8 base32 characters, inserted in the same
transaction that moves the round to ``pending`` and its delivered comments to ``handled``
(``insert_record`` is the ``extra`` step of ``Rounds.to_pending``). The text it keeps (the stored
diff, the commit message, each reply body) lives in stored files under ``files/<record id>/``,
named by their sha256; the row keeps the hashes and ``show`` re-checks every file against them.
``content_sha256`` covers the diff, the message and the replies in record order.

Seams owned by later issues:

- ``reject``, ``edit`` and ``drop-reply`` (``recordcmd.py``, #30) write the record (``edited``,
  the new ``content_sha256``, ``redone_at``, the reply statuses) through ``recordstate.dispatch``.
- ``recordend.py`` (#31): ``end_record`` (reject, expiry, closed PR) with the round's settle in
  one transaction, ``Cleanup.run_pr`` after it, and the ``remote_moved`` comparison.
- ``confirm`` (#32, ``confirm.py``) writes ``clean_throwaway_id`` (``confirmdiff.py``),
  ``moved_head`` and, for a late-landed push, ``state`` and ``commit_sha``. The commit step (#33)
  writes ``commit_shas`` and ``removed_line_count``. The push step (#34, ``confirmpush.py``) writes
  ``state`` (``pushing``, ``pushed``, back to ``pending``), ``commit_shas``, ``push_started_at`` and
  ``commit_sha``. The replies and finish step (#35, ``confirmreply.py``) write the reply statuses,
  ``threaded`` and, for a record without a diff, ``pending`` -> ``pushed``; ``done`` is
  ``recordcmd.finish_pushed``.
- ``post-pending`` is queued by ``insert_record``'s transaction (``outbox.queue_post_pending``).
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from . import outbox
from .artifact import Artifact
from .commitmsg import removed_line_count
from .diffstore import Flag, StoredDiff
from .errors import CliError
from .store import StateDir

OPEN_STATES: Final = ("pending", "pushing", "pushed")
TERMINAL_STATES: Final = ("done", "rejected", "expired", "closed")
STATES: Final = (*OPEN_STATES, *TERMINAL_STATES)
MAX_ID_ATTEMPTS: Final = 8

_ALPHABET: Final = "abcdefghijklmnopqrstuvwxyz234567"
_ID_RE: Final = re.compile(r"rp-[a-z2-7]{8}")
_PREFIX_RE: Final = re.compile(r"rp-[a-z2-7]{4,8}")


def _tampered(what: str) -> CliError:
    return CliError("state_unsafe", f"the state database holds {what} that is not valid")


# ---- ids and hashes ------------------------------------------------------------------------


def new_record_id() -> str:
    """``rp-`` plus 8 random characters of ``[a-z2-7]``."""
    return "rp-" + "".join(secrets.choice(_ALPHABET) for _ in range(8))


def new_unused_record_id(conn: sqlite3.Connection) -> str:
    for _ in range(MAX_ID_ATTEMPTS):
        rid = new_record_id()
        if (
            not has_records(conn)
            or conn.execute("SELECT 1 FROM records WHERE id = ?", (rid,)).fetchone() is None
        ):
            return rid
    raise CliError("internal", "could not find an unused pending id")


def is_record_id(text: object) -> bool:
    return isinstance(text, str) and _ID_RE.fullmatch(text) is not None


def resolve_record_id(conn: sqlite3.Connection, text: str) -> str:
    """The id a full id or a unique prefix (4 to 8 characters after ``rp-``) names: ``usage`` for
    a malformed argument, ``not_found`` for none, ``ambiguous`` (exit 21) for several."""
    if not isinstance(text, str) or not _PREFIX_RE.fullmatch(text):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise CliError("usage", "a pending id is rp- plus 4 to 8 characters of a-z and 2-7")
    if not has_records(conn):
        raise CliError("not_found", "no pending record matches")
    found = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM records WHERE substr(id, 1, ?) = ? ORDER BY id LIMIT 2",
            (len(text), text),
        )
    ]
    if not found:
        raise CliError("not_found", "no pending record matches")
    if len(found) > 1:
        raise CliError("ambiguous", "the id prefix matches several pending records")
    return found[0]


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content_hash(
    diff_sha256: str | None, message_sha256: str, replies: Sequence[tuple[str, str]]
) -> str:
    """The sha256 of ``diff:<sha or none>``, ``message:<sha>`` and one ``reply:<comment id>:<sha>``
    line per reply in record order, joined by ``\\n`` (UTF-8)."""
    lines = [f"diff:{diff_sha256 or 'none'}", f"message:{message_sha256}"]
    lines += [f"reply:{comment_id}:{sha}" for comment_id, sha in replies]
    return sha256_hex("\n".join(lines).encode("utf-8", "surrogatepass"))


# ---- rows ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReplyRow:
    comment_id: str
    thread_id: str | None
    body_sha256: str
    dedupe_key: str
    status: str
    status_reason: str | None
    threaded: bool | None


@dataclass(frozen=True)
class Record:
    id: str
    pr: str
    round: str
    repo: str
    head_sha: str
    head_ref: str
    base_ref: str
    agent_id: str | None
    throwaway_id: str | None
    changed_files: tuple[str, ...]
    deleted_files: tuple[str, ...]
    message_sha256: str
    diff_sha256: str | None
    diff_file_sha256: str | None
    content_sha256: str
    diff_files: int
    diff_additions: int
    diff_deletions: int
    flags: tuple[Flag, ...]
    no_reply_comment_ids: tuple[str, ...]
    removed_line_count: int
    commit_shas: tuple[str, ...]
    commit_sha: str | None
    moved_head: str | None
    clean_throwaway_id: str | None
    push_started_at: float | None
    redone_at: float | None
    edited: bool
    state: str
    rev: int
    created_at: float
    expires_at: float
    ended_at: float | None
    replies: tuple[ReplyRow, ...]
    decision_ids: tuple[str, ...] = ()  # the ids the pre-push hooks gave (push audit)

    @property
    def action(self) -> str:
        return "push_and_reply" if self.changed_files or self.deleted_files else "reply"

    @property
    def open(self) -> bool:
        return self.state in OPEN_STATES


_COLUMNS: Final = (
    "id, pr, round, repo, head_sha, head_ref, base_ref, agent_id, throwaway_id, changed_files,"
    " deleted_files, message_sha256, diff_sha256, diff_file_sha256, content_sha256, diff_files,"
    " diff_additions, diff_deletions, flags, no_reply_comment_ids, removed_line_count,"
    " commit_shas, commit_sha, moved_head, clean_throwaway_id, push_started_at, redone_at,"
    " edited, state, rev, created_at, expires_at, ended_at, decision_ids"
)


def _strings(text: str, what: str) -> tuple[str, ...]:
    try:
        doc = json.loads(text)
    except ValueError:
        raise _tampered(what) from None
    if not isinstance(doc, list) or not all(isinstance(x, str) for x in doc):  # pyright: ignore[reportUnknownVariableType]
        raise _tampered(what)
    return tuple(doc)  # pyright: ignore[reportUnknownArgumentType]


def _flags(text: str) -> tuple[Flag, ...]:
    try:
        doc = json.loads(text)
        return tuple(Flag(f["where"], f["cause"], f["line"]) for f in doc)
    except (ValueError, KeyError, TypeError):
        raise _tampered("a record's flags") from None


def has_records(conn: sqlite3.Connection) -> bool:
    """False for a database from before the records table (a read-only open never migrates)."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'records'"
        ).fetchone()
        is not None
    )


def _replies(conn: sqlite3.Connection, record_id: str) -> tuple[ReplyRow, ...]:
    return tuple(
        ReplyRow(r[0], r[1], r[2], r[3], r[4], r[5], None if r[6] is None else bool(r[6]))
        for r in conn.execute(
            "SELECT comment_id, thread_id, body_sha256, dedupe_key, status, status_reason, threaded"
            " FROM record_replies WHERE record = ? ORDER BY position",
            (record_id,),
        )
    )


def _record(conn: sqlite3.Connection, v: Sequence[Any]) -> Record:
    if v[28] not in STATES:
        raise _tampered("a record state")
    return Record(
        id=v[0], pr=v[1], round=v[2], repo=v[3], head_sha=v[4], head_ref=v[5], base_ref=v[6],
        agent_id=v[7], throwaway_id=v[8], changed_files=_strings(v[9], "a record's files"),
        deleted_files=_strings(v[10], "a record's files"), message_sha256=v[11],
        diff_sha256=v[12], diff_file_sha256=v[13], content_sha256=v[14], diff_files=v[15],
        diff_additions=v[16], diff_deletions=v[17], flags=_flags(v[18]),
        no_reply_comment_ids=_strings(v[19], "a record's comment ids"), removed_line_count=v[20],
        commit_shas=_strings(v[21], "a record's commit shas"), commit_sha=v[22], moved_head=v[23],
        clean_throwaway_id=v[24], push_started_at=v[25], redone_at=v[26], edited=bool(v[27]),
        state=v[28], rev=v[29], created_at=v[30], expires_at=v[31], ended_at=v[32],
        replies=_replies(conn, v[0]),
        decision_ids=_strings(v[33], "a record's decision ids"),
    )  # fmt: skip


def get_record(conn: sqlite3.Connection, record_id: str) -> Record | None:
    if not has_records(conn):
        return None
    found = conn.execute(f"SELECT {_COLUMNS} FROM records WHERE id = ?", (record_id,)).fetchone()
    return None if found is None else _record(conn, found)


def record_of_round(conn: sqlite3.Connection, round_id: str) -> Record | None:
    if not has_records(conn):
        return None
    found = conn.execute(f"SELECT {_COLUMNS} FROM records WHERE round = ?", (round_id,)).fetchone()
    return None if found is None else _record(conn, found)


def list_open(conn: sqlite3.Connection) -> list[Record]:
    """Records in ``pending``, ``pushing`` and ``pushed``, oldest first."""
    if not has_records(conn):
        return []
    marks = ", ".join("?" for _ in OPEN_STATES)
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM records WHERE state IN ({marks}) ORDER BY created_at, id",
        OPEN_STATES,
    ).fetchall()
    return [_record(conn, r) for r in rows]


def open_record_id(conn: sqlite3.Connection, pr: str) -> str | None:
    """The id of the PR's open record (pending, pushing or pushed), if any."""
    if not has_records(conn):
        return None
    marks = ", ".join("?" for _ in OPEN_STATES)
    found = conn.execute(
        f"SELECT id FROM records WHERE pr = ? AND state IN ({marks})", (pr, *OPEN_STATES)
    ).fetchone()
    return None if found is None else found[0]


def record_open(conn: sqlite3.Connection, pr: str) -> bool:
    """``HandledSet``'s ``record_open``: a record of the PR is pending, pushing or pushed."""
    return open_record_id(conn, pr) is not None


# ---- recording -----------------------------------------------------------------------------


@dataclass(frozen=True)
class RecordFiles:
    """The stored files of one record: the hashes the row keeps."""

    diff_sha256: str | None
    message_sha256: str
    reply_sha256: tuple[str, ...]


def store_files(
    state: StateDir, record_id: str, stored: StoredDiff, artifact: Artifact
) -> RecordFiles:
    """Write the diff, the message and each reply body under the record's directory, named by
    sha256. Files only: a crash before the record's transaction leaves a directory nothing
    names, which the caller removes (``StateDir.delete_owner_files``)."""
    diff = state.put_file(record_id, stored.text) if stored.text else None
    message = state.put_file(record_id, artifact.commit_message.encode("utf-8", "surrogatepass"))
    replies = tuple(
        state.put_file(record_id, r.body.encode("utf-8", "surrogatepass")) for r in artifact.replies
    )
    return RecordFiles(diff, message, replies)


def dedupe_key(record_id: str, comment_id: str) -> str:
    """``respond:<pending id>:<first 20 hex of sha256(comment id)>`` (forgectl's key grammar)."""
    return f"respond:{record_id}:{sha256_hex(comment_id.encode('utf-8', 'surrogatepass'))[:20]}"


def insert_record(
    conn: sqlite3.Connection,
    *,
    record_id: str,
    round_id: str,
    repo: str,
    artifact: Artifact,
    stored: StoredDiff,
    files: RecordFiles,
    delivered: Sequence[str],
    ttl_seconds: float,
    now: float,
) -> None:
    """Insert the record and its replies inside the caller's transaction (the ``extra`` step of
    ``Rounds.to_pending``). A record with no diff has no changed or deleted files."""
    rnd = conn.execute(
        "SELECT pr, head_sha, agent_id, throwaway_id FROM rounds WHERE id = ?", (round_id,)
    ).fetchone()
    pr = (
        None
        if rnd is None
        else conn.execute("SELECT head_ref, base_ref FROM prs WHERE pr = ?", (rnd[0],)).fetchone()
    )
    if rnd is None or pr is None or rnd[1] is None:
        raise CliError("internal", f"round {round_id} has no PR or head to record")
    replied = [r.comment_id for r in artifact.replies]
    pairs = list(zip(replied, files.reply_sha256, strict=True))
    changed = [] if stored.empty else list(artifact.changed_files)
    deleted = [] if stored.empty else list(artifact.deleted_files)
    columns = (
        "id, pr, round, repo, head_sha, head_ref, base_ref, agent_id, throwaway_id, changed_files,"
        " deleted_files, message_sha256, diff_sha256, diff_file_sha256, content_sha256, diff_files,"
        " diff_additions, diff_deletions, flags, no_reply_comment_ids, removed_line_count,"
        " commit_shas, edited, state, created_at, expires_at"
    )
    flags = [{"where": f.where, "cause": f.cause, "line": f.line} for f in stored.flags]
    values = (
        record_id, rnd[0], round_id, repo, rnd[1], pr[0], pr[1], rnd[2], rnd[3],
        json.dumps(changed), json.dumps(deleted), files.message_sha256, files.diff_sha256,
        files.diff_sha256, content_hash(files.diff_sha256, files.message_sha256, pairs),
        stored.stats.files, stored.stats.additions, stored.stats.deletions, json.dumps(flags),
        json.dumps([c for c in delivered if c not in replied]),
        removed_line_count(artifact.commit_message), "[]", 0, "pending", now,
        now + ttl_seconds,
    )  # fmt: skip
    marks = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO records ({columns}) VALUES ({marks})", values)
    for position, (comment_id, sha) in enumerate(pairs):
        thread = conn.execute(
            # a review row stores thread_id as '' (NOT NULL column); a reply has no thread then
            "SELECT thread_id FROM comments WHERE pr = ? AND comment_id = ?",
            (rnd[0], comment_id),
        ).fetchone()
        conn.execute(
            "INSERT INTO record_replies (record, position, comment_id, thread_id, body_sha256,"
            " dedupe_key) VALUES (?, ?, ?, ?, ?, ?)",
            (record_id, position, comment_id, thread[0] or None if thread else None, sha,
             dedupe_key(record_id, comment_id)),
        )  # fmt: skip
    outbox.queue_post_pending(conn, record_id, now)


# ---- reading the stored files --------------------------------------------------------------


@dataclass(frozen=True)
class RecordText:
    """The verified stored text of a record (raw: untrusted until sanitized)."""

    diff: bytes
    message: str
    replies: tuple[str, ...]


def read_text(state: StateDir, record: Record) -> RecordText:
    """Read every stored file of the record and check it against the row: each file's own hash
    (``StateDir.get_file``), the diff's sha256 and ``content_sha256`` recomputed from the parts.
    Any difference is ``state_unsafe`` (exit 12)."""
    diff = b""
    if record.diff_sha256 is not None:
        assert record.diff_file_sha256 is not None
        diff = state.get_file(record.id, record.diff_file_sha256)
        if sha256_hex(diff) != record.diff_sha256:
            raise _tampered("a stored diff that differs from its record")
    message = state.get_file(record.id, record.message_sha256)
    bodies = tuple(state.get_file(record.id, r.body_sha256) for r in record.replies)
    expected = content_hash(
        record.diff_sha256,
        record.message_sha256,
        [(r.comment_id, r.body_sha256) for r in record.replies],
    )
    if expected != record.content_sha256:
        raise _tampered("a content hash that differs from its parts")
    return RecordText(
        diff,
        message.decode("utf-8", "replace"),
        tuple(b.decode("utf-8", "replace") for b in bodies),
    )
