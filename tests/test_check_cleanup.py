"""`check` runs the cleanup (docs/interface.md: Cleanup, check step 5): throwaways of terminal
rounds are removed under their PR's lease, forks are marked and torn down in the same pass, a
held lease is skipped, and `--dry-run` calls nothing. Every sibling answer is scripted."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from review_respond.cleanup import Cleanup
from review_respond.cli import main
from review_respond.store import Store, open_state_dir, pr_digest, pr_lease_key
from tests.harness import builders
from tests.harness.agents import original
from tests.harness.plugin import World
from tests.harness.spawn_run import error_doc
from tests.harness.throwaways import list_doc, record, removed, wt_error
from tests.test_check import PR7, log_events, one_comment, script_comments, script_prs
from tests.test_job import Scene, after_launch, during, happy, make_round

WT = "wt-throwaa2"
FORK = "ag-fffffff2"


@pytest.fixture
def scene(world: World, capsys: pytest.CaptureFixture[str]) -> Scene:
    world.drop_tool("jobsctl")
    return make_round(world, capsys)


def end_round(sc: Scene, state: str = "failed") -> None:
    """The scene's round ended ``state`` with a recorded throwaway and fork."""
    extra = "failure_reason = 'agent_failed'," if state == "failed" else ""
    sc.sql(
        f"UPDATE rounds SET state = ?, {extra} ended_at = 1, throwaway_id = ?, agent_id = ?"
        " WHERE id = ?",
        state,
        WT,
        FORK,
        sc.rid,
    )
    sc.sql(
        "INSERT INTO forks (agent_id, pr, round, source, state, created_at, updated_at)"
        " VALUES (?, ?, ?, NULL, 'round', 1, 1)",
        FORK,
        PR7,
        sc.rid,
    )


def check(sc: Scene, capsys: pytest.CaptureFixture[str], *argv: str) -> int:
    """A pass that lists no PR (nothing is evaluated; housekeeping still runs)."""
    script_prs(sc.fakes, [])
    sc.fakes.script(  # the stored PR that is no longer listed is looked at once
        "forgectl", "show", json=builders.forgectl_show(head_sha="a" * 40), times=None,
        match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    code = main(["check", "--json", "--config", str(sc.config), *argv])
    capsys.readouterr()
    return code


def script_ok(sc: Scene, teardown: bool = True) -> None:
    sc.fakes.script("wtctl", "show", json=record(WT, sc.rid))
    sc.fakes.script("wtctl", "remove", json=removed(WT, sc.rid))
    if teardown:
        sc.fakes.script(
            "agent-spawn", "teardown",
            json={"agent": original(FORK, PR7), "worktrees": [], "warnings": []}, schema=False,
        )  # fmt: skip


def fork_state(sc: Scene) -> str:
    return str(sc.sql("SELECT state FROM forks")[0][0])


def cleanup_rows(sc: Scene) -> list[tuple[Any, ...]]:
    return sc.sql("SELECT throwaway_id, state, failed_passes FROM throwaway_cleanups")


def warnings(world: World) -> list[tuple[str, str | None]]:
    return [(e["code"], e.get("key")) for e in log_events(world) if e["event"] == "warning"]


@contextmanager
def holding(sc: Scene, key: str) -> Iterator[None]:
    store = Store.open(open_state_dir(sc.state), write=True, close_state=True)
    try:
        held = store.try_acquire(key, heartbeat=None)
        assert held is not None
        try:
            yield
        finally:
            held.release()
    finally:
        store.close()


def test_a_pass_removes_the_throwaway_and_tears_down_the_fork_of_a_failed_round(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    end_round(scene)
    script_ok(scene)
    scene.fakes.script("wtctl", "list", json=list_doc(record(WT, scene.rid)))
    assert check(scene, capsys) == 0
    assert cleanup_rows(scene) == [(WT, "removed", 0)]
    assert fork_state(scene) == "torn_down"
    assert [c.command for c in scene.fakes.calls("wtctl") if c.command != "--version"] == [
        "show", "remove", "list",
    ]  # fmt: skip


def test_the_next_pass_has_nothing_left_to_do(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    end_round(scene)
    script_ok(scene)
    scene.fakes.script("wtctl", "list", json=list_doc(), times=None)
    check(scene, capsys)
    before = len(scene.fakes.calls("wtctl", "remove")) + len(scene.fakes.calls("wtctl", "show"))
    check(scene, capsys)
    after = len(scene.fakes.calls("wtctl", "remove")) + len(scene.fakes.calls("wtctl", "show"))
    assert before == after == 2
    assert len(scene.fakes.calls("agent-spawn", "teardown")) == 1


def test_in_use_retries_next_pass_and_the_live_fork_is_stopped_first(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    end_round(scene)
    scene.fakes.script("wtctl", "list", json=list_doc(), times=None)
    scene.fakes.script("wtctl", "show", json=record(WT, scene.rid))
    scene.fakes.script("wtctl", "remove", json=wt_error("refused", "in_use"), exit=20)
    scene.fakes.script(
        "agent-spawn", "teardown", json=error_doc("refused", reason="live"), exit=20, schema=False
    )
    scene.fakes.script(
        "agent-spawn", "stop",
        json={"agent": original(FORK, PR7), "action": "stopped", "removed": False, "warnings": []},
        schema=False,
    )  # fmt: skip
    check(scene, capsys)
    assert cleanup_rows(scene) == [(WT, "pending", 1)]
    assert fork_state(scene) == "teardown_pending"
    script_ok(scene)
    check(scene, capsys)
    assert cleanup_rows(scene) == [(WT, "removed", 1)]
    assert fork_state(scene) == "torn_down"


def test_a_running_round_keeps_its_throwaway_and_fork(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    scene.sql(
        "UPDATE rounds SET state = 'running', started_at = 1, throwaway_id = ?, agent_id = ?",
        WT,
        FORK,
    )
    scene.sql(
        "INSERT INTO forks (agent_id, pr, round, source, state, created_at, updated_at)"
        " VALUES (?, ?, ?, NULL, 'round', 1, 1)",
        FORK,
        PR7,
        scene.rid,
    )
    scene.fakes.script("agent-spawn", "show", json={"error": 1}, exit=12, schema=False)
    scene.fakes.script("wtctl", "list", json=list_doc(record(WT, scene.rid)))
    assert check(scene, capsys) == 0
    assert scene.fakes.calls("wtctl", "remove") == []
    assert fork_state(scene) == "round"
    assert cleanup_rows(scene) == []


def test_a_held_pr_lease_skips_the_prs_cleanup_until_it_is_free(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    end_round(scene)
    scene.fakes.script("wtctl", "list", json=list_doc(), times=None)
    with holding(scene, pr_lease_key(pr_digest(PR7))):
        check(scene, capsys)
    assert scene.fakes.calls("wtctl", "remove") == []
    assert fork_state(scene) == "round" and cleanup_rows(scene) == []
    script_ok(scene)
    check(scene, capsys)
    assert cleanup_rows(scene) == [(WT, "removed", 0)] and fork_state(scene) == "torn_down"


def test_dry_run_calls_no_sibling_and_changes_nothing(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    end_round(scene)
    before = len(scene.fakes.calls())
    assert main(["check", "--dry-run", "--json", "--config", str(scene.config)]) == 0
    capsys.readouterr()
    assert len(scene.fakes.calls()) == before
    assert fork_state(scene) == "round" and cleanup_rows(scene) == []


def test_a_closed_prs_base_fork_is_torn_down_and_forgotten_by_the_pr(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    end_round(scene, "failed")
    scene.sql("DROP TRIGGER rounds_terminal_is_immutable")
    scene.sql("UPDATE rounds SET throwaway_id = NULL")
    scene.sql("UPDATE forks SET state = 'base'")
    scene.sql("UPDATE prs SET host_state = 'merged', base_agent = ?", FORK)
    scene.fakes.script(
        "agent-spawn",
        "teardown",
        json={"agent": original(FORK, PR7), "worktrees": [], "warnings": []},
        schema=False,
    )
    assert check(scene, capsys) == 0
    assert fork_state(scene) == "torn_down"
    assert scene.sql("SELECT base_agent FROM prs") == [(None,)]


def test_an_unknown_throwaway_is_a_warning_in_a_full_pass_and_nothing_more(
    scene: Scene, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    end_round(scene)
    scene.sql("UPDATE forks SET state = 'torn_down'")
    scene.sql("UPDATE throwaway_cleanups SET state = state")  # the table exists
    scene.fakes.script("wtctl", "show", json=record(WT, scene.rid))
    scene.fakes.script("wtctl", "remove", json=removed(WT, scene.rid))
    scene.fakes.script("wtctl", "list", json=list_doc(record("wt-other222", "rd-zzzzzzzz")))
    check(scene, capsys)
    assert ("unknown_throwaway", "wt-other222") in warnings(world)
    assert [c.argv[0] for c in scene.fakes.calls("wtctl") if c.command == "remove"] == ["remove"]
    assert len(scene.fakes.calls("wtctl", "remove")) == 1  # only the recorded one


def test_a_failing_wtctl_is_a_warning_and_the_forks_are_still_torn_down(
    scene: Scene, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    end_round(scene)
    scene.fakes.script("wtctl", "show", json=wt_error("internal"), exit=12)
    scene.fakes.script("wtctl", "list", json=list_doc(), times=None)
    scene.fakes.script(
        "agent-spawn",
        "teardown",
        json={"agent": original(FORK, PR7), "worktrees": [], "warnings": []},
        schema=False,
    )
    assert check(scene, capsys) == 0
    assert ("throwaway_unreadable", WT) in warnings(world)
    assert cleanup_rows(scene) == [(WT, "pending", 1)]
    assert fork_state(scene) == "torn_down"


def test_a_fork_of_a_terminal_round_without_a_throwaway_is_marked_by_the_pass(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    end_round(scene)
    scene.sql("DROP TRIGGER rounds_terminal_is_immutable")
    scene.sql("UPDATE rounds SET throwaway_id = NULL")  # nothing for the throwaway rule to do
    scene.fakes.script("agent-spawn", "teardown", json=error_doc("internal"), exit=12,
                       schema=False)  # fmt: skip
    assert check(scene, capsys) == 0
    assert fork_state(scene) == "teardown_pending"  # marked by prs_with_work's fork branch
    assert scene.fakes.calls("wtctl", "show") == []


def test_check_for_one_pr_cleans_that_pr_and_skips_the_state_wide_steps(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    end_round(scene)
    scene.fakes.script(
        "forgectl", "show", json=builders.forgectl_show(head_sha="a" * 40),
        match={"positionals": {"pr": PR7}},
    )  # fmt: skip
    script_comments(scene.fakes, PR7, one_comment())
    script_ok(scene, teardown=False)
    scene.fakes.script("agent-spawn", "list", json={"agents": []}, schema=False)
    assert main(["check", "--pr", PR7, "--json", "--config", str(scene.config)]) == 0
    capsys.readouterr()
    assert cleanup_rows(scene) == [(WT, "removed", 0)]
    assert fork_state(scene) == "teardown_pending"  # torn down by the next full pass
    assert scene.fakes.calls("wtctl", "list") == []
    json.dumps(cleanup_rows(scene))


# ---- the job runs it for its own PR once its round is terminal ----------------------------------


@pytest.fixture
def job_scene(world: World, capsys: pytest.CaptureFixture[str]) -> Scene:
    return make_round(world, capsys)


def test_a_job_that_ends_its_round_removes_the_throwaway_and_marks_the_fork(
    job_scene: Scene,
) -> None:
    after_launch("failed")(job_scene)
    code = job_scene.job()
    assert job_scene.round()["state"] == "failed"
    (rm,) = job_scene.calls("wtctl", "remove")
    assert rm.positionals["selector"] == "wt-throwaa2"
    assert job_scene.sql("SELECT state FROM throwaway_cleanups") == [("removed",)]
    assert job_scene.sql("SELECT state FROM forks") == [("teardown_pending",)]
    assert job_scene.calls("agent-spawn", "teardown") == []  # the next check tears it down
    assert code in (1, 12)


def test_a_failing_cleanup_never_changes_the_jobs_exit_code(job_scene: Scene) -> None:
    after_launch("failed")(job_scene)
    job_scene.fakes.script(
        "wtctl", "show", json=record("wt-throwaa2", job_scene.rid),
        match={"positionals": {"selector": "wt-throwaa2"}},
    )  # fmt: skip
    job_scene.fakes.script(
        "wtctl", "remove", json=wt_error("internal"), exit=12,
        match={"positionals": {"selector": "wt-throwaa2"}},
    )  # fmt: skip
    assert job_scene.job() == 12  # as without the cleanup (the wait-18 row of test_job)
    assert job_scene.sql("SELECT state, failed_passes FROM throwaway_cleanups") == [("pending", 1)]
    assert ("throwaway_remove_failed", "wt-throwaa2:12") in warnings(job_scene.world)


def test_a_job_whose_round_ends_pending_cleans_nothing(job_scene: Scene) -> None:
    happy(job_scene)
    job_scene.job()
    assert job_scene.round()["state"] == "pending"
    # the cleanup removes nothing of the pending round (its record is open); the only remove is the diff stage's own
    # clean checkout, and nothing is listed
    removes = job_scene.calls("wtctl", "remove")
    assert [c.positionals["selector"] for c in removes] == ["wt-cleanaa2"]
    assert job_scene.calls("wtctl", "list") == []
    assert job_scene.sql("SELECT state FROM forks") == [("round",)]


def test_a_job_that_cannot_take_the_pr_lease_leaves_the_cleanup_to_check(
    job_scene: Scene, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    real = Cleanup.run_pr
    calls = spy_run_pr(monkeypatch)

    go = job_scene.world.root / "lease-held"
    after_launch("failed", wait_for=go)(job_scene)

    release = threading.Event()

    def hold() -> None:  # after the job's own use of the PR lease, while it waits for the agent
        store = Store.open(open_state_dir(job_scene.state), write=True, close_state=True)
        try:
            lease = store.try_acquire(pr_lease_key(pr_digest(PR7)), heartbeat=None)
            assert lease is not None
            go.touch()  # only now may the fake agent finish
            release.wait(timeout=60)
            lease.release()
        finally:
            store.close()

    t = during(job_scene, "agent-spawn", "wait", hold)
    assert job_scene.job() == 12
    assert calls == []  # no lease, no cleanup
    monkeypatch.setattr(Cleanup, "run_pr", real)
    release.set()
    t.join(timeout=60)
    assert job_scene.calls("wtctl", "remove") == []
    assert job_scene.sql("SELECT state FROM forks") == [("round",)]
    scripts = job_scene.fakes
    scripts.script(
        "wtctl", "show", json=record("wt-throwaa2", job_scene.rid),
        match={"positionals": {"selector": "wt-throwaa2"}},
    )  # fmt: skip
    script_prs(scripts, [])
    scripts.script("forgectl", "show", json=builders.forgectl_show(head_sha="a" * 40), times=None)
    assert main(["check", "--json", "--config", str(job_scene.config)]) == 0
    capsys.readouterr()
    assert job_scene.sql("SELECT state FROM throwaway_cleanups") == [("removed",)]
    assert job_scene.sql("SELECT state FROM forks") == [("torn_down",)]


def spy_run_pr(monkeypatch: pytest.MonkeyPatch, *, fail: bool = False) -> list[str]:
    calls: list[str] = []
    real = Cleanup.run_pr

    def spy(self: Cleanup, lease: Any, pr: str) -> Any:
        calls.append(pr)
        if fail:
            raise RuntimeError("cleanup broke")
        return real(self, lease, pr)

    monkeypatch.setattr(Cleanup, "run_pr", spy)
    return calls


def test_a_cleanup_that_raises_is_a_warning_and_leaves_the_exit_code_and_the_lease(
    job_scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    after_launch("failed")(job_scene)
    calls = spy_run_pr(monkeypatch, fail=True)
    code = job_scene.job()
    assert calls == [PR7] and code in (1, 12)
    assert ("job_cleanup_failed", "RuntimeError: cleanup broke") in warnings(job_scene.world)
    with holding(job_scene, pr_lease_key(pr_digest(PR7))):
        pass  # the PR lease was released


def test_a_job_whose_round_is_pending_never_runs_the_cleanup(
    job_scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = spy_run_pr(monkeypatch)
    happy(job_scene)
    job_scene.job()
    assert job_scene.round()["state"] == "pending" and calls == []
