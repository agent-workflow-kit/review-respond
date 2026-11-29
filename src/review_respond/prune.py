"""`prune [--older-than D] [--dry-run]` (docs/interface.md: prune).

Takes the ``pass`` lease (a second caller exits 0 with ``already_running``) and removes what is
finished and old, in this order, never touching live work:

1. Throwaways labeled ``app=review-respond`` that are older than a day and whose ``round=`` (and
   ``pending=``) labels name only terminal records of this database (``wtctl list``, then
   ``wtctl remove``). A throwaway that names an id this database does not know is skipped with the
   warning ``unknown_throwaway`` (a label is not authenticated: it is never enough to remove
   something nobody recorded). The throwaway of a terminal round that the round never recorded
   (a job killed between ``wtctl create`` and recording it) goes the same way.
2. Terminal records (``done``, ``rejected``, ``expired``, ``closed``) that ended before the cutoff,
   their replies (cascade) and their stored files. A record stays while the wtctl list was not read
   completely or a listed throwaway (not removed by this run) names it or its round.
3. Terminal rounds that ended before the cutoff, of closed or merged PRs only (a round of an open PR
   is the PR's round count and number sequence: it stays), once their record, fork and throwaways
   are gone; their stored files and cleanup rows go with them.
4. Comment rows of closed or merged PRs with nothing live or recent, and their stored files.
5. Rows of forks in ``torn_down``, ``prs`` rows of closed PRs nothing refers to, expired
   ``access_cache`` rows and lease rows whose holder is verified gone.
6. Orphan stored directories (``files/rp-*`` with no record, ``files/rd-*`` of a missing or old
   terminal round, a PR digest no PR has) older than ``GRACE_SECONDS``, and the stored files of an
   existing record that its row no longer names (an ``edit`` replaced them).

It never touches ``log.jsonl`` or ``audit.jsonl``. ``--dry-run`` takes no lease, calls no
``wtctl remove`` and changes nothing; it reports what a run would delete (a record or round that
would go counts as gone for what depends on it).

Every file removal goes through ``StateDir`` (relative to the held directory descriptor; it
refuses anything but plain files of this user); every row removal is one lease-checked
transaction whose ``DELETE`` repeats the selection conditions.

Delivered outbox rows older than the cutoff go with ``prs`` rows and the other bookkeeping (step 5),
except the newest row of each object and reason while the object exists (a stored record, PR or
round): that row is the marker of a ``once`` cause (a ``confirm_incomplete`` of a stored record, an
``ineligible_comment`` of a stored PR; removing one would let the cause fire again) and it keeps the
episode numbers of the later events monotonic. An event not yet delivered is never removed.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Final

from . import labels
from .audit import LogWriter
from .config import Config
from .durations import parse_duration, parse_rfc3339
from .errors import CliError
from .gateway import Gateway, GatewayError, Wtctl
from .lineage import ACTOR
from .output import Context, Outcome, sanitize_line
from .rounds import TERMINAL_STATES
from .store import (
    FILES_DIR,
    Lease,
    StateDir,
    Store,
    holder_gone,
    pass_lease_key,
)
from .validate import child_env

GRACE_SECONDS: Final = 3600.0  # an orphan newer than this may belong to a write in flight
THROWAWAY_MIN_AGE: Final = 86400.0  # only throwaways older than a day
MAX_ITEMS: Final = 500  # rows per category and pass (the rest waits for the next one)
MAX_LISTED: Final = 500  # wtctl records looked at per pass
_PERMANENT_SKIPS: Final = frozenset({"unknown_throwaway", "live_round", "open_record"})
MAX_UNKNOWN_WARNED: Final = 20
MAX_DIRS: Final = 1000  # stored directories looked at per pass
BUDGET: Final = 120.0  # seconds of wtctl calls per pass
CALL_TIMEOUT: Final = 10.0
MIN_CALL: Final = 1.0
TOMBSTONES: Final = frozenset({"removed", "gone", "forgotten"})
TERMINAL_RECORD: Final = ("done", "rejected", "expired", "closed")
OPEN_RECORD: Final = ("pending", "pushing", "pushed")

_monotonic = time.monotonic  # the clock of BUDGET (tests replace it)

_WT_RE: Final = re.compile(r"wt-[a-z2-7]{8}")
_ROUND_RE: Final = re.compile(r"rd-[a-z2-7]{8}")
_RECORD_RE: Final = re.compile(r"rp-[a-z2-7]{8}")
_DIGEST_RE: Final = re.compile(r"[0-9a-f]{20}")
_TERMINAL_SQL: Final = ", ".join(f"'{s}'" for s in sorted(TERMINAL_STATES))
_TERMINAL_RECORD_SQL: Final = ", ".join(f"'{s}'" for s in TERMINAL_RECORD)
_OPEN_RECORD_SQL: Final = ", ".join(f"'{s}'" for s in OPEN_RECORD)


@dataclass
class _Report:
    results: list[dict[str, Any]] = field(default_factory=lambda: [])
    warnings: list[str] = field(default_factory=lambda: [])

    def add(self, object_type: str, ident: str, result: str, reason: str | None = None) -> None:
        self.results.append(
            {"object_type": object_type, "id": ident, "result": result, "reason": reason}
        )


def _label_value(items: object, key: str) -> str | None:
    if not isinstance(items, list):
        return None
    for item in items:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(item, str):
            k, sep, v = item.partition("=")
            if sep and k == key:
                return v
    return None


def format_duration(value: timedelta) -> str:
    """A duration in the config grammar, in the largest unit that holds it exactly."""
    ms = round(value.total_seconds() * 1000)
    for unit, size in (("d", 86_400_000), ("h", 3_600_000), ("m", 60_000), ("s", 1000)):
        if ms % size == 0:
            return f"{ms // size}{unit}" if ms else "0"
    return f"{ms}ms"


class _Prune:
    def __init__(
        self,
        store: Store,
        settings: Config,
        older: timedelta,
        *,
        lease: Lease | None,
        wtctl: Wtctl | None,
        log: LogWriter | None,
    ) -> None:
        self.store = store
        self.conn: sqlite3.Connection = store.conn
        self.settings = settings
        self.lease = lease  # None: a dry run
        self.wtctl = wtctl
        self.log = log
        self.state: StateDir | None = store.source
        self.now = float(store.clock.now().timestamp())
        self.cutoff = self.now - older.total_seconds()
        self.report = _Report()
        self.planned_records: set[str] = set()
        self.removed_wt: set[str] = set()
        self.live_wt: set[str] | None = None  # None: the list was not read (nothing is known)
        self.live_by_round: dict[str, set[str]] = {}
        self.live_by_pending: dict[str, set[str]] = {}
        self._started = 0.0

    @property
    def dry(self) -> bool:
        return self.lease is None

    # -- helpers -------------------------------------------------------------------------------

    def _warn(self, code: str, key: str | None = None) -> None:
        if code not in self.report.warnings:
            self.report.warnings.append(code)
        if self.log is not None:
            self.log.warning(code, key=key)

    def _renew(self) -> None:
        if self.lease is not None:
            self.lease.renew()

    def _drop_files(self, owner: str) -> bool:
        """Remove an owner's stored directory; a failure is a warning, never an abort."""
        if self.state is None:
            return True
        try:
            self.state.delete_owner_files(owner)
            return True
        except (OSError, CliError, ValueError) as exc:
            if isinstance(exc, CliError) and exc.code == "lease_lost":
                raise
            self._warn("stored_files_left", owner)
            return False

    def run(self) -> _Report:
        self._throwaways()
        self._records()
        self._rounds()
        self._comments()
        if self.lease is not None:
            self._forks()
            self._prs()
            self._access_cache()
            self._outbox()
            self._leases()
        self._orphan_files()
        return self.report

    # -- throwaways ----------------------------------------------------------------------------

    def _call_timeout(self) -> float | None:
        left = BUDGET - (_monotonic() - self._started)
        if left < MIN_CALL:
            return None
        return min(CALL_TIMEOUT, left)

    def _throwaways(self) -> None:
        if self.wtctl is None:
            self.live_wt = set()  # no wtctl handle (a test rig): no throwaway to wait for
            return
        if self.conn.execute("SELECT 1 FROM rounds LIMIT 1").fetchone() is None:
            self.live_wt = set()  # nothing recorded: no round can name or be named by a throwaway
            return
        try:
            result = self.wtctl.list(labels=[("app", labels.APP)], throwaways=True)
        except GatewayError:
            self._warn("throwaway_list_failed")
            return
        self._renew()
        doc = result.json
        records = doc.get("records") if isinstance(doc, dict) else None  # pyright: ignore[reportUnknownMemberType]
        if not result.ok or not isinstance(records, list):
            self._warn("throwaway_list_failed")
            return
        listed: list[Any] = list(records)  # pyright: ignore[reportUnknownArgumentType]
        live: set[str] = set()
        candidates: list[tuple[str, dict[str, Any]]] = []
        for rec in listed:
            if not isinstance(rec, dict):
                continue
            wt = rec.get("id")  # pyright: ignore[reportUnknownMemberType]
            if not isinstance(wt, str) or not _WT_RE.fullmatch(wt):
                continue
            state = rec.get("state")  # pyright: ignore[reportUnknownMemberType]
            if isinstance(state, str) and state in TOMBSTONES:
                continue
            live.add(wt)
            round_label = _label_value(rec.get("labels"), "round")  # pyright: ignore[reportUnknownMemberType]
            if round_label is not None:
                self.live_by_round.setdefault(round_label, set()).add(wt)
            pending_label = _label_value(rec.get("labels"), "pending")  # pyright: ignore[reportUnknownMemberType]
            if pending_label is not None:
                self.live_by_pending.setdefault(pending_label, set()).add(wt)
            candidates.append((wt, rec))  # pyright: ignore[reportUnknownArgumentType]
        if len(listed) <= MAX_LISTED:
            self.live_wt = live  # a complete list: what it does not hold is gone
        # wtctl lists the newest first: the oldest go first, so a backlog drains from its end
        candidates.sort(key=lambda item: self._created(item[1]))
        self._started = _monotonic()
        warned = 0
        stop = False
        judged = 0
        for wt, rec in candidates:
            if not labels.has_label(rec.get("labels"), "app", labels.APP):
                continue
            if rec.get("object_type") != "throwaway":
                continue
            verdict = self._judge(wt, rec)
            if verdict in _PERMANENT_SKIPS:
                # never removable: it does not use up the cap, or a backlog of them would starve
                # the removable ones behind it
                self.report.add("throwaway", wt, "skipped", verdict)
                if verdict == "unknown_throwaway" and warned < MAX_UNKNOWN_WARNED:
                    warned += 1
                    self._warn("unknown_throwaway", wt)
                continue
            if judged >= MAX_LISTED:
                break
            judged += 1
            if verdict is not None:
                self.report.add("throwaway", wt, "skipped", verdict)
                continue
            if self.dry:
                self.removed_wt.add(wt)
                self.report.add("throwaway", wt, "would_delete")
                continue
            timeout = None if stop else self._call_timeout()
            if timeout is None:
                self.report.add("throwaway", wt, "skipped", "deferred")
                continue
            stop = self._remove(wt, timeout)

    def _created(self, rec: dict[str, Any]) -> float:
        """The creation time of a wtctl record for ordering; unreadable ones sort last."""
        created = rec.get("created")
        if isinstance(created, str):
            try:
                return parse_rfc3339(created).timestamp()
            except CliError:
                pass
        return float("inf")

    def _judge(self, wt: str, rec: dict[str, Any]) -> str | None:
        """None when the throwaway may be removed, else the reason it is skipped."""
        conn = self.conn
        items = rec.get("labels")
        role = _label_value(items, "role")
        round_id = _label_value(items, "round")
        pending_id = _label_value(items, "pending")
        if role not in labels.ROLES:
            return "unknown_throwaway"
        if round_id is None or not _ROUND_RE.fullmatch(round_id):
            return "unknown_throwaway"
        row = conn.execute("SELECT state FROM rounds WHERE id = ?", (round_id,)).fetchone()
        if row is None:
            return "unknown_throwaway"
        if pending_id is not None:
            named = (
                conn.execute("SELECT round FROM records WHERE id = ?", (pending_id,)).fetchone()
                if _RECORD_RE.fullmatch(pending_id)
                else None
            )
            if named is None or named[0] != round_id:
                return "unknown_throwaway"
        # whatever the labels say, an id a live round or an open record recorded is protected
        if row[0] not in TERMINAL_STATES or self._protected(wt):
            return "live_round"
        if conn.execute(
            f"SELECT 1 FROM records WHERE round = ? AND state IN ({_OPEN_RECORD_SQL})",
            (round_id,),
        ).fetchone() is not None or (
            pending_id is not None
            and conn.execute(
                f"SELECT 1 FROM records WHERE id = ? AND state IN ({_OPEN_RECORD_SQL})",
                (pending_id,),
            ).fetchone()
            is not None
        ):
            return "open_record"
        created = rec.get("created")
        age: float | None = None
        if isinstance(created, str):
            try:
                age = self.now - parse_rfc3339(created).timestamp()
            except CliError:
                age = None
        if age is None:
            return "unreadable_age"
        if age < THROWAWAY_MIN_AGE:
            return "too_young"
        return None

    def _protected(self, wt: str) -> bool:
        """The id is recorded by a round that is not terminal, an open record, or a clean checkout
        row of such a round."""
        conn = self.conn
        found = conn.execute(
            f"SELECT 1 FROM rounds WHERE throwaway_id = ? AND state NOT IN ({_TERMINAL_SQL})"
            " UNION ALL SELECT 1 FROM records WHERE (throwaway_id = ? OR clean_throwaway_id = ?)"
            f" AND state IN ({_OPEN_RECORD_SQL})"
            " UNION ALL SELECT 1 FROM throwaway_cleanups c JOIN rounds r ON r.id = c.round"
            f" WHERE c.throwaway_id = ? AND r.state NOT IN ({_TERMINAL_SQL})",
            (wt, wt, wt, wt),
        ).fetchone()
        return found is not None

    def _remove(self, wt: str, timeout: float) -> bool:
        """Remove one throwaway; True when a call timed out (the pass ends there)."""
        assert self.wtctl is not None
        self._renew()
        lease = self.lease
        if lease is not None and lease.lost:
            raise CliError("lease_lost", f"the {lease.key} lease was lost; prune stops")
        try:
            result = self.wtctl.remove(wt, actor=ACTOR, timeout=timeout)
        except GatewayError:
            self._failed(wt, "gateway")
            return False
        self._renew()
        if result.timed_out:
            self._failed(wt, "timeout")
            return True
        if result.overflow:
            self._failed(wt, "overflow")
            return False
        if result.returncode in (0, 10):  # 10: wtctl no longer knows it
            self.removed_wt.add(wt)
            self.report.add("throwaway", wt, "deleted")
            return False
        doc = result.json
        err = doc.get("error") if isinstance(doc, dict) else None  # pyright: ignore[reportUnknownMemberType]
        reason = err.get("reason") if isinstance(err, dict) else None  # pyright: ignore[reportUnknownMemberType]
        if result.returncode == 20 and reason == "in_use":
            self.report.add("throwaway", wt, "skipped", "in_use")  # expected while it is used
            return False
        self._failed(wt, str(result.returncode))
        return False

    def _failed(self, wt: str, cause: str) -> None:
        self.report.add("throwaway", wt, "skipped", "remove_failed")
        self._warn("throwaway_remove_failed", f"{wt}:{cause}")

    # -- records and rounds --------------------------------------------------------------------

    def _records(self) -> None:
        found = self.conn.execute(
            f"SELECT id, round FROM records WHERE state IN ({_TERMINAL_RECORD_SQL})"
            " AND ended_at < ? ORDER BY ended_at, id LIMIT ?",
            (self.cutoff, MAX_ITEMS),
        ).fetchall()
        for record_id, round_id in found:
            if self._throwaway_holds(record_id, round_id):
                self.report.add("pending", record_id, "skipped", "throwaway_pending")
                continue
            if self.lease is None:
                self.planned_records.add(record_id)
                self.report.add("pending", record_id, "would_delete")
                continue
            self.lease.renew()
            with self.lease.transaction() as tx:
                gone = tx.execute(
                    f"DELETE FROM records WHERE id = ? AND state IN ({_TERMINAL_RECORD_SQL})"
                    " AND ended_at < ?",
                    (record_id, self.cutoff),
                ).rowcount
            if gone:
                self._drop_files(record_id)
                self.report.add("pending", record_id, "deleted")

    def _throwaway_holds(self, record_id: str, round_id: str) -> bool:
        """A throwaway that names the record (``pending=``) or its round may still exist, or the
        list was not read completely so none can be ruled out: the record stays, because the next
        run could not tell that throwaway from one nobody recorded."""
        if self.live_wt is None:
            return True
        named = self.live_by_pending.get(record_id, set()) | self.live_by_round.get(round_id, set())
        return bool(named - self.removed_wt)

    def _throwaways_settled(self, round_id: str, recorded: str | None) -> bool:
        """No throwaway of the round can still exist: each id it recorded has a final cleanup row
        or is gone (not in a complete wtctl list, or removed by this run), and no listed throwaway
        carries the round's label."""
        rows = self.conn.execute(
            "SELECT throwaway_id, state FROM throwaway_cleanups WHERE round = ?", (round_id,)
        ).fetchall()
        final = {wt for wt, state in rows if state in ("removed", "skipped")}
        ids = {wt for wt, _ in rows} | ({recorded} if recorded is not None else set())
        pending = ids - final
        live = self.live_wt
        if live is None:
            return False  # an unread or truncated list rules nothing out
        return not ((pending & live) - self.removed_wt) and not (
            self.live_by_round.get(round_id, set()) - self.removed_wt
        )

    def _rounds(self) -> None:
        found = self.conn.execute(
            "SELECT r.id, r.throwaway_id FROM rounds r JOIN prs p ON p.pr = r.pr"
            f" WHERE r.state IN ({_TERMINAL_SQL}) AND r.ended_at < ? AND p.host_state != 'open'"
            " ORDER BY r.ended_at, r.id LIMIT ?",
            (self.cutoff, MAX_ITEMS),
        ).fetchall()
        for round_id, recorded in found:
            kept = [
                r[0]
                for r in self.conn.execute("SELECT id FROM records WHERE round = ?", (round_id,))
                if r[0] not in self.planned_records
            ]
            if kept:
                continue  # its record is not old enough yet: the round goes with it later
            fork = self.conn.execute(
                "SELECT state FROM forks WHERE round = ?", (round_id,)
            ).fetchone()
            if fork is not None and fork[0] != "torn_down":
                self.report.add("round", round_id, "skipped", "fork_active")
                continue
            if not self._throwaways_settled(round_id, recorded):
                self.report.add("round", round_id, "skipped", "throwaway_pending")
                continue
            if self.lease is None:
                self.report.add("round", round_id, "would_delete")
                continue
            self.lease.renew()
            with self.lease.transaction() as tx:
                # the fork row must go first (it refers to the round), but only if the round goes
                tx.execute("SAVEPOINT round_delete")
                try:
                    tx.execute(
                        "DELETE FROM forks WHERE round = ? AND state = 'torn_down'", (round_id,)
                    )
                    gone = tx.execute(
                        f"DELETE FROM rounds WHERE id = ? AND state IN ({_TERMINAL_SQL})"
                        " AND ended_at < ?"
                        " AND pr IN (SELECT pr FROM prs WHERE host_state != 'open')"
                        " AND NOT EXISTS (SELECT 1 FROM records WHERE round = rounds.id)",
                        (round_id, self.cutoff),
                    ).rowcount
                except sqlite3.IntegrityError:
                    gone = 0  # something still refers to it: it stays
                if not gone:
                    tx.execute("ROLLBACK TO round_delete")  # the fork row stays with its round
                tx.execute("RELEASE round_delete")
            if gone:
                self._drop_files(round_id)
                self.report.add("round", round_id, "deleted")
            else:
                self.report.add("round", round_id, "skipped", "in_use")

    # -- comments, forks, PRs, small tables ----------------------------------------------------

    _QUIET_PR = (
        "p.host_state != 'open' AND max(p.first_seen_at, p.listed_at,"
        " coalesce(p.last_comments_read_at, 0), coalesce(p.last_comments_attempt_at, 0),"
        " coalesce(p.last_show_attempt_at, 0)) < :cutoff"
        f" AND NOT EXISTS (SELECT 1 FROM rounds r WHERE r.pr = p.pr AND"
        f" (r.state NOT IN ({_TERMINAL_SQL}) OR coalesce(r.ended_at, r.created_at) >= :cutoff))"
        f" AND NOT EXISTS (SELECT 1 FROM records k WHERE k.pr = p.pr AND"
        f" (k.state IN ({_OPEN_RECORD_SQL}) OR coalesce(k.ended_at, k.created_at) >= :cutoff))"
    )

    def _comments(self) -> None:
        found = self.conn.execute(
            f"SELECT p.pr, p.digest FROM prs p WHERE {self._QUIET_PR}"
            " AND EXISTS (SELECT 1 FROM comments c WHERE c.pr = p.pr)"
            " ORDER BY p.pr LIMIT :limit",
            {"cutoff": self.cutoff, "limit": MAX_ITEMS},
        ).fetchall()
        for pr, digest in found:
            if self.lease is None:
                self.report.add("comments", pr, "would_delete")
                continue
            self.lease.renew()
            with self.lease.transaction() as tx:
                still = tx.execute(
                    f"SELECT 1 FROM prs p WHERE p.pr = :pr AND {self._QUIET_PR}",
                    {"pr": pr, "cutoff": self.cutoff},
                ).fetchone()
                if still is None:
                    continue
                tx.execute("DELETE FROM comments WHERE pr = ?", (pr,))
                notes = {
                    n
                    for (n,) in tx.execute(
                        "SELECT note_sha256 FROM rounds WHERE pr = ? AND note_sha256 IS NOT NULL",
                        (pr,),
                    )
                }
            self._drop_pr_files(digest, notes)
            self.report.add("comments", pr, "deleted")

    def _drop_pr_files(self, digest: str, keep: set[str]) -> None:
        if not keep:
            self._drop_files(digest)
            return
        if self.state is None:
            return
        try:
            self.state.prune_owner_files(digest, keep, min_age=GRACE_SECONDS)
        except (OSError, CliError, ValueError):
            self._warn("stored_files_left", digest)

    def _forks(self) -> None:
        assert self.lease is not None
        self.lease.renew()
        with self.lease.transaction() as tx:
            tx.execute(
                "DELETE FROM forks WHERE state = 'torn_down' AND updated_at < ?", (self.cutoff,)
            )

    def _prs(self) -> None:
        assert self.lease is not None
        found = self.conn.execute(
            f"SELECT p.pr, p.digest FROM prs p WHERE {self._QUIET_PR}"
            " AND NOT EXISTS (SELECT 1 FROM comments c WHERE c.pr = p.pr)"
            " AND NOT EXISTS (SELECT 1 FROM rounds r WHERE r.pr = p.pr)"
            " AND NOT EXISTS (SELECT 1 FROM records k WHERE k.pr = p.pr)"
            " AND NOT EXISTS (SELECT 1 FROM forks f WHERE f.pr = p.pr)"
            " ORDER BY p.pr LIMIT :limit",
            {"cutoff": self.cutoff, "limit": MAX_ITEMS},
        ).fetchall()
        for pr, digest in found:
            self.lease.renew()
            with self.lease.transaction() as tx:
                gone = tx.execute(
                    f"DELETE FROM prs WHERE pr = :pr AND pr IN (SELECT p.pr FROM prs p"
                    f" WHERE {self._QUIET_PR}) AND NOT EXISTS (SELECT 1 FROM comments"
                    " WHERE pr = :pr) AND NOT EXISTS (SELECT 1 FROM rounds WHERE pr = :pr)"
                    " AND NOT EXISTS (SELECT 1 FROM records WHERE pr = :pr)"
                    " AND NOT EXISTS (SELECT 1 FROM forks WHERE pr = :pr)",
                    {"pr": pr, "cutoff": self.cutoff},
                ).rowcount
            if gone:
                self._drop_files(digest)

    def _access_cache(self) -> None:
        assert self.lease is not None
        ttl = parse_duration(self.settings.access_cache_ttl, flag="access_cache_ttl")
        self.lease.renew()
        with self.lease.transaction() as tx:
            # rows that eligibility.cache_get no longer uses: past the ttl, or from the future
            tx.execute(
                "DELETE FROM access_cache WHERE fetched_at > ? OR ? - fetched_at >= ?",
                (self.now, self.now, ttl.total_seconds()),
            )

    def _outbox(self) -> None:
        assert self.lease is not None
        self.lease.renew()
        with self.lease.transaction() as tx:
            tx.execute(
                "DELETE FROM outbox WHERE delivered_at IS NOT NULL AND delivered_at < ?"
                # the newest row of an object and reason stays while the object does: it keeps the
                # episode numbers of the next events monotonic (outbox.queue_attention) and is the
                # marker of a ``once`` cause (confirm_incomplete, ineligible_comment)
                " AND NOT (reason IS NOT NULL"
                "          AND NOT EXISTS (SELECT 1 FROM outbox n"
                "                          WHERE n.object_id = outbox.object_id"
                "                          AND n.reason = outbox.reason AND n.seq > outbox.seq)"
                "          AND (EXISTS (SELECT 1 FROM records k WHERE k.id = outbox.object_id)"
                "               OR EXISTS (SELECT 1 FROM prs p WHERE p.pr = outbox.object_id)"
                "               OR EXISTS (SELECT 1 FROM rounds r WHERE r.id = outbox.object_id)))",
                (self.cutoff,),
            )

    def _leases(self) -> None:
        """Rows of holders verified gone, never by expiry alone (a stalled live holder keeps its
        row). Checked under the write lock, as ``holder_gone`` requires."""
        assert self.lease is not None
        with self.lease.transaction() as tx:
            rows = tx.execute(
                "SELECT key, token, pid, pid_start, boot_id FROM leases WHERE key != ?",
                (self.lease.key,),
            ).fetchall()
            for key, token, pid, pid_start, boot in rows:
                if holder_gone(pid, pid_start, boot):
                    tx.execute("DELETE FROM leases WHERE key = ? AND token = ?", (key, token))

    # -- stored files nobody names -------------------------------------------------------------

    def _orphan_files(self) -> None:
        if self.state is None or self.lease is None:
            return
        try:
            names = self.state.list_private_files(FILES_DIR, limit=MAX_DIRS + 1)
        except (OSError, CliError, ValueError):
            self._warn("stored_files_left", FILES_DIR)
            return
        if len(names) > MAX_DIRS:
            names = names[:MAX_DIRS]  # sorted: the same directories first on every pass
            self._warn("stored_files_truncated", FILES_DIR)
        for name in names:
            self.lease.renew()
            try:
                self._one_dir(self.state, name)
            except (OSError, CliError, ValueError) as exc:
                if isinstance(exc, CliError) and exc.code == "lease_lost":
                    raise
                self._warn("stored_files_left", name)

    def _old_enough(self, state: StateDir, name: str) -> bool:
        newest = state.owner_newest_mtime(name)
        return newest is not None and self.now - newest >= GRACE_SECONDS

    def _one_dir(self, state: StateDir, name: str) -> None:
        conn = self.conn
        if _RECORD_RE.fullmatch(name):
            row = conn.execute(
                "SELECT message_sha256, diff_file_sha256, diff_sha256 FROM records WHERE id = ?",
                (name,),
            ).fetchone()
            if row is None:
                if self._old_enough(state, name):
                    state.delete_owner_files(name)
                return
            keep = {h for h in row if h is not None}
            keep |= {
                h
                for (h,) in conn.execute(
                    "SELECT body_sha256 FROM record_replies WHERE record = ?", (name,)
                )
            }
            state.prune_owner_files(name, keep, min_age=GRACE_SECONDS, now=self.now)
        elif _ROUND_RE.fullmatch(name):
            row = conn.execute(
                "SELECT state, ended_at FROM rounds WHERE id = ?", (name,)
            ).fetchone()
            if row is None:
                if self._old_enough(state, name):
                    state.delete_owner_files(name)
            elif row[0] in TERMINAL_STATES and row[1] is not None and row[1] < self.cutoff:
                state.delete_owner_files(name)
        elif _DIGEST_RE.fullmatch(name):
            if conn.execute(
                "SELECT 1 FROM prs WHERE digest = ?", (name,)
            ).fetchone() is None and self._old_enough(state, name):
                state.delete_owner_files(name)


def handle(ctx: Context, args: argparse.Namespace) -> Outcome:
    settings = ctx.settings
    if settings is None:
        raise CliError("internal", "prune ran without a config")
    older: timedelta = (
        args.older_than
        if args.older_than is not None
        else parse_duration(settings.retention.records, flag="retention.records")
    )
    store = ctx.store
    document: dict[str, Any] = {
        "already_running": False,
        "dry_run": ctx.dry_run,
        "older_than": format_duration(older),
        "results": [],
        "warnings": [],
    }
    if store is None:
        if not ctx.dry_run:
            raise CliError("internal", "prune ran without a state database")
        return _outcome(document, _Report())  # a dry run with no state: nothing to prune
    tokens = {c.token_env for c in settings.hosts.values() if c.token_env}
    wtctl = Wtctl(Gateway(child_env(dict(os.environ), tokens)))
    if ctx.dry_run:
        return _outcome(
            document, _Prune(store, settings, older, lease=None, wtctl=wtctl, log=None).run()
        )
    on_event = ctx.log.lease_callback() if ctx.log is not None else None
    lease = store.try_acquire(pass_lease_key(), on_event=on_event)
    if lease is None:
        document["already_running"] = True
        return _outcome(document, _Report())
    try:
        report = _Prune(store, settings, older, lease=lease, wtctl=wtctl, log=ctx.log).run()
        lease.renew()  # the result is only reported while the pass lease is still ours
    finally:
        lease.release()
    return _outcome(document, report)


def _outcome(document: dict[str, Any], report: _Report) -> Outcome:
    document["results"] = report.results
    document["warnings"] = report.warnings
    if document["already_running"]:
        return Outcome(document, "prune: another pass is running\n")
    lines = [
        f"{r['result']} {r['object_type']} {r['id']}" + (f" ({r['reason']})" if r["reason"] else "")
        for r in report.results
    ]
    lines += [f"warning: {w}" for w in report.warnings]
    if not lines:
        lines = ["prune: nothing to do"]
    return Outcome(document, "".join(sanitize_line(line) + "\n" for line in lines))
