"""Real processes racing the cleanup (docs/interface.md: Cleanup, Concurrency).

Workers start together on a go file so their work really overlaps. The outcome is read from what
each reports, from the database and from the fakes' recorded calls, never from the order of a log.
The PIDs are recorded in ``world.procs``. Each race repeats a few times.
"""

from __future__ import annotations

import os
import select
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from review_respond import lineage
from review_respond.store import Store, open_state_dir
from tests.harness.plugin import World
from tests.harness.throwaways import record, removed
from tests.test_cleanup import FORK1, WT1, ended, rows
from tests.test_lineage import ORIGINAL, set_base
from tests.test_rounds import Env

WORKER = Path(__file__).parent / "harness" / "cleanup_worker.py"
ATTEMPTS = range(5)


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


def launch(
    world: World, store: Store, go: Path, action: str, *args: str
) -> subprocess.Popen[bytes]:
    proc = subprocess.Popen(
        [sys.executable, "-I", str(WORKER), str(store.state_path), str(go), action, *args],
        env=world.env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    world.procs.record(proc.pid)
    return proc


def line(proc: subprocess.Popen[bytes], timeout: float = 60.0) -> str:
    assert proc.stdout is not None
    deadline = time.monotonic() + timeout
    buf = b""
    while b"\n" not in buf:
        left = deadline - time.monotonic()
        assert left > 0, f"worker {proc.pid} said nothing (have {buf!r})"
        ready, _, _ = select.select([proc.stdout.fileno()], [], [], left)
        if ready:
            chunk = os.read(proc.stdout.fileno(), 4096)
            assert chunk, (
                f"worker {proc.pid} exited ({buf!r}, {proc.stderr and proc.stderr.read()!r})"
            )
            buf += chunk
    return buf.split(b"\n", 1)[0].decode()


def race(world: World, store: Store, tmp_path: Path, jobs: list[tuple[str, ...]]) -> list[str]:
    go = tmp_path / "go"
    procs = [launch(world, store, go, *job) for job in jobs]
    try:
        assert [line(p) for p in procs] == ["READY"] * len(procs)
        go.write_text("go")
        results = [line(p) for p in procs]
        for p in procs:
            assert p.wait(timeout=60) == 0
        return results
    finally:
        for p in procs:
            if p.poll() is None:
                p.wait(timeout=60)


def release(env: Env) -> None:
    assert env.lease is not None
    env.lease.release()
    env.lease = None


@pytest.mark.parametrize("attempt", ATTEMPTS)
def test_two_cleanups_of_one_pr_remove_the_throwaway_once(
    world: World, store: Store, env: Env, tmp_path: Path, attempt: int
) -> None:
    rid = ended(env, "failed")
    release(env)
    world.fakes.script("wtctl", "show", json=record(WT1, rid), times=None)
    world.fakes.script(
        "wtctl", "remove", json=removed(WT1, rid), sleep=0.3
    )  # a second call is unscripted
    results = race(world, store, tmp_path, [("pr", env.pr), ("pr", env.pr)])
    assert sorted(r.split("=")[0] for r in results) in (
        ["RESULT removed", "RESULT skipped"],
        ["RESULT removed", "RESULT removed"],  # the second finds it done: removed is then empty
    )
    assert len(world.fakes.calls("wtctl", "remove")) == 1
    assert rows(store) == {WT1: ("removed", 0)}
    assert lineage.get_fork(store.conn, FORK1) is not None


@pytest.mark.parametrize("attempt", ATTEMPTS)
def test_a_cleanup_racing_the_end_of_a_round_removes_only_after_it_ended(
    world: World, store: Store, env: Env, tmp_path: Path, attempt: int
) -> None:
    rid = ended(env, "running")
    release(env)
    world.fakes.script("wtctl", "show", json=record(WT1, rid), times=None)
    world.fakes.script("wtctl", "remove", json=removed(WT1, rid))
    race(world, store, tmp_path, [("pr", env.pr), ("finish", rid)])
    state = store.conn.execute("SELECT state FROM rounds WHERE id = ?", (rid,)).fetchone()[0]
    assert state == "failed"
    removes = world.fakes.calls("wtctl", "remove")
    if removes:  # the round had ended when the cleanup looked: nothing else could have been removed
        assert rows(store) == {WT1: ("removed", 0)}
    else:  # the cleanup ran first and found a running round: the next pass removes it
        assert rows(store) == {}
        (tmp_path / "again").mkdir()
        again = race(world, store, tmp_path / "again", [("pr", env.pr)])
        assert again == [f"RESULT removed={WT1}"]
    assert len(world.fakes.calls("wtctl", "remove")) == 1


@pytest.mark.parametrize("attempt", ATTEMPTS)
def test_a_pr_cleanup_racing_the_state_wide_one_loses_nothing(
    world: World, store: Store, env: Env, tmp_path: Path, attempt: int
) -> None:
    rid = ended(env, "failed")
    release(env)
    store.source.write_private_file("prompts", f"{rid}.md", b"x")  # type: ignore[union-attr]
    world.fakes.script("wtctl", "show", json=record(WT1, rid), times=None)
    world.fakes.script("wtctl", "remove", json=removed(WT1, rid))
    world.fakes.script("wtctl", "list", json={"records": [], "foreign": []}, times=None)
    results = race(world, store, tmp_path, [("pr", env.pr), ("global",)])
    assert sorted(r.split("=")[0] for r in results) == ["RESULT removed", "RESULT swept"]
    assert not (store.source.path / "prompts" / f"{rid}.md").exists()  # type: ignore[union-attr]
    assert rows(store) == {WT1: ("removed", 0)}
