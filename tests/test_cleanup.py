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

from review_respond import cleanup as cleanup_mod
from review_respond import lineage
from review_respond.audit import JsonlFile, LogWriter
from review_respond.cleanup import Cleanup
from review_respond.errors import CliError
from review_respond.gateway import Gateway, GatewayError, Result, Wtctl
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
    assert ("unknown_throwaway", "--force") in warnings(store)
    assert rows(store) == {"--force": ("skipped", 0)}


# ---- the answers of wtctl ----------------------------------------------------------------------


def test_in_use_is_retried_every_pass_without_a_warning_until_it_succeeds(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "failed")
    assert env.lease is not None
    for n in range(1, 3):
        script_show(fakes, WT1, rid)
        script_remove(fakes, WT1, exit=20, reason="in_use")
        report = cleaner.run_pr(env.lease, env.pr)
        assert report.in_use == [WT1] and report.removed == []
        assert rows(store) == {WT1: ("pending", n)}
    assert warnings(store) == []
    script_show(fakes, WT1, rid)
    script_remove(fakes, WT1, rid)
    assert cleaner.run_pr(env.lease, env.pr).removed == [WT1]
    assert rows(store) == {WT1: ("removed", 2)}


def test_many_in_use_passes_report_stuck_once_and_keep_retrying(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "failed")
    assert env.lease is not None
    for _ in range(6):
        script_show(fakes, WT1, rid)
        script_remove(fakes, WT1, exit=20, reason="in_use")
        cleaner.run_pr(env.lease, env.pr)
    assert warnings(store) == [("throwaway_stuck", WT1)]
    assert rows(store) == {WT1: ("pending", 6)}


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
    assert rows(store) == {WT1: ("removed", 0)}
    shows = len(fakes.calls("wtctl", "show"))
    assert cleaner.run_pr(env.lease, env.pr).removed == []
    assert len(fakes.calls("wtctl", "show")) == shows  # a finished throwaway is never asked again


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
    total = 23  # the documented bound is 20 throwaways per PR and pass
    for n in range(total):
        tag = chr(ord("a") + n // 26) + chr(ord("a") + n % 26)
        ended(env, "failed", wt=f"wt-tttttt{tag}", agent=f"ag-ffffff{tag}")
    fakes.script("wtctl", "show", json=record(WT1, "rd-aaaaaaaa"), times=None, schema=False)
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert len(fakes.calls("wtctl", "show")) == 20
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


# ---- review round 1: bounded lease hold, starvation, hardened verdicts -------------------------


def res(code: int = 0, doc: Any = None, **kw: Any) -> Result:
    return Result(argv=("wtctl",), returncode=code, stdout="", stderr="", json=doc, **kw)


class StubWtctl:
    """A wtctl whose answers are code, for timeouts, overflow and lease timing. ``show`` answers
    the ``ours`` record of the round that recorded the id unless ``on_show`` says otherwise."""

    def __init__(self, store: Store, *, on_show: Any = None, on_remove: Any = None) -> None:
        self.store = store
        self.on_show = on_show
        self.on_remove = on_remove
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def show(self, selector: str, **kw: Any) -> Result:
        self.calls.append(("show", selector, kw))
        if self.on_show is not None:
            return self.on_show(selector)  # type: ignore[no-any-return]
        (rid,) = self.store.conn.execute(
            "SELECT id FROM rounds WHERE throwaway_id = ?", (selector,)
        ).fetchone()
        return res(0, record(selector, rid))

    def remove(self, selector: str, **kw: Any) -> Result:
        self.calls.append(("remove", selector, kw))
        if self.on_remove is not None:
            return self.on_remove(selector)  # type: ignore[no-any-return]
        return res(0, removed(selector))

    def list(self, **_kw: Any) -> Result:
        return res(0, list_doc())

    def of(self, command: str) -> list[str]:
        return [c[1] for c in self.calls if c[0] == command]


def many(env: Env, count: int) -> list[str]:
    """``count`` failed rounds, each with its own fork and throwaway; the throwaway ids."""
    out = []
    for n in range(count):
        tag = chr(ord("a") + n // 26) + chr(ord("a") + n % 26)
        ended(env, "failed", wt=f"wt-tttttt{tag}", agent=f"ag-ffffff{tag}")
        out.append(f"wt-tttttt{tag}")
    return out


def test_a_throwaway_that_stays_pending_cannot_starve_the_ones_behind_it(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    wts = many(env, 21)
    stub = StubWtctl(store, on_remove=lambda wt: res(20, wt_error("refused", "held")))
    cleaner.wtctl = stub  # type: ignore[assignment]
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    first = stub.of("show")
    assert len(first) == 20
    cleaner.run_pr(env.lease, env.pr)
    never = (set(wts) - set(first)).pop()
    assert stub.of("show")[20] == never  # the 21st is the first one looked at in pass two


def test_a_pass_stops_when_its_time_budget_is_spent(
    env: Env, store: Store, cleaner: Cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    wts = many(env, 3)
    clock = [0.0]
    monkeypatch.setattr(cleanup_mod, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(cleanup_mod, "PR_BUDGET", 5.0)

    def slow_remove(wt: str) -> Result:
        clock[0] += 2.0  # each call takes two seconds: 4 s per throwaway
        return res(20, wt_error("in_use", "in_use"))

    def slow_show(wt: str) -> Result:
        clock[0] += 2.0
        (rid,) = store.conn.execute(
            "SELECT id FROM rounds WHERE throwaway_id = ?", (wt,)
        ).fetchone()
        return res(0, record(wt, rid))

    stub = StubWtctl(store, on_show=slow_show, on_remove=slow_remove)
    cleaner.wtctl = stub  # type: ignore[assignment]
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    # the first throwaway ends at 4 s; the second starts with 1 s left, its show ends at 6 s and
    # no remove is started
    assert len(stub.of("show")) == 2 and len(stub.of("remove")) == 1
    clock[0] = 0.0
    cleaner.run_pr(env.lease, env.pr)
    third = next(wt for wt in wts if wt not in {c for c in stub.of("show")[:2]})
    assert third in stub.of("show")[2:]  # the one never looked at is reached in the next pass


def test_the_cleanup_budget_is_twelve_seconds_and_each_call_ten() -> None:
    assert (cleanup_mod.PR_BUDGET, cleanup_mod.CALL_TIMEOUT) == (12.0, 10.0)


def test_each_call_gets_no_more_time_than_the_budget_has_left(
    env: Env, store: Store, cleaner: Cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    many(env, 3)
    clock = [0.0]
    monkeypatch.setattr(cleanup_mod, "_monotonic", lambda: clock[0])

    def show(wt: str) -> Result:
        clock[0] += 9.0  # a slow answer: 3 s of the budget are left for the remove
        (rid,) = store.conn.execute(
            "SELECT id FROM rounds WHERE throwaway_id = ?", (wt,)
        ).fetchone()
        return res(0, record(wt, rid))

    def remove(wt: str) -> Result:
        clock[0] += stub.calls[-1][2]["timeout"]  # the call takes all it is given
        return res(-15, None, timed_out=True)

    stub = StubWtctl(store, on_show=show, on_remove=remove)
    cleaner.wtctl = stub  # type: ignore[assignment]
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert stub.calls[0][2] == {"timeout": 10.0}  # a fresh budget: the usual call timeout
    assert stub.calls[1][2]["timeout"] == pytest.approx(3.0)  # what the budget has left
    assert clock[0] <= cleanup_mod.PR_BUDGET + 0.5  # the whole pass stays inside the budget


def test_a_budget_spent_between_show_and_remove_leaves_the_throwaway_pending(
    env: Env, store: Store, cleaner: Cleanup, monkeypatch: pytest.MonkeyPatch
) -> None:
    many(env, 2)
    clock = [0.0]
    monkeypatch.setattr(cleanup_mod, "_monotonic", lambda: clock[0])

    def show(wt: str) -> Result:
        clock[0] += 11.5  # less than a second is left
        (rid,) = store.conn.execute(
            "SELECT id FROM rounds WHERE throwaway_id = ?", (wt,)
        ).fetchone()
        return res(0, record(wt, rid))

    stub = StubWtctl(store, on_show=show)
    cleaner.wtctl = stub  # type: ignore[assignment]
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert len(stub.of("show")) == 1 and stub.of("remove") == []  # the pass ends, nothing removed
    assert report.failed == [] and rows(store) == {}  # not a failure: no row, no warning
    assert warnings(store) == []


def test_a_hung_show_ends_the_pass_after_one_timeout(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    many(env, 3)
    stub = StubWtctl(store, on_show=lambda wt: res(-15, None, timed_out=True))
    cleaner.wtctl = stub  # type: ignore[assignment]
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert len(stub.calls) == 1 and stub.calls[0][2] == {"timeout": 10.0}
    assert len(report.failed) == 1
    assert sorted(v[1] for v in rows(store).values()) == [1]  # it counts as a pass without success


def test_a_hung_remove_ends_the_pass_after_one_timeout(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    many(env, 3)
    stub = StubWtctl(store, on_remove=lambda wt: res(-15, None, timed_out=True))
    cleaner.wtctl = stub  # type: ignore[assignment]
    assert env.lease is not None
    cleaner.run_pr(env.lease, env.pr)
    assert [c[0] for c in stub.calls] == ["show", "remove"]
    assert stub.calls[1][2] == {"actor": "auto:review-respond", "timeout": 10.0}
    assert [v[1] for v in rows(store).values()] == [1]
    assert any(code == "throwaway_remove_failed" for code, _ in warnings(store))


def test_a_lease_lost_between_show_and_remove_removes_nothing(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    ended(env, "failed")

    def show(wt: str) -> Result:
        with store.transaction() as conn:
            conn.execute("DELETE FROM leases")  # the lease goes while wtctl is asked
        return res(0, record(wt, rid))

    (rid,) = store.conn.execute("SELECT id FROM rounds").fetchone()
    stub = StubWtctl(store, on_show=show)
    cleaner.wtctl = stub  # type: ignore[assignment]
    assert env.lease is not None
    with pytest.raises(CliError) as err:
        cleaner.run_pr(env.lease, env.pr)
    assert err.value.code == "lease_lost"
    assert stub.of("remove") == []


@pytest.mark.parametrize("state", [["active"], {"a": 1}, None, 7])
def test_a_show_whose_state_is_not_a_string_is_unreadable(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes, state: Any
) -> None:
    rid = ended(env, "failed")
    fakes.script("wtctl", "show", json=record(WT1, rid) | {"state": state}, schema=False)
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.failed == [WT1] and fakes.calls("wtctl", "remove") == []
    assert rows(store) == {WT1: ("pending", 1)}


@pytest.mark.parametrize(
    "doc",
    [{}, {"error": {"code": "internal", "message": "x"}}, {"record": {}}, {"record": "x"}, [1]],
)
def test_an_answer_that_is_not_a_record_is_unreadable_not_foreign(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes, doc: Any
) -> None:
    ended(env, "failed")
    fakes.script("wtctl", "show", json=doc, schema=False)
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.failed == [WT1] and report.skipped == []
    assert rows(store) == {WT1: ("pending", 1)}  # retried, not a permanent skip
    assert ("throwaway_unreadable", WT1) in warnings(store)


def test_an_id_that_is_not_a_string_is_unreadable(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    rid = ended(env, "failed")
    fakes.script("wtctl", "show", json=record(WT1, rid) | {"id": ["x"]}, schema=False)
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).failed == [WT1]
    assert rows(store) == {WT1: ("pending", 1)}


def test_a_record_in_the_list_with_an_odd_state_cannot_abort_the_global_run(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    ended(env, "failed")
    fakes.script(
        "wtctl", "list", schema=False,
        json=list_doc(
            record("wt-throwaa4", "rd-zzzzzzzz") | {"state": {"a": 1}},
            record("wt-throwaa5", "rd-zzzzzzzy") | {"state": ["active"]},
            record(WT2, "rd-zzzzzzzx"),
        ),
    )  # fmt: skip
    state_file(store, "prompts", "rd-aaaaaaaa.md")  # the sweep after the list still runs
    report = global_run(store, cleaner)
    assert WT2 in report.unknown and len(report.swept) == 1


@pytest.mark.parametrize("which", ["show", "remove"])
def test_an_overflowing_answer_is_retried_not_decided(
    env: Env, store: Store, cleaner: Cleanup, which: str
) -> None:
    ended(env, "failed")
    over = res(-9, None, overflow=True)
    stub = StubWtctl(
        store,
        on_show=(lambda wt: over) if which == "show" else None,
        on_remove=(lambda wt: over) if which == "remove" else None,
    )
    cleaner.wtctl = stub  # type: ignore[assignment]
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert report.failed == [WT1] and report.removed == []
    assert rows(store) == {WT1: ("pending", 1)}
    if which == "remove":
        assert ("throwaway_remove_failed", f"{WT1}:overflow") in warnings(store)


def test_a_remove_that_cannot_run_is_a_failure_that_is_retried(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    ended(env, "failed")

    def boom(_wt: str) -> Result:
        raise GatewayError("wtctl is gone")

    cleaner.wtctl = StubWtctl(store, on_remove=boom)  # type: ignore[assignment]
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).failed == [WT1]
    assert rows(store) == {WT1: ("pending", 1)}
    assert ("throwaway_remove_failed", f"{WT1}:gateway") in warnings(store)


def test_a_throwaway_id_recorded_by_two_rounds_is_acted_on_for_one_only(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    ended(env, "failed", WT1, FORK1)
    ended(env, "failed", WT1, FORK2)
    first = store.conn.execute("SELECT id FROM rounds ORDER BY ended_at, id LIMIT 1").fetchone()[0]
    stub = StubWtctl(
        store,
        on_show=lambda wt: res(0, record(wt, first)),
        on_remove=lambda wt: res(20, wt_error("in_use", "in_use")),
    )
    cleaner.wtctl = stub  # type: ignore[assignment]
    assert env.lease is not None
    report = cleaner.run_pr(env.lease, env.pr)
    assert stub.of("show") == [WT1] and report.skipped == [WT1]  # the other round: never acted on
    assert ("unknown_throwaway", WT1) in warnings(store)
    assert store.conn.execute("SELECT round FROM throwaway_cleanups").fetchall() == [(first,)]
    cleaner.run_pr(env.lease, env.pr)
    assert stub.of("show") == [WT1, WT1]  # the owner is retried; the other is not selected


def test_a_cap_of_twenty_unknown_throwaways_are_warned_per_pass(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    ended(env, "failed")
    ids = [f"wt-uuuuuu{chr(97 + n // 26)}{chr(97 + n % 26)}" for n in range(25)]
    fakes.script("wtctl", "list", json=list_doc(*[record(i, "rd-zzzzzzzz") for i in ids]))
    report = global_run(store, cleaner)
    assert len(report.unknown) == 25
    assert [c for c, _ in warnings(store)].count("unknown_throwaway") == 20


def test_a_tombstoned_record_in_the_list_is_not_unknown(
    env: Env, store: Store, cleaner: Cleanup, fakes: Fakes
) -> None:
    ended(env, "failed")
    fakes.script(
        "wtctl", "list",
        json=list_doc(
            record(WT2, "rd-zzzzzzzz", state="removed", removed_at="2026-01-01T12:00:00Z"),
            record("wt-throwaa4", "rd-zzzzzzzz", state="forgotten"),
        ),
    )  # fmt: skip
    assert global_run(store, cleaner).unknown == []


def test_an_open_prs_base_fork_is_kept_after_its_latest_round_ended(
    env: Env, store: Store, cleaner: Cleanup
) -> None:
    rid = ended(env, "pending", wt=None)
    switch(env, rid)
    with store.transaction() as conn:
        conn.execute("UPDATE rounds SET state = 'confirmed', ended_at = 1 WHERE id = ?", (rid,))
    assert env.lease is not None
    assert cleaner.run_pr(env.lease, env.pr).marked == []
    assert states(env) == {FORK1: "base"}
    assert store.conn.execute("SELECT base_agent FROM prs").fetchone()[0] == FORK1


def test_cleanup_selects_by_round_state_until_records_exist(store: Store) -> None:
    tables = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master")}
    assert "records" not in tables, (
        "TODO(#29): cleanup selects by round state (the round throwaway and the role=clean"
        " checkouts); add the pushing-record guard or confirm round state still implies record"
        " state"
    )
