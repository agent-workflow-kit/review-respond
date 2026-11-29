"""`reject`, `edit` and `drop-reply` (docs/interface.md: reject, edit, drop-reply, Record, Reject,
expiry and closed PRs), through the CLI entry against a record made the way the job makes it."""

# ruff: noqa: F811
from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from review_respond import recordcmd
from review_respond.artifact import MAX_COMMIT_MESSAGE_BYTES, Artifact, Reply
from review_respond.cli import main
from review_respond.pending import (
    content_hash,
    get_record,
    insert_record,
    new_record_id,
    store_files,
)
from tests.harness import schemas
from tests.harness.plugin import World
from tests.test_check import (
    PR7,
    agent_spawn,  # noqa: F401  (autouse)
    run,
    sql,
    valid,
)
from tests.test_pending import DIFF, stored_diff
from tests.test_rounds_cli import C1, HEAD, Harness, config, seeded, state  # noqa: F401

C2 = "gh:rc:c2"
HUMAN = ("--actor", "human:tester")


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recordcmd, "PR_LEASE_WAIT", 0.0)


def seed(world: World, h: Harness, *, diff: bool = True) -> str:
    """A pending record of PR7 with a reply to each of C1 and C2; the PR lease is given back."""
    sql(world, "UPDATE comments SET eligible = 1, state = 'unhandled' WHERE comment_id = ?", C2)
    rid = h.rounds.create(PR7).id
    h.rounds.start(rid, (C1, C2), head_sha=HEAD)
    art = Artifact(
        skill_marker="m",
        replies=(Reply(C1, "Reply one."), Reply(C2, "Reply two.")),
        changed_files=("src/app.py",) if diff else (),
        deleted_files=(),
        commit_message="Rename x",
    )
    stored = stored_diff(DIFF if diff else b"")
    record_id = new_record_id()
    assert h.store.source is not None
    files = store_files(h.store.source, record_id, stored, art)
    h.rounds.to_pending(
        rid,
        extra=lambda conn, row: insert_record(
            conn, record_id=record_id, round_id=rid, repo="h/org/repo", artifact=art,
            stored=stored, files=files, delivered=row.comment_ids, ttl_seconds=3600.0,
            now=1_700_000_000.0,
        ),
    )  # fmt: skip
    h.lease.release()
    return record_id


def rec(h: Harness, record_id: str) -> Any:
    found = get_record(h.store.conn, record_id)
    assert found is not None
    return found


def set_state(world: World, record_id: str, state: str) -> None:
    if state == "done":
        sql(world, "UPDATE records SET state = 'pushed' WHERE id = ?", record_id)
    if state in ("rejected", "expired", "closed", "done"):
        sql(world, "UPDATE records SET state = ?, ended_at = 5 WHERE id = ?", state, record_id)
        to = {"done": "confirmed"}.get(state, state)
        sql(world, "UPDATE rounds SET state = ?, ended_at = 5 WHERE pr = ?", to, PR7)
    else:
        sql(world, "UPDATE records SET state = ? WHERE id = ?", state, record_id)


def comment_states(world: World) -> dict[str, str]:
    rows = sql(world, "SELECT comment_id, state FROM comments WHERE pr = ?", PR7)
    return {r[0]: r[1] for r in rows}


def files(tmp_path: Path, name: str, data: bytes | str) -> str:
    path = tmp_path / name
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return str(path)


def audit_lines(world: World) -> list[dict[str, Any]]:
    path = Path(world.env["XDG_STATE_HOME"]) / "review-respond" / "audit.jsonl"
    found = [json.loads(x) for x in path.read_text().splitlines() if x] if path.exists() else []
    for item in found:
        schemas.validate("review-respond/audit.json", item)
    return found


def log_lines(world: World) -> list[dict[str, Any]]:
    path = Path(world.env["XDG_STATE_HOME"]) / "review-respond" / "log.jsonl"
    found = [json.loads(x) for x in path.read_text().splitlines() if x] if path.exists() else []
    for item in found:
        schemas.validate("review-respond/log.json", item)
    return found


# ---- reject -----------------------------------------------------------------------------------


def test_reject_ends_the_record_and_the_round_and_leaves_the_comments_handled(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    code, doc, _ = run(capsys, "reject", rid, config=config)
    assert code == 0
    valid("reject", doc)
    assert doc == {
        "dry_run": False, "pending_id": rid, "state": "rejected", "redo": False,
        "comments_unhandled": 0, "noop": False,
    }  # fmt: skip
    got = rec(seeded, rid)
    assert got.state == "rejected" and got.ended_at is not None and got.redone_at is None
    assert sql(world, "SELECT state FROM rounds WHERE pr = ?", PR7) == [("rejected",)]
    assert comment_states(world)[C1] == "handled"
    (entry,) = [a for a in audit_lines(world) if a["action"] == "reject"]
    assert entry["result"]["status"] == "ok" and entry["inputs"]["pending_id"] == rid
    moves = [e for e in log_lines(world) if e["event"] == "pending_state"]
    assert [(e["from"], e["to"]) for e in moves] == [("pending", "rejected")]


def test_reject_runs_the_cleanup_for_its_pr_once_through_end_record(
    world: World,
    capsys: pytest.CaptureFixture[str],
    config: Path,
    seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = seed(world, seeded)
    calls: list[tuple[str, str]] = []

    def run_pr(self: Any, lease: Any, pr: str) -> None:
        calls.append((pr, rec(seeded, rid).state))

    monkeypatch.setattr(recordcmd.Cleanup, "run_pr", run_pr)
    assert run(capsys, "reject", rid, config=config)[0] == 0
    assert calls == [(PR7, "rejected")]  # after the end committed
    events = [(e["event"], e.get("to")) for e in log_lines(world)]
    assert ("pending_state", "rejected") in events and ("round_state", "rejected") in events


def test_reject_redo_that_stops_after_the_end_is_redone_once_by_the_next_call(
    world: World,
    capsys: pytest.CaptureFixture[str],
    config: Path,
    seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = seed(world, seeded)
    with monkeypatch.context() as patch:

        def boom(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("crash between the two transactions")

        patch.setattr(recordcmd.HandledSet, "redo", boom)
        assert run(capsys, "reject", rid, "--redo", config=config)[0] != 0
    got = rec(seeded, rid)
    assert got.state == "rejected" and got.redone_at is None  # the end is one transaction
    assert sql(world, "SELECT state FROM rounds WHERE pr = ?", PR7) == [("rejected",)]
    assert comment_states(world)[C1] == "handled"
    code, doc, _ = run(capsys, "reject", rid, "--redo", config=config)
    assert code == 0 and doc["comments_unhandled"] == 2 and doc["noop"] is False
    assert rec(seeded, rid).redone_at is not None
    assert run(capsys, "reject", rid, "--redo", config=config)[1]["noop"] is True


def test_reject_redo_makes_the_rounds_comments_unhandled_except_resolved_ones(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    sql(world, "UPDATE comments SET handled_reason = 'resolved' WHERE comment_id = ?", C2)
    code, doc, _ = run(capsys, "reject", rid, "--redo", config=config)
    assert code == 0
    valid("reject", doc)
    assert (doc["state"], doc["redo"], doc["comments_unhandled"], doc["noop"]) == (
        "rejected", True, 1, False,
    )  # fmt: skip
    assert comment_states(world) == {C1: "unhandled", C2: "handled"}
    assert rec(seeded, rid).redone_at is not None
    # the round still counts toward the limit
    assert sql(world, "SELECT count(*) FROM rounds WHERE pr = ?", PR7) == [(1,)]


def test_reject_redo_twice_is_a_noop_the_second_time(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    assert run(capsys, "reject", rid, "--redo", config=config)[0] == 0
    # the comment is handled by that round again (as a guard against a second redo)
    sql(world, "UPDATE comments SET state = 'handled', handled_sha256 = ?, round = ?"
        " WHERE comment_id = ?", "ab" * 32, rec(seeded, rid).round, C1)  # fmt: skip
    before = sql(world, "SELECT * FROM comments ORDER BY comment_id")
    code, doc, _ = run(capsys, "reject", rid, "--redo", config=config)
    assert code == 0 and doc["noop"] is True and doc["comments_unhandled"] == 0
    assert sql(world, "SELECT * FROM comments ORDER BY comment_id") == before


def test_redo_after_a_plain_reject_works_once(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    assert run(capsys, "reject", rid, config=config)[0] == 0
    code, doc, _ = run(capsys, "reject", rid, config=config)
    assert code == 0 and doc["noop"] is True
    code, doc, _ = run(capsys, "reject", rid, "--redo", config=config)
    assert code == 0 and doc["noop"] is False and doc["comments_unhandled"] == 2
    assert doc["state"] == "rejected"
    code, doc, _ = run(capsys, "reject", rid, "--redo", config=config)
    assert code == 0 and doc["noop"] is True


def test_redo_of_an_expired_record_works_once(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    set_state(world, rid, "expired")
    code, doc, _ = run(capsys, "reject", rid, config=config)
    assert code == 0 and doc["noop"] is True and doc["state"] == "expired"
    code, doc, _ = run(capsys, "reject", rid, "--redo", config=config)
    assert code == 0 and doc["noop"] is False and doc["comments_unhandled"] == 2
    assert run(capsys, "reject", rid, "--redo", config=config)[1]["noop"] is True


def test_redo_of_an_expired_record_reports_the_state_it_stays_in(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    set_state(world, rid, "expired")
    code, doc, out = run(capsys, "reject", rid, "--redo", "--dry-run", config=config)
    assert code == 0 and doc["state"] == "expired" and doc["noop"] is False
    code, doc, out = run(capsys, "reject", rid, "--redo", config=config)
    assert code == 0 and doc["state"] == "expired" and doc["comments_unhandled"] == 2
    assert rec(seeded, rid).state == "expired"


@pytest.mark.parametrize("to_state", ["pushing", "pushed", "done"])
@pytest.mark.parametrize("redo", [False, True])
def test_reject_of_a_record_past_pending_is_not_pending(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    to_state: str, redo: bool,
) -> None:  # fmt: skip
    rid = seed(world, seeded)
    set_state(world, rid, to_state)
    code, doc, _ = run(capsys, "reject", rid, *(["--redo"] if redo else []), config=config)
    assert code == 20 and doc["error"]["reason"] == "not_pending"
    assert rec(seeded, rid).state == to_state
    assert comment_states(world)[C1] == "handled"


def test_reject_of_a_closed_record_is_a_noop_and_redo_is_refused_pr_closed(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    set_state(world, rid, "closed")
    assert run(capsys, "reject", rid, config=config)[1]["noop"] is True
    code, doc, _ = run(capsys, "reject", rid, "--redo", config=config)
    assert code == 20 and doc["error"]["reason"] == "pr_closed"
    assert comment_states(world)[C1] == "handled"


def test_an_automatic_actor_may_reject(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    code, doc, _ = run(capsys, "reject", rid, "--actor", "auto:cron", config=config)
    assert code == 0 and doc["state"] == "rejected"


def test_reject_dry_run_changes_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    code, doc, _ = run(capsys, "reject", rid, "--redo", "--dry-run", config=config)
    assert code == 0
    valid("reject", doc)
    assert doc["dry_run"] is True and doc["noop"] is False and doc["comments_unhandled"] == 2
    assert rec(seeded, rid).state == "pending" and comment_states(world)[C1] == "handled"
    assert audit_lines(world) == []


def test_reject_unknown_and_malformed_ids(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    seed(world, seeded)
    assert run(capsys, "reject", "rp-aaaaaaaa", config=config)[0] == 10
    assert run(capsys, "reject", "nonsense", config=config)[0] == 2


def test_reject_with_the_pr_lease_held_is_busy(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    from review_respond.store import pr_digest, pr_lease_key

    rid = seed(world, seeded)
    held = seeded.store.try_acquire(pr_lease_key(pr_digest(PR7)), heartbeat=None)
    assert held is not None
    try:
        code, doc, _ = run(capsys, "reject", rid, config=config)
    finally:
        held.release()
    assert code == 20 and doc["error"]["reason"] == "busy"
    assert rec(seeded, rid).state == "pending"


# ---- edit -------------------------------------------------------------------------------------


def test_edit_by_an_automatic_actor_is_refused_with_exit_13(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, tmp_path: Path
) -> None:
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    body = files(tmp_path, "b.txt", "New.")
    code, doc, _ = run(capsys, "edit", rid, "--reply", C1, "--body-file", body, config=config)
    assert code == 13 and doc["error"]["code"] == "confirmation_required"
    assert rec(seeded, rid) == before
    for actor in ("auto:cron", "auto:unknown"):
        args = ("edit", rid, "--reply", C1, "--body-file", body, "--actor", actor)
        assert run(capsys, *args, config=config)[0] == 13
    assert rec(seeded, rid) == before


def test_edit_by_an_automatic_actor_with_a_missing_file_is_still_exit_13(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, tmp_path: Path
) -> None:
    rid = seed(world, seeded)
    missing = str(tmp_path / "nope.txt")
    args = ("edit", rid, "--reply", C1, "--body-file", missing, "--actor", "auto:cron")
    assert run(capsys, *args, config=config)[0] == 13
    assert run(capsys, *args, "--dry-run", config=config)[0] == 13
    args = ("edit", "rp-aaaaaaaa", "--reply", C1, "--body-file", missing, "--actor", "auto:cron")
    assert run(capsys, *args, config=config)[0] == 10


def test_edit_by_an_automatic_actor_does_not_consume_stdin(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = seed(world, seeded)
    stdin = io.TextIOWrapper(io.BytesIO(b"from stdin"))
    monkeypatch.setattr(sys, "stdin", stdin)
    args = ("edit", rid, "--message-file", "-", "--actor", "auto:cron")
    assert run(capsys, *args, config=config)[0] == 13
    assert stdin.read() == "from stdin"


def test_edit_a_reply_changes_its_text_the_hash_and_marks_the_record_edited(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, tmp_path: Path
) -> None:
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    body = files(tmp_path, "b.txt", "Better, café.")
    code, doc, _ = run(
        capsys, "edit", rid, "--reply", C1, "--body-file", body, *HUMAN, config=config
    )
    assert code == 0
    valid("edit", doc)
    assert doc == {
        "pending_id": rid, "edited": True, "reply_comment_id": C1, "message_replaced": False,
    }  # fmt: skip
    after = rec(seeded, rid)
    assert after.edited and not before.edited
    assert after.content_sha256 != before.content_sha256
    assert after.message_sha256 == before.message_sha256
    assert [r.comment_id for r in after.replies] == [C1, C2]
    assert after.replies[1].body_sha256 == before.replies[1].body_sha256
    assert after.content_sha256 == content_hash(
        after.diff_sha256,
        after.message_sha256,
        [(r.comment_id, r.body_sha256) for r in after.replies],
    )
    code, shown, _ = run(capsys, "show", rid, config=config)
    assert code == 0
    assert [r["body"] for r in shown["pending"]["replies"]] == ["Better, café.", "Reply two."]
    assert shown["pending"]["edited"] is True
    (entry,) = [a for a in audit_lines(world) if a["action"] == "edit"]
    assert entry["result"]["status"] == "ok" and entry["actor"] == "human:tester"


def test_edit_the_message_and_a_reply_together(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, tmp_path: Path
) -> None:
    rid = seed(world, seeded)
    body = files(tmp_path, "b.txt", "R2")
    msg = files(tmp_path, "m.txt", "fix: other\n\nbody")
    code, doc, _ = run(
        capsys, "edit", rid, "--reply", C2, "--body-file", body, "--message-file", msg,
        *HUMAN, config=config,
    )  # fmt: skip
    assert code == 0 and doc["message_replaced"] is True and doc["reply_comment_id"] == C2
    shown = run(capsys, "show", rid, config=config)[1]
    assert shown["pending"]["commit_message"] == "fix: other\n\nbody"
    assert shown["pending"]["replies"][1]["body"] == "R2"


def test_edit_sets_removed_line_count_and_show_prints_the_cleaned_message(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, tmp_path: Path
) -> None:
    rid = seed(world, seeded)
    assert rec(seeded, rid).removed_line_count == 0
    msg = files(tmp_path, "m.txt", "Subject\n\nFixes #9\nSee https://x.test\n\nSigned-off-by: E")
    code, _, _ = run(capsys, "edit", rid, "--message-file", msg, *HUMAN, config=config)
    assert code == 0 and rec(seeded, rid).removed_line_count == 3
    code, doc, _ = run(capsys, "show", rid, config=config)
    assert doc["pending"]["removed_line_count"] == 3
    capsys.readouterr()
    main(["show", rid, "--config", str(config)])
    out = capsys.readouterr().out
    assert "removed lines: 3" in out and "Assisted-by: review-respond" in out
    assert "- Fixes #9" in out and "- Signed-off-by: E" in out


def test_edit_the_message_only_from_stdin(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = seed(world, seeded)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"from stdin")))
    code, doc, _ = run(capsys, "edit", rid, "--message-file", "-", *HUMAN, config=config)
    assert code == 0 and doc["reply_comment_id"] is None and doc["message_replaced"] is True
    assert run(capsys, "show", rid, config=config)[1]["pending"]["commit_message"] == "from stdin"


def test_edit_of_a_reply_that_is_not_in_the_record_exits_10_and_adds_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, tmp_path: Path
) -> None:
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    body = files(tmp_path, "b.txt", "x")
    for missing in ("gh:rc:nope", "", "gh:rc:C1"):
        code, doc, _ = run(
            capsys, "edit", rid, "--reply", missing, "--body-file", body, *HUMAN, config=config
        )
        assert code in (10, 2) and "error" in doc
    assert run(capsys, "edit", rid, "--reply", "gh:rc:nope", "--body-file", body, *HUMAN,
               config=config)[0] == 10  # fmt: skip
    assert rec(seeded, rid) == before


def test_edit_with_the_same_text_is_a_noop(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, tmp_path: Path
) -> None:
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    body = files(tmp_path, "b.txt", "Reply one.")
    code, doc, _ = run(
        capsys, "edit", rid, "--reply", C1, "--body-file", body, *HUMAN, config=config
    )
    assert code == 0 and doc["edited"] is False
    assert rec(seeded, rid) == before


@pytest.mark.parametrize(
    "text",
    [
        b"",
        b"   \n",
        b"bad \x01 control",
        "bidi ‮ text".encode(),
        "line sep".encode(),
        b"\xff\xfe not utf-8",
        b"x" * 70000,
        "​​".encode(),
    ],
)
def test_edit_refuses_a_reply_that_fails_the_artifacts_checks(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    tmp_path: Path, text: bytes,
) -> None:  # fmt: skip
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    body = files(tmp_path, "b.txt", text)
    code, doc, _ = run(
        capsys, "edit", rid, "--reply", C1, "--body-file", body, *HUMAN, config=config
    )
    assert code == 2 and doc["error"]["code"] == "usage"
    assert rec(seeded, rid) == before


@pytest.mark.parametrize(
    "text", [b"bad \x00 nul", b"x" * (MAX_COMMIT_MESSAGE_BYTES + 1), "a‮b".encode(), b"\xc3("]
)
def test_edit_refuses_a_message_that_fails_the_artifacts_checks(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    tmp_path: Path, text: bytes,
) -> None:  # fmt: skip
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    msg = files(tmp_path, "m.txt", text)
    code, doc, _ = run(capsys, "edit", rid, "--message-file", msg, *HUMAN, config=config)
    assert code == 2
    assert rec(seeded, rid) == before


@pytest.mark.parametrize("text", [b"\xff\xfe not utf-8", b"x" * 70000, b"bad \x01 control"])
def test_edit_text_usage_error_is_exit_2_even_when_the_pr_lease_is_held(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    tmp_path: Path, text: bytes,
) -> None:  # fmt: skip
    from review_respond.store import pr_digest, pr_lease_key

    rid = seed(world, seeded)
    held = seeded.store.try_acquire(pr_lease_key(pr_digest(PR7)), heartbeat=None)
    assert held is not None
    try:
        body = files(tmp_path, "b.txt", text)
        code, doc, _ = run(
            capsys, "edit", rid, "--reply", C1, "--body-file", body, *HUMAN, config=config
        )
    finally:
        held.release()
    assert code == 2 and doc["error"]["code"] == "usage"


def test_edit_text_usage_error_never_takes_the_lease(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = seed(world, seeded)
    taken: list[int] = []
    real = recordcmd._acquire
    monkeypatch.setattr(recordcmd, "_acquire", lambda *a, **k: taken.append(1) or real(*a, **k))
    body = files(tmp_path, "b.txt", b"\xff bad")
    assert run(capsys, "edit", rid, "--reply", C1, "--body-file", body, *HUMAN,
               config=config)[0] == 2  # fmt: skip
    assert taken == []


def test_edit_reads_the_text_before_the_pr_lease_is_taken(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = seed(world, seeded)
    events: list[str] = []
    real_read, real_acquire = recordcmd.read_text_arg, recordcmd._acquire
    monkeypatch.setattr(
        recordcmd, "read_text_arg", lambda *a, **k: events.append("read") or real_read(*a, **k)
    )
    monkeypatch.setattr(
        recordcmd, "_acquire", lambda *a, **k: events.append("acquire") or real_acquire(*a, **k)
    )
    msg = files(tmp_path, "m.txt", "new message")
    code, doc, _ = run(capsys, "edit", rid, "--message-file", msg, *HUMAN, config=config)
    assert code == 0 and doc["edited"] is True
    assert events == ["read", "acquire"]


def test_edit_argument_combinations(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, tmp_path: Path
) -> None:
    rid = seed(world, seeded)
    body = files(tmp_path, "b.txt", "x")
    assert run(capsys, "edit", rid, *HUMAN, config=config)[0] == 2  # nothing to edit
    assert run(capsys, "edit", rid, "--reply", C1, *HUMAN, config=config)[0] == 2
    assert run(capsys, "edit", rid, "--body-file", body, *HUMAN, config=config)[0] == 2
    both = ("edit", rid, "--reply", C1, "--body-file", "-", "--message-file", "-", *HUMAN)
    assert run(capsys, *both, config=config)[0] == 2  # one stdin for two texts
    missing = str(tmp_path / "missing")
    assert run(capsys, "edit", rid, "--message-file", missing, *HUMAN, config=config)[0] == 2


@pytest.mark.parametrize(
    ("to_state", "code", "reason"),
    [
        ("pushing", 20, "not_pending"),
        ("pushed", 20, "not_pending"),
        ("done", 20, "not_pending"),
        ("rejected", 20, "not_pending"),
        ("expired", 20, "expired"),
        ("closed", 20, "pr_closed"),
    ],
)
def test_edit_follows_the_state_table(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    tmp_path: Path, to_state: str, code: int, reason: str,
) -> None:  # fmt: skip
    rid = seed(world, seeded)
    set_state(world, rid, to_state)
    before = rec(seeded, rid)
    msg = files(tmp_path, "m.txt", "new")
    got, doc, _ = run(capsys, "edit", rid, "--message-file", msg, *HUMAN, config=config)
    assert got == code and doc["error"]["reason"] == reason
    assert rec(seeded, rid) == before


def test_edit_of_a_record_whose_stored_file_changed_is_state_unsafe(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, tmp_path: Path
) -> None:
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    stored = Path(world.env["XDG_STATE_HOME"]) / "review-respond" / "files" / rid
    (stored / before.message_sha256).write_bytes(b"tampered")
    msg = files(tmp_path, "m.txt", "new")
    code, doc, _ = run(capsys, "edit", rid, "--message-file", msg, *HUMAN, config=config)
    assert code == 12 and doc["error"]["code"] == "state_unsafe"
    assert rec(seeded, rid) == before


def test_edit_dry_run_writes_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness, tmp_path: Path
) -> None:
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    msg = files(tmp_path, "m.txt", "new")
    code, doc, _ = run(
        capsys, "edit", rid, "--message-file", msg, "--dry-run", *HUMAN, config=config
    )
    assert code == 0 and doc["edited"] is False
    valid("edit", doc)
    assert rec(seeded, rid) == before and audit_lines(world) == []
    stored = Path(world.env["XDG_STATE_HOME"]) / "review-respond" / "files" / rid
    assert len(list(stored.iterdir())) == 4  # diff, message, two replies: no new file


# ---- drop-reply -------------------------------------------------------------------------------


def test_drop_reply_by_an_automatic_actor_is_refused_with_exit_13(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    code, doc, _ = run(capsys, "drop-reply", rid, C1, config=config)
    assert code == 13 and doc["error"]["code"] == "confirmation_required"
    assert rec(seeded, rid) == before


def test_drop_reply_of_a_pending_record_removes_the_reply_and_changes_the_hash(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    code, doc, _ = run(capsys, "drop-reply", rid, C1, *HUMAN, config=config)
    assert code == 0
    valid("drop-reply", doc)
    assert doc == {"pending_id": rid, "comment_id": C1, "removed": True, "replies_left": 1}
    after = rec(seeded, rid)
    assert after.state == "pending" and [r.comment_id for r in after.replies] == [C2]
    assert after.content_sha256 != before.content_sha256
    assert after.no_reply_comment_ids == (*before.no_reply_comment_ids, C1)
    shown = run(capsys, "show", rid, config=config)
    assert shown[0] == 0 and [r["comment_id"] for r in shown[1]["pending"]["replies"]] == [C2]
    (entry,) = [a for a in audit_lines(world) if a["action"] == "drop_reply"]
    assert entry["inputs"]["comment_id"] == C1


def test_dropping_every_reply_of_a_pending_record_keeps_it_pending(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    assert run(capsys, "drop-reply", rid, C1, *HUMAN, config=config)[0] == 0
    code, doc, _ = run(capsys, "drop-reply", rid, C2, *HUMAN, config=config)
    assert code == 0 and doc["replies_left"] == 0
    assert rec(seeded, rid).state == "pending"
    assert run(capsys, "show", rid, config=config)[0] == 0


def test_drop_reply_of_a_comment_with_no_reply_exits_10(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    assert run(capsys, "drop-reply", rid, "gh:rc:nope", *HUMAN, config=config)[0] == 10
    assert run(capsys, "drop-reply", rid, C1, *HUMAN, config=config)[0] == 0
    assert run(capsys, "drop-reply", rid, C1, *HUMAN, config=config)[0] == 10  # already gone
    assert before.replies[0].comment_id == C1


@pytest.mark.parametrize(
    ("to_state", "reason"),
    [
        ("pushing", "not_pending"),
        ("done", "not_pending"),
        ("rejected", "not_pending"),
        ("expired", "expired"),
        ("closed", "pr_closed"),
    ],
)
def test_drop_reply_follows_the_state_table(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness,
    to_state: str, reason: str,
) -> None:  # fmt: skip
    rid = seed(world, seeded)
    set_state(world, rid, to_state)
    before = rec(seeded, rid)
    code, doc, _ = run(capsys, "drop-reply", rid, C1, *HUMAN, config=config)
    assert code == 20 and doc["error"]["reason"] == reason
    assert rec(seeded, rid) == before


def test_drop_reply_dry_run_writes_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    before = rec(seeded, rid)
    code, doc, _ = run(capsys, "drop-reply", rid, C1, "--dry-run", *HUMAN, config=config)
    assert code == 0 and doc["removed"] is False and doc["replies_left"] == 2
    assert rec(seeded, rid) == before and audit_lines(world) == []


def reply_statuses(world: World, rid: str) -> dict[str, str]:
    rows = sql(world, "SELECT comment_id, status FROM record_replies WHERE record = ?", rid)
    return {r[0]: r[1] for r in rows}


def test_drop_reply_of_a_pushed_record_marks_the_reply_dropped_and_the_last_one_finishes_it(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    set_state(world, rid, "pushed")
    sql(world, "UPDATE record_replies SET status = 'failed', status_reason = 'host_error'"
        " WHERE comment_id = ?", C1)  # fmt: skip
    sql(world, "UPDATE record_replies SET status = 'unknown' WHERE comment_id = ?", C2)
    before = rec(seeded, rid)
    code, doc, _ = run(capsys, "drop-reply", rid, C1, *HUMAN, config=config)
    assert code == 0 and doc["removed"] is True and doc["replies_left"] == 1
    assert reply_statuses(world, rid) == {C1: "dropped", C2: "unknown"}
    mid = rec(seeded, rid)
    assert mid.state == "pushed" and mid.content_sha256 == before.content_sha256
    assert sql(world, "SELECT state FROM rounds WHERE pr = ?", PR7) == [("pending",)]
    code, doc, _ = run(capsys, "drop-reply", rid, C2, *HUMAN, config=config)
    assert code == 0 and doc["replies_left"] == 0
    done = rec(seeded, rid)
    assert done.state == "done" and done.ended_at is not None
    assert sql(world, "SELECT state FROM rounds WHERE pr = ?", PR7) == [("confirmed",)]
    assert run(capsys, "show", rid, config=config)[0] == 0
    moves = [(e["from"], e["to"]) for e in log_lines(world) if e["event"] == "pending_state"]
    assert moves == [("pushed", "done")]


def test_drop_reply_of_a_pushed_record_leaves_posted_and_skipped_replies_alone(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    set_state(world, rid, "pushed")
    sql(world, "UPDATE record_replies SET status = 'posted' WHERE comment_id = ?", C1)
    sql(world, "UPDATE record_replies SET status = 'skipped', status_reason = 'comment_deleted'"
        " WHERE comment_id = ?", C2)  # fmt: skip
    for comment in (C1, C2):
        code, doc, _ = run(capsys, "drop-reply", rid, comment, *HUMAN, config=config)
        assert code == 10
    assert reply_statuses(world, rid) == {C1: "posted", C2: "skipped"}
    assert rec(seeded, rid).state == "pushed"


def test_drop_reply_of_the_last_open_reply_with_a_posted_one_finishes_the_record(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    set_state(world, rid, "pushed")
    sql(world, "UPDATE record_replies SET status = 'posted' WHERE comment_id = ?", C1)
    code, _, _ = run(capsys, "drop-reply", rid, C2, *HUMAN, config=config)
    assert code == 0 and rec(seeded, rid).state == "done"


def test_a_pushed_record_without_a_diff_switches_the_lineage_when_it_finishes(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    from review_respond import lineage

    rid = seed(world, seeded, diff=False)
    row = rec(seeded, rid)
    agent = "ag-abcdefgh"
    with seeded.store.transaction() as conn:
        lineage.record_fork(conn, pr=PR7, round_id=row.round, agent_id=agent, source=None, now=1.0)
        conn.execute("UPDATE rounds SET agent_id = ? WHERE id = ?", (agent, row.round))
    set_state(world, rid, "pushed")
    sql(world, "UPDATE record_replies SET status = 'posted' WHERE comment_id = ?", C1)
    code, _, _ = run(capsys, "drop-reply", rid, C2, *HUMAN, config=config)
    assert code == 0 and rec(seeded, rid).state == "done"
    assert sql(world, "SELECT base_agent FROM prs WHERE pr = ?", PR7) == [(agent,)]
    assert sql(world, "SELECT state FROM forks WHERE agent_id = ?", agent) == [("base",)]


def test_drop_reply_malformed_comment_id_is_usage(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = seed(world, seeded)
    assert run(capsys, "drop-reply", rid, "", *HUMAN, config=config)[0] in (2, 10)
