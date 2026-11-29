"""`export [--since T]` (docs/interface.md: export): the records of both append-only files as
JSON lines, whole records only, merged by time, read-only."""

from __future__ import annotations

import inspect
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from review_respond import exportcmd, output
from review_respond.audit import MAX_READ_LINE, LogWriter, open_jsonl_files
from review_respond.cli import main
from review_respond.store import open_state_dir
from tests.harness import schemas
from tests.harness.plugin import World

AUDIT_1 = {"ts": "2026-01-01T10:00:00Z", "phase": "outcome", "marker": "audit-1"}
LOG_1 = {"ts": "2026-01-01T11:00:00Z", "level": "info", "event": "check_pass", "marker": "log-1"}
AUDIT_2 = {"ts": "2026-01-01T12:00:00.5Z", "phase": "outcome", "marker": "audit-2"}
LOG_2 = {"ts": "2026-01-01T12:00:00Z", "level": "info", "event": "check_pass", "marker": "log-2"}


@pytest.fixture
def state(world: World, capsys: pytest.CaptureFixture[str]) -> Path:
    """The state directory, created by a first run (an empty export)."""
    assert main(["export"]) == 0
    capsys.readouterr()
    return Path(world.env["XDG_STATE_HOME"]) / "review-respond"


def put(path: Path, *lines: Any, mode: int = 0o600) -> None:
    data = b"".join((x if isinstance(x, bytes) else json.dumps(x).encode()) + b"\n" for x in lines)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, mode)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(path, mode)


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(["export", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def markers(out: str) -> list[str]:
    return [json.loads(line)["marker"] for line in out.splitlines()]


def test_no_files_is_an_empty_export(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys) == (0, "", "")
    code, out, _ = run(capsys, "--json")
    assert (code, json.loads(out)) == (0, [])


def test_both_files_are_merged_by_time(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    put(state / "audit.jsonl", AUDIT_1, AUDIT_2)
    put(state / "log.jsonl", LOG_1, LOG_2)
    code, out, err = run(capsys)
    assert (code, err) == (0, "")
    # a fraction sorts by value, not as text: 12:00:00Z comes before 12:00:00.5Z
    assert markers(out) == ["audit-1", "log-1", "log-2", "audit-2"]


def test_a_tie_prints_the_audit_record_first(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    put(state / "log.jsonl", {**LOG_1, "marker": "log"})
    put(state / "audit.jsonl", {**AUDIT_1, "ts": LOG_1["ts"], "marker": "audit"})
    assert markers(run(capsys)[1]) == ["audit", "log"]


def test_json_is_one_array(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    put(state / "audit.jsonl", AUDIT_1)
    put(state / "log.jsonl", LOG_1)
    code, out, _ = run(capsys, "--json")
    assert code == 0
    assert [r["marker"] for r in json.loads(out)] == ["audit-1", "log-1"]


def test_the_array_schema_accepts_what_the_writers_wrote(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    state = open_state_dir()
    audit_file, log_file = open_jsonl_files(state)
    LogWriter(log_file).warning("env_ignored", key="K")
    log_file.close()
    audit_file.close()
    state.close()
    code, out, _ = run(capsys, "--json")
    assert code == 0
    document = json.loads(out)
    assert len(document) == 1
    schemas.validate("review-respond/cli/export.json", document)


@pytest.mark.parametrize(
    ("since", "kept"),
    [
        ("2026-01-01T11:00:00Z", ["log-1", "log-2", "audit-2"]),  # inclusive
        ("2026-01-01T11:00:00+00:00", ["log-1", "log-2", "audit-2"]),
        ("2026-01-01T12:00:00+01:00", ["log-1", "log-2", "audit-2"]),  # an offset
        ("2026-01-01T12:00:00.5Z", ["audit-2"]),
        ("2027-01-01T00:00:00Z", []),
    ],
)
def test_since_keeps_records_at_or_after_the_time(
    state: Path, capsys: pytest.CaptureFixture[str], since: str, kept: list[str]
) -> None:
    put(state / "audit.jsonl", AUDIT_1, AUDIT_2)
    put(state / "log.jsonl", LOG_1, LOG_2)
    assert markers(run(capsys, "--since", since)[1]) == kept


def test_since_takes_a_duration_as_that_long_ago(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    put(state / "log.jsonl", {**LOG_1, "ts": "2001-01-01T00:00:00Z", "marker": "old"})
    put(state / "audit.jsonl", {**AUDIT_1, "ts": "2999-01-01T00:00:00Z", "marker": "future"})
    assert markers(run(capsys, "--since", "1d")[1]) == ["future"]


def test_a_bad_since_is_a_usage_error(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "--since", "yesterday")[0] == 2


def test_torn_and_damaged_lines_are_skipped_and_counted(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    long_line = b'{"ts":"2026-01-01T10:00:00Z","x":"' + b"a" * (MAX_READ_LINE + 10) + b'"}'
    put(
        state / "log.jsonl",
        LOG_1,
        b'{"ts":"2026-01-01T10:00:00Z","event":"che',  # torn
        b"not json",
        b"[1, 2]",  # not an object
        b'{"ts": NaN}',
        b'{"marker":"no-ts"}',
        b'{"ts":"2026-13-45T10:00:00Z","marker":"bad-date"}',
        b'{"ts":"yesterday","marker":"bad-ts"}',
        b"\xff\xfe",
        long_line,
        b"",  # a blank line is nothing
        LOG_2,
    )
    # a final line with no newline at all (a crashed writer)
    with open(state / "log.jsonl", "ab") as handle:
        handle.write(b'{"ts":"2026-01-01T13:00:00Z","marker":"cut"')
    code, out, err = run(capsys)
    assert code == 0
    assert markers(out) == ["log-1", "log-2"]
    assert "skipped 10 unreadable line(s)" in err


def test_quiet_hides_the_skipped_warning(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    put(state / "log.jsonl", b"not json", LOG_1)
    assert run(capsys, "--quiet") == (0, "", "")


def test_a_last_line_without_a_newline_is_still_read(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = state / "log.jsonl"
    path.write_bytes(json.dumps(LOG_1).encode())
    path.chmod(0o600)
    assert markers(run(capsys)[1]) == ["log-1"]


@pytest.mark.parametrize("name", ["audit.jsonl", "log.jsonl"])
def test_an_unsafe_file_is_state_unsafe(
    state: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    put(state / name, AUDIT_1, mode=0o644)
    code, out, _ = run(capsys, "--json")
    assert code == 12
    assert json.loads(out)["error"]["code"] == "state_unsafe"


def test_a_symlinked_file_is_refused_and_not_followed(
    state: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere.jsonl"
    put(target, LOG_1)
    (state / "log.jsonl").symlink_to(target)
    code, out, _ = run(capsys, "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "state_unsafe"


def test_a_fifo_is_refused_without_blocking(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    os.mkfifo(state / "log.jsonl", 0o600)
    code, out, _ = run(capsys, "--json")
    assert code == 12 and json.loads(out)["error"]["code"] == "state_unsafe"


def test_export_changes_nothing(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    put(state / "audit.jsonl", AUDIT_1)
    put(state / "log.jsonl", LOG_1)
    names = ("audit.jsonl", "log.jsonl")
    before = {n: (state / n).read_bytes() for n in names}
    run(capsys)
    run(capsys, "--json")
    assert before == {n: (state / n).read_bytes() for n in names}


def test_export_creates_no_log_file(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys)
    assert not (state / "audit.jsonl").exists() and not (state / "log.jsonl").exists()


def test_an_invalid_config_makes_export_exit_2(
    state: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    config = tmp_path / "bad.yaml"
    config.write_text("settle: nope\n")
    config.chmod(0o600)
    code = main(["export", "--json", "--config", str(config)])
    out, _ = capsys.readouterr()
    assert code == 2 and json.loads(out)["error"]["code"] == "config_invalid"


def test_a_number_that_cannot_be_written_back_is_a_skipped_line(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    put(
        state / "log.jsonl",
        LOG_1,
        b'{"ts":"2026-01-01T10:30:00Z","x":1e999,"marker":"inf"}',
        LOG_2,
    )
    code, out, err = run(capsys)
    assert code == 0 and markers(out) == ["log-1", "log-2"]
    assert "skipped 1 unreadable line(s)" in err
    code, out, _ = run(capsys, "--json")
    assert code == 0 and [r["marker"] for r in json.loads(out)] == ["log-1", "log-2"]


def test_each_line_is_parsed_once_in_both_modes(
    state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    put(state / "audit.jsonl", AUDIT_1, AUDIT_2)
    put(state / "log.jsonl", LOG_1, LOG_2)
    real = json.loads
    parsed: list[str] = []

    def counting(text: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(text, str) and '"marker"' in text:
            parsed.append(text)
        return real(text, *args, **kwargs)

    monkeypatch.setattr(exportcmd.json, "loads", counting)
    assert run(capsys)[0] == 0
    assert len(parsed) == 4
    parsed.clear()
    assert run(capsys, "--json")[0] == 0
    assert len(parsed) == 4


def test_the_records_are_a_stream_not_a_list(state: Path) -> None:
    put(state / "log.jsonl", LOG_1)
    audit, log = open_jsonl_files(open_state_dir())
    try:
        records, readers = exportcmd.export_records(audit, log, None)
        is_stream = inspect.isgenerator(records)
        lines = [text for text, _ in records]
        assert is_stream and len(lines) == 1 and sum(r.skipped for r in readers) == 0
    finally:
        log.close()
        audit.close()


def test_a_closed_reader_ends_the_plain_output_quietly(
    state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    put(state / "log.jsonl", b"not json", LOG_1, LOG_2)

    class Closed:
        def write(self, _text: str) -> int:
            raise BrokenPipeError

        def flush(self) -> None:
            raise BrokenPipeError

    silenced: list[int] = []
    monkeypatch.setattr(output, "_silence_stdout", lambda: silenced.append(1))
    monkeypatch.setattr(sys, "stdout", Closed())
    code = main(["export"])
    _, err = capsys.readouterr()
    assert code == 0 and silenced and err == ""


def test_a_closed_reader_still_leaves_the_complete_result_file(
    state: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    put(state / "log.jsonl", LOG_1, LOG_2)

    class Closed:
        def write(self, _text: str) -> int:
            raise BrokenPipeError

        def flush(self) -> None:
            raise BrokenPipeError

    monkeypatch.setattr(output, "_silence_stdout", lambda: None)
    monkeypatch.setattr(sys, "stdout", Closed())
    target = tmp_path / "result.json"
    code = main(["export", "--result-file", str(target)])
    capsys.readouterr()
    assert code == 0
    assert [r["marker"] for r in json.loads(target.read_text())] == ["log-1", "log-2"]
