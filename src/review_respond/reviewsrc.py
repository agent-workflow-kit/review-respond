"""Review bodies as a comment source: the per-repo switch and the exclusion rules
(docs/interface.md: Review bodies (1.x); design D-31, D-33, D-34).

A review body is a `comments` row of kind `review`. Two rules keep such rows out of the due rule,
`respond`, job selection and the counts:

- the source is off for the repo in the current config (whatever the stored state), and
- the PR's `review_records_current` flag is clear (the last reviews read failed or was incomplete).

``visible`` is the one SQL fragment both rules share. ``begin_command`` is the start-of-command
step of every `check` pass and `respond`: it applies the off-switch (watermark cleared, unhandled
review records become `seen`) and sets a missing watermark for repos with the source on. Under
`--dry-run` nothing calls it: the exclusions above are the same in memory.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Final

from .config import Config
from .store import Lease, cas_update

_REVIEW_COLUMNS: Final = ("kind", "review_state", "review_id")


def source_on(config: Config, repo: str) -> bool:
    """True when review bodies are on for ``repo`` (its key, else the global one, else off)."""
    return config.repo_settings(repo).review_bodies_enabled


def migrated(conn: sqlite3.Connection) -> bool:
    """False for a database older than the review-body columns (schema 13): a read-only open never
    migrates, and such a database holds no review rows."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(comments)")}
    return all(c in have for c in _REVIEW_COLUMNS)


def visible(
    conn: sqlite3.Connection, *, on: bool, table: str = "comments", current: bool = True
) -> tuple[str, int]:
    """``(sql, parameter)``: a predicate over ``table`` rows that keeps every comment and keeps a
    review body only while the source is on (``on``, the caller's config answer for the PR's repo)
    and the PR's reviews were read completely last (``prs.review_records_current``). The predicate
    holds one ``?``; its parameter is the second member. ``current=False`` drops the flag
    condition: the source switch alone (the set a stored block's hash covers, D-34)."""
    if not migrated(conn):
        return "1 = ?", 1  # a pre-13 database holds no review row; the predicate keeps every row
    if not current:
        return f"({table}.kind = 'comment' OR ? = 1)", 1 if on else 0
    return (
        f"({table}.kind = 'comment' OR (? = 1 AND EXISTS (SELECT 1 FROM prs p"
        f" WHERE p.pr = {table}.pr AND p.review_records_current = 1)))",
        1 if on else 0,
    )


def reviews_current(conn: sqlite3.Connection, pr: str, *, on: bool) -> bool:
    """True when review bodies of ``pr`` may be selected: the source is on (``on``) and the PR's
    reviews were read completely last. The Python twin of ``visible`` for the job's selection."""
    if not on or not migrated(conn):
        return False
    row = conn.execute("SELECT review_records_current FROM prs WHERE pr = ?", (pr,)).fetchone()
    return row is not None and bool(row[0])


@dataclass(frozen=True)
class Switched:
    cleared: tuple[str, ...]  # repos whose watermark was cleared (the source is off)
    seen: int  # unhandled review records moved to `seen`
    set_for: tuple[str, ...]  # repos that got a watermark


def _repos(conn: sqlite3.Connection, config: Config) -> list[str]:
    found = {r[0] for r in conn.execute("SELECT DISTINCT repo FROM prs")}
    found |= {r[0] for r in conn.execute("SELECT repo FROM review_bodies_since")}
    found |= set(config.repos)
    return sorted(found)


def begin_command(lease: Lease, config: Config, started: float) -> Switched:
    """The start of every `check` pass and `respond`, independent of any PR read (D-33).

    For each repo: source off clears its watermark and moves its `unhandled` review records to
    `seen`; source on with no watermark sets it to ``started`` (the command's start). One
    transaction; a database without the review-body columns is left alone."""
    cleared: list[str] = []
    set_for: list[str] = []
    moved = 0
    with lease.transaction() as conn:
        if not migrated(conn):
            return Switched((), 0, ())
        for repo in _repos(conn, config):
            if source_on(config, repo):
                done = conn.execute(
                    "INSERT OR IGNORE INTO review_bodies_since (repo, since) VALUES (?, ?)",
                    (repo, started),
                ).rowcount
                if done:
                    set_for.append(repo)
                continue
            if conn.execute("DELETE FROM review_bodies_since WHERE repo = ?", (repo,)).rowcount:
                cleared.append(repo)
            rows = conn.execute(
                "SELECT c.pr, c.comment_id, c.rev FROM comments c JOIN prs p ON p.pr = c.pr"
                " WHERE p.repo = ? AND c.kind = 'review' AND c.state = 'unhandled'",
                (repo,),
            ).fetchall()
            for pr, comment_id, rev in rows:
                if not cas_update(
                    conn, "comments", "comment_id", comment_id, rev, {"state": "seen"},
                    where={"pr": pr},
                ):  # fmt: skip
                    raise RuntimeError("a review record changed under the write lock")
                moved += 1
    return Switched(tuple(cleared), moved, tuple(set_for))


def watermark(conn: sqlite3.Connection, repo: str) -> float | None:
    """The repo's ``review_bodies_since`` (epoch seconds), or None."""
    row = conn.execute("SELECT since FROM review_bodies_since WHERE repo = ?", (repo,)).fetchone()
    return None if row is None else float(row[0])
