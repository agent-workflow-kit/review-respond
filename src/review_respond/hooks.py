"""Hook running and outbox delivery (docs/interface.md: Hooks; design guide section 8).

``HookRunner`` runs the commands of ``hooks.<name>`` through ``Gateway.run_hook``: ``/bin/sh -c`` in
a process group of its own that the gateway created and stops on a timeout, the payload on stdin,
the environment built here, output capped. Nothing from a comment, a reply or the agent is ever
in a command or the environment: the payload (ids, enums and counts) is the only data and it
travels on stdin.

- ``run_pre`` is for the ``pre-`` hooks, run in order. Exit 0 continues. Exit 13 escalates: the
  remaining hooks still run and, if none vetoes, the step is held. Any other outcome (another
  non-zero exit, a timeout, a flood of output, a command that cannot start) vetoes at once and
  the later hooks do not run; the hook's stderr (sanitized, cut) is the reason. A veto always
  wins, also over ``--override-escalation``, which only turns an escalation into a continue.
- ``deliver`` sends the queued post events (``outbox.py``) at least once, in order per object:
  a row is marked delivered only after every command of its hook succeeded (or an ``async`` one
  was started), a failure counts an attempt, backs the row off and holds back the later rows of the
  same object. A post hook can never fail a command: failures are logged and warned.

Environment: the tool's own environment minus every configured ``hosts.*.token_env`` variable and
every ``REVIEW_RESPOND_*`` variable, plus ``REVIEW_RESPOND_HOOK``, ``REVIEW_RESPOND_ID`` and
``REVIEW_RESPOND_OBJECT_TYPE`` (design guide section 8).
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from . import due, outbox
from .actor import check_decision_ids
from .config import Config, HookCmd
from .errors import CliError
from .gateway import Gateway, GatewayError
from .prompt import sanitize_line
from .store import Lease

MAX_REASON_CHARS: Final = 512
BATCH: Final = 100
BACKOFF_BASE_SECONDS: Final = 60.0
BACKOFF_MAX_SECONDS: Final = 3600.0
ESCALATE_EXIT: Final = 13
DECISION_KEY: Final = "decision_id"


class _Log(Protocol):
    def emit(self, event: str, fields: Mapping[str, object], *, level: str = ...) -> bool: ...
    def warning(
        self, code: str, *, key: str | None = ..., pr: str | None = ..., round: str | None = ...,
        level: str = ...,
    ) -> bool: ...  # fmt: skip


def hook_env(
    environ: Mapping[str, str],
    token_envs: set[str],
    *,
    hook: str,
    object_id: str,
    object_type: str,
) -> dict[str, str]:
    """The environment of one hook run (see the module doc)."""
    env = {
        k: v
        for k, v in environ.items()
        if k not in token_envs and not k.startswith("REVIEW_RESPOND_")
    }
    env["REVIEW_RESPOND_HOOK"] = hook
    env["REVIEW_RESPOND_ID"] = object_id
    env["REVIEW_RESPOND_OBJECT_TYPE"] = object_type
    return env


def _decisions(stdout: str) -> list[str]:
    """``decision_id`` of a hook's stdout (a JSON object; a string or a list of strings). Anything
    else, or an id that does not fit the grammar, is ignored."""
    if not stdout.strip():
        return []
    try:
        doc = json.loads(stdout)
    except (ValueError, RecursionError):
        return []
    if not isinstance(doc, dict):
        return []
    value = doc.get(DECISION_KEY)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    items: list[Any] = (
        [value] if isinstance(value, str) else value if isinstance(value, list) else []
    )  # pyright: ignore[reportUnknownVariableType]
    try:
        return check_decision_ids([i for i in items if isinstance(i, str)])
    except CliError:
        return []


@dataclass(frozen=True)
class PreResult:
    """``verdict``: ``continue``, ``escalate`` (held) or ``veto``. ``escalated`` is true when any
    hook exited 13 (also when ``--override-escalation`` turned the verdict into ``continue``)."""

    verdict: str
    decision_ids: tuple[str, ...] = ()
    reason: str | None = None
    escalated: bool = False

    @property
    def proceeds(self) -> bool:
        return self.verdict == "continue"

    def error(self) -> CliError | None:
        """The ``vetoed`` (exit 11) or ``escalated`` (exit 13) error of a verdict that stops."""
        if self.verdict == "veto":
            why = f": {self.reason}" if self.reason else ""
            return CliError("vetoed", f"a hook vetoed{why}", details=self._details())
        if self.verdict == "escalate":
            return CliError(
                "escalated",
                "a hook escalated: a human reruns with --override-escalation",
                details=self._details(),
            )
        return None

    def _details(self) -> dict[str, Any]:
        return {"decision_ids": list(self.decision_ids)} if self.decision_ids else {}


@dataclass
class Delivery:
    delivered: int = 0
    failed: int = 0
    held: int = 0
    events: list[str] = field(default_factory=lambda: [])


class HookRunner:
    def __init__(
        self,
        gateway: Gateway,
        settings: Config,
        environ: Mapping[str, str],
        *,
        log: _Log | None = None,
    ) -> None:
        self.gateway = gateway
        self.settings = settings
        self.environ = dict(environ)
        self.log = log
        self._tokens = {c.token_env for c in settings.hosts.values() if c.token_env}

    def commands(self, hook: str) -> list[HookCmd]:
        hooks = self.settings.hooks
        by_name = {
            "pre-round": hooks.pre_round,
            "pre-push": hooks.pre_push,
            "post-pending": hooks.post_pending,
            "post-attention": hooks.post_attention,
            "post-confirm": hooks.post_confirm,
        }
        return list(by_name[hook])

    # -- one command ------------------------------------------------------------------------

    def _env(self, hook: str, object_id: str, object_type: str) -> dict[str, str]:
        return hook_env(
            self.environ, self._tokens, hook=hook, object_id=object_id, object_type=object_type
        )

    def _emit(
        self,
        hook: str,
        object_id: str,
        code: int | None,
        timed_out: bool,
        started: float,
        **more: object,
    ) -> None:
        if self.log is None:
            return
        fields: dict[str, object] = {
            "hook": hook,
            "exit_code": code,
            "timed_out": timed_out,
            "object_id": object_id,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        fields.update(more)
        self.log.emit("hook_result", fields, level="info" if code == 0 else "warn")

    # -- pre hooks --------------------------------------------------------------------------

    def run_pre(
        self,
        hook: str,
        payload: Mapping[str, Any],
        *,
        override_escalation: bool = False,
    ) -> PreResult:
        object_id, object_type = str(payload["object_id"]), str(payload["object_type"])
        text = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        env = self._env(hook, object_id, object_type)
        escalated = False
        decisions: list[str] = []
        for cmd in self.commands(hook):
            started = time.monotonic()
            try:
                result = self.gateway.run_hook(
                    cmd.cmd, text, env=env, timeout=cmd.timeout_ms / 1000
                )
            except GatewayError as exc:  # cannot start: a pre hook that did not run vetoes
                self._emit(hook, object_id, None, False, started, vetoed=True)
                return PreResult("veto", tuple(decisions), f"cannot run: {type(exc).__name__}")
            found = _decisions(result.stdout)
            decisions += [d for d in found if d not in decisions]
            code = result.returncode
            if result.ok:
                self._emit(hook, object_id, 0, False, started, decision_ids=found)
                continue
            if code == ESCALATE_EXIT and not result.timed_out and not result.overflow:
                escalated = True
                self._emit(hook, object_id, code, False, started, decision_ids=found)
                continue
            self._emit(
                hook, object_id, code, result.timed_out, started, vetoed=True, decision_ids=found
            )
            why = (
                "timed out"
                if result.timed_out
                else "printed too much"
                if result.overflow
                else sanitize_line(result.stderr.strip())[:MAX_REASON_CHARS] or f"exit {code}"
            )
            return PreResult("veto", tuple(decisions), why, escalated)
        if escalated and not override_escalation:
            return PreResult("escalate", tuple(decisions), None, True)
        return PreResult("continue", tuple(decisions), None, escalated)

    # -- post hooks -------------------------------------------------------------------------

    def _send(self, cmd: HookCmd, row: Mapping[str, Any]) -> bool:
        """Run one command for one outbox row; True when it counts as delivered."""
        hook, object_id, object_type = row["hook"], row["object_id"], row["object_type"]
        env = self._env(hook, object_id, object_type)
        started = time.monotonic()
        try:
            if cmd.async_:
                self.gateway.start_hook_detached(
                    cmd.cmd, row["payload"], env=env, timeout=cmd.timeout_ms / 1000
                )
                self._emit(hook, object_id, None, False, started, **{"async": True})
                return True
            result = self.gateway.run_hook(
                cmd.cmd, row["payload"], env=env, timeout=cmd.timeout_ms / 1000
            )
        except GatewayError:
            self._emit(hook, object_id, None, False, started)
            return False
        self._emit(hook, object_id, result.returncode, result.timed_out, started)
        return result.ok

    def deliver(self, lease: Lease, *, now: float) -> Delivery:
        """Deliver the queued events (under the ``pass`` lease: one deliverer at a time)."""
        report = Delivery()
        conn = lease.store.conn
        rows = conn.execute(
            "SELECT seq, event_id, hook, object_type, object_id, payload, attempts, next_attempt_at"
            " FROM outbox WHERE delivered_at IS NULL ORDER BY seq LIMIT ?",
            (BATCH,),
        ).fetchall()
        held: set[str] = set()  # objects with an earlier event that is not delivered
        for seq, event_id, hook, object_type, object_id, payload, attempts, due_at in rows:
            if object_id in held or due_at > now:
                held.add(object_id)
                report.held += 1
                continue
            lease.renew()
            row = {"hook": hook, "object_type": object_type, "object_id": object_id,
                   "payload": payload}  # fmt: skip
            commands = self.commands(hook)
            ok = True
            for cmd in commands:  # every command runs; one failure makes the row a retry
                ok = self._send(cmd, row) and ok
            if ok:
                self._mark(lease, seq, delivered=now)
                report.delivered += 1
                report.events.append(event_id)
                continue
            backoff = min(BACKOFF_BASE_SECONDS * 2**attempts, BACKOFF_MAX_SECONDS)
            self._mark(lease, seq, failed_at=now, next_at=now + backoff)
            held.add(object_id)
            report.failed += 1
            if self.log is not None:
                self.log.warning("hook_failed", key=event_id)
        return report

    @staticmethod
    def _mark(
        lease: Lease,
        seq: int,
        *,
        delivered: float | None = None,
        failed_at: float | None = None,
        next_at: float | None = None,
    ) -> None:
        with lease.transaction() as conn:
            _update(conn, seq, delivered, failed_at, next_at)


def _update(
    conn: sqlite3.Connection,
    seq: int,
    delivered: float | None,
    failed_at: float | None,
    next_at: float | None,
) -> None:
    if delivered is not None:
        conn.execute(
            "UPDATE outbox SET delivered_at = ?, attempts = attempts + 1, last_attempt_at = ?"
            " WHERE seq = ? AND delivered_at IS NULL",
            (delivered, delivered, seq),
        )
    else:
        conn.execute(
            "UPDATE outbox SET attempts = attempts + 1, last_attempt_at = ?, next_attempt_at = ?"
            " WHERE seq = ? AND delivered_at IS NULL",
            (failed_at, next_at, seq),
        )


def apply_verdict(conn: sqlite3.Connection, pr: str, verdict: PreResult, *, now: float) -> bool:
    """A ``pre-round`` veto or escalation, in the caller's transaction: the PR gets block
    ``hook_vetoed`` or ``hook_escalated`` when it has no block (an existing block stays), and a
    new ``hook_escalated`` block queues ``post-attention`` ``escalated`` (cause ``hook``). True
    when this call set the block. The block's comment set is the PR's eligible unhandled
    comments, so a new or edited one clears ``hook_vetoed``."""
    if verdict.verdict not in ("veto", "escalate"):
        raise ValueError("only a veto or an escalation blocks")
    reason = "hook_vetoed" if verdict.verdict == "veto" else "hook_escalated"
    new = due.set_block_in(conn, pr, reason, due.eligible_ids(conn, pr), now=now)
    if new and reason == "hook_escalated":
        outbox.queue_attention(
            conn, object_type="pr", object_id=pr, reason="escalated",
            details={"cause": "hook"}, now=now,
        )  # fmt: skip
    return new
