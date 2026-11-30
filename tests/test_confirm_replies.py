"""``confirm`` steps 8 and 9 (docs/interface.md: Confirm order, Replies, Record) through the CLI
entry with the strict sibling fakes: the skip rules, the exit-to-status table, the dedupe key, the
intent written before a post, the finish transaction and the optional thread resolve. No call
reaches a real forge: ``pr-comment`` and ``forgectl`` are the scripted fakes of ``tests/fakebin``."""

# ruff: noqa: F811
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from review_respond import confirm as confirm_mod
from review_respond import confirmreply, deps
from review_respond.errors import CliError
from review_respond.handled import body_digest
from tests.harness import builders
from tests.harness.plugin import World
from tests.test_check import PR7, agent_spawn, sql, write_config  # noqa: F401  (autouse)
from tests.test_confirm import (  # noqa: F401  (the autouse fixtures)
    HUMAN,
    _no_cleanup,
    _short_wait,
    arm,
    confirm,
    fc,
    rec,
    script_comments,
    script_pr,
)
from tests.test_record_commands import C2, audit_lines, log_lines, set_state
from tests.test_rounds_cli import C1, Harness, config, seeded, state  # noqa: F401

class Crash(BaseException):
    """A process dying mid-call (not an Exception: nothing catches it on the way up)."""


BODY1 = "Reply one."
BODY2 = "Reply two."
BODIES = {C1: "Rename.", C2: "Rename too."}


def key_of(rid: str, comment_id: str) -> str:
    return f"respond:{rid}:{hashlib.sha256(comment_id.encode()).hexdigest()[:20]}"


def deliver(world: World, bodies: dict[str, str] | None = None) -> None:
    """What the round delivered: the comment rows hold the hash of the bodies the fakes serve."""
    for cid, body in (bodies or BODIES).items():
        digest = body_digest(body)
        sql(
            world,
            "UPDATE comments SET delivered_sha256 = ?, handled_sha256 = ?"
            " WHERE pr = ? AND comment_id = ?",
            digest, digest, PR7, cid,
        )  # fmt: skip


def reply_doc(to: str, key: str, *, threaded: bool = True, already: bool = False) -> dict[str, Any]:
    return {
        "pr": PR7, "action": "reply", "dry_run": False, "dedupe_key": key, "head_sha": "e" * 40,
        "base_ref": "main", "mentions_neutralized": [], "plan_sha256": "0" * 64,
        "ids": ["gh:rc:new1"], "thread_ids": [], "review_id": None, "already_posted": already,
        "follow_up_done": False, "neutralized_lines": 0, "markers_removed": 0, "warnings": [],
        "to": to, "threaded": threaded, "plan": None,
    }  # fmt: skip


def script_reply(
    world: World, rid: str, to: str, *, exit: int = 0, error: dict[str, Any] | None = None,
    times: int | None = 1, **kw: Any,
) -> None:  # fmt: skip
    match = {"positionals": {"pr": PR7}, "flags": {"--to": to}}
    if exit == 0:
        doc = reply_doc(to, key_of(rid, to), **kw)
    else:
        doc = {"error": {"code": "upstream_error", "message": "m", **(error or {})}}
    world.fakes.script("pr-comment", "reply", json=doc, exit=exit, match=match, times=times)


def script_resolve(world: World, threads: list[str], *, exit: int = 0) -> None:
    doc: Any = {
        "pr": PR7, "action": "resolve", "dry_run": False,
        "threads": [
            {"thread_id": t, "resolved": True, "changed": True, "error": None} for t in threads
        ],
    }  # fmt: skip
    if exit:
        doc = {"error": {"code": "upstream_error", "message": "m"}}
    world.fakes.script("pr-comment", "resolve", json=doc, exit=exit, schema=False if exit else None)


def reads(world: World) -> None:
    script_pr(world)
    script_comments(world)


def posts(world: World) -> list[Any]:
    return fc(world, "pr-comment", "reply")


def statuses(h: Harness, rid: str) -> list[tuple[str, str | None, bool | None]]:
    return [(r.status, r.status_reason, r.threaded) for r in rec(h, rid).replies]


# ---- the happy path -----------------------------------------------------------------------


def test_a_record_without_a_diff_posts_every_reply_and_finishes_done(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    _no_cleanup: list[str],
) -> None:  # fmt: skip
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2, threaded=False)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN, "--decision-id", "d-1")
    assert code == 0, doc
    assert doc["state"] == "done" and doc["pushed"] is False and doc["commit_sha"] is None
    assert doc["replies_posted"] == 2 and doc["replies_skipped"] == 0
    assert doc["threads_resolved"] == 0 and doc["decision_ids"] == ["d-1"]
    assert [(r["status"], r["threaded"]) for r in doc["replies"]] == [
        ("posted", True), ("posted", False)
    ]  # fmt: skip
    first, second = posts(world)
    assert first.argv == [
        "reply", PR7, "--to", C1, "--body-file", "-", "--dedupe-key", key_of(rid, C1), "--yes",
        "--actor", "human:tester", "--decision-id", "d-1", "--json",
    ]  # fmt: skip
    assert first.stdin == BODY1 and second.stdin == BODY2
    assert second.flags["--dedupe-key"] == key_of(rid, C2)
    assert len(fc(world, "forgectl", "comments")) == 1
    got = rec(seeded, rid)
    assert got.state == "done" and got.ended_at is not None
    assert statuses(seeded, rid) == [("posted", None, True), ("posted", None, False)]
    assert sql(world, "SELECT state FROM rounds WHERE id = ?", got.round) == [("confirmed",)]
    assert sql(world, "SELECT hook FROM outbox WHERE hook = 'post-confirm'") == [("post-confirm",)]
    assert _no_cleanup == [PR7]  # Cleanup after the finish
    assert fc(world, "wtctl") == []  # steps 4 to 7 skipped


def test_the_record_goes_pending_to_pushed_to_done_and_the_log_says_so(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    moves = [(e["from"], e["to"]) for e in log_lines(world) if e["event"] == "pending_state"]
    assert moves == [("pending", "pushed"), ("pushed", "done")]


def test_every_post_has_an_attempted_and_an_outcome_audit_record(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    assert confirm(capsys, rid, config, *HUMAN, "--decision-id", "d-9")[0] == 0
    lines = [a for a in audit_lines(world) if a["action"] == "reply"]
    assert [a["phase"] for a in lines] == ["attempted", "outcome", "attempted", "outcome"]
    assert lines[0]["attempt_id"] == lines[1]["attempt_id"] != lines[2]["attempt_id"]
    assert lines[0]["inputs"]["comment_id"] == C1 and lines[0]["inputs"]["pending_id"] == rid
    assert lines[1]["result"]["status"] == "ok" and lines[0]["decision_id"] == "d-9"
    decisions = [a for a in audit_lines(world) if a["action"] == "confirm"]
    assert [a["result"]["status"] for a in decisions] == ["ok"]


def _replies(body: str) -> tuple[Any, ...]:
    from review_respond.artifact import Reply

    return (Reply(C1, body), Reply(C2, BODY2))


def test_a_reply_body_with_invisible_characters_is_posted_as_the_human_saw_it(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    body = "Done​, see @someone `x`\ttab\nline"
    rid = arm(world, seeded, diff=False, replies=_replies(body))
    deliver(world)
    reads(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    first, _ = posts(world)
    assert first.stdin == "Done<U+200B>, see @someone `x`\ttab\nline"  # the sanitizer's view
    assert all(body not in " ".join(c.argv) for c in posts(world))
    assert all(BODY2 not in str(c.env) for c in posts(world))


def test_a_stored_body_the_artifact_rules_refuse_posts_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False, replies=_replies("bell \x07 here"))
    deliver(world)
    reads(world)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "state_unsafe"
    assert posts(world) == [] and rec(seeded, rid).state == "pushed"


# ---- skip rules -----------------------------------------------------------------------------


def test_skip_rules_in_order(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    script_pr(world)
    script_comments(
        world,
        [builders.thread("gh:rt:t1", [builders.comment(C1, "Rename.")], resolved=True)],
    )  # t1 resolved; C2 absent from a complete read
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and posts(world) == []
    assert statuses(seeded, rid) == [
        ("skipped", "thread_resolved", None), ("skipped", "comment_deleted", None)
    ]  # fmt: skip
    assert doc["replies_skipped"] == 2 and doc["replies_posted"] == 0
    assert doc["state"] == "done"


def test_an_edited_comment_is_skipped_and_stays_for_the_handled_set_to_reopen(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    script_pr(world)
    script_comments(
        world,
        [
            builders.thread("gh:rt:t1", [builders.comment(C1, "Rename, edited.")]),
            builders.thread("gh:rt:t2", [builders.comment(C2, "Rename too.")]),
        ],
    )
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0
    assert statuses(seeded, rid) == [("skipped", "comment_edited", None), ("posted", None, True)]
    assert [c.flags["--to"] for c in posts(world)] == [C2]
    # the comment row is untouched: the next read sees a body that differs from `handled_sha256`
    # and, with no open record, makes the comment unhandled again (Handled set)
    (row,) = sql(world, "SELECT state, handled_sha256 FROM comments WHERE comment_id = ?", C1)
    assert row == ("handled", body_digest("Rename."))


def test_a_resolved_thread_wins_over_an_edit(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    script_pr(world)
    script_comments(
        world,
        [
            builders.thread("gh:rt:t1", [builders.comment(C1, "edited")], resolved=True),
            builders.thread("gh:rt:t2", [builders.comment(C2, "Rename too.")]),
        ],
    )
    script_reply(world, rid, C2)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    assert statuses(seeded, rid)[0] == ("skipped", "thread_resolved", None)


def test_an_incomplete_read_leaves_an_absent_comment_pending_and_exits_12(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    script_pr(world)
    script_comments(
        world,
        [builders.thread("gh:rt:t1", [builders.comment(C1, "Rename.")])],
        complete=False,
    )  # C2 is absent from an incomplete read
    script_reply(world, rid, C1)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert doc["state"] == "pushed"
    assert statuses(seeded, rid) == [("posted", None, True), ("pending", None, None)]
    assert [c.flags["--to"] for c in posts(world)] == [C1]  # the rest went on


def test_a_failed_comments_read_exits_12_and_changes_no_status(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    script_pr(world)
    world.fakes.script(
        "forgectl", "comments", json=builders.error_envelope("network_error", "down"), exit=12,
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert posts(world) == []
    assert statuses(seeded, rid) == [("pending", None, None)] * 2


# ---- the exit-to-status table -----------------------------------------------------------------

NOT_FOUND_TO = {"code": "not_found", "details": {"what": "to", "id": C1}}
CASES = [
    (10, NOT_FOUND_TO, ("skipped", "comment_deleted"), False),
    (10, {"code": "not_found", "details": {"what": "pr", "id": "x"}}, ("failed", "host_error"),
     False),
    (10, {"code": "not_found"}, ("failed", "host_error"), False),
    (11, {"code": "vetoed"}, ("failed", "vetoed"), False),
    (13, {"code": "escalated"}, ("failed", "escalated"), False),
    (12, {"code": "outcome_unknown", "retry": "same_command", "landed": None},
     ("unknown", None), True),
    (12, {"code": "network_error", "retry": "same_command", "landed": False},
     ("unknown", None), True),
    (12, {"code": "host_rejected", "retry": "new_key", "landed": False},
     ("failed", "host_error"), False),
    (12, {"code": "host_rejected", "retry": "none", "landed": True}, ("failed", "host_error"),
     False),
    (20, {"code": "refused", "reason": "pr_closed"}, ("failed", "host_error"), False),
    (2, {"code": "usage"}, ("failed", "host_error"), False),
    (12, {"code": "internal"}, ("unknown", None), True),  # no `retry`: nothing is assumed
    (1, {"code": "internal"}, ("unknown", None), True),  # an exit the table does not know
]  # fmt: skip


@pytest.mark.parametrize(("exit_code", "error", "expected", "stops"), CASES)
def test_the_exit_of_pr_comment_maps_to_the_reply_status(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    exit_code: int, error: dict[str, Any], expected: tuple[str, str | None], stops: bool,
) -> None:  # fmt: skip
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    world.fakes.script(
        "pr-comment", "reply", json={"error": {"message": "m", **error}}, exit=exit_code,
        match={"flags": {"--to": C1}}, schema=False,
    )  # fmt: skip
    if not stops:
        script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    first = statuses(seeded, rid)[0]
    assert first[:2] == expected
    if stops:
        assert code == 12 and doc["error"]["code"] == "outcome_unknown"
        assert [c.flags["--to"] for c in posts(world)] == [C1]  # no reply after an unknown
        assert statuses(seeded, rid)[1][0] == "pending" and doc["state"] == "pushed"
    elif expected[0] == "skipped":
        assert code == 0 and doc["state"] == "done"
    else:
        assert code == 12 and doc["error"]["code"] == "reply_failed"
        assert [c.flags["--to"] for c in posts(world)] == [C1, C2]  # the next one went on
        assert statuses(seeded, rid)[1][0] == "posted"
        assert doc["state"] == "pushed"


def test_failed_replies_queue_one_reply_failed_attention_and_a_rerun_completes(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    for cid in (C1, C2):
        world.fakes.script(
            "pr-comment", "reply", json={"error": {"code": "vetoed", "message": "m"}}, exit=11,
            match={"flags": {"--to": cid}},
        )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "reply_failed"
    assert [r["status"] for r in doc["replies"]] == ["failed", "failed"]
    rows = sql(world, "SELECT object_id, payload FROM outbox WHERE reason = 'reply_failed'")
    assert len(rows) == 1 and rows[0][0] == rid and '"comment_count":2' in rows[0][1]
    # the rerun resumes a pushed record: the comments only, the same keys
    script_comments(world)
    script_reply(world, rid, C1, already=True)
    script_reply(world, rid, C2, already=True)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["state"] == "done"
    keys = [c.flags["--dedupe-key"] for c in posts(world)]
    assert keys == [key_of(rid, C1), key_of(rid, C2)] * 2


def test_unknown_outcome_leaves_the_record_pushed_and_a_rerun_uses_the_same_key(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    world.fakes.script(
        "pr-comment", "reply", exit=12, match={"flags": {"--to": C1}},
        json={"error": {"code": "outcome_unknown", "message": "m", "retry": "same_command",
                        "landed": None}},
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "outcome_unknown"
    assert rec(seeded, rid).state == "pushed"
    assert sql(world, "SELECT count(*) FROM outbox WHERE reason = 'reply_failed'") == [(0,)]
    script_comments(world)
    script_reply(world, rid, C1, already=True)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["state"] == "done"
    assert posts(world)[1].flags["--dedupe-key"] == key_of(rid, C1)


def test_a_malformed_success_answer_is_unknown_not_posted(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    bad = reply_doc(C1, key_of(rid, C1))
    bad["dry_run"] = True  # a dry run posted nothing: never taken as posted
    world.fakes.script(
        "pr-comment", "reply", json=bad, match={"flags": {"--to": C1}}, schema=False
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "outcome_unknown"
    assert statuses(seeded, rid)[0][0] == "unknown"


# ---- idempotency and the intent ------------------------------------------------------------


def test_the_intent_is_written_before_the_post_so_a_crash_after_it_never_double_posts(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    script_reply(world, rid, C1)

    seen: list[str] = []
    real = confirmreply._store_outcome

    def crash(*args: Any, **kw: Any) -> None:
        seen.append(statuses(seeded, rid)[0][0])  # what the row says while the answer is lost
        raise Crash

    monkeypatch.setattr(confirmreply, "_store_outcome", crash)
    with pytest.raises(Crash):
        confirm(capsys, rid, config, *HUMAN)
    assert seen == ["unknown"] and len(posts(world)) == 1
    monkeypatch.setattr(confirmreply, "_store_outcome", real)
    # the next confirm posts again with the SAME key; the forge answers already_posted
    script_comments(world)
    script_reply(world, rid, C1, already=True)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["state"] == "done"
    assert [c.flags["--dedupe-key"] for c in posts(world)][:2] == [key_of(rid, C1)] * 2


def test_a_failed_attempt_audit_append_sends_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from review_respond.audit import AuditLog

    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)

    def refuse(self: Any, *a: Any, **kw: Any) -> str:
        raise ValueError("audit refused")

    monkeypatch.setattr(AuditLog, "attempted", refuse)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 1 and doc["error"]["code"] == "internal"
    assert posts(world) == [] and statuses(seeded, rid)[0][0] == "pending"


def test_the_stored_dedupe_key_is_checked_before_it_is_sent(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    sql(world, "UPDATE record_replies SET dedupe_key = 'respond:rp-aaaaaaaa:0' WHERE position = 0")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "state_unsafe" and posts(world) == []


def test_a_lost_lease_stops_before_the_next_post(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from review_respond.store import Lease

    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    script_reply(world, rid, C1)
    real_post = confirmreply._post

    def post_then_lose(*args: Any, **kw: Any) -> Any:
        out = real_post(*args, **kw)
        monkeypatch.setattr(Lease, "lost", property(lambda self: True))
        return out

    monkeypatch.setattr(confirmreply, "_post", post_then_lose)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 1 and doc["error"]["code"] in ("lease_lost", "internal")
    assert [c.flags["--to"] for c in posts(world)] == [C1]


# ---- resume, closed PRs, drop-reply ------------------------------------------------------


def test_a_pushed_record_resumes_at_replies_without_show_and_on_a_closed_pr(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded)
    sql(world, "UPDATE records SET commit_shas = ?, commit_sha = ? WHERE id = ?",
        f'["{"1" * 40}"]', "1" * 40, rid)  # fmt: skip
    set_state(world, rid, "pushed")
    deliver(world)
    script_comments(world)  # no `forgectl show` is scripted: a call would be a violation
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0, doc
    assert doc["state"] == "done" and doc["pushed"] is True and doc["commit_sha"] == "1" * 40
    assert fc(world, "forgectl", "show") == [] and len(fc(world, "forgectl", "comments")) == 1
    assert fc(world, "wtctl") == [] and fc(world, "git") == []
    assert sql(world, "SELECT state FROM rounds WHERE id = ?", rec(seeded, rid).round) == [
        ("confirmed",)
    ]


def test_a_resume_retries_failed_and_unknown_replies_and_skips_settled_ones(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    set_state(world, rid, "pushed")
    deliver(world)
    sql(world, "UPDATE record_replies SET status = 'posted', threaded = 1 WHERE position = 0")
    sql(world, "UPDATE record_replies SET status = 'unknown' WHERE position = 1")
    script_comments(world)
    script_reply(world, rid, C2, already=True)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["replies_posted"] == 2
    assert [c.flags["--to"] for c in posts(world)] == [C2]


def test_a_dropped_reply_is_not_posted_and_the_rest_finishes_the_record(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    set_state(world, rid, "pushed")
    deliver(world)
    sql(world, "UPDATE record_replies SET status = 'dropped' WHERE position = 0")
    script_comments(world)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["state"] == "done"
    assert [c.flags["--to"] for c in posts(world)] == [C2]
    assert statuses(seeded, rid)[0][0] == "dropped"


def test_a_pushed_record_with_nothing_open_finishes_without_reading_comments(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    set_state(world, rid, "pushed")
    sql(world, "UPDATE record_replies SET status = 'posted', threaded = 1")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["state"] == "done"
    assert fc(world, "forgectl") == [] and posts(world) == []


def test_an_automatic_actor_cannot_resume_replies(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    set_state(world, rid, "pushed")
    code, doc, _ = confirm(capsys, rid, config, "--actor", "auto:bot")
    assert code == 13 and doc["error"]["code"] == "confirmation_required"
    assert fc(world, "pr-comment") == []


def test_dry_run_of_a_pushed_record_plans_the_replies_and_posts_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    set_state(world, rid, "pushed")
    code, doc, err = confirm(capsys, rid, config, "--dry-run", "--actor", "human:tester")
    assert code == 0 and doc["dry_run"] is True and doc["state"] == "pushed"
    assert fc(world, "pr-comment") == [] and "#35" not in err


def test_confirm_requires_pr_comment_among_the_siblings(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = arm(world, seeded, diff=False)
    wanted: list[tuple[str, ...]] = []

    def record_require(gateway: Any, *tools: str) -> None:
        wanted.append(tools)
        raise CliError("tool_missing", "stop here")

    monkeypatch.setattr(deps, "require", record_require)
    confirm(capsys, rid, config, *HUMAN)
    assert wanted and "pr-comment" in wanted[0]


# ---- resolve_after_confirm -----------------------------------------------------------------


@pytest.fixture
def resolving(world: World, seeded: Harness) -> Path:  # after `seeded` rewrote the config
    return write_config(world, resolve_after_confirm=True)


def test_resolve_after_confirm_resolves_the_threads_of_posted_replies_only(
    world: World, capsys: pytest.CaptureFixture[str], resolving: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    script_pr(world)
    script_comments(
        world,
        [
            builders.thread("gh:rt:t1", [builders.comment(C1, "Rename.")]),
            builders.thread("gh:rt:t2", [builders.comment(C2, "Rename too.")], resolvable=False),
        ],
    )
    script_reply(world, rid, C1)
    script_reply(world, rid, C2, threaded=False)
    script_resolve(world, ["gh:rt:t1"])
    code, doc, _ = confirm(capsys, rid, resolving, *HUMAN)
    assert code == 0 and doc["state"] == "done" and doc["threads_resolved"] == 1
    (call,) = fc(world, "pr-comment", "resolve")
    assert call.argv == [
        "resolve", PR7, "--thread", "gh:rt:t1", "--yes", "--actor", "human:tester", "--json"
    ]  # fmt: skip
    kinds = [(a["action"], a["phase"]) for a in audit_lines(world) if a["action"] == "resolve"]
    assert kinds == [("resolve", "attempted"), ("resolve", "outcome")]


def test_a_failed_resolve_is_only_a_warning(
    world: World, capsys: pytest.CaptureFixture[str], resolving: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    script_resolve(world, ["gh:rt:t1", "gh:rt:t2"], exit=12)
    code, doc, _ = confirm(capsys, rid, resolving, *HUMAN)
    assert code == 0 and doc["state"] == "done" and doc["threads_resolved"] == 0
    warns = [e for e in log_lines(world) if e["event"] == "warning"]
    assert [w["code"] for w in warns] == ["resolve_failed"]


def test_without_the_option_nothing_is_resolved(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    reads(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    assert fc(world, "pr-comment", "resolve") == []


# ---- the steps around it ------------------------------------------------------------------


def test_a_record_without_a_diff_skips_steps_4_to_7(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False, throwaway=False)
    deliver(world)
    reads(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0
    assert fc(world, "wtctl") == [] and fc(world, "git") == []
    assert rec(seeded, rid).commit_shas == () and rec(seeded, rid).commit_sha is None


def test_confirm_module_has_no_seam_left() -> None:
    text = Path(confirm_mod.__file__).read_text()
    assert "TODO(#35)" not in text and "needs replies" not in text
