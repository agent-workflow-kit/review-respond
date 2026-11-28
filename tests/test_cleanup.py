"""Cleanup of throwaways and forks (docs/interface.md: Cleanup, Fork lineage).

Throwaways are removed only for terminal rounds, only ids this tool recorded whose wtctl labels
match, only under the PR's lease; forks of terminal rounds and the base fork of a closed PR are
marked for teardown. Every wtctl answer here is scripted through the strict fakes.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_respond import lineage
from review_respond.audit import JsonlFile, LogWriter
from review_respond.cleanup import STUCK_AFTER, Cleanup
from review_respond.gateway import Gateway, Wtctl
from review_respond.store import Store, open_state_dir, pass_lease_key
from tests.harness import schemas
from tests.harness.clock import FakeClock
from tests.harness.fakes import Fakes
from tests.harness.throwaways import list_doc, record, removed, wt_error
from tests.test_lineage import FORK1, FORK2, ORIGINAL, round_with_fork, set_base, states, switch
from tests.test_rounds import Env

WT1, WT2 = "wt-throwaa2", "wt-throwaa3"
TERMINAL = ["failed", "escalated", "canceled", "confirmed", "rejected", "expired", "closed"]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    opened = Store.open(open_state_dir(tmp_path / "state" / "rr"), write=True, close_state=True)
    with opened.transaction() as conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('installed_at', ?)", ("2026-01-01T12:00:00Z",)
        )
    yield opened
    opened.close()


@pytest.fixture
def env(store: Store) -> Iterator[Env]:
    e = Env(store)
    set_base(e, ORIGINAL)
    yield e
    if e.lease is not None:
        e.lease.release()


@pytest.fixture
def cleaner(store: Store, gateway: Gateway) -> Cleanup:
    assert store.source is not None
    log = LogWriter(JsonlFile(store.source, "log.jsonl"), clock=FakeClock())
    return Cleanup(store, Wtctl(gateway), log)


def warnings(store: Store) -> list[tuple[str, str | None]]:
    assert store.source is not None
    path = store.source.path / "log.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        item = json.loads(line)
        schemas.validate("review-respond/log.json", item)
        out.append((item["code"], item.get("key")))
    return out


def ended(env: Env, end: str, wt: str | None = WT1, agent: str = FORK1) -> str:
    """A round with a recorded fork and throwaway, in state ``end`` by the documented path."""
    rid = round_with_fork(env, agent, "running")
    if wt is not None:
        env.rounds.record_throwaway(rid, wt)
    if end == "running":
        return rid
    if end == "failed":
        env.rounds.to_failed(rid, "agent_failed", counted=True)
    elif end == "escalated":
        env.rounds.to_escalated(rid, reason="r", summary="s", counted=True)
    elif end == "canceled":
        env.rounds.request_cancel(rid, "stopped")
        env.rounds.to_canceled(rid, counted=True)
    else:
        env.rounds.to_pending(rid)
        if end != "pending":
            with env.store.transaction() as conn:
                assert env.rounds.settle_pending(conn, rid, end)
    return rid


def script_show(fakes: Fakes, wt: str, rid: str | None, **kw: Any) -> None:
    fakes.script(
        "wtctl", "show", json=record(wt, rid, **kw), match={"positionals": {"selector": wt}}
    )


def script_remove(fakes: Fakes, wt: str, rid: str | None = None, exit: int = 0, **kw: Any) -> None:
    match = {"positionals": {"selector": wt}}
    if exit == 0:
        fakes.script("wtctl", "remove", json=removed(wt, rid), match=match)
    else:
        reason = kw.pop("reason", None)
        code = kw.pop("code", "refused")
        fakes.script("wtctl", "remove", json=wt_error(code, reason), exit=exit, match=match, **kw)


def rows(store: Store) -> dict[str, tuple[str, int]]:
    return {
        r[0]: (r[1], r[2])
        for r in store.conn.execute(
            "SELECT throwaway_id, state, failed_passes FROM throwaway_cleanups"
        )
    }


def remove_calls(fakes: Fakes) -> list[list[str]]:
    return [c.argv for c in fakes.calls("wtctl", "remove")]


# ---- removal -----------------------------------------------------------------------------------


@pytest.mark.parametrize("end", TERMINAL)
def test_a_terminal_rounds_throwaway_is_removed(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes, end: str
) -> None:
    rid = ended(env, end)
    script_show(fakes, WT1, rid)
    script_remove(fakes, WT1, rid)
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.removed == [WT1]
    assert [c.command for c in fakes.calls("wtctl")] == ["show", "remove"]
    assert remove_calls(fakes) == [
        ["remove", WT1, "--yes", "--actor", "auto:review-respond", "--json"]
    ]
    assert rows(store) == {WT1: ("removed", 0)}


def test_a_second_pass_does_nothing(env: Env, store: Store, cleaner: Cleanup, fakes: Fakes) -> None:
    rid = ended(env, "failed")
    script_show(fakes, WT1, rid)
    script_remove(fakes, WT1, rid)
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    before = len(fakes.calls("wtctl"))
    assert cleaner.run_pr(env.lease, env.pr).removed == []
    assert len(fakes.calls("wtctl")) == before


@pytest.mark.parametrize("live", ["running", "pending"])
def test_a_live_rounds_throwaway_is_never_touched(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes, live: str
) -> None:
    ended(env, live)
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert fakes.calls("wtctl") == []
    assert rows(store) == {}
    assert states(env) == {FORK1: "round"}


def test_a_queued_round_has_nothing_to_remove(env: Env, cleaner: Cleanup, fakes: Fakes) -> None:
    env.rounds.create(env.pr, base_agent_id=ORIGINAL)
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert fakes.calls("wtctl") == []


def test_only_the_terminal_round_of_two_loses_its_throwaway(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    done = ended(env, "failed", WT1, FORK1)
    ended(env, "pending", WT2, FORK2)
    script_show(fakes, WT1, done)
    script_remove(fakes, WT1, done)
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert [c[1] for c in remove_calls(fakes)] == [WT1]


def test_a_pending_label_of_a_live_confirmation_is_not_enough_to_remove(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "pending")
    # the wtctl record carries a pending= label naming an open record; the round is pending
    fakes.script("wtctl", "list", json=list_doc(record(WT1, rid, pending="rp-aaaaaaaa")))
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert global_run(store, cleaner).unknown == []
    assert fakes.calls("wtctl", "remove") == [] and fakes.calls("wtctl", "show") == []


# ---- recorded ids and labels -------------------------------------------------------------------


def test_a_recorded_id_whose_labels_name_another_round_is_skipped_for_good(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "failed")
    script_show(fakes, WT1, "rd-zzzzzzzz")  # forged: another round
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.skipped == [WT1] and report.removed == []
    assert fakes.calls("wtctl", "remove") == []
    assert rows(store) == {WT1: ("skipped", 0)}
    assert ("unknown_throwaway", WT1) in warnings(store)
    n = len(fakes.calls("wtctl"))
    cleaner.run_pr(env.lease, env.pr)
    assert len(fakes.calls("wtctl")) == n  # never asked again
    assert rid


@pytest.mark.parametrize(
    "over",
    [
        {"labels": []},
        {"labels": ["app=other", "role=round", "round={rid}"]},
        {"labels": ["app=review-respond", "role=clean", "round={rid}"]},
        {"labels": ["app=review-respond", "role=round"]},
        {"object_type": "worktree"},
        {"id": "wt-bbbbbbbb"},
    ],
)
def test_a_record_that_does_not_look_like_the_rounds_throwaway_is_not_removed(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes, over: dict[str, Any]
) -> None:
    rid = ended(env, "failed")
    over = {
        k: [x.replace("{rid}", rid) for x in v] if isinstance(v, list) else v
        for k, v in over.items()
    }
    doc = record(WT1, rid) | over
    fakes.script("wtctl", "show", json=doc, schema=False)  # forged: not necessarily valid
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert fakes.calls("wtctl", "remove") == []
    assert rows(store) == {WT1: ("skipped", 0)}


def test_an_unrecorded_throwaway_with_our_labels_is_never_selected(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "failed", wt=None)
    ended(env, "running", wt=WT1, agent=FORK2)  # a recorded one, so that wtctl is listed
    fakes.script("wtctl", "list", json=list_doc(record(WT2, rid)))
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    global_run(store, cleaner)
    assert fakes.calls("wtctl", "remove") == [] and fakes.calls("wtctl", "show") == []
    assert rows(store) == {}


def test_a_recorded_id_that_is_not_a_plain_identifier_is_not_sent_to_wtctl(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    ended(env, "failed", wt=WT1)
    with store.transaction() as conn:
        conn.execute("DROP TRIGGER rounds_terminal_is_immutable")
        conn.execute("UPDATE rounds SET throwaway_id = '--force'")
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert fakes.calls("wtctl") == []


# ---- the answers of wtctl ----------------------------------------------------------------------


def test_in_use_is_retried_every_pass_without_a_warning_until_it_succeeds(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "failed")
    assert env.lease is not None
    for n in range(1, STUCK_AFTER):
        script_show(fakes, WT1, rid)
        script_remove(fakes, WT1, exit=20, reason="in_use")
        report = cleaner.run_pr(env.lease, env.pr)
        assert report.in_use == [WT1] and report.removed == []
        assert rows(store) == {WT1: ("pending", n)}
    assert warnings(store) == []
    script_show(fakes, WT1, rid)
    script_remove(fakes, WT1, rid)
    assert cleaner.run_pr(env.lease, env.pr).removed == [WT1]
    assert rows(store) == {WT1: ("removed", STUCK_AFTER - 1)}


def test_many_in_use_passes_report_stuck_once_and_keep_retrying(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "failed")
    assert env.lease is not None
    for _ in range(STUCK_AFTER + 3):
        script_show(fakes, WT1, rid)
        script_remove(fakes, WT1, exit=20, reason="in_use")
        cleaner.run_pr(env.lease, env.pr)
    assert warnings(store) == [("throwaway_stuck", WT1)]
    assert rows(store) == {WT1: ("pending", STUCK_AFTER + 3)}


@pytest.mark.parametrize(
    ("exit_code", "reason", "key"),
    [(20, "held", "refused"), (20, "locked", "refused"), (12, None, "12"), (1, None, "1"),
     (99, None, "99")],
)  # fmt: skip
def test_a_refusal_or_failure_is_retried_and_warned_each_pass(
    env: Env,
    store: Store,
    cleaner: Cleanup,
    fakes: Fakes,
    exit_code: int,
    reason: str | None,
    key: str,
) -> None:
    rid = ended(env, "failed")
    script_show(fakes, WT1, rid)
    script_remove(fakes, WT1, exit=exit_code, reason=reason, schema=False)
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.failed == [WT1]
    assert rows(store) == {WT1: ("pending", 1)}
    assert ("throwaway_remove_failed", f"{WT1}:{key}") in warnings(store)


@pytest.mark.parametrize("code", [0, 10])
def test_a_throwaway_that_wtctl_no_longer_knows_counts_as_removed(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes, code: int
) -> None:
    rid = ended(env, "failed")
    script_show(fakes, WT1, rid)
    if code == 10:
        fakes.script("wtctl", "remove", json=wt_error("not_found"), exit=10)
    else:
        script_remove(fakes, WT1, rid)
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).removed == [WT1]
    assert rows(store) == {WT1: ("removed", 0)}


@pytest.mark.parametrize("how", ["not_found", "tombstone"])
def test_a_gone_record_is_removed_without_a_remove_call(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes, how: str
) -> None:
    rid = ended(env, "failed")
    if how == "not_found":
        fakes.script("wtctl", "show", json=wt_error("not_found"), exit=10)
    else:
        fakes.script(
            "wtctl",
            "show",
            json=record(WT1, rid, state="removed", removed_at="2026-01-01T12:00:00Z"),
        )
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).removed == [WT1]
    assert fakes.calls("wtctl", "remove") == []


@pytest.mark.parametrize("how", ["exit12", "notjson"])
def test_an_unreadable_show_decides_nothing_and_removes_nothing(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes, how: str
) -> None:
    ended(env, "failed")
    if how == "exit12":
        fakes.script("wtctl", "show", json=wt_error("internal"), exit=12)
    elif how == "notjson":
        fakes.script("wtctl", "show", stdout="not json", schema=False)
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.removed == [] and fakes.calls("wtctl", "remove") == []
    assert rows(store) == {WT1: ("pending", 1)}
    assert ("throwaway_unreadable", WT1) in warnings(store)


def test_hostile_sibling_output_never_changes_the_outcome(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "failed")
    script_show(fakes, WT1, rid)
    fakes.script("wtctl", "remove", stdout='ok\x1b[2J{"error": 1}', exit=0, schema=False)
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).removed == [WT1]  # exit 0 is the answer


def test_at_most_a_bounded_number_of_throwaways_per_pr_and_pass(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    from review_respond.cleanup import MAX_PER_PR

    total = MAX_PER_PR + 3
    for n in range(total):
        tag = chr(ord("a") + n // 26) + chr(ord("a") + n % 26)
        ended(env, "failed", wt=f"wt-tttttt{tag}", agent=f"ag-ffffff{tag}")
    fakes.script("wtctl", "show", json=record(WT1, "rd-aaaaaaaa"), times=None, schema=False)
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert len(fakes.calls("wtctl", "show")) == MAX_PER_PR
    cleaner.run_pr(env.lease, env.pr)
    assert len(fakes.calls("wtctl", "show")) == total  # the rest on the next pass
    assert len(rows(store)) == total


# ---- the lease ---------------------------------------------------------------------------------


def test_run_pr_needs_that_prs_own_lease(env: Env, store: Store, cleaner: Cleanup) -> None:
    held = store.try_acquire(pass_lease_key(), heartbeat=None)
    assert held is not None
    with pytest.raises(ValueError):
        cleaner.run_pr(held, env.pr)
    held.release()


def test_run_global_needs_the_pass_lease(env: Env, cleaner: Cleanup) -> None:
    assert env.lease is not None
    with pytest.raises(ValueError):
        cleaner.run_global(env.lease)


# ---- forks -------------------------------------------------------------------------------------


@pytest.mark.parametrize("end", TERMINAL)
def test_the_fork_of_a_terminal_round_is_marked_for_teardown(
    env: Env, store: Store, cleaner: Cleanup, end: str
) -> None:
    ended(env, end, wt=None)
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.marked == [FORK1]
    assert states(env) == {FORK1: "teardown_pending"}


@pytest.mark.parametrize("live", ["running", "pending"])
def test_the_fork_of_a_live_round_is_not_marked(env: Env, cleaner: Cleanup, live: str) -> None:
    ended(env, live, wt=None)
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).marked == []
    assert states(env) == {FORK1: "round"}


def test_the_pr_base_fork_and_the_original_agent_are_never_marked(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    rid = ended(env, "pending", wt=None)
    switch(env, rid)
    env.rounds.request_cancel  # noqa: B018 - the round is pending; the base fork is in state base
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert states(env) == {FORK1: "base"}
    assert lineage.get_fork(store.conn, ORIGINAL) is None


def test_a_round_fork_that_is_the_base_by_pointer_is_not_marked(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    ended(env, "failed", wt=None)
    with store.transaction() as conn:
        conn.execute("UPDATE prs SET base_agent = ?", (FORK1,))
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).marked == []


def test_the_base_fork_of_a_closed_pr_is_marked_and_the_pointer_cleared(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    rid = ended(env, "pending", wt=None)
    switch(env, rid)
    with store.transaction() as conn:
        conn.execute("UPDATE rounds SET state = 'confirmed', ended_at = 1 WHERE id = ?", (rid,))
        conn.execute("UPDATE prs SET host_state = 'merged'")
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.marked == [FORK1]
    assert states(env) == {FORK1: "teardown_pending"}
    assert store.conn.execute("SELECT base_agent FROM prs").fetchone()[0] is None


def test_the_original_base_of_a_closed_pr_is_left_alone(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    with store.transaction() as conn:
        conn.execute("UPDATE prs SET host_state = 'closed'")
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).marked == []
    assert store.conn.execute("SELECT base_agent FROM prs").fetchone()[0] == ORIGINAL


@pytest.mark.parametrize("live", ["queued", "running", "pending"])
def test_a_closed_prs_base_fork_waits_for_its_live_round(
    env: Env, store: Store, cleaner: Cleanup, live: str
) -> None:
    base_round = ended(env, "pending", wt=None)
    switch(env, base_round)
    with store.transaction() as conn:
        conn.execute(
            "UPDATE rounds SET state = 'confirmed', ended_at = 1 WHERE id = ?", (base_round,)
        )
        conn.execute("UPDATE prs SET host_state = 'closed'")
    if live == "queued":
        env.rounds.create(env.pr, base_agent_id=FORK1)
    else:
        ended(env, live, wt=None, agent=FORK2)
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert states(env)[FORK1] == "base"


def test_an_open_prs_base_fork_is_kept(env: Env, store: Store, cleaner: Cleanup) -> None:
    switch(env, ended(env, "pending", wt=None))
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert states(env) == {FORK1: "base"}


def test_marked_forks_are_what_the_teardown_pass_consumes(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    ended(env, "failed", wt=None)
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert [f.agent_id for f in lineage.list_forks(store.conn, state="teardown_pending")] == [FORK1]


# ---- unknown throwaways and files --------------------------------------------------------------


def global_run(store: Store, cleaner: Cleanup) -> Any:
    held = store.try_acquire(pass_lease_key(), heartbeat=None)
    assert held is not None
    try:
        return cleaner.run_global(held)
    finally:
        held.release()


def test_a_throwaway_of_an_unknown_round_is_warned_and_left(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    ended(env, "failed")
    fakes.script(
        "wtctl", "list",
        json=list_doc(
            record(WT2, "rd-zzzzzzzz"), record("wt-throwaa4", None, labels=["app=review-respond"])
        ),
        match={"flags": {"--label": ["app=review-respond"]}},
    )  # fmt: skip
    report = global_run(store, cleaner)
    assert sorted(report.unknown) == sorted([WT2, "wt-throwaa4"])
    assert ("unknown_throwaway", WT2) in warnings(store)
    assert fakes.calls("wtctl", "remove") == []
    (call,) = fakes.calls("wtctl", "list")
    assert "--throwaways" in call.argv and "app=review-respond" in call.argv


def test_a_throwaway_of_a_known_round_is_not_unknown(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "failed")
    fakes.script("wtctl", "list", json=list_doc(record(WT1, rid)))
    assert global_run(store, cleaner).unknown == []


def test_without_any_recorded_throwaway_wtctl_is_not_asked(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    ended(env, "failed", wt=None)
    global_run(store, cleaner)
    assert fakes.calls("wtctl") == []


def test_an_unreadable_list_is_a_warning_only(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    ended(env, "failed")
    fakes.script("wtctl", "list", stdout="nope", schema=False)
    global_run(store, cleaner)
    assert ("throwaway_list_failed", None) in warnings(store)


def state_file(store: Store, sub: str, name: str, data: bytes = b"x") -> Path:
    assert store.source is not None
    return store.source.write_private_file(sub, name, data)


def test_temp_files_of_terminal_and_unknown_rounds_are_swept_and_live_ones_kept(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    dead = ended(env, "failed", wt=None)
    live = ended(env, "running", wt=None, agent=FORK2)
    kept = [
        state_file(store, "prompts", f"{live}.md"),
        state_file(store, "profiles", f"{live}.json"),
    ]
    gone = [
        state_file(store, "prompts", f"{dead}.md"),
        state_file(store, "profiles", f"{dead}.json"),
        state_file(store, "prompts", "rd-aaaaaaaa.md"),
    ]
    other = state_file(store, "prompts", "notes.txt")
    report = global_run(store, cleaner)
    assert not any(p.exists() for p in gone)
    assert all(p.exists() for p in [*kept, other])
    assert len(report.swept) == 3


def test_a_detached_jobs_output_of_a_terminal_round_is_swept(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    dead = ended(env, "failed", wt=None)
    out = state_file(store, "jobs", f"{dead}.log")
    global_run(store, cleaner)
    assert not out.exists()


def test_a_planted_symlink_is_unlinked_never_followed(
    env: Env, store: Store, cleaner: Cleanup, tmp_path: Path
) -> None:
    target = tmp_path / "precious"
    target.write_text("keep")
    state_file(store, "prompts", "seed")
    assert store.source is not None
    link = store.source.path / "prompts" / "rd-aaaaaaaa.md"
    os.symlink(target, link)
    global_run(store, cleaner)
    assert not link.is_symlink() and target.read_text() == "keep"


def test_an_undeletable_file_is_a_warning_not_a_failure(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    state_file(store, "prompts", "seed")
    assert store.source is not None
    (store.source.path / "prompts" / "rd-aaaaaaaa.md").mkdir()
    global_run(store, cleaner)
    assert ("temp_file_left", "prompts/rd-aaaaaaaa.md") in warnings(store)


def test_a_wtctl_that_cannot_be_run_decides_nothing(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    from review_respond.gateway import GatewayError

    ended(env, "failed")

    class Missing:
        def show(self, *_a: Any, **_k: Any) -> None:
            raise GatewayError("wtctl is not installed")

        remove = list = show

    cleaner.wtctl = Missing()  # type: ignore[assignment]
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).failed == [WT1]
    assert rows(store) == {WT1: ("pending", 1)}
    held = store.try_acquire(pass_lease_key(), heartbeat=None)
    assert held is not None
    cleaner.run_global(held)
    held.release()
    assert ("throwaway_list_failed", None) in warnings(store)
