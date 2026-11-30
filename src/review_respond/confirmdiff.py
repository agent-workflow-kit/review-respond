"""``confirm`` steps 4 and 5: the clean checkout and the recomputed diff (docs/interface.md:
Confirm order, Stored diff).

Runs under the PR's lease, on a ``pending`` record that has a diff. It reuses the record-time
``DiffStage`` (one recipe serves both) with two differences: the clean checkout is recorded on the
record (``clean_throwaway_id``) and in a ``role=clean`` cleanup row the moment ``create`` answers,
and the stage keeps it for the commit and the push. A checkout this step does not hand on is removed
at once, and the column is cleared when its row says it is gone; otherwise the cleanup retries.

Refusals (exit 20): ``live`` (the round's fork still runs), ``diff_changed`` (``recomputed``: the
sha256 differs; ``path_state``: a listed path no longer fits), ``sensitive_paths``. Exit 12:
``throwaway_missing`` (only here), ``lower_failed`` (a sibling or the diff cannot be built).
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from typing import Any, Final

from . import labels
from .artifact import Artifact, Reply
from .cleanup import Cleanup
from .config import Config
from .diffstore import DiffStage, ForeignCleanError, StoredDiff
from .errors import CliError
from .gateway import AgentSpawn, Gateway, GatewayError, Result
from .job import parse_show
from .pending import Record, RecordText, get_record
from .settings import check_throwaway_root
from .store import Lease, StateDir, cas_update

TOMBSTONES: Final = frozenset({"removed", "gone", "forgotten"})


@dataclass(frozen=True)
class Rebuilt:
    """A checked diff: the stored diff as recomputed and the kept clean checkout."""

    stored: StoredDiff
    clean_id: str
    clean_root: str


def _lower_of(result: Result | None, code: str, what: str) -> CliError:
    doc: Any = None if result is None else result.json
    error: Any = doc.get("error") if isinstance(doc, dict) else None
    lower = error if isinstance(error, dict) else {"code": code}
    return CliError("lower_failed", what, lower=lower)


def _plain(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}  # pyright: ignore[reportUnknownVariableType]


# ---- the clean checkout of a crash --------------------------------------------------------


def clear_clean_id(lease: Lease, record_id: str) -> None:
    """Clear ``clean_throwaway_id`` of a ``pending`` record once its checkout is gone."""
    with lease.transaction() as conn:
        rec = get_record(conn, record_id)
        if rec is None or rec.state != "pending" or rec.clean_throwaway_id is None:
            return
        cas_update(
            conn, "records", "id", rec.id, rec.rev, {"clean_throwaway_id": None},
            where={"state": "pending"},
        )  # fmt: skip


def discard_clean(cleaner: Cleanup, lease: Lease, record: Record, wt: str) -> bool:
    """Remove the clean checkout ``wt`` of this record's round; True when it is gone (the column
    is then cleared). The cleanup's own look comes first: only this round's ``role=clean``
    checkout is removed."""
    gone = cleaner.remove_clean(lease, record.pr, record.round, wt)
    if gone:
        clear_clean_id(lease, record.id)
    return gone


# ---- the round throwaway ------------------------------------------------------------------


def round_root(
    gateway: Gateway, record: Record, *, config_dir: str, state_dir: str
) -> tuple[str, str]:
    """``(throwaway id, real path)`` of the round throwaway, from ``wtctl show``. Gone (exit 10,
    a tombstone, none recorded, or not this round's throwaway) is ``throwaway_missing``; an
    unreadable answer is ``lower_failed``."""
    wt = record.throwaway_id
    if wt is None:
        raise CliError("throwaway_missing", "the round recorded no throwaway")
    try:
        result = gateway.wtctl.show(wt, timeout=30.0)
    except GatewayError:
        raise _lower_of(None, "spawn_failed", "wtctl show could not run") from None
    if result.returncode == 10 and not result.timed_out:
        raise CliError("throwaway_missing", "the round throwaway is gone")
    doc = _plain(result.json)
    found = _plain(doc.get("record", doc))
    if not result.ok or not all(
        isinstance(found.get(k), str) for k in ("id", "object_type", "state")
    ):
        raise _lower_of(result, "bad_output", "wtctl show gave no usable answer")
    if found["id"] == wt and found["state"] in TOMBSTONES:
        raise CliError("throwaway_missing", "the round throwaway is gone")
    want = labels.throwaway_labels(role="round", round_id=record.round).labels
    path = found.get("path")
    if (
        found["id"] != wt
        or found["object_type"] != "throwaway"
        or not all(labels.has_label(found.get("labels"), k, v) for k, v in want)
        or not isinstance(path, str)
    ):
        raise CliError("throwaway_missing", "the recorded throwaway is not this round's")
    try:
        return wt, check_throwaway_root(path, config_dir=config_dir, state_dir=state_dir)
    except CliError:
        raise CliError("throwaway_missing", "the round throwaway path is unusable") from None


def check_fork_not_live(gateway: Gateway, record: Record) -> None:
    """Exit 20 ``live`` when the round's fork is ``launching``, ``live`` or ``tearing_down``
    (agent-spawn ``show``; exit 10 is a fork that is gone). An unreadable answer is
    ``lower_failed``."""
    agent = record.agent_id
    if agent is None:
        return
    spawn: AgentSpawn = gateway.agent_spawn
    try:
        result = spawn.show(agent)
    except GatewayError:
        raise _lower_of(None, "spawn_failed", "agent-spawn show could not run") from None
    if result.returncode == 10 and not result.timed_out:
        return
    shown = parse_show(result, agent)
    if shown is None:
        raise _lower_of(result, "bad_output", "agent-spawn show gave no usable answer")
    if shown.live:
        raise CliError(
            "refused", "the round's agent is still working", reason="live",
            details={"agent_id": agent},
        )  # fmt: skip


# ---- steps 4 and 5 ------------------------------------------------------------------------


def _recorder(lease: Lease, record: Record, now: float) -> Any:
    """The stage's recorder: the id goes on the record and into a ``role=clean`` cleanup row in
    one transaction, before anything else is done with the checkout."""

    def record_clean(wt: str) -> None:
        with lease.transaction() as conn:
            current = get_record(conn, record.id)
            if current is None or current.state != "pending":
                raise CliError("internal", "the pending record changed under the lease")
            known = conn.execute(
                "SELECT round, role FROM throwaway_cleanups WHERE throwaway_id = ?", (wt,)
            ).fetchone()
            if known is not None and tuple(known) != (record.round, "clean"):
                raise ForeignCleanError(
                    "internal", "a throwaway id is already recorded for another use"
                )
            if known is None:
                _insert_row(conn, wt, record.round, now)
            if not cas_update(
                conn, "records", "id", record.id, current.rev, {"clean_throwaway_id": wt},
                where={"state": "pending"},
            ):  # fmt: skip
                raise CliError("internal", "the pending record changed under the lease")

    return record_clean


def _insert_row(conn: sqlite3.Connection, wt: str, round_id: str, now: float) -> None:
    conn.execute(
        "INSERT INTO throwaway_cleanups (throwaway_id, round, role, state, failed_passes,"
        " warned_at, updated_at) VALUES (?, ?, 'clean', 'pending', 0, NULL, ?)",
        (wt, round_id, now),
    )


def _sensitive(stored: StoredDiff, record: Record, allow: bool) -> CliError | None:
    """``sensitive_paths`` unless the flags are empty or a human allowed them. Flags the human
    could not have seen (not in the record's own list, e.g. the off-limits list changed since)
    are never allowed by the flag."""
    now = [(f.where, f.cause, f.line) for f in stored.flags]
    seen = {(f.where, f.cause, f.line) for f in record.flags}
    unseen = [x for x in now if x not in seen]
    if not now and not record.flags:
        return None
    if allow and not unseen:
        return None
    causes = sorted({f.cause for f in [*stored.flags, *record.flags]})
    return CliError(
        "refused",
        "the change touches sensitive content: review it and pass --allow-sensitive"
        if not unseen
        else "the diff now has flags the record did not show; reject and redo",
        reason="sensitive_paths",
        details={"causes": causes},
    )


def rebuild(
    *,
    gateway: Gateway,
    cleaner: Cleanup,
    lease: Lease,
    state: StateDir,
    settings: Config,
    config_dir: str,
    record: Record,
    text: RecordText,
    allow_sensitive: bool,
    now: float,
) -> Rebuilt:
    """Steps 4 and 5 for a ``pending`` record with a diff. Nothing is left behind on a refusal
    or a failure except what the cleanup retries."""
    if record.diff_sha256 is None:
        raise ValueError("a record without a diff has no clean checkout")
    if record.clean_throwaway_id is not None:  # a crash leak: removed before a new one is made
        if not discard_clean(cleaner, lease, record, record.clean_throwaway_id):
            raise CliError(
                "lower_failed",
                "the clean checkout of an earlier attempt could not be removed",
                lower={"code": "remove_failed"},
            )
    check_fork_not_live(gateway, record)
    wt, root = round_root(gateway, record, config_dir=config_dir, state_dir=os.fspath(state.path))
    artifact = Artifact(
        skill_marker="confirm",
        replies=tuple(
            Reply(r.comment_id, b) for r, b in zip(record.replies, text.replies, strict=True)
        ),
        changed_files=record.changed_files,
        deleted_files=record.deleted_files,
        commit_message=text.message,
    )
    stage = DiffStage(
        wtctl=gateway.wtctl, git_gateway=gateway, state=state, lease=lease,
        off_limits=settings.off_limits, diff_bytes=settings.limits.diff_bytes,
        config_dir=config_dir, now=lambda: now, keep_clean=True, strict=True,
        pending_id=record.id, record_clean_with=_recorder(lease, record, now),
    )  # fmt: skip
    try:
        outcome = stage.run(
            round_id=record.round, repo=record.repo, head_sha=record.head_sha, round_throwaway=wt,
            round_root=root, artifact=artifact,
            replies=[(a.comment_id, a.body) for a in artifact.replies],
        )  # fmt: skip
    except CliError as exc:  # state_unsafe, version_skew, lease_lost: the stage let it through
        if exc.code != "lease_lost":
            _settle_leak(cleaner, lease, record)
        raise
    _settle_leak(cleaner, lease, record)
    if outcome.failure is not None:
        if outcome.failure == "artifact_invalid" and outcome.detail == "path_state":
            raise _changed("path_state")
        if outcome.failure == "empty_result":
            raise _changed("recomputed")  # the record has a diff: an empty one is a changed one
        raise CliError(
            "lower_failed",
            "the clean checkout or the diff could not be built",
            lower={"code": "diff_failed", "message": outcome.message},
        )
    stored, clean_id, clean_root = outcome.stored, outcome.clean_id, outcome.clean_root
    if stored is None or clean_id is None or clean_root is None:
        # a record with a diff always makes a checkout; an empty rebuild is a changed diff
        raise _changed("recomputed")
    refusal: CliError | None = None
    if stored.sha256 != record.diff_sha256:
        refusal = _changed("recomputed")
    else:
        refusal = _sensitive(stored, record, allow_sensitive)
    if refusal is not None:
        discard_clean(cleaner, lease, record, clean_id)
        raise refusal
    return Rebuilt(stored, clean_id, clean_root)


def _changed(cause: str) -> CliError:
    return CliError(
        "refused",
        "the diff is no longer what was recorded",
        reason="diff_changed",
        details={"cause": cause},
    )


def _settle_leak(cleaner: Cleanup, lease: Lease, record: Record) -> None:
    """A checkout the stage removed itself (a failure) leaves the column set: clear it when its
    row says it is gone."""
    now = get_record(lease.store.conn, record.id)
    if now is None or now.clean_throwaway_id is None:
        return
    row = lease.store.conn.execute(
        "SELECT state FROM throwaway_cleanups WHERE throwaway_id = ?", (now.clean_throwaway_id,)
    ).fetchone()
    if row is not None and row[0] == "removed":
        clear_clean_id(lease, record.id)
