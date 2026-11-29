"""The stored diff and its flags (docs/interface.md: Stored diff, Off-limits paths). Stage 3.

This module has two halves.

The pure half (this file's top): the off-limits matcher (review-watch's path-matching rules), the
parsers of ``diff --cached --name-status -z`` and ``--numstat -z`` and ``review_flags``. They read
bytes and return values; nothing here runs a program.

The stage (``DiffStage``, below): from a validated artifact and the round's throwaway, create the
clean checkout, extract exactly the listed files, run hardened ``add`` and ``diff --cached``
(``hgit.HardenedGit``) and return a ``DiffOutcome``. It stops before the pending record:
``pending.store_files`` stores ``StoredDiff.text`` (a file named by ``sha256`` under the record's
directory) and ``pending.insert_record`` the record; the stage itself writes nothing to the state
except the temporary lists and the clean checkout's row in ``throwaway_cleanups`` (role
``clean``).

Everything in the diff, the listings and the lists is agent-written, so untrusted: it is stored as
bytes, parsed strictly, and only sanitized text reaches a log line or an error message.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import labels
from .artifact import Artifact, check_path_state
from .errors import FATAL_CODES, CliError
from .gateway import Gateway, GatewayError, Result, Wtctl
from .hgit import HardenedGit, HardenedGitError
from .prompt import sanitize
from .settings import check_throwaway_root
from .store import FILES_DIR, Lease, StateDir, round_lease_key

MAX_FLAGS: Final = 100
LONG_LINE_BYTES: Final = 2000
_SECRET_RE: Final = re.compile(
    rb"-----BEGIN |ghp_|gho_|ghs_|ghu_|github_pat_|glpat-|AKIA[0-9A-Z]{16}|xox[abp]-"
)
_STATUSES: Final = frozenset("AMDT")
_COUNT_RE: Final = re.compile(r"0|[1-9][0-9]{0,15}")


class DiffParseError(ValueError):
    """A listing git printed does not have the documented shape (fail closed: ``diff_failed``)."""


# ---- the matcher ---------------------------------------------------------------------------------

_ASCII_LOWER: Final = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}


def _fold(text: str) -> str:
    return text.translate(_ASCII_LOWER)


def _untrusted_path(path: str) -> bool:
    """A path the matcher will not judge (empty, git-quoted, backslash, control, replacement
    character): it counts as off-limits (fails closed)."""
    if not path or path[0] == '"' or "\\" in path or "�" in path:
        return True
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in path)  # C0, DEL, C1


def _segment_match(pattern: str, text: str) -> bool:
    """``*`` and ``?`` within one segment. Two-pointer with a single backtrack point: O(n*m)."""
    p = t = 0
    star = -1
    mark = 0
    while t < len(text):
        if p < len(pattern) and pattern[p] == "*":
            star, mark = p, t
            p += 1
        elif p < len(pattern) and (pattern[p] == "?" or pattern[p] == text[t]):
            p += 1
            t += 1
        elif star >= 0:
            mark += 1
            t = mark
            p = star + 1
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


def _path_match(pattern: list[str], parts: list[str]) -> bool:
    """Pattern segments against path segments; ``**`` is zero or more whole segments."""
    # positions[j]: pattern prefix of i segments can match the first j path segments
    reach = {0}
    for seg in pattern:
        nxt: set[int] = set()
        if seg == "**":
            if reach:
                nxt = set(range(min(reach), len(parts) + 1))
        else:
            for j in reach:
                if j < len(parts) and _segment_match(seg, parts[j]):
                    nxt.add(j + 1)
        reach = nxt
        if not reach:
            return False
    return len(parts) in reach


class OffLimits:
    """The ``off_limits`` list (review-watch's Path matching): ``/``-split segments, ``*`` and
    ``?`` inside a segment, ``**`` for zero or more whole segments, a pattern without ``/``
    matching the last segment at any depth, a pattern with ``/`` anchored at the root, ASCII case
    folding on both sides. The patterns were validated by the config."""

    def __init__(self, patterns: Iterable[str]) -> None:
        self._patterns: list[list[str]] = []
        for pattern in patterns:
            segments = _fold(pattern).split("/")
            self._patterns.append(segments if "/" in pattern else ["**", *segments])

    def matches(self, path: str) -> bool:
        if _untrusted_path(path):
            return True
        parts = _fold(path).split("/")
        return any(_path_match(p, parts) for p in self._patterns)


# ---- the listings --------------------------------------------------------------------------------


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


def parse_name_status(raw: bytes) -> list[tuple[str, str]]:
    """``diff --cached --name-status -z --no-renames``: ``(status, path)`` pairs. A rename, a
    copy, an unknown status, an empty path or an unterminated listing is refused."""
    if not raw:
        return []
    if not raw.endswith(b"\0"):
        raise DiffParseError("the name-status listing is not NUL terminated")
    fields = raw[:-1].split(b"\0")
    if len(fields) % 2:
        raise DiffParseError("the name-status listing has a status without a path")
    out: list[tuple[str, str]] = []
    for i in range(0, len(fields), 2):
        status, path = fields[i].decode("ascii", "replace"), fields[i + 1]
        if status not in _STATUSES:
            raise DiffParseError("the name-status listing has a status review-respond refuses")
        if not path:
            raise DiffParseError("the name-status listing has an empty path")
        out.append((status, _decode(path)))
    return out


@dataclass(frozen=True)
class NumstatEntry:
    """``additions`` and ``deletions`` are None for a binary file (git prints ``-``)."""

    additions: int | None
    deletions: int | None
    path: str


def parse_numstat(raw: bytes) -> list[NumstatEntry]:
    """``diff --cached --numstat -z --no-renames``: ``adds TAB dels TAB path NUL`` records."""
    if not raw:
        return []
    if not raw.endswith(b"\0"):
        raise DiffParseError("the numstat listing is not NUL terminated")
    out: list[NumstatEntry] = []
    for record in raw[:-1].split(b"\0"):
        parts = record.split(b"\t")
        if len(parts) != 3 or not parts[2]:
            raise DiffParseError("a numstat record is not 'adds TAB dels TAB path'")
        adds, dels = parts[0].decode("ascii", "replace"), parts[1].decode("ascii", "replace")
        if adds == "-" and dels == "-":
            out.append(NumstatEntry(None, None, _decode(parts[2])))
            continue
        if not (_COUNT_RE.fullmatch(adds) and _COUNT_RE.fullmatch(dels)):
            raise DiffParseError("a numstat count is not a number or a pair of dashes")
        out.append(NumstatEntry(int(adds), int(dels), _decode(parts[2])))
    return out


# ---- flags ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Flag:
    """One reason ``confirm`` needs ``--allow-sensitive``. ``where`` is a path, ``commit_message``
    or a reply's comment id (None for ``oversized`` and ``truncated``); ``line`` is the 1-based
    line of the stored diff, of the message or of the reply body (None for the other causes)."""

    where: str | None
    cause: str
    line: int | None


def _added_lines(text: bytes, files: Sequence[str]) -> Iterable[tuple[int, str | None, bytes]]:
    """``(line number, path, line without its '+')`` for every added line of a patch. The path is
    the one at the same position of ``files`` (the patch and the listing have the same order); a
    line starting with ``+`` is added only inside a hunk, so ``+++ b/x`` headers never count."""
    file_index = -1
    in_hunk = False
    for number, line in enumerate(text.split(b"\n"), start=1):
        if line.startswith(b"diff --git "):
            file_index += 1
            in_hunk = False
        elif not in_hunk:
            if line.startswith(b"@@ "):
                in_hunk = True
        elif line.startswith(b"+"):
            path = files[file_index] if 0 <= file_index < len(files) else None
            yield number, path, line[1:]


def count_non_ascii_added(text: bytes) -> int:
    """The number of non-ASCII characters in the added lines of a stored patch (bytes that are
    not valid UTF-8 count one each): what ``show`` prints so a reviewer sees look-alike text."""
    total = 0
    for _, _, line in _added_lines(text, ()):
        total += sum(1 for ch in line.decode("utf-8", "surrogateescape") if ord(ch) > 0x7F)
    return total


def _header_count(text: bytes) -> int:
    """The number of ``diff --git`` headers of a patch (outside hunks, as ``_added_lines``)."""
    count = 0
    in_hunk = False
    for line in text.split(b"\n"):
        if line.startswith(b"diff --git "):
            count += 1
            in_hunk = False
        elif not in_hunk and line.startswith(b"@@ "):
            in_hunk = True
    return count


def _secret_lines(where: str, text: str) -> list[Flag]:
    out: list[Flag] = []
    for number, line in enumerate(text.encode("utf-8", "replace").split(b"\n"), start=1):
        if _SECRET_RE.search(line):
            out.append(Flag(where, "secret_pattern", number))
    return out


def review_flags(
    *,
    touched: Sequence[str],
    numstat: Sequence[NumstatEntry],
    text: bytes,
    message: str,
    replies: Sequence[tuple[str, str]],
    off_limits: OffLimits,
    diff_bytes: int,
) -> tuple[Flag, ...]:
    """The flags list: causes in the order off_limits, binary, oversized, long_line,
    secret_pattern (diff, message, replies), at most ``MAX_FLAGS`` followed by one ``truncated``
    entry when there were more. ``touched`` is the name-status paths in listing order."""
    found: list[Flag] = []
    found += [Flag(p, "off_limits", None) for p in touched if off_limits.matches(p)]
    found += [Flag(e.path, "binary", None) for e in numstat if e.additions is None]
    if len(text) > diff_bytes:
        found.append(Flag(None, "oversized", None))
    added = list(_added_lines(text, touched))
    found += [Flag(p, "long_line", n) for n, p, line in added if len(line) > LONG_LINE_BYTES]
    found += [Flag(p, "secret_pattern", n) for n, p, line in added if _SECRET_RE.search(line)]
    # the message flags count the RAW message (as the artifact delivered it, before the commit
    # procedure), as docs/interface.md says: they are computed on the text the record stores
    found += _secret_lines("commit_message", message)
    for comment_id, body in replies:
        found += _secret_lines(comment_id, body)
    if len(found) > MAX_FLAGS:
        return (*found[:MAX_FLAGS], Flag(None, "truncated", None))
    return tuple(found)


# ---- the stored diff -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Stats:
    files: int
    additions: int
    deletions: int


@dataclass(frozen=True)
class StoredDiff:
    """What the pending record keeps (``pending.py``). ``text`` is the ``diff --cached`` patch,
    empty with ``sha256`` None when the artifact's files changed nothing (``empty``); ``touched`` is
    every path of the name-status listing, never the artifact's lists."""

    text: bytes
    sha256: str | None
    stats: Stats
    flags: tuple[Flag, ...]
    touched: tuple[str, ...]

    @property
    def empty(self) -> bool:
        return self.sha256 is None


def digest(text: bytes) -> str:
    return hashlib.sha256(text).hexdigest()


def assemble(
    *,
    text: bytes,
    name_status: bytes,
    numstat: bytes,
    message: str,
    replies: Sequence[tuple[str, str]],
    off_limits: OffLimits,
    diff_bytes: int,
) -> StoredDiff:
    """The stored diff of three git outputs. ``DiffParseError`` when they disagree in shape."""
    listed = parse_name_status(name_status)
    counted = parse_numstat(numstat)
    if sorted(p for _, p in listed) != sorted(e.path for e in counted):
        raise DiffParseError("the name-status and numstat listings name different paths")
    if _header_count(text) != len(listed):
        # a typechange prints two headers for one listed path: the positional mapping of added
        # lines to paths would be wrong, so the listing and the patch must agree (fail closed)
        raise DiffParseError("the patch and the name-status listing do not have the same files")
    touched = tuple(p for _, p in listed)
    flags = review_flags(
        touched=touched, numstat=counted, text=text, message=message, replies=replies,
        off_limits=off_limits, diff_bytes=diff_bytes,
    )  # fmt: skip
    stats = Stats(
        files=len(listed),
        additions=sum(e.additions or 0 for e in counted),
        deletions=sum(e.deletions or 0 for e in counted),
    )
    return StoredDiff(text, digest(text) if text else None, stats, flags, touched)


# ---- the stage -----------------------------------------------------------------------------------

ACTOR: Final = "auto:review-respond"
REMOVE_TIMEOUT: Final = 30.0
MAX_DIFF_BYTES: Final = 32 * 1024 * 1024  # a larger patch is not stored: diff_failed
MAX_LISTING_BYTES: Final = 8 * 1024 * 1024
_WT_RE: Final = re.compile(r"wt-[a-z2-7]{8}")


@dataclass(frozen=True)
class DiffOutcome:
    """The stage's answer: ``stored`` on success, else ``failure`` (``diff_failed``,
    ``empty_result`` or ``artifact_invalid`` with ``detail`` ``path_state``) and a one-line
    ``message`` for a developer. It is sanitized and cut, and may quote a path of the
    artifact (a path-state check or wtctl's own text names it); the job logs only the fixed failure
    code (``Job._warn(outcome.failure)``), never this text."""

    stored: StoredDiff | None = None
    failure: str | None = None
    detail: str | None = None
    message: str = ""
    # confirm time (``keep_clean``): the clean checkout the stage kept, for the commit
    clean_id: str | None = None
    clean_root: str | None = None

    @property
    def ok(self) -> bool:
        return self.failure is None


class _Fail(Exception):
    def __init__(self, message: str, *, failure: str = "diff_failed", detail: str | None = None):
        super().__init__(message)
        self.failure, self.detail = failure, detail


def _doc(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def _nul_list(paths: Iterable[str]) -> bytes:
    return b"".join(p.encode("utf-8") + b"\0" for p in paths)


class ForeignCleanError(CliError):
    """The id wtctl answered is already recorded for another round or use: not ours to remove."""


def record_clean(lease: Lease, round_id: str, throwaway_id: str, now: float) -> None:
    """Record a clean checkout of this round in its own transaction (``throwaway_cleanups``,
    role ``clean``, ``pending``), before anything else is done with it: the cleanup removes it
    once the round is no longer running, whatever happens to this process."""
    if lease.key != round_lease_key(round_id) or not _WT_RE.fullmatch(throwaway_id):
        raise ValueError("a clean checkout is recorded under its round's lease, by a plain id")
    with lease.transaction() as conn:
        row = conn.execute("SELECT state FROM rounds WHERE id = ?", (round_id,)).fetchone()
        if row is None or row[0] != "running":
            raise CliError("internal", f"round {round_id} is not running: no clean checkout")
        known = conn.execute(
            "SELECT round, role FROM throwaway_cleanups WHERE throwaway_id = ?", (throwaway_id,)
        ).fetchone()
        if known is not None:
            if tuple(known) != (round_id, "clean"):
                raise ForeignCleanError(
                    "internal", "a throwaway id is already recorded for another use"
                )
            return
        conn.execute(
            "INSERT INTO throwaway_cleanups (throwaway_id, round, role, state, failed_passes,"
            " warned_at, updated_at) VALUES (?, ?, 'clean', 'pending', 0, NULL, ?)",
            (throwaway_id, round_id, now),
        )


def mark_clean_removed(lease: Lease, round_id: str, throwaway_id: str, now: float) -> None:
    with lease.transaction() as conn:
        conn.execute(
            "UPDATE throwaway_cleanups SET state = 'removed', rev = rev + 1, updated_at = ?"
            " WHERE throwaway_id = ? AND round = ? AND role = 'clean' AND state = 'pending'",
            (now, throwaway_id, round_id),
        )


def pending_clean_ids(lease: Lease, round_id: str) -> list[str]:
    rows = lease.store.conn.execute(
        "SELECT throwaway_id FROM throwaway_cleanups"
        " WHERE round = ? AND role = 'clean' AND state = 'pending' ORDER BY updated_at",
        (round_id,),
    ).fetchall()
    return [r[0] for r in rows]


class DiffStage:
    """Build the stored diff of one round (interface: Stored diff, record time).

    ``run`` never raises for a failure of the diff: it answers a ``DiffOutcome`` and has removed
    (or left recorded, for the cleanup) the clean checkout it created. It holds the round's lease
    (``lease``). Files it writes (the lists) live in the round's own stored-file directory, which
    only this user can enter."""

    def __init__(
        self,
        *,
        wtctl: Wtctl,
        git_gateway: Gateway,
        state: StateDir,
        lease: Lease,
        off_limits: Sequence[str],
        diff_bytes: int,
        config_dir: str,
        warn: Callable[[str], None] = lambda code: None,
        now: Callable[[], float] = time.time,
        record_clean_with: Callable[[str], None] | None = None,
        keep_clean: bool = False,
        strict: bool = False,
        pending_id: str | None = None,
    ) -> None:
        self.wtctl = wtctl
        self.git_gateway = git_gateway
        self.state = state
        self.lease = lease
        self.off_limits = OffLimits(off_limits)
        self.diff_bytes = diff_bytes
        self.config_dir = config_dir
        self.warn = warn
        self.now = now
        # ``confirm`` records its clean checkout on the pending record (with a ``role=clean``
        # cleanup row) and keeps it for the commit; record time records it on the running round
        # and removes it with the stage.
        self._record_with = record_clean_with
        self.keep_clean = keep_clean
        # ``confirm`` (strict): a lost lease, an unsafe state or a version skew is not a failed
        # diff, it propagates; and nothing is removed once the lease is lost. ``pending_id`` is
        # the ``pending=`` label of the clean checkout (the record exists at confirm time).
        self.strict = strict
        self.pending_id = pending_id
        self._lost = False
        self._made: list[str] = []

    # -- the entry point ---------------------------------------------------------------------

    def run(
        self,
        *,
        round_id: str,
        repo: str,
        head_sha: str,
        round_throwaway: str | None,
        round_root: str,
        artifact: Artifact,
        replies: Sequence[tuple[str, str]],
    ) -> DiffOutcome:
        self._discard_leftovers(round_id)
        self._made = []
        self._lost = False
        try:
            kept: tuple[str, str] | None = None
            if not artifact.changed_files and not artifact.deleted_files:
                stored = self._assemble_empty(artifact, replies)
            else:
                clean = self._create_clean(round_id, repo, head_sha)
                stored = self._build(
                    round_id, round_throwaway, round_root, clean[1], artifact, replies
                )
                kept = clean if self.keep_clean else None
            if stored.empty and not artifact.replies:
                return DiffOutcome(failure="empty_result", message="no replies and no changes")
            if kept is not None:
                self._made.remove(kept[0])  # kept for the commit: not removed below
            return DiffOutcome(
                stored=stored,
                clean_id=None if kept is None else kept[0],
                clean_root=None if kept is None else kept[1],
            )
        except _Fail as exc:
            return DiffOutcome(
                failure=exc.failure, detail=exc.detail, message=sanitize(str(exc), max_chars=200)
            )
        except CliError as exc:
            if self.strict and exc.code in FATAL_CODES:
                self._lost = exc.code == "lease_lost"
                raise
            return DiffOutcome(
                failure="diff_failed",
                message=sanitize(f"{type(exc).__name__}: {exc}", max_chars=200),
            )
        except (GatewayError, HardenedGitError, DiffParseError, OSError) as exc:
            return DiffOutcome(
                failure="diff_failed",
                message=sanitize(f"{type(exc).__name__}: {exc}", max_chars=200),
            )
        finally:
            if not self._lost:  # without the lease nothing is written or removed from here
                for wt in self._made:
                    self._remove(round_id, wt)

    # -- steps -------------------------------------------------------------------------------

    def _assemble_empty(self, artifact: Artifact, replies: Sequence[tuple[str, str]]) -> StoredDiff:
        return assemble(
            text=b"", name_status=b"", numstat=b"", message=artifact.commit_message,
            replies=replies, off_limits=self.off_limits, diff_bytes=self.diff_bytes,
        )  # fmt: skip

    def _discard_leftovers(self, round_id: str) -> None:
        """A clean checkout an earlier attempt of this round left (a crash): remove it first."""
        for wt in pending_clean_ids(self.lease, round_id):
            self._remove(round_id, wt)

    def _remove(self, round_id: str, wt: str) -> None:
        """Remove a clean checkout; one that cannot be removed stays recorded for the cleanup."""
        try:
            result = self.wtctl.remove(wt, actor=ACTOR, timeout=REMOVE_TIMEOUT)
        except GatewayError:
            self.warn("clean_remove_failed")
            return
        if result.returncode in (0, 10) and not result.timed_out and not result.overflow:
            try:
                mark_clean_removed(self.lease, round_id, wt, self.now())
            except (CliError, ValueError, sqlite3.Error):
                self.warn("clean_remove_failed")  # the row stays pending: the cleanup retries
        else:
            self.warn("clean_remove_failed")

    def _create_clean(self, round_id: str, repo: str, head_sha: str) -> tuple[str, str]:
        want = labels.throwaway_labels(
            role="clean", round_id=round_id, pending_id=self.pending_id
        ).labels
        try:
            result = self.wtctl.create_throwaway(
                repo=repo, ref=head_sha, labels=want, source="remote", actor=ACTOR
            )
        except GatewayError:
            raise _Fail("the clean checkout could not be created") from None
        if not result.ok:
            raise _Fail(f"wtctl create of the clean checkout failed (exit {result.returncode})")
        doc = _doc(result.json)
        record = _doc(doc.get("record"))
        wt, path = record.get("id"), record.get("path")
        if not (isinstance(wt, str) and _WT_RE.fullmatch(wt)):
            raise _Fail("the clean checkout record is unreadable")
        # from here the checkout exists and is ours to remove, whatever else is wrong with the
        # record: removal is attempted at the end of the run, and the row is written at once
        self._made.append(wt)
        try:
            if self._record_with is not None:
                self._record_with(wt)
            else:
                record_clean(self.lease, round_id, wt, self.now())
        except (CliError, ValueError, sqlite3.Error) as exc:
            if self.strict and isinstance(exc, CliError) and exc.code in FATAL_CODES:
                self._lost = exc.code == "lease_lost"
                raise
            if isinstance(exc, ForeignCleanError):
                self._made.remove(wt)  # recorded for something else: never removed from here
            raise _Fail(
                f"the clean checkout could not be recorded ({type(exc).__name__})"
            ) from None
        if not isinstance(path, str):
            raise _Fail("the clean checkout record is unreadable")
        if (
            record.get("object_type") != "throwaway"
            or doc.get("reused") is not False
            or record.get("source") != "remote"
            or record.get("ref") != head_sha
            or not all(labels.has_label(record.get("labels"), k, v) for k, v in want)
        ):
            raise _Fail("the clean checkout is not a fresh remote throwaway of this round")
        base = record.get("base_dir")
        if isinstance(base, str) and not Path(os.path.realpath(path)).is_relative_to(
            os.path.realpath(base)
        ):
            raise _Fail("the clean checkout lies outside its base directory")
        try:
            root = check_throwaway_root(
                path, config_dir=self.config_dir, state_dir=os.fspath(self.state.path)
            )
        except CliError as exc:
            raise _Fail(f"the clean checkout path is unusable: {exc}") from None
        return wt, root

    def _store_list(self, round_id: str, data: bytes) -> str:
        name = self.state.put_file(round_id, data)
        return os.fspath(self.state.path / FILES_DIR / round_id / name)

    def _build(
        self,
        round_id: str,
        round_throwaway: str | None,
        round_root: str,
        clean_root: str,
        artifact: Artifact,
        replies: Sequence[tuple[str, str]],
    ) -> StoredDiff:
        if round_throwaway is None:
            raise _Fail("the round has no recorded throwaway")
        changed, deleted = artifact.changed_files, artifact.deleted_files
        state = check_path_state(Path(round_root), changed=changed, deleted=deleted)
        if not state.ok:
            raise _Fail(state.message, failure="artifact_invalid", detail=state.detail)
        files_from = self._store_list(round_id, _nul_list(changed)) if changed else None
        delete_from = self._store_list(round_id, _nul_list(deleted)) if deleted else None
        try:
            done = self.wtctl.extract(
                round_throwaway, dest=clean_root, files_from=files_from, delete_from=delete_from,
                actor=ACTOR,
            )  # fmt: skip
        except GatewayError:
            raise _Fail("wtctl extract could not run") from None
        if not done.ok:
            raise _Fail(f"wtctl extract refused or failed (exit {done.returncode})")
        removed = self._check_extract(done, round_throwaway, clean_root, changed, deleted)
        pathspec = [*changed, *removed]
        git = HardenedGit(self.git_gateway, checkout=clean_root, home=os.fspath(self.state.path))
        if pathspec:
            listing = self._store_list(round_id, _nul_list(pathspec))
            self._git(git, "add", [f"--pathspec-from-file={listing}", "--pathspec-file-nul"])
        quiet = git.run("diff", ["--cached", "--quiet"])
        if quiet.timed_out or quiet.overflow or quiet.returncode not in (0, 1):
            raise _Fail(f"git diff --quiet failed (exit {quiet.returncode})")
        if quiet.returncode == 0:
            return self._assemble_empty(artifact, replies)
        text = self._git(git, "diff", ["--cached"], MAX_DIFF_BYTES)
        status = self._git(git, "diff", ["--cached", "--name-status", "-z"], MAX_LISTING_BYTES)
        numstat = self._git(git, "diff", ["--cached", "--numstat", "-z"], MAX_LISTING_BYTES)
        return assemble(
            text=text, name_status=status, numstat=numstat, message=artifact.commit_message,
            replies=replies, off_limits=self.off_limits, diff_bytes=self.diff_bytes,
        )  # fmt: skip

    @staticmethod
    def _git(git: HardenedGit, sub: str, args: list[str], cap: int | None = None) -> bytes:
        result: Result = git.run(sub, args, max_output=cap)
        if not result.ok:
            why = "output over the limit" if result.overflow else f"exit {result.returncode}"
            raise _Fail(f"git {sub} failed ({why})")
        return result.stdout.encode("utf-8", "surrogateescape")

    @staticmethod
    def _check_extract(
        done: Result,
        source_id: str,
        clean_root: str,
        changed: Sequence[str],
        deleted: Sequence[str],
    ) -> list[str]:
        """wtctl's own report against review-respond's lists: it wrote exactly the changed paths
        into the clean checkout it was told to and deleted only listed paths, for the record it
        was asked about (``record_id`` is the source throwaway), and did not run dry. Returns the
        deleted paths that existed (the others are ``absent`` and are not staged)."""
        doc = _doc(done.json)
        written, gone = doc.get("written"), doc.get("deleted")
        if (
            doc.get("dest") != clean_root
            or doc.get("record_id") != source_id
            or doc.get("dry_run") is not False
            or not isinstance(written, list)
            or not isinstance(gone, list)
        ):
            raise _Fail("wtctl extract reported another destination or an unreadable result")
        wrote = [_doc(w).get("path") for w in written]  # pyright: ignore[reportUnknownVariableType]
        names = [w for w in wrote if isinstance(w, str)]
        if (
            len(names) != len(wrote)
            or sorted(names) != sorted(changed)
            or len(set(names)) != len(names)
        ):
            raise _Fail("wtctl extract wrote paths other than the artifact's changed files")
        existed: list[str] = []
        seen: set[str] = set()
        for item in gone:  # pyright: ignore[reportUnknownVariableType]
            entry = _doc(item)
            path, result = entry.get("path"), entry.get("result")
            if (
                not isinstance(path, str)
                or path not in deleted
                or path in seen
                or result not in ("deleted", "absent")
            ):
                raise _Fail("wtctl extract deleted paths other than the artifact's deleted files")
            seen.add(path)
            if result == "deleted":
                existed.append(path)
        if seen != set(deleted):
            raise _Fail("wtctl extract did not report every deleted file")
        return existed
