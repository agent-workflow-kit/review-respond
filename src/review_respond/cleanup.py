"""Cleanup of throwaways and forks (docs/interface.md: Cleanup, Fork lineage). Stage 2.

One idempotent rule that never touches live work. It runs after a terminal transition in the
command that made it (``_job``) and in every ``check``, until it has succeeded.

``Cleanup.run_pr`` runs under the PR's own ``pr:`` lease and does two things:

- Marks forks for teardown: the fork of every terminal round (``lineage.mark_teardown_pending``
  refuses the PR's base), and the base fork of a closed or merged PR that has no queued, running or
  ``pending`` round (``lineage.mark_base_teardown_pending``; the original agent has no row and is
  never marked). ``lineage.teardown_pass`` (the pass lease) does the teardown.
- Removes the round throwaways of terminal rounds. A throwaway is selected only by the id the
  round recorded (``rounds.throwaway_id``), never by a label, and removed only when ``wtctl show``
  confirms the record is ours: ``object_type`` throwaway, ``id`` as asked, labels ``app``, ``role``
  and ``round`` of that round. Any other record is ``skipped`` for good with the warning
  ``unknown_throwaway``. A round stays ``pending`` while its record is ``pending``, ``pushing`` or
  ``pushed``, so a terminal round implies a terminal record (one transaction,
  ``recordend.end_record``); the selection also checks the ``records`` table, so an open record
  never loses its round throwaway whatever the round's state says. ``wtctl`` refuses a
  throwaway something still uses (exit 20 ``in_use``): that is
  retried every pass and never an error; ``throwaway_stuck`` is logged once after ``STUCK_AFTER``
  passes without success, and the retries go on. Exit 0 and exit 10 (``not_found``) both mean it
  is gone.

``Cleanup.run_global`` runs under the pass lease: it lists the throwaways labeled
``app=review-respond`` and warns ``unknown_throwaway`` for those whose ``round=`` this database
does not know (it never removes them, and ``prune`` skips them too), and it sweeps the temp files
(prompt, profile, detached job output) of rounds that are terminal or unknown, which a killed job
leaves behind. The list is only asked once the database has recorded a throwaway.

Seams owned by later issues:

- The clean checkout (``role=clean``) of record time is recorded by ``diffstore`` in
  ``throwaway_cleanups`` (role ``clean``, ``pending``) before anything is done with it, removed by
  the stage right after the diff is stored or failed, and by this cleanup once its round is not
  ``queued`` or ``running`` when the stage's own removal failed or the job died.
- Clean checkouts (``role=clean``) are removed once their round is not ``queued`` or ``running``
  and no record of the round is ``pushing`` (a clean checkout is removed in ``pending`` or
  ``pushed``, never while the push is in doubt). The clean checkout of confirm time is named by
  ``clean_throwaway_id`` on the record and recorded here like the one of record time (a
  ``role=clean`` row for the record's round, written by ``confirmdiff`` the moment ``create``
  answers); ``remove_clean`` removes one of them at once, under the PR's lease.
- ``recordend.end_record`` calls ``Cleanup.run_pr`` after the transaction that ends a record.
- ``prune`` (``prune.py``) removes old throwaways whose labels name terminal records, including
  the throwaway of a terminal round that never recorded it, and deletes the
  ``throwaway_cleanups`` rows with their rounds (the foreign key cascades).
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Final

from . import labels, lineage
from .audit import LogWriter
from .errors import CliError
from .gateway import GatewayError, Result, Wtctl
from .placement import JOBS_DIR
from .prompt import PROMPT_DIR
from .rounds import TERMINAL_STATES
from .settings import PROFILE_DIR
from .store import Lease, pass_lease_key, pr_digest, pr_lease_key

ACTOR: Final = lineage.ACTOR
STUCK_AFTER: Final = 3
# Seconds one ``run_pr`` may spend on throwaways while it holds the lease. Every wtctl call is
# cut off at the budget that is left, so the pass ends within PR_BUDGET (plus the bookkeeping of
# the call that ended it) and, with ``_mark_forks``, well inside the 30 s that ``respond`` and
# ``stop`` wait for the lease.
PR_BUDGET: Final = 12.0
CALL_TIMEOUT: Final = 10.0  # seconds one cleanup ``wtctl show`` or ``remove`` may take at most
MIN_CALL: Final = 1.0  # a call is not started with less budget than this left
MAX_PER_PR: Final = 20  # throwaways looked at per PR and pass
MAX_SWEPT: Final = 200  # temp files looked at per directory and pass
MAX_LISTED: Final = 500  # wtctl records looked at per pass
MAX_UNKNOWN_WARNED: Final = 20
TOMBSTONES: Final = frozenset({"removed", "gone", "forgotten"})

_monotonic = time.monotonic  # the clock of PR_BUDGET (tests replace it)

_WT_RE: Final = re.compile(r"wt-[a-z2-7]{8}")
_ROUND_RE: Final = re.compile(r"rd-[a-z2-7]{8}")
_TERMINAL_SQL: Final = ", ".join(f"'{s}'" for s in sorted(TERMINAL_STATES))
_OPEN_RECORD: Final = "k.state IN ('pending', 'pushing', 'pushed')"
_FILES: Final = ((PROMPT_DIR, ".md"), (PROFILE_DIR, ".json"), (JOBS_DIR, ".log"))


@dataclass
class Report:
    """What one run did (lists of ids); the command does not print it."""

    removed: list[str] = field(default_factory=lambda: [])
    in_use: list[str] = field(default_factory=lambda: [])
    failed: list[str] = field(default_factory=lambda: [])
    skipped: list[str] = field(default_factory=lambda: [])
    marked: list[str] = field(default_factory=lambda: [])  # fork agent ids
    unknown: list[str] = field(default_factory=lambda: [])
    swept: list[str] = field(default_factory=lambda: [])  # temp files removed


def _require(lease: Lease, key: str, what: str) -> None:
    if lease.key != key:
        raise ValueError(f"the cleanup of {what} runs under {key[:3]}: its own lease")


def _error_reason(result: Result) -> str | None:
    doc = result.json
    err = doc.get("error") if isinstance(doc, dict) else None
    reason = err.get("reason") if isinstance(err, dict) else None  # pyright: ignore[reportUnknownMemberType]
    return reason if isinstance(reason, str) else None


def _record_of(result: Result) -> dict[str, Any] | None:
    """The wtctl record of a ``show`` answer (bare, or under ``record``); None when it is not a
    record (an unreadable answer, an error envelope, ``{}``): it needs a string ``id``,
    ``object_type`` and ``state``."""
    doc = result.json
    if not result.ok or not isinstance(doc, dict):
        return None
    inner = doc.get("record", doc)  # pyright: ignore[reportUnknownMemberType]
    if not isinstance(inner, dict):
        return None
    if not all(isinstance(inner.get(k), str) for k in ("id", "object_type", "state")):  # pyright: ignore[reportUnknownMemberType]
        return None
    return inner  # pyright: ignore[reportUnknownVariableType]


class Cleanup:
    def __init__(self, store: Any, wtctl: Wtctl, log: LogWriter | None = None) -> None:
        self.store = store
        self.wtctl = wtctl
        self.log = log
        self._started = 0.0  # the clock reading at the start of the PR pass in progress

    # -- helpers -------------------------------------------------------------------------------

    def _warn(self, code: str, key: str | None = None, *, pr: str | None = None) -> None:
        if self.log is not None:
            self.log.warning(code, key=key, pr=pr)

    def _now(self) -> float:
        return float(self.store.clock.now().timestamp())

    def prs_with_work(self, only: str | None = None) -> list[str]:
        """The PRs a pass has to run ``run_pr`` for: a terminal round whose throwaway is not
        finished, a fork of a terminal round still in state ``round``, or a closed PR whose base
        is one of our forks. Rows only; nothing is asked of a sibling."""
        found = self.store.conn.execute(
            "SELECT DISTINCT pr FROM ("
            " SELECT r.pr AS pr FROM rounds r"
            f"  WHERE r.state IN ({_TERMINAL_SQL}) AND r.throwaway_id IS NOT NULL"
            "   AND NOT EXISTS (SELECT 1 FROM throwaway_cleanups c"
            "                   WHERE c.throwaway_id = r.throwaway_id"
            "                   AND (c.state != 'pending' OR c.round != r.id))"
            f"   AND NOT EXISTS (SELECT 1 FROM records k WHERE k.round = r.id AND {_OPEN_RECORD})"
            " UNION SELECT r.pr FROM rounds r JOIN throwaway_cleanups c ON c.round = r.id"
            "  WHERE c.role = 'clean' AND c.state = 'pending'"
            "  AND r.state NOT IN ('queued', 'running')"
            "  AND NOT EXISTS (SELECT 1 FROM records k"
            "                  WHERE k.round = r.id AND k.state = 'pushing')"
            " UNION SELECT f.pr FROM forks f JOIN rounds r ON r.id = f.round"
            f"  WHERE f.state = 'round' AND r.state IN ({_TERMINAL_SQL})"
            " UNION SELECT p.pr FROM prs p JOIN forks f ON f.agent_id = p.base_agent"
            "  AND f.pr = p.pr AND f.state = 'base' WHERE p.host_state != 'open'"
            ") ORDER BY pr"
        ).fetchall()
        return [r[0] for r in found if only is None or r[0] == only]

    # -- one PR --------------------------------------------------------------------------------

    def run_pr(self, lease: Lease, pr: str) -> Report:
        """Under ``pr``'s own lease: mark forks, then remove its terminal rounds' throwaways."""
        _require(lease, pr_lease_key(pr_digest(pr)), "a PR")
        report = Report()
        self._mark_forks(lease, pr, report)
        self._remove_throwaways(lease, pr, report)
        return report

    def _mark_forks(self, lease: Lease, pr: str, report: Report) -> None:
        conn: sqlite3.Connection = self.store.conn
        due = conn.execute(
            "SELECT f.agent_id FROM forks f JOIN rounds r ON r.id = f.round"
            f" WHERE f.pr = ? AND f.state = 'round' AND r.state IN ({_TERMINAL_SQL})"
            " ORDER BY f.created_at, f.agent_id",
            (pr,),
        ).fetchall()
        closed = conn.execute(
            "SELECT 1 FROM prs p WHERE p.pr = ? AND p.host_state != 'open'"
            " AND NOT EXISTS (SELECT 1 FROM rounds r WHERE r.pr = p.pr"
            "                 AND r.state IN ('queued', 'running', 'pending'))"
            " AND EXISTS (SELECT 1 FROM forks f WHERE f.agent_id = p.base_agent"
            "             AND f.pr = p.pr AND f.state = 'base')",
            (pr,),
        ).fetchone()
        if not due and closed is None:
            return
        lease.renew()
        now = self._now()
        with lease.transaction() as tx:
            for (agent_id,) in due:
                if lineage.mark_teardown_pending(tx, agent_id, now=now):
                    report.marked.append(agent_id)
            if closed is not None:
                base = lineage.mark_base_teardown_pending(tx, pr, now=now)
                if base is not None:
                    report.marked.append(base)

    def _remove_throwaways(self, lease: Lease, pr: str, report: Report) -> None:
        conn: sqlite3.Connection = self.store.conn
        self._started = _monotonic()
        # a terminal round implies a terminal record; the records table is checked as well
        # The least recently attempted first (a throwaway never looked at has no row), so rows
        # that stay pending cannot starve the ones behind them.
        found = conn.execute(
            "SELECT r.id, r.throwaway_id FROM rounds r"
            " LEFT JOIN throwaway_cleanups c ON c.throwaway_id = r.throwaway_id"
            " WHERE r.pr = ?"
            f" AND r.state IN ({_TERMINAL_SQL}) AND r.throwaway_id IS NOT NULL"
            " AND (c.throwaway_id IS NULL OR (c.state = 'pending' AND c.round = r.id))"
            f" AND NOT EXISTS (SELECT 1 FROM records k WHERE k.round = r.id AND {_OPEN_RECORD})"
            " ORDER BY coalesce(c.updated_at, 0), r.ended_at, r.id LIMIT ?",
            (pr, MAX_PER_PR),
        ).fetchall()
        items = [(round_id, wt, "round") for round_id, wt in found]
        # the clean checkouts of record time (``diffstore.DiffStage``, role ``clean``): recorded
        # before anything was done with them, removed once the round is not queued or running
        # (the stage removes its own right after the diff; this is the leak path)
        # never while a record of the round is ``pushing`` (removed in pending or pushed)
        cleans = conn.execute(
            "SELECT c.round, c.throwaway_id FROM throwaway_cleanups c JOIN rounds r"
            " ON r.id = c.round WHERE r.pr = ? AND c.role = 'clean' AND c.state = 'pending'"
            " AND r.state NOT IN ('queued', 'running')"
            " AND NOT EXISTS (SELECT 1 FROM records k"
            "                 WHERE k.round = r.id AND k.state = 'pushing')"
            " ORDER BY c.updated_at, c.throwaway_id LIMIT ?",
            (pr, MAX_PER_PR),
        ).fetchall()
        # at most MAX_PER_PR throwaways in all (the two queries each take that many)
        items = (items + [(round_id, wt, "clean") for round_id, wt in cleans])[:MAX_PER_PR]
        for round_id, wt, role in items:
            if self._call_timeout() is None:
                return  # the rest stays pending for the next pass (the lease is not held long)
            lease.renew()
            if self._one(lease, pr, round_id, wt, report, role):
                return  # a wtctl call timed out: one timeout per pass, not one per throwaway

    def _call_timeout(self) -> float | None:
        """The timeout of the next wtctl call: the call limit, cut to what the pass budget has
        left; None when less than ``MIN_CALL`` is left (no call is started)."""
        left = PR_BUDGET - (_monotonic() - self._started)
        if left < MIN_CALL:
            return None
        return min(CALL_TIMEOUT, left)

    def _row(self, wt: str) -> tuple[str, str, int, float | None] | None:
        row = self.store.conn.execute(
            "SELECT round, state, failed_passes, warned_at FROM throwaway_cleanups"
            " WHERE throwaway_id = ?",
            (wt,),
        ).fetchone()
        return None if row is None else (row[0], row[1], row[2], row[3])

    def _finish(
        self, lease: Lease, round_id: str, wt: str, state: str, role: str = "round"
    ) -> None:
        """Record the final state (``removed`` or ``skipped``)."""
        now = self._now()
        with lease.transaction() as conn:
            self._write(conn, round_id, wt, state, None, None, now, role)

    def _write(
        self,
        conn: sqlite3.Connection,
        round_id: str,
        wt: str,
        state: str,
        failed_passes: int | None,
        warned_at: float | None,
        now: float,
        role: str = "round",
    ) -> None:
        existing = conn.execute(
            "SELECT failed_passes, warned_at FROM throwaway_cleanups WHERE throwaway_id = ?",
            (wt,),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO throwaway_cleanups (throwaway_id, round, role, state, failed_passes,"
                " warned_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (wt, round_id, role, state, failed_passes or 0, warned_at, now),
            )
        else:
            conn.execute(
                "UPDATE throwaway_cleanups SET state = ?, failed_passes = ?, warned_at = ?,"
                " rev = rev + 1, updated_at = ? WHERE throwaway_id = ?",
                (
                    state,
                    existing[0] if failed_passes is None else failed_passes,
                    existing[1] if warned_at is None else warned_at,
                    now,
                    wt,
                ),
            )

    def _not_done(self, lease: Lease, round_id: str, wt: str, role: str = "round") -> None:
        """One more pass without success: count it, and say so once when it keeps going."""
        row = self._row(wt)
        passes = (row[2] if row is not None else 0) + 1
        stuck = passes >= STUCK_AFTER and (row is None or row[3] is None)
        now = self._now()
        with lease.transaction() as conn:
            self._write(conn, round_id, wt, "pending", passes, now if stuck else None, now, role)
        if stuck:
            self._warn("throwaway_stuck", wt)

    def _one(
        self, lease: Lease, pr: str, round_id: str, wt: str, report: Report, role: str = "round"
    ) -> bool:
        """Look at one throwaway; True when a wtctl call timed out (the pass ends there)."""
        row = self._row(wt)
        if row is not None and row[0] != round_id:
            # another round recorded the same id and owns its row (the table is keyed by the id):
            # never act on it from here; it is not selected again once that row is final
            self._warn("unknown_throwaway", wt, pr=pr)
            report.skipped.append(wt)
            return False
        if not _WT_RE.fullmatch(wt):
            self._warn("unknown_throwaway", wt, pr=pr)
            self._finish(lease, round_id, wt, "skipped", role)
            report.skipped.append(wt)
            return False
        timeout = self._call_timeout()
        if timeout is None:
            return True  # the budget is spent: pending, not a failure
        verdict = self._look(wt, round_id, timeout, role)
        if verdict in ("unreadable", "timeout"):
            report.failed.append(wt)
            self._warn("throwaway_unreadable", wt, pr=pr)
            self._not_done(lease, round_id, wt, role)
            return verdict == "timeout"
        if verdict == "foreign":
            self._warn("unknown_throwaway", wt, pr=pr)
            self._finish(lease, round_id, wt, "skipped", role)
            report.skipped.append(wt)
            return False
        if verdict == "gone":
            self._finish(lease, round_id, wt, "removed", role)
            report.removed.append(wt)
            return False
        # the lease may have gone while wtctl was asked: remove nothing on a lease that is not ours
        lease.renew()
        if lease.lost:
            raise CliError("lease_lost", f"the {lease.key} lease was lost; cleanup stops")
        timeout = self._call_timeout()
        if timeout is None:
            return True  # the budget went on the show: the removal waits for the next pass
        outcome = self._remove(wt, timeout)
        lease.renew()
        if outcome == "removed":
            self._finish(lease, round_id, wt, "removed", role)
            report.removed.append(wt)
            return False
        if outcome == "in_use":
            report.in_use.append(wt)
        else:
            report.failed.append(wt)
            self._warn("throwaway_remove_failed", f"{wt}:{outcome}", pr=pr)
        self._not_done(lease, round_id, wt, role)
        return outcome == "timeout"

    def _look(self, wt: str, round_id: str, timeout: float, role: str = "round") -> str:
        """``ours`` (remove it), ``gone``, ``foreign`` (a well-formed record that is not this
        round's throwaway), ``unreadable`` (nothing is decided) or ``timeout`` (unreadable, and
        wtctl did not answer in time)."""
        try:
            result = self.wtctl.show(wt, timeout=timeout)
        except GatewayError:
            return "unreadable"
        if result.timed_out:
            return "timeout"
        if result.overflow:
            return "unreadable"
        if result.returncode == 10:
            return "gone"
        record = _record_of(result)
        if record is None:
            return "unreadable"
        if record["id"] == wt and record["state"] in TOMBSTONES:
            return "gone"
        want = labels.throwaway_labels(role=role, round_id=round_id).labels
        if (
            record["id"] != wt
            or record["object_type"] != "throwaway"
            or not all(labels.has_label(record.get("labels"), k, v) for k, v in want)
        ):
            return "foreign"
        return "ours"

    def _remove(self, wt: str, timeout: float) -> str:
        """``removed``, ``in_use`` or the failure key for the warning."""
        try:
            result = self.wtctl.remove(wt, actor=ACTOR, timeout=timeout)
        except GatewayError:
            return "gateway"
        if result.timed_out:
            return "timeout"
        if result.overflow:
            return "overflow"
        if result.returncode in (0, 10):  # 10: wtctl no longer knows it
            return "removed"
        if result.returncode == 20:
            return "in_use" if _error_reason(result) == "in_use" else "refused"
        return str(result.returncode)

    def remove_clean(self, lease: Lease, pr: str, round_id: str, wt: str) -> bool:
        """Remove one recorded clean checkout now, under the PR's lease (``confirm``: a leaked
        one before a new one is made, and one a refusal leaves behind). The same look as the
        pass takes first (``wtctl show`` must return this round's clean checkout). True when it
        is gone; otherwise the row stays ``pending`` for the next pass."""
        _require(lease, pr_lease_key(pr_digest(pr)), "a PR")
        self._started = _monotonic()
        report = Report()
        self._one(lease, pr, round_id, wt, report, "clean")
        return wt in report.removed

    # -- the whole state -----------------------------------------------------------------------

    def run_global(self, lease: Lease) -> Report:
        """Under the pass lease: unknown throwaways (warned, never removed) and the temp files
        of rounds that are terminal or unknown."""
        _require(lease, pass_lease_key(), "the state")
        report = Report()
        self._unknown(lease, report)
        self._sweep(lease, report)
        return report

    def _unknown(self, lease: Lease, report: Report) -> None:
        conn: sqlite3.Connection = self.store.conn
        if (
            conn.execute("SELECT 1 FROM rounds WHERE throwaway_id IS NOT NULL LIMIT 1").fetchone()
            is None
        ):
            return  # this state recorded no throwaway: nothing to compare with
        try:
            result = self.wtctl.list(labels=[("app", labels.APP)], throwaways=True)
        except GatewayError:
            self._warn("throwaway_list_failed")
            return
        lease.renew()
        doc = result.json
        records = doc.get("records") if isinstance(doc, dict) else None  # pyright: ignore[reportUnknownMemberType]
        if not result.ok or not isinstance(records, list):
            self._warn("throwaway_list_failed")
            return
        warned = 0
        for rec in records[:MAX_LISTED]:  # pyright: ignore[reportUnknownVariableType]
            if not isinstance(rec, dict):
                continue
            wt = rec.get("id")  # pyright: ignore[reportUnknownMemberType]
            if (
                not isinstance(wt, str)
                or not _WT_RE.fullmatch(wt)
                or _tombstoned(rec.get("state"))  # pyright: ignore[reportUnknownMemberType]
                or not labels.has_label(rec.get("labels"), "app", labels.APP)  # pyright: ignore[reportUnknownMemberType]
            ):
                continue
            rid = _label_value(rec.get("labels"), "round")  # pyright: ignore[reportUnknownMemberType]
            known = (
                rid is not None
                and _ROUND_RE.fullmatch(rid) is not None
                and conn.execute("SELECT 1 FROM rounds WHERE id = ?", (rid,)).fetchone() is not None
            )
            # a throwaway labelled with a terminal round that never recorded it (a job killed
            # between ``wtctl create`` and recording it) counts as known here; ``prune`` removes it
            if known:
                continue
            report.unknown.append(wt)
            if warned < MAX_UNKNOWN_WARNED:
                warned += 1
                self._warn("unknown_throwaway", wt)

    def _sweep(self, lease: Lease, report: Report) -> None:
        state = self.store.source
        if state is None:
            return
        conn: sqlite3.Connection = self.store.conn
        for sub, suffix in _FILES:
            for name in state.list_private_files(sub, limit=MAX_SWEPT):
                stem = name[: -len(suffix)] if name.endswith(suffix) else ""
                if not _ROUND_RE.fullmatch(stem):
                    continue
                row = conn.execute("SELECT state FROM rounds WHERE id = ?", (stem,)).fetchone()
                if row is not None and row[0] not in TERMINAL_STATES:
                    continue  # a live round's file
                lease.renew()
                try:
                    if state.remove_private_file(sub, name):
                        report.swept.append(f"{sub}/{name}")
                except (OSError, CliError, ValueError):
                    self._warn("temp_file_left", f"{sub}/{name}")


def _tombstoned(state: object) -> bool:
    return isinstance(state, str) and state in TOMBSTONES


def _label_value(items: object, key: str) -> str | None:
    if not isinstance(items, list):
        return None
    for item in items:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(item, str):
            k, sep, v = item.partition("=")
            if sep and k == key:
                return v
    return None
