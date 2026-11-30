"""`prune` (docs/interface.md: prune): what it removes and, above all, what it never touches.

The state is seeded with direct inserts (the tables' CHECKs and foreign keys still apply); wtctl is
the strict fake. Times: the store clock is a ``FakeClock`` (2026-01-01 12:00 UTC); ``OLD`` ended
long before the 30 day cutoff, ``NEW`` a day before it.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from review_respond import prune as prune_mod
from review_respond.audit import LogWriter
from review_respond.config import Config
from review_respond.gateway import Gateway, Wtctl
from review_respond.prune import _Prune  # pyright: ignore[reportPrivateUsage]
from review_respond.store import Store, open_state_dir, pass_lease_key, pr_digest
from tests.harness import schemas
from tests.harness.agents import wt_record
from tests.harness.clock import FakeClock
from tests.harness.fakes import Fakes
from tests.harness.throwaways import list_doc, record, removed, wt_error

NOW_DT = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
NOW = NOW_DT.timestamp()
DAY = 86400.0
OLD = NOW - 90 * DAY
NEW = NOW - 29 * DAY
CUTOFF_30D = timedelta(days=30)
PR = "h/org/repo#7"
PR_B = "h/org/repo#8"
R1, R2, R3 = "rd-aaaaaaa2", "rd-aaaaaaa3", "rd-aaaaaaa4"
K1, K2, K3 = "rp-aaaaaaa2", "rp-aaaaaaa3", "rp-aaaaaaa4"
WT1, WT2, WT3, WT4 = "wt-throwaa2", "wt-throwaa3", "wt-throwaa4", "wt-throwaa5"
AG1, AG2 = "ag-aaaaaaa2", "ag-aaaaaaa3"
OLD_ISO = "2025-12-01T00:00:00Z"
YOUNG_ISO = "2026-01-01T06:00:00Z"
SHA = "a" * 64


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    opened = Store.open(open_state_dir(tmp_path / "state" / "rr"), write=True, close_state=True)
    opened.clock = FakeClock()
    yield opened
    opened.close()


def sql(store: Store, statement: str, *args: Any) -> list[tuple[Any, ...]]:
    with store.transaction() as conn:
        return conn.execute(statement, args).fetchall()


def add_pr(store: Store, pr: str = PR, state: str = "closed", seen: float = OLD) -> None:
    sql(
        store,
        "INSERT INTO prs (pr, digest, host, repo, number, host_state, head_sha, head_ref,"
        " is_fork, base_ref, created_at, updated_at, first_seen_at, listed_at)"
        " VALUES (?, ?, 'h', 'org/repo', ?, ?, ?, 'feat', 0, 'main', 'x', 'x', ?, ?)",
        pr, pr_digest(pr), int(pr.split("#")[1]), state, "b" * 40, seen, seen,
    )  # fmt: skip


def add_round(
    store: Store,
    rid: str,
    *,
    pr: str = PR,
    state: str = "confirmed",
    ended: float | None = OLD,
    wt: str | None = None,
    number: int | None = None,
    note: str | None = None,
) -> None:
    n = number if number is not None else int(rid[-1], 36)
    cancel = "'stopped'" if state == "canceled" else "NULL"
    failure = "'agent_failed'" if state == "failed" else "NULL"
    sql(
        store,
        "INSERT INTO rounds (id, pr, number, state, trigger_kind, throwaway_id, note_sha256,"
        f" cancel_reason, failure_reason, created_at, ended_at) VALUES (?, ?, ?, ?, 'check', ?, ?,"
        f" {cancel}, {failure}, ?, ?)",
        rid, pr, n, state, wt, note, OLD - 1, ended,
    )  # fmt: skip


def add_record(
    store: Store,
    kid: str,
    rid: str,
    *,
    pr: str = PR,
    state: str = "done",
    ended: float | None = OLD,
    files: tuple[str, ...] = (),
) -> None:
    diff = files[0] if files else None
    sql(
        store,
        "INSERT INTO records (id, pr, round, repo, head_sha, head_ref, base_ref, changed_files,"
        " deleted_files, message_sha256, diff_sha256, diff_file_sha256, content_sha256,"
        " diff_files, diff_additions, diff_deletions, flags, no_reply_comment_ids, state,"
        " created_at, expires_at, ended_at) VALUES (?, ?, ?, 'h/org/repo', ?, 'feat', 'main',"
        " '[]', '[]', ?, ?, ?, ?, 0, 0, 0, '[]', '[]', ?, ?, ?, ?)",
        kid, pr, rid, "b" * 40, SHA, diff, diff, SHA, state, OLD - 1, OLD + 10, ended,
    )  # fmt: skip


def add_fork(store: Store, agent: str, rid: str, state: str, updated: float = OLD) -> None:
    sql(
        store,
        "INSERT INTO forks (agent_id, pr, round, state, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        agent, PR, rid, state, OLD, updated,
    )  # fmt: skip


def add_comment(store: Store, pr: str = PR, cid: str = "c1") -> None:
    sql(
        store,
        "INSERT INTO comments (pr, comment_id, thread_id, created_at, host_updated_at,"
        " body_sha256, body_bytes, first_seen_at, body_seen_at, state, eligible, thread_resolved)"
        " VALUES (?, ?, 't', 'x', 'x', ?, 1, ?, ?, 'seen', 1, 0)",
        pr, cid, SHA, OLD, OLD,
    )  # fmt: skip


def put_files(store: Store, owner: str, *texts: str, mtime: float = OLD) -> list[str]:
    """Stored files under ``files/<owner>``, their mtimes (and the directory's) set to ``mtime``."""
    assert store.source is not None
    names = [store.source.put_file(owner, t.encode()) for t in texts]
    stamp(store, owner, mtime)
    return names


def stamp(store: Store, owner: str, mtime: float) -> None:
    assert store.source is not None
    directory = store.source.path / "files" / owner
    for entry in directory.iterdir():
        os.utime(entry, (mtime, mtime), follow_symlinks=False)
    os.utime(directory, (mtime, mtime))


def files_of(store: Store, owner: str) -> list[str]:
    assert store.source is not None
    directory = store.source.path / "files" / owner
    return sorted(p.name for p in directory.iterdir()) if directory.exists() else []


def ids(store: Store, table: str, column: str = "id") -> set[str]:
    return {r[0] for r in sql(store, f"SELECT {column} FROM {table}")}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Rig:
    def __init__(self, store: Store, gateway: Gateway) -> None:
        self.store = store
        self.gateway = gateway
        self.lease = None

    def run(
        self, older: timedelta = CUTOFF_30D, *, dry: bool = False, wtctl: bool = True
    ) -> dict[str, Any]:
        lease = None if dry else self.store.try_acquire(pass_lease_key(), heartbeat=None)
        assert dry or lease is not None
        try:
            report = _Prune(
                self.store,
                Config(),
                older,
                lease=lease,
                wtctl=Wtctl(self.gateway) if wtctl else None,
                log=None,
            ).run()
        finally:
            if lease is not None:
                lease.release()
        return {
            "by": {(r["object_type"], r["id"]): (r["result"], r["reason"]) for r in report.results},
            "warnings": report.warnings,
        }


@pytest.fixture
def rig(store: Store, gateway: Gateway) -> Rig:
    return Rig(store, gateway)


def script_list(fakes: Fakes, *records: dict[str, Any]) -> None:
    fakes.script("wtctl", "list", json=list_doc(*records))


def script_remove(fakes: Fakes, wt: str, rid: str | None = None, exit: int = 0, **kw: Any) -> None:
    match = {"positionals": {"selector": wt}}
    if exit == 0:
        fakes.script("wtctl", "remove", json=removed(wt, rid), match=match)
    else:
        reason = kw.pop("reason", None)
        code = "refused" if reason else "internal"
        fakes.script("wtctl", "remove", json=wt_error(code, reason), exit=exit, match=match)


def remove_calls(fakes: Fakes) -> list[str]:
    return [c.argv[1] for c in fakes.calls("wtctl", "remove")]


# ---- records ------------------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["done", "rejected", "expired", "closed"])
def test_an_old_terminal_record_goes_with_its_replies_and_files(
    store: Store, rig: Rig, state: str
) -> None:
    add_pr(store)
    add_round(store, R1)
    (diff,) = put_files(store, K1, "diff text")
    add_record(store, K1, R1, state=state, files=(diff,))
    sql(
        store,
        "INSERT INTO record_replies (record, position, comment_id, body_sha256, dedupe_key)"
        " VALUES (?, 0, 'c1', ?, 'k')",
        K1, SHA,
    )  # fmt: skip
    out = rig.run(wtctl=False)
    assert out["by"][("pending", K1)] == ("deleted", None)
    assert ids(store, "records") == set()
    assert sql(store, "SELECT count(*) FROM record_replies") == [(0,)]
    assert files_of(store, K1) == []


def test_a_recent_terminal_record_is_kept(store: Store, rig: Rig) -> None:
    add_pr(store)
    add_round(store, R1)
    add_record(store, K1, R1, state="done", ended=NEW)
    out = rig.run(wtctl=False)
    assert ("pending", K1) not in out["by"] and ids(store, "records") == {K1}


@pytest.mark.parametrize("state", ["pending", "pushing", "pushed"])
def test_an_open_record_is_never_removed_however_old(store: Store, rig: Rig, state: str) -> None:
    add_pr(store, state="open")
    add_round(store, R1, state="pending", ended=None)
    (diff,) = put_files(store, K1, "diff text")
    add_record(store, K1, R1, state=state, ended=None, files=(diff,))
    out = rig.run(timedelta(0), wtctl=False)
    assert ids(store, "records") == {K1} and ids(store, "rounds") == {R1}
    assert files_of(store, K1) == [diff]
    assert ("pending", K1) not in out["by"]


# ---- rounds -------------------------------------------------------------------------------------


def test_an_old_round_of_a_closed_pr_goes_with_its_fork_row_and_files(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store)
    add_round(store, R1, wt=WT1)
    add_fork(
        store, AG1, R1, "torn_down", updated=NEW
    )  # younger than the cutoff: goes with its round
    put_files(store, R1, "list")
    sql(
        store,
        "INSERT INTO throwaway_cleanups (throwaway_id, round, role, state, updated_at)"
        " VALUES (?, ?, 'round', 'removed', ?)",
        WT1, R1, OLD,
    )  # fmt: skip
    script_list(fakes)
    out = rig.run()
    assert out["by"][("round", R1)] == ("deleted", None)
    assert ids(store, "rounds") == set() and ids(store, "forks", "agent_id") == set()
    assert sql(store, "SELECT count(*) FROM throwaway_cleanups") == [(0,)]
    assert files_of(store, R1) == []


def test_a_round_of_an_open_pr_stays_it_holds_the_round_count(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store, state="open")
    add_round(store, R1)
    out = rig.run(timedelta(0), wtctl=False)
    assert ids(store, "rounds") == {R1} and ("round", R1) not in out["by"]


@pytest.mark.parametrize("state", ["queued", "running", "pending"])
def test_a_live_round_is_never_removed(store: Store, rig: Rig, state: str) -> None:
    add_pr(store)
    add_round(store, R1, state=state, ended=None)
    rig.run(timedelta(0), wtctl=False)
    assert ids(store, "rounds") == {R1} and ids(store, "prs", "pr") == {PR}


def test_a_round_whose_fork_is_not_torn_down_stays(store: Store, rig: Rig, fakes: Fakes) -> None:
    add_pr(store)
    add_round(store, R1)
    add_fork(store, AG1, R1, "teardown_pending")
    script_list(fakes)
    out = rig.run()
    assert out["by"][("round", R1)] == ("skipped", "fork_active")
    assert ids(store, "rounds") == {R1}


def test_a_round_whose_record_is_not_old_enough_waits_for_it(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store)
    add_round(store, R1)
    add_record(store, K1, R1, state="done", ended=NEW)
    script_list(fakes)
    rig.run()
    assert ids(store, "rounds") == {R1} and ids(store, "records") == {K1}


def test_the_round_goes_in_the_same_run_as_its_old_record(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store)
    add_round(store, R1)
    add_record(store, K1, R1)
    script_list(fakes)
    out = rig.run()
    assert out["by"][("pending", K1)][0] == "deleted" and out["by"][("round", R1)][0] == "deleted"


def test_a_round_with_a_pending_cleanup_row_whose_throwaway_lives_stays(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store)
    add_round(store, R1, wt=WT1)
    sql(
        store,
        "INSERT INTO throwaway_cleanups (throwaway_id, round, role, state, updated_at)"
        " VALUES (?, ?, 'round', 'pending', ?)",
        WT1, R1, OLD,
    )  # fmt: skip
    # wtctl still holds it, but it carries no label we could judge by (a foreign record)
    script_list(fakes, record(WT1, None, created=OLD_ISO))
    out = rig.run()
    assert out["by"][("round", R1)] == ("skipped", "throwaway_pending")
    assert ids(store, "rounds") == {R1}


def test_a_round_is_kept_when_the_throwaway_list_cannot_be_read(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store)
    add_round(store, R1)  # it recorded no throwaway: one could exist that nothing names
    fakes.script("wtctl", "list", json=wt_error("internal"), exit=1)
    out = rig.run()
    assert "throwaway_list_failed" in out["warnings"]
    assert out["by"][("round", R1)] == ("skipped", "throwaway_pending")
    assert ids(store, "rounds") == {R1}


# ---- comments, PRs and the small tables ---------------------------------------------------------


def test_comments_of_a_quiet_closed_pr_and_its_row_go(store: Store, rig: Rig) -> None:
    add_pr(store)
    add_comment(store)
    put_files(store, pr_digest(PR), "comment body")
    out = rig.run(wtctl=False)
    assert out["by"][("comments", PR)] == ("deleted", None)
    assert ids(store, "comments", "pr") == set()
    assert ids(store, "prs", "pr") == set()
    assert files_of(store, pr_digest(PR)) == []


def test_an_open_prs_comments_are_never_touched(store: Store, rig: Rig) -> None:
    add_pr(store, state="open")
    add_comment(store)
    rig.run(timedelta(0), wtctl=False)
    assert ids(store, "comments", "pr") == {PR} and ids(store, "prs", "pr") == {PR}


@pytest.mark.parametrize(
    "live",
    [
        lambda s: add_round(s, R1, state="running", ended=None),
        lambda s: add_round(s, R1, state="pending", ended=None),
        lambda s: (
            add_round(s, R1, state="pending", ended=None),
            add_record(s, K1, R1, state="pending", ended=None),
        ),  # noqa: E501
        lambda s: add_round(s, R1, ended=NEW),  # a round that ended recently
    ],
)
def test_comments_of_a_closed_pr_with_live_or_recent_work_stay(
    store: Store, rig: Rig, live: Any
) -> None:
    add_pr(store)
    add_comment(store)
    live(store)
    rig.run(wtctl=False)
    assert ids(store, "comments", "pr") == {PR}


def test_a_recently_seen_closed_pr_keeps_its_comments(store: Store, rig: Rig) -> None:
    add_pr(store, seen=NEW)
    add_comment(store)
    rig.run(wtctl=False)
    assert ids(store, "comments", "pr") == {PR}


def test_a_closed_pr_that_still_has_rounds_keeps_its_row_and_the_notes(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store)
    add_comment(store)
    add_round(store, R1, ended=OLD)
    add_round(store, R2, state="failed", ended=OLD, wt=None, note=sha("note"))
    add_fork(store, AG1, R2, "round")  # R2 stays (its fork is not torn down)
    (note, other) = put_files(store, pr_digest(PR), "note", "comment body")
    assert note == sha("note") or other == sha("note")
    script_list(fakes)
    rig.run()
    assert ids(store, "prs", "pr") == {PR}
    assert ids(store, "comments", "pr") == set()
    # the note of a round that stays is kept (it is as old as the grace period), the body goes
    assert files_of(store, pr_digest(PR)) == [sha("note")]


def test_old_torn_down_forks_go_recent_and_live_ones_stay(store: Store, rig: Rig) -> None:
    add_pr(store, state="open")
    add_round(store, R1, state="running", ended=None, number=1)
    add_round(store, R2, number=2)
    add_round(store, R3, number=3)
    add_fork(store, AG1, R2, "torn_down", updated=OLD)
    add_fork(store, AG2, R3, "torn_down", updated=NEW)
    add_fork(store, "ag-aaaaaaa4", R1, "round", updated=OLD)
    rig.run(wtctl=False)
    assert ids(store, "forks", "agent_id") == {AG2, "ag-aaaaaaa4"}


def test_expired_and_future_access_cache_rows_go(store: Store, rig: Rig) -> None:
    for author, fetched in (("old", NOW - 7200), ("fresh", NOW - 60), ("future", NOW + 3600)):
        sql(
            store,
            "INSERT INTO access_cache (repo, author_id, login, write_access, fetched_at)"
            " VALUES ('r', ?, 'l', 1, ?)",
            author, fetched,
        )  # fmt: skip
    rig.run(wtctl=False)
    assert ids(store, "access_cache", "author_id") == {"fresh"}


def test_delivered_outbox_rows_older_than_the_cutoff_go_undelivered_ones_stay(
    store: Store, rig: Rig
) -> None:
    def add(key: str, reason: str, delivered: float | None, obj: str = "rp-aaaaaaaa") -> None:
        sql(
            store,
            "INSERT INTO outbox (event_id, hook, object_type, object_id, reason, dedupe_key,"
            " payload, created_at, delivered_at) VALUES (?, 'post-attention', 'pending', ?, ?, ?,"
            " '{}', 1, ?)",
            "ev-" + key * 16, obj, reason, key, delivered,
        )  # fmt: skip

    add("a", "pending_expired", OLD)  # delivered, old: goes
    add("b", "pending_expired", NOW)  # delivered recently: stays
    add("c", "pending_expired", None)  # not delivered: stays, however old
    add("d", "confirm_incomplete", OLD)  # a once marker of a record that is gone: goes
    rig.run(wtctl=False)
    assert ids(store, "outbox", "dedupe_key") == {"b", "c"}


def test_a_once_marker_stays_while_its_record_exists(store: Store, rig: Rig) -> None:
    add_pr(store, state="open")
    add_round(store, R1, state="pending", ended=None)
    add_record(store, K1, R1, state="pushing", ended=None)
    sql(
        store,
        "INSERT INTO outbox (event_id, hook, object_type, object_id, reason, dedupe_key, payload,"
        " created_at, delivered_at) VALUES (?, 'post-attention', 'pending', ?,"
        " 'confirm_incomplete',"
        " 'k', '{}', 1, ?)",
        "ev-" + "k" * 16, K1, OLD,
    )  # fmt: skip
    rig.run(wtctl=False)
    assert ids(store, "outbox", "dedupe_key") == {"k"}  # removing it would fire the cause again


def test_a_lease_row_of_a_dead_holder_goes_a_live_or_stalled_one_stays(
    store: Store, rig: Rig
) -> None:
    from review_respond.store import boot_id, process_start

    me = os.getpid()
    start = process_start(me)
    assert start is not None
    rows = [
        ("pr:" + "0" * 20, "dead", 2**22 + 12345, "1", boot_id()),
        ("pr:" + "1" * 20, "alive-expired", me, start, boot_id()),  # a stalled live holder
        ("pr:" + "2" * 20, "other-boot", me, start, "another-boot"),
    ]
    for key, token, pid, pid_start, boot in rows:
        sql(
            store,
            "INSERT INTO leases (key, token, pid, pid_start, boot_id, acquired_at, renewed_at,"
            " expires_at) VALUES (?, ?, ?, ?, ?, 1, 1, 2)",
            key, token, pid, pid_start, boot,
        )  # fmt: skip
    rig.run(wtctl=False)
    assert ids(store, "leases", "key") == {"pr:" + "1" * 20}


# ---- throwaways ---------------------------------------------------------------------------------


def seed_terminal_round(store: Store, rid: str = R1, wt: str | None = WT1) -> None:
    add_pr(store, state="open")
    add_round(store, rid, wt=wt)


def test_an_old_throwaway_of_a_terminal_round_is_removed(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_terminal_round(store)
    add_record(store, K1, R1)
    script_list(fakes, record(WT1, R1, pending=K1, created=OLD_ISO))
    script_remove(fakes, WT1, R1)
    out = rig.run()
    assert out["by"][("throwaway", WT1)] == ("deleted", None)
    assert remove_calls(fakes) == [WT1]
    assert [c.argv for c in fakes.calls("wtctl", "remove")] == [
        ["remove", WT1, "--yes", "--actor", "auto:review-respond", "--json"]
    ]


def test_the_throwaway_of_a_round_that_never_recorded_it_is_removed(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_terminal_round(store, wt=None)  # killed between `wtctl create` and recording it
    script_list(fakes, record(WT1, R1, created=OLD_ISO))
    script_remove(fakes, WT1, R1)
    assert rig.run()["by"][("throwaway", WT1)] == ("deleted", None)


def test_a_clean_checkout_of_a_terminal_round_is_removed_too(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_terminal_round(store)
    script_list(fakes, record(WT2, R1, role="clean", pending=None, created=OLD_ISO))
    script_remove(fakes, WT2, R1)
    assert rig.run()["by"][("throwaway", WT2)] == ("deleted", None)


@pytest.mark.parametrize("state", ["queued", "running", "pending"])
def test_the_throwaway_of_a_live_round_is_never_removed(
    store: Store, rig: Rig, fakes: Fakes, state: str
) -> None:
    add_pr(store, state="open")
    add_round(store, R1, state=state, ended=None, wt=WT1)
    script_list(fakes, record(WT1, R1, created=OLD_ISO))
    out = rig.run()
    assert out["by"][("throwaway", WT1)] == ("skipped", "live_round")
    assert remove_calls(fakes) == []


@pytest.mark.parametrize("kstate", ["pending", "pushing", "pushed"])
def test_the_throwaway_of_an_open_record_is_never_removed_whatever_the_round_says(
    store: Store, rig: Rig, fakes: Fakes, kstate: str
) -> None:
    seed_terminal_round(store)  # the round row alone is terminal (a hand edit or a bug)
    add_record(store, K1, R1, state=kstate, ended=None)
    script_list(fakes, record(WT1, R1, pending=K1, created=OLD_ISO))
    out = rig.run()
    assert out["by"][("throwaway", WT1)] == ("skipped", "open_record")
    assert remove_calls(fakes) == []


def test_an_id_a_live_round_recorded_is_protected_whatever_the_labels_say(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store, state="open")
    add_round(store, R1, state="running", ended=None, wt=WT1, number=1)
    add_round(store, R2, number=2)  # a terminal round: the labels name it, the id is R1's
    script_list(fakes, record(WT1, R2, created=OLD_ISO))
    assert rig.run()["by"][("throwaway", WT1)] == ("skipped", "live_round")
    assert remove_calls(fakes) == []


def test_an_id_an_open_records_clean_checkout_recorded_is_protected(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_terminal_round(store)
    add_round(store, R2, state="pending", ended=None, number=9)
    add_record(store, K2, R2, state="pending", ended=None)
    sql(store, "UPDATE records SET clean_throwaway_id = ? WHERE id = ?", WT3, K2)
    script_list(fakes, record(WT3, R1, role="clean", created=OLD_ISO))
    assert rig.run()["by"][("throwaway", WT3)] == ("skipped", "live_round")
    assert remove_calls(fakes) == []


@pytest.mark.parametrize(
    "labelled",
    [
        None,  # no labels at all besides the app one
        "rd-zzzzzzz2",  # a round this database does not know
        "garbage",
    ],
)
def test_a_throwaway_this_database_does_not_know_is_skipped_with_a_warning(
    store: Store, rig: Rig, fakes: Fakes, labelled: str | None
) -> None:
    seed_terminal_round(store)
    rec = record(WT1, R1, created=OLD_ISO)
    rec["labels"] = ["app=review-respond"] if labelled is None else [
        "app=review-respond", "role=round", f"round={labelled}"
    ]  # fmt: skip
    script_list(fakes, rec)
    out = rig.run()
    assert out["by"][("throwaway", WT1)] == ("skipped", "unknown_throwaway")
    assert "unknown_throwaway" in out["warnings"] and remove_calls(fakes) == []


def test_a_pending_label_naming_no_record_of_that_round_is_unknown(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_terminal_round(store)
    add_round(store, R2, number=9)
    add_record(store, K2, R2)
    script_list(
        fakes,
        record(WT1, R1, pending="rp-zzzzzzz2", created=OLD_ISO),  # no such record
        record(WT2, R1, pending=K2, created=OLD_ISO),  # a record of another round
    )
    out = rig.run()
    assert out["by"][("throwaway", WT1)] == ("skipped", "unknown_throwaway")
    assert out["by"][("throwaway", WT2)] == ("skipped", "unknown_throwaway")
    assert remove_calls(fakes) == []


def test_a_young_throwaway_is_left_for_a_day(store: Store, rig: Rig, fakes: Fakes) -> None:
    seed_terminal_round(store)
    script_list(fakes, record(WT1, R1, created=YOUNG_ISO))
    assert rig.run()["by"][("throwaway", WT1)] == ("skipped", "too_young")
    assert remove_calls(fakes) == []


@pytest.mark.parametrize("created", ["", "yesterday", "2026-01-01"])
def test_a_throwaway_with_no_readable_age_is_left(
    store: Store, rig: Rig, fakes: Fakes, created: Any
) -> None:
    seed_terminal_round(store)
    rec = record(WT1, R1)
    rec["created"] = created
    script_list(fakes, rec)
    out = rig.run()
    assert out["by"][("throwaway", WT1)][0] == "skipped" and remove_calls(fakes) == []


def test_records_that_are_not_ours_or_not_throwaways_are_never_removed(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_terminal_round(store)
    worktree = wt_record(WT1, None) | {"labels": ["app=review-respond", f"round={R1}"]}
    other_app = record(WT2, R1, created=OLD_ISO) | {"labels": ["app=other", "round=" + R1]}
    bad_id = record("wt-../../etc", R1, created=OLD_ISO)
    fakes.script("wtctl", "list", json=list_doc(worktree, other_app, bad_id), schema=False)
    out = rig.run()
    assert remove_calls(fakes) == [] and out["by"] == {}


def test_an_in_use_throwaway_is_skipped_quietly(store: Store, rig: Rig, fakes: Fakes) -> None:
    seed_terminal_round(store)
    script_list(fakes, record(WT1, R1, created=OLD_ISO))
    script_remove(fakes, WT1, R1, exit=20, reason="in_use")
    out = rig.run()
    assert out["by"][("throwaway", WT1)] == ("skipped", "in_use") and out["warnings"] == []


def test_a_failed_removal_is_a_warning_and_the_pass_goes_on(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_terminal_round(store)
    script_list(
        fakes, record(WT1, R1, created=OLD_ISO), record(WT2, R1, role="clean", created=OLD_ISO)
    )
    script_remove(fakes, WT1, R1, exit=1)
    script_remove(fakes, WT2, R1)
    out = rig.run()
    assert out["by"][("throwaway", WT1)] == ("skipped", "remove_failed")
    assert out["by"][("throwaway", WT2)] == ("deleted", None)
    assert out["warnings"] == ["throwaway_remove_failed"]


def test_a_tombstoned_record_is_not_a_candidate(store: Store, rig: Rig, fakes: Fakes) -> None:
    seed_terminal_round(store)
    script_list(fakes, record(WT1, R1, state="removed", created=OLD_ISO))
    out = rig.run()
    assert out["by"] == {} and remove_calls(fakes) == []


def test_a_hung_wtctl_ends_the_throwaways_of_the_pass(store: Store, rig: Rig, fakes: Fakes) -> None:
    seed_terminal_round(store)
    script_list(
        fakes, record(WT1, R1, created=OLD_ISO), record(WT2, R1, role="clean", created=OLD_ISO)
    )
    fakes.script(
        "wtctl", "remove", json=removed(WT1, R1), sleep=30.0,
        match={"positionals": {"selector": WT1}},
    )  # fmt: skip
    original = prune_mod.CALL_TIMEOUT
    prune_mod.CALL_TIMEOUT = 0.2
    try:
        out = rig.run()
    finally:
        prune_mod.CALL_TIMEOUT = original
    assert "throwaway_list_failed" not in out["warnings"]
    assert out["by"][("throwaway", WT1)] == ("skipped", "remove_failed")
    assert out["by"][("throwaway", WT2)] == ("skipped", "deferred")
    assert remove_calls(fakes) == [WT1]


def test_a_removed_throwaway_lets_its_round_go_in_the_same_run(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store)
    add_round(store, R1, wt=None)  # never recorded its throwaway
    script_list(fakes, record(WT1, R1, created=OLD_ISO))
    script_remove(fakes, WT1, R1)
    out = rig.run()
    assert out["by"][("round", R1)] == ("deleted", None) and ids(store, "rounds") == set()


def test_a_throwaway_that_stays_listed_keeps_its_round(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store)
    add_round(store, R1, wt=None)
    script_list(fakes, record(WT1, R1, created=YOUNG_ISO))  # too young to remove
    out = rig.run()
    assert out["by"][("round", R1)] == ("skipped", "throwaway_pending")
    assert ids(store, "rounds") == {R1}


# ---- records and rounds that wait for their throwaways -----------------------------------------


def wt_name(i: int) -> str:
    """A well-formed throwaway id for ``i`` (base 26 letters, which wtctl ids allow)."""
    letters = []
    for _ in range(8):
        i, rest = divmod(i, 26)
        letters.append(chr(ord("a") + rest))
    return "wt-" + "".join(letters)


def iso_ago(hours: int) -> str:
    return (NOW_DT - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def seed_record_and_round(store: Store) -> None:
    add_pr(store)  # closed: the round may go with the record
    add_round(store, R1, wt=WT1)
    add_record(store, K1, R1)


def test_a_record_is_kept_while_its_throwaway_stays_in_use(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_record_and_round(store)
    script_list(fakes, record(WT1, R1, pending=K1, created=OLD_ISO))
    script_remove(fakes, WT1, R1, exit=20, reason="in_use")
    out = rig.run()
    assert out["by"][("pending", K1)] == ("skipped", "throwaway_pending")
    assert ids(store, "records") == {K1} and ids(store, "rounds") == {R1}


def test_a_record_is_kept_while_a_throwaway_is_too_young_to_remove(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_record_and_round(store)
    script_list(fakes, record(WT1, R1, pending=K1, created=YOUNG_ISO))
    rig.run()
    assert ids(store, "records") == {K1}


def test_a_record_is_kept_when_the_throwaway_list_cannot_be_read(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_record_and_round(store)
    fakes.script("wtctl", "list", json=wt_error("internal"), exit=1)
    out = rig.run()
    assert out["by"][("pending", K1)] == ("skipped", "throwaway_pending")
    assert ids(store, "records") == {K1}


def test_a_record_is_kept_when_the_throwaway_list_is_truncated(
    store: Store, rig: Rig, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prune_mod, "MAX_LISTED", 3)
    seed_record_and_round(store)
    script_list(fakes, *(record(wt_name(i), R1, pending=K1, created=YOUNG_ISO) for i in range(4)))
    rig.run()
    assert ids(store, "records") == {K1}


def test_a_record_goes_once_its_throwaway_is_removed_in_the_same_run(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_record_and_round(store)
    script_list(fakes, record(WT1, R1, pending=K1, created=OLD_ISO))
    script_remove(fakes, WT1, R1)
    out = rig.run()
    assert out["by"][("pending", K1)] == ("deleted", None)
    assert ids(store, "records") == set()


def test_a_dry_run_keeps_the_record_a_live_throwaway_holds(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_record_and_round(store)
    script_list(fakes, record(WT1, R1, pending=K1, created=YOUNG_ISO))
    out = rig.run(dry=True)
    assert out["by"][("pending", K1)] == ("skipped", "throwaway_pending")


def test_the_next_run_after_an_in_use_throwaway_does_not_hit_an_unknown_throwaway(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    seed_record_and_round(store)
    script_list(fakes, record(WT1, R1, pending=K1, created=OLD_ISO))
    script_remove(fakes, WT1, R1, exit=20, reason="in_use")
    rig.run()
    script_list(fakes, record(WT1, R1, pending=K1, created=OLD_ISO))
    script_remove(fakes, WT1, R1)
    out = rig.run()
    assert out["warnings"] == []
    assert out["by"][("throwaway", WT1)] == ("deleted", None)
    assert ids(store, "records") == set() and ids(store, "rounds") == set()


def test_a_round_is_kept_when_the_list_is_unreadable_even_with_final_cleanup_rows(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store)
    add_round(store, R1, wt=WT1)
    sql(
        store,
        "INSERT INTO throwaway_cleanups (throwaway_id, round, role, state, updated_at)"
        " VALUES (?, ?, 'round', 'removed', ?)",
        WT1, R1, OLD,
    )  # fmt: skip
    fakes.script("wtctl", "list", json=wt_error("internal"), exit=1)
    out = rig.run()
    assert out["by"][("round", R1)] == ("skipped", "throwaway_pending")
    assert ids(store, "rounds") == {R1}


def test_a_round_is_kept_when_the_list_is_truncated_and_a_throwaway_carries_its_label(
    store: Store, rig: Rig, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prune_mod, "MAX_LISTED", 3)
    add_pr(store)
    add_round(store, R1, wt=WT1)
    sql(
        store,
        "INSERT INTO throwaway_cleanups (throwaway_id, round, role, state, updated_at)"
        " VALUES (?, ?, 'round', 'removed', ?)",
        WT1, R1, OLD,
    )  # fmt: skip
    others = [record(wt_name(i), None, created=YOUNG_ISO) for i in range(3)]
    script_list(fakes, record(WT2, R1, role="clean", created=YOUNG_ISO), *others)
    rig.run()
    assert ids(store, "rounds") == {R1}


def test_a_truncated_list_removes_the_oldest_throwaways_first(
    store: Store, rig: Rig, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prune_mod, "MAX_LISTED", 3)
    seed_terminal_round(store)
    # wtctl lists the newest first: i hours old, so the highest index is the oldest
    listed = [wt_name(i) for i in range(5)]
    script_list(
        fakes,
        *(record(wt, R1, role="clean", created=iso_ago(30 + i)) for i, wt in enumerate(listed)),
    )
    for wt in listed[2:]:
        script_remove(fakes, wt, R1)
    rig.run()
    assert remove_calls(fakes) == [listed[4], listed[3], listed[2]]


def test_a_round_whose_fork_is_not_deletable_keeps_its_torn_down_fork_row(
    store: Store, rig: Rig, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_pr(store)
    add_round(store, R1)
    add_fork(store, AG1, R1, "torn_down", updated=NEW)  # not old enough for its own step
    script_list(fakes)
    original = _Prune._throwaways_settled  # pyright: ignore[reportPrivateUsage]

    def settled_then_a_record_appears(self: _Prune, round_id: str, recorded: str | None) -> bool:
        found = original(self, round_id, recorded)
        add_record(store, K1, R1, state="pending", ended=None)  # written after the checks
        return found

    monkeypatch.setattr(_Prune, "_throwaways_settled", settled_then_a_record_appears)
    out = rig.run()
    assert out["by"][("round", R1)] == ("skipped", "in_use")
    assert ids(store, "forks", "agent_id") == {AG1}


def test_a_round_whose_pr_reopened_after_the_checks_stays_with_its_fork_row(
    store: Store, rig: Rig, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_pr(store)
    add_round(store, R1)
    add_fork(store, AG1, R1, "torn_down", updated=NEW)  # not old enough for its own step
    script_list(fakes)
    original = _Prune._throwaways_settled  # pyright: ignore[reportPrivateUsage]

    def settled_then_the_pr_reopens(self: _Prune, round_id: str, recorded: str | None) -> bool:
        found = original(self, round_id, recorded)
        sql(store, "UPDATE prs SET host_state = 'open'")
        return found

    monkeypatch.setattr(_Prune, "_throwaways_settled", settled_then_the_pr_reopens)
    out = rig.run()
    assert out["by"][("round", R1)] == ("skipped", "in_use")
    assert ids(store, "forks", "agent_id") == {AG1} and ids(store, "rounds") == {R1}


def test_a_truncated_stored_directory_listing_is_a_warning(
    store: Store, rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prune_mod, "MAX_DIRS", 2)
    for owner in (K1, K2, K3):
        put_files(store, owner, "left by a crash", mtime=NOW - 2 * 3600)
    out = rig.run(wtctl=False)
    assert "stored_files_truncated" in out["warnings"]
    assert [files_of(store, k) == [] for k in (K1, K2, K3)] == [True, True, False]


# ---- stored files nobody names ------------------------------------------------------------------


def test_an_orphan_record_directory_is_swept_after_the_grace_period_only(
    store: Store, rig: Rig
) -> None:
    put_files(store, K1, "left by a crash", mtime=NOW - 2 * 3600)
    put_files(store, K2, "being written right now", mtime=NOW - 60)
    rig.run(wtctl=False)
    assert files_of(store, K1) == [] and len(files_of(store, K2)) == 1


def test_a_directory_with_a_recent_file_is_not_swept(store: Store, rig: Rig) -> None:
    put_files(store, K1, "old", "refreshed", mtime=NOW - 2 * 3600)
    assert store.source is not None
    name = sha("refreshed")
    os.utime(store.source.path / "files" / K1 / name, (NOW - 10, NOW - 10))
    rig.run(wtctl=False)
    assert len(files_of(store, K1)) == 2


def test_the_files_a_record_names_stay_and_an_edit_s_orphans_go(
    store: Store, rig: Rig, fakes: Fakes
) -> None:
    add_pr(store, state="open")
    add_round(store, R1, state="pending", ended=None)
    diff, message, reply = put_files(store, K1, "diff", "message", "reply")
    stale = put_files(store, K1, "old message", "old reply")  # replaced by an `edit`
    add_record(store, K1, R1, state="pending", ended=None, files=(diff,))
    sql(store, "UPDATE records SET message_sha256 = ?", message)
    sql(
        store,
        "INSERT INTO record_replies (record, position, comment_id, body_sha256, dedupe_key)"
        " VALUES (?, 0, 'c1', ?, 'k')",
        K1, reply,
    )  # fmt: skip
    # a dropped reply keeps its row, so its file is named too
    dropped = put_files(store, K1, "dropped reply")[0]
    sql(
        store,
        "INSERT INTO record_replies (record, position, comment_id, body_sha256, dedupe_key,"
        " status) VALUES (?, 1, 'c2', ?, 'k2', 'dropped')",
        K1, dropped,
    )  # fmt: skip
    stamp(store, K1, OLD)
    script_list(fakes)
    rig.run()
    assert set(files_of(store, K1)) == {diff, message, reply, dropped}
    assert not set(stale) & set(files_of(store, K1))


def test_a_young_orphan_file_of_an_open_record_is_kept(store: Store, rig: Rig) -> None:
    add_pr(store, state="open")
    add_round(store, R1, state="pending", ended=None)
    diff, message = put_files(store, K1, "diff", "message")
    add_record(store, K1, R1, state="pending", ended=None, files=(diff,))
    sql(store, "UPDATE records SET message_sha256 = ?", message)
    (fresh,) = put_files(store, K1, "an edit in flight", mtime=NOW - 30)
    os.utime(store.source.path / "files" / K1 / fresh, (NOW - 30, NOW - 30))  # type: ignore[union-attr]
    rig.run(wtctl=False)
    assert fresh in files_of(store, K1)


def test_a_round_directory_goes_when_its_round_is_gone_or_old_and_terminal(
    store: Store, rig: Rig
) -> None:
    add_pr(store, state="open")
    add_round(store, R1, ended=OLD, number=1)  # terminal and old: its lists are dead
    add_round(store, R2, state="running", ended=None, number=2)
    put_files(store, R1, "lists")
    put_files(store, R2, "lists")
    put_files(store, R3, "lists")  # no round row
    rig.run(wtctl=False)
    assert files_of(store, R1) == [] and files_of(store, R3) == []
    assert len(files_of(store, R2)) == 1


def test_a_digest_directory_no_pr_has_goes_one_of_a_known_pr_stays(store: Store, rig: Rig) -> None:
    add_pr(store, state="open")
    put_files(store, pr_digest(PR), "body")
    put_files(store, "f" * 20, "stranger")
    rig.run(wtctl=False)
    assert len(files_of(store, pr_digest(PR))) == 1 and files_of(store, "f" * 20) == []


def test_a_directory_with_another_name_is_left_alone(store: Store, rig: Rig) -> None:
    put_files(store, "some-other-dir", "x")
    rig.run(wtctl=False)
    assert len(files_of(store, "some-other-dir")) == 1


def test_a_directory_holding_a_symlink_is_not_removed(
    store: Store, rig: Rig, tmp_path: Path
) -> None:
    put_files(store, K1, "x")
    assert store.source is not None
    target = tmp_path / "precious"
    target.write_text("keep me")
    link = store.source.path / "files" / K1 / "link"
    link.symlink_to(target)
    os.utime(link, (OLD, OLD), follow_symlinks=False)
    os.utime(link.parent, (OLD, OLD))
    out = rig.run(wtctl=False)
    assert target.read_text() == "keep me"
    assert "stored_files_left" in out["warnings"]


def test_a_symlinked_owner_directory_is_not_followed(
    store: Store, rig: Rig, tmp_path: Path
) -> None:
    assert store.source is not None
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x").write_text("keep me")
    (store.source.path / "files").mkdir(exist_ok=True)
    (store.source.path / "files" / K1).symlink_to(outside)
    rig.run(wtctl=False)
    assert (outside / "x").read_text() == "keep me"


# ---- dry run ------------------------------------------------------------------------------------


def snapshot(store: Store) -> dict[str, Any]:
    assert store.source is not None
    tables = [r[0] for r in sql(store, "SELECT name FROM sqlite_master WHERE type = 'table'")]
    rows = {t: sorted(map(repr, sql(store, f"SELECT * FROM {t}"))) for t in tables}
    tree = sorted(
        str(p.relative_to(store.source.path)) for p in (store.source.path / "files").rglob("*")
    )
    return {"rows": rows, "tree": tree}


def test_a_dry_run_reports_and_changes_nothing(store: Store, rig: Rig, fakes: Fakes) -> None:
    add_pr(store)
    add_comment(store)
    add_round(store, R1, wt=WT1)
    add_fork(store, AG1, R1, "torn_down")
    (diff,) = put_files(store, K1, "diff")
    add_record(store, K1, R1, files=(diff,))
    sql(
        store,
        "INSERT INTO throwaway_cleanups (throwaway_id, round, role, state, updated_at)"
        " VALUES (?, ?, 'round', 'pending', ?)",
        WT1, R1, OLD,
    )  # fmt: skip
    put_files(store, K2, "orphan")
    sql(
        store,
        "INSERT INTO access_cache (repo, author_id, login, fetched_at) VALUES ('r', 'a', 'l', 1)",
    )
    script_list(fakes, record(WT1, R1, created=OLD_ISO), record(WT2, R2, created=OLD_ISO))
    before = snapshot(store)
    out = rig.run(dry=True)
    assert snapshot(store) == before
    assert remove_calls(fakes) == []
    assert out["by"][("throwaway", WT1)] == ("would_delete", None)
    assert out["by"][("throwaway", WT2)] == ("skipped", "unknown_throwaway")
    assert out["by"][("pending", K1)] == ("would_delete", None)
    # what would go counts as gone for what depends on it: the round follows
    assert out["by"][("round", R1)] == ("would_delete", None)
    assert out["by"][("comments", PR)] == ("would_delete", None)


def test_a_dry_run_and_a_real_run_agree(store: Store, rig: Rig, fakes: Fakes) -> None:
    add_pr(store)
    add_comment(store)
    add_round(store, R1, wt=WT1)
    add_record(store, K1, R1)
    script_list(fakes, record(WT1, R1, created=OLD_ISO))
    script_list(fakes, record(WT1, R1, created=OLD_ISO))
    script_remove(fakes, WT1, R1)
    dry = rig.run(dry=True)
    real = rig.run()
    swap = {"would_delete": "deleted"}
    assert {k: (swap.get(v[0], v[0]), v[1]) for k, v in dry["by"].items()} == real["by"]


# ---- the append-only files and the lease --------------------------------------------------------


def test_log_and_audit_are_never_touched(store: Store, rig: Rig) -> None:
    assert store.source is not None
    paths = [store.source.path / "log.jsonl", store.source.path / "audit.jsonl"]
    for p in paths:
        p.write_text('{"ts":"2000-01-01T00:00:00Z"}\n')
        p.chmod(0o600)
        os.utime(p, (OLD, OLD))
    add_pr(store)
    add_comment(store)
    rig.run(timedelta(0), wtctl=False)
    for p in paths:
        assert p.read_text() == '{"ts":"2000-01-01T00:00:00Z"}\n' and p.stat().st_mtime == OLD


def test_a_run_logs_its_warnings(store: Store, gateway: Gateway, fakes: Fakes) -> None:
    from review_respond.audit import JsonlFile

    seed_terminal_round(store)
    fakes.script("wtctl", "list", json=wt_error("internal"), exit=1)
    assert store.source is not None
    log = LogWriter(JsonlFile(store.source, "log.jsonl"), clock=FakeClock())
    lease = store.try_acquire(pass_lease_key(), heartbeat=None)
    assert lease is not None
    _Prune(store, Config(), CUTOFF_30D, lease=lease, wtctl=Wtctl(gateway), log=log).run()
    lease.release()
    lines = (store.source.path / "log.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["code"] == "throwaway_list_failed"
    schemas.validate("review-respond/log.json", json.loads(lines[0]))


def test_prune_releases_the_pass_lease(store: Store, rig: Rig) -> None:
    rig.run(wtctl=False)
    assert store.read_lease(pass_lease_key()) is None


def test_throwaways_that_are_never_removable_do_not_use_up_the_cap(
    store: Store, rig: Rig, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(prune_mod, "MAX_LISTED", 3)
    seed_terminal_round(store)
    strangers: list[dict[str, Any]] = []
    for i in range(3):  # older than the removable one, and never removable
        rec = record(wt_name(i), None, created=iso_ago(100 + i))
        rec["labels"] = ["app=review-respond"]
        strangers.append(rec)
    removable = record(WT1, R1, role="clean", created=iso_ago(30))
    script_list(fakes, removable, *strangers)
    script_remove(fakes, WT1, R1)
    out = rig.run()
    assert remove_calls(fakes) == [WT1]
    assert out["by"][("throwaway", WT1)] == ("deleted", None)


def _attention_row(store: Store, key: str, reason: str, obj: str, delivered: float | None) -> None:
    sql(
        store,
        "INSERT INTO outbox (event_id, hook, object_type, object_id, reason, dedupe_key, payload,"
        " created_at, delivered_at) VALUES (?, 'post-attention', 'pr', ?, ?, ?, '{}', 1, ?)",
        "ev-" + key * 16, obj, reason, key, delivered,
    )  # fmt: skip


def test_an_ineligible_comment_marker_stays_while_its_pr_is_stored(store: Store, rig: Rig) -> None:
    add_pr(store, state="open")
    _attention_row(store, "a", "ineligible_comment", PR, OLD)
    _attention_row(store, "b", "ineligible_comment", PR_B, OLD)  # no row for this PR
    rig.run(wtctl=False)
    assert ids(store, "outbox", "dedupe_key") == {"a"}


def test_prune_keeps_the_newest_row_of_each_object_and_reason_so_episodes_continue(
    store: Store, rig: Rig
) -> None:
    from review_respond import outbox

    add_pr(store, state="open")
    digest = pr_digest(PR)
    for _ in range(3):
        with store.transaction() as conn:
            outbox.queue_attention(
                conn, object_type="pr", object_id=PR, reason="round_limit",
                details={"rounds": 3}, now=OLD,
            )  # fmt: skip
    sql(store, "UPDATE outbox SET delivered_at = ?", OLD)
    rig.run(wtctl=False)
    assert ids(store, "outbox", "dedupe_key") == {f"{digest}.round_limit.2"}
    with store.transaction() as conn:
        outbox.queue_attention(
            conn, object_type="pr", object_id=PR, reason="round_limit",
            details={"rounds": 3}, now=NOW,
        )  # fmt: skip
    assert ids(store, "outbox", "dedupe_key") == {
        f"{digest}.round_limit.2",
        f"{digest}.round_limit.3",
    }
