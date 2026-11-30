"""``confirm`` step 7 and ``resume_pushing`` (docs/interface.md: Confirm order, Push).

The one outward-facing, irreversible step. What keeps it safe:

- The commit is the one ``confirmcommit`` made in the clean checkout; its sha is written to
  ``commit_shas`` in the same transaction that moves the record ``pending`` -> ``pushing`` (with
  ``push_started_at``), before anything touches the network. A crash after that point leaves a
  ``pushing`` record that names the commit; ``resume_pushing`` never rebuilds one.
- The push is ``HardenedGit.push`` only: ``HEAD:refs/heads/<recorded head ref>``, fast-forward only
  (the module has no force flag), to the URL ``wtctl locate`` gave, never to a remote name. Before
  it, the checkout's HEAD is read again and must be the commit the record names, and the remote's
  head ref must still be the recorded ``head_sha``.
- The PR lease is held by the caller across all of it; every state change is one compare-and-set
  transaction that also checks the lease.
- After a push that failed, timed out or whose process was killed nothing is assumed: the remote is
  read again and ``landed`` decides. A timeout, a kill, or a remote that cannot be read leaves the
  record ``pushing`` and exits 12 ``outcome_unknown``; the next ``confirm`` is ``resume_pushing``,
  which recognizes any sha this record ever tried and so never pushes a second commit on top of a
  first one that landed late.
- Every push has an ``attempted`` audit record written before it (a failed append sends nothing)
  and an outcome record after the state change; both carry the ``pre-push`` hooks' decision ids.
- A token never appears in argv (it rides the hardened environment) nor in a message: text a host
  produced is scrubbed of every secret, sanitized and cut before it is shown.

Credentials: ``pushcreds``. After a successful push ``confirm`` goes on at the Replies
(``confirmreply``).
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Final

from . import hgit, labels, lineage, outbox
from .audit import AuditLog
from .cleanup import Cleanup
from .confirmcommit import rev_oid
from .confirmdiff import TOMBSTONES, discard_clean
from .confirmlive import (
    default_branch,
    default_branch_refusal,
    landed,
    probe_checkout,
)
from .detect import read_pr_facts
from .errors import CliError
from .gateway import GatewayError, Result, SpawnError
from .hgit import HardenedGit, HardenedGitError
from .output import sanitize_line
from .pending import Record, get_record
from .pushcreds import Auth, Credentials
from .recordend import note_moved_in
from .settings import check_throwaway_root
from .store import Lease, StateDir, cas_update

MAX_PUSH_OUTPUT: Final = 64 * 1024
MAX_REASON_CHARS: Final = 300

__all__ = [
    "Auth",
    "PushCtx",
    "clean_root_of",
    "push_new",
    "record_pushed",
    "remote_head",
    "resume_pushing",
]


@dataclass
class PushCtx:
    """What one confirm call hands the push step. ``lease`` is the record's PR lease."""

    gateway: Any
    state: StateDir
    lease: Lease
    credentials: Credentials
    audit: AuditLog
    cleaner: Cleanup
    config_dir: str
    log: Any = None


class _Unreadable(Exception):
    """The remote could not be read (a failed or timed-out ``ls-remote``, a refused call)."""


def open_git(gateway: Any, root: str, home: str) -> HardenedGit:
    """The hardened git of one checkout (a test double replaces this)."""
    return HardenedGit(gateway, checkout=root, home=home)


# ---- small helpers ----------------------------------------------------------------------------


def _now(px: PushCtx) -> float:
    return float(px.lease.store.clock.now().timestamp())


def _emit(px: PushCtx, record: Record, before: str, after: str, reason: str) -> None:
    if px.log is not None:
        px.log.emit(
            "pending_state", {"pending": record.id, "from": before, "to": after, "reason": reason}
        )


def _text(auth: Auth, text: str) -> str:
    """Text a host or a helper produced: secrets scrubbed, one line, sanitized, cut."""
    one = " ".join(auth.scrub(text).split())
    return sanitize_line(one)[:MAX_REASON_CHARS]


def _push_failed(message: str) -> CliError:
    return CliError("push_failed", message)


def _moved(message: str, **details: Any) -> CliError:
    return CliError("refused", message, reason="remote_moved", details=details or None)


def remote_head(git: Any, url: str, ref: str, auth: Auth) -> str | None:
    """``remote_head(url, ref)`` of the Push section: the sha of the one ``refs/heads/<ref>`` line,
    None when it is absent. A read that cannot be made is ``push_failed``."""
    try:
        result = git.ls_remote(
            url,
            patterns=(hgit.branch_ref(ref),),
            auth_header=auth.header,
            ssh_auth_sock=auth.ssh_auth_sock,
        )
    except HardenedGitError as exc:
        raise _push_failed(f"cannot read the remote: {_text(auth, str(exc))}") from None
    except (GatewayError, OSError) as exc:
        raise _push_failed(f"cannot read the remote: {type(exc).__name__}") from None
    if not result.ok:
        why = "timed out" if result.timed_out else f"exit {result.returncode}"
        raise _push_failed(f"cannot read the remote: {why}")
    return _one_ref(result.stdout, ref)


def _one_ref(stdout: str, ref: str) -> str | None:
    """The sha of the one exact line; None only when the answer holds no line that could be a ref
    (empty) or only well-formed lines of other refs (a pattern also matches ``.../refs/heads/<ref>``
    tails). Output with a line that is not ``sha<TAB>refname``, or the ref twice, is unusable."""
    lines = [ln for ln in stdout.split("\n") if ln.strip()]
    refs = hgit.parse_ls_remote(stdout)
    wanted = hgit.branch_ref(ref)
    found = [sha for sha, name in refs if name == wanted]
    if len(refs) != len(lines) or len(found) > 1:
        raise _push_failed("cannot read the remote: the answer is not usable")
    return found[0] if found else None


# ---- record transitions -----------------------------------------------------------------------


def _to_pushing(px: PushCtx, record: Record, sha: str) -> None:
    """``pending`` -> ``pushing``, appending ``sha`` to ``commit_shas`` and setting
    ``push_started_at``, in one compare-and-set transaction."""
    now = _now(px)
    with px.lease.transaction() as conn:
        fresh = get_record(conn, record.id)
        if fresh is None or fresh.state != "pending":
            raise CliError("internal", "the pending record changed under the lease")
        # a rebuild in the same second makes the very same commit: the sha is listed once
        shas = fresh.commit_shas if sha in fresh.commit_shas else (*fresh.commit_shas, sha)
        stored = cas_update(
            conn, "records", "id", fresh.id, fresh.rev,
            {
                "state": "pushing",
                "commit_shas": json.dumps(list(shas)),
                "push_started_at": now,
            },
            where={"state": "pending"},
        )  # fmt: skip
        if not stored:
            raise CliError("internal", "the pending record changed under the lease")
    _emit(px, record, "pending", "pushing", "push")


def _to_pending(
    px: PushCtx,
    record: Record,
    reason: str,
    *,
    attention: bool = False,
    moved_head: str | None = None,
) -> None:
    """``pushing`` -> ``pending`` (a push that did not land and will not be repeated), with the
    ``push_failed`` attention event in the same transaction when ``attention`` is set, and the head
    found on the remote noted as ``moved_head`` (``remote_moved`` attention, as ``check`` and step
    2 do) when ``moved_head`` is given; then the clean checkout is discarded (the next ``confirm``
    builds a new commit from a new one)."""
    now = _now(px)
    with px.lease.transaction() as conn:
        fresh = get_record(conn, record.id)
        if fresh is None or fresh.state != "pushing":
            raise CliError("internal", "the pushing record changed under the lease")
        stored = cas_update(
            conn, "records", "id", fresh.id, fresh.rev, {"state": "pending"},
            where={"state": "pushing"},
        )  # fmt: skip
        if not stored:
            raise CliError("internal", "the pushing record changed under the lease")
        if attention:
            outbox.queue_attention(
                conn, object_type="pending", object_id=fresh.id, reason="push_failed",
                details={"pending_id": fresh.id, "comment_count": _failed_replies(fresh)}, now=now,
            )  # fmt: skip
        if moved_head is not None:
            after = get_record(conn, fresh.id)
            assert after is not None
            note_moved_in(conn, after, moved_head, now)
    _emit(px, record, "pushing", "pending", reason)
    _discard(px, record.id)


def _failed_replies(record: Record) -> int:
    return sum(1 for r in record.replies if r.status == "failed")


def _discard(px: PushCtx, record_id: str) -> None:
    """Remove the record's clean checkout; a failure is left to the cleanup (and to the next
    ``confirm``, which removes a stale checkout first), never masking the error being raised."""
    fresh = get_record(px.lease.store.conn, record_id)
    if fresh is None or fresh.clean_throwaway_id is None:
        return
    try:
        discard_clean(px.cleaner, px.lease, fresh, fresh.clean_throwaway_id)
    except CliError as exc:
        if exc.code == "lease_lost":
            raise
        if px.log is not None:
            px.log.warning("clean_checkout_not_removed", pr=fresh.pr, key=fresh.id)


def record_pushed(
    lease: Lease, log: Any, record: Record, sha: str, *, from_state: str, reason: str
) -> None:
    """``from_state`` (``pending`` for a late push found by step 2, ``pushing`` for the push) ->
    ``pushed`` with ``commit_sha``, and the lineage switch, in one transaction."""
    if from_state not in ("pending", "pushing"):
        raise ValueError("a record becomes pushed from pending or pushing")
    now = float(lease.store.clock.now().timestamp())
    with lease.transaction() as conn:
        current = get_record(conn, record.id)
        if current is None or current.state != from_state:
            raise CliError("internal", f"the {from_state} record changed under the lease")
        if not cas_update(
            conn, "records", "id", current.id, current.rev,
            {"state": "pushed", "commit_sha": sha}, where={"state": from_state},
        ):  # fmt: skip
            raise CliError("internal", f"the {from_state} record changed under the lease")
        found = conn.execute("SELECT agent_id FROM rounds WHERE id = ?", (record.round,)).fetchone()
        fork = lineage.get_fork(conn, found[0]) if found and found[0] else None
        if fork is not None and fork.state in ("round", "base"):
            lineage.switch_base(conn, record.round, now=now)
    if log is not None:
        log.emit(
            "pending_state",
            {"pending": record.id, "from": from_state, "to": "pushed", "reason": reason},
        )


# ---- audit ------------------------------------------------------------------------------------


def _inputs(record: Record, sha: str) -> dict[str, object]:
    found: dict[str, object] = {
        "head_sha": record.head_sha,
        "commit_sha": sha,
        "pending_id": record.id,
        "round": record.round,
    }
    if record.diff_sha256 is not None:
        found["diff_sha256"] = record.diff_sha256
    return found


def _outcome(
    px: PushCtx, attempt: str, record: Record, sha: str, status: str, *,
    exit_code: int | None, reason: str | None = None, lower_code: str | None = None,
    landed_sha: str | None = None,
) -> None:  # fmt: skip
    result: dict[str, object] = {"status": status, "exit_code": exit_code}
    if reason is not None:
        result["reason"] = reason
    if lower_code is not None:
        result["lower_code"] = lower_code
    if landed_sha is not None:
        result["commit_sha"] = landed_sha
    try:
        px.audit.outcome(
            attempt, "push", record.pr, result, inputs=_inputs(record, sha),
            decision_ids=record.decision_ids,
        )  # fmt: skip
    except ValueError as exc:
        raise _audit_refused(exc, landed_sha) from None


def _audit_refused(exc: ValueError, landed_sha: str | None = None) -> CliError:
    why = f"the audit record was refused: {str(exc)[:120]}"
    if landed_sha is not None:
        # the push is done and the record is ``pushed``: the operator must not retry
        why = (
            f"the push landed and the record is pushed (commit {landed_sha[:12]}), "
            f"but {why}; do not retry the push"
        )
    return CliError("internal", why)


def _decided(
    px: PushCtx, record: Record, sha: str, status: str, *, exit_code: int,
    reason: str | None = None, landed_sha: str | None = None,
) -> None:  # fmt: skip
    """The outcome record of a ``resume_pushing`` that ends without a push of its own (a late push
    found landed, or a return to ``pending``): one record with its own ``attempt_id``, written
    after the state change."""
    result: dict[str, object] = {"status": status, "exit_code": exit_code}
    if reason is not None:
        result["reason"] = reason
    if landed_sha is not None:
        result["commit_sha"] = landed_sha
    try:
        px.audit.decision(
            "push", record.pr, result, inputs=_inputs(record, sha),
            decision_ids=record.decision_ids,
        )  # fmt: skip
    except ValueError as exc:
        raise _audit_refused(exc, landed_sha) from None


# ---- the checkout -----------------------------------------------------------------------------


def clean_root_of(px: PushCtx, record: Record) -> str | None:
    """The real path of the record's clean checkout, from ``wtctl show``; None when it is gone (a
    missing, removed or foreign one, or a path that is no longer usable). An unreadable answer is
    ``lower_failed``."""
    wt = record.clean_throwaway_id
    if wt is None:
        return None
    try:
        result = px.gateway.wtctl.show(wt, timeout=30.0)
    except GatewayError:
        raise CliError(
            "lower_failed", "wtctl show could not run", lower={"code": "spawn_failed"}
        ) from None
    if result.returncode == 10 and not result.timed_out:
        return None
    doc: Any = result.json
    found: Any = doc.get("record", doc) if isinstance(doc, dict) else None
    if not result.ok or not isinstance(found, dict) or not isinstance(found.get("id"), str):
        error: Any = doc.get("error") if isinstance(doc, dict) else None
        raise CliError(
            "lower_failed", "wtctl show gave no usable answer",
            lower=error if isinstance(error, dict) else {"code": "bad_output"},
        )  # fmt: skip
    if found["id"] != wt or found.get("state") in TOMBSTONES:
        return None
    want = labels.throwaway_labels(role="clean", round_id=record.round).labels
    path = found.get("path")
    if (
        found.get("object_type") != "throwaway"
        or not all(labels.has_label(found.get("labels"), k, v) for k, v in want)
        or not isinstance(path, str)
    ):
        return None
    try:
        return check_throwaway_root(
            path, config_dir=px.config_dir, state_dir=os.fspath(px.state.path)
        )
    except CliError:
        return None


def _checkout_git(px: PushCtx, root: str) -> HardenedGit:
    try:
        return open_git(px.gateway, root, os.fspath(px.state.path))
    except HardenedGitError as exc:
        raise CliError(
            "lower_failed", f"the clean checkout cannot be used: {str(exc)[:120]}",
            lower={"code": "commit_failed"},
        ) from None  # fmt: skip


@contextmanager
def _any_git(px: PushCtx, root: str | None) -> Iterator[Any]:
    """The git to read the remote with: the checkout's when there is one, else a probe skeleton."""
    if root is not None:
        yield _checkout_git(px, root)
        return
    with probe_checkout(px.state.path) as probe:
        yield _checkout_git(px, probe)


# ---- the push ---------------------------------------------------------------------------------


def _verify_head(git: Any, sha: str) -> None:
    """HEAD of the checkout must be the commit the record names; the sha pins the whole commit
    (tree, parent, message, identity), so nothing else needs to be compared."""
    if rev_oid(git, "HEAD") != sha:
        raise CliError(
            "lower_failed", "the clean checkout is not at the commit to push",
            lower={"code": "commit_failed"},
        )  # fmt: skip


def _fail_unsent(px: PushCtx, record: Record, error: CliError, reason: str) -> CliError:
    """Nothing was sent: ``pushing`` -> ``pending`` and the error to raise."""
    _to_pending(px, record, reason, attention=error.code == "push_failed")
    return error


def push_new(px: PushCtx, record: Record, *, sha: str, clean_root: str, url: str) -> str:
    """Step 7 after the commit ``sha`` was made in ``clean_root``: record ``pushing`` with the sha,
    then push (Push). Returns the landed sha, or raises: ``refused`` ``remote_moved``,
    ``push_failed`` (the record is ``pending`` again) or ``outcome_unknown`` (it stays
    ``pushing``)."""
    _to_pushing(px, record, sha)
    # the record as the transaction left it: ``landed`` must know the new commit
    shas = record.commit_shas if sha in record.commit_shas else (*record.commit_shas, sha)
    record = replace(record, state="pushing", commit_shas=shas)
    try:
        auth = px.credentials.for_url(url)
        git = _checkout_git(px, clean_root)
        _verify_head(git, sha)
    except CliError as exc:
        if exc.code == "lease_lost":
            raise
        raise _fail_unsent(px, record, exc, "push_not_sent") from None
    return _attempt(px, record, sha, git, url, auth, check_remote=True)


def _attempt(
    px: PushCtx, record: Record, sha: str, git: Any, url: str, auth: Auth, *, check_remote: bool
) -> str:
    """The audited push of a ``pushing`` record: the attempt record first, the remote check (fresh
    path), the push, and what follows each way it can end."""
    try:
        attempt = px.audit.attempted(
            "push", record.pr, inputs=_inputs(record, sha), decision_ids=record.decision_ids
        )
    except ValueError as exc:
        raise _audit_refused(exc) from None

    def out(status: str, code: int | None, **kw: Any) -> None:
        _outcome(px, attempt, record, sha, status, exit_code=code, **kw)

    def unsent(error: CliError, reason: str) -> CliError:
        failure = _fail_unsent(px, record, error, reason)
        out("failed", 12, lower_code=error.code)
        return failure

    def moved(**details: Any) -> CliError:
        head = details.get("head_sha")
        _to_pending(px, record, "remote_moved", moved_head=head if isinstance(head, str) else None)
        out("refused", 20, reason="remote_moved")
        return _moved("the PR's head ref moved before the push", **details)

    if check_remote:
        try:
            remote = remote_head(git, url, record.head_ref, auth)
        except CliError as exc:
            raise unsent(exc, "push_not_sent") from None
        if remote is None:
            raise moved(ref_missing=True)
        if remote != record.head_sha:
            raise moved(head_sha=remote)
    _lease_check(px)  # the network call is the one thing a lost lease must never reach
    try:
        result = git.push(
            url, record.head_ref, auth_header=auth.header, ssh_auth_sock=auth.ssh_auth_sock,
            max_output=MAX_PUSH_OUTPUT,
        )  # fmt: skip
    except (HardenedGitError, SpawnError) as exc:
        # refused before git ran, or git could not be started: nothing was sent
        why = _text(auth, str(exc) if isinstance(exc, HardenedGitError) else type(exc).__name__)
        raise unsent(_push_failed(f"the push was not sent: {why}"), "push_not_sent") from None
    except (GatewayError, OSError):
        # the process may have started (a failed spawn hook, a read error, the group killed):
        # nothing is assumed, the remote decides
        return _after_failed_push(px, record, sha, git, url, auth, None, out, moved)
    if result.ok:
        record_pushed(px.lease, px.log, record, sha, from_state="pushing", reason="pushed")
        out("ok", 0, landed_sha=sha)
        return sha
    if result.timed_out or result.overflow or result.returncode < 0:
        # cut short: the remote decides (a push that landed after the timeout is recorded now,
        # not at the next confirm); when nothing landed the record stays pushing
        return _after_failed_push(px, record, sha, git, url, auth, None, out, moved)
    return _after_failed_push(px, record, sha, git, url, auth, result, out, moved)


def _rejection(auth: Auth, result: Result) -> str:
    """Why the host refused: the ``!`` lines of ``push --porcelain`` (stdout, where git puts the
    reason) and stderr without git's own ``hint:`` and ``error: failed to push`` lines, which
    carry the ``remote:`` lines of the host's hook output."""
    lines = [ln for ln in result.stdout.split("\n") if ln.startswith("!")]
    lines += [
        ln
        for ln in result.stderr.split("\n")
        if not ln.startswith(("hint:", "error: failed to push"))
    ]
    return _text(auth, "\n".join(lines))


def _lease_check(px: PushCtx) -> None:
    """The PR lease must still be ours right before a network call that cannot be taken back."""
    if px.lease.lost:
        raise CliError("lease_lost", "the PR lease was lost; this command stops without pushing")
    px.lease.renew()


def _landed(px: PushCtx, record: Record, remote: str | None) -> str | None:
    """``landed(record, remote)``. The recorded ``head_sha`` itself is the parent of every commit
    of ours, so it can never contain one: it is not asked of the forge."""
    if remote is None or remote == record.head_sha:
        return None
    return landed(px.gateway, record, remote)


def _unknown(px: PushCtx, out: Any, why: str) -> CliError:
    out("failed", 12, lower_code="outcome_unknown")
    return CliError(
        "outcome_unknown",
        f"{why}; the push may or may not have landed, run confirm again to find out",
    )


def _after_failed_push(
    px: PushCtx, record: Record, sha: str, git: Any, url: str, auth: Auth, result: Result | None,
    out: Any, moved: Any,
) -> str:  # fmt: skip
    """The push exited non-zero (``result``), or was cut short after it may have started
    (``result`` None). Read the remote again before concluding anything."""
    try:
        remote = remote_head(git, url, record.head_ref, auth)
    except CliError:
        raise _unknown(px, out, "the push failed and the remote cannot be read") from None
    try:
        found = _landed(px, record, remote)
    except CliError as exc:
        out("failed", 12, lower_code=exc.code)
        raise
    if found is not None:
        record_pushed(px.lease, px.log, record, found, from_state="pushing", reason="landed")
        out("ok", 0, landed_sha=found)
        return found
    if result is None:
        raise _unknown(px, out, "the push was cut short")
    if remote == record.head_sha:
        reason = _rejection(auth, result) or f"exit {result.returncode}"
        error = _push_failed(f"the host refused the push: {reason}")
        _to_pending(px, record, "push_failed", attention=True)
        out("failed", 12, lower_code="push_failed")
        raise error
    raise moved(head_sha=remote) if remote is not None else moved(ref_missing=True)


# ---- resume_pushing ---------------------------------------------------------------------------


def _live_refusal(px: PushCtx, record: Record, url: str, auth: Auth) -> CliError | None:
    """The live reads of step 2 as the push arm of ``resume_pushing`` repeats them: a refusal
    (``pr_closed``, ``ineligible``, ``remote_moved`` for another head ref) or None. A read that
    cannot be made raises (``lower_failed``, ``push_failed``) and the record stays ``pushing``."""
    facts = read_pr_facts(px.gateway, record.pr)
    if facts.state != "open":
        return CliError("refused", "the PR is closed or merged", reason="pr_closed")
    if facts.is_fork:
        return CliError(
            "refused", "the PR's head is in a fork", reason="ineligible",
            details={"reason": "fork_pr"},
        )  # fmt: skip
    default = default_branch(px.gateway, px.state.path, url, auth)
    refusal = default_branch_refusal(default, facts.head_ref, record.head_ref)
    if refusal is not None:
        return refusal
    if facts.head_ref != record.head_ref:
        return _moved("the PR's head ref is not the recorded one")
    return None


def resume_pushing(px: PushCtx, record: Record, *, url: str) -> str:
    """``resume_pushing(record)`` of the Push section for a ``pushing`` record. Returns the landed
    sha (the record is ``pushed``) or raises; a refusal returns the record to ``pending``, a read
    that fails leaves it ``pushing``. Nothing is rebuilt: only a commit this record already named
    is ever pushed."""
    if record.state != "pushing" or not record.commit_shas:
        raise CliError("internal", "resume_pushing needs a pushing record with a commit")
    newest = record.commit_shas[-1]
    auth = px.credentials.for_url(url)
    git = _kept_checkout(px, record, newest)

    def retry(**details: Any) -> CliError:
        head = details.get("head_sha")
        _to_pending(px, record, "remote_moved", moved_head=head if isinstance(head, str) else None)
        _decided(px, record, newest, "refused", exit_code=20, reason="remote_moved")
        return _moved("the remote moved, or the commit cannot be pushed any more", **details)

    remote: str | None = None
    if git is not None:
        try:
            remote = remote_head(git, url, record.head_ref, auth)
        except CliError as exc:
            if not _config_refused(exc):
                raise
            git = None  # the checkout's config is refused for a network command: as if gone
    if git is None:
        with _any_git(px, None) as probe:
            remote = remote_head(probe, url, record.head_ref, auth)
    found = _landed(px, record, remote)
    if found is not None:
        record_pushed(px.lease, px.log, record, found, from_state="pushing", reason="landed")
        _decided(px, record, newest, "ok", exit_code=0, landed_sha=found)
        return found
    if remote is None:
        raise retry(ref_missing=True)
    if remote != record.head_sha:
        raise retry(head_sha=remote)
    # nothing landed yet: push the commit this record named, if the checkout still holds it
    if git is None:
        raise retry(cause="retry")
    refusal = _live_refusal(px, record, url, auth)
    if refusal is not None:
        _to_pending(px, record, "resume_refused")
        _decided(px, record, newest, "refused", exit_code=refusal.exit_code, reason=refusal.reason)
        raise refusal
    return _attempt(px, record, newest, git, url, auth, check_remote=False)


def _kept_checkout(px: PushCtx, record: Record, sha: str) -> HardenedGit | None:
    """The hardened git of the record's clean checkout when it exists, can be opened and its HEAD
    is ``sha``; None otherwise (gone, foreign, another commit)."""
    root = clean_root_of(px, record)
    if root is None:
        return None
    try:
        git = _checkout_git(px, root)
        return git if rev_oid(git, "HEAD") == sha else None
    except CliError:
        return None


def _config_refused(error: CliError) -> bool:
    """A remote read the hardened git refused because of the checkout's repository config."""
    return "repository config" in error.message
