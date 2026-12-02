"""Review bodies, child 7.5 (#109): replies to a review body at ``confirm`` (docs/interface.md:
Review bodies: replies; design D-37, D-39). The fake ``forgectl`` serves ``reviews`` and
``comments``, the fake ``pr-comment`` posts; nothing reaches a forge.

The facts: the reviews read is made only when an open reply targets a review id (``gh:r:``), the
comments read only when a non-review reply is open, both before the first post; a review absent
from a complete read is ``comment_deleted``, another hash ``comment_edited``, a state change alone
(a dismissal) never skips; the reply is a general comment (``threaded: false``) with the unchanged
dedupe key; there is no thread to resolve; replies already delivered stay answerable with the
source off."""

# ruff: noqa: F811
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from review_respond.artifact import Reply
from tests.confirm_crash_support import seed_review
from tests.harness import builders
from tests.harness.plugin import World
from tests.test_check import PR7, agent_spawn, sql, write_config  # noqa: F401  (autouse)
from tests.test_confirm import (  # noqa: F401  (the autouse fixtures)
    BASE,
    HUMAN,
    _no_cleanup,
    _short_wait,
    arm,
    confirm,
    deliver,
    fc,
    key_of,
    rec,
    script_comments,
    script_pr,
    script_reply,
)
from tests.test_confirm_push_cli import SHA, cfg, prepare, wire  # noqa: F401
from tests.test_record_commands import C2, audit_lines  # noqa: F401
from tests.test_rounds_cli import C1, Harness, config, seeded, state  # noqa: F401
from tests.test_validate import stub_version

R1 = "gh:r:R1"
RBODY = "Please rework the API."
LATER = "2999-01-01T00:00:00Z"


def review(rid: str = R1, body: str = RBODY, **kw: Any) -> dict[str, Any]:
    kw.setdefault("submitted_at", LATER)
    return builders.review(rid, body, **kw)


def script_reviews(world: World, *reviews: dict[str, Any], complete: bool = True) -> None:
    world.fakes.script(
        "forgectl", "reviews",
        json=builders.forgectl_reviews(list(reviews), pr=PR7, complete=complete),
        match={"positionals": {"pr": PR7}},
    )  # fmt: skip


def arm_review(
    world: World,
    h: Harness,
    *,
    with_comment: bool = False,
    body: str = RBODY,
    state: str = "commented",
    comment_first: bool = False,
) -> str:
    """A pending record without a diff whose replies target the review (and C1 when asked)."""
    seed_review(world, R1, body, state=state)
    replies = (Reply(R1, "Reworked."),) + ((Reply(C1, "Renamed."),) if with_comment else ())
    if comment_first:
        replies = tuple(reversed(replies))
    rid = arm(world, h, diff=False, replies=replies)
    deliver(world)
    return rid


def calls(world: World, command: str, tool: str = "forgectl") -> int:
    return len(fc(world, tool, command))


def statuses(h: Harness, rid: str) -> list[tuple[str, str | None, bool | None]]:
    return [(r.status, r.status_reason, r.threaded) for r in rec(h, rid).replies]


# ---- the post ---------------------------------------------------------------------------------


def test_a_review_reply_posts_a_general_comment_and_makes_no_comments_read(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review())
    script_reply(world, rid, R1, threaded=False)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0, doc
    assert doc["state"] == "done" and doc["replies_posted"] == 1
    assert [(r["comment_id"], r["status"], r["threaded"]) for r in doc["replies"]] == [
        (R1, "posted", False)
    ]  # fmt: skip
    (post,) = fc(world, "pr-comment", "reply")
    assert post.argv[:4] == ["reply", PR7, "--to", R1]
    assert post.flags["--dedupe-key"] == key_of(rid, R1)  # the key hashes the id, as ever
    assert post.stdin == "Reworked."
    assert calls(world, "reviews") == 1 and calls(world, "comments") == 0


def test_a_reply_to_a_review_is_stored_without_a_thread(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    row = sql(world, "SELECT thread_id FROM record_replies WHERE record = ?", rid)
    assert row == [(None,)]  # null, never the review row's empty string


def test_the_post_is_made_with_the_source_off(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    # the default config has the source off: a reply already delivered stays answerable
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review())
    script_reply(world, rid, R1, threaded=False)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    assert statuses(seeded, rid) == [("posted", None, False)]


def test_a_dismissed_review_is_still_answered(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded, state="changes_requested")
    script_pr(world)
    script_reviews(world, review(state="dismissed"))  # same body, another state
    script_reply(world, rid, R1, threaded=False)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["replies_posted"] == 1 and doc["replies_skipped"] == 0


# ---- the skip rules ---------------------------------------------------------------------------


def test_a_review_absent_from_a_complete_read_is_skipped_comment_deleted(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world)  # deleted since
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["replies_skipped"] == 1 and fc(world, "pr-comment") == []
    assert statuses(seeded, rid) == [("skipped", "comment_deleted", None)]


def test_an_edited_review_is_skipped_comment_edited(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review(body=RBODY + " Also this."))
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["replies_skipped"] == 1 and fc(world, "pr-comment") == []
    assert statuses(seeded, rid) == [("skipped", "comment_edited", None)]


def test_a_review_with_no_delivered_hash_is_treated_as_edited(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    sql(
        world,
        "UPDATE comments SET delivered_sha256 = NULL, handled_sha256 = NULL,"
        " state = 'unhandled' WHERE comment_id = ?",
        R1,
    )
    script_pr(world)
    script_reviews(world, review())
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    assert statuses(seeded, rid) == [("skipped", "comment_edited", None)]
    assert fc(world, "pr-comment") == []


def test_a_minimized_review_is_skipped_as_comment_deleted(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review(minimized=True))
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0, doc
    assert statuses(seeded, rid) == [("skipped", "comment_deleted", None)]
    assert fc(world, "pr-comment") == []


def test_a_minimized_and_edited_review_is_comment_deleted_not_edited(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review(body=RBODY + " Also this.", minimized=True))
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    assert statuses(seeded, rid) == [("skipped", "comment_deleted", None)]
    assert fc(world, "pr-comment") == []


def test_a_minimized_review_in_an_incomplete_read_is_judged_from_the_found_review(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review(minimized=True), complete=False)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    assert statuses(seeded, rid) == [("skipped", "comment_deleted", None)]
    assert fc(world, "pr-comment") == []


def test_a_review_absent_from_an_incomplete_read_stays_pending(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, complete=False)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert doc["error"]["lower_error"]["code"] == "incomplete_read"
    assert "reviews read" in doc["error"]["message"] and "comments" not in doc["error"]["message"]
    assert fc(world, "pr-comment") == []
    assert statuses(seeded, rid) == [("pending", None, None)] and rec(seeded, rid).state == "pushed"


def test_a_review_in_an_incomplete_read_that_does_list_it_is_judged_normally(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review(), complete=False)
    script_reply(world, rid, R1, threaded=False)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    assert statuses(seeded, rid) == [("posted", None, False)]


def test_a_stored_thread_never_makes_a_review_reply_thread_resolved(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    sql(world, "UPDATE record_replies SET thread_id = 'gh:rt:t1' WHERE record = ?", rid)
    script_pr(world)
    script_reviews(world, review())
    script_reply(world, rid, R1, threaded=False)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)  # no comments read: no thread to judge
    assert code == 0 and doc["replies_posted"] == 1 and calls(world, "comments") == 0


# ---- the reads --------------------------------------------------------------------------------


def test_a_failed_reviews_read_exits_12_with_every_status_unchanged(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    world.fakes.script(
        "forgectl", "reviews", json={"error": {"code": "network_error", "message": "x"}},
        exit=12, match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    before = sql(world, "SELECT * FROM records"), sql(world, "SELECT * FROM record_replies")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert (
        sql(world, "SELECT * FROM records"),
        sql(world, "SELECT * FROM record_replies"),
    ) == before
    assert fc(world, "pr-comment") == []


def test_a_malformed_reviews_read_is_bad_output_and_posts_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    world.fakes.script(
        "forgectl", "reviews", json={"nope": 1}, schema=False, match={"positionals": {"pr": PR7}}
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["lower_error"]["code"] == "bad_output"
    assert fc(world, "pr-comment") == [] and statuses(seeded, rid) == [("pending", None, None)]


def test_a_mixed_record_makes_both_reads_before_the_first_post(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded, with_comment=True, comment_first=True)
    script_pr(world)
    script_comments(world)
    script_reviews(world, review())
    script_reply(world, rid, R1, threaded=False)
    script_reply(world, rid, C1)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["replies_posted"] == 2, doc
    order = [c.command for c in world.fakes.calls()[BASE[id(world)] :] if c.command != "--version"]
    assert order[-2:] == ["reply", "reply"] and set(order[:-2]) == {"show", "comments", "reviews"}
    assert calls(world, "reviews") == 1 and calls(world, "comments") == 1


def test_a_failed_reviews_read_posts_the_comment_reply_too_not_at_all(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded, with_comment=True)
    script_pr(world)
    script_comments(world)
    world.fakes.script(
        "forgectl", "reviews", json={"error": {"code": "network_error", "message": "x"}},
        exit=12, match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and fc(world, "pr-comment") == []
    assert [s[0] for s in statuses(seeded, rid)] == ["pending", "pending"]


def test_a_failed_reviews_read_posts_nothing_when_the_comment_reply_comes_first(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded, with_comment=True, comment_first=True)
    assert [r.comment_id for r in rec(seeded, rid).replies] == [C1, R1]
    script_pr(world)
    script_comments(world)
    world.fakes.script(
        "forgectl", "reviews", json={"error": {"code": "network_error", "message": "x"}},
        exit=12, match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "lower_failed"
    assert fc(world, "pr-comment") == []
    assert [s[0] for s in statuses(seeded, rid)] == ["pending", "pending"]
    assert rec(seeded, rid).state == "pending"


def test_a_record_with_only_comment_replies_makes_no_reviews_read(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    deliver(world)
    script_pr(world)
    script_comments(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    assert calls(world, "reviews") == 0 and calls(world, "comments") == 1


def test_a_settled_review_reply_makes_no_read_at_all(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded, with_comment=True)
    sql(world, "UPDATE record_replies SET status = 'posted' WHERE comment_id = ?", R1)
    script_pr(world)
    script_comments(world)
    script_reply(world, rid, C1)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    assert calls(world, "reviews") == 0 and calls(world, "comments") == 1


def test_a_pushed_record_resumed_reads_reviews_for_its_review_reply(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    sql(world, "UPDATE records SET state = 'pushed' WHERE id = ?", rid)
    script_reviews(world, review())
    script_reply(world, rid, R1, threaded=False)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["state"] == "done", doc
    assert calls(world, "reviews") == 1 and calls(world, "comments") == 0
    assert calls(world, "show") == 0  # replies are allowed on a closed PR


def test_a_failed_reply_is_retried_with_the_same_key(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review())
    script_reply(world, rid, R1, exit=12, error={"retry": "same_command", "landed": False})
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "reply_failed"
    assert statuses(seeded, rid) == [("failed", "host_error", None)]
    script_reviews(world, review())
    script_reply(world, rid, R1, threaded=False)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    keys = [c.flags["--dedupe-key"] for c in fc(world, "pr-comment", "reply")]
    assert keys == [key_of(rid, R1)] * 2


def test_a_pr_comment_answer_that_is_not_for_the_review_is_unknown(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review())
    world.fakes.script(
        "pr-comment", "reply", json=builders_reply_for(R1, rid, answer_to="gh:rc:other"),
        match={"positionals": {"pr": PR7}, "flags": {"--to": R1}},
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "outcome_unknown"


def builders_reply_for(to: str, rid: str, *, answer_to: str) -> Any:
    from tests.test_confirm import reply_doc

    return {**reply_doc(to, key_of(rid, to), threaded=False), "to": answer_to}


# ---- resolve ----------------------------------------------------------------------------------


def test_resolve_after_confirm_leaves_review_replies_alone(
    world: World, capsys: pytest.CaptureFixture[str], seeded: Harness
) -> None:
    config = write_config(world, resolve_after_confirm=True)
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review())
    script_reply(world, rid, R1, threaded=False)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["threads_resolved"] == 0
    assert calls(world, "resolve", "pr-comment") == 0 and calls(world, "comments") == 0


def test_resolve_after_confirm_with_a_planted_thread_on_a_review_reply_reads_and_resolves_nothing(
    world: World, capsys: pytest.CaptureFixture[str], seeded: Harness
) -> None:
    config = write_config(world, resolve_after_confirm=True)
    rid = arm_review(world, seeded)
    sql(world, "UPDATE record_replies SET thread_id = 'gh:rt:t1' WHERE record = ?", rid)
    script_pr(world)
    script_reviews(world, review())
    script_reply(world, rid, R1, threaded=False)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["threads_resolved"] == 0, doc
    assert calls(world, "comments") == 0 and calls(world, "resolve", "pr-comment") == 0


def test_resolve_after_confirm_resolves_only_the_comment_threads_of_a_mixed_record(
    world: World, capsys: pytest.CaptureFixture[str], seeded: Harness
) -> None:
    config = write_config(world, resolve_after_confirm=True)
    rid = arm_review(world, seeded, with_comment=True)
    script_pr(world)
    script_comments(world)
    script_reviews(world, review())
    script_reply(world, rid, R1, threaded=False)
    script_reply(world, rid, C1)
    doc_: Any = {
        "pr": PR7, "action": "resolve", "dry_run": False,
        "threads": [{"thread_id": "gh:rt:t1", "resolved": True, "changed": True, "error": None}],
    }  # fmt: skip
    world.fakes.script("pr-comment", "resolve", json=doc_)
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 0 and doc["threads_resolved"] == 1, doc
    (resolve,) = fc(world, "pr-comment", "resolve")
    assert resolve.argv.count("--thread") == 1 and "gh:rt:t1" in resolve.argv
    assert "gh:r:R1" not in resolve.argv


# ---- the dependency minimum --------------------------------------------------------------------


def test_an_old_forgectl_is_tool_too_old_for_an_open_review_reply_before_any_read(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    stub_version(world, "forgectl", "forgectl 0.56.0")
    code, doc, _ = confirm(capsys, rid, config, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "tool_too_old"
    assert "0.57.0" in doc["error"]["message"]
    assert rec(seeded, rid).state == "pending" and fc(world, "pr-comment") == []


def test_open_replies_counts_review_and_comment_targets_apart() -> None:
    from types import SimpleNamespace

    from review_respond.confirmlive import open_replies

    def r(cid: str, status: str) -> Any:
        return SimpleNamespace(comment_id=cid, status=status)

    record: Any = SimpleNamespace(
        replies=(r(R1, "pending"), r(C1, "failed"), r("gh:r:R2", "posted"), r(C2, "skipped"))
    )
    found = open_replies(record)
    assert (found.reviews, found.others, found.any) == (1, 1, True)
    assert open_replies(SimpleNamespace(replies=(r(R1, "dropped"),))).any is False  # type: ignore[arg-type]


# ---- dry run ----------------------------------------------------------------------------------


def test_dry_run_reads_the_reviews_and_posts_nothing(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review())
    code, doc, _ = confirm(capsys, rid, config, "--dry-run", *HUMAN)
    assert code == 0 and doc["dry_run"] is True
    assert fc(world, "pr-comment") == [] and calls(world, "comments") == 0
    assert rec(seeded, rid).state == "pending"


# ---- audit ------------------------------------------------------------------------------------


def test_the_audit_records_of_a_review_reply_have_the_unchanged_shape(
    world: World, capsys: pytest.CaptureFixture[str], config: Path, seeded: Harness
) -> None:
    rid = arm_review(world, seeded)
    script_pr(world)
    script_reviews(world, review())
    script_reply(world, rid, R1, threaded=False)
    assert confirm(capsys, rid, config, *HUMAN)[0] == 0
    lines = [a for a in audit_lines(world) if a["action"] == "reply"]
    assert [a["phase"] for a in lines] == ["attempted", "outcome"]
    assert lines[0]["inputs"]["comment_id"] == R1 and lines[0]["inputs"]["pending_id"] == rid
    assert json.dumps(lines[1]["result"]) and lines[1]["result"]["status"] == "ok"
