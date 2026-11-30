"""``confirm`` steps 4 and 5 (docs/interface.md: Confirm order, Stored diff): the clean checkout and
the recomputed diff, on real git in scratch repositories and the in-process wtctl of
``tests/harness/localwtctl.py`` (extended here with ``show``)."""

# ruff: noqa: F811
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from review_respond.artifact import Artifact, Reply
from review_respond.cleanup import Cleanup
from review_respond.config import DEFAULT_OFF_LIMITS
from review_respond.confirmdiff import Rebuilt, rebuild
from review_respond.diffstore import DiffStage, StoredDiff
from review_respond.errors import CliError
from review_respond.gateway import Gateway, Result
from review_respond.pending import Record, get_record, read_text
from review_respond.store import Lease, pr_digest, pr_lease_key
from tests.harness import schemas
from tests.harness.localwtctl import LocalWtctl, _error, _result
from tests.harness.plugin import World
from tests.harness.throwaways import record as wt_record
from tests.test_check import PR7, agent_spawn, sql  # noqa: F401  (autouse)
from tests.test_confirm import arm
from tests.test_rounds_cli import C1, HEAD, Harness, config, seeded, state  # noqa: F401

ROUND_TW = "wt-throwaa2"
C2 = "gh:rc:c2"
MSG = "Rename x"


class ShowWtctl(LocalWtctl):
    """``LocalWtctl`` plus ``show`` for the round throwaway and the clean checkouts."""

    round_id: str = ""
    round_path: str = ""
    show_exit: int = 0
    show_labels: list[str] | None = None
    show_over: dict[str, Any] | None = None  # fields of the round throwaway's answer replaced

    def show(self, selector: str, *, timeout: Any = None) -> Result:
        self.calls.append(("show", {"selector": selector}))
        if self.show_exit:
            return _error("not_found", self.show_exit, "gone")
        if selector == ROUND_TW:
            doc = wt_record(ROUND_TW, self.round_id, path=self.round_path)
            if self.show_labels is not None:
                doc["labels"] = self.show_labels
            if self.show_over is not None:
                return _result(doc | self.show_over)  # deliberately off-schema answers
        elif selector in self.clean_paths:
            doc = wt_record(
                selector, self.round_id, role="clean", path=str(self.clean_paths[selector])
            )
        else:
            return _error("not_found", 10, "no such record")
        schemas.validate("wtctl/cli/show.json", doc)
        return _result(doc)


@dataclass
class Rig:
    world: World
    h: Harness
    wtctl: ShowWtctl
    root: Path
    gateway: Any
    rid: str
    record: Record
    settings: Any

    def lease(self) -> Lease:
        lease = self.h.store.try_acquire(pr_lease_key(pr_digest(PR7)), heartbeat=None)
        assert lease is not None
        return lease

    def rebuild(self, *, allow: bool = False, settings: Any = None) -> Rebuilt:
        lease = self.lease()
        try:
            record = get_record(self.h.store.conn, self.rid)
            assert record is not None
            text = read_text(self.h.store.source, record)  # type: ignore[arg-type]
            return rebuild(
                gateway=self.gateway,
                cleaner=Cleanup(self.h.store, self.wtctl),  # type: ignore[arg-type]
                lease=lease,
                state=self.h.store.source,  # type: ignore[arg-type]
                settings=settings or self.settings,
                config_dir=str(self.world.root / "config"),
                record=record,
                text=text,
                allow_sensitive=allow,
                now=1_700_000_000.0,
            )
        finally:
            lease.release()

    def rec(self) -> Record:
        found = get_record(self.h.store.conn, self.rid)
        assert found is not None
        return found

    def cleanup_rows(self) -> list[tuple[Any, ...]]:
        return sql(
            self.world,
            "SELECT throwaway_id, round, role, state FROM throwaway_cleanups ORDER BY 1",
        )


def settings_of(off_limits: tuple[str, ...] = DEFAULT_OFF_LIMITS) -> Any:
    return SimpleNamespace(off_limits=list(off_limits), limits=SimpleNamespace(diff_bytes=262144))


def make_rig(
    world: World,
    gateway: Gateway,
    seeded: Harness,
    *,
    content: str = "x = 2\n",
    path: str = "src/app.py",
    record_off_limits: tuple[str, ...] = DEFAULT_OFF_LIMITS,
    replies: tuple[Reply, ...] = (Reply(C1, "Reply one."), Reply(C2, "Reply two.")),
    head_sha: str = HEAD,
) -> Rig:
    root = world.root / "tw" / "round1"
    (root / Path(path).parent).mkdir(parents=True)
    root.chmod(0o700)
    (root / path).write_text(content)
    wt = ShowWtctl(world)
    wt.remote_files = {path: "x = 1\n"}
    wt.round_path = str(root)
    wt.sources[ROUND_TW] = root
    lease = seeded.lease
    art = Artifact(
        skill_marker="m",
        replies=replies,
        changed_files=(path,),
        deleted_files=(),
        commit_message=MSG,
    )
    stage = DiffStage(
        wtctl=wt,  # type: ignore[arg-type]
        git_gateway=gateway,
        state=seeded.store.source,  # type: ignore[arg-type]
        lease=lease,
        off_limits=record_off_limits,
        diff_bytes=262144,
        config_dir=str(world.root / "config"),
        record_clean_with=lambda wt_id: None,
    )
    out = stage.run(
        round_id="rd-aaaaaaaa", repo="git.example.test/org/repo", head_sha=head_sha,
        round_throwaway=ROUND_TW, round_root=str(root), artifact=art,
        replies=[(r.comment_id, r.body) for r in art.replies],
    )  # fmt: skip
    assert out.ok and out.stored is not None, out
    wt.calls.clear()
    wt.removed_ids.clear()
    rid = arm(
        world, seeded, stored=out.stored, diff=True, changed=(path,), replies=replies,
        head_sha=head_sha,
    )  # fmt: skip
    # arm's artifact lists "src/app.py"; a test with another path edits nothing else
    record = get_record(seeded.store.conn, rid)
    assert record is not None
    wt.round_id = record.round
    shim = SimpleNamespace(wtctl=wt, agent_spawn=_Spawn("parked"), env=gateway.env, run=gateway.run)
    return Rig(world, seeded, wt, root, shim, rid, record, settings_of())


class _Spawn:
    def __init__(self, status: str | None, code: int = 0) -> None:
        self.status, self.code = status, code

    def show(self, agent_id: str) -> Result:
        if self.status is None:
            return Result(("agent-spawn",), self.code, "", "", None)
        from tests.harness.agents import original, show_doc

        doc = show_doc(original(agent_id, PR7, status=self.status))
        return Result(("agent-spawn",), self.code, "", "", doc)


@pytest.fixture
def rig(world: World, gateway: Gateway, seeded: Harness) -> Rig:
    return make_rig(world, gateway, seeded)


def refusal(rig: Rig, **kw: Any) -> CliError:
    with pytest.raises(CliError) as err:
        rig.rebuild(**kw)
    return err.value


# ---- step 4 -----------------------------------------------------------------------------------


def test_the_clean_checkout_is_recorded_on_the_record_and_in_a_cleanup_row_and_kept(
    rig: Rig,
) -> None:
    built = rig.rebuild()
    assert rig.rec().clean_throwaway_id == built.clean_id
    assert rig.cleanup_rows() == [(built.clean_id, rig.rec().round, "clean", "pending")]
    assert Path(built.clean_root).is_dir() and rig.wtctl.removed_ids == []
    (create,) = [c for n, c in rig.wtctl.calls if n == "create"]
    assert create["source"] == "remote" and create["ref"] == HEAD
    assert sorted(create["labels"]) == sorted(
        [
            ("app", "review-respond"), ("role", "clean"), ("round", rig.rec().round),
            ("pending", rig.rid),
        ]
    )  # fmt: skip
    (extract,) = [c for n, c in rig.wtctl.calls if n == "extract"]
    assert extract["selector"] == ROUND_TW
    assert built.stored.sha256 == rig.rec().diff_sha256


def test_a_leaked_clean_checkout_is_removed_before_a_new_one_is_made(rig: Rig) -> None:
    first = rig.rebuild()
    again = rig.rebuild()  # the record is pending and still names the first one
    assert rig.wtctl.removed_ids == [first.clean_id]
    assert again.clean_id != first.clean_id
    assert rig.rec().clean_throwaway_id == again.clean_id
    order = [n for n, _ in rig.wtctl.calls]
    assert order.index("remove") < len(order) - 1 - order[::-1].index("create")  # removed first
    states = {r[0]: r[3] for r in rig.cleanup_rows()}
    assert states == {first.clean_id: "removed", again.clean_id: "pending"}


def test_a_leak_that_cannot_be_removed_stops_the_confirm(rig: Rig) -> None:
    first = rig.rebuild()
    rig.wtctl.remove_exit = 12
    err = refusal(rig)
    assert err.code == "lower_failed" and rig.rec().clean_throwaway_id == first.clean_id


def test_a_missing_round_throwaway_is_throwaway_missing(rig: Rig) -> None:
    rig.wtctl.show_exit = 10
    err = refusal(rig)
    assert err.code == "throwaway_missing"
    assert rig.rec().state == "pending" and rig.rec().clean_throwaway_id is None
    assert not [1 for n, _ in rig.wtctl.calls if n == "create"]


@pytest.mark.parametrize(
    "over",
    [
        {"state": "removed", "removed_at": "2026-01-01T00:00:00Z"},
        {"state": "gone"},
        {"state": "forgotten"},
        {"object_type": "worktree"},
        {"id": "wt-otherrr2"},
        {"path": "/nonexistent/round-root"},
        {"path": "relative/path"},
        {"path": None},
    ],
)
def test_a_round_throwaway_answer_that_does_not_fit_is_throwaway_missing(
    rig: Rig, over: dict[str, Any]
) -> None:
    rig.wtctl.show_over = over
    err = refusal(rig)
    assert err.code == "throwaway_missing"
    assert rig.rec().state == "pending" and rig.rec().clean_throwaway_id is None
    assert not [1 for n, _ in rig.wtctl.calls if n == "create"]


def test_a_throwaway_that_is_not_this_rounds_is_throwaway_missing(rig: Rig) -> None:
    rig.wtctl.show_labels = ["app=review-respond", "role=round", "round=rd-zzzzzzzz"]
    assert refusal(rig).code == "throwaway_missing"


@pytest.mark.parametrize(
    ("status", "code", "ok"),
    [("parked", 0, True), ("torn_down", 0, True), (None, 10, True), ("live", 0, False),
     ("launching", 0, False), ("tearing_down", 0, False)],
)  # fmt: skip
def test_a_live_round_fork_refuses_live(
    world: World, rig: Rig, status: str | None, code: int, ok: bool
) -> None:
    sql(world, "SELECT 1")
    rig.gateway.agent_spawn = _Spawn(status, code)
    if ok:
        rig.rebuild()
        return
    err = refusal(rig)
    assert err.code == "refused" and err.reason == "live"
    assert not [1 for n, _ in rig.wtctl.calls if n == "create"]


def test_an_unreadable_fork_answer_is_lower_failed(rig: Rig) -> None:
    rig.gateway.agent_spawn = _Spawn(None, 12)
    assert refusal(rig).code == "lower_failed"


def test_a_clean_checkout_that_cannot_be_created_is_lower_failed_and_nothing_stays(
    rig: Rig,
) -> None:
    rig.wtctl.create_exit = 12
    err = refusal(rig)
    assert err.code == "lower_failed" and rig.rec().clean_throwaway_id is None
    assert rig.rec().state == "pending"


def test_a_lost_lease_is_lease_lost_and_the_checkout_is_not_removed_without_it(rig: Rig) -> None:
    held: list[Lease] = []
    make = rig.lease

    def lease() -> Lease:
        held.append(make())
        return held[-1]

    rig.lease = lease  # type: ignore[method-assign]
    create = rig.wtctl.create_throwaway

    def create_then_lose(**kw: Any) -> Result:
        out = create(**kw)
        held[0].release()  # the lease is gone before the checkout is recorded
        return out

    rig.wtctl.create_throwaway = create_then_lose  # type: ignore[method-assign]
    err = refusal(rig)
    assert err.code == "lease_lost"
    assert not [1 for n, _ in rig.wtctl.calls if n == "remove"]  # no wtctl remove without a lease


def test_a_tampered_stored_list_file_is_state_unsafe_not_diff_failed(rig: Rig, state: Path) -> None:
    import hashlib

    digest = hashlib.sha256(b"src/app.py\0").hexdigest()
    folder = state / "files" / rig.rec().round
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    (folder / digest).write_bytes(b"tampered")
    (folder / digest).chmod(0o600)
    err = refusal(rig)
    assert err.code == "state_unsafe"
    assert rig.rec().clean_throwaway_id is None and not rig.wtctl.clean_paths  # removed again


def test_an_empty_recomputed_diff_of_a_record_with_a_diff_is_diff_changed(
    world: World, gateway: Gateway, seeded: Harness
) -> None:
    rig = make_rig(world, gateway, seeded, replies=())
    (rig.root / "src" / "app.py").write_text("x = 1\n")  # the remote's own content: no change
    err = refusal(rig)
    assert err.code == "refused" and err.reason == "diff_changed"
    assert err.details == {"cause": "recomputed"}
    assert rig.rec().clean_throwaway_id is None and not rig.wtctl.clean_paths


# ---- step 5 -----------------------------------------------------------------------------------


def test_a_changed_round_file_is_diff_changed_recomputed_and_the_checkout_goes(rig: Rig) -> None:
    (rig.root / "src" / "app.py").write_text("x = 3\n")
    err = refusal(rig)
    assert err.code == "refused" and err.reason == "diff_changed"
    assert err.details == {"cause": "recomputed"}
    assert rig.wtctl.removed_ids and rig.rec().clean_throwaway_id is None
    assert rig.cleanup_rows()[0][3] == "removed" and not rig.wtctl.clean_paths


def test_a_listed_path_that_vanished_is_diff_changed_path_state(rig: Rig) -> None:
    (rig.root / "src" / "app.py").unlink()
    err = refusal(rig)
    assert err.reason == "diff_changed" and err.details == {"cause": "path_state"}
    assert rig.rec().clean_throwaway_id is None and not rig.wtctl.clean_paths


def test_a_changed_remote_base_is_diff_changed(rig: Rig) -> None:
    rig.wtctl.remote_files = {"src/app.py": "x = 0\n"}  # the head the round saw differs
    err = refusal(rig)
    assert err.reason == "diff_changed" and err.details == {"cause": "recomputed"}


def test_a_flagged_record_needs_allow_sensitive(
    world: World, gateway: Gateway, seeded: Harness
) -> None:
    r = make_rig(
        world, gateway, seeded, content="token = 'ghp_abcdefghijklmnopqrstuvwxyz0123456789'\n"
    )
    assert r.rec().flags  # the record shows the flag
    err = refusal(r)
    assert err.reason == "sensitive_paths" and "secret_pattern" in err.details["causes"]  # type: ignore[index]
    assert r.rec().clean_throwaway_id is None and not r.wtctl.clean_paths
    built = r.rebuild(allow=True)
    assert built.stored.flags and r.rec().clean_throwaway_id == built.clean_id


def test_a_flag_the_record_did_not_show_is_not_allowed_by_the_flag(
    world: World, gateway: Gateway, seeded: Harness
) -> None:
    r = make_rig(
        world, gateway, seeded, content="x = 2\n", path=".github/ci.yml", record_off_limits=()
    )
    assert not r.rec().flags  # nothing was flagged at record time
    err = refusal(r, allow=True, settings=settings_of())  # the list has since grown
    assert err.reason == "sensitive_paths" and "off_limits" in err.details["causes"]  # type: ignore[index]
    assert "did not show" in err.message
    assert r.rec().clean_throwaway_id is None and not r.wtctl.clean_paths


def test_an_off_limits_path_of_the_rebuilt_diff_refuses_without_the_flag(
    world: World, gateway: Gateway, seeded: Harness
) -> None:
    r = make_rig(world, gateway, seeded, path="Makefile")
    assert [f.cause for f in r.rec().flags] == ["off_limits"]
    assert refusal(r).reason == "sensitive_paths"
    assert r.rebuild(allow=True).clean_id


def test_a_successful_check_leaves_its_row_pending_for_the_cleanup(rig: Rig) -> None:
    built = rig.rebuild()
    assert built.clean_id in rig.wtctl.clean_paths
    assert rig.cleanup_rows()[0][3] == "pending"  # the cleanup removes it, never while pushing


def test_a_record_without_a_diff_has_no_clean_checkout(
    world: World, gateway: Gateway, seeded: Harness
) -> None:
    rid = arm(world, seeded, diff=False)
    record = get_record(seeded.store.conn, rid)
    assert record is not None
    lease = seeded.store.try_acquire(pr_lease_key(pr_digest(PR7)), heartbeat=None)
    assert lease is not None
    try:
        with pytest.raises(ValueError):
            rebuild(
                gateway=SimpleNamespace(), cleaner=None, lease=lease,  # type: ignore[arg-type]
                state=None, settings=None, config_dir="", record=record,  # type: ignore[arg-type]
                text=None, allow_sensitive=False, now=0.0,  # type: ignore[arg-type]
            )  # fmt: skip
    finally:
        lease.release()


def test_the_stored_diff_the_user_saw_is_the_one_compared(rig: Rig) -> None:
    built = rig.rebuild()
    text = read_text(rig.h.store.source, rig.rec())  # type: ignore[arg-type]
    assert built.stored.text == text.diff
    assert isinstance(built.stored, StoredDiff)
