"""Review bodies, child 7.3 (#107), in the commands: `list` counts, `check`, `respond`,
`respond --dry-run`, the hook `comment_count`, the pending record's review replies and the job's
selection (docs/interface.md: Review bodies: output; design D-40)."""

# ruff: noqa: F811
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from review_respond import pending, recordview
from review_respond.artifact import Reply
from review_respond.detect import CommentRead, ReadReview, ReviewRead, get_pr
from review_respond.eligibility import ELIGIBLE
from tests.harness import builders
from tests.harness.agents import original, show_doc
from tests.harness.builders import HOST, pr_item
from tests.harness.plugin import World
from tests.test_check import (
    AGENT,
    PR7,
    one_comment,
    run,
    script_comments,
    script_prs,
    set_agent,
    sql,
    write_config,
)
from tests.test_hooks_commands import recorder
from tests.test_job import make_round
from tests.test_job import script_reads as job_reads
from tests.test_pending import artifact, record, stored_diff  # noqa: F401
from tests.test_respond import respond_cmd
from tests.test_rounds import C1, Env, env, store  # noqa: F401 - fixtures

LATER = "2999-01-01T00:00:00Z"
R1 = "gh:r:R1"
R2 = "gh:r:R2"


def cfg(world: World, *, on: bool = True, **extra: Any) -> Path:
    return write_config(world, review_bodies={"enabled": on}, **extra)


def script_reviews(world: World, *reviews: dict[str, Any], complete: bool = True) -> None:
    world.fakes.script(
        "forgectl",
        "reviews",
        json=builders.forgectl_reviews(list(reviews), pr=PR7, complete=complete),
        match={"positionals": {"pr": PR7}},
    )


def review(rid: str = R1, body: str = "please rework", **kw: Any) -> dict[str, Any]:
    kw.setdefault("submitted_at", LATER)
    return builders.review(rid, body, **kw)


def checked(
    world: World,
    capsys: pytest.CaptureFixture[str],
    config: Path,
    reviews: list[dict[str, Any]],
    comments: list[dict[str, Any]] | None = None,
    *,
    source: bool = True,
) -> dict[str, Any]:
    """One `check` of PR 7 that reads these comments (and, with the source on, these reviews)."""
    script_prs(world.fakes, [pr_item(7)])
    script_comments(world.fakes, PR7, comments if comments is not None else [])
    if source:
        script_reviews(world, *reviews)
    code, doc, _ = run(capsys, "check", config=config)
    assert code == 0, doc
    return doc


@pytest.fixture(autouse=True)
def _agent(world: World) -> None:
    world.drop_tool("jobsctl")
    world.fakes.script("agent-spawn", "list", json={"agents": []}, schema=False, times=None)


def stored_ready(world: World, *, agent: bool = False) -> None:
    """The first pass stored the PR; the agent is parked and the `no_agent` block is gone."""
    set_agent(world)
    sql(world, "UPDATE prs SET block = NULL")
    if agent:  # the next pass reads the base agent
        world.fakes.script(
            "agent-spawn", "show", json=show_doc(original(AGENT, PR7, status="parked")), times=None
        )


# ---- list, check ----------------------------------------------------------------------------


def test_list_counts_review_bodies_like_comments_and_only_while_the_source_is_on(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    on = cfg(world)
    checked(world, capsys, on, [review(R1), review(R2, "ok", state="approved")], one_comment())
    _, doc, _ = run(capsys, "list", config=on)
    (item,) = doc["prs"]
    assert (item["unhandled"], item["ineligible"]) == (2, 1)  # c1 + R1; the approval is ineligible
    off = cfg(world, on=False)
    _, doc, _ = run(capsys, "list", config=off)
    (item,) = doc["prs"]
    assert (item["unhandled"], item["ineligible"]) == (1, 0)  # in memory: the reviews are excluded
    assert sql(world, "SELECT count(*) FROM comments WHERE state = 'unhandled'") == [(3,)]


def test_show_prints_kind_and_review_state_and_a_null_thread(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    on = cfg(world)
    checked(world, capsys, on, [review(R1, state="changes_requested")], one_comment())
    _, doc, _ = run(capsys, "show", PR7, config=on)
    found = {c["id"]: c for c in doc["comments"]}
    assert (found[R1]["kind"], found[R1]["review_state"], found[R1]["thread_id"]) == (
        "review", "changes_requested", None,
    )  # fmt: skip
    assert found["gh:rc:c1"]["kind"] == "comment" and found["gh:rc:c1"]["review_state"] is None


def test_a_pass_with_the_source_on_reads_reviews_and_without_it_does_not(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    checked(world, capsys, cfg(world, on=False), [], one_comment(), source=False)
    assert world.fakes.calls("forgectl", "reviews") == []
    checked(world, capsys, cfg(world), [])
    assert len(world.fakes.calls("forgectl", "reviews")) == 1


def whoami_cfg(world: World) -> Path:
    """The source on, no configured account id: `check` asks `whoami`, which names the backend."""
    config = cfg(world)
    doc = json.loads(config.read_text())
    del doc["me"]
    config.write_text(json.dumps(doc))
    return config


def test_a_check_on_a_gitlab_host_makes_no_reviews_call_and_marks_stored_reviews_deleted(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    config = whoami_cfg(world)
    world.fakes.script(
        "forgectl", "whoami", json=builders.forgectl_whoami_hosts(HOST, ids={HOST: "acct-me"})
    )
    checked(world, capsys, config, [review(R1)], one_comment())
    assert len(world.fakes.calls("forgectl", "reviews")) == 1  # a github host: the read is made
    assert sql(world, "SELECT state FROM comments WHERE comment_id = ?", R1) == [("unhandled",)]
    world.fakes.script(
        "forgectl", "whoami",
        json=builders.forgectl_whoami_hosts(HOST, ids={HOST: "acct-me"}, backends={HOST: "gitlab"}),
    )  # fmt: skip
    checked(world, capsys, config, [], one_comment(), source=False)
    assert len(world.fakes.calls("forgectl", "reviews")) == 1  # no new call
    # the synthetic read is complete and empty, so a stored review record is marked deleted
    assert sql(world, "SELECT state FROM comments WHERE comment_id = ?", R1) == [("deleted",)]


def test_check_starts_a_round_for_a_pr_whose_only_work_is_a_review_body(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    on = cfg(world)
    checked(world, capsys, on, [review()])
    stored_ready(world, agent=True)
    doc = checked(world, capsys, on, [review()])
    (found,) = doc["prs"]
    assert found["started_round"] is not None
    assert sql(world, "SELECT state FROM comments WHERE comment_id = ?", R1) == [("unhandled",)]


def test_check_with_the_source_off_does_not_start_a_round_for_a_review_body(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    checked(world, capsys, cfg(world), [review()])
    stored_ready(world)
    doc = checked(world, capsys, cfg(world, on=False), [], source=False)
    (found,) = doc["prs"]
    assert found["started_round"] is None and found["state"] == "idle"


def test_check_applies_the_off_switch_at_its_start_without_any_pr_read(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    checked(world, capsys, cfg(world), [review()])
    assert sql(world, "SELECT count(*) FROM review_bodies_since") == [(1,)]
    # the host answers nothing for the PR (no listed PR): the off-switch still ran
    script_prs(world.fakes, [])
    world.fakes.script(  # the stored PR is not listed: `show` learns it is still open
        "forgectl", "show", json=builders.forgectl_show(pr=PR7), match={"positionals": {"pr": PR7}}
    )
    code, _, _ = run(capsys, "check", config=cfg(world, on=False))
    assert code == 0
    assert sql(world, "SELECT state FROM comments WHERE comment_id = ?", R1) == [("seen",)]
    assert sql(world, "SELECT count(*) FROM review_bodies_since") == [(0,)]


def test_check_dry_run_writes_nothing_and_still_excludes_review_bodies(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    checked(world, capsys, cfg(world), [review()])
    stored_ready(world)
    before = sql(world, "SELECT comment_id, state, rev FROM comments")
    since = sql(world, "SELECT repo, since FROM review_bodies_since")
    code, doc, _ = run(capsys, "check", "--dry-run", config=cfg(world, on=False))
    assert code == 0 and doc["dry_run"] is True
    assert sql(world, "SELECT comment_id, state, rev FROM comments") == before
    assert sql(world, "SELECT repo, since FROM review_bodies_since") == since
    (item,) = doc["prs"]
    assert item["state"] == "idle"  # the unhandled review is excluded in memory


def test_the_first_command_with_the_source_on_sets_the_watermark_and_older_reviews_are_seen(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    on = cfg(world)
    old = review(R1, "old", submitted_at="2000-01-01T00:00:00Z")
    checked(world, capsys, on, [old, review(R2, "new")])
    assert dict(sql(world, "SELECT comment_id, state FROM comments")) == {
        R1: "seen",
        R2: "unhandled",
    }


# ---- respond --------------------------------------------------------------------------------


def prepared_reviews(world: World, capsys: pytest.CaptureFixture[str], config: Path) -> None:
    checked(world, capsys, config, [review()])
    stored_ready(world)
    world.fakes.install()


def test_respond_dry_run_lists_a_review_body(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    on = cfg(world)
    prepared_reviews(world, capsys, on)
    code, doc, _ = respond_cmd(capsys, on, "--dry-run")
    assert code == 0 and doc["comment_ids"] == [R1] and doc["dry_run"] is True


def test_respond_dry_run_is_nothing_to_respond_with_the_source_off(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    prepared_reviews(world, capsys, cfg(world))
    before = sql(world, "SELECT comment_id, state FROM comments")
    code, doc, _ = respond_cmd(capsys, cfg(world, on=False), "--dry-run")
    assert code == 22 and doc["error"]["code"] == "nothing_to_respond"
    assert sql(world, "SELECT comment_id, state FROM comments") == before  # nothing written


def test_respond_dry_run_with_a_failed_reviews_read_excludes_the_records(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    on = cfg(world)
    prepared_reviews(world, capsys, on)
    sql(world, "UPDATE prs SET review_records_current = 0")
    code, doc, _ = respond_cmd(capsys, on, "--dry-run")
    assert code == 22 and doc["error"]["code"] == "nothing_to_respond"


def test_respond_with_the_source_off_applies_the_off_switch_and_is_nothing_to_respond(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    prepared_reviews(world, capsys, cfg(world))
    from tests.test_respond import script_reads as respond_reads

    respond_reads(world, [])
    code, doc, _ = respond_cmd(capsys, cfg(world, on=False))
    assert code == 22 and doc["error"]["code"] == "nothing_to_respond"
    assert sql(world, "SELECT state FROM comments WHERE comment_id = ?", R1) == [("seen",)]
    assert sql(world, "SELECT count(*) FROM review_bodies_since") == [(0,)]
    assert world.fakes.calls("forgectl", "reviews")[1:] == []  # the source was off: no new read


def test_respond_with_the_source_on_answers_a_review_body(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    on = cfg(world)
    prepared_reviews(world, capsys, on)
    from tests.test_respond import script_reads as respond_reads

    world.drop_tool("jobsctl")
    respond_reads(world, [])
    script_reviews(world, review())
    code, doc, err = respond_cmd(capsys, on)
    assert code == 0 and doc["comment_ids"] == [R1], (doc, err)


# ---- the hook comment_count -------------------------------------------------------------------


def test_the_pre_round_hook_counts_review_bodies(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    script, saved = recorder(world, "pre")
    config = cfg(world, hooks={"pre-round": [{"cmd": script}]})
    checked(world, capsys, config, [review()], one_comment())
    stored_ready(world, agent=True)
    checked(world, capsys, config, [review()], one_comment())
    payload = json.loads(saved.read_text())
    assert (payload["pr"], payload["comment_count"]) == (PR7, 2)  # the comment and the review


# ---- the pending record: review replies and no_reply_comment_ids ------------------------------


def with_review(env: Env, rid: str = R1) -> str:
    stored = get_pr(env.store.conn, env.pr)
    assert stored is not None
    read = ReadReview(
        rid, builders.REVIEWER["id"], "reviewer-one", False, "changes_requested", None,
        LATER, "rework this", False,
    )  # fmt: skip
    env.hs.record_read(
        stored,
        CommentRead(
            env.pr, builders.HEAD_A, False, (), {},
            reviews=ReviewRead(env.pr, builders.HEAD_A, True, (read,)),
            review_verdicts={rid: ELIGIBLE}, review_since=0.0,
        ),
    )  # fmt: skip
    return rid


def test_a_delivered_review_without_a_reply_is_a_no_reply_comment(env: Env) -> None:
    rid = with_review(env)
    record_id = record(env, ids=(C1, rid))
    found = pending.get_record(env.store.conn, record_id)
    assert found is not None and found.no_reply_comment_ids == (rid,)
    assert [r.comment_id for r in found.replies] == [C1]


def test_a_reply_to_a_review_has_no_thread_and_prints_null(env: Env) -> None:
    rid = with_review(env)
    record_id = record(env, artifact(replies=(Reply(rid, "Reworked."),)), ids=(C1, rid))
    assert sql_row(env, record_id) == [(rid, None)]  # NULL, never the review row's ''
    found = pending.get_record(env.store.conn, record_id)
    assert found is not None and found.replies[0].thread_id is None
    assert env.store.source is not None
    shown = recordview.pending_object(found, pending.read_text(env.store.source, found))
    assert shown["replies"][0]["thread_id"] is None
    assert found.no_reply_comment_ids == (C1,)


def test_a_stored_empty_thread_id_never_reaches_the_output(env: Env) -> None:
    rid = with_review(env)
    record_id = record(env, artifact(replies=(Reply(rid, "Reworked."),)), ids=(C1, rid))
    with env.store.transaction() as conn:  # a record written by an older writer held ''
        conn.execute("UPDATE record_replies SET thread_id = '' WHERE record = ?", (record_id,))
    found = pending.get_record(env.store.conn, record_id)
    assert found is not None and env.store.source is not None
    shown = recordview.pending_object(found, pending.read_text(env.store.source, found))
    assert shown["replies"][0]["thread_id"] is None


def sql_row(env: Env, record_id: str) -> list[tuple[Any, ...]]:
    return env.store.conn.execute(
        "SELECT comment_id, thread_id FROM record_replies WHERE record = ?", (record_id,)
    ).fetchall()


# ---- the job ----------------------------------------------------------------------------------


@pytest.mark.fakes_may_remain  # the autouse `agent-spawn list` answer is not asked for here
def test_a_job_does_not_select_a_review_record_its_own_read_no_longer_returns(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    script_reviews(world)  # the check that makes the round reads reviews too
    sc = make_round(world, capsys, comments=[], review_bodies={"enabled": True})
    sc.sql(
        "INSERT INTO comments (pr, comment_id, thread_id, author_id, author_login, created_at,"
        " host_updated_at, body_sha256, body_file, body_bytes, first_seen_at, body_seen_at, state,"
        " eligible, thread_resolved, kind, review_state) VALUES"
        " (?, ?, '', 'a', 'reviewer-one', ?, ?, ?, NULL, 1, 1, 1, 'unhandled', 1, 0, 'review',"
        " 'commented')",
        PR7, R1, LATER, LATER, "0" * 64,
    )  # fmt: skip
    sc.sql("UPDATE prs SET review_records_current = 1")
    job_reads(sc, [])
    script_reviews(world)  # the review was deleted since: a complete read without it
    assert sc.job() == 0
    assert sc.round()["cancel_reason"] == "nothing_to_respond"
    assert sc.comment_states()[R1] == "deleted"


@pytest.mark.fakes_may_remain
def test_a_job_start_with_an_old_forgectl_and_the_source_on_is_tool_too_old(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """R15 (12f): the job holds forgectl to the higher minimum while the source is on."""
    from tests.test_validate import stub_version

    script_reviews(world)
    sc = make_round(world, capsys, comments=[], review_bodies={"enabled": True})
    stub_version(world, "forgectl", "forgectl 0.56.0")
    assert sc.job() == 12
    assert sc.round()["state"] == "queued"
