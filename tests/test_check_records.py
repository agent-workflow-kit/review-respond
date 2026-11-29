"""`check` housekeeping ends pending records (docs/interface.md: check step 5, Reject, expiry and
closed PRs): expiry, closed or merged PRs, never a ``pushing`` or ``pushed`` record, and the
``remote_moved`` head comparison. Every sibling answer is scripted."""

from __future__ import annotations

import time
from typing import Any

import pytest

from review_respond.artifact import Artifact, Reply
from review_respond.cli import main
from review_respond.pending import insert_record, new_record_id, store_files
from review_respond.rounds import Rounds
from review_respond.store import Store, open_state_dir, pr_digest, pr_lease_key
from tests.harness import builders
from tests.harness.plugin import World
from tests.harness.throwaways import list_doc, record, wt_error
from tests.test_check import PR7, log_events, one_comment, script_comments, script_prs
from tests.test_check_cleanup import FORK, WT, holding, script_ok, warnings
from tests.test_job import Scene, make_round
from tests.test_pending import stored_diff
from tests.test_rounds import C1


@pytest.fixture
def scene(world: World, capsys: pytest.CaptureFixture[str]) -> Scene:
    world.drop_tool("jobsctl")
    return make_round(world, capsys)


def make_record(sc: Scene, *, ttl: float = 30 * 86400.0, now: float | None = None) -> str:
    """The scene's round started and turned into a pending record, as the job does."""
    art = Artifact("m", (Reply(C1, "Done."),), ("src/app.py",), (), "Rename x")
    stored = stored_diff()
    record_id = new_record_id()
    store = Store.open(open_state_dir(sc.state), write=True, close_state=True)
    try:
        lease = store.try_acquire(pr_lease_key(pr_digest(PR7)), heartbeat=None)
        assert lease is not None
        rounds = Rounds(lease)
        assert rounds.start(sc.rid, (C1,), head_sha=builders.HEAD_A).row.state == "running"
        assert store.source is not None
        files = store_files(store.source, record_id, stored, art)
        stamp = time.time() if now is None else now
        moved = rounds.to_pending(
            sc.rid,
            extra=lambda conn, row: insert_record(
                conn, record_id=record_id, round_id=sc.rid, repo="h/org/repo", artifact=art,
                stored=stored, files=files, delivered=row.comment_ids, ttl_seconds=ttl, now=stamp,
            ),
        )  # fmt: skip
        assert moved.changed
        lease.release()
    finally:
        store.close()
    return record_id


def check(
    sc: Scene,
    capsys: pytest.CaptureFixture[str],
    *,
    show_state: str = "open",
    listed: dict[str, Any] | None = None,
) -> int:
    """A pass: the PR is listed (``listed``) or learned from ``forgectl show`` (``show_state``)."""
    if listed is None:
        script_prs(sc.fakes, [])
    else:
        script_prs(sc.fakes, [listed])
        script_comments(sc.fakes, PR7, one_comment())
    sc.fakes.script(
        "forgectl", "show", json=builders.forgectl_show(state=show_state), times=None,
        match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    code = main(["check", "--json", "--config", str(sc.config)])
    capsys.readouterr()
    return code


def rec(sc: Scene) -> tuple[str, float | None, str]:
    row = sc.sql("SELECT state, ended_at, moved_head FROM records")[0]
    return row[0], row[1], row[2]


def states(sc: Scene) -> tuple[str, str]:
    return (
        str(sc.sql("SELECT state FROM records")[0][0]),
        str(sc.sql("SELECT state FROM rounds")[0][0]),
    )


def pending_events(world: World) -> list[tuple[str, str, str]]:
    return [
        (e["from"], e["to"], e["reason"])
        for e in log_events(world)
        if e["event"] == "pending_state"
    ]


def test_an_expired_record_ends_with_its_round_and_the_comments_stay_handled(
    scene: Scene, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    make_record(scene, ttl=60.0, now=1.0)
    assert check(scene, capsys) == 0
    assert states(scene) == ("expired", "expired")
    assert {r[0] for r in scene.sql("SELECT state FROM comments")} == {"handled"}
    assert pending_events(world) == [("pending", "expired", "expired")]


def test_a_record_that_has_not_expired_is_left_alone(
    scene: Scene, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    make_record(scene)
    assert check(scene, capsys) == 0
    assert states(scene) == ("pending", "pending")
    assert pending_events(world) == []


@pytest.mark.parametrize("host_state", ["closed", "merged"])
def test_a_closed_or_merged_pr_ends_its_pending_record(
    scene: Scene, capsys: pytest.CaptureFixture[str], world: World, host_state: str
) -> None:
    make_record(scene)
    assert check(scene, capsys, show_state=host_state) == 0
    assert states(scene) == ("closed", "closed")
    assert pending_events(world) == [("pending", "closed", "pr_closed")]
    # only end_record settles the round: the closed-PR sweep never flagged it
    assert scene.sql("SELECT cancel_requested_at, cancel_reason FROM rounds") == [(None, None)]


def test_a_pr_already_stored_closed_ends_its_record_without_a_host_call(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    make_record(scene)
    scene.sql("UPDATE prs SET host_state = 'closed'")
    assert check(scene, capsys) == 0
    assert states(scene) == ("closed", "closed")


def fail_listing(sc: Scene, capsys: pytest.CaptureFixture[str]) -> int:
    sc.fakes.script(
        "forgectl", "prs", json=builders.error_envelope("upstream_error", "boom"), exit=12,
        match={"flags": {"--host": builders.HOST}},
    )  # fmt: skip
    code = main(["check", "--json", "--config", str(sc.config)])
    capsys.readouterr()
    return code


def test_a_stored_closed_pr_is_not_acted_on_when_the_host_read_failed(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    make_record(scene)
    scene.sql("UPDATE prs SET host_state = 'closed'")
    assert fail_listing(scene, capsys) != 0
    assert states(scene) == ("pending", "pending")


def test_a_stored_closed_pr_is_not_acted_on_when_its_own_read_failed(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    make_record(scene)
    scene.sql("UPDATE prs SET host_state = 'closed'")
    script_prs(scene.fakes, [builders.pr_item(7)])  # the host listing succeeds ...
    scene.fakes.script(
        "forgectl", "comments", json=builders.error_envelope("upstream_error", "boom"), exit=12,
        match={"positionals": {"pr": PR7}},
    )  # fmt: skip  # ... but this PR's own read fails
    main(["check", "--json", "--config", str(scene.config)])
    capsys.readouterr()
    assert states(scene) == ("pending", "pending")


def test_expiry_needs_no_host_read(scene: Scene, capsys: pytest.CaptureFixture[str]) -> None:
    make_record(scene, ttl=60.0, now=1.0)
    scene.sql("UPDATE prs SET host_state = 'closed'")
    assert fail_listing(scene, capsys) != 0
    assert states(scene) == ("expired", "expired")


def test_expiry_wins_over_a_closed_pr(scene: Scene, capsys: pytest.CaptureFixture[str]) -> None:
    make_record(scene, ttl=60.0, now=1.0)
    scene.sql("UPDATE prs SET host_state = 'closed'")
    assert check(scene, capsys) == 0
    assert states(scene) == ("expired", "expired")


@pytest.mark.parametrize("state", ["pushing", "pushed"])
def test_a_pushing_or_pushed_record_is_never_ended_by_check(
    scene: Scene, capsys: pytest.CaptureFixture[str], world: World, state: str
) -> None:
    make_record(scene, ttl=60.0, now=1.0)  # long expired
    scene.sql("UPDATE records SET state = ?", state)
    scene.sql("UPDATE prs SET host_state = 'merged'")  # and closed
    assert check(scene, capsys, show_state="merged") == 0
    assert states(scene) == (state, "pending")
    assert pending_events(world) == []
    assert ("confirm_incomplete", scene.sql("SELECT id FROM records")[0][0]) in warnings(world)


def test_confirm_incomplete_is_not_raised_for_a_young_pushing_record(
    scene: Scene, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    make_record(scene)
    scene.sql("UPDATE records SET state = 'pushing'")
    assert check(scene, capsys) == 0
    assert all(code != "confirm_incomplete" for code, _ in warnings(world))


def test_a_held_pr_lease_leaves_the_record_for_the_next_pass(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    make_record(scene, ttl=60.0, now=1.0)
    with holding(scene, pr_lease_key(pr_digest(PR7))):
        assert check(scene, capsys) == 0
    assert states(scene) == ("pending", "pending")
    assert check(scene, capsys) == 0
    assert states(scene) == ("expired", "expired")


def test_ending_a_record_runs_the_cleanup_for_its_pr_in_the_same_pass(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    make_record(scene, ttl=60.0, now=1.0)
    scene.sql("UPDATE rounds SET throwaway_id = ?, agent_id = ? WHERE id = ?", WT, FORK, scene.rid)
    scene.sql(
        "INSERT INTO forks (agent_id, pr, round, source, state, created_at, updated_at)"
        " VALUES (?, ?, ?, NULL, 'round', 1, 1)",
        FORK, PR7, scene.rid,
    )  # fmt: skip
    script_ok(scene)
    assert check(scene, capsys) == 0
    assert states(scene) == ("expired", "expired")
    assert scene.sql("SELECT state FROM throwaway_cleanups") == [("removed",)]
    assert scene.sql("SELECT state FROM forks") == [("torn_down",)]


def test_the_cleanup_of_an_ended_records_pr_runs_once_per_pass(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    make_record(scene, ttl=60.0, now=1.0)
    scene.sql("UPDATE rounds SET throwaway_id = ? WHERE id = ?", WT, scene.rid)
    scene.fakes.script("wtctl", "list", json=list_doc(), times=None)
    scene.fakes.script("wtctl", "show", json=record(WT, scene.rid))
    scene.fakes.script("wtctl", "remove", json=wt_error("refused", "in_use"), exit=20)
    assert check(scene, capsys) == 0
    assert states(scene) == ("expired", "expired")
    assert scene.sql("SELECT failed_passes FROM throwaway_cleanups") == [(1,)]
    assert len(scene.fakes.calls("wtctl", "remove")) == 1


def test_a_second_pass_changes_nothing(
    scene: Scene, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    make_record(scene, ttl=60.0, now=1.0)
    assert check(scene, capsys) == 0
    first = scene.sql("SELECT state, ended_at, rev FROM records")
    assert check(scene, capsys) == 0
    assert scene.sql("SELECT state, ended_at, rev FROM records") == first
    assert len(pending_events(world)) == 1


def test_check_pr_ends_only_that_prs_record(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    make_record(scene, ttl=60.0, now=1.0)
    scene.fakes.script(
        "forgectl", "show", json=builders.forgectl_show(), times=None,
        match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    script_comments(scene.fakes, PR7, one_comment())
    assert main(["check", "--pr", PR7, "--json", "--config", str(scene.config)]) == 0
    capsys.readouterr()
    assert states(scene) == ("expired", "expired")


def test_dry_run_ends_nothing(scene: Scene, capsys: pytest.CaptureFixture[str]) -> None:
    make_record(scene, ttl=60.0, now=1.0)
    assert main(["check", "--dry-run", "--json", "--config", str(scene.config)]) == 0
    capsys.readouterr()
    assert states(scene) == ("pending", "pending")


# ---- remote_moved ----------------------------------------------------------------------------

MOVED = builders.HEAD_B


def moved_pass(sc: Scene, capsys: pytest.CaptureFixture[str], head: str) -> int:
    return check(sc, capsys, listed=builders.pr_item(7, head_sha=head))


def test_a_new_head_is_stored_once_and_warned_once(
    scene: Scene, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    make_record(scene)
    assert moved_pass(scene, capsys, MOVED) == 0
    assert rec(scene)[2] == MOVED
    assert moved_pass(scene, capsys, MOVED) == 0  # the same head: nothing more
    assert [c for c, _ in warnings(world) if c == "remote_moved"] == ["remote_moved"]
    assert states(scene) == ("pending", "pending")  # nothing else changes


def test_another_new_head_fires_again(scene: Scene, capsys: pytest.CaptureFixture[str]) -> None:
    make_record(scene)
    assert moved_pass(scene, capsys, MOVED) == 0
    assert moved_pass(scene, capsys, "c" * 40) == 0
    assert rec(scene)[2] == "c" * 40


def test_the_records_own_head_is_not_a_move(
    scene: Scene, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    make_record(scene)
    assert moved_pass(scene, capsys, builders.HEAD_A) == 0
    assert rec(scene)[2] is None
    assert all(code != "remote_moved" for code, _ in warnings(world))


def test_a_head_that_is_one_of_our_commits_is_not_a_move(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    make_record(scene)
    scene.sql("UPDATE records SET commit_shas = ?", f'["{MOVED}"]')
    assert moved_pass(scene, capsys, MOVED) == 0
    assert rec(scene)[2] is None


def test_a_record_without_a_diff_is_not_compared(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    make_record(scene)
    scene.sql("DROP TRIGGER records_origin_is_immutable")
    scene.sql("UPDATE records SET diff_sha256 = NULL, diff_file_sha256 = NULL")
    assert moved_pass(scene, capsys, MOVED) == 0
    assert rec(scene)[2] is None


@pytest.mark.parametrize("state", ["pushing", "pushed"])
def test_only_a_pending_record_is_compared(
    scene: Scene, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    make_record(scene)
    scene.sql("UPDATE records SET state = ?", state)
    assert moved_pass(scene, capsys, MOVED) == 0
    assert rec(scene)[2] is None
