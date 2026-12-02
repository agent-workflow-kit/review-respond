"""``confirm``: the confirm order (docs/interface.md: confirm, Confirm order).

Step 1 preconditions (state table, human actor, expiry, ``--expect``, the stored files' hashes,
the PR lease, the prompt), step 2 live reads (``confirmlive``), step 3 the ``pre-push`` hook point
steps 4 and 5 the clean checkout and the recomputed diff (``confirmdiff``) and step 6 the commit
(``confirmcommit``, ``commitmsg``, ``gitident``). ``--dry-run`` runs
steps 1 and 2 without a lease, a write or a prompt and prints the plan.

Judgment calls (conservative readings, see docs/design.md):

- The human gate (exit 13, nothing changes) comes before the expiry end, so an automatic actor can
  never end a record; a state that refuses (``not_pending``, ``expired``, ``pr_closed``) is read
  from the table first and changes nothing either.
- The head checks of step 2 apply to a record with a diff only (a reply-only record pushes
  nothing, so a moved head cannot make it wrong).
- The prompt answers are exactly ``y`` or ``yes`` (after trimming), nothing else.

Step 7 and ``resume_pushing`` are ``confirmpush`` (credentials: ``pushcreds``); steps 8 and 9, the
replies and the finish, are ``confirmreply``. A record in ``pushed`` (however it got there: a push,
a push found landed by step 2 or ``resume_pushing``, or a record without a diff) continues there.
The ``pre-push`` hooks run at step 3 (a veto exits 11, an escalation exits 13 and leaves the record
``pending`` unless ``--override-escalation``; either is audited as a ``confirm`` decision); the
``decision_id`` values of hooks that let it through are stored on the record and carried by the
audit records of ``push``. ``remote_moved`` is queued by ``note_moved``.
``confirm`` runs no finalizer: a record exists only for a round that is ``pending``, so
there is no ``running`` round to finalize.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from typing import Any, Final

from . import deps, outbox
from .actor import is_automatic, stdin_is_tty
from .audit import AuditLog
from .cleanup import Cleanup
from .commitmsg import CleanedMessage, fill_trailer, sanitize_message
from .confirmcommit import commit_clean
from .confirmdiff import discard_clean, rebuild
from .confirmlive import (
    ReplyReads,
    default_branch,
    default_branch_refusal,
    fetch_url,
    landed,
    open_replies,
    read_for_replies,
)
from .confirmpush import PushCtx, push_new, record_pushed, resume_pushing
from .confirmreply import RepliesCtx, check_open, run_replies
from .detect import PrFacts, read_pr_facts
from .errors import CliError
from .gateway import Gateway
from .gitident import resolve_identity
from .hooks import HookRunner
from .output import PROG, Context, Outcome, sanitize_line, warn
from .pending import Record, get_record, read_text, resolve_record_id
from .pushcreds import Credentials
from .recordend import end_record, note_moved
from .recordstate import Refuse, dispatch
from .recordview import render_record
from .store import Lease, Store, cas_update, pr_digest, pr_lease_key
from .validate import child_env

PR_LEASE_WAIT: Final = 30.0
MAX_ANSWER_BYTES: Final = 64
NOT_BY_RESULT: Final = ("tool_missing", "tool_too_old", "version_skew")


# ---- small helpers ----------------------------------------------------------------------------


def _store(ctx: Context) -> Store:
    if ctx.store is None:
        raise CliError("not_found", "no pending record matches")
    return ctx.store


def _find(store: Store, text: str) -> Record:
    record = get_record(store.conn, resolve_record_id(store.conn, text))
    if record is None:
        raise CliError("not_found", "no pending record matches")
    return record


def _refusal(record: Record, reason: str) -> CliError:
    return CliError(
        "refused",
        f"the pending record is {record.state}",
        reason=reason,
        details={"pending_id": record.id, "state": record.state},
    )


def _audit_refusal(ctx: Context, record: Record, error: CliError) -> None:
    """One human-decision record for a refusal or a decline (like ``reject``). ``--dry-run``
    writes neither audit nor log."""
    audit: AuditLog | None = ctx.audit
    hook_stop = error.code in ("vetoed", "escalated")
    if (
        ctx.dry_run
        or audit is None
        or not (hook_stop or error.code in ("refused", "confirmation_required"))
    ):
        return
    result: dict[str, object] = {
        "status": error.code if hook_stop else "refused",
        "exit_code": error.exit_code,
    }
    if error.reason is not None:
        result["reason"] = error.reason
    found = (error.details or {}).get("decision_ids")
    audit.decision(
        "confirm", record.pr, result, inputs={"pending_id": record.id, "round": record.round},
        decision_ids=[str(i) for i in found] if isinstance(found, list) else (),  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
    )  # fmt: skip


def _gateway(ctx: Context) -> Gateway:
    settings = ctx.settings
    if settings is None:
        raise CliError("internal", "confirm ran without a config")
    tokens = {c.token_env for c in settings.hosts.values() if c.token_env}
    return Gateway(child_env(dict(os.environ), tokens))


def _credentials(ctx: Context, gateway: Gateway) -> Credentials:
    settings = ctx.settings
    if settings is None:
        raise CliError("internal", "confirm ran without a config")
    return Credentials(gateway, settings.hosts, os.environ)


def _push_ctx(
    ctx: Context, store: Store, lease: Lease, gateway: Gateway, creds: Credentials,
    cleaner: Cleanup, state: Any,
) -> PushCtx:  # fmt: skip
    if ctx.audit is None:
        raise CliError("internal", "confirm ran without an audit log")
    return PushCtx(
        gateway=gateway, state=state, lease=lease, credentials=creds, audit=ctx.audit,
        cleaner=cleaner, config_dir=os.fspath((ctx.config or _default_config()).parent),
        log=ctx.log,
    )  # fmt: skip


def _cleaner(ctx: Context, store: Store, gateway: Gateway) -> Cleanup:
    return Cleanup(store, gateway.wtctl, ctx.log)


def _now(store: Store) -> float:
    return float(store.clock.now().timestamp())


def _result(
    record: Record, ctx: Context, *, dry_run: bool, error: CliError | None,
    threads_resolved: int = 0,
) -> dict[str, Any]:  # fmt: skip
    replies = [
        {
            "comment_id": r.comment_id,
            "status": r.status,
            "status_reason": r.status_reason,
            "threaded": r.threaded,
        }
        for r in record.replies
    ]
    doc: dict[str, Any] = {
        "dry_run": dry_run,
        "pending_id": record.id,
        "pr": record.pr,
        "state": record.state,
        "pushed": record.commit_sha is not None,
        "commit_sha": record.commit_sha,
        "replies": replies,
        "replies_posted": sum(1 for r in record.replies if r.status == "posted"),
        "replies_skipped": sum(1 for r in record.replies if r.status == "skipped"),
        "threads_resolved": threads_resolved,
        "decision_ids": list(ctx.decision_ids),
    }
    if error is not None:
        doc["error"] = error.body()
    return doc


# ---- entry ------------------------------------------------------------------------------------


def handle(ctx: Context, args: argparse.Namespace) -> Outcome:
    store = _store(ctx)
    record = _find(store, args.id)
    try:
        return _run(ctx, args, store, record)
    except CliError as error:
        if error.exit_code != 12 or error.code in NOT_BY_RESULT:
            raise
        # exit 12 prints the result object with the envelope's inner object (Error envelope)
        again = get_record(store.conn, record.id) or record
        warn(f"{PROG}: error: {error.code}: {sanitize_line(error.message)}\n")
        doc = _result(again, ctx, dry_run=ctx.dry_run, error=error)
        return Outcome(doc, "", exit_code=12)


def _gate(ctx: Context, record: Record) -> str:
    """The state table's answer and the human gate; nothing changes before both pass."""
    try:
        cell = dispatch(record.state, "confirm")
        if isinstance(cell, Refuse):
            raise _refusal(record, cell.reason)
        action = getattr(cell, "action", None)
        if not isinstance(action, str):
            raise CliError("internal", "the record table has no confirm action here")
        if is_automatic(ctx.actor):
            raise CliError(
                "confirmation_required",
                "confirm needs a human actor (a terminal, or --yes --actor human:<user>)",
            )
        if not ctx.dry_run and not ctx.yes and not stdin_is_tty():
            raise CliError(
                "confirmation_required",
                "confirm asks on a terminal; without one pass --yes --actor human:<user>",
            )
    except CliError as error:
        _audit_refusal(ctx, record, error)
        raise
    return action


def _run(ctx: Context, args: argparse.Namespace, store: Store, record: Record) -> Outcome:
    action = _gate(ctx, record)
    gateway = _gateway(ctx)
    # an open reply to a review body makes a `forgectl reviews` read, which needs the release that
    # reports `minimized` whatever the config says now (a reply already delivered stays answerable)
    deps.require(
        gateway,
        "forgectl",
        "wtctl",
        "agent-spawn",
        "pr-comment",
        "git",
        reviews_on=open_replies(record).reviews > 0,
    )
    creds = _credentials(ctx, gateway)
    if ctx.dry_run:
        return _dry_run(ctx, args, store, gateway, creds, record, action)
    if ctx.audit is None:
        raise CliError("internal", "confirm ran without an audit log")
    lease = store.acquire(
        pr_lease_key(pr_digest(record.pr)),
        wait=PR_LEASE_WAIT,
        contended="busy",
        on_event=ctx.log.lease_callback() if ctx.log is not None else None,
    )
    try:
        return _locked(ctx, args, store, lease, gateway, creds, record.id)
    finally:
        lease.release()


# ---- step 1 -----------------------------------------------------------------------------------


def _check_expect(args: argparse.Namespace, record: Record) -> None:
    expect = getattr(args, "expect", None)
    if expect is not None and expect != record.content_sha256:
        raise CliError(
            "refused",
            "the record is not what --expect named",
            reason="diff_changed",
            details={"cause": "expect_mismatch"},
        )


def _expired(record: Record, now: float) -> bool:
    return now >= record.expires_at


def _ask(shown: str, what: str = "push") -> bool:
    """Print what will happen and ask once; True only for ``y`` or ``yes``. The text goes to
    stderr (stdout stays the result), the answer is read from stdin, bounded."""
    try:
        sys.stderr.write(shown + f"\nConfirm and {what}? [y/N] ")
        sys.stderr.flush()
        line = sys.stdin.readline(MAX_ANSWER_BYTES)
    except (OSError, ValueError, AttributeError):
        return False
    if len(line) >= MAX_ANSWER_BYTES and not line.endswith("\n"):
        return False  # a longer line is never an answer, whatever its first characters are
    return line.strip(" \t\r\n") in ("y", "yes")


def _locked(
    ctx: Context, args: argparse.Namespace, store: Store, lease: Lease, gateway: Gateway,
    creds: Credentials, record_id: str,
) -> Outcome:  # fmt: skip
    state = store.source
    if state is None:
        raise CliError("internal", "no state directory to read the stored files from")
    record = _find(store, record_id)  # again, under the lease
    action = _gate(ctx, record)
    cleaner = _cleaner(ctx, store, gateway)
    try:
        if action == "resume_pushing":
            return _resume(ctx, args, store, lease, gateway, creds, record, cleaner, state)
        if action == "resume_replies":
            return _resume_replies(ctx, args, store, lease, gateway, record, cleaner, state)
        if action != "full_order":
            raise CliError("internal", f"the record table has no action {action}")
        if _expired(record, _now(store)):
            ended = end_record(lease, record.id, "expired", log=ctx.log, cleanup=cleaner)
            raise _refusal_expired(ended.record)
        _check_expect(args, record)
        text = read_text(state, record)  # a stored file that differs is state_unsafe
        check_open(record, text.replies)  # a reply that cannot post is refused before the push
        cleaned = cleaned_message(ctx, text.message)  # what step 6 commits, shown before asking
        if not ctx.yes:
            if not _ask(render_record(record, text, cleaned=cleaned).human):
                raise CliError("confirmation_required", "declined: nothing was changed")
        live = _live_reads(
            ctx, lease, gateway, creds, state.path, record, dry_run=False, cleaner=cleaner
        )
        _pre_push(ctx, lease, gateway, record)  # step 3
        if live.landed is not None:  # a late push of ours landed: the record is pushed
            return _replies(ctx, store, lease, gateway, cleaner, state, record_id, live.reads)
        if record.diff_sha256 is not None:
            settings = ctx.settings
            assert settings is not None
            config_dir = os.fspath((ctx.config or _default_config()).parent)
            rebuilt = rebuild(
                gateway=gateway, cleaner=cleaner, lease=lease, state=state, settings=settings,
                config_dir=config_dir, record=record, text=text,
                allow_sensitive=bool(getattr(args, "allow_sensitive", False)), now=_now(store),
            )  # fmt: skip
            # step 6. The clean checkout stays for the push once the commit is made; any refusal
            # or failure before that removes it (the cleanup retries a failed removal).
            try:
                identity = resolve_identity(settings.git, os.environ)
                sha = commit_clean(
                    gateway=gateway, state=state, record=record, built=rebuilt,
                    message=cleaned.text, identity=identity,
                )  # fmt: skip
            except CliError as error:
                if error.code != "lease_lost":
                    discard_clean(cleaner, lease, record, rebuilt.clean_id)
                raise
            # step 7: ``commit_shas`` and the push
            assert live.url is not None
            px = _push_ctx(ctx, store, lease, gateway, creds, cleaner, state)
            current = _find(store, record_id)  # the hooks' decision ids are stored on it now
            push_new(px, current, sha=sha, clean_root=rebuilt.clean_root, url=live.url)
            return _replies(ctx, store, lease, gateway, cleaner, state, record_id, live.reads)
        # steps 4 to 7 are skipped: a record without a diff has nothing to commit or push
        return _replies(ctx, store, lease, gateway, cleaner, state, record_id, live.reads)
    except CliError as error:
        _audit_refusal(ctx, record, error)
        raise


def _resume(
    ctx: Context, args: argparse.Namespace, store: Store, lease: Lease, gateway: Gateway,
    creds: Credentials, record: Record, cleaner: Cleanup, state: Any,
) -> Outcome:  # fmt: skip
    """``resume_pushing`` of a ``pushing`` record: a human actor like a fresh confirm, no
    ``pre-push`` hook and no expiry check; ``--expect`` still applies and, on a terminal without
    ``--yes``, the question is asked again (a push is outward-facing)."""
    _check_expect(args, record)
    text = read_text(state, record)  # a stored file that differs is state_unsafe
    cleaned = cleaned_message(ctx, text.message)
    if not ctx.yes:
        if not _ask(render_record(record, text, cleaned=cleaned).human):
            raise CliError("confirmation_required", "declined: nothing was changed")
    url = fetch_url(gateway, record.repo)
    px = _push_ctx(ctx, store, lease, gateway, creds, cleaner, state)
    resume_pushing(px, record, url=url)
    return _replies(ctx, store, lease, gateway, cleaner, state, record.id, None)


def _resume_replies(
    ctx: Context, args: argparse.Namespace, store: Store, lease: Lease, gateway: Gateway,
    record: Record, cleaner: Cleanup, state: Any,
) -> Outcome:  # fmt: skip
    """A ``pushed`` record: a human actor like a fresh confirm, no hook, no expiry check, no
    ``forgectl show`` (replies are allowed on a closed PR); ``--expect`` still applies and, on a
    terminal without ``--yes``, the question is asked again (a reply speaks in your name)."""
    _check_expect(args, record)
    text = read_text(state, record)  # a stored file that differs is state_unsafe
    cleaned = cleaned_message(ctx, text.message)
    if not ctx.yes:
        if not _ask(render_record(record, text, cleaned=cleaned).human, "post the replies"):
            raise CliError("confirmation_required", "declined: nothing was changed")
    return _replies(ctx, store, lease, gateway, cleaner, state, record.id, None)


def _replies(
    ctx: Context, store: Store, lease: Lease, gateway: Gateway, cleaner: Cleanup, state: Any,
    record_id: str, reads: ReplyReads | None,
) -> Outcome:  # fmt: skip
    """Steps 8 and 9 (``confirmreply``) and the human decision record of the finished confirm."""
    settings = ctx.settings
    if settings is None or ctx.audit is None:
        raise CliError("internal", "confirm ran without a config or an audit log")
    rc = RepliesCtx(
        gateway=gateway, lease=lease, state=state, audit=ctx.audit, log=ctx.log, actor=ctx.actor,
        decision_ids=ctx.decision_ids, resolve_after_confirm=settings.resolve_after_confirm,
        cleaner=cleaner,
    )  # fmt: skip
    done = run_replies(rc, record_id, reads)
    record = done.record
    inputs: dict[str, object] = {
        "pending_id": record.id, "round": record.round, "head_sha": record.head_sha,
    }  # fmt: skip
    if record.diff_sha256 is not None:
        inputs["diff_sha256"] = record.diff_sha256
    if record.commit_sha is not None:
        inputs["commit_sha"] = record.commit_sha
    try:  # the record is already done: a failed append is a warning, never the exit code
        ctx.audit.decision(
            "confirm", record.pr, {"status": "ok", "exit_code": 0}, inputs=inputs,
            decision_ids=ctx.decision_ids,
        )  # fmt: skip
    except (OSError, ValueError):
        if ctx.log is not None:
            ctx.log.warning("confirm_audit_failed", pr=record.pr, key=record.id)
        else:
            sys.stderr.write(f"warning: {record.id}: the confirm decision record was not written\n")
    doc = _result(record, ctx, dry_run=False, error=None, threads_resolved=done.threads_resolved)
    n = doc["replies_posted"]
    text = sanitize_line(f"{record.id}: confirmed, {n} reply(ies) posted") + "\n"
    return Outcome(doc, text)


def cleaned_message(ctx: Context, raw: str) -> CleanedMessage:
    """The commit-message procedure on the stored message, with the configured trailer."""
    settings = ctx.settings
    if settings is None:
        raise CliError("internal", "confirm ran without a config")
    trailer = fill_trailer(settings.git.trailer, settings.me_name())
    return sanitize_message(raw, trailer)


def _pre_push(ctx: Context, lease: Lease, gateway: Gateway, record: Record) -> None:
    """Step 3: the ``pre-push`` hooks for every record. A veto or an escalation ends the command
    with the record unchanged; the ``decision_id`` values of hooks that let it through are stored
    on the record."""
    settings = ctx.settings
    assert settings is not None
    runner = HookRunner(gateway, settings, os.environ, log=ctx.log)
    current = get_record(lease.store.conn, record.id) or record
    verdict = runner.run_pre(
        "pre-push",
        outbox.pre_push_payload(lease.store.conn, current),
        override_escalation=ctx.override_escalation,
    )
    error = verdict.error()
    if error is not None:
        raise error
    if verdict.escalated and ctx.log is not None:
        ctx.log.warning("escalation_overridden", pr=record.pr, key=record.id)
    if verdict.decision_ids:
        with lease.transaction() as conn:
            fresh = get_record(conn, record.id)
            if fresh is not None and fresh.state == "pending":
                cas_update(
                    conn, "records", "id", fresh.id, fresh.rev,
                    {"decision_ids": json.dumps(list(verdict.decision_ids))},
                    where={"state": "pending"},
                )  # fmt: skip


def _default_config() -> Any:
    from .config import default_config_path

    return default_config_path()


def _refusal_expired(record: Record) -> CliError:
    return _refusal(record, "expired")


# ---- step 2 -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Live:
    facts: PrFacts
    landed: str | None
    reads: ReplyReads
    url: str | None = None  # the push target (``fetch_url``), for a record with a diff


def _live_reads(
    ctx: Context, lease: Lease | None, gateway: Gateway, creds: Credentials, state_dir: Any,
    record: Record, *, dry_run: bool, cleaner: Cleanup,
) -> Live:  # fmt: skip
    """Step 2. Reads only, except for the three irreversible outcomes it decides under the PR's
    lease: ``closed`` (``end_record``), a late-landed push (``pushed``) and a new moved head."""
    facts = read_pr_facts(gateway, record.pr)
    if facts.state != "open":
        if not dry_run and lease is not None:
            end_record(lease, record.id, "closed", log=ctx.log, cleanup=cleaner)
        raise CliError("refused", "the PR is closed or merged", reason="pr_closed")
    if facts.is_fork:
        raise CliError(
            "refused", "the PR's head is in a fork", reason="ineligible",
            details={"reason": "fork_pr"},
        )  # fmt: skip
    landed_sha: str | None = None
    url: str | None = None
    if record.diff_sha256 is not None:
        url = fetch_url(gateway, record.repo)
        default = default_branch(gateway, state_dir, url, creds.for_url(url))
        refusal = default_branch_refusal(default, facts.head_ref, record.head_ref)
        if refusal is not None:
            raise refusal
        if facts.head_ref != record.head_ref:
            raise CliError(
                "refused", "the PR's head ref is not the recorded one", reason="remote_moved"
            )
        if facts.head_sha != record.head_sha:
            landed_sha = landed(gateway, record, facts.head_sha) if record.commit_shas else None
            if landed_sha is None:
                if not dry_run and lease is not None:
                    note_moved(lease, record.id, facts.head_sha)  # queues post-attention
                raise CliError(
                    "refused", "the PR head moved since the round", reason="remote_moved",
                    details={"head_sha": facts.head_sha},
                )  # fmt: skip
    reads = ReplyReads()
    if open_replies(record).any:
        # for Replies (#35); the comments read only for a non-review reply, the reviews read only
        # for a review reply (D-39), both here, before the first post and before the landed
        # transition commits, so that a failed read (lower_failed) leaves the record as it was and
        # the next run lands it again
        reads = read_for_replies(gateway, record)
    if landed_sha is not None and not dry_run and lease is not None:
        record_pushed(lease, ctx.log, record, landed_sha, from_state="pending", reason="landed")
    return Live(facts, landed_sha, reads, url)


# ---- dry run ----------------------------------------------------------------------------------


def _dry_run(
    ctx: Context, args: argparse.Namespace, store: Store, gateway: Gateway, creds: Credentials,
    record: Record, action: str,
) -> Outcome:  # fmt: skip
    """Steps 1 and 2 with reads only: no lease, no write, no prompt, no hook."""
    state = store.source
    if state is None:
        raise CliError("internal", "no state directory to read the stored files from")
    plan: list[str] = []
    if action == "resume_pushing":
        plan.append(
            "resume the push: read the remote head; record it pushed when our commit landed,"
            " push the kept commit when nothing did, else return the record to pending"
        )
    elif action != "full_order":
        plan.append(
            "resume at the replies: read the comments or the reviews the open replies need (once),"
            " then post the open replies"
        )
    else:
        if _expired(record, _now(store)):
            raise _refusal_expired(record)
        _check_expect(args, record)
        read_text(state, record)
        plan.append("preconditions: ok")
        cleaner = _cleaner(ctx, store, gateway)
        live = _live_reads(
            ctx, None, gateway, creds, state.path, record, dry_run=True, cleaner=cleaner
        )
        plan.append(f"live reads: ok (PR open, head {live.facts.head_sha[:12]})")
        if live.landed is not None:
            plan.append(f"a push of this record landed ({live.landed[:12]}): record pushed")
        elif record.diff_sha256 is not None:
            plan += [
                "pre-push hooks",
                "clean checkout, recomputed diff and flags check",
                "commit and push",
            ]
        n = len(record.replies)
        plan.append(f"post {n} repl{'y' if n == 1 else 'ies'}")
    text = "".join(sanitize_line(f"{record.id}: would {step}") + "\n" for step in plan)
    return Outcome(_result(record, ctx, dry_run=True, error=None), text)
