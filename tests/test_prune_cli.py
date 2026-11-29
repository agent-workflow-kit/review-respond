"""`prune` through the CLI entry: the lease, the flags and the output document."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_respond.cli import main
from review_respond.store import Store, open_state_dir, pass_lease_key
from tests.harness import schemas
from tests.harness.plugin import World
from tests.test_prune import K1, OLD, PR, R1, add_pr, add_record, add_round, ids


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any], str]:
    code = main(["prune", "--json", *argv])
    out, err = capsys.readouterr()
    return code, json.loads(out) if out.strip() else {}, err


@pytest.fixture
def state(world: World, capsys: pytest.CaptureFixture[str]) -> Path:
    assert run(capsys)[0] == 0  # creates the state directory and migrates it
    return Path(world.env["XDG_STATE_HOME"]) / "review-respond"


@pytest.fixture
def store(state: Path) -> Iterator[Store]:
    opened = Store.open(open_state_dir(state), write=True, close_state=True)
    yield opened
    opened.close()


def script_empty_lists(world: World, times: int = 1) -> None:
    for _ in range(times):
        world.fakes.script("wtctl", "list", json={"records": [], "foreign": []})


def seed(store: Store) -> None:
    add_pr(store)
    add_round(store, R1, wt=None)
    add_record(store, K1, R1)


def test_an_empty_state_prints_an_empty_valid_result(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = run(capsys)
    assert code == 0
    schemas.validate("review-respond/cli/prune.json", doc)
    assert doc == {
        "already_running": False,
        "dry_run": False,
        "older_than": "30d",
        "results": [],
        "warnings": [],
    }


def test_older_than_is_reported_and_used(
    store: Store, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    add_pr(store, state="open")
    add_round(store, R1, state="pending", ended=None)
    add_record(store, K1, R1, state="rejected", ended=OLD)
    store.close()
    script_empty_lists(world, 2)
    code, doc, _ = run(capsys, "--older-than", "3650d")
    assert (code, doc["older_than"], doc["results"]) == (0, "3650d", [])
    code, doc, _ = run(capsys, "--older-than", "1h")
    assert doc["older_than"] == "1h"
    assert doc["results"] == [
        {"object_type": "pending", "id": K1, "result": "deleted", "reason": None}
    ]
    schemas.validate("review-respond/cli/prune.json", doc)


def test_the_retention_key_sets_the_default_age(
    store: Store, capsys: pytest.CaptureFixture[str], world: World, tmp_path: Path
) -> None:
    config = tmp_path / "c.yaml"
    config.write_text("retention:\n  records: 3650d\n")
    config.chmod(0o600)
    seed(store)
    store.close()
    script_empty_lists(world)
    code, doc, _ = run(capsys, "--config", str(config))
    assert (code, doc["older_than"], doc["results"]) == (0, "3650d", [])


def test_a_second_prune_reports_already_running_and_removes_nothing(
    store: Store, capsys: pytest.CaptureFixture[str], state: Path
) -> None:
    seed(store)
    holder = store.try_acquire(pass_lease_key(), heartbeat=None)
    assert holder is not None
    other = Store.open(open_state_dir(state), write=True, close_state=True)
    try:
        code, doc, _ = run(capsys)
    finally:
        other.close()
        holder.release()
    assert code == 0 and doc["already_running"] is True and doc["results"] == []
    assert ids(store, "records") == {K1}


def test_a_pass_lease_held_by_a_check_blocks_prune_and_is_not_taken_over(
    store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(store)
    holder = store.try_acquire(pass_lease_key(), heartbeat=None)
    assert holder is not None
    store.close()
    try:
        assert run(capsys)[1]["already_running"] is True
    finally:
        holder.release()


def test_dry_run_with_no_state_creates_nothing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    code, doc, _ = run(capsys, "--dry-run")
    state = Path(world.env["XDG_STATE_HOME"]) / "review-respond"
    assert code == 0 and doc["dry_run"] is True and doc["results"] == []
    assert not state.exists()


def test_dry_run_lists_and_changes_nothing(
    store: Store, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    seed(store)
    store.close()
    script_empty_lists(world)
    code, doc, _ = run(capsys, "--dry-run")
    assert code == 0 and doc["dry_run"] is True
    assert {(r["object_type"], r["result"]) for r in doc["results"]} == {
        ("pending", "would_delete"),
        ("round", "would_delete"),
    }
    schemas.validate("review-respond/cli/prune.json", doc)
    again = Store.open(open_state_dir(store.state_path), write=True, close_state=True)
    try:
        assert ids(again, "records") == {K1} and ids(again, "rounds") == {R1}
        assert ids(again, "prs", "pr") == {PR}
    finally:
        again.close()


def test_a_real_run_removes_what_the_dry_run_said(
    store: Store, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    seed(store)
    store.close()
    script_empty_lists(world, 2)
    dry = run(capsys, "--dry-run")[1]
    real = run(capsys)[1]
    swap = {"would_delete": "deleted"}
    assert [(r["object_type"], r["id"], swap[r["result"]]) for r in dry["results"]] == [
        (r["object_type"], r["id"], r["result"]) for r in real["results"]
    ]
    assert real["results"] and all(r["result"] == "deleted" for r in real["results"])


def test_the_human_output_lists_each_result(
    store: Store, capsys: pytest.CaptureFixture[str], world: World
) -> None:
    seed(store)
    store.close()
    script_empty_lists(world)
    assert main(["prune", "--dry-run"]) == 0
    out, _ = capsys.readouterr()
    assert f"would_delete pending {K1}" in out
