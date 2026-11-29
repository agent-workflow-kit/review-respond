"""``check_done`` with the diff stage (docs/interface.md: Job, Stored diff): the outcomes that end
the round (``empty_result``, ``diff_failed``, ``path_state``), the clean checkout that is always
accounted for and a job killed in the middle of ``extract``."""

# ruff: noqa: F811
from __future__ import annotations

import os
import signal
import time
from typing import Any

import pytest

from review_respond.cleanup import Cleanup
from review_respond.gateway import Gateway
from tests.harness.plugin import World
from tests.test_finalizer import warnings
from tests.test_job import (
    C1,
    CLEAN,
    Scene,
    artifact_file,
    good_artifact,
    make_round,
    scene,  # noqa: F401 - fixture
    script_clean,
    script_label,
    script_reads,
    script_resume,
    script_show,
    script_throwaway,
    script_wait,
    show_after,
    start_job,
    wait_for,
)


def prepare(sc: Scene, artifact: dict[str, Any], **clean: Any) -> None:
    (sc.root / "src").mkdir(exist_ok=True)
    (sc.root / "src" / "app.py").write_text("x = 1\n")
    script_reads(sc)
    script_throwaway(sc)
    script_resume(sc)
    script_wait(sc)
    if clean.pop("label", False):  # only a round that reaches ``pending`` labels its throwaway
        script_label(sc)
    if clean.pop("clean", True):
        script_clean(sc, **clean)
    script_show(sc, show_after(sc, artifact=artifact_file(sc, artifact)))


def clean_rows(sc: Scene) -> list[tuple[Any, ...]]:
    return sc.sql("SELECT throwaway_id, role, state FROM throwaway_cleanups WHERE role = 'clean'")


def test_no_replies_and_no_change_fails_the_round_empty_result(scene: Scene) -> None:
    prepare(scene, good_artifact(replies=[]), extracted={"src/app.py": "x = 0\n"})
    assert scene.job() == 12
    row = scene.round()
    assert (row["state"], row["failure_reason"], row["failure_detail"]) == (
        "failed", "empty_result", None,
    )  # fmt: skip
    assert row["counted"] == 1 and scene.comment_states()[C1] == "unhandled"
    assert clean_rows(scene) == [(CLEAN, "clean", "removed")]
    names = [c.command for c in scene.calls("wtctl")]
    assert names[names.index("extract") + 1] == "remove"


def test_replies_with_no_change_are_not_empty_result(scene: Scene) -> None:
    prepare(scene, good_artifact(), label=True, extracted={"src/app.py": "x = 0\n"})
    assert scene.job() == 0
    assert scene.round()["state"] == "pending"


def test_recording_the_pending_record_logs_its_first_pending_state_event(
    scene: Scene,
) -> None:
    from tests.test_check import log_events

    prepare(scene, good_artifact(), label=True, extracted={"src/app.py": "x = 0\n"})
    assert scene.job() == 0
    record_id = scene.sql("SELECT id FROM records")[0][0]
    events = [e for e in log_events(scene.world) if e["event"] == "pending_state"]
    assert [(e["pending"], e["from"], e["to"], e["reason"]) for e in events] == [
        (record_id, None, "pending", "recorded")
    ]


def test_a_refused_extract_fails_the_round_diff_failed_and_removes_the_clean_checkout(
    scene: Scene,
) -> None:
    prepare(scene, good_artifact(), extract_exit=12)
    assert scene.job() == 12
    row = scene.round()
    assert (row["state"], row["failure_reason"], row["failure_detail"]) == (
        "failed", "diff_failed", None,
    )  # fmt: skip
    assert clean_rows(scene) == [(CLEAN, "clean", "removed")]
    assert not scene.calls("wtctl", "label")


def test_a_clean_checkout_that_cannot_be_created_is_diff_failed(scene: Scene) -> None:
    prepare(scene, good_artifact(), clean=False)
    scene.fakes.script(
        "wtctl", "create", exit=12, schema=False,
        json={"error": {"code": "ref_not_found", "message": "gone"}},
    )  # fmt: skip
    assert scene.job() == 12
    assert scene.round()["failure_reason"] == "diff_failed" and clean_rows(scene) == []


def test_an_extract_report_that_names_other_paths_is_diff_failed(scene: Scene) -> None:
    prepare(scene, good_artifact(), extracted={"src/app.py": "x = 1\n", "other.py": "y\n"})
    assert scene.job() == 12
    assert scene.round()["failure_reason"] == "diff_failed"


def test_a_throwaway_that_changed_after_validation_still_fails_path_state_first(
    scene: Scene,
) -> None:
    prepare(scene, good_artifact(), clean=False)
    (scene.root / "src" / "app.py").unlink()
    assert scene.job() == 12
    row = scene.round()
    assert (row["failure_reason"], row["failure_detail"]) == ("artifact_invalid", "path_state")
    assert not scene.calls("wtctl", "extract")


def test_a_deleted_file_is_reported_and_staged(scene: Scene) -> None:
    prepare(
        scene,
        good_artifact(changed_files=[], deleted_files=["old.py"]),
        label=True,
        base={"old.py": "gone\n", "src/app.py": "x\n"},
        extracted={},
        deleted=["old.py"],
    )
    assert scene.job() == 0
    assert scene.round()["state"] == "pending"
    assert clean_rows(scene) == [(CLEAN, "clean", "removed")]


def test_a_removal_that_is_refused_leaves_the_checkout_recorded(scene: Scene) -> None:
    prepare(scene, good_artifact(), label=True, remove=False)
    scene.fakes.script(
        "wtctl", "remove", exit=20, schema=False,
        json={"error": {"code": "in_use", "message": "busy", "reason": "in_use"}},
    )  # fmt: skip
    assert scene.job() == 0
    assert clean_rows(scene) == [(CLEAN, "clean", "pending")]


def test_a_job_killed_while_extract_runs_leaves_a_recorded_clean_checkout_for_the_cleanup(
    world: World, capsys: pytest.CaptureFixture[str], gateway: Gateway
) -> None:
    sc = make_round(world, capsys)
    (sc.root / "src").mkdir(exist_ok=True)
    (sc.root / "src" / "app.py").write_text("x = 1\n")
    script_reads(sc)
    script_throwaway(sc)
    script_resume(sc)
    script_wait(sc)
    script_show(sc, show_after(sc, artifact=artifact_file(sc, good_artifact())))
    script_clean(sc, remove=False)
    # extract answers late (a few seconds, so the fake cannot linger): the job is killed while it
    # waits. This shows: the clean row is recorded before extract starts, the round stays running
    # and the cleanup removes the row's checkout; it does not test extract's own atomicity (the
    # double's is tested in test_diffstage.py).
    entries = sc.fakes._load()["entries"]  # type: ignore[attr-defined]
    for entry in entries:
        if entry["command"] == "extract":
            entry["result"]["sleep"] = 5.0
    sc.fakes._save({"entries": entries})  # type: ignore[attr-defined]
    proc = start_job(sc)
    wait_for(sc, "wtctl", "extract")
    # the recorded row exists before extract started; kill the job by its exact pid
    assert clean_rows(sc) == [(CLEAN, "clean", "pending")]
    os.kill(proc.pid, signal.SIGKILL)
    proc.communicate(timeout=60)
    deadline = time.monotonic() + 10.0
    while True:  # bounded poll: the killed job's state is readable
        try:
            row = sc.round()
            break
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)
    # no half state: the round is still running, nothing was recorded for it, the comments stay
    # delivered, and the recorded clean checkout is what is left for the cleanup
    assert (row["state"], row["failure_reason"]) == ("running", None)
    assert sc.comment_states()[C1] == "delivered"
    assert clean_rows(sc) == [(CLEAN, "clean", "pending")]
    # once the round ends, the cleanup removes it (and only it) from the recorded id
    sc.sql("UPDATE rounds SET state = 'failed', failure_reason = 'job_lost', ended_at = 1")
    from review_respond.store import Store, open_state_dir, pr_digest, pr_lease_key
    from tests.harness.throwaways import record, removed
    from tests.test_check import PR7

    sc.fakes.script("wtctl", "show", json=record(CLEAN, sc.rid, role="clean"),
                    match={"positionals": {"selector": CLEAN}})  # fmt: skip
    sc.fakes.script("wtctl", "remove", json=removed(CLEAN, sc.rid),
                    match={"positionals": {"selector": CLEAN}})  # fmt: skip
    store = Store.open(open_state_dir(sc.state), write=True, close_state=True)
    try:
        lease = store.try_acquire(pr_lease_key(pr_digest(PR7)), heartbeat=None)
        assert lease is not None
        report = Cleanup(store, gateway.wtctl).run_pr(lease, PR7)
        lease.release()
    finally:
        store.close()
    assert CLEAN in report.removed


# ---- the record ----------------------------------------------------------------------------


def test_the_record_keeps_the_stored_diff_and_the_files_under_its_own_directory(
    scene: Scene,
) -> None:
    prepare(scene, good_artifact(), label=True)
    assert scene.job() == 0
    ((rid, diff_sha, message_sha, state),) = scene.sql(
        "SELECT id, diff_sha256, message_sha256, state FROM records"
    )
    assert state == "pending" and diff_sha is not None
    files = sorted(p.name for p in (scene.state / "files" / rid).iterdir())
    assert (
        sorted(
            [
                diff_sha,
                message_sha,
                *[r[0] for r in scene.sql("SELECT body_sha256 FROM record_replies")],
            ]
        )
        == files
    )


def test_a_replies_only_round_records_no_diff(scene: Scene) -> None:
    prepare(scene, good_artifact(), label=True, extracted={"src/app.py": "x = 0\n"})
    assert scene.job() == 0
    assert scene.sql("SELECT diff_sha256, changed_files, deleted_files FROM records") == [
        (None, "[]", "[]")
    ]


def test_a_label_that_cannot_be_added_does_not_undo_the_record(scene: Scene) -> None:
    prepare(scene, good_artifact())
    scene.fakes.script(
        "wtctl", "label add", exit=12, schema=False,
        json={"error": {"code": "lower_failed", "message": "no"}},
    )  # fmt: skip
    assert scene.job() == 0
    assert scene.round()["state"] == "pending"
    assert scene.sql("SELECT count(*) FROM records") == [(1,)]


def test_a_record_that_cannot_be_written_leaves_no_files_and_the_round_not_pending(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from review_respond import job as job_mod

    def boom(*args: Any, **kw: Any) -> None:
        raise sqlite3.IntegrityError("simulated")

    monkeypatch.setattr(job_mod, "insert_record", boom)
    prepare(scene, good_artifact())
    assert scene.job() == 12  # a store failure ends the round diff_failed
    row = scene.round()
    assert (row["state"], row["failure_reason"]) == ("failed", "diff_failed")
    assert scene.sql("SELECT count(*) FROM records") == [(0,)]
    files = scene.state / "files"
    assert not [p for p in files.iterdir() if p.name.startswith("rp-")] if files.exists() else True


def test_a_log_failure_after_the_commit_keeps_the_record_and_its_files(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_respond.audit import LogWriter
    from review_respond.errors import CliError

    real_emit = LogWriter.emit

    def emit(self: Any, event: str, fields: Any, **kw: Any) -> bool:
        if event == "round_state" and fields.get("to") == "pending":
            raise CliError("state_unsafe", "simulated unsafe log")
        return real_emit(self, event, fields, **kw)

    monkeypatch.setattr(LogWriter, "emit", emit)
    prepare(scene, good_artifact())
    assert scene.job() != 0
    assert scene.round()["state"] == "pending"
    ((record_id, diff_file),) = scene.sql("SELECT id, diff_file_sha256 FROM records")
    assert (scene.state / "files" / record_id / diff_file).is_file()


@pytest.mark.parametrize(
    "error",
    [OSError(28, "No space left on device"), __import__("sqlite3").OperationalError("disk full")],
)
def test_a_store_failure_ends_the_round_diff_failed_and_leaves_no_files(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    from review_respond import job as job_mod

    def boom(*args: Any, **kw: Any) -> None:
        raise error

    monkeypatch.setattr(job_mod, "store_files", boom)
    prepare(scene, good_artifact())
    assert scene.job() == 12
    row = scene.round()
    assert (row["state"], row["failure_reason"]) == ("failed", "diff_failed")
    assert scene.sql("SELECT count(*) FROM records") == [(0,)]
    files = scene.state / "files"
    assert not [p for p in files.iterdir() if p.name.startswith("rp-")] if files.exists() else True
    assert "diff_failed" in warnings(scene.world)


def test_a_state_unsafe_store_failure_propagates_and_does_not_end_the_round_diff_failed(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_respond import job as job_mod
    from review_respond.errors import CliError

    def boom(*args: Any, **kw: Any) -> None:
        raise CliError("state_unsafe", "simulated")

    monkeypatch.setattr(job_mod, "store_files", boom)
    prepare(scene, good_artifact())
    assert scene.job() != 0
    assert scene.round()["failure_reason"] != "diff_failed"


@pytest.mark.parametrize("kind", ["lease_timeout", "busy", "busy_database", "not_found"])
def test_a_contention_store_failure_propagates_and_does_not_end_the_round(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from review_respond import job as job_mod
    from review_respond import store as store_mod
    from review_respond.errors import CliError

    errors: dict[str, CliError] = {
        "lease_timeout": CliError("lease_timeout", "simulated"),
        "busy": CliError("refused", "simulated", reason="busy"),
        "busy_database": store_mod._busy_error(),  # pyright: ignore[reportPrivateUsage]
        "not_found": CliError("not_found", "simulated"),
    }

    def boom(*args: Any, **kw: Any) -> None:
        raise errors[kind]

    monkeypatch.setattr(job_mod, "store_files", boom)
    prepare(scene, good_artifact())
    assert scene.job() != 0
    row = scene.round()
    assert row["failure_reason"] != "diff_failed"
