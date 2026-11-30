"""``confirm`` through the CLI entry up to and including the push (docs/interface.md: Confirm order
step 7, Push, Record transitions): the sibling fakes, a real local bare repository for step 2's
``ls-remote`` and a scripted git for the push step (the real-git push is
``tests/test_confirm_push.py``). After a push it goes on to the replies
(``tests/test_confirm_replies.py``)."""

# ruff: noqa: F811
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from review_respond import confirm as confirm_mod
from review_respond import confirmpush
from review_respond.commitmsg import sanitize_message  # noqa: F401
from review_respond.pending import get_record
from review_respond.store import cas_update
from tests.harness.plugin import World
from tests.test_check import PR7, agent_spawn, sql  # noqa: F401  (autouse)
from tests.test_confirm import (  # noqa: F401  (_no_cleanup: autouse)
    HUMAN,
    _no_cleanup,
    arm,
    confirm,
    deliver,
    fc,
    make_remote,
    rec,
    script_comments,
    script_locate,
    script_pr,
    script_reply,
    stop_at_replies,
)
from tests.test_confirm_commit import stub_rebuild
from tests.test_confirm_push import NETDOWN, OK, TIMED_OUT, FakeGit
from tests.test_record_commands import C2, audit_lines, log_lines, set_state
from tests.test_rounds_cli import C1, HEAD, Harness, config, seeded, state  # noqa: F401

SHA = "c" * 40


@pytest.fixture
def cfg(world: World, seeded: Harness) -> Path:
    from tests.test_check import write_config

    return write_config(
        world,
        git={"user_name": "Cfg Name", "user_email": "cfg@example.test"},
        me={"name": "Ann", "accounts": {"git.example.test": "acct-me"}},
    )


def wire(monkeypatch: pytest.MonkeyPatch, fake: FakeGit) -> list[str]:
    calls: list[str] = []
    stub_rebuild(monkeypatch, calls)
    monkeypatch.setattr(confirm_mod, "commit_clean", lambda **kw: SHA)
    monkeypatch.setattr(confirmpush, "open_git", lambda gateway, root, home: fake)
    monkeypatch.setattr(confirmpush, "discard_clean", lambda c, lease, rec, wt: True)
    return calls


def prepare(world: World, seeded: Harness, **kw: Any) -> str:
    rid = arm(world, seeded, **kw)
    script_pr(world)
    URLS[id(world)] = make_remote(world)
    script_locate(world, URLS[id(world)])
    script_comments(world)
    return rid


URLS: dict[int, str] = {}


def test_a_confirm_pushes_the_commit_and_stops_at_the_replies_seam(
    world: World, capsys: pytest.CaptureFixture[str], cfg: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    fake = FakeGit(SHA, [HEAD], [OK])
    wire(monkeypatch, fake)
    rid = prepare(world, seeded)
    deliver(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, cfg, *HUMAN)
    assert code == 0, doc
    assert doc["state"] == "done" and doc["pushed"] is True and doc["replies_posted"] == 2
    got = rec(seeded, rid)
    assert got.state == "done" and got.commit_sha == SHA and got.commit_shas == (SHA,)
    (push_call,) = [c for c in fake.calls if c[0] == "push"]
    assert push_call[1]["ref"] == got.head_ref and push_call[1]["url"].endswith("remote.git")
    pushes = [a for a in audit_lines(world) if a["action"] == "push"]
    assert [a["phase"] for a in pushes] == ["attempted", "outcome"]
    assert pushes[1]["result"]["status"] == "ok" and pushes[1]["inputs"]["commit_sha"] == SHA
    moves = [(e["from"], e["to"]) for e in log_lines(world) if e["event"] == "pending_state"]
    assert moves == [("pending", "pushing"), ("pushing", "pushed"), ("pushed", "done")]
    assert len(fc(world, "forgectl", "comments")) == 1  # read once in step 2, used by Replies
    assert [c.flags["--to"] for c in fc(world, "pr-comment", "reply")] == [C1, C2]


def test_the_pre_push_decision_ids_are_in_the_push_audit_record(
    world: World, capsys: pytest.CaptureFixture[str], cfg: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    wire(monkeypatch, FakeGit(SHA, [HEAD], [OK]))
    rid = prepare(world, seeded)
    ids = ["aaaa1111-0000-0000-0000-000000000001", "aaaa1111-0000-0000-0000-000000000002"]

    def store_ids(ctx: Any, lease: Any, gateway: Any, record: Any) -> None:
        with lease.transaction() as conn:  # what the pre-push hooks store on the record
            fresh = get_record(conn, record.id)
            assert fresh is not None
            cas_update(
                conn, "records", "id", fresh.id, fresh.rev,
                {"decision_ids": json.dumps(ids)}, where={"state": "pending"},
            )  # fmt: skip

    monkeypatch.setattr(confirm_mod, "_pre_push", store_ids)
    confirm(capsys, rid, cfg, *HUMAN)
    assert get_record(seeded.store.conn, rid).decision_ids == tuple(ids)  # type: ignore[union-attr]
    attempted = [a for a in audit_lines(world) if a["action"] == "push"][0]
    assert attempted["decision_id"] == ids


def test_a_push_the_host_rejects_is_exit_12_push_failed_and_the_record_is_pending(
    world: World, capsys: pytest.CaptureFixture[str], cfg: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    from tests.test_confirm_push import REJECTED

    wire(monkeypatch, FakeGit(SHA, [HEAD, HEAD], [REJECTED]))
    rid = prepare(world, seeded)
    code, doc, _ = confirm(capsys, rid, cfg, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "push_failed"
    assert doc["state"] == "pending" and doc["pushed"] is False
    assert rec(seeded, rid).commit_shas == (SHA,)
    assert sql(
        world, "SELECT reason FROM outbox WHERE hook = 'post-attention' AND reason = 'push_failed'"
    ) == [("push_failed",)]


def test_a_moved_remote_at_push_time_is_exit_20_remote_moved(
    world: World, capsys: pytest.CaptureFixture[str], cfg: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    wire(monkeypatch, FakeGit(SHA, ["9" * 40], []))
    rid = prepare(world, seeded)
    code, doc, _ = confirm(capsys, rid, cfg, *HUMAN)
    assert code == 20 and doc["error"]["code"] == "refused"
    assert doc["error"]["reason"] == "remote_moved" and rec(seeded, rid).state == "pending"


@pytest.mark.fakes_may_remain
def test_a_timed_out_push_is_outcome_unknown_and_a_rerun_resumes_it(
    world: World, capsys: pytest.CaptureFixture[str], cfg: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    wire(monkeypatch, FakeGit(SHA, [HEAD, HEAD], [TIMED_OUT]))
    rid = prepare(world, seeded)
    code, doc, _ = confirm(capsys, rid, cfg, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "outcome_unknown"
    assert doc["state"] == "pushing" and rec(seeded, rid).commit_shas == (SHA,)
    # the rerun: the remote shows our commit (the push landed); nothing is pushed again
    again = FakeGit(SHA, [SHA], [])
    monkeypatch.setattr(confirmpush, "open_git", lambda gateway, root, home: again)
    script_pr(world, head_sha=SHA)
    script_locate(world, URLS[id(world)])
    script_comments(world)
    deliver(world)
    script_reply(world, rid, C1)
    script_reply(world, rid, C2)
    code, doc, _ = confirm(capsys, rid, cfg, *HUMAN)
    assert [c[0] for c in again.calls].count("push") == 0
    got = rec(seeded, rid)
    assert got.state == "done" and got.commit_sha == SHA and code == 0


@pytest.mark.fakes_may_remain
def test_a_resume_that_cannot_read_the_remote_is_push_failed_and_stays_pushing(
    world: World, capsys: pytest.CaptureFixture[str], cfg: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = prepare(world, seeded)
    set_state(world, rid, "pushing")
    sql(world, "UPDATE records SET commit_shas = ? WHERE id = ?", json.dumps([SHA]), rid)
    wire(monkeypatch, FakeGit(SHA, [NETDOWN], []))
    code, doc, _ = confirm(capsys, rid, cfg, *HUMAN)
    assert code == 12 and doc["error"]["code"] == "push_failed"
    assert rec(seeded, rid).state == "pushing"


@pytest.mark.fakes_may_remain
def test_a_resume_needs_a_human_and_asks_nothing_changes_on_a_decline(
    world: World, capsys: pytest.CaptureFixture[str], cfg: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = prepare(world, seeded)
    set_state(world, rid, "pushing")
    wire(monkeypatch, FakeGit(SHA, [], []))
    code, doc, _ = confirm(capsys, rid, cfg, "--actor", "auto:cron", "--yes")
    assert code == 2 and doc["error"]["code"] == "human_only"
    code, doc, _ = confirm(capsys, rid, cfg)  # no terminal, no --yes
    assert code == 13 and doc["error"]["code"] == "confirmation_required"
    assert rec(seeded, rid).state == "pushing"


@pytest.mark.fakes_may_remain
def test_a_resume_runs_no_pre_push_hook_and_no_expiry_check(
    world: World, capsys: pytest.CaptureFixture[str], cfg: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = prepare(world, seeded, ttl=-100.0)
    set_state(world, rid, "pushing")
    sql(world, "UPDATE records SET commit_shas = ? WHERE id = ?", json.dumps([SHA]), rid)
    monkeypatch.setattr(confirm_mod, "_pre_push", lambda *a, **k: pytest.fail("a hook ran"))
    stop_at_replies(monkeypatch)
    wire(monkeypatch, FakeGit(SHA, [SHA], []))
    monkeypatch.setattr(confirm_mod, "_pre_push", lambda *a, **k: pytest.fail("a hook ran"))
    code, doc, _ = confirm(capsys, rid, cfg, *HUMAN)
    assert rec(seeded, rid).state == "pushed", doc  # landed: sha is in commit_shas


@pytest.mark.fakes_may_remain
def test_dry_run_of_a_pushing_record_prints_the_resume_plan_and_reads_nothing_of_git(
    world: World, capsys: pytest.CaptureFixture[str], cfg: Path, seeded: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    rid = prepare(world, seeded)
    set_state(world, rid, "pushing")
    fake = FakeGit(SHA, [], [])
    wire(monkeypatch, fake)
    before = sql(world, "SELECT * FROM records")
    code, doc, _ = confirm(capsys, rid, cfg, "--dry-run", "--actor", "human:tester")
    assert code == 0 and doc["state"] == "pushing" and fake.calls == []
    assert sql(world, "SELECT * FROM records") == before


def test_compare_unavailable_after_a_forced_push_is_remote_moved(
    world: World, capsys: pytest.CaptureFixture[str], cfg: Path, seeded: Harness,
) -> None:  # fmt: skip
    rid = arm(world, seeded)
    s1, s2 = "1" * 40, "2" * 40
    sql(world, "UPDATE records SET commit_shas = ? WHERE id = ?", json.dumps([s1]), rid)
    script_pr(world, head_sha=s2)
    script_locate(world, make_remote(world))
    world.fakes.script(
        "forgectl", "compare",
        json={"pr": PR7, "from_sha": s1, "to_sha": s2, "status": "unavailable", "diff": None},
    )  # fmt: skip
    code, doc, _ = confirm(capsys, rid, cfg, *HUMAN)
    assert code == 20 and doc["error"]["reason"] == "remote_moved"
    assert rec(seeded, rid).state == "pending"
