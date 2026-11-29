"""The stored diff and its flags (docs/interface.md: Stored diff, Off-limits paths). Stage 3.

This module has two halves.

The pure half (this file's top): the off-limits matcher (review-watch's path-matching rules), the
parsers of ``diff --cached --name-status -z`` and ``--numstat -z`` and ``review_flags``. They read
bytes and return values; nothing here runs a program.

The stage (``DiffStage``, below): from a validated artifact and the round's throwaway, create the
clean checkout, extract exactly the listed files, run hardened ``add`` and ``diff --cached``
(``hgit.HardenedGit``) and return a ``DiffOutcome``. It stops before the pending record:
TODO(#29) stores ``StoredDiff.text`` (a file named by ``sha256`` under the record's directory) and
the record; nothing is written to the state except the temporary lists and the clean checkout's
row in ``throwaway_cleanups`` (role ``clean``).

Everything in the diff, the listings and the lists is agent-written, so untrusted: it is stored as
bytes, parsed strictly, and only sanitized text reaches a log line or an error message.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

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
    return any(unicodedata.category(ch) == "Cc" for ch in path)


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
    """What the pending record keeps (TODO(#29)). ``text`` is the ``diff --cached`` patch, empty
    with ``sha256`` None when the artifact's files changed nothing (``empty``); ``touched`` is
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
